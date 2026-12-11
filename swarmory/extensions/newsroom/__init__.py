"""Standalone opt-in Newsroom extension (`newsroom`): hot-path explainability, Reporters, receipts, editioned Gen UI, and Live Room Snapshots."""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
import contextlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.channels import parse_mentions
from swarmory.extensions.git import commit_error_refusal, run_git
from swarmory.paths import check_path

from .room import build_room_snapshot, format_room_markdown
from .spec import SPEC_CATALOG, audit_front_page_spec, validate_ui_spec

logger = logging.getLogger(__name__)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
FACT_KINDS = ("metric", "finding", "decision", "risk", "artifact")
NOTE_STATUSES = ("trying", "done", "rejected", "blocked")
INTERFACE_FORMATS = ("spec", "markdown", "html")
INTERFACE_SCOPES = ("global", "local")
REVIEW_STATUSES = ("live", "needs_review", "decision", "final")
ATTENTION_STATUSES = frozenset({"needs_review", "decision", "final"})
MAX_INLINE_BODY_BYTES = 65536
MAX_HISTORY_PER_SLUG = 32
MAX_NOTES = 200

_SILENT_NEWSROOM_KINDS = frozenset({
    "a.newsroom.publish",
    "a.newsroom.fact",
    "newsroom.fact_recorded",
    "a.newsroom.note",
})
_EDITORIAL_WAKE_KINDS = frozenset({
    "git.landed",
    "git.conflict",
    "a.issues.open",
    "a.issues.close",
})
_ISSUES_MUTATION_KINDS = frozenset({
    "a.issues.open",
    "a.issues.claim",
    "a.issues.claim_next",
    "a.issues.close",
    "a.issues.reopen",
    "a.issues.release",
})
_ASSET_MEDIA_TYPES = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".png": "image/png",
    ".woff2": "font/woff2",
}


def _read_git_blob_checked(
    store_path: Path,
    commit: str,
    path: str,
    max_bytes: int,
) -> tuple[str | None, Refusal | None]:
    spec = f"{commit}:{path}"
    meta = run_git(store_path, "cat-file", "--batch-check=%(objecttype) %(objectsize)", input=f"{spec}\n", check=False)
    parts = (meta or "").split()
    if len(parts) != 2 or parts[0] != "blob" or not parts[1].isdigit():
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)
    size = int(parts[1])
    if size > max_bytes:
        return None, Refusal("too_large", f"file {path!r} ({size} bytes) exceeds max_bytes ({max_bytes})", 413)
    raw = run_git(store_path, "cat-file", "blob", spec, check=False, text=False)
    if raw is None:
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)
    if len(raw) > max_bytes:
        return None, Refusal("too_large", f"file {path!r} ({len(raw)} bytes) exceeds max_bytes ({max_bytes})", 413)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, Refusal("bad_schema", f"file {path!r} must be valid UTF-8")


def _read_edition_content(item: dict[str, Any], store_path: Path | None, max_bytes: int = 262144) -> str:
    if item.get("body"):
        return str(item["body"])
    path, commit = item.get("path"), item.get("commit")
    if path and commit and store_path is not None and (sp := Path(store_path)).is_dir():
        text, err = _read_git_blob_checked(sp, str(commit), str(path), int(max_bytes))
        if err is None and text is not None:
            return text
    return ""


class _TeamNewsroom:
    def __init__(self) -> None:
        self.interfaces: dict[str, dict[str, Any]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.notes: list[dict[str, Any]] = []
        self.pinned: str | None = None


class NewsroomExtension(BaseExtension):
    """Opt-in Newsroom extension: worker receipts, Reporter local beats, Editor synthesis, and live Review UI."""

    name = "newsroom"
    needs: tuple[str, ...] = ()
    offline_replay = True
    team_scoped = False

    def __init__(
        self,
        editor: str = "editor",
        reporters: Iterable[str] = (),
        epilogue_seconds: float = 300.0,
        cooldown_ticks: int = 2,
        max_interfaces: int = 32,
        max_facts: int = 128,
        max_notes: int = MAX_NOTES,
        max_bytes: int = 262144,
        store_path: str | Path | None = None,
    ) -> None:
        self.editor = str(editor or "editor")
        if isinstance(reporters, str):
            self.reporters: tuple[str, ...] = (reporters.strip(),) if reporters.strip() else ()
        else:
            self.reporters = tuple(str(r).strip() for r in (reporters or ()) if str(r).strip())
        self._epilogue_seconds = max(0.0, float(epilogue_seconds))
        self.cooldown_ticks = max(0, int(cooldown_ticks))
        self.max_interfaces = max(1, int(max_interfaces))
        self.max_facts = max(1, int(max_facts))
        self.max_notes = max(1, int(max_notes))
        self.max_bytes = max(1, int(max_bytes))
        self._store_path: Path | None = Path(store_path) if store_path else None

        self._teams: dict[str, _TeamNewsroom] = {}

        self._editors: set[str] = set()
        self._reporters: set[str] = set(self.reporters)
        self._last_editorial_tick: dict[str, int] = {}
        self._last_editorial_seq: dict[str, int] = {}
        self._immediate_seq: dict[str, int] = {}

        self.actions = {
            "newsroom.fact": {
                "id": ("str", 64),
                "kind": ("enum", FACT_KINDS),
                "label": ("str", 120),
                "value": ("str", 400),
                "detail": ("opt", ("str", 2000)),
                "source": ("opt", ("str", 256)),
                "beat": ("opt", ("str", 64)),
            },
            "newsroom.note": {
                "beat": ("str", 64),
                "what": ("str", 500),
                "why": ("str", 500),
                "proof": ("str", 300),
                "caveat": ("opt", ("str", 400)),
                "status": ("opt", ("enum", NOTE_STATUSES)),
            },
            "newsroom.publish": {
                "slug": ("str", 64),
                "title": ("str", 120),
                "format": ("enum", INTERFACE_FORMATS),
                "scope": ("opt", ("enum", INTERFACE_SCOPES)),
                "beat": ("opt", ("str", 64)),
                "status": ("opt", ("enum", REVIEW_STATUSES)),
                "summary": ("opt", ("str", 300)),
                "delta": ("opt", ("str", 300)),
                "body": ("opt", ("str", MAX_INLINE_BODY_BYTES)),
                "path": ("opt", ("str", 256)),
                "commit": ("opt", ("str", 40)),
                "pin": ("opt", ("bool",)),
            },
        }

    def _team_state(self, team: str | None) -> _TeamNewsroom:
        return self._teams.setdefault(team or "default", _TeamNewsroom())

    def _find_fact(self, fid: str, team: str | None, *, isolated: bool) -> dict[str, Any] | None:
        st = self._teams.get(team or "default")
        if st is not None and fid in st.facts:
            return st.facts[fid]
        if not isolated:
            for other in self._teams.values():
                if fid in other.facts:
                    return other.facts[fid]
        return None

    def _find_interface(self, slug: str, team: str | None, *, isolated: bool) -> tuple[dict[str, Any] | None, str | None]:
        st = self._teams.get(team or "default")
        if st is not None and slug in st.interfaces:
            return st.interfaces[slug], st.pinned
        if not isolated:
            for other in self._teams.values():
                if slug in other.interfaces:
                    return other.interfaces[slug], other.pinned
        return None, (st.pinned if st is not None else None)

    def _role_of(self, name: str, view: Any) -> str:
        if view is None or not name:
            return ""
        if name not in getattr(view, "agents", ()):
            return ""
        role_fn = getattr(view, "agent_role", None)
        return str(role_fn(name) or "") if callable(role_fn) else ""

    def _is_editor(self, agent: str | dict[str, Any], view: Any = None) -> bool:
        if isinstance(agent, dict):
            name = str(agent.get("name") or "")
            if name == self.editor or agent.get("role") == "editor":
                return True
        else:
            name = str(agent or "")
            if name == self.editor:
                return True
        return bool(name and (name in self._editors or self._role_of(name, view) == "editor"))

    def _editor_names(self, view: Any) -> set[str]:
        return {str(name) for name in (getattr(view, "agents", None) or ()) if self._is_editor(str(name), view)}

    def _is_reporter(self, agent: str | dict[str, Any], view: Any = None) -> bool:
        if isinstance(agent, dict):
            name = str(agent.get("name") or "")
            if name in self.reporters or agent.get("role") == "reporter":
                return True
        else:
            name = str(agent or "")
            if name in self.reporters:
                return True
        return bool(name and (name in self._reporters or self._role_of(name, view) == "reporter"))

    def _reporter_names(self, view: Any) -> set[str]:
        return {str(name) for name in (getattr(view, "agents", None) or ()) if self._is_reporter(str(name), view)}

    def _is_editorial(self, agent: str | dict[str, Any], view: Any = None) -> bool:
        return self._is_editor(agent, view) or self._is_reporter(agent, view)

    def _editorial_names(self, view: Any) -> set[str]:
        return self._editor_names(view) | self._reporter_names(view)

    def _resolve_store_path(self, view: Any) -> Path | None:
        if self._store_path is not None:
            return self._store_path
        if view is not None and view.has_ext("git"):
            git_ext = view.ext("git")
            sp = getattr(git_ext, "maybe_store_path", None)
            if sp is not None and Path(sp).is_dir():
                return Path(sp)
        folder = getattr(view, "folder", None)
        if folder is not None and (cand := Path(folder) / "store.git").is_dir():
            return cand
        return None

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if self._is_editorial(act.by, view):
            role_lbl = "editor" if self._is_editor(act.by, view) else "reporter"
            if view.is_isolated and not act.kind.startswith("a.newsroom."):
                return Refusal("unauthorized_action", f"isolated {role_lbl} may only run newsroom actions", 403)
            if act.kind in _ISSUES_MUTATION_KINDS:
                return Refusal("unauthorized_action", f"{role_lbl} observes and comments but cannot open, claim, or close issues", 403)

        if act.kind == "a.newsroom.note":
            beat = act.body["beat"]
            if not SLUG_RE.match(beat):
                return Refusal("bad_schema", f"invalid beat slug {beat!r}; use lowercase [a-z0-9][a-z0-9_-]*")
            return None

        if act.kind == "a.newsroom.fact":
            b = act.body
            fid = b["id"]
            if not SLUG_RE.match(fid):
                return Refusal("bad_schema", f"invalid fact id {fid!r}; use lowercase [a-z0-9][a-z0-9_-]*")
            if b.get("beat") and not SLUG_RE.match(b["beat"]):
                return Refusal("bad_schema", f"invalid beat slug {b['beat']!r}")
            if (prev := self._find_fact(fid, act.team, isolated=view.is_isolated)) is not None:
                if (
                    prev.get("kind") == b["kind"]
                    and prev.get("label") == b["label"]
                    and prev.get("value") == b["value"]
                    and (prev.get("detail") or None) == (b.get("detail") or None)
                    and (prev.get("source") or None) == (b.get("source") or None)
                    and (prev.get("beat") or None) == (b.get("beat") or None)
                ):
                    return Refusal("no_change", f"fact {fid!r} is unchanged from v{prev['version']}", 409)
            else:
                fact_count = len(self._team_state(act.team).facts) if view.is_isolated else sum(len(t.facts) for t in self._teams.values())
                if fact_count >= self.max_facts:
                    return Refusal("too_many_facts", f"newsroom reached max facts ({self.max_facts})", 429)
            return None

        if act.kind != "a.newsroom.publish":
            return None

        body = act.body
        slug = body["slug"]
        if not SLUG_RE.match(slug):
            return Refusal("bad_schema", f"invalid edition slug {slug!r}; use lowercase [a-z0-9][a-z0-9_-]*")
        if body.get("beat") and not SLUG_RE.match(body["beat"]):
            return Refusal("bad_schema", f"invalid beat slug {body['beat']!r}")
        if bool(body.get("body")) == bool(body.get("path")):
            return Refusal("bad_schema", "provide exactly one of body or path")

        scope = body.get("scope") or "global"
        editors = {a for a in view.agents if self._is_editor(a, view)} | self._editor_names(view)
        if editors and scope == "global" and not self._is_editor(act.by, view):
            return Refusal(
                "editor_only",
                "global newsroom editions are owned by the editor agent; publish with --scope local or emit newsroom.fact",
                403,
            )

        prev_iface, cur_pinned = self._find_interface(slug, act.team, isolated=view.is_isolated)
        iface_count = len(self._team_state(act.team).interfaces) if view.is_isolated else sum(len(t.interfaces) for t in self._teams.values())
        if prev_iface is None and iface_count >= self.max_interfaces:
            return Refusal("too_many_interfaces", f"newsroom reached max editions ({self.max_interfaces})", 429)

        new_content = str(body.get("body") or "")
        if body.get("body") and len(new_content.encode("utf-8")) > self.max_bytes:
            return Refusal("too_large", f"inline body ({len(new_content.encode('utf-8'))} bytes) exceeds max_bytes ({self.max_bytes})", 413)

        store_path = self._resolve_store_path(view)
        if body.get("path"):
            if not view.has_ext("git"):
                return Refusal("no_git", "path requires git extension")
            try:
                check_path(body["path"])
            except Refusal as ref:
                return ref
            git_ext = view.ext("git")
            if git_ext.maybe_store_path is None or not git_ext.maybe_store_path.is_dir():
                return Refusal("no_git", "git store is not initialized")
            store_path = git_ext.maybe_store_path
            sha, err = git_ext.resolve_agent_commit(act.by, body.get("commit"), team=act.team, fallback_to_branch=True)
            if sha is None:
                return commit_error_refusal(err, body.get("commit"), act.by)
            blob_txt, blob_err = _read_git_blob_checked(store_path, sha, body["path"], self.max_bytes)
            if blob_err is not None:
                return blob_err
            new_content = blob_txt or ""

        if body["format"] == "spec":
            try:
                parsed_spec = json.loads(new_content)
            except ValueError as exc:
                return Refusal("bad_schema", f"spec JSON parse error: {exc}")
            if err := validate_ui_spec(parsed_spec):
                return Refusal("bad_schema", f"invalid UI spec: {err}")

        if (prev := prev_iface) is not None:
            new_status = body.get("status") or "live"
            prev_content = _read_edition_content(prev, store_path, self.max_bytes)
            if (
                prev_content == new_content
                and prev.get("title") == body["title"]
                and prev.get("format") == body["format"]
                and (prev.get("scope") or "global") == scope
                and (prev.get("beat") or None) == (body.get("beat") or None)
                and (prev.get("status") or "live") == new_status
                and (body.get("pin") is not True or cur_pinned == slug)
            ):
                return Refusal("no_change", f"edition {slug!r} is unchanged from v{prev['version']}", 409)
        return None

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind == "a.newsroom.note":
            b = ev.body
            return [
                EmittedEvent(
                    kind="newsroom.note_recorded",
                    key=f"newsroom-note:{ev.seq}",
                    team=ev.team,
                    on=ev.seq,
                    body={
                        "beat": b["beat"],
                        "status": b.get("status") or "done",
                        "what": b["what"],
                        "why": b["why"],
                        "proof": b["proof"],
                        "caveat": b.get("caveat"),
                        "by": ev.by,
                    },
                )
            ]

        if ev.kind == "a.newsroom.fact":
            b = ev.body
            prev = self._team_state(ev.team).facts.get(b["id"])
            ver = int(prev["version"]) + 1 if prev is not None else 1
            return [
                EmittedEvent(
                    kind="newsroom.fact_recorded",
                    key=f"newsroom-fact:{ev.seq}",
                    team=ev.team,
                    on=ev.seq,
                    body={
                        "id": b["id"], "kind": b["kind"], "label": b["label"], "value": b["value"],
                        "detail": b.get("detail"), "source": b.get("source"), "beat": b.get("beat"),
                        "version": ver, "by": ev.by,
                    },
                )
            ]

        if ev.kind != "a.newsroom.publish":
            return []

        body = ev.body
        commit: str | None = None
        if view.has_ext("git"):
            git_ext = view.ext("git")
            if git_ext.maybe_store_path is not None:
                self._store_path = git_ext.maybe_store_path
            if body.get("path"):
                commit, _ = git_ext.resolve_agent_commit(ev.by, body.get("commit"), team=ev.team, fallback_to_branch=True)
        elif body.get("path"):
            commit = body.get("commit")

        prev = self._team_state(ev.team).interfaces.get(body["slug"])
        ver = int(prev["version"]) + 1 if prev is not None else 1
        return [
            EmittedEvent(
                kind="newsroom.published",
                key=f"newsroom-pub:{ev.seq}",
                team=ev.team,
                on=ev.seq,
                body={
                    "slug": body["slug"], "title": body["title"], "format": body["format"],
                    "scope": body.get("scope") or "global", "beat": body.get("beat"),
                    "status": body.get("status") or "live", "summary": body.get("summary"),
                    "delta": body.get("delta"), "body": body.get("body"),
                    "path": body.get("path"), "commit": commit, "pin": body.get("pin"),
                    "version": ver, "by": ev.by,
                },
            )
        ]

    def apply_event(self, ev: Event) -> None:
        kind, b = ev.kind, ev.body
        if kind == "sys.boot":
            self._editors = {
                str(a["name"]) for a in (b.get("agents") or ())
                if isinstance(a, dict) and a.get("name") and (a["name"] == self.editor or a.get("role") == "editor")
            }
            self._reporters = {
                str(a["name"]) for a in (b.get("agents") or ())
                if isinstance(a, dict) and a.get("name") and (a["name"] in self.reporters or a.get("role") == "reporter")
            }
        elif kind == "op.add":
            ag = b.get("agent")
            if isinstance(ag, dict) and ag.get("name"):
                aname = str(ag["name"])
                if aname == self.editor or ag.get("role") == "editor":
                    self._editors.add(aname)
                if aname in self.reporters or ag.get("role") == "reporter":
                    self._reporters.add(aname)
        elif kind == "op.remove":
            if rem := b.get("agent"):
                self._editors.discard(str(rem))
                self._reporters.discard(str(rem))

        editors_now = self._editors | {self.editor}
        editorial_now = editors_now | self._reporters | set(self.reporters)

        if kind == "sys.turn.end":
            ag_name = str(b.get("agent") or ev.by or "")
            if ag_name and ag_name in editorial_now:
                self._last_editorial_tick[ag_name] = ev.tick
                self._last_editorial_seq[ag_name] = ev.seq
        elif kind.startswith("a.") and ev.by and ev.by in editorial_now:
            self._last_editorial_tick[ev.by] = ev.tick
            self._last_editorial_seq[ev.by] = ev.seq

        if kind == "op.steer":
            targets = (ev.to,) if (ev.to and ev.to in editorial_now) else tuple(editorial_now) if ev.to in (None, "all") else ()
            for ed in targets:
                self._immediate_seq[ed] = ev.seq
        elif kind == "newsroom.final_edition":
            targets = (ev.to,) if (ev.to and ev.to in editors_now) else tuple(editors_now)
            for ed in targets:
                self._immediate_seq[ed] = ev.seq
        elif kind == "a.channels.send":
            if ev.to and ev.to in editorial_now and ev.to != ev.by:
                self._immediate_seq[ev.to] = ev.seq
            else:
                _broadcast, mentions = parse_mentions(str(b.get("text") or ""))
                for ed in editorial_now:
                    if ed != ev.by and ed in mentions:
                        self._immediate_seq[ed] = ev.seq

        if kind == "newsroom.note_recorded":
            st = self._team_state(ev.team)
            st.notes.append({
                "beat": b.get("beat") or "general",
                "status": b.get("status") or "done",
                "what": b.get("what") or "",
                "why": b.get("why") or "",
                "proof": b.get("proof") or "",
                "caveat": b.get("caveat"),
                "by": b.get("by") or ev.by,
                "team": ev.team,
                "seq": ev.seq,
                "ts": ev.ts,
            })
            if len(st.notes) > self.max_notes:
                del st.notes[:-self.max_notes]
            return

        if kind == "newsroom.fact_recorded" and (fid := b.get("id")):
            st = self._team_state(ev.team)
            prev = st.facts.get(fid)
            st.facts[fid] = {
                "id": fid,
                "kind": b.get("kind") or "finding",
                "label": b.get("label") or fid,
                "value": b.get("value") or "",
                "detail": b.get("detail"),
                "source": b.get("source"),
                "beat": b.get("beat"),
                "version": int(prev["version"]) + 1 if prev is not None else 1,
                "seq": ev.seq,
                "ts": ev.ts,
                "by": b.get("by") or ev.by,
                "team": ev.team,
            }
            return

        if kind == "newsroom.published" and (slug := b.get("slug")):
            st = self._team_state(ev.team)
            prev = st.interfaces.get(slug)
            scope = b.get("scope") or "global"
            rec = {
                "slug": slug,
                "title": b.get("title") or slug,
                "format": b.get("format") or "markdown",
                "scope": scope,
                "beat": b.get("beat"),
                "status": b.get("status") or "live",
                "body": b.get("body"),
                "path": b.get("path"),
                "commit": b.get("commit"),
                "summary": b.get("summary"),
                "delta": b.get("delta"),
                "version": int(prev["version"]) + 1 if prev is not None else 1,
                "seq": ev.seq,
                "ts": ev.ts,
                "by": b.get("by") or ev.by,
                "team": ev.team,
            }
            st.interfaces[slug] = rec
            hist = st.history.setdefault(slug, [])
            hist.append(rec)
            if len(hist) > MAX_HISTORY_PER_SLUG:
                del hist[:-MAX_HISTORY_PER_SLUG]
            if b.get("pin") is True or st.pinned is None or (scope == "global" and (st.interfaces.get(st.pinned, {}).get("scope") or "global") != "global"):
                st.pinned = slug

    def _cross_team_topics(self, ev: Event, view: RunView, targets: tuple[str, ...]) -> tuple[str, ...] | None:
        if not view.is_isolated and ev.team and any(view.team(e) != ev.team for e in targets):
            return tuple(dict.fromkeys((f"team:{ev.team}", *(f"agent:{e}" for e in targets))))
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        kind = ev.kind
        if kind in _SILENT_NEWSROOM_KINDS:
            return RouteDirective(wake_topics=(), suppress_wake=True)

        actor = str(ev.body.get("by") or ev.by or "") if kind in ("newsroom.note_recorded", "newsroom.published", "git.landed", "git.conflict") else str(ev.by or "")
        editors = tuple(sorted(e for e in self._editor_names(view) if e in view.agents and e != actor))
        editorial = tuple(sorted(e for e in self._editorial_names(view) if e in view.agents and e != actor))

        if kind == "newsroom.final_edition":
            targets = (ev.to,) if (ev.to and ev.to in view.agents) else editors
            if targets:
                return RouteDirective(topics=tuple(f"agent:{e}" for e in targets), wake_topics=(), wake_agents=targets)
            return None

        if kind == "newsroom.note_recorded":
            if editorial:
                topics = self._cross_team_topics(ev, view, editorial)
                return RouteDirective(topics=topics, wake_topics=(), wake_agents=editorial)
            return RouteDirective(wake_topics=(), suppress_wake=True)

        if kind == "newsroom.published":
            if (ev.body.get("scope") or "global") == "local" and editors:
                topics = self._cross_team_topics(ev, view, editors)
                return RouteDirective(topics=topics, wake_topics=(), wake_agents=editors)
            return RouteDirective(wake_topics=(), suppress_wake=True)

        if not editorial:
            return None

        if kind == "op.steer":
            if ev.to in editorial:
                return RouteDirective(wake_agents=(ev.to,))
            if ev.to in (None, "all"):
                all_topics = tuple(f"team:{t}" for t in view.teams) if view.is_isolated else ("all",)
                return RouteDirective(wake_topics=all_topics, wake_agents=editorial)
            return None

        if kind == "a.channels.send":
            if ev.to in editorial:
                return RouteDirective(wake_agents=(ev.to,))
            broadcast, mentions = parse_mentions(str(ev.body.get("text") or ""))
            mentioned_ed = tuple(e for e in editorial if broadcast or e in mentions)
            if mentioned_ed:
                return RouteDirective(wake_agents=mentioned_ed)
            return None

        if kind in _EDITORIAL_WAKE_KINDS:
            topics = self._cross_team_topics(ev, view, editorial)
            if kind == "a.issues.open":
                base_wake = (f"team:{ev.team}",) if ev.team else ("all",)
                return RouteDirective(topics=topics, wake_topics=base_wake, wake_agents=editorial)
            return RouteDirective(topics=topics, wake_agents=editorial)

        return None

    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None:
        if not self._is_editorial(agent, view):
            return view.tick
        if view.turn(agent) == 0:
            return view.tick
        if self._immediate_seq.get(agent, 0) > self._last_editorial_seq.get(agent, 0):
            return view.tick
        if self.cooldown_ticks > 0 and (last_tick := self._last_editorial_tick.get(agent)) is not None:
            return max(view.tick, last_tick + self.cooldown_ticks)
        return view.tick

    def _inspect_clause(self, view: RunView | None) -> str:
        bits: list[str] = []
        if view is not None and view.has_ext("git"):
            bits.append("actual files across active worker branches and trunk")
        if view is not None and view.has_ext("jobs"):
            bits.append("job results and logs (`swarmory read jobs`)")
        if view is not None and view.has_ext("verify"):
            bits.append("verification scores (`swarmory read verify`)")
        bits.append("worker `newsroom.note` receipts and real outputs")
        return ", ".join(bits)

    def guide_section(self, agent: dict[str, Any] | str, view: RunView | None) -> str | None:
        reporters_list = sorted(self._reporter_names(view)) if view is not None else list(self.reporters)

        if not self._is_editorial(agent, view):
            rep_note = f" and reporters ({', '.join(f'@{r}' for r in reporters_list)})" if reporters_list else ""
            return "\n".join([
                "## Newsroom",
                "",
                f"Explaining your work is part of the job. `@{self.editor}`{rep_note} turns your receipts into a live Review page for human readers.",
                "1. State intent before starting or pivoting: what you are trying, why, and how you will know if it worked.",
                '2. Leave a short receipt at every milestone or dead end with `swarmory act newsroom.note --beat <track> --status trying|done|rejected|blocked --what "..." --why "..." --proof "..." [--caveat "..."]` (works with or without git).',
                f"3. Answer Reporter and `@{self.editor}` questions directly and honestly while context is fresh, including weak spots and failed tries.",
            ])

        inspect_clause = self._inspect_clause(view)

        if self._is_reporter(agent, view) and not self._is_editor(agent, view):
            return "\n".join([
                "## Newsroom Reporter",
                "",
                f"You are a **Newsroom Reporter** investigating beats in the hot path and filing clear, verified local beats for `@{self.editor}`.",
                "",
                "### How to Investigate and Write Your Beat",
                f"1. **Read real evidence, not just summaries:** Start from the Live Room Snapshot in your inbox, then inspect {inspect_clause}. Look at active outputs and worker receipts, not only merged files on `main`.",
                "2. **Ask workers while context is fresh:** `@mention` workers in their track channel (or `#general`) to ask why they chose an approach, what failed along the way, and what is still shaky.",
                "3. **Verify every claim:** Check worker claims against real files, logs, or run outputs. Separate what you verified directly from what a teammate claimed.",
                "4. **Record dead ends alongside working outputs:** Capture `rejected` tries and caveats so readers see what was ruled out and why.",
                "5. **File crisp, scannable Local Beats:** Publish structured updates with `swarmory act newsroom.publish --slug <beat-slug> --beat <beat-slug> --scope local --format spec|markdown --status live|needs_review|final --title \"<Title>\" --summary \"<1-line takeaway>\" --delta \"<what changed>\" --body-file <file>`, and log verified facts with `swarmory act newsroom.fact`.",
                "   - Keep paragraphs short (2-3 sentences), use Markdown tables or `BarChart`/`Comparison` for numbers, use bullets for caveats and dead ends, and put raw code excerpts (`Evidence`) here so Page 1 stays clean.",
                "   - In `--format spec`, use `Stack`, `Headline`, `MetricStrip`, `BarChart`, `Diagram`, `Comparison`, `Evidence` (git `path` or inline `content`), `WorkstreamList`, `DataTable`, `Markdown`, `Callout` (`items` bullets or `text`), or `HtmlWidget`.",
            ])

        ep_mins = max(1, int(round(self._epilogue_seconds / 60.0)))
        has_reporters = bool(reporters_list)
        rep_line = (
            f"1. **Synthesize Reporters' local beats and ground truth:** Read the Local Beats from {', '.join(f'`@{r}`' for r in reporters_list)} alongside the Live Room Snapshot, then inspect {inspect_clause} whenever a claim looks thin."
            if has_reporters
            else f"1. **Start from ground truth and inspect real work:** Read the Live Room Snapshot in your inbox, then inspect {inspect_clause} so you explain real substance, not just counts."
        )

        return "\n".join([
            "## Newsroom Editor",
            "",
            "You are the **Newsroom Editor**. Your job is to give a tired human opening this cold an instant, visual, honest front-page briefing: what was asked, the bottom-line answer, the key numbers in a chart or table, the clickable tracks, and the real caveats.",
            "",
            "### Editorial Rules",
            rep_line,
            "2. **Challenge thin claims in the hot path:** Message Reporters or workers directly to verify shaky results, ask why an option was chosen, and surface caveats while context is fresh.",
            "3. **Handle human steers:** When the human operator sends a steer, update the briefing to answer their question directly with evidence.",
            "4. **Stay honest about provenance:** Never call something complete or verified unless deterministic evidence proves it. Only flag metrics that are unverified, claimed, or branch-only.",
            "5. **Design for a 5-second first scan (critical):**",
            "   - **Tight Hero:** `Headline.problem` = 1 short sentence of what was asked. `Headline.title` = plain-English verdict in **<= 12 words**. `Headline.thesis` = **1-2 short sentences (<= 45 words)** with ZERO git commit hashes.",
            "   - **Short MetricStrip:** **3-4 cards max**, each `value` short and crisp (`0.4 ms`, `3.8 MB`, `16/16`, never multi-range sentences). Leave `provenance` unset when verified; only set `claimed`/`branch_only`/`attention` for real exceptions.",
            "   - **Visual above the fold:** Put a **`BarChart`** right under `MetricStrip` whenever comparing numbers across options/engines/models (use `panels` for 2-3 metrics side-by-side, set `highlight: true` on each winner, and state the main takeaway in 1 sentence). Use **`Diagram`** (<= 6 short nodes, no raw SVG) when architecture or flow is the main story.",
            "   - **Scannable tables:** In `Comparison`, keep cells short and set `highlight` (0-based column index, or `[0, 2]` for ties) on every row with a winner so trade-offs pop at a glance.",
            "   - **Keep Page 1 clean:** Never put raw code dumps (`Evidence`) or commit-hash audit tables on Page 1. Put code excerpts, full dead-end lists, and deep tables inside `--scope local` beats. Keep `WorkstreamList` summaries to 1 short line + a crisp `metric`.",
            "   - **Short bulleted caveats:** Use `Callout` with `items: [\"...\", \"...\"]` (**2-4 short bullets**, <= 18 words each) instead of a dense paragraph.",
            "",
            "### Publishing (`--scope global --format spec`)",
            "Publish the Global Front Page with `swarmory act newsroom.publish --slug overview --scope global --format spec --pin --status live|needs_review|decision|final --title \"<Title>\" --summary \"<1-line takeaway>\" --delta \"<what changed>\" --body-file /tmp/overview.json`.",
            "",
            "Allowed `@json-render` catalog (`{root, elements}`):",
            "- `Stack`: `direction` (`column|row`), `gap` (0..64)",
            "- `Headline`: `problem` (1 sentence), `title` (<= 12 words), `thesis` (1-2 short sentences, no hashes), `status`, `exceptions`, `where_to_look` (optional short beat chips: `[{label, slug}]`)",
            "- `MetricStrip`: `items` (3-4 short cards: `[{label, value, detail?, delta?, flag?, provenance?}]`; only set provenance/flag for exceptions like `claimed|branch_only|attention`)",
            "- `BarChart`: `title`, `takeaway`, `unit?`, `lower_is_better?`, `items` (`[{label, value, display?, highlight?, note?}]`) OR `panels` (2-3 side-by-side charts: `[{title, unit?, lower_is_better?, items}]`)",
            "- `Diagram`: `title`, `takeaway`, `direction` (`LR|TD`), `nodes` (max 6-8: `{id, label, sublabel?, tone?}`), `edges` (`{from, to, label?}`)",
            "- `Comparison`: `title`, `takeaway`, `columns`, `rows` (`[{label, values, highlight?}]` where `highlight` is 0-based col index or list of ints for ties)",
            "- `WorkstreamList`: `title`, `takeaway`, `items` (`[{slug, title, status, summary, metric?, channel?, paths?, rejected?}]`)",
            "- `Callout`: `title`, `tone` (`info|ok|warn|bad`), `items` (preferred: 2-4 short bullets) or `text`",
            "- `DataTable`, `Evidence` (`path` or inline `content`), `Markdown` (`text`), `HtmlWidget`: prefer inside `--scope local` beats.",
            "",
            "Example spec:",
            "```json",
            '{"version":1,"root":"page","elements":{"page":{"type":"Stack","props":{"gap":20},"children":["hero","metrics","chart","cmp","workstreams","risks"]},"hero":{"type":"Headline","props":{"problem":"Pick the best of three options on speed, size, and exactness.","title":"Option A wins speed; Option B wins size","thesis":"All three options passed every exactness check. Option A is 3x faster at p99, while Option B uses 9x less disk by dropping token counts.","status":"live"}},"metrics":{"type":"MetricStrip","props":{"items":[{"label":"Exactness","value":"3 / 3","detail":"16/16 checks each"},{"label":"Fastest p99","value":"10.7 ms","detail":"Option A"},{"label":"Smallest disk","value":"3.8 MB","detail":"Option B"},{"label":"Memory","value":"Unranked","provenance":"attention","detail":"Harness dominates RSS"}]}},"chart":{"type":"BarChart","props":{"title":"Key trade-offs at a glance","takeaway":"Option A leads latency by 3x; Option B is smallest on disk.","panels":[{"title":"Warm p99 latency","unit":"ms","lower_is_better":true,"items":[{"label":"Option A","value":10.7,"highlight":true},{"label":"Option C","value":25},{"label":"Option B","value":34}]},{"title":"Index size on disk","unit":"MB","lower_is_better":true,"items":[{"label":"Option B","value":3.8,"highlight":true,"note":"no token counts"},{"label":"Option A","value":35.7},{"label":"Option C","value":69.7}]}]}},"cmp":{"type":"Comparison","props":{"title":"Head-to-head summary","columns":["Option A","Option B","Option C"],"rows":[{"label":"Warm p99","values":["10.7 ms","34 ms","25 ms"],"highlight":0},{"label":"Disk size","values":["35.7 MB","3.8 MB","69.7 MB"],"highlight":1},{"label":"Build time","values":["3.0 s","1.8 s","3.1 s"],"highlight":1}]}},"workstreams":{"type":"WorkstreamList","props":{"title":"Deep dives by track","items":[{"slug":"track-a","title":"Track A: Option A","status":"done","metric":"10.7 ms p99","summary":"Fastest queries using bit-sliced posting lists.","rejected":["Uncompressed map: 4x slower build"]}]}},"risks":{"type":"Callout","props":{"tone":"warn","title":"Key caveats","items":["Memory is unranked because the test runner dominates peak RSS.","Option B drops original casing and token counts to save space."]}}}}',
            "```",
            f"- **Cadence:** Publish an opening edition on Turn 1, update as real work or local beats land, fix any Front-Page Readability Check warnings shown in your inbox, and use the {ep_mins}-minute Final Edition epilogue to synthesize the frozen run and publish `--status final`.",
            '- **Record verified facts:** `swarmory act newsroom.fact --id <slug> --kind metric|finding|decision|risk|artifact --label "<Label>" --value "<Value>" [--beat <slug>] [--detail "..."] [--source "..."]`',
        ])

    def _collect_sibling_room_summaries(self, view: RunView) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for ename in view.ext_names:
            if ename == self.name:
                continue
            ext = view.ext(ename)
            fn = getattr(ext, "room_summary", None)
            if callable(fn):
                try:
                    block = fn(view)
                    if isinstance(block, dict) and block:
                        out[ename] = block
                except Exception:
                    logger.warning("extension %s room_summary failed", ename, exc_info=True)
        return out

    def _prepare_inbox_inputs(self, agent: str, view: RunView) -> dict[str, Any] | None:
        if not self._is_editorial(agent, view):
            return None
        sections: dict[str, Any] = {}
        for ename in view.ext_names:
            if ename == "git":
                continue
            ext = view.ext(ename)
            fn = getattr(ext, "read_state", None)
            if callable(fn):
                try:
                    req_params = {"compact": True} if ename == self.name else {}
                    snap = fn(req_params, view)
                    if isinstance(snap, dict):
                        sections[ename] = snap
                except Exception:
                    logger.warning("extension %s read_state failed in inbox_context", ename, exc_info=True)
        agents_out = [
            {
                "name": name,
                "role": view.agent_role(name) or None,
                "state": view.agent_state(name),
                "turn": view.display_turn(name),
            }
            for name in view.agents
        ]
        summary = {
            "tick": int(view.tick),
            "last_seq": int(view.last_seq),
            "ended": bool(view.ended),
            "agents": agents_out,
            "sections": sections,
        }
        evs = [e.to_dict() for e in view.iter_events(after=0, limit=5000)]
        ext_summaries = self._collect_sibling_room_summaries(view)

        default_branch = "main"
        if view.has_ext("git"):
            git_ext = view.ext("git")
            if view.viewer_team is not None and callable(getattr(git_ext, "team_branch", None)):
                default_branch = str(git_ext.team_branch(view.viewer_team))
            else:
                default_branch = str(getattr(git_ext, "default_branch", "main"))
        allowed_agents = frozenset(view.agents) if view.viewer_team is not None else None

        primary_spec: dict[str, Any] | None = None
        if self._is_editor(agent, view):
            if view.viewer_team is not None:
                st = self._teams.get(view.viewer_team)
                buckets = [st] if st is not None else []
            else:
                buckets = list(self._teams.values())
            global_ifaces = [
                p for b in buckets for p in b.interfaces.values() if (p.get("scope") or "global") == "global"
            ]
            if global_ifaces:
                pinned_slugs = {b.pinned for b in buckets if b.pinned}
                primary = next((p for p in global_ifaces if p["slug"] in pinned_slugs), global_ifaces[0])
                if primary.get("format") == "spec":
                    primary_spec = dict(primary)
        return {
            "folder": Path(view.folder),
            "summary": summary,
            "evs": evs,
            "ext_summaries": ext_summaries or None,
            "default_branch": default_branch,
            "allowed_agents": allowed_agents,
            "primary_spec": primary_spec,
            "store_path": self._resolve_store_path(view),
        }

    def _render_inbox_context(self, inputs: dict[str, Any]) -> str:
        snap = build_room_snapshot(
            inputs["folder"],
            inputs["summary"],
            inputs["evs"],
            default_branch=inputs["default_branch"],
            ext_summaries=inputs["ext_summaries"],
            allowed_agents=inputs["allowed_agents"],
        )
        md = format_room_markdown(snap)
        if (primary := inputs["primary_spec"]) is not None:
            raw_body = _read_edition_content(primary, inputs["store_path"], self.max_bytes)
            try:
                parsed = json.loads(raw_body)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and (warns := audit_front_page_spec(parsed)):
                md += (
                    f"\n\n### Front-Page Readability Check ({primary['slug']} v{primary['version']})\n"
                    + "\n".join(f"- {w}" for w in warns)
                )
        return md

    def inbox_context(self, agent: str, view: RunView) -> str | None:
        inputs = self._prepare_inbox_inputs(agent, view)
        return None if inputs is None else self._render_inbox_context(inputs)

    async def async_inbox_context(self, agent: str, view: RunView) -> str | None:
        lock_fn = getattr(view, "locked", None)
        ctx = lock_fn() if callable(lock_fn) else contextlib.nullcontext()
        with ctx:
            inputs = self._prepare_inbox_inputs(agent, view)
        if inputs is None:
            return None
        return await asyncio.to_thread(self._render_inbox_context, inputs)

    def epilogue_agents(self, rt: Any) -> set[str]:
        return {
            str(a) for a, info in (getattr(rt, "agents", None) or {}).items()
            if a == self.editor or (isinstance(info, dict) and info.get("role") == "editor")
        }

    def epilogue_seconds(self, rt: Any) -> float:
        return self._epilogue_seconds if self.epilogue_agents(rt) else 0.0

    async def run_epilogue(self, launcher: Any, rt: Any) -> None:
        if self._epilogue_seconds <= 0 or rt.ended or launcher._stop_event.is_set():
            return
        editors = sorted(
            a for a in self.epilogue_agents(rt)
            if a in launcher.sandbox_ids and rt.agent_states.get(a) != "removed"
        )
        if not editors:
            return

        base_seq = rt.log.last_seq()
        base_turns = {e: int(rt.turns.get(e, 0)) for e in editors}
        inspect_steps: list[str] = ["read all Local Beats and worker `newsroom.note` receipts (`swarmory read newsroom`)"]
        if "git" in rt.exts.by_name:
            inspect_steps.append("inspect the actual files across active branches and trunk")
        if "jobs" in rt.exts.by_name:
            inspect_steps.append("read unread job results and logs (`swarmory read jobs`)")
        if "verify" in rt.exts.by_name:
            inspect_steps.append("check verification scores (`swarmory read verify`)")
        inspect_line = ", ".join(inspect_steps)
        mins = max(1, int(round(self._epilogue_seconds / 60.0)))

        for ed_name in editors:
            rt.append(
                "ext:newsroom",
                "newsroom.final_edition",
                {
                    "text": (
                        f"FINAL EDITION ({mins} min epilogue): All workers and reporters have stopped and the run is frozen. "
                        "Build a clear, honest Final Review page for a human opening this cold:\n"
                        f"1. {inspect_line[0].upper() + inspect_line[1:]} so you explain real substance, verified proof, and rejected tries.\n"
                        "2. Ensure every major workstream has a self-contained Local Beat (`--scope local --format spec|markdown`) with a clear walkthrough, Markdown/structured tables, dead ends, and code `Evidence`.\n"
                        "3. Publish a crisp, visual Final Front Page (`swarmory act newsroom.publish --slug overview --scope global --format spec --status final --pin ...`) designed for a 5-second first scan:\n"
                        "   - `Headline`: 1-sentence `problem`, <= 12-word `title`, 1-2 sentence `thesis` (no commit hashes).\n"
                        "   - `MetricStrip`: 3-4 short crisp numbers (only flag exceptions, never stamp 'verified' on every card).\n"
                        "   - Lead visual right under metrics: `BarChart` (`panels` for side-by-side numeric comparisons with `highlight: true` on winners) and/or tight `Diagram` (<= 6 short nodes).\n"
                        "   - `Comparison`: short cells with `highlight` set on every winning column (or list of cols for ties).\n"
                        "   - `WorkstreamList`: 1-line summary + crisp `metric` per track (no raw `Evidence` code dumps or commit-hash tables on Page 1).\n"
                        "   - `Callout`: 2-4 short caveat bullets via `items: [...]`.\n"
                        "When you finish your turn after publishing `--status final`, the run will complete immediately."
                    ),
                },
                key=f"#final-edition:{ed_name}",
                to=ed_name,
                team=rt.agents[ed_name].get("team"),
            )

        editors_set = set(editors)
        scan_seq = base_seq
        final_pub_seq: dict[str, int] = {}
        final_pub_at: dict[str, float] = {}
        turn_ended_after_final: set[str] = set()
        end_at = time.monotonic() + self._epilogue_seconds

        while time.monotonic() < end_at and not rt.ended and not launcher._stop_event.is_set():
            await asyncio.sleep(0.5)
            now = time.monotonic()
            for ev in rt.log.iter_events(after=scan_seq):
                scan_seq = ev.seq
                if ev.kind == "newsroom.published" and ev.body.get("status") == "final":
                    who = str(ev.body.get("by") or ev.by or "")
                    if who in editors_set:
                        final_pub_seq[who] = ev.seq
                        final_pub_at[who] = now
                        turn_ended_after_final.discard(who)
                elif ev.kind == "sys.turn.end":
                    who = str(ev.body.get("agent") or ev.by or "")
                    if who in final_pub_seq and ev.seq > final_pub_seq[who]:
                        turn_ended_after_final.add(who)

            all_done = True
            for ed_name in editors:
                sid = launcher.sandbox_ids.get(ed_name)
                if not sid or (hasattr(launcher.sandbox, "poll_exit") and launcher.sandbox.poll_exit(sid) is not None):
                    continue
                if ed_name in final_pub_seq:
                    if ed_name in turn_ended_after_final or (
                        (now - final_pub_at[ed_name]) >= 15.0 and rt.agent_states.get(ed_name) == "waiting"
                    ):
                        continue
                    all_done = False
                    break
                if int(rt.turns.get(ed_name, 0)) >= base_turns[ed_name] + 2:
                    continue
                all_done = False
                break
            if all_done:
                break

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        store_path = self._resolve_store_path(view)
        compact = bool(params.get("compact"))
        if view.viewer_team is not None:
            st = self._teams.get(view.viewer_team)
            selected: list[tuple[str, _TeamNewsroom]] = [(view.viewer_team, st)] if st is not None else []
        else:
            selected = sorted(self._teams.items())

        slug_counts: dict[str, int] = {}
        fact_counts: dict[str, int] = {}
        for _, st in selected:
            for slug in st.interfaces:
                slug_counts[slug] = slug_counts.get(slug, 0) + 1
            for fid in st.facts:
                fact_counts[fid] = fact_counts.get(fid, 0) + 1

        merged_ifaces: dict[str, dict[str, Any]] = {}
        merged_history: dict[str, list[dict[str, Any]]] = {}
        merged_facts: dict[str, dict[str, Any]] = {}
        merged_notes: list[dict[str, Any]] = []
        pinned_cand: str | None = None
        multi = len(selected) > 1

        for tname, st in selected:
            for slug, rec in st.interfaces.items():
                key = f"{tname}/{slug}" if (multi and slug_counts.get(slug, 0) > 1) else slug
                merged_ifaces[key] = {**rec, "slug": key}
                merged_history[key] = [{**v, "slug": key} for v in st.history.get(slug, [rec])]
                if st.pinned == slug and pinned_cand is None:
                    pinned_cand = key
            for fid, frec in st.facts.items():
                fkey = f"{tname}/{fid}" if (multi and fact_counts.get(fid, 0) > 1) else fid
                merged_facts[fkey] = {**frec, "id": fkey}
            merged_notes.extend(dict(n) for n in st.notes)
        merged_notes.sort(key=lambda n: int(n.get("seq") or 0))
        if len(merged_notes) > self.max_notes:
            merged_notes = merged_notes[-self.max_notes:]

        ordered = sorted(
            merged_ifaces.values(),
            key=lambda p: (
                0 if p["slug"] == pinned_cand else 1,
                0 if (p.get("scope") or "global") == "global" else 1,
                0 if p.get("status") in ATTENTION_STATUSES else 1,
                -int(p["seq"]),
                p["slug"],
            ),
        )
        pinned = pinned_cand if pinned_cand in merged_ifaces else (ordered[0]["slug"] if ordered else None)
        meta_keys = ("slug", "title", "format", "scope", "beat", "status", "version", "by", "seq", "ts", "summary", "delta", "path", "commit")
        meta_ifaces = [{k: p.get(k) for k in meta_keys} for p in ordered]
        facts = sorted(merged_facts.values(), key=lambda f: (-int(f["seq"]), f["id"]))
        attention = sum(1 for p in ordered if p.get("status") in ATTENTION_STATUSES)

        top_status = next((p.get("status") for p in ordered if p.get("status") in ATTENTION_STATUSES), None)
        if top_status == "final":
            badge_str = "Final"
        elif top_status == "decision":
            badge_str = "Decision"
        elif top_status == "needs_review":
            badge_str = "Review"
        elif ordered:
            badge_str = str(len(ordered))
        elif facts:
            badge_str = f"{len(facts)} facts"
        else:
            badge_str = ""

        ifaces: list[dict[str, Any]] = []
        if not compact:
            for p in ordered:
                versions = [
                    {
                        **{k: v.get(k) for k in ("version", "seq", "ts", "by", "status", "summary", "delta", "format", "scope", "beat")},
                        "content": _read_edition_content(v, store_path, self.max_bytes),
                    }
                    for v in merged_history.get(p["slug"], [p])
                ]
                content = versions[-1]["content"] if versions else _read_edition_content(p, store_path, self.max_bytes)
                ifaces.append({
                    **{k: p.get(k) for k in ("slug", "title", "format", "scope", "beat", "status", "version", "by", "seq", "ts", "summary", "delta")},
                    "content": content,
                    "versions": versions,
                })

        out: dict[str, Any] = {
            "_ui_url": "/ext/newsroom/app.html",
            "_tab_label": "Review",
            "_tab_badge": badge_str,
            "_tab_primary": True,
            "editor": self.editor,
            "reporters": sorted(self._reporter_names(view)),
            "count": len(ordered),
            "facts_count": len(facts),
            "notes_count": len(merged_notes),
            "attention_count": attention,
            "pinned": pinned,
            "interfaces": meta_ifaces,
            "facts": facts,
            "notes": merged_notes,
        }
        if not compact:
            out["_interfaces"] = ifaces
        return out

    def viewer_routes(self, state: Any) -> list[Any]:
        from starlette.requests import Request
        from starlette.responses import HTMLResponse, JSONResponse, Response
        from starlette.routing import Route

        dist_dir = Path(__file__).with_name("dist")
        assets_dir = (dist_dir / "assets").resolve()

        async def handle_app(_request: Request) -> Response:
            target = dist_dir / "index.html"
            if not target.is_file():
                return HTMLResponse("<h1>Newsroom Review UI not found</h1>", status_code=404)
            return HTMLResponse(await asyncio.to_thread(target.read_text, encoding="utf-8"))

        async def handle_asset(request: Request) -> Response:
            rel = str(request.path_params.get("path") or "")
            if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
                return Response("invalid asset path", status_code=400)
            parts = Path(rel).parts
            if not parts or any(p in ("", ".", "..") for p in parts):
                return Response("invalid asset path", status_code=400)
            if not assets_dir.is_dir():
                return Response("not found", status_code=404)
            candidate = (assets_dir / rel).resolve()
            try:
                candidate.relative_to(assets_dir)
            except ValueError:
                return Response("invalid asset path", status_code=400)
            if not candidate.is_file():
                return Response("not found", status_code=404)
            media = _ASSET_MEDIA_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
            data = await asyncio.to_thread(candidate.read_bytes)
            return Response(data, media_type=media)

        def _build_room() -> dict[str, Any]:
            summ = state.summary()
            evs: list[dict[str, Any]] = []
            after = 0
            while len(evs) < 5000:
                page = state.events_page(after=after, limit=min(2000, 5000 - len(evs)))
                batch = page.get("events") or []
                if not batch:
                    break
                evs.extend(batch)
                nxt = int(batch[-1].get("seq") or 0)
                if nxt <= after or nxt >= int(page.get("last_seq") or 0):
                    break
                after = nxt
            ext_summaries: dict[str, dict[str, Any]] = {}
            if state.runtime is not None:
                ext_summaries = self._collect_sibling_room_summaries(state.runtime.view())
            return build_room_snapshot(state.run_dir, summ, evs, ext_summaries=ext_summaries or None)

        async def handle_room(request: Request) -> Response:
            state.check_auth(request)
            return JSONResponse(await asyncio.to_thread(_build_room))

        async def handle_state(request: Request) -> Response:
            state.check_auth(request)
            data = await asyncio.to_thread(lambda: (state.summary().get("sections") or {}).get("newsroom") or {})
            return JSONResponse(data)

        return [
            Route("/ext/newsroom/app.html", handle_app, methods=["GET"]),
            Route("/ext/newsroom/assets/{path:path}", handle_asset, methods=["GET"]),
            Route("/ext/newsroom/room", handle_room, methods=["GET"]),
            Route("/ext/newsroom/state", handle_state, methods=["GET"]),
        ]


__all__ = [
    "NewsroomExtension",
    "SPEC_CATALOG",
    "validate_ui_spec",
    "audit_front_page_spec",
    "build_room_snapshot",
    "format_room_markdown",
]

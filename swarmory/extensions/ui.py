"""Review Interface extension (`ui`): grounded swarm facts + versioned human review interfaces with team isolation."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.git import commit_error_refusal, run_git
from swarmory.extensions.view import TeamScopedExtension, scope_team
from swarmory.paths import check_path

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
FACT_KINDS = ("metric", "finding", "decision", "risk", "artifact")
REVIEW_STATUSES = ("live", "needs_review", "decision", "final")
ATTENTION_STATUSES = frozenset({"needs_review", "decision", "final"})
MAX_INLINE_BODY_BYTES = 16384
MAX_HISTORY_PER_SLUG = 32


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


def read_interface_content(item: dict[str, Any], store_path: Path | None, max_bytes: int = 262144) -> str:
    """Return inline body or read `<commit>:<path>` from `store_path`."""
    if item.get("body"):
        return str(item["body"])
    path, commit = item.get("path"), item.get("commit")
    if path and commit and store_path is not None and (sp := Path(store_path)).is_dir():
        text, err = _read_git_blob_checked(sp, str(commit), str(path), int(max_bytes))
        if err is None and text is not None:
            return text
    return ""


class _TeamUI:
    def __init__(self) -> None:
        self.interfaces: dict[str, dict[str, Any]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.pinned: str | None = None


class UIExtension(TeamScopedExtension[_TeamUI]):
    """Grounded swarm facts (`ui.fact`) and versioned human Review Interfaces (`ui.publish`)."""

    name = "ui"
    needs: tuple[str, ...] = ()

    def __init__(
        self,
        max_interfaces: int = 32,
        max_facts: int = 128,
        max_bytes: int = 262144,
        store_path: str | Path | None = None,
    ) -> None:
        super().__init__(_TeamUI)
        self.max_interfaces = max(1, int(max_interfaces))
        self.max_facts = max(1, int(max_facts))
        self.max_bytes = max(1, int(max_bytes))
        self._store_path: Path | None = Path(store_path) if store_path else None
        self.actions = {
            "ui.fact": {
                "id": ("str", 64),
                "kind": ("enum", FACT_KINDS),
                "label": ("str", 120),
                "value": ("str", 400),
                "detail": ("opt", ("str", 2000)),
                "source": ("opt", ("str", 256)),
            },
            "ui.publish": {
                "slug": ("str", 64),
                "title": ("str", 120),
                "format": ("enum", ("html", "markdown")),
                "status": ("opt", ("enum", REVIEW_STATUSES)),
                "summary": ("opt", ("str", 300)),
                "body": ("opt", ("str", MAX_INLINE_BODY_BYTES)),
                "path": ("opt", ("str", 256)),
                "commit": ("opt", ("str", 40)),
                "pin": ("opt", ("bool",)),
            },
        }

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind == "a.ui.fact":
            b = act.body
            fid = b["id"]
            if not SLUG_RE.match(fid):
                return Refusal("bad_schema", f"invalid fact id {fid!r}; use lowercase [a-z0-9][a-z0-9_-]*")
            st = self._team(act.team)
            if (prev := st.facts.get(fid)) is not None:
                if (
                    prev.get("kind") == b["kind"]
                    and prev.get("label") == b["label"]
                    and prev.get("value") == b["value"]
                    and (prev.get("detail") or None) == (b.get("detail") or None)
                    and (prev.get("source") or None) == (b.get("source") or None)
                ):
                    return Refusal("no_change", f"fact {fid!r} is unchanged from v{prev['version']}", 409)
            elif len(st.facts) >= self.max_facts:
                return Refusal("too_many_facts", f"team reached max facts ({self.max_facts})", 429)
            return None

        if act.kind != "a.ui.publish":
            return None
        body = act.body
        slug = body["slug"]
        if not SLUG_RE.match(slug):
            return Refusal("bad_schema", f"invalid review interface slug {slug!r}; use lowercase [a-z0-9][a-z0-9_-]*")
        if bool(body.get("body")) == bool(body.get("path")):
            return Refusal("bad_schema", "provide exactly one of body or path")
        st = self._team(act.team)
        if slug not in st.interfaces and len(st.interfaces) >= self.max_interfaces:
            return Refusal("too_many_interfaces", f"team reached max review interfaces ({self.max_interfaces})", 429)
        new_content = str(body.get("body") or "")
        store_path: Path | None = self._store_path
        if body.get("path"):
            if not view.has_ext("git"):
                return Refusal("no_git", "path requires git extension")
            try:
                check_path(body["path"])
            except Refusal as ref:
                return ref
            git_ext = view.ext("git")
            if getattr(git_ext, "_store_path", None) is None or not git_ext.store_path.is_dir():
                return Refusal("no_git", "git store is not initialized")
            store_path = git_ext.store_path
            sha, err = git_ext.resolve_agent_commit(act.by, body.get("commit"), team=act.team, fallback_to_branch=True)
            if sha is None:
                return commit_error_refusal(err, body.get("commit"), act.by)
            blob_txt, blob_err = _read_git_blob_checked(store_path, sha, body["path"], self.max_bytes)
            if blob_err is not None:
                return blob_err
            new_content = blob_txt or ""
        if (prev := st.interfaces.get(slug)) is not None:
            if store_path is None and view.has_ext("git"):
                store_path = getattr(view.ext("git"), "_store_path", None)
            new_status = body.get("status") or "live"
            prev_content = read_interface_content(prev, store_path, self.max_bytes)
            if (
                prev_content == new_content
                and prev.get("title") == body["title"]
                and prev.get("format") == body["format"]
                and (prev.get("status") or "live") == new_status
                and (body.get("pin") is not True or st.pinned == slug)
            ):
                return Refusal("no_change", f"review interface {slug!r} is unchanged from v{prev['version']}", 409)
        return None

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind == "a.ui.fact":
            b = ev.body
            return [
                EmittedEvent(
                    kind="ui.fact_recorded",
                    key=f"ui-fact:{ev.seq}",
                    team=ev.team,
                    on=ev.seq,
                    body={
                        "id": b["id"], "kind": b["kind"], "label": b["label"], "value": b["value"],
                        "detail": b.get("detail"), "source": b.get("source"), "by": ev.by,
                    },
                )
            ]

        if ev.kind != "a.ui.publish":
            return []
        body = ev.body
        commit: str | None = None
        if view.has_ext("git"):
            git_ext = view.ext("git")
            if getattr(git_ext, "_store_path", None) is not None:
                self._store_path = git_ext.store_path
            if body.get("path"):
                commit, _ = git_ext.resolve_agent_commit(ev.by, body.get("commit"), team=ev.team, fallback_to_branch=True)
        elif body.get("path"):
            commit = body.get("commit")
        return [
            EmittedEvent(
                kind="ui.published",
                key=f"ui-pub:{ev.seq}",
                team=ev.team,
                on=ev.seq,
                body={
                    "slug": body["slug"], "title": body["title"], "format": body["format"],
                    "status": body.get("status") or "live", "summary": body.get("summary"),
                    "body": body.get("body"), "path": body.get("path"), "commit": commit,
                    "pin": body.get("pin"), "by": ev.by,
                },
            )
        ]

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind in ("a.ui.fact", "ui.fact_recorded", "a.ui.publish", "ui.published"):
            return RouteDirective(wake_topics=(), suppress_wake=True)
        return None

    def apply_event(self, ev: Event) -> None:
        if ev.kind == "ui.fact_recorded" and (fid := ev.body.get("id")):
            b, st = ev.body, self._team(ev.team)
            prev = st.facts.get(fid)
            st.facts[fid] = {
                "id": fid,
                "kind": b.get("kind") or "finding",
                "label": b.get("label") or fid,
                "value": b.get("value") or "",
                "detail": b.get("detail"),
                "source": b.get("source"),
                "version": int(prev["version"]) + 1 if prev is not None else 1,
                "seq": ev.seq,
                "ts": ev.ts,
                "by": b.get("by") or ev.by,
            }
            return

        if ev.kind != "ui.published" or not (slug := ev.body.get("slug")):
            return
        b, st = ev.body, self._team(ev.team)
        prev = st.interfaces.get(slug)
        rec = {
            "slug": slug,
            "title": b.get("title") or slug,
            "format": b.get("format") or "markdown",
            "status": b.get("status") or "live",
            "body": b.get("body"),
            "path": b.get("path"),
            "commit": b.get("commit"),
            "summary": b.get("summary"),
            "version": int(prev["version"]) + 1 if prev is not None else 1,
            "seq": ev.seq,
            "ts": ev.ts,
            "by": b.get("by") or ev.by,
        }
        st.interfaces[slug] = rec
        hist = st.history.setdefault(slug, [])
        hist.append(rec)
        if len(hist) > MAX_HISTORY_PER_SLUG:
            del hist[:-MAX_HISTORY_PER_SLUG]
        if b.get("pin") is True or st.pinned is None:
            st.pinned = slug

    def _snapshot_team(self, team: str, store_path: Path | None, compact: bool) -> dict[str, Any]:
        st = self._team(team)
        ordered = sorted(
            st.interfaces.values(),
            key=lambda p: (
                0 if p["slug"] == st.pinned else 1,
                0 if p.get("status") in ATTENTION_STATUSES else 1,
                -int(p["seq"]),
                p["slug"],
            ),
        )
        active_slug = st.pinned if st.pinned in st.interfaces else (ordered[0]["slug"] if ordered else None)
        team_tag = {"team": team} if team != "_global" else {}
        meta_ifaces = [
            {**team_tag, **{k: p.get(k) for k in ("slug", "title", "format", "status", "version", "by", "seq", "ts", "summary", "path", "commit")}}
            for p in ordered
        ]
        facts_list = [{**team_tag, **f} for f in sorted(st.facts.values(), key=lambda f: (-int(f["seq"]), f["id"]))]
        attention = sum(1 for p in ordered if p.get("status") in ATTENTION_STATUSES)
        out: dict[str, Any] = {
            "team": team,
            "count": len(meta_ifaces),
            "facts_count": len(facts_list),
            "attention_count": attention,
            "pinned": active_slug,
            "interfaces": meta_ifaces,
            "facts": facts_list,
        }
        if compact:
            return out
        full_ifaces: list[dict[str, Any]] = []
        for p in ordered:
            versions = [
                {
                    **{k: v.get(k) for k in ("version", "seq", "ts", "by", "status", "summary", "format")},
                    "content": read_interface_content(v, store_path, self.max_bytes),
                }
                for v in st.history.get(p["slug"], [p])
            ]
            content = versions[-1]["content"] if versions else read_interface_content(p, store_path, self.max_bytes)
            full_ifaces.append({
                **team_tag,
                **{k: p.get(k) for k in ("slug", "title", "format", "status", "version", "by", "seq", "ts", "summary")},
                "content": content,
                "versions": versions,
            })
        out["_interfaces"] = full_ifaces
        return out

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        store_path = self._store_path
        if store_path is None and view.has_ext("git"):
            store_path = getattr(view.ext("git"), "_store_path", None)
        compact = bool(params.get("compact"))
        target = scope_team(view, params.get("team"))
        if target is not None:
            return self._snapshot_team(target, store_path, compact)
        populated = sorted(t for t, st in self._teams.items() if t != "_global" and (st.interfaces or st.facts))
        if not populated:
            if "_global" in self._teams and (self._teams["_global"].interfaces or self._teams["_global"].facts):
                return self._snapshot_team("_global", store_path, compact)
            return {
                "count": 0, "facts_count": 0, "attention_count": 0,
                "pinned": None, "interfaces": [], "facts": [],
                **({} if compact else {"_interfaces": []}),
            }
        if len(populated) == 1:
            return self._snapshot_team(populated[0], store_path, compact)
        by_team = {t: self._snapshot_team(t, store_path, compact) for t in populated}
        combined_meta = sorted(
            ({"team": t, **im} for t in populated for im in by_team[t]["interfaces"]),
            key=lambda p: (0 if p.get("status") in ATTENTION_STATUSES else 1, -int(p["seq"]), p["team"], p["slug"]),
        )
        combined_facts = sorted(
            ({"team": t, **f} for t in populated for f in by_team[t]["facts"]),
            key=lambda f: (-int(f["seq"]), f["team"], f["id"]),
        )
        attention = sum(int(by_team[t]["attention_count"]) for t in populated)
        if compact:
            return {
                "count": len(combined_meta), "facts_count": len(combined_facts), "attention_count": attention,
                "pinned": combined_meta[0]["slug"] if combined_meta else None,
                "interfaces": combined_meta, "facts": combined_facts, "teams": by_team,
            }
        combined_full: list[dict[str, Any]] = []
        active_key: str | None = None
        for t in populated:
            pin = by_team[t].get("pinned")
            for entry in by_team[t].get("_interfaces", ()):
                scoped = f"{t}/{entry['slug']}"
                item = {**entry, "slug": scoped, "team": t}
                combined_full.append(item)
                if active_key is None and pin == entry["slug"]:
                    active_key = scoped
        combined_full.sort(key=lambda p: (0 if p.get("status") in ATTENTION_STATUSES else 1, 0 if p["slug"] == active_key else 1, -int(p["seq"]), p["slug"]))
        return {
            "count": len(combined_meta), "facts_count": len(combined_facts), "attention_count": attention,
            "pinned": active_key or (combined_full[0]["slug"] if combined_full else None),
            "interfaces": combined_meta, "facts": combined_facts,
            "_interfaces": combined_full, "teams": by_team,
        }

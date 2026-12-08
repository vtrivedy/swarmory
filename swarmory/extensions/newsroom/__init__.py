"""Standalone opt-in Newsroom extension (`newsroom`): hot-path explainability, editioned Gen UI, and Live Room Snapshots."""
from __future__ import annotations

import asyncio
import json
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
from .spec import SPEC_CATALOG, validate_ui_spec

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
FACT_KINDS = ("metric", "finding", "decision", "risk", "artifact")
INTERFACE_FORMATS = ("spec", "markdown", "html")
INTERFACE_SCOPES = ("global", "local")
REVIEW_STATUSES = ("live", "needs_review", "decision", "final")
ATTENTION_STATUSES = frozenset({"needs_review", "decision", "final"})
MAX_INLINE_BODY_BYTES = 65536
MAX_HISTORY_PER_SLUG = 32

_SILENT_NEWSROOM_KINDS = frozenset({
    "a.newsroom.publish",
    "newsroom.published",
    "a.newsroom.fact",
    "newsroom.fact_recorded",
})
_EDITOR_WAKE_KINDS = frozenset({
    "git.landed",
    "git.conflict",
    "a.issues.open",
    "a.issues.close",
})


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


class NewsroomExtension(BaseExtension):
    """Opt-in Newsroom extension: grounded facts, versioned Global/Local Review pages, editor routing, and epilogue."""

    name = "newsroom"
    needs: tuple[str, ...] = ()
    offline_replay = True
    team_scoped = False

    def __init__(
        self,
        editor: str = "editor",
        epilogue_seconds: float = 300.0,
        cooldown_ticks: int = 2,
        max_interfaces: int = 32,
        max_facts: int = 128,
        max_bytes: int = 262144,
        store_path: str | Path | None = None,
        **_ignored: Any,
    ) -> None:
        self.editor = str(editor or "editor")
        self._epilogue_seconds = max(0.0, float(epilogue_seconds))
        self.cooldown_ticks = max(0, int(cooldown_ticks))
        self.max_interfaces = max(1, int(max_interfaces))
        self.max_facts = max(1, int(max_facts))
        self.max_bytes = max(1, int(max_bytes))
        self._store_path: Path | None = Path(store_path) if store_path else None

        self._interfaces: dict[str, dict[str, Any]] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._facts: dict[str, dict[str, Any]] = {}
        self._pinned: str | None = None

        self._editors: set[str] = set()
        self._last_editor_tick: dict[str, int] = {}
        self._last_editor_seq: dict[str, int] = {}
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

    def _is_editor(self, agent: str | dict[str, Any], view_or_rt: Any = None) -> bool:
        if isinstance(agent, dict):
            name = str(agent.get("name") or "")
            if name == self.editor or agent.get("role") == "editor":
                return True
        else:
            name = str(agent or "")
            if name == self.editor:
                return True
        if not name:
            return False
        if name in self._editors:
            return True
        if view_or_rt is not None:
            role_fn = getattr(view_or_rt, "agent_role", None)
            if callable(role_fn) and role_fn(name) == "editor":
                return True
            rt = getattr(view_or_rt, "_rt", view_or_rt)
            agents_map = getattr(rt, "agents", None) or getattr(view_or_rt, "_agents", None)
            if isinstance(agents_map, dict):
                info = agents_map.get(name)
                if isinstance(info, dict) and info.get("role") == "editor":
                    return True
        return False

    def _editor_names(self, view_or_rt: Any) -> set[str]:
        out: set[str] = set()
        rt = getattr(view_or_rt, "_rt", view_or_rt)
        agents_map = getattr(rt, "agents", None) or getattr(view_or_rt, "_agents", None)
        if isinstance(agents_map, dict):
            for name, info in agents_map.items():
                if name == self.editor or (isinstance(info, dict) and info.get("role") == "editor"):
                    out.add(str(name))
            return out
        for name in (getattr(view_or_rt, "agents", None) or ()):
            if self._is_editor(str(name), view_or_rt):
                out.add(str(name))
        return out

    def _resolve_store_path(self, view: RunView) -> Path | None:
        if self._store_path is not None:
            return self._store_path
        if view.has_ext("git"):
            if sp := getattr(view.ext("git"), "_store_path", None):
                return Path(sp)
        if view.has_ext("ui"):
            if sp := getattr(view.ext("ui"), "_store_path", None):
                return Path(sp)
        rt = getattr(view, "_rt", None)
        if rt is not None and (cand := Path(rt.folder) / "store.git").is_dir():
            return cand
        return None

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if self._is_editor(act.by, view):
            if view.is_isolated and not act.kind.startswith("a.newsroom."):
                return Refusal("unauthorized_action", "isolated editor may only run newsroom actions", 403)
            if act.kind in ("a.issues.open", "a.issues.claim", "a.issues.claim_next", "a.issues.close", "a.issues.reopen", "a.issues.release"):
                return Refusal("unauthorized_action", "editor observes and comments but cannot open, claim, or close issues", 403)

        if act.kind == "a.newsroom.fact":
            b = act.body
            fid = b["id"]
            if not SLUG_RE.match(fid):
                return Refusal("bad_schema", f"invalid fact id {fid!r}; use lowercase [a-z0-9][a-z0-9_-]*")
            if b.get("beat") and not SLUG_RE.match(b["beat"]):
                return Refusal("bad_schema", f"invalid beat slug {b['beat']!r}")
            if (prev := self._facts.get(fid)) is not None:
                if (
                    prev.get("kind") == b["kind"]
                    and prev.get("label") == b["label"]
                    and prev.get("value") == b["value"]
                    and (prev.get("detail") or None) == (b.get("detail") or None)
                    and (prev.get("source") or None) == (b.get("source") or None)
                    and (prev.get("beat") or None) == (b.get("beat") or None)
                ):
                    return Refusal("no_change", f"fact {fid!r} is unchanged from v{prev['version']}", 409)
            elif len(self._facts) >= self.max_facts:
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

        if slug not in self._interfaces and len(self._interfaces) >= self.max_interfaces:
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

        if body["format"] == "spec":
            try:
                parsed_spec = json.loads(new_content)
            except ValueError as exc:
                return Refusal("bad_schema", f"spec JSON parse error: {exc}")
            if err := validate_ui_spec(parsed_spec):
                return Refusal("bad_schema", f"invalid UI spec: {err}")

        if (prev := self._interfaces.get(slug)) is not None:
            new_status = body.get("status") or "live"
            prev_content = _read_edition_content(prev, store_path, self.max_bytes)
            if (
                prev_content == new_content
                and prev.get("title") == body["title"]
                and prev.get("format") == body["format"]
                and (prev.get("scope") or "global") == scope
                and (prev.get("beat") or None) == (body.get("beat") or None)
                and (prev.get("status") or "live") == new_status
                and (body.get("pin") is not True or self._pinned == slug)
            ):
                return Refusal("no_change", f"edition {slug!r} is unchanged from v{prev['version']}", 409)
        return None

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind == "a.newsroom.fact":
            b = ev.body
            prev = self._facts.get(b["id"])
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
            if getattr(git_ext, "_store_path", None) is not None:
                self._store_path = git_ext.store_path
            if body.get("path"):
                commit, _ = git_ext.resolve_agent_commit(ev.by, body.get("commit"), team=ev.team, fallback_to_branch=True)
        elif body.get("path"):
            commit = body.get("commit")

        prev = self._interfaces.get(body["slug"])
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
        elif kind == "op.add":
            ag = b.get("agent")
            if isinstance(ag, dict) and ag.get("name") and (ag["name"] == self.editor or ag.get("role") == "editor"):
                self._editors.add(str(ag["name"]))
        elif kind == "op.remove":
            if rem := b.get("agent"):
                self._editors.discard(str(rem))

        if kind == "sys.turn.end":
            ag_name = str(b.get("agent") or ev.by or "")
            if ag_name and (ag_name == self.editor or ag_name in self._editors):
                self._last_editor_tick[ag_name] = ev.tick
                self._last_editor_seq[ag_name] = ev.seq
        elif kind.startswith("a.") and ev.by and (ev.by == self.editor or ev.by in self._editors):
            self._last_editor_tick[ev.by] = ev.tick
            self._last_editor_seq[ev.by] = ev.seq

        editors_now = self._editors | {self.editor}
        if kind == "op.steer":
            targets = (ev.to,) if (ev.to and ev.to in editors_now) else tuple(editors_now) if ev.to in (None, "all") else ()
            for ed in targets:
                self._immediate_seq[ed] = ev.seq
        elif kind == "newsroom.final_edition":
            targets = (ev.to,) if (ev.to and ev.to in editors_now) else tuple(editors_now)
            for ed in targets:
                self._immediate_seq[ed] = ev.seq
        elif kind == "a.channels.send" and ev.to and ev.to in editors_now and ev.to != ev.by:
            self._immediate_seq[ev.to] = ev.seq

        if kind == "newsroom.fact_recorded" and (fid := b.get("id")):
            prev = self._facts.get(fid)
            self._facts[fid] = {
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
            }
            return

        if kind == "newsroom.published" and (slug := b.get("slug")):
            prev = self._interfaces.get(slug)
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
            }
            self._interfaces[slug] = rec
            hist = self._history.setdefault(slug, [])
            hist.append(rec)
            if len(hist) > MAX_HISTORY_PER_SLUG:
                del hist[:-MAX_HISTORY_PER_SLUG]
            if b.get("pin") is True or self._pinned is None or (scope == "global" and (self._interfaces.get(self._pinned, {}).get("scope") or "global") != "global"):
                self._pinned = slug

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        kind = ev.kind
        if kind in _SILENT_NEWSROOM_KINDS:
            return RouteDirective(wake_topics=(), suppress_wake=True)

        editors = tuple(sorted(e for e in self._editor_names(view) if e in view.agents and e != ev.by))
        if kind == "newsroom.final_edition":
            targets = (ev.to,) if (ev.to and ev.to in view.agents) else editors
            if targets:
                return RouteDirective(topics=tuple(f"agent:{e}" for e in targets), wake_topics=(), wake_agents=targets)
            return None

        if not editors or self._is_editor(ev.by, view):
            return None

        if kind == "op.steer":
            if ev.to in editors:
                return RouteDirective(wake_agents=(ev.to,))
            if ev.to in (None, "all"):
                all_topics = tuple(f"team:{t}" for t in view.teams) if view.is_isolated else ("all",)
                return RouteDirective(wake_topics=all_topics, wake_agents=editors)
            return None

        if kind == "a.channels.send":
            if ev.to in editors:
                return RouteDirective(wake_agents=(ev.to,))
            broadcast, mentions = parse_mentions(str(ev.body.get("text") or ""))
            mentioned_eds = tuple(e for e in editors if broadcast or e in mentions)
            if mentioned_eds:
                return RouteDirective(wake_agents=mentioned_eds)
            return None

        if kind in _EDITOR_WAKE_KINDS:
            topics: tuple[str, ...] | None = None
            if not view.is_isolated and ev.team:
                cross_team = any(view.team(e) != ev.team for e in editors)
                if cross_team:
                    topics = tuple(dict.fromkeys((f"team:{ev.team}", *(f"agent:{e}" for e in editors))))
            if kind == "a.issues.open":
                base_wake = (f"team:{ev.team}",) if ev.team else ("all",)
                return RouteDirective(topics=topics, wake_topics=base_wake, wake_agents=editors)
            return RouteDirective(topics=topics, wake_agents=editors)

        return None

    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None:
        if not self._is_editor(agent, view):
            return view.tick
        if view.turn(agent) == 0:
            return view.tick
        if self._immediate_seq.get(agent, 0) > self._last_editor_seq.get(agent, 0):
            return view.tick
        if self.cooldown_ticks > 0 and (last_tick := self._last_editor_tick.get(agent)) is not None:
            return max(view.tick, last_tick + self.cooldown_ticks)
        return view.tick

    def guide_section(self, agent: dict[str, Any] | str, view: RunView | None) -> str | None:
        if not self._is_editor(agent, view):
            return (
                "## Newsroom\n\n"
                f"- `@{self.editor}` maintains a live Review page for human readers; brief `@{self.editor}` (or DM `--to {self.editor}`) when milestones land, key decisions are made, or something fails.\n"
                f"- Answer follow-up questions from `@{self.editor}` concisely with real evidence; you may also log facts via `swarmory act newsroom.fact` or deep dives via `swarmory act newsroom.publish --scope local`."
            )

        inspect_bits: list[str] = []
        if view is not None and view.has_ext("git"):
            inspect_bits.append("actual files on the main branch (`git fetch origin && git show origin/main:<path>` or `git pull --rebase`)")
        if view is not None and view.has_ext("jobs"):
            inspect_bits.append("job results and logs (`swarmory read jobs`)")
        if view is not None and view.has_ext("verify"):
            inspect_bits.append("verification scores (`swarmory read verify`)")
        inspect_clause = ", ".join(inspect_bits) if inspect_bits else "actual deliverables, outputs, and shared state"
        ep_mins = max(1, int(round(self._epilogue_seconds / 60.0)))

        lines = [
            "## Newsroom Review Interface",
            "",
            "You are the **Newsroom Editor & Reporter** for this swarm, bringing **explainability into the hot path** while teammates work. The swarm runs autonomously and never blocks on humans. Your job is **clear human comprehension and honest disclosure**: inspect what the swarm actually produced, interview teammates mid-run, and publish a self-contained Global Review page plus a visual map and deep-dive Local Beats so a human opening this cold immediately understands **what was built or discovered, how it works, what evidence backs it, and what to trust**.",
            "",
            "### Theory of Mind (Build for a Reader Opening This Cold)",
            "Before and after every publish, re-read your output as a human who knows only the mission goal, not what is inside the workspace, not what internal slugs or IDs mean, and not your chat history:",
            "- **Explain substance, not just process telemetry:** Status counts (`2/2 landed`, `5/6 checks passed`) are the headline, not the whole briefing. Explain **what each deliverable or finding actually is**: what it does or measures, how it works, key design choices and parameters, and how the pieces fit together.",
            f"- **Inspect the real artifacts yourself:** The Live Room Snapshot is your index, not a substitute for reading the work. Whenever a deliverable lands or matures, and always in the Final Edition, read the {inspect_clause}. Never punt with \"I haven't inspected X\" when you can read it yourself.",
            "- **Never spin or inflate results (Alignment Rule):** Never write \"complete\", \"verified\", or \"mission accomplished\" unless deterministic evidence in the Live Room Snapshot and your own inspection prove it. Separate what you verified directly from what a teammate claimed.",
            "- **Build a map plus drill-downs so humans can explore:**",
            "  1. **Visual Map (`HtmlWidget`):** At major milestones and always in the Final Edition, include a crisp, self-contained HTML/SVG visual map (`HtmlWidget`, `height: 340..460`) showing what was produced, how the pieces fit together, and their verification state. Use clean typography, inline SVG/CSS only, and zero external network calls.",
            "  2. **Side-by-Side Breakdown (`Comparison` or `DataTable`):** Contrast deliverables or approaches cleanly (what each does, key design or config details, verified results, and open caveats).",
            "  3. **Always-Present `WorkstreamGrid` + Deep-Dive Local Beats (`--scope local`):** Never drop `WorkstreamGrid` in later or final editions, and ensure every `where_to_look` slug matches both a `WorkstreamGrid` card and a published `--scope local --format spec` Beat. Each Local Beat should stand alone: plain-English walkthrough, key decisions and why, concrete excerpts (`FileCard` where applicable), and exact verification findings.",
            "",
            "### Hot-Path Reporting Workflow",
            "1. **Start from the Live Room Snapshot, then Inspect Substance:** Every wake prompt automatically includes the **Live Room Snapshot** (deterministic repo/branch state, verification summaries, teammate activity, and exact changes since your last edition). Check `swarmory read newsroom` if you need your prior published pages, then read the real deliverables so your briefing explains substance.",
            "2. **Interview Teammates Mid-Run (Hot Path):** Actively DM (`--to <agent>`) or `@mention` teammates while they work to ask why they chose an approach over alternatives, what surprised them in the results, or what failed and why. Capture their answers in the Global Briefing and Local Beats.",
            "3. **Organize Around 2 to 6 Workstreams (Zero Dead Links):** In `WorkstreamGrid`, give each card a stable `slug` (e.g. `beat-alpha`), `title`, `status`, `metric`, `summary`, and optional `paths`/`channel`/`tags` so the viewer links that card to live files, commits, issues, and discussion, and publish a matching `--slug beat-alpha --scope local --format spec` deep dive.",
            "4. **Label Provenance Honestly in `KPIStrip`:** On each KPI item, set `provenance` to `verified` | `on_main` | `branch_only` | `claimed` | `attention`.",
            "5. **Declarative `--format spec` (10-Component Catalog):**",
            "   - Publish the Global Front Page with `--slug overview --scope global --format spec --pin --body-file /tmp/overview.json`. Example structure:",
            "   ```json",
            '   {"version":1,"root":"page","elements":{"page":{"type":"Stack","props":{"gap":20},"children":["hero","kpis","map","comp","workstreams","risks"]},"hero":{"type":"Headline","props":{"problem":"1-sentence mission goal and constraints.","title":"Honest bottom line right now","thesis":"2-3 plain sentences explaining what was built or discovered, what is verified, and any real gaps.","status":"leading","where_to_look":[{"label":"Workstream A","slug":"beat-a","why":"What it is and why to inspect it."}]}},"kpis":{"type":"KPIStrip","props":{"items":[{"label":"Deliverables landed","value":"2 of 2","provenance":"on_main","detail":"Brief verified detail"}]}},"map":{"type":"HtmlWidget","props":{"title":"Map of the Work","takeaway":"How the deliverables, architecture, and evidence fit together.","height":360,"html":"<div style=\\"font-family:system-ui;padding:16px\\">...clean inline SVG/HTML diagram...</div>"}},"comp":{"type":"Comparison","props":{"title":"Deliverables at a Glance","columns":["Workstream A","Workstream B"],"rows":[{"label":"What it does","values":["...","..."]},{"label":"Key design and config","values":["...","..."]},{"label":"Evidence and status","values":["...","..."]}]}},"workstreams":{"type":"WorkstreamGrid","props":{"title":"Explore Each Workstream","items":[{"slug":"beat-a","title":"Workstream A","status":"done","metric":"Key verified metric","paths":["src/module_a/"],"summary":"Plain-English explanation of what it does, how it works, and verification state."}]}},"risks":{"type":"Callout","props":{"tone":"warn","title":"Open Gaps and Caveats","text":"Honest statement of anything unverified, incomplete, or risky."}}}}',
            "   ```",
            "   - Allowed components (10): `Stack`, `Headline`, `KPIStrip` (`items` with `label`, `value`, `provenance?`, `detail?`), `HtmlWidget` (`title`, `takeaway`, `html` or `path`, `height`), `Comparison` (`columns`, `rows: [{label, values}]`), `WorkstreamGrid` (`items` with `slug`, `title`, `status`, `metric`, `summary`, `channel?`, `tags?`, `paths?`), `DataTable` (`columns`, `rows: [{key: val}]`), `FileCard` (`path`, `title`, `takeaway`, `max_lines?`), `Markdown` (`text` — not `content`), `Callout` (`tone`: `info|ok|warn|bad` — not `kind`, `text`).",
            f"   - **Cadence:** Publish a crisp Opening Edition on Turn 1, update as real work lands (reading new artifacts and interviewing teammates), and use the {ep_mins}-minute Final Edition epilogue to inspect the frozen deliverables deeply and publish both per-workstream Local Beats (`--scope local`) and the Final Global Briefing (`--status final`).",
            "6. **Commands:**",
            '   - Publish page: `swarmory act newsroom.publish --slug overview --title "<Title>" --format spec|markdown|html --scope global|local --status live|needs_review|decision|final --summary "<1-line takeaway>" --delta "<what changed>" --body-file <local-file> [--pin]`',
            '   - Record verified fact: `swarmory act newsroom.fact --id <slug> --kind metric|finding|decision|risk|artifact --label "<Label>" --value "<Value>" [--beat <slug>] [--detail "..."] [--source "commit:<sha>"]`',
        ]
        return "\n".join(lines)

    def _collect_sibling_room_summaries(self, rt: Any, view: RunView) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for ename, ext in rt.exts.by_name.items():
            if ename == self.name:
                continue
            fn = getattr(ext, "room_summary", None)
            if callable(fn):
                try:
                    block = fn(view)
                    if isinstance(block, dict) and block:
                        out[ename] = block
                except Exception:
                    pass
        return out

    def inbox_context(self, agent: str, view: RunView) -> str | None:
        if not self._is_editor(agent, view):
            return None
        rt = getattr(view, "_rt", None)
        if rt is None:
            return None
        ctx_view = view if view.is_isolated else rt.view()
        sections: dict[str, Any] = {}
        for ename, ext in rt.exts.by_name.items():
            fn = getattr(ext, "read_state", None)
            if callable(fn):
                try:
                    snap = fn({}, ctx_view)
                    if isinstance(snap, dict):
                        sections[ename] = snap
                except Exception:
                    pass
        vis_names = set(ctx_view.agents)
        agents_out = [
            {
                "name": name,
                "role": info.get("role"),
                "state": rt.agent_states.get(name, "waiting"),
                "turn": rt.display_turn(name) if callable(getattr(rt, "display_turn", None)) else int(rt.turns.get(name, 0)),
            }
            for name, info in sorted(rt.agents.items())
            if name in vis_names
        ]
        summary = {
            "tick": int(rt.tick),
            "last_seq": int(rt.log.last_seq()),
            "ended": bool(rt.ended),
            "agents": agents_out,
            "sections": sections,
        }
        evs = [e.to_dict() for e in rt.log.iter_events(after=0, limit=5000)]
        ext_summaries = self._collect_sibling_room_summaries(rt, ctx_view)
        snap = build_room_snapshot(Path(rt.folder), summary, evs, ext_summaries=ext_summaries or None)
        return format_room_markdown(snap)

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
        inspect_steps: list[str] = []
        if "git" in rt.exts.by_name:
            inspect_steps.append("inspect the actual delivered files on the main branch (`git fetch origin && git show origin/main:<path>`)")
        if "jobs" in rt.exts.by_name:
            inspect_steps.append("read any unread job results and logs (`swarmory read jobs`)")
        if "verify" in rt.exts.by_name:
            inspect_steps.append("check verification scores (`swarmory read verify`)")
        inspect_line = " and ".join(inspect_steps) if inspect_steps else "inspect the actual deliverables and shared state"
        mins = max(1, int(round(self._epilogue_seconds / 60.0)))

        for ed_name in editors:
            rt.append(
                "ext:newsroom",
                "newsroom.final_edition",
                {
                    "text": (
                        f"FINAL EDITION ({mins} min epilogue): All other agents have stopped and the workspace is frozen. "
                        "Use this window to build a self-contained Final Review page for a human opening this cold:\n"
                        f"1. {inspect_line[0].upper() + inspect_line[1:]} so you explain the real substance (what was built or discovered, how it works, key design choices and parameters), not just counts.\n"
                        "2. Publish one self-contained Local Beat (`swarmory act newsroom.publish --slug <workstream-slug> --scope local --format spec ...`) per major workstream with a plain-English walkthrough, concrete excerpts (`FileCard` where applicable), and exact verification findings.\n"
                        "3. Publish your definitive Global Briefing (`swarmory act newsroom.publish --slug overview --scope global --format spec --status final --pin ...`) with: `Headline` (with `where_to_look` pointing to your real Local Beat slugs), `KPIStrip` (honest provenance), a visual `HtmlWidget` map of the work (inline SVG/HTML diagram), a side-by-side `Comparison` or `DataTable`, clickable `WorkstreamGrid` (with `paths`), and a `Callout` with honest caveats.\n"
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
        ordered = sorted(
            self._interfaces.values(),
            key=lambda p: (
                0 if p["slug"] == self._pinned else 1,
                0 if (p.get("scope") or "global") == "global" else 1,
                0 if p.get("status") in ATTENTION_STATUSES else 1,
                -int(p["seq"]),
                p["slug"],
            ),
        )
        pinned = self._pinned if self._pinned in self._interfaces else (ordered[0]["slug"] if ordered else None)
        meta_keys = ("slug", "title", "format", "scope", "beat", "status", "version", "by", "seq", "ts", "summary", "delta", "path", "commit")
        meta_ifaces = [{k: p.get(k) for k in meta_keys} for p in ordered]
        facts = sorted(self._facts.values(), key=lambda f: (-int(f["seq"]), f["id"]))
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
                    for v in self._history.get(p["slug"], [p])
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
            "count": len(ordered),
            "facts_count": len(facts),
            "attention_count": attention,
            "pinned": pinned,
            "interfaces": meta_ifaces,
            "facts": facts,
        }
        if not compact:
            out["_interfaces"] = ifaces
        return out

    def viewer_routes(self, state: Any) -> list[Any]:
        from starlette.requests import Request
        from starlette.responses import HTMLResponse, JSONResponse, Response
        from starlette.routing import Route

        html_path = Path(__file__).with_name("review.html")

        async def handle_app(_request: Request) -> Response:
            if not html_path.is_file():
                return HTMLResponse("<h1>Newsroom Review UI not found</h1>", status_code=404)
            return HTMLResponse(await asyncio.to_thread(html_path.read_text, encoding="utf-8"))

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
                ext_summaries = self._collect_sibling_room_summaries(state.runtime, state.runtime.view())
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
            Route("/ext/newsroom/room", handle_room, methods=["GET"]),
            Route("/ext/newsroom/state", handle_state, methods=["GET"]),
        ]


__all__ = [
    "NewsroomExtension",
    "SPEC_CATALOG",
    "validate_ui_spec",
    "build_room_snapshot",
    "format_room_markdown",
]

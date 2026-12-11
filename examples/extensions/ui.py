"""Review Interface example extension (`ui`): grounded swarm facts + versioned inline Review Interfaces (zero git I/O)."""
from __future__ import annotations

import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.view import TeamScopedExtension, scope_team

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
FACT_KINDS = ("metric", "finding", "decision", "risk", "artifact")
REVIEW_STATUSES = ("live", "needs_review", "decision", "final")
ATTENTION_STATUSES = frozenset({"needs_review", "decision", "final"})
MAX_HISTORY_PER_SLUG = 32


class _TeamUI:
    def __init__(self) -> None:
        self.interfaces: dict[str, dict[str, Any]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.pinned: str | None = None


class UIExtension(TeamScopedExtension[_TeamUI]):
    """Pure event-sourced swarm facts (`ui.fact`) and inline Review Interfaces (`ui.publish`)."""

    name = "ui"
    needs: tuple[str, ...] = ()

    def __init__(
        self,
        max_interfaces: int = 32,
        max_facts: int = 128,
        max_bytes: int = 65536,
    ) -> None:
        super().__init__(_TeamUI)
        self.max_interfaces = max(1, int(max_interfaces))
        self.max_facts = max(1, int(max_facts))
        self.max_bytes = max(1, int(max_bytes))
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
                "body": ("str", self.max_bytes),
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
        content = str(body.get("body") or "")
        if not content:
            return Refusal("bad_schema", "body must be non-empty")
        st = self._team(act.team)
        if slug not in st.interfaces and len(st.interfaces) >= self.max_interfaces:
            return Refusal("too_many_interfaces", f"team reached max review interfaces ({self.max_interfaces})", 429)
        if (prev := st.interfaces.get(slug)) is not None:
            new_status = body.get("status") or "live"
            if (
                str(prev.get("body") or "") == content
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
        if ev.kind == "a.ui.publish":
            b = ev.body
            return [
                EmittedEvent(
                    kind="ui.published",
                    key=f"ui-pub:{ev.seq}",
                    team=ev.team,
                    on=ev.seq,
                    body={
                        "slug": b["slug"], "title": b["title"], "format": b["format"],
                        "status": b.get("status") or "live", "summary": b.get("summary"),
                        "body": b["body"], "pin": b.get("pin"), "by": ev.by,
                    },
                )
            ]
        return []

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind in ("a.ui.fact", "ui.fact_recorded", "a.ui.publish", "ui.published"):
            return RouteDirective(wake_topics=(), suppress_wake=True)
        return None

    def apply_event(self, ev: Event) -> None:
        if ev.kind == "ui.fact_recorded" and (fid := ev.body.get("id")):
            b, st = ev.body, self._team(ev.team)
            prev = st.facts.get(fid)
            st.facts[fid] = {
                "id": fid, "kind": b.get("kind") or "finding", "label": b.get("label") or fid,
                "value": b.get("value") or "", "detail": b.get("detail"), "source": b.get("source"),
                "version": int(prev["version"]) + 1 if prev is not None else 1,
                "seq": ev.seq, "ts": ev.ts, "by": b.get("by") or ev.by,
            }
            return

        if ev.kind != "ui.published" or not (slug := ev.body.get("slug")):
            return
        b, st = ev.body, self._team(ev.team)
        prev = st.interfaces.get(slug)
        rec = {
            "slug": slug, "title": b.get("title") or slug, "format": b.get("format") or "markdown",
            "status": b.get("status") or "live", "body": str(b.get("body") or ""),
            "summary": b.get("summary"), "version": int(prev["version"]) + 1 if prev is not None else 1,
            "seq": ev.seq, "ts": ev.ts, "by": b.get("by") or ev.by,
        }
        st.interfaces[slug] = rec
        hist = st.history.setdefault(slug, [])
        hist.append(rec)
        if len(hist) > MAX_HISTORY_PER_SLUG:
            del hist[:-MAX_HISTORY_PER_SLUG]
        if b.get("pin") is True or st.pinned is None:
            st.pinned = slug

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        return "\n".join([
            "## Review Interface",
            "",
            "- Inspect verified facts and published interfaces: `swarmory read ui`.",
            '- Record a fact: `swarmory act ui.fact --id <slug> --kind metric|finding|decision|risk|artifact --label "<Label>" --value "<Value>" [--detail "..."] [--source "..."]`',
            '- Publish an interface: `swarmory act ui.publish --slug review --title "<Title>" --format html|markdown --status live|needs_review|decision|final --body "..." [--summary "..."] [--pin]`',
        ])

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        n_if, n_f = state.get("count", 0), state.get("facts_count", 0)
        if not n_if and not n_f:
            return None
        return f"ui: {n_if} interface(s), {n_f} fact(s)"

    def _snapshot_team(self, team: str, compact: bool) -> dict[str, Any]:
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
            {**team_tag, **{k: p.get(k) for k in ("slug", "title", "format", "status", "version", "by", "seq", "ts", "summary")}}
            for p in ordered
        ]
        facts_list = [{**team_tag, **f} for f in sorted(st.facts.values(), key=lambda f: (-int(f["seq"]), f["id"]))]
        attention = sum(1 for p in ordered if p.get("status") in ATTENTION_STATUSES)
        out: dict[str, Any] = {
            "team": team, "count": len(meta_ifaces), "facts_count": len(facts_list),
            "attention_count": attention, "pinned": active_slug,
            "interfaces": meta_ifaces, "facts": facts_list,
        }
        if compact:
            return out
        full_ifaces: list[dict[str, Any]] = []
        for p in ordered:
            versions = [
                {**{k: v.get(k) for k in ("version", "seq", "ts", "by", "status", "summary", "format")}, "content": str(v.get("body") or "")}
                for v in st.history.get(p["slug"], [p])
            ]
            full_ifaces.append({
                **team_tag,
                **{k: p.get(k) for k in ("slug", "title", "format", "status", "version", "by", "seq", "ts", "summary")},
                "content": str(p.get("body") or ""),
                "versions": versions,
            })
        out["_interfaces"] = full_ifaces
        return out

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        compact = bool(params.get("compact"))
        target = scope_team(view, params.get("team"))
        if target is not None:
            return self._snapshot_team(target, compact)
        populated = sorted(t for t, st in self._teams.items() if t != "_global" and (st.interfaces or st.facts))
        if not populated:
            if "_global" in self._teams and (self._teams["_global"].interfaces or self._teams["_global"].facts):
                return self._snapshot_team("_global", compact)
            return {
                "count": 0, "facts_count": 0, "attention_count": 0,
                "pinned": None, "interfaces": [], "facts": [],
                **({} if compact else {"_interfaces": []}),
            }
        if len(populated) == 1:
            return self._snapshot_team(populated[0], compact)
        by_team = {t: self._snapshot_team(t, compact) for t in populated}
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
                combined_full.append({**entry, "slug": scoped, "team": t})
                if active_key is None and pin == entry["slug"]:
                    active_key = scoped
        combined_full.sort(key=lambda p: (0 if p.get("status") in ATTENTION_STATUSES else 1, 0 if p["slug"] == active_key else 1, -int(p["seq"]), p["slug"]))
        return {
            "count": len(combined_meta), "facts_count": len(combined_facts), "attention_count": attention,
            "pinned": active_key or (combined_full[0]["slug"] if combined_full else None),
            "interfaces": combined_meta, "facts": combined_facts,
            "_interfaces": combined_full, "teams": by_team,
        }

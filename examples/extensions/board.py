"""Findings Board: append-only team-scoped findings/metrics store for cross-agent knowledge sharing."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from swarmory.core import Act, Event, Refusal, RouteDirective, RunView, TeamScopedExtension, flag


@dataclass
class _TeamBoard:
    entries: list[dict[str, Any]] = field(default_factory=list)
    latest: dict[str, dict[str, Any]] = field(default_factory=dict)
    total: int = 0


class BoardExtension(TeamScopedExtension[_TeamBoard]):
    """Quiet-by-default structured findings/metrics board (`board.publish` / `read_board`)."""

    name = "board"
    replay_fields = ("max_entries",)
    needs: tuple[str, ...] = ()
    read_tool = {
        "name": "read_board",
        "description": "Read published findings and metrics from the team findings board.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "topic": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
        },
    }

    def __init__(self, max_entries: int = 200, max_bytes: int = 2048) -> None:
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(64, int(max_bytes))
        super().__init__(_TeamBoard)
        self.actions = {
            "board.publish": {
                "topic": ("str", 64),
                "summary": ("str", self.max_bytes),
                "metrics": ("opt", ("str", 512)),
                "commit": ("opt", ("str", 64)),
            },
        }

    def apply_event(self, ev: Event) -> None:
        if ev.kind != "a.board.publish":
            return
        st = self._team(ev.team or "default")
        rec = {
            "seq": ev.seq,
            "ts": ev.ts,
            "by": ev.by,
            "topic": ev.body["topic"],
            "summary": ev.body["summary"],
            "metrics": ev.body.get("metrics"),
            "commit": ev.body.get("commit"),
        }
        st.total += 1
        st.entries.append(rec)
        if len(st.entries) > self.max_entries:
            del st.entries[:-self.max_entries]
        st.latest[rec["topic"]] = rec

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.board.publish":
            return None
        if not (act.body.get("topic") or "").strip():
            return Refusal("bad_schema", "board topic must be non-empty")
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind != "a.board.publish":
            return None
        topics = (f"team:{ev.team}",) if ev.team else ("all",)
        return RouteDirective(topics=topics, wake_topics=(), wake_agents=(), suppress_wake=True)

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        if not view.can_act(agent["name"], "board.publish"):
            return ""
        return (
            "## Findings Board\n\n"
            "- Record verified hypotheses, metrics, and commits with `publish_finding(topic, summary, metrics?, commit?)`.\n"
            "- Inspect prior team findings with `read_board(topic?, limit?)`."
        )

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        total = int(state.get("total") or 0)
        if not total:
            return None
        return f"board: {total} findings ({len(state.get('latest') or {})} topics)"

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        topic_flt = (params.get("topic") or "").strip() or None
        limit = max(1, min(200, int(params.get("limit") or 50)))
        compact = flag(params, "compact")
        if target_team is not None:
            return self._snapshot_team(target_team, topic_flt, limit, compact)
        return {"teams": {t: self._snapshot_team(t, topic_flt, limit, compact) for t in teams}}

    def _snapshot_team(self, team: str, topic_flt: str | None, limit: int, compact: bool) -> dict[str, Any]:
        st = self._team(team)
        items = [e for e in st.entries if e["topic"] == topic_flt] if topic_flt else st.entries
        recent = items[-limit:]
        if compact:
            recent = [{"seq": e["seq"], "by": e["by"], "topic": e["topic"], "summary": e["summary"][:160], "metrics": e["metrics"]} for e in recent]
        latest = {k: v for k, v in st.latest.items() if (topic_flt is None or k == topic_flt)}
        return {"team": team, "total": st.total, "entries": recent, "latest": latest}

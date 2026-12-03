"""Wake extension: O(1) targeted wakes (thread replies, @mentions, wake channels, unblocked issues) + cadence pacing."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, Event, RouteDirective, RunView
from swarmory.extensions.view import agents_in_team, scope_team

_QUIET_KINDS = frozenset({
    "git.push", "a.git.land", "a.verify.submit", "a.jobs.run", "a.jobs.cancel", "jobs.started",
    "a.ui.fact", "ui.fact_recorded", "a.ui.publish", "ui.published",
    "a.issues.claim", "a.issues.claim_next", "a.issues.close", "a.issues.release", "a.issues.reopen",
})
_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)


class WakeExtension(BaseExtension):
    """Targeted wake routing for thread replies, @mentions, wake channels, unblocked issues, and cadence pacing."""

    name = "wake"
    needs: tuple[str, ...] = ()
    team_scoped = True

    def __init__(
        self,
        settle_ticks: int = 0,
        cooldown_ticks: int = 0,
        max_turns: int = 0,
        wake_channels: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.settle_ticks = max(0, int(settle_ticks))
        self.cooldown_ticks = max(0, int(cooldown_ticks))
        self.max_turns = max(0, int(max_turns))
        self.wake_channels = frozenset(wake_channels)
        self._last_turn_tick: dict[str, int] = {}
        self._last_event_tick_by_team: dict[str, int] = {}

    def apply_event(self, ev: Event) -> None:
        if ev.kind == "sys.turn.end":
            if agent := (ev.body.get("agent") or ev.by):
                self._last_turn_tick[agent] = ev.tick
        elif ev.kind.startswith("a.") and ev.by:
            self._last_turn_tick[ev.by] = ev.tick
        if ev.team is not None and not ev.kind.startswith("sys."):
            self._last_event_tick_by_team[ev.team] = ev.tick

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        kind, team = ev.kind, ev.team
        if kind in _QUIET_KINDS:
            return _SILENT
        if kind in ("issues.unblocked", "issues.lease_expired"):
            return RouteDirective(wake_topics=(f"team:{team}",) if team else ("all",))

        team_agents = agents_in_team(view, team)

        if kind == "a.issues.comment":
            if (iss_ext := view.ext("issues")) is not None and (iss := iss_ext.state_for(team).issues.get(ev.body.get("id", ""))):
                targets = tuple(sorted({a for a in (iss.get("author"), iss.get("assignee")) if a and a != ev.by and a in team_agents}))
                if targets:
                    return RouteDirective(wake_topics=(), wake_agents=targets)
            return _SILENT

        if kind == "a.review.ask":
            peers = tuple(a for a in team_agents if a != ev.by)
            return RouteDirective(wake_topics=(), wake_agents=peers) if peers else _SILENT

        if kind == "a.review.submit":
            if (rev_ext := view.ext("review")) is not None:
                author = rev_ext.commit_author(ev.body.get("commit", ""), team)
                if author and author != ev.by and author in team_agents:
                    return RouteDirective(wake_topics=(), wake_agents=(author,))
            return _SILENT

        if kind in ("git.landed", "git.conflict", "verify.score"):
            if kind == "verify.score" and ev.body.get("private"):
                return _SILENT
            author = ev.body.get("by")
            return RouteDirective(wake_topics=(), wake_agents=(author,)) if (author and author in team_agents) else _SILENT

        if kind == "a.channels.send" and self.wake_channels:
            cname = ev.body.get("channel") or "general"
            if cname in self.wake_channels and (ch_ext := view.ext("channels")) is not None:
                members = ch_ext._members_of(ch_ext.state_for(team or "default"), cname, team_agents)
                if targets := tuple(sorted(a for a in members if a != ev.by)):
                    return RouteDirective(wake_topics=(), wake_agents=targets, suppress_wake=False)
        return None

    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None:
        if self.max_turns and view.turn(agent) >= self.max_turns:
            return None
        base = view.tick
        if self.cooldown_ticks > 0 and (last_tick := self._last_turn_tick.get(agent)) is not None:
            base = max(base, last_tick + self.cooldown_ticks)
        if self.settle_ticks > 0 and pending_count > 0:
            base = max(base, self._last_event_tick_by_team.get(view.team(agent), view.tick) + self.settle_ticks)
        return base

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        return {
            "team": scope_team(view, params.get("team")),
            "settle_ticks": self.settle_ticks,
            "cooldown_ticks": self.cooldown_ticks,
            "max_turns": self.max_turns,
            "wake_channels": sorted(self.wake_channels),
        }

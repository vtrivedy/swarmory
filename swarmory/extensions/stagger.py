"""Stagger extension: O(1) wave ramp-up (auto-dormant when N <= batch_size; releases on ready_issues >= 1 or timeout)."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, Event, RunView
from swarmory.extensions.view import agents_in_team, snapshot_teams


class StaggerExtension(BaseExtension):
    """Wave ramp-up: auto-dormant for small teams (N <= batch_size); releases waves on ready_issues >= 1 or max_wait."""

    name = "stagger"
    needs: tuple[str, ...] = ()
    team_scoped = True

    def __init__(
        self,
        batch_size: int = 10,
        max_wait_seconds: float = 30.0,
        max_wait_ticks: int = 3,
        lead: str | None = None,
    ) -> None:
        self.batch_size = max(1, int(batch_size))
        self.max_wait_seconds = float(max_wait_seconds)
        self.max_wait_ticks = int(max_wait_ticks)
        self.lead = lead
        self._released_waves: dict[str, int] = {}

    def _ordered_agents(self, agents: tuple[str, ...]) -> tuple[str, ...]:
        if self.lead and self.lead in agents:
            return (self.lead, *(a for a in agents if a != self.lead))
        return agents

    def _ready_issues_count(self, team: str, view: RunView) -> int:
        iss_ext = view.ext("issues")
        return int(iss_ext.ready_count(team, view.now)) if iss_ext is not None and hasattr(iss_ext, "ready_count") else 0

    def _waves_open(self, team: str, total_agents: int, view: RunView) -> int:
        if total_agents <= self.batch_size:
            return 1
        max_waves = (total_agents + self.batch_size - 1) // self.batch_size
        open_waves = self._released_waves.get(team, 1)
        if self._ready_issues_count(team, view) >= 1:
            open_waves = max_waves
        else:
            elapsed = max(0.0, view.now - view.started_at)
            if self.max_wait_seconds > 0:
                open_waves = max(open_waves, 1 + int(elapsed // self.max_wait_seconds))
            if self.max_wait_ticks > 0:
                open_waves = max(open_waves, 1 + int(view.tick // self.max_wait_ticks))
        open_waves = min(open_waves, max_waves)
        self._released_waves[team] = open_waves
        return open_waves

    def apply_event(self, ev: Event) -> None:
        if ev.kind in ("a.issues.open", "issues.unblocked") and ev.team is not None:
            self._released_waves[ev.team] = max(self._released_waves.get(ev.team, 1), 2)

    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None:
        team = view.team(agent)
        agents = self._ordered_agents(agents_in_team(view, team))
        if len(agents) <= self.batch_size or agent not in agents:
            return view.tick
        agent_wave = agents.index(agent) // self.batch_size
        if agent_wave == 0 or agent_wave < self._waves_open(team, len(agents), view):
            return view.tick
        return view.tick + 1

    def _snapshot_team(self, team: str, view: RunView) -> dict[str, Any]:
        agents = self._ordered_agents(agents_in_team(view, team))
        dormant = len(agents) <= self.batch_size
        return {
            "team": team, "dormant": dormant, "batch_size": self.batch_size,
            "agents_in_team": len(agents), "waves_released": 1 if dormant else self._waves_open(team, len(agents), view),
        }

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = snapshot_teams(view, params.get("team"))
        if target_team is not None:
            return self._snapshot_team(target_team, view)
        return {"batch_size": self.batch_size, "teams": {t: self._snapshot_team(t, view) for t in teams}}

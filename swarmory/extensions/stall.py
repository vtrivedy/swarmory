"""Stall extension: O(1) generic heartbeat / commit / land liveness detector (zero judge coupling)."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, EmittedEvent, Event, RunView
from swarmory.extensions.view import agents_in_team, scope_team

PROGRESS_KINDS = frozenset({
    "git.push",
    "git.landed",
    "a.issues.close",
    "a.channels.send",
})


class StallExtension(BaseExtension):
    """Generic heartbeat, commit, and land liveness detector with zero judge coupling."""

    name = "stall"
    needs: tuple[str, ...] = ()
    team_scoped = False

    def __init__(
        self,
        activity_timeout_ticks: int = 10,
        activity_timeout_seconds: float = 0.0,
        heartbeat_timeout: float = 120.0,
        restart_on_stall: bool = False,
    ) -> None:
        self.activity_timeout_ticks = int(activity_timeout_ticks)
        self.activity_timeout_seconds = float(activity_timeout_seconds)
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.restart_on_stall = bool(restart_on_stall)
        self._last_progress_tick: dict[str, int] = {}
        self._last_progress_ts: dict[str, float] = {}
        self._last_heartbeat_ts: dict[str, float] = {}
        self._notified_team_tick: dict[str, int] = {}
        self._notified_team_ts: dict[str, float] = {}
        self._notified_agent_hb: dict[str, float] = {}

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        if kind == "sys.heartbeat":
            agent = ev.body.get("agent") or ev.by
            if agent:
                self._last_heartbeat_ts[agent] = ev.ts
            return

        if kind.startswith("a.") and ev.by:
            self._last_heartbeat_ts[ev.by] = ev.ts

        if kind in PROGRESS_KINDS or kind.endswith(".score"):
            team = ev.team or "_global"
            self._last_progress_tick[team] = ev.tick
            self._last_progress_ts[team] = ev.ts

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind != "sys.tick":
            return []

        out: list[EmittedEvent] = []
        teams = view.teams or ("_global",)

        # 1. Team-level progress liveness (commits, lands, issue closes, messages, scores)
        for team in teams:
            team_target = None if team == "_global" else team
            team_agents = agents_in_team(view, team_target)
            if team_agents and all(view.is_parked(a) for a in team_agents):
                self._last_progress_tick[team] = ev.tick
                self._last_progress_ts[team] = ev.ts
                continue
            last_tick = self._last_progress_tick.get(team, 0)
            last_ts = self._last_progress_ts.get(team, view.started_at)

            stalled_by_ticks = (
                self.activity_timeout_ticks > 0
                and (ev.tick - last_tick) >= self.activity_timeout_ticks
                and self._notified_team_tick.get(team) != last_tick
            )
            stalled_by_wall = (
                self.activity_timeout_seconds > 0
                and (ev.ts - last_ts) >= self.activity_timeout_seconds
                and self._notified_team_ts.get(team) != last_ts
            )
            if stalled_by_ticks or stalled_by_wall:
                if stalled_by_ticks:
                    self._notified_team_tick[team] = last_tick
                if stalled_by_wall:
                    self._notified_team_ts[team] = last_ts
                marker = f"t{last_tick}" if stalled_by_ticks else f"w{int(last_ts)}"
                scope_label = f" in team {team_target!r}" if team_target is not None else ""
                out.append(
                    EmittedEvent(
                        kind="stall.notice",
                        key=f"notice:{team}:{marker}",
                        to=team_target or "all",
                        team=team_target,
                        body={
                            "reason": "no_progress",
                            "team": team_target,
                            "idle_ticks": ev.tick - last_tick,
                            "idle_seconds": round(max(0.0, ev.ts - last_ts), 1),
                            "text": f"No progress (push/land/close/message){scope_label} for {ev.tick - last_tick} ticks.",
                        },
                    )
                )
                if self.restart_on_stall:
                    for agent in agents_in_team(view, team_target):
                        out.append(
                            EmittedEvent(
                                kind="stall.restart",
                                key=f"restart:{agent}:{marker}",
                                to=agent,
                                team=team_target,
                                body={"agent": agent, "fresh_session": True},
                            )
                        )

        # 2. Agent-level heartbeat liveness
        if self.heartbeat_timeout > 0:
            for agent in view.agents:
                state = view.agent_state(agent)
                if state in ("stopped", "removed", "paused"):
                    continue
                hb = view.last_heartbeat(agent)
                if hb is None:
                    hb = self._last_heartbeat_ts.get(agent, view.started_at)
                idle = ev.ts - hb
                if idle >= self.heartbeat_timeout and self._notified_agent_hb.get(agent) != hb:
                    self._notified_agent_hb[agent] = hb
                    team = view.team(agent)
                    out.append(
                        EmittedEvent(
                            kind="stall.agent_timeout",
                            key=f"hb:{agent}:{int(hb)}",
                            to=team,
                            team=team,
                            body={
                                "agent": agent,
                                "idle_seconds": round(idle, 1),
                                "text": f"Agent {agent!r} has not sent a heartbeat for {idle:.0f}s.",
                            },
                        )
                    )
        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team = scope_team(view, params.get("team"))
        agents = agents_in_team(view, target_team)
        stalled_agents: list[str] = []
        agent_idle: dict[str, float] = {}
        for agent in agents:
            hb = view.last_heartbeat(agent)
            if hb is None:
                hb = self._last_heartbeat_ts.get(agent, view.started_at)
            idle = round(max(0.0, view.now - hb), 1)
            agent_idle[agent] = idle
            if self.heartbeat_timeout > 0 and idle >= self.heartbeat_timeout:
                stalled_agents.append(agent)

        teams = (target_team,) if target_team is not None else view.teams
        progress = {
            t: {
                "last_progress_tick": self._last_progress_tick.get(t, 0),
                "idle_ticks": max(0, view.tick - self._last_progress_tick.get(t, 0)),
            }
            for t in teams
        }
        return {
            "team": target_team,
            "stalled_agents": stalled_agents,
            "agent_idle_seconds": agent_idle,
            "silent_agent_rate": round(len(stalled_agents) / len(agents), 4) if agents else 0.0,
            "progress": progress,
        }

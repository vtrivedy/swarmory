"""Compute example ServiceExtension: direct hardware pass-through (cpu, memory, gpu) with ceilings and live restarts."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import math
from typing import Any

from swarmory.core import (
    Act, Event, Refusal, RouteDirective, RunView, TeamScopedExtension, agents_in_team, unwrap_runtime,
)
from swarmory.sandboxes.base import parse_resources

logger = logging.getLogger(__name__)


@dataclass
class _AgentCompute:
    resources: dict[str, Any] = field(default_factory=dict)
    resizes: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)


class _TeamCompute:
    def __init__(self) -> None:
        self.agents: dict[str, _AgentCompute] = {}


class ComputeExtension(TeamScopedExtension[_TeamCompute]):
    """Direct hardware resize extension (`compute.resize`) with per-run ceilings and async agent restart reconciliation."""

    name = "compute"
    needs: tuple[str, ...] = ()

    actions = {
        "compute.resize": {
            "cpu": ("opt", ("float", 0.25, 64.0)),
            "memory": ("opt", ("int", 256, 262144)),
            "gpu": ("opt", ("str", 32)),
            "reason": ("opt", ("str", 300)),
        }
    }

    def __init__(
        self,
        max_cpu: float = 16.0,
        max_memory: int = 32768,
        allow_gpu: bool = True,
        allowed_gpus: list[str] | tuple[str, ...] | None = None,
        max_resizes_per_agent: int = 10,
    ) -> None:
        super().__init__(_TeamCompute)
        if isinstance(max_cpu, bool) or not isinstance(max_cpu, (int, float)) or not math.isfinite(max_cpu) or float(max_cpu) <= 0:
            raise ValueError(f"max_cpu must be a positive finite number, got {max_cpu!r}")
        if type(max_memory) is not int or max_memory <= 0:
            raise ValueError(f"max_memory must be a positive int, got {max_memory!r}")
        if type(max_resizes_per_agent) is not int or max_resizes_per_agent < 0:
            raise ValueError(f"max_resizes_per_agent must be a non-negative int, got {max_resizes_per_agent!r}")

        self.max_cpu = float(max_cpu)
        self.max_memory = max_memory
        self.allow_gpu = bool(allow_gpu)
        self.max_resizes_per_agent = max_resizes_per_agent

        if allowed_gpus is None:
            self.allowed_gpus: frozenset[str] | None = None
        else:
            if not isinstance(allowed_gpus, (list, tuple, set, frozenset)):
                raise ValueError(f"allowed_gpus must be a list/tuple of GPU strings or None, got {type(allowed_gpus).__name__}")
            norm_gpus: set[str] = set()
            for item in allowed_gpus:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(f"allowed_gpus entries must be non-empty strings, got {item!r}")
                norm_gpus.add(item.strip().upper())
            self.allowed_gpus = frozenset(norm_gpus)

        self._agent_resources: dict[str, dict[str, Any]] = {}
        self._server_rt: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    def resources_for(self, agent: str) -> dict[str, Any]:
        return dict(self._agent_resources.get(agent) or {})

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.compute.resize":
            return None
        req = {k: act.body[k] for k in ("cpu", "memory", "gpu") if act.body.get(k) is not None}
        if not req:
            return Refusal("bad_schema", "provide at least one of cpu, memory, or gpu")
        try:
            parsed = parse_resources(req)
        except ValueError as exc:
            return Refusal("bad_schema", str(exc))

        if "cpu" in parsed and parsed["cpu"] > self.max_cpu:
            return Refusal("limit_exceeded", f"requested cpu {parsed['cpu']} exceeds max_cpu {self.max_cpu}", 403)
        if "memory" in parsed and parsed["memory"] > self.max_memory:
            return Refusal("limit_exceeded", f"requested memory {parsed['memory']} MiB exceeds max_memory {self.max_memory} MiB", 403)
        if parsed.get("gpu") is not None:
            if not self.allow_gpu:
                return Refusal("gpu_disabled", "GPU requests are disabled for this run", 403)
            if self.allowed_gpus is not None and parsed["gpu"].upper() not in self.allowed_gpus:
                return Refusal("gpu_not_allowed", f"GPU {parsed['gpu']!r} is not in allowed_gpus", 403)

        if sum(st.agents[act.by].resizes for st in self._teams.values() if act.by in st.agents) >= self.max_resizes_per_agent:
            return Refusal("too_many_resizes", f"agent {act.by!r} reached max resizes ({self.max_resizes_per_agent})", 429)
        return None

    async def _restart_agent(self, srt: Any, agent: str, seq: int) -> None:
        if srt is None or unwrap_runtime(srt).ended:
            return
        try:
            await srt.apply_op({"action": "restart", "agent": agent, "key": f"compute:{seq}"})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("compute resize restart failed for agent %r (seq=%s)", agent, seq)

    def apply_event(self, ev: Event) -> None:
        if ev.kind != "a.compute.resize":
            return
        req = {k: ev.body[k] for k in ("cpu", "memory", "gpu") if ev.body.get(k) is not None}
        if not req:
            return
        try:
            parsed = parse_resources(req)
        except ValueError:
            return

        agent_st = self._team(ev.team).agents.setdefault(ev.by, _AgentCompute())
        agent_st.resources = {**self._agent_resources.get(ev.by, {}), **parsed}
        agent_st.resizes += 1
        agent_st.history.append({
            "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
            "cpu": parsed.get("cpu"), "memory": parsed.get("memory"),
            "gpu": parsed.get("gpu") if "gpu" in parsed else None, "reason": ev.body.get("reason"),
        })
        self._agent_resources[ev.by] = dict(agent_st.resources)

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        target_srt = self._server_rt or srt
        if target_srt is None or not hasattr(target_srt, "apply_op"):
            return
        for ev in events:
            if ev.kind == "a.compute.resize":
                task = asyncio.create_task(self._restart_agent(target_srt, ev.by, ev.seq))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind == "a.compute.resize":
            return RouteDirective(wake_topics=(), suppress_wake=True)
        return None

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        if not view.can_act(agent["name"], "compute.resize"):
            return "## Hardware\n\n- Inspect current allocations with `swarmory read compute`."
        return "\n".join([
            "## Hardware",
            "",
            "- Inspect current allocations: `swarmory read compute`.",
            '- Resize your sandbox resources: `swarmory act compute.resize [--cpu <n>] [--memory <MiB>] [--gpu <spec|none>] [--reason "..."]`',
            "- Push all git work before resizing. Your container respawns with the requested hardware, and local uncommitted files do not persist.",
        ])

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        agents = state.get("agents") or {}
        resizes = sum(int(a.get("resizes", 0)) for a in agents.values())
        return f"compute: {resizes} resize(s)" if resizes else None

    async def on_start(self, rt: Any) -> None:
        self._server_rt = rt
        self._loop = asyncio.get_running_loop()

    async def on_stop(self, rt: Any, reason: str) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._loop = None
        self._server_rt = None

    def _effective_agent_resources(self, agent: str, view: RunView, rec: _AgentCompute | None) -> dict[str, Any]:
        eff: dict[str, Any] = dict((view.agent_info(agent).get("resources") if agent in view.agents else None) or {})
        if rec is not None:
            for k, v in rec.resources.items():
                if v is None:
                    eff.pop(k, None)
                else:
                    eff[k] = v
        return {k: v for k, v in eff.items() if v is not None}

    def _snapshot_team(self, team: str, view: RunView, compact: bool) -> dict[str, Any]:
        st = self._team(team)
        agents_out: dict[str, Any] = {}
        for agent in sorted(set(agents_in_team(view, team)) | set(st.agents)):
            rec = st.agents.get(agent)
            entry: dict[str, Any] = {
                "resources": self._effective_agent_resources(agent, view, rec),
                "resizes": rec.resizes if rec is not None else 0,
            }
            if not compact:
                entry["history"] = list(rec.history) if rec is not None else []
            agents_out[agent] = entry
        return agents_out

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        ceilings: dict[str, Any] = {
            "max_cpu": self.max_cpu, "max_memory": self.max_memory, "allow_gpu": self.allow_gpu,
            "allowed_gpus": sorted(self.allowed_gpus) if self.allowed_gpus is not None else None,
            "max_resizes_per_agent": self.max_resizes_per_agent,
        }
        if target_team is not None:
            return {"team": target_team, **ceilings, "agents": self._snapshot_team(target_team, view, compact)}
        by_team = {t: self._snapshot_team(t, view, compact) for t in teams}
        all_agents: dict[str, Any] = {}
        for tagents in by_team.values():
            all_agents.update(tagents)
        return {**ceilings, "teams": {t: {"team": t, "agents": ta} for t, ta in by_team.items()}, "agents": all_agents}

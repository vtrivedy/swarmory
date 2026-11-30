"""Compute ServiceExtension: direct hardware pass-through (cpu, memory, gpu) with ceilings and live seat restarts."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import math
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RunView
from swarmory.extensions.view import group_seats, scope_group
from swarmory.sandboxes.base import parse_resources

logger = logging.getLogger(__name__)


@dataclass
class _SeatCompute:
    resources: dict[str, Any] = field(default_factory=dict)
    resizes: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)


class _GroupCompute:
    def __init__(self) -> None:
        self.seats: dict[str, _SeatCompute] = {}


class ComputeExtension(BaseExtension):
    """Direct hardware resize extension (`compute.resize`) with per-run ceilings and async seat restart reconciliation."""

    name = "compute"
    needs: tuple[str, ...] = ()
    group_scoped = True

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
        max_resizes_per_seat: int = 10,
    ) -> None:
        if isinstance(max_cpu, bool) or not isinstance(max_cpu, (int, float)) or not math.isfinite(max_cpu) or float(max_cpu) <= 0:
            raise ValueError(f"max_cpu must be a positive finite number, got {max_cpu!r}")
        if type(max_memory) is not int or max_memory <= 0:
            raise ValueError(f"max_memory must be a positive int, got {max_memory!r}")
        if type(max_resizes_per_seat) is not int or max_resizes_per_seat < 0:
            raise ValueError(f"max_resizes_per_seat must be a non-negative int, got {max_resizes_per_seat!r}")

        self.max_cpu = float(max_cpu)
        self.max_memory = max_memory
        self.allow_gpu = bool(allow_gpu)
        self.max_resizes_per_seat = max_resizes_per_seat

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

        self._groups: dict[str, _GroupCompute] = {}
        self._seat_resources: dict[str, dict[str, Any]] = {}
        self._server_rt: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    def _grp(self, group: str | None) -> _GroupCompute:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupCompute()
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupCompute:
        return self._grp(group)

    def resources_for(self, seat: str) -> dict[str, Any]:
        return dict(self._seat_resources.get(seat) or {})

    def validate(self, act: Act, view: RunView) -> Refusal | None:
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
        if "gpu" in parsed and parsed["gpu"] is not None:
            if not self.allow_gpu:
                return Refusal("gpu_disabled", "GPU requests are disabled for this run", 403)
            if self.allowed_gpus is not None and parsed["gpu"].upper() not in self.allowed_gpus:
                return Refusal("gpu_not_allowed", f"GPU {parsed['gpu']!r} is not in allowed_gpus", 403)

        seat_st = self._grp(act.group).seats.get(act.by)
        if (seat_st.resizes if seat_st is not None else 0) >= self.max_resizes_per_seat:
            return Refusal("too_many_resizes", f"seat {act.by!r} reached max resizes ({self.max_resizes_per_seat})", 429)
        return None

    def _schedule_restart(self, seat: str, seq: int) -> None:
        if self._server_rt is None or self._loop is None or self._loop.is_closed():
            return
        task = self._loop.create_task(self._restart_seat(seat, seq))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _restart_seat(self, seat: str, seq: int) -> None:
        srt = self._server_rt
        if srt is None or srt.rt.ended:
            return
        try:
            await srt.apply_op({"action": "restart", "seat": seat, "key": f"compute:{seq}"})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("compute resize restart failed for seat %r (seq=%s)", seat, seq)

    def on_event(self, ev: Event) -> None:
        if ev.kind != "a.compute.resize":
            return
        req = {k: ev.body[k] for k in ("cpu", "memory", "gpu") if ev.body.get(k) is not None}
        if not req:
            return
        try:
            parsed = parse_resources(req)
        except ValueError:
            return

        st = self._grp(ev.group)
        seat_st = st.seats.setdefault(ev.by, _SeatCompute())
        for k, v in parsed.items():
            seat_st.resources[k] = v
        seat_st.resizes += 1
        seat_st.history.append({
            "seq": ev.seq,
            "ts": ev.ts,
            "tick": ev.tick,
            "cpu": parsed.get("cpu"),
            "memory": parsed.get("memory"),
            "gpu": parsed.get("gpu") if "gpu" in parsed else None,
            "reason": ev.body.get("reason"),
        })
        self._seat_resources[ev.by] = dict(seat_st.resources)

        if self._loop is not None and not self._loop.is_closed() and self._server_rt is not None and not getattr(self._server_rt.rt, "_replaying", False):
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._loop:
                self._schedule_restart(ev.by, ev.seq)
            else:
                self._loop.call_soon_threadsafe(self._schedule_restart, ev.by, ev.seq)

    async def on_start(self, rt: Any) -> None:
        self._server_rt = rt
        self._loop = asyncio.get_running_loop()

    async def on_stop(self, rt: Any, why: str) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._loop = None
        self._server_rt = None

    def _effective_seat_resources(self, seat: str, view: RunView, rec: _SeatCompute | None) -> dict[str, Any]:
        eff: dict[str, Any] = dict((view.seat_info(seat).get("resources") if seat in view.seats else None) or {})
        if rec is not None:
            for k, v in rec.resources.items():
                if v is None:
                    eff.pop(k, None)
                else:
                    eff[k] = v
        return {k: v for k, v in eff.items() if v is not None}

    def _snapshot_group(self, grp: str, view: RunView, compact: bool) -> dict[str, Any]:
        st = self._grp(grp)
        seat_names = sorted(set(group_seats(view, grp)) | set(st.seats))
        seats_out: dict[str, Any] = {}
        for seat in seat_names:
            rec = st.seats.get(seat)
            entry: dict[str, Any] = {
                "resources": self._effective_seat_resources(seat, view, rec),
                "resizes": rec.resizes if rec is not None else 0,
            }
            if not compact:
                entry["history"] = list(rec.history) if rec is not None else []
            seats_out[seat] = entry
        return seats_out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        ceilings: dict[str, Any] = {
            "max_cpu": self.max_cpu,
            "max_memory": self.max_memory,
            "allow_gpu": self.allow_gpu,
            "allowed_gpus": sorted(self.allowed_gpus) if self.allowed_gpus is not None else None,
            "max_resizes_per_seat": self.max_resizes_per_seat,
        }
        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]
        if target_group is not None:
            return {"group": target_group, **ceilings, "seats": self._snapshot_group(target_group, view, compact)}
        by_group = {g: self._snapshot_group(g, view, compact) for g in sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")}
        all_seats: dict[str, Any] = {}
        for gseats in by_group.values():
            all_seats.update(gseats)
        return {**ceilings, "groups": {g: {"group": g, "seats": gs} for g, gs in by_group.items()}, "seats": all_seats}

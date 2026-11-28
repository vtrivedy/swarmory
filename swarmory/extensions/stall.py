"""Stall extension: O(1) generic heartbeat / commit / land liveness detector (zero judge coupling)."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, EmittedEvent, Event, RunView
from swarmory.extensions.view import group_seats, scope_group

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
    group_scoped = False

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
        self._notified_group_tick: dict[str, int] = {}
        self._notified_group_ts: dict[str, float] = {}
        self._notified_seat_hb: dict[str, float] = {}

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        if kind == "sys.heartbeat":
            seat = ev.body.get("seat") or ev.by
            if seat:
                self._last_heartbeat_ts[seat] = ev.ts
            return

        if kind.startswith("a.") and ev.by:
            self._last_heartbeat_ts[ev.by] = ev.ts

        if kind in PROGRESS_KINDS or kind.endswith(".score"):
            grp = ev.group or "_global"
            self._last_progress_tick[grp] = ev.tick
            self._last_progress_ts[grp] = ev.ts

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind != "sys.tick":
            return []

        out: list[EmittedEvent] = []
        groups = view.groups or ("_global",)

        # 1. Group-level progress liveness (commits, lands, issue closes, messages, scores)
        for grp in groups:
            grp_target = None if grp == "_global" else grp
            last_tick = self._last_progress_tick.get(grp, 0)
            last_ts = self._last_progress_ts.get(grp, view.started_at)

            stalled_by_ticks = (
                self.activity_timeout_ticks > 0
                and (ev.tick - last_tick) >= self.activity_timeout_ticks
                and self._notified_group_tick.get(grp) != last_tick
            )
            stalled_by_wall = (
                self.activity_timeout_seconds > 0
                and (ev.ts - last_ts) >= self.activity_timeout_seconds
                and self._notified_group_ts.get(grp) != last_ts
            )
            if stalled_by_ticks or stalled_by_wall:
                if stalled_by_ticks:
                    self._notified_group_tick[grp] = last_tick
                if stalled_by_wall:
                    self._notified_group_ts[grp] = last_ts
                marker = f"t{last_tick}" if stalled_by_ticks else f"w{int(last_ts)}"
                out.append(
                    EmittedEvent(
                        kind="stall.notice",
                        key=f"notice:{grp}:{marker}",
                        to=grp_target or "all",
                        group=grp_target,
                        body={
                            "reason": "no_progress",
                            "group": grp_target,
                            "idle_ticks": ev.tick - last_tick,
                            "idle_seconds": round(max(0.0, ev.ts - last_ts), 1),
                            "text": f"No progress (push/land/close/message) in group {grp!r} for {ev.tick - last_tick} ticks.",
                        },
                    )
                )
                if self.restart_on_stall:
                    for seat in group_seats(view, grp_target):
                        out.append(
                            EmittedEvent(
                                kind="stall.restart",
                                key=f"restart:{seat}:{marker}",
                                to=seat,
                                group=grp_target,
                                body={"seat": seat, "fresh_session": True},
                            )
                        )

        # 2. Seat-level heartbeat liveness
        if self.heartbeat_timeout > 0:
            for seat in view.seats:
                state = view.seat_state(seat)
                if state in ("stopped", "removed", "paused"):
                    continue
                hb = view.last_heartbeat(seat)
                if hb is None:
                    hb = self._last_heartbeat_ts.get(seat, view.started_at)
                silent = ev.ts - hb
                if silent >= self.heartbeat_timeout and self._notified_seat_hb.get(seat) != hb:
                    self._notified_seat_hb[seat] = hb
                    grp = view.group(seat)
                    out.append(
                        EmittedEvent(
                            kind="stall.seat_timeout",
                            key=f"hb:{seat}:{int(hb)}",
                            to=grp,
                            group=grp,
                            body={
                                "seat": seat,
                                "silent_seconds": round(silent, 1),
                                "text": f"Seat {seat!r} has not sent a heartbeat for {silent:.0f}s.",
                            },
                        )
                    )
        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        seats = group_seats(view, target_group)
        stalled_seats: list[str] = []
        seat_silence: dict[str, float] = {}
        for seat in seats:
            hb = view.last_heartbeat(seat)
            if hb is None:
                hb = self._last_heartbeat_ts.get(seat, view.started_at)
            silent = round(max(0.0, view.now - hb), 1)
            seat_silence[seat] = silent
            if self.heartbeat_timeout > 0 and silent >= self.heartbeat_timeout:
                stalled_seats.append(seat)

        groups = (target_group,) if target_group is not None else view.groups
        progress = {
            g: {
                "last_progress_tick": self._last_progress_tick.get(g, 0),
                "idle_ticks": max(0, view.tick - self._last_progress_tick.get(g, 0)),
            }
            for g in groups
        }
        return {
            "group": target_group,
            "stalled_seats": stalled_seats,
            "seat_silence_seconds": seat_silence,
            "progress": progress,
        }

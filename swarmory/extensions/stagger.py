"""Stagger extension: O(1) wave ramp-up (auto-dormant when N <= batch_size; releases on ready_issues >= 1 or timeout)."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, Event, RunView
from swarmory.extensions.view import group_seats, snapshot_groups


class StaggerExtension(BaseExtension):
    """Wave ramp-up: auto-dormant for small teams (N <= batch_size); releases waves on ready_issues >= 1 or max_wait."""

    name = "stagger"
    needs: tuple[str, ...] = ()
    group_scoped = True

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

    def _ordered_seats(self, seats: tuple[str, ...]) -> tuple[str, ...]:
        if self.lead and self.lead in seats:
            return (self.lead, *(s for s in seats if s != self.lead))
        return seats

    def _ready_issues_count(self, group: str, view: RunView) -> int:
        iss_ext = view.ext("issues")
        return int(iss_ext.ready_count(group, view.now)) if iss_ext is not None and hasattr(iss_ext, "ready_count") else 0

    def _waves_open(self, group: str, total_seats: int, view: RunView) -> int:
        if total_seats <= self.batch_size:
            return 1
        max_waves = (total_seats + self.batch_size - 1) // self.batch_size
        open_waves = self._released_waves.get(group, 1)
        if self._ready_issues_count(group, view) >= 1:
            open_waves = max_waves
        else:
            elapsed = max(0.0, view.now - view.started_at)
            if self.max_wait_seconds > 0:
                open_waves = max(open_waves, 1 + int(elapsed // self.max_wait_seconds))
            if self.max_wait_ticks > 0:
                open_waves = max(open_waves, 1 + int(view.tick // self.max_wait_ticks))
        open_waves = min(open_waves, max_waves)
        self._released_waves[group] = open_waves
        return open_waves

    def on_event(self, ev: Event) -> None:
        if ev.kind in ("a.issues.open", "issues.unblocked") and ev.group is not None:
            self._released_waves[ev.group] = max(self._released_waves.get(ev.group, 1), 2)

    def wake(self, seat: str, pending_count: int, view: RunView) -> int | None:
        grp = view.group(seat)
        seats = self._ordered_seats(group_seats(view, grp))
        if len(seats) <= self.batch_size or seat not in seats:
            return view.tick
        seat_wave = seats.index(seat) // self.batch_size
        if seat_wave == 0 or seat_wave < self._waves_open(grp, len(seats), view):
            return view.tick
        return view.tick + 1

    def _snapshot_group(self, grp: str, view: RunView) -> dict[str, Any]:
        seats = self._ordered_seats(group_seats(view, grp))
        dormant = len(seats) <= self.batch_size
        return {
            "group": grp, "dormant": dormant, "batch_size": self.batch_size,
            "seats_in_group": len(seats), "waves_released": 1 if dormant else self._waves_open(grp, len(seats), view),
        }

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group, groups = snapshot_groups(view, params.get("group"))
        if target_group is not None:
            return self._snapshot_group(target_group, view)
        return {"batch_size": self.batch_size, "groups": {g: self._snapshot_group(g, view) for g in groups}}

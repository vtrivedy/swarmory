"""Winddown extension: O(1) wall-clock, tick, and 90%-budget wrap-up notice (kit-neutral wording)."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, EmittedEvent, Event, RunView


class WinddownExtension(BaseExtension):
    """Emits kit-neutral wrap-up notices when approaching wall-clock, tick, or USD budget limits."""

    name = "winddown"
    needs: tuple[str, ...] = ()
    group_scoped = False

    def __init__(
        self,
        wall_seconds_left: float = 60.0,
        ticks_left: int = 2,
        budget_frac: float = 0.9,
    ) -> None:
        self.wall_seconds_left = float(wall_seconds_left)
        self.ticks_left = int(ticks_left)
        self.budget_frac = float(budget_frac)
        self._emitted: set[str] = set()

    def on_event(self, ev: Event) -> None:
        if ev.kind == "winddown.notice":
            reason = ev.body.get("reason")
            if reason:
                self._emitted.add(str(reason))

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind not in ("sys.tick", "sys.turn.end", "meter.charge") and not ev.kind.startswith("a."):
            return []

        out: list[EmittedEvent] = []

        # 1. Wall-clock remaining check
        if self.wall_seconds_left > 0 and "wall" not in self._emitted:
            max_secs = view.limit("run", "seconds")
            if max_secs is not None and max_secs > 0:
                elapsed = max(0.0, view.now - view.started_at)
                rem = max_secs - elapsed
                if 0 < rem <= self.wall_seconds_left:
                    out.append(
                        EmittedEvent(
                            kind="winddown.notice",
                            key="winddown:wall",
                            to="all",
                            group=None,
                            body={
                                "reason": "wall",
                                "seconds_remaining": round(rem, 1),
                                "text": (
                                    f"Approaching time limit ({rem:.0f}s remaining). "
                                    "Wrap up your current work and share a concise final summary."
                                ),
                            },
                        )
                    )

        # 2. Tick limit remaining check
        if self.ticks_left > 0 and "ticks" not in self._emitted:
            max_ticks = view.limit("run", "ticks")
            if max_ticks is not None and max_ticks > 0:
                rem_ticks = int(max_ticks) - ev.tick
                if 0 < rem_ticks <= self.ticks_left:
                    out.append(
                        EmittedEvent(
                            kind="winddown.notice",
                            key="winddown:ticks",
                            to="all",
                            group=None,
                            body={
                                "reason": "ticks",
                                "ticks_remaining": rem_ticks,
                                "text": (
                                    f"Approaching step limit ({rem_ticks} tick(s) remaining). "
                                    "Wrap up your current work and share a concise final summary."
                                ),
                            },
                        )
                    )

        # 3. 90% USD budget threshold check
        if self.budget_frac > 0 and "budget" not in self._emitted:
            max_usd = view.limit("run", "usd")
            if max_usd is not None and max_usd > 0:
                rem_usd = view.remaining("run", "usd")
                if rem_usd is not None:
                    spent_frac = 1.0 - (rem_usd / max_usd)
                else:
                    spent_frac = view.spent("run", "usd") / max_usd
                if spent_frac >= self.budget_frac:
                    out.append(
                        EmittedEvent(
                            kind="winddown.notice",
                            key="winddown:budget",
                            to="all",
                            group=None,
                            body={
                                "reason": "budget",
                                "spent_fraction": round(spent_frac, 4),
                                "text": (
                                    f"Run budget is {spent_frac:.0%} spent. "
                                    "Wrap up your current work and share a concise final summary."
                                ),
                            },
                        )
                    )

        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        return {
            "emitted_reasons": sorted(self._emitted),
            "wall_seconds_left": self.wall_seconds_left,
            "ticks_left": self.ticks_left,
            "budget_frac": self.budget_frac,
        }

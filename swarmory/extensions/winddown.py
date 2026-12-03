"""Winddown extension: O(1) wall-clock, tick, and budget-threshold wrap-up notice (kit-neutral wording)."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, EmittedEvent, Event, RunView


class WinddownExtension(BaseExtension):
    """Emits kit-neutral wrap-up notices when approaching wall-clock, tick, or USD budget limits."""

    name = "winddown"
    needs: tuple[str, ...] = ()
    team_scoped = False

    def __init__(
        self,
        warn_seconds_left: float = 180.0,
        ticks_left: int = 2,
        budget_threshold: float = 0.9,
    ) -> None:
        self.warn_seconds_left = float(warn_seconds_left)
        self.ticks_left = int(ticks_left)
        self.budget_threshold = float(budget_threshold)
        self._emitted: set[str] = set()

    def apply_event(self, ev: Event) -> None:
        if ev.kind == "winddown.notice":
            reason = ev.body.get("reason")
            if reason:
                self._emitted.add(str(reason))

    def _fanout(self, view: RunView, reason: str, body: dict[str, Any]) -> list[EmittedEvent]:
        if view.is_isolated and view.teams:
            return [
                EmittedEvent(kind="winddown.notice", key=f"winddown:{reason}:{t}", to=t, team=t, body=dict(body))
                for t in view.teams
            ]
        return [EmittedEvent(kind="winddown.notice", key=f"winddown:{reason}", to="all", team=None, body=body)]

    def _wrap_text(self, prefix: str, view: RunView) -> str:
        if view.has_ext("ui"):
            return (
                f"{prefix} Wrap up your current work. Check `swarmory read ui`; "
                "record any missing final verified facts (`ui.fact`) and publish a concise `--status final` "
                "Review Interface (`ui.publish`) only if none exists yet or it is stale."
            )
        return f"{prefix} Wrap up your current work and share a concise final summary."

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind not in ("sys.tick", "sys.turn.end") and not ev.kind.startswith("a."):
            return []

        out: list[EmittedEvent] = []

        # 1. Wall-clock remaining check
        if self.warn_seconds_left > 0 and "wall" not in self._emitted:
            max_secs = view.limit("run", "seconds")
            if max_secs is None and hasattr(view, "_rt"):
                cfg = getattr(view._rt, "config", {}) or {}
                max_secs = (cfg.get("budget") or {}).get("seconds") or cfg.get("seconds")
            if max_secs is not None and float(max_secs) > 0:
                elapsed = max(0.0, view.now - view.started_at)
                rem = float(max_secs) - elapsed
                if 0 < rem <= self.warn_seconds_left:
                    out.extend(self._fanout(view, "wall", {
                        "reason": "wall",
                        "seconds_remaining": round(rem, 1),
                        "text": self._wrap_text(f"Approaching time limit ({rem:.0f}s remaining).", view),
                    }))

        # 2. Tick limit remaining check
        if self.ticks_left > 0 and "ticks" not in self._emitted:
            max_ticks = view.limit("run", "ticks")
            if max_ticks is not None and max_ticks > 0:
                rem_ticks = int(max_ticks) - ev.tick
                if 0 < rem_ticks <= self.ticks_left:
                    out.extend(self._fanout(view, "ticks", {
                        "reason": "ticks",
                        "ticks_remaining": rem_ticks,
                        "text": self._wrap_text(f"Approaching step limit ({rem_ticks} tick(s) remaining).", view),
                    }))

        # 3. USD budget threshold check
        if self.budget_threshold > 0 and "budget" not in self._emitted:
            max_usd = view.limit("run", "usd")
            if max_usd is not None and max_usd > 0:
                rem_usd = view.remaining("run", "usd")
                if rem_usd is not None:
                    spent_frac = 1.0 - (rem_usd / max_usd)
                else:
                    spent_frac = view.spent("run", "usd") / max_usd
                if spent_frac >= self.budget_threshold:
                    out.extend(self._fanout(view, "budget", {
                        "reason": "budget",
                        "spent_fraction": round(spent_frac, 4),
                        "text": self._wrap_text(f"Run budget is {spent_frac:.0%} spent.", view),
                    }))

        return out

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        return {
            "emitted_reasons": sorted(self._emitted),
            "warn_seconds_left": self.warn_seconds_left,
            "ticks_left": self.ticks_left,
            "budget_threshold": self.budget_threshold,
        }

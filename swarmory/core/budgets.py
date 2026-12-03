"""O(1) incremental in-memory per-call holds, durable multi-axis budgets, and outage pauses."""
from __future__ import annotations

from collections import defaultdict
import time
from typing import Any

from .auth import Refusal
from .event_log import Event


class OverBudget(Refusal):
    """Raised when a run, team, or agent scope would exceed a configured limit."""

    def __init__(self, scope: str, axis: str, limit: float):
        super().__init__("budget_exceeded", f"{scope} exceeded {axis} budget ({limit:g})", 402)
        self.scope = scope
        self.axis = axis
        self.limit = limit


def scopes_for(agent: str, team: str) -> tuple[str, str, str]:
    """Return the three budget scopes charged for an agent's spend."""
    return ("run", f"team/{team}", f"agent/{agent}")


class Budgets:
    """Tracks multi-axis limits, in-flight USD holds, spend totals, and outage pauses."""

    def __init__(
        self,
        limits: dict[str, dict[str, float]] | None = None,
        *,
        hold_ttl: float = 300.0,
        max_inflight: int = 8,
    ):
        self.limits: dict[str, dict[str, float]] = {k: dict(v) for k, v in (limits or {}).items()}
        self.hold_ttl = float(hold_ttl)
        self.max_inflight = int(max_inflight)
        self.axes: set[str] = {"usd", "tokens"}
        self.spent: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.holds: dict[str, tuple[str, tuple[str, ...], float, float]] = {}
        self.held_by_scope: dict[str, float] = defaultdict(float)
        self.inflight_by_agent: dict[str, int] = defaultdict(int)
        self.pauses: dict[str | None, float] = {}
        self.answered_seq: dict[str, int] = {}
        self.paused_seq: dict[str | None, int] = {}
        self.unpriced: dict[str, int] = defaultdict(int)

    def register_axis(self, axis: str) -> None:
        self.axes.add(axis)

    def update_limits(self, scope: str, updates: dict[str, float]) -> None:
        self.axes.update(updates)
        target = self.limits.setdefault(scope, {})
        for axis, value in updates.items():
            target[axis] = float(value)

    def sweep_holds(self, now: float | None = None) -> int:
        cutoff = time.monotonic() if now is None else now
        expired = [call_id for call_id, hold in self.holds.items() if hold[3] <= cutoff]
        for call_id in expired:
            self.release_hold(call_id)
        return len(expired)

    def place_hold(
        self,
        call_id: str,
        agent: str,
        team: str,
        est_usd: float,
        *,
        now: float | None = None,
    ) -> None:
        t = time.monotonic() if now is None else now
        self.sweep_holds(t)
        if call_id in self.holds:
            return
        if self.inflight_by_agent[agent] >= self.max_inflight:
            raise Refusal("too_many_inflight", f"{agent} has too many concurrent calls", 429)
        self.check(agent, team, "usd", est_usd)
        scopes = scopes_for(agent, team)
        self.holds[call_id] = (agent, scopes, est_usd, t + self.hold_ttl)
        self.inflight_by_agent[agent] += 1
        for scope in scopes:
            self.held_by_scope[scope] += est_usd

    def release_hold(self, call_id: str | None) -> float:
        if not call_id or call_id not in self.holds:
            return 0.0
        agent, scopes, est, _ = self.holds.pop(call_id)
        self.inflight_by_agent[agent] = max(0, self.inflight_by_agent[agent] - 1)
        for scope in scopes:
            self.held_by_scope[scope] = max(0.0, self.held_by_scope[scope] - est)
        return est

    def check(self, agent: str, team: str, axis: str, amt: float = 0.0) -> None:
        for scope in scopes_for(agent, team):
            limit = self.limits.get(scope, {}).get(axis)
            if limit is None:
                continue
            held = self.held_by_scope[scope] if axis == "usd" else 0.0
            if self.spent[scope][axis] + held + amt > limit:
                raise OverBudget(scope, axis, limit)

    def charge(self, scopes: tuple[str, ...] | list[str], amounts: dict[str, float]) -> None:
        for axis, amount in amounts.items():
            if not amount:
                continue
            self.axes.add(axis)
            for scope in scopes:
                self.spent[scope][axis] += float(amount)

    def apply(self, ev: Event) -> None:
        body = ev.body
        if ev.kind == "budget.charge":
            self.release_hold(body.get("call_id"))
            if body.get("aborted"):
                return

            raw_scopes = body.get("scopes")
            if raw_scopes:
                scopes = tuple(raw_scopes)
            elif body.get("agent") and ev.team:
                scopes = scopes_for(body["agent"], ev.team)
            else:
                scopes = ()

            is_unpriced = bool(body.get("unpriced") or ("usd" in body and body["usd"] is None))
            if is_unpriced:
                usd = 0.0
                for scope in scopes:
                    self.unpriced[scope] += 1
            elif "usd" in body:
                usd = float(body["usd"])
            else:
                usd = float(body.get("held_usd") or 0.0)

            amounts: dict[str, float] = {
                "usd": usd,
                "tokens": float(body.get("tokens") or 0.0),
            }
            for axis, value in (body.get("axes") or {}).items():
                amounts[axis] = amounts.get(axis, 0.0) + float(value)

            self.charge(scopes, amounts)
            agent = body.get("agent")
            if not body.get("incomplete") and amounts["tokens"] > 0 and agent:
                self.answered_seq[agent] = ev.seq
                self.pauses.pop(agent, None)

        elif ev.kind == "budget.pause":
            self.release_hold(body.get("release_call_id"))
            agent = body.get("agent")
            until_wall = float(body.get("until_wall", 0.0))
            self.pauses[agent] = max(self.pauses.get(agent, 0.0), until_wall)
            self.paused_seq[agent] = ev.seq

    def paused_wait(self, agent: str | None = None, now: float | None = None) -> float:
        current = time.time() if now is None else now
        until = max(self.pauses.get(None, 0.0), self.pauses.get(agent, 0.0))
        return max(0.0, until - current)

    def remaining(self, scope: str, axis: str | None = None) -> Any:
        scope_limits = self.limits.get(scope, {})
        if axis is None:
            return {ax: self.remaining(scope, ax) for ax in scope_limits}
        if axis not in scope_limits:
            return None
        held = self.held_by_scope[scope] if axis == "usd" else 0.0
        return max(0.0, scope_limits[axis] - self.spent[scope][axis] - held)

    def spent_of(self, scope: str, axis: str = "usd") -> float:
        return round(self.spent[scope][axis], 6)

    def is_over(self, agent: str, team: str) -> bool:
        for scope in scopes_for(agent, team):
            for axis, limit in self.limits.get(scope, {}).items():
                held = self.held_by_scope[scope] if axis == "usd" else 0.0
                if self.spent[scope][axis] + held >= limit:
                    return True
        return False

    def totals(self) -> dict[str, float]:
        return {ax: round(self.spent["run"][ax], 6) for ax in sorted(self.axes)}

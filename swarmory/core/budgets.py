"""O(1) incremental in-memory per-call holds, durable multi-axis budgets, and outage pauses."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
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


@dataclass(frozen=True, slots=True)
class Hold:
    agent: str
    scopes: tuple[str, ...]
    usd: float
    expires: float
    session: int
    turn: int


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
        self.holds: dict[str, Hold] = {}
        self.declined: dict[str, float] = {}
        self.held_by_scope: dict[str, float] = defaultdict(float)
        self.inflight_by_agent: dict[str, int] = defaultdict(int)
        self.pauses: dict[str | None, float] = {}
        self.answered: set[str] = set()
        self.incomplete = 0
        self.subscription_calls = 0
        self.subscription_usd = 0.0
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
        expired = [call_id for call_id, hold in self.holds.items() if hold.expires <= cutoff]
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
        session: int = 1,
        turn: int = 1,
        priced: bool = True,
    ) -> Hold:
        t = time.monotonic() if now is None else now
        self.sweep_holds(t)
        scopes = scopes_for(agent, team)
        hold = Hold(agent, scopes, est_usd, t + self.hold_ttl, session, turn)
        if old := self.holds.get(call_id):
            if old != Hold(agent, scopes, est_usd, old.expires, session, turn):
                raise Refusal("hold_mismatch", "call_id already reserved for another request", 409)
            return old
        if not priced and any("usd" in self.limits.get(scope, {}) for scope in scopes):
            raise Refusal("unpriced", "USD limit requires known model rates. Supply a [prices] entry.", 403)
        if self.inflight_by_agent[agent] >= self.max_inflight:
            raise Refusal("too_many_inflight", f"{agent} has too many concurrent calls", 429)
        try:
            self.check(agent, team, "tokens")
            self.check(agent, team, "usd", est_usd)
        except OverBudget:
            self.declined[agent] = est_usd
            raise
        self.declined.pop(agent, None)
        self.holds[call_id] = hold
        self.inflight_by_agent[agent] += 1
        for scope in scopes:
            self.held_by_scope[scope] += est_usd
        return hold

    def release_hold(self, call_id: str | None) -> float:
        if not call_id or not (hold := self.holds.pop(call_id, None)):
            return 0.0
        self.inflight_by_agent[hold.agent] -= 1
        for scope in hold.scopes:
            self.held_by_scope[scope] = max(0.0, self.held_by_scope[scope] - hold.usd)
        return hold.usd

    def check(self, agent: str, team: str, axis: str, amt: float = 0.0) -> None:
        if type(amt) not in (float, int) or not math.isfinite(amt) or amt < 0:
            raise Refusal("bad_schema", "amount must be finite and non-negative")
        for scope in scopes_for(agent, team):
            limit = self.limits.get(scope, {}).get(axis)
            if limit is None:
                continue
            held = self.held_by_scope[scope] if axis == "usd" else 0.0
            used = self.spent[scope][axis] + held
            if used >= limit or used + amt > limit:
                raise OverBudget(scope, axis, limit)

    def blocked(self, agent: str, team: str) -> str | None:
        """Re-evaluate the actual declined request as reservations and limits change."""
        self.sweep_holds()
        estimate = self.declined.get(agent, 0.0)
        try:
            self.check(agent, team, "tokens")
            self.check(agent, team, "usd", estimate)
        except OverBudget as exc:
            spent = self.spent[exc.scope][exc.axis]
            if exc.axis == "usd" and spent < exc.limit and spent + estimate <= exc.limit:
                return "reserved"
            return "limit"
        return None

    def charge(self, scopes: tuple[str, ...] | list[str], amounts: dict[str, float]) -> None:
        for axis, amount in amounts.items():
            if not amount:
                continue
            self.axes.add(axis)
            for scope in scopes:
                self.spent[scope][axis] += float(amount)

    def apply(self, ev: Event, *, current_turn: bool = True) -> None:
        body = ev.body
        if ev.kind == "budget.charge":
            self.release_hold(body.get("call_id"))
            if body.get("aborted"):
                return

            scopes = tuple(body.get("scopes") or ())

            is_unpriced = bool(body.get("unpriced") or ("usd" in body and body["usd"] is None))
            if is_unpriced:
                usd = 0.0
                for scope in scopes:
                    self.unpriced[scope] += 1
            elif "usd" in body:
                usd = float(body["usd"])
            else:
                usd = 0.0

            amounts: dict[str, float] = {
                "usd": usd,
                "tokens": float(body.get("tokens") or 0.0),
            }
            for axis, value in (body.get("axes") or {}).items():
                amounts[axis] = amounts.get(axis, 0.0) + float(value)

            self.charge(scopes, amounts)
            if body.get("subscription"):
                self.subscription_calls += 1
                self.subscription_usd += usd
            agent = body.get("agent")
            if body.get("incomplete"):
                self.incomplete += 1
            elif current_turn and amounts["tokens"] > 0 and agent and body.get("call_id"):
                self.answered.add(agent)
                self.pauses.pop(agent, None)

        elif ev.kind == "budget.pause":
            self.release_hold(body.get("release_call_id"))
            if not current_turn:
                return
            agent = body.get("agent")
            until_wall = float(body.get("until_wall", 0.0))
            self.pauses[agent] = max(self.pauses.get(agent, 0.0), until_wall)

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

    def totals(self) -> dict[str, float]:
        return {ax: round(self.spent["run"][ax], 6) for ax in sorted(self.axes)}

    def accounting(self) -> dict[str, Any]:
        """USD is a budget valuation. Subscription charges count at equivalent token prices."""
        over: dict[str, dict[str, float]] = {}
        for scope, limits in self.limits.items():
            for axis, cap in limits.items():
                if (excess := round(self.spent.get(scope, {}).get(axis, 0.0) - cap, 6)) > 0:
                    over.setdefault(scope, {})[axis] = excess
        return {
            "over_budget": over,
            "spent": self.totals(), "incomplete": self.incomplete, "unpriced": self.unpriced["run"],
            "subscription_usage": {"calls": self.subscription_calls, "estimated_usd": round(self.subscription_usd, 6)},
        }

"""O(1) incremental in-memory per-call holds, durable multi-axis budgets, and outage pauses."""
from collections import defaultdict
import time
from typing import Any
from .auth import Refusal
from .event_log import Event

class OverBudget(Refusal):
    def __init__(self, scope: str, axis: str, limit: float):
        super().__init__("budget_exceeded", f"{scope} exceeded {axis} budget ({limit:g})", 402)
        self.scope, self.axis, self.limit = scope, axis, limit

scopes_for = lambda agent, team: ("run", f"team/{team}", f"agent/{agent}")

class Budgets:
    def __init__(self, limits: dict[str, dict[str, float]] | None = None, *, hold_ttl: float = 300.0, max_inflight: int = 8):
        self.limits, self.hold_ttl, self.max_inflight, self.axes = {k: dict(v) for k, v in (limits or {}).items()}, float(hold_ttl), int(max_inflight), {"usd", "tokens"}
        self.spent: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.holds, self.held_by_scope, self.inflight_by_agent, self.pauses, self.answered_seq, self.paused_seq, self.unpriced = {}, defaultdict(float), defaultdict(int), {}, {}, {}, defaultdict(int)
    def register_axis(self, axis: str) -> None: self.axes.add(axis)
    def update_limits(self, scope: str, updates: dict[str, float]) -> None:
        self.axes.update(updates)
        self.limits.setdefault(scope, {}).update({k: float(v) for k, v in updates.items()})
    def sweep_holds(self, now: float | None = None) -> int:
        exp = [call_id for call_id, h in self.holds.items() if h[3] <= (time.monotonic() if now is None else now)]
        for call_id in exp: self.release_hold(call_id)
        return len(exp)
    def place_hold(self, call_id: str, agent: str, team: str, est_usd: float, *, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self.sweep_holds(t)
        if call_id in self.holds: return
        if self.inflight_by_agent[agent] >= self.max_inflight: raise Refusal("too_many_inflight", f"{agent} has too many concurrent calls", 429)
        self.check(agent, team, "usd", est_usd)
        scs = scopes_for(agent, team)
        self.holds[call_id], self.inflight_by_agent[agent] = (agent, scs, est_usd, t + self.hold_ttl), self.inflight_by_agent[agent] + 1
        for s in scs: self.held_by_scope[s] += est_usd
    def release_hold(self, call_id: str | None) -> float:
        if not call_id or call_id not in self.holds: return 0.0
        agent, scs, est, _ = self.holds.pop(call_id)
        self.inflight_by_agent[agent] = max(0, self.inflight_by_agent[agent] - 1)
        for s in scs: self.held_by_scope[s] = max(0.0, self.held_by_scope[s] - est)
        return est
    def check(self, agent: str, team: str, axis: str, amt: float = 0.0) -> None:
        for s in scopes_for(agent, team):
            if (lim := self.limits.get(s, {}).get(axis)) is not None and self.spent[s][axis] + (self.held_by_scope[s] if axis == "usd" else 0.0) + amt > lim: raise OverBudget(s, axis, lim)
    def charge(self, scopes: tuple[str, ...] | list[str], amounts: dict[str, float]) -> None:
        for ax, amt in amounts.items():
            if not amt: continue
            self.axes.add(ax)
            for s in scopes: self.spent[s][ax] += float(amt)
    def apply(self, ev: Event) -> None:
        b, kind = ev.body, ev.kind
        if kind == "budget.charge":
            self.release_hold(b.get("call_id"))
            if b.get("aborted"): return
            scs = tuple(b.get("scopes") or (scopes_for(b["agent"], ev.team) if b.get("agent") and ev.team else ()))
            unp = bool(b.get("unpriced") or ("usd" in b and b["usd"] is None))
            amts = {"usd": 0.0 if unp else float(b["usd"] if "usd" in b else (b.get("held_usd") or 0.0)), "tokens": float(b.get("tokens") or 0.0)}
            if unp: self.unpriced.update({s: self.unpriced[s] + 1 for s in scs})
            for ax, val in (b.get("axes") or {}).items(): amts[ax] = amts.get(ax, 0.0) + float(val)
            self.charge(scs, amts)
            if not b.get("incomplete") and amts["tokens"] > 0 and b.get("agent"): self.answered_seq[b["agent"]], _ = ev.seq, self.pauses.pop(b["agent"], None)
        elif kind == "budget.pause":
            self.release_hold(b.get("release_call_id"))
            agent = b.get("agent")
            self.pauses[agent], self.paused_seq[agent] = max(self.pauses.get(agent, 0.0), float(b.get("until_wall", 0.0))), ev.seq
    def paused_wait(self, agent: str | None = None, now: float | None = None) -> float:
        return max(0.0, max(self.pauses.get(None, 0.0), self.pauses.get(agent, 0.0)) - (time.time() if now is None else now))
    def remaining(self, scope: str, axis: str | None = None) -> Any:
        lim = self.limits.get(scope, {})
        if axis is None: return {ax: self.remaining(scope, ax) for ax in lim}
        return max(0.0, lim[axis] - self.spent[scope][axis] - (self.held_by_scope[scope] if axis == "usd" else 0.0)) if axis in lim else None
    def spent_of(self, scope: str, axis: str = "usd") -> float: return round(self.spent[scope][axis], 6)
    def is_over(self, agent: str, team: str) -> bool:
        return any(self.spent[s][ax] + (self.held_by_scope[s] if ax == "usd" else 0.0) >= lim for s in scopes_for(agent, team) for ax, lim in self.limits.get(s, {}).items())
    def totals(self) -> dict[str, float]: return {ax: round(self.spent["run"][ax], 6) for ax in sorted(self.axes)}

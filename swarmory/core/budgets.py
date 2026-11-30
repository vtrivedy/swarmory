"""O(1) incremental in-memory per-call holds, durable multi-axis budgets, and outage pauses."""
from collections import defaultdict
import time
from typing import Any
from .auth import Refusal
from .event_log import Event
class OverBudget(Refusal):
    def __init__(self, node: str, axis: str, limit: float):
        super().__init__("budget_exceeded", f"{node} exceeded {axis} budget ({limit:g})", 402)
        self.node, self.axis, self.limit = node, axis, limit
nodes_for = lambda seat, group: ("run", f"group/{group}", f"seat/{seat}")
class Budgets:
    def __init__(self, limits: dict[str, dict[str, float]] | None = None, *, hold_ttl: float = 300.0, max_inflight: int = 8):
        self.limits, self.hold_ttl, self.max_inflight, self.axes = {k: dict(v) for k, v in (limits or {}).items()}, float(hold_ttl), int(max_inflight), {"usd", "tokens"}
        self.spent: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.holds, self.held_by_node, self.inflight_by_seat, self.pauses, self.answered_seq, self.paused_seq, self.unpriced = {}, defaultdict(float), defaultdict(int), {}, {}, {}, defaultdict(int)
    def register_axis(self, axis: str) -> None: self.axes.add(axis)
    def update_limits(self, node: str, updates: dict[str, float]) -> None:
        self.axes.update(updates)
        self.limits.setdefault(node, {}).update({k: float(v) for k, v in updates.items()})
    def sweep_holds(self, now: float | None = None) -> int:
        exp = [cid for cid, h in self.holds.items() if h[3] <= (time.monotonic() if now is None else now)]
        for cid in exp: self.release_hold(cid)
        return len(exp)
    def place_hold(self, call_id: str, seat: str, group: str, est_usd: float, *, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self.sweep_holds(t)
        if call_id in self.holds: return
        if self.inflight_by_seat[seat] >= self.max_inflight: raise Refusal("too_many_inflight", f"{seat} has too many concurrent calls", 429)
        self.check(seat, group, "usd", est_usd)
        nds = nodes_for(seat, group)
        self.holds[call_id], self.inflight_by_seat[seat] = (seat, nds, est_usd, t + self.hold_ttl), self.inflight_by_seat[seat] + 1
        for n in nds: self.held_by_node[n] += est_usd
    def release_hold(self, call_id: str | None) -> float:
        if not call_id or call_id not in self.holds: return 0.0
        seat, nds, est, _ = self.holds.pop(call_id)
        self.inflight_by_seat[seat] = max(0, self.inflight_by_seat[seat] - 1)
        for n in nds: self.held_by_node[n] = max(0.0, self.held_by_node[n] - est)
        return est
    def check(self, seat: str, group: str, axis: str, amt: float = 0.0) -> None:
        for n in nodes_for(seat, group):
            if (lim := self.limits.get(n, {}).get(axis)) is not None and self.spent[n][axis] + (self.held_by_node[n] if axis == "usd" else 0.0) + amt > lim: raise OverBudget(n, axis, lim)
    def charge(self, nodes: tuple[str, ...] | list[str], amounts: dict[str, float]) -> None:
        for ax, amt in amounts.items():
            if not amt: continue
            self.axes.add(ax)
            for n in nodes: self.spent[n][ax] += float(amt)
    def apply(self, ev: Event) -> None:
        b, kind = ev.body, ev.kind
        if kind == "meter.charge":
            self.release_hold(b.get("call_id") or b.get("call"))
            if b.get("aborted"): return
            nds = tuple(b.get("nodes") or (nodes_for(b["seat"], ev.group) if b.get("seat") and ev.group else ()))
            unp = bool(b.get("unpriced") or ("usd" in b and b["usd"] is None))
            amts = {"usd": 0.0 if unp else float(b["usd"] if "usd" in b else (b.get("held_usd") or 0.0)), "tokens": float(b.get("tokens") or 0.0)}
            if unp: self.unpriced.update({n: self.unpriced[n] + 1 for n in nds})
            for ax, val in (b.get("axes") or {}).items(): amts[ax] = amts.get(ax, 0.0) + float(val)
            self.charge(nds, amts)
            if not b.get("incomplete") and amts["tokens"] > 0 and b.get("seat"): self.answered_seq[b["seat"]], _ = ev.seq, self.pauses.pop(b["seat"], None)
        elif kind == "meter.pause":
            self.release_hold(b.get("release_call_id") or b.get("release_call"))
            seat = b.get("seat")
            self.pauses[seat], self.paused_seq[seat] = max(self.pauses.get(seat, 0.0), float(b.get("until_wall", 0.0))), ev.seq
    def paused_wait(self, seat: str | None = None, now: float | None = None) -> float:
        return max(0.0, max(self.pauses.get(None, 0.0), self.pauses.get(seat, 0.0)) - (time.time() if now is None else now))
    def remaining(self, node: str, axis: str | None = None) -> Any:
        lim = self.limits.get(node, {})
        if axis is None: return {ax: self.remaining(node, ax) for ax in lim}
        return max(0.0, lim[axis] - self.spent[node][axis] - (self.held_by_node[node] if axis == "usd" else 0.0)) if axis in lim else None
    def spent_of(self, node: str, axis: str = "usd") -> float: return round(self.spent[node][axis], 6)
    def is_over(self, seat: str, group: str) -> bool:
        return any(self.spent[n][ax] + (self.held_by_node[n] if ax == "usd" else 0.0) >= lim for n in nodes_for(seat, group) for ax, lim in self.limits.get(n, {}).items())
    def totals(self) -> dict[str, float]: return {ax: round(self.spent["run"][ax], 6) for ax in sorted(self.axes)}

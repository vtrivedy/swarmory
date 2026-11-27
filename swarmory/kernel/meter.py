"""Meter: budgets on usd, tokens, checks, and ticks with durable holds and 5-bucket tracking."""
import time
from collections import Counter, defaultdict

from swarmory.pricing import BUCKETS

AXES = ("usd", "tokens", "checks")
class Over(Exception): pass
nodes = lambda box: ["run", f"cell/{box['cell']}", f"box/{box['name']}"]

class Meter:
    def __init__(self, prices: dict, limits: dict):
        self.prices, self.limits, self.spent = prices, limits, defaultdict(Counter)
        self.holds, self.pauses, self.answered_seq, self.paused_seq = {}, {}, {}, {}

    def apply(self, ev: dict):
        b, kind = ev["body"], ev["kind"]
        if kind == "meter.hold":
            self.holds[b["call"]] = {"seat": b["seat"], "nodes": b["nodes"], "est": float(b.get("est", 0)),
                                     "gw_pid": b.get("gw_pid"), "at": float(b.get("at", 0)), "model": b.get("model", "")}
        elif kind == "meter.charge":
            self.holds.pop(b.get("call"), None)
            if b.get("aborted"): return
            usd = b["usd"] if b.get("usd") is not None else float(b.get("held_usd") or 0.0)
            toks = sum(int(b.get(k, 0)) for k in BUCKETS)
            for node in b.get("nodes", ()):
                self.spent[node]["usd"] += usd
                self.spent[node]["tokens"] += toks
            if not b.get("incomplete") and toks > 0 and b.get("seat"): self.answered_seq[b["seat"]] = ev["seq"]
        elif kind == "meter.check":
            for node in b["nodes"]: self.spent[node]["checks"] += b.get("checks", 1)
        elif kind == "meter.pause":
            if b.get("release_call"): self.holds.pop(b["release_call"], None)
            self.pauses[b.get("seat")] = max(self.pauses.get(b.get("seat"), 0.0), float(b.get("until_wall", 0.0)))
            self.paused_seq[b.get("seat")] = ev["seq"]

    def paused_wait(self, seat: str = None) -> float: return max(0.0, max(self.pauses.get(None, 0.0), self.pauses.get(seat, 0.0)) - time.time())
    def _held(self, node: str, axis: str) -> float: return sum(h["est"] for h in self.holds.values() if node in h["nodes"]) if axis == "usd" else 0.0
    def remaining(self, node: str, axis: str = None):
        lim = self.limits.get(node, {})
        if axis is None: return {ax: self.remaining(node, ax) for ax in lim}
        return max(0.0, lim[axis] - self.spent[node][axis] - self._held(node, axis)) if axis in lim else None
    def is_over(self, box: dict) -> bool:
        return any(ax in (lim := self.limits.get(n, {})) and self.spent[n][ax] + self._held(n, ax) >= lim[ax] for n in nodes(box) for ax in ("usd", "tokens"))
    def refuse(self, box: dict, amounts: dict):
        for node in nodes(box):
            lim = self.limits.get(node, {})
            for axis, amt in amounts.items():
                if axis in lim and self.spent[node][axis] + self._held(node, axis) + amt > lim[axis]:
                    raise Over(f"{node} has spent its {axis} budget ({lim[axis]:g})")
    def stale_holds(self, gw_pid=None, max_age: float = 900.0, now: float = None) -> list:
        t = time.time() if now is None else now
        return [(c, h) for c, h in list(self.holds.items()) if (gw_pid is not None and h.get("gw_pid") != gw_pid) or (h.get("at") and t - h["at"] >= max_age)]
    def totals(self) -> dict: return {ax: round(self.spent["run"][ax], 6) for ax in AXES}

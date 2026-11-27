"""Meter: budgets on usd, tokens, checks, and ticks across run, group, and seat with durable holds."""
import time
from collections import Counter, defaultdict

AXES = ("usd", "tokens", "checks")
class Over(Exception): pass
nodes = lambda box: ["run", f"cell/{box['cell']}", f"box/{box['name']}"]

class Meter:
    def __init__(self, prices: dict, limits: dict):
        self.prices, self.limits, self.spent, self.holds, self.pauses = prices, limits, defaultdict(Counter), {}, {}

    def apply(self, ev: dict):
        b, kind = ev["body"], ev["kind"]
        if kind == "meter.hold": self.holds[b["call"]] = (b["nodes"], float(b.get("est", 0)))
        elif kind == "meter.charge":
            self.holds.pop(b.get("call"), None)
            usd = b["usd"] if b.get("usd") is not None else (b.get("held_usd") or 0)
            toks = sum(b.get(k, 0) for k in ("input", "cached", "written", "written_1h", "output"))
            for node in b.get("nodes", ()):
                self.spent[node]["usd"] += usd
                self.spent[node]["tokens"] += toks
        elif kind == "meter.check":
            for node in b["nodes"]: self.spent[node]["checks"] += b.get("checks", 1)
        elif kind == "meter.pause":
            self.pauses[b.get("seat")] = max(self.pauses.get(b.get("seat"), 0.0), float(b.get("until_wall", 0.0)))

    def paused_wait(self, seat: str = None) -> float:
        return max(0.0, max(self.pauses.get(None, 0.0), self.pauses.get(seat, 0.0)) - time.time())

    def _held(self, node: str, axis: str) -> float:
        return sum(e for ns, e in self.holds.values() if node in ns) if axis == "usd" else 0.0

    def remaining(self, node: str, axis: str = None):
        lim = self.limits.get(node, {})
        if axis is None: return {ax: self.remaining(node, ax) for ax in lim}
        return max(0.0, lim[axis] - self.spent[node][axis] - self._held(node, axis)) if axis in lim else None

    def refuse(self, box: dict, amounts: dict):
        for node in nodes(box):
            lim = self.limits.get(node, {})
            for axis, amt in amounts.items():
                if axis in lim and self.spent[node][axis] + self._held(node, axis) + amt > lim[axis]:
                    raise Over(f"{node} has spent its {axis} budget ({lim[axis]:g})")

    def totals(self) -> dict: return {ax: round(self.spent["run"][ax], 6) for ax in AXES}

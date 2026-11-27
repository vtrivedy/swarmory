"""Meter: budgets on usd, tokens and checks across run, group and seat, with durable holds."""
from collections import Counter, defaultdict

AXES = ("usd", "tokens", "checks")


class Over(Exception):
    pass


def nodes(box) -> list:
    return ["run", f"cell/{box['cell']}", f"box/{box['name']}"]


class Meter:
    def __init__(self, prices: dict, limits: dict):
        self.prices, self.limits = prices, limits
        self.spent, self.holds = defaultdict(Counter), {}

    def apply(self, ev: dict):
        b, kind = ev["body"], ev["kind"]
        if kind == "meter.hold":
            self.holds[b["call"]] = (b["nodes"], float(b.get("est", 0)))
        elif kind == "meter.charge":
            self.holds.pop(b.get("call"), None)
            usd = b["usd"] if b.get("usd") is not None else (b.get("held_usd") or 0)
            toks = sum(b.get(k, 0) for k in ("input", "cached", "written", "written_1h", "output"))
            for node in b.get("nodes", ()):
                self.spent[node]["usd"] += usd
                self.spent[node]["tokens"] += toks
        elif kind == "meter.check":
            for node in b["nodes"]:
                self.spent[node]["checks"] += b.get("checks", 1)

    def _held_usd(self, node: str) -> float:
        return sum(est for ns, est in self.holds.values() if node in ns)

    def refuse(self, box: dict, amounts: dict):
        for node in nodes(box):
            limit = self.limits.get(node, {})
            for axis, amount in amounts.items():
                held = self._held_usd(node) if axis == "usd" else 0
                if axis in limit and self.spent[node][axis] + held + amount > limit[axis]:
                    raise Over(f"{node} has spent its {axis} budget ({limit[axis]:g})")

    def totals(self) -> dict:
        return {axis: round(self.spent["run"][axis], 6) for axis in AXES}

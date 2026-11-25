"""The meter: every model call and every check is a charge on the log, against budgets on usd, tokens and checks for
the run, the box's cell and the box. A charge that would pass any budget is refused, so no arm can outspend another."""
from collections import Counter, defaultdict

AXES = ("usd", "tokens", "checks")


class Over(Exception):
    pass


def nodes(box) -> list:
    return ["run", f"cell/{box['cell']}", f"box/{box['name']}"]


class Meter:
    def __init__(self, prices: dict, limits: dict):
        self.prices, self.limits, self.spent = prices, limits, defaultdict(Counter)

    def apply(self, ev: dict):
        for node in ev["nodes"]:
            for axis in AXES:
                self.spent[node][axis] += ev.get(axis, 0)

    def price(self, model: str, tokens_in: int, tokens_out: int) -> dict:
        if model not in self.prices:
            raise ValueError(f"the meter has no price for {model}")
        p = self.prices[model]
        return {"usd": round(tokens_in * p["in"] + tokens_out * p["out"], 6), "tokens": tokens_in + tokens_out}

    def refuse(self, box: dict, amounts: dict):
        for node in nodes(box):
            limit = self.limits.get(node, {})
            for axis, amount in amounts.items():
                if axis in limit and self.spent[node][axis] + amount > limit[axis]:
                    raise Over(f"{node} has spent its {axis} budget ({limit[axis]:g})")

    def totals(self) -> dict:
        return {axis: round(self.spent["run"][axis], 6) for axis in AXES}

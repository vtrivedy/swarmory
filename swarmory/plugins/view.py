"""Read-only RunView passed to plugin hooks (sees, wakes, refuse, emit)."""
import hashlib


class RunView:
    def __init__(self, sight, facts: list, remaining_fn, scoped_seat: str = None, tick: int = None):
        self._s = sight
        self._facts = facts
        self._remaining = remaining_fn
        self._scoped = scoped_seat
        self.tick = sight.k.tick if tick is None else tick
        if scoped_seat is not None:
            grp = sight.groups_by_seat[scoped_seat]
            self.total_turns = sum(sight.turns[s] for s in sight.seats if sight.groups_by_seat[s] == grp)
        else:
            self.total_turns = sight.total_turns
        self.seats = tuple(sorted(sight.seats))
        self.groups = tuple(sorted(sight.groups))

    def _check_seat_scope(self, seat: str):
        if self._scoped is not None:
            if self._s.groups_by_seat.get(seat) != self._s.groups_by_seat[self._scoped]:
                raise PermissionError(f"refuse hook may not read peer seat {seat!r}")

    def group(self, seat: str) -> str:
        return self._s.groups_by_seat[seat]

    def line(self, group: str) -> str:
        return self._s.line_by_group[group]

    def turn(self, seat: str) -> int:
        self._check_seat_scope(seat)
        return self._s.turns[seat]

    def last_turn_tick(self, seat: str):
        self._check_seat_scope(seat)
        return self._s.last_turn.get(seat)

    def facts(self, prefix: str = "") -> list:
        return [f for f in self._facts if f["kind"].startswith(prefix)]

    def count(self, prefix: str, by: str = None, since: int = 0) -> int:
        return sum(
            1 for f in self._facts
            if f["kind"].startswith(prefix) and f["tick"] >= since and (by is None or f["by"] == by)
        )

    def attempts(self, line: str, target: str = None) -> list:
        return [
            f for f in self._facts
            if f["kind"] == "a.submit" and f["body"].get("line") == line
            and (target is None or f["body"].get("target") == target)
        ]

    def standing(self, line: str, target: str = None) -> dict:
        best = {"tick": 0, "score": None, "tip": None, "attempt": None}
        for f in self._facts:
            b = f["body"]
            if f["kind"] == "judge.verdict" and b.get("landed") and b.get("line") == line:
                if target is None or b.get("target") == target:
                    best = {"tick": f["tick"], "score": b.get("score"),
                            "tip": b.get("tip"), "attempt": b.get("attempt")}
        return best

    def remaining(self, node: str, axis: str = None):
        return self._remaining(node, axis)

    def limit(self, node: str, axis: str):
        if self._scoped is not None:
            raise PermissionError("refuse hook may not read global limits")
        if node == "run" and axis == "ticks":
            return self._s.k.boot.get("budget", {}).get("ticks")
        canon = f"box/{node}" if node in self.seats else (f"cell/{node}" if node in self.groups else node)
        return self._s.k.meter.limits.get(canon, {}).get(axis)

    def draw(self, *unit) -> float:
        msg = f"{self._s.k.boot['seed']}:{'/'.join(map(str, unit))}".encode()
        return int.from_bytes(hashlib.sha256(msg).digest()[:8], "big") / (1 << 64)


def delivery_reason(f: dict, seat: str, grp: str) -> str:
    if f["by"] == seat:
        return "self"
    if f["to"] == seat:
        return "addressed"
    return "group" if (f["to"] == grp or f["group"] == grp) else "ambient"


def render_facts(events: list, seq_to_ord: dict, seat: str, grp: str, seqs: list[int]) -> list[dict]:
    out = []
    n = len(events)
    for s in seqs:
        f = events[s - 1] if 1 <= s <= n and events[s - 1]["seq"] == s else next(e for e in events if e["seq"] == s)
        body = ({k: v for k, v in f["body"].items() if k not in ("submit_seq", "spent", "seconds")}
                if f["kind"] == "judge.verdict" else f["body"])
        out.append({
            "ordinal": seq_to_ord[s],
            "tick": f["tick"],
            "by": f["by"],
            "kind": f["kind"],
            "on": seq_to_ord.get(f["on"]) if f["on"] is not None else None,
            "to": f["to"],
            "reason": delivery_reason(f, seat, grp),
            "body": body,
        })
    return out

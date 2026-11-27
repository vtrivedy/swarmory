"""Quorum plugin: double-blind / Delphi reveal via WAIT until k distinct group seats act."""
from swarmory.kernel.sight import WAIT


def quorum(k: int = 2, kinds: list = ("a.submit", "a.board.post")):
    """Hold peer facts matching {kinds} via WAIT until {k} distinct seats in your group act."""
    if k <= 0:
        raise ValueError("quorum requires positive k")
    prefixes = tuple(kinds)

    def sees(fact, seat, run):
        if fact["by"] == seat or fact["group"] != run.group(seat):
            return fact["tick"]
        if not any(fact["kind"].startswith(p) for p in prefixes):
            return fact["tick"]
        grp = run.group(seat)
        actors = {
            f["by"] for f in run.facts("")
            if f["by"] in run.seats and f["group"] == grp and any(f["kind"].startswith(p) for p in prefixes)
        }
        return run.tick if len(actors) >= k else WAIT

    return {"sees": sees}

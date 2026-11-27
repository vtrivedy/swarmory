"""Vote plugin: per-group windowed voting with door-validated enum choices and embargo-safe tallies."""
from swarmory.kernel.door import Refusal


def vote(window: int = 4, choices: list = ("tables", "regex")):
    """Vote with `swarmory vote cast --choice CHOICE`. Every {window} ticks your group's tally is posted."""
    choices_t = tuple(choices)
    if window <= 0 or not choices_t:
        raise ValueError("vote requires positive window and non-empty choices")

    def refuse(act, run):
        if act["kind"] == "a.vote.cast":
            start = run.tick - (run.tick % window)
            if any(f["by"] == act["by"] and f["tick"] >= start for f in run.facts("a.vote.cast")):
                return Refusal("already_voted", f"already voted in window starting at tick {start}")
        return None

    def emit(fact, run):
        if fact["kind"] != "sys.tick":
            return []
        n = fact["body"]["n"]
        if n <= 0 or n % window != 0:
            return []
        lo = n - window
        out = []
        for grp in sorted(run.groups):
            votes = [
                f["body"]["choice"]
                for f in run.facts("a.vote.cast")
                if lo <= f["tick"] < n and f["group"] == grp
            ]
            out.append({
                "kind": "m.vote.result",
                "to": grp,
                "group": grp,
                "key": f"tally:{grp}:{n}",
                "body": {
                    "window_end": n,
                    "group": grp,
                    "counts": {c: votes.count(c) for c in choices_t},
                    "total": len(votes),
                },
            })
        return out

    return {
        "acts": {"cast": {"choice": ("enum", choices_t)}},
        "refuse": refuse,
        "emit": emit,
    }

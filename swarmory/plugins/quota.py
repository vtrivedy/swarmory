"""Quota plugin: caps per-seat or per-group acts on visible history."""
from swarmory.kernel.door import Refusal


def quota(max_acts: int = 10, kind: str = "a.", scope: str = "seat"):
    """Limit each {scope} to {max_acts} acts matching {kind}."""
    def refuse(act, run):
        if not act["kind"].startswith(kind):
            return None
        seat = act["by"]
        if scope == "group":
            grp = run.group(seat)
            used = sum(1 for f in run.facts(kind) if f["group"] == grp)
        else:
            used = run.count(kind, by=seat)
        if used >= max_acts:
            return Refusal("budget", f"{scope} reached quota of {max_acts}")
        return None

    return {"refuse": refuse}

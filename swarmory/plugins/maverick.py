"""Maverick plugin: refuses duplicate peer commits and excessive consecutive herding submits."""
from swarmory.kernel.door import Refusal


def maverick(max_consecutive: int = 2, forbid_duplicate_commit: bool = True):
    """Enforce diversity: refuse duplicate peer commits or >{max_consecutive} consecutive submits."""
    if max_consecutive < 0:
        raise ValueError("maverick requires non-negative max_consecutive")

    def refuse(act, run):
        if act["kind"] != "a.submit":
            return None
        seat = act["by"]
        line = act["body"].get("line") or run.line(run.group(seat))
        commit = act["body"].get("commit")
        prior = [a for a in run.attempts(line) if a["by"] != "judge"]
        if forbid_duplicate_commit and any(
                a["by"] != seat and a["body"].get("commit") == commit for a in prior):
            return Refusal("maverick_duplicate", "commit already submitted by a peer; submit an original variant")
        if max_consecutive and len(prior) >= max_consecutive:
            if all(a["by"] == seat for a in prior[-max_consecutive:]):
                return Refusal("maverick_streak", f"exceeded {max_consecutive} consecutive submits on {line}")
        return None

    return {"refuse": refuse}

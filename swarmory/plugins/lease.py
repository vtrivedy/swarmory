"""Lease plugin: per-(line, target) claims with take, drop, and give (no public override)."""
from swarmory.kernel.door import Refusal


def lease(ttl: int = 10):
    """Claim, drop, or hand off a target on your line for {ttl} ticks."""
    def _holder(line: str, target: str, run):
        owner, since = None, -1
        for f in run.facts("a.lease."):
            if run.line(run.group(f["by"])) != line or f["body"].get("target") != target:
                continue
            if owner is not None and f["tick"] - since >= ttl:
                owner = None
            kind = f["kind"]
            if kind == "a.lease.take":
                owner, since = f["by"], f["tick"]
            elif kind == "a.lease.drop" and f["by"] == owner:
                owner = None
            elif kind == "a.lease.give" and f["by"] == owner:
                owner, since = f["body"]["recipient"], f["tick"]
        if owner is not None and run.tick - since >= ttl:
            return None
        return owner

    def refuse(act, run):
        kind = act["kind"]
        if not kind.startswith("a.lease."):
            return None
        seat = act["by"]
        line = run.line(run.group(seat))
        target = act["body"]["target"]
        owner = _holder(line, target, run)
        if kind == "a.lease.take":
            if owner not in (None, seat):
                return Refusal("not_held", f"{target} is held on {line}")
        elif owner != seat:
            return Refusal("not_held", f"you do not hold {target}")
        elif kind == "a.lease.give" and run.line(run.group(act["body"]["recipient"])) != line:
            return Refusal("bad_schema", "recipient must be on your line")
        return None

    return {
        "acts": {
            "take": {"target": ("target",)},
            "drop": {"target": ("target",)},
            "give": {"target": ("target",), "recipient": ("seat",)},
        },
        "refuse": refuse,
    }

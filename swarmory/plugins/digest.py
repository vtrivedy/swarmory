"""Digest plugin: batches non-addressed ambient notices until the next digest tick boundary."""
from swarmory.plugins.view import delivery_reason

URGENT_KINDS = ("op.steer", "judge.verdict", "sys.refusal")


def digest(every: int = 4):
    """Batch ambient notices and deliver them every {every} ticks unless directly addressed."""
    if every <= 0:
        raise ValueError("digest requires positive every")

    def wakes(seat, pending, run):
        if not pending or run.tick % every == 0:
            return run.tick
        grp = run.group(seat)
        for f in pending:
            if f["kind"] in URGENT_KINDS or delivery_reason(f, seat, grp) in ("self", "addressed"):
                return run.tick
        return (run.tick // every + 1) * every

    return {"wakes": wakes}

"""Wake plugin: controls turn wake cadence (settle delay, min gap, and max wake cap)."""


def wake(settle: int = 0, min_gap: int = 0, max_wakes: int = 0):
    """Hold wakes for {settle} settle ticks, {min_gap} min gap, capped at {max_wakes} turns."""
    def wakes(seat, pending, run):
        turns = run.turn(seat)
        if max_wakes and turns >= max_wakes:
            return None
        last_tick = run.last_turn_tick(seat)
        base = run.tick if last_tick is None else max(run.tick, last_tick + min_gap)
        if pending:
            newest = max(d["tick"] for d in pending)
            base = max(base, newest + settle)
        return base

    return {"wakes": wakes}

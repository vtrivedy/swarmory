"""Stagger plugin: starts one lead seat first; holds peers until lead acts or `after` ticks pass."""


def stagger(lead: str = None, after: int = 3):
    """Hold non-lead seats until the lead acts or tick {after} is reached."""
    def wakes(seat, pending, run):
        if not run.seats:
            return run.tick
        leader = lead if lead in run.seats else run.seats[0]
        if seat == leader:
            return run.tick
        if run.tick >= after or run.count("a.", by=leader) > 0:
            return run.tick
        return after

    return {"wakes": wakes}

def flaky():
    """A broken sees hook: raises for every fact, as a bad import or a crash in a real rule would."""
    def sees(fact, seat, run):
        raise RuntimeError("bug")
    return {"sees": sees}

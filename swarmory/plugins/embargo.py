"""Embargo plugin: delays cross-group facts until the next conference tick."""


def embargo(every: int = 6, lagged: list = (), extra: int = 0, exempt_kinds: list = ()):
    """Facts from another group reach you only every {every} ticks."""
    lagged_set = frozenset(lagged)
    exempt = frozenset(exempt_kinds)

    def sees(fact, seat, run):
        if fact["kind"] in exempt or fact["group"] in (None, run.group(seat)):
            return fact["tick"]
        return (fact["tick"] // every + 1) * every + (extra if seat in lagged_set else 0)

    return {"sees": sees}

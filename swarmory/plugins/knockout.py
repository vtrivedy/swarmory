"""Knockout plugin: online Bernoulli delivery dropout using pure seeded run.draw(seq, seat)."""


def knockout(p: float = 0.2, kinds: list = ("a.", "m.")):
    """Independently hide each peer delivery matching {kinds} with probability {p}."""
    if not (0.0 <= float(p) <= 1.0):
        raise ValueError("knockout p must be in [0, 1]")
    prob = float(p)
    prefixes = tuple(kinds)

    def sees(fact, seat, run):
        if fact["by"] == seat or fact["kind"].startswith(("sys.", "op.", "judge.")):
            return fact["tick"]
        if any(fact["kind"].startswith(pref) for pref in prefixes):
            if run.draw("knockout", fact["seq"], seat) < prob:
                return None
        return fact["tick"]

    return {"sees": sees}

"""Converge plugin: early-stops a run after `patience` ticks without any line improving."""


def converge(patience: int = 8):
    """Stop the run gracefully after {patience} ticks without a new record on any line."""
    if patience <= 0:
        raise ValueError("converge requires positive patience")

    def emit(fact, run):
        if fact["kind"] != "sys.tick" or run.facts("m.converge.stop"):
            return []
        n = fact["body"]["n"]
        last = max((run.standing(run.line(g))["tick"] for g in run.groups), default=0)
        if n - last < patience:
            return []
        return [{
            "kind": "m.converge.stop",
            "to": "all",
            "group": None,
            "key": f"stop:{n}",
            "body": {"why": "converged", "last_tick": last, "patience": patience},
        }]

    return {"emit": emit}

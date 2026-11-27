"""Winddown plugin: warns all seats to push and submit before ticks or USD budget runs out."""


def winddown(ticks_left: int = 2, budget_frac: float = 0.9):
    """Warn the team when {ticks_left} ticks remain or {budget_frac:.0%} of the USD budget is spent."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick":
            return []
        out = []
        max_ticks = run.limit("run", "ticks")
        if max_ticks is not None and ticks_left > 0:
            rem = max_ticks - fact["tick"]
            if 0 < rem <= ticks_left and not any(f["key"].endswith(":ticks") for f in run.facts("m.winddown.notice")):
                out.append({
                    "kind": "m.winddown.notice",
                    "to": "all",
                    "group": None,
                    "key": "ticks",
                    "body": {"reason": "ticks", "text": f"Only {rem} ticks remain. Push and submit your best work now."},
                })
        max_usd = run.limit("run", "usd")
        rem_usd = run.remaining("run", "usd")
        if max_usd and rem_usd is not None and budget_frac > 0:
            spent_frac = 1.0 - (rem_usd / max_usd)
            if spent_frac >= budget_frac and not any(f["key"].endswith(":budget") for f in run.facts("m.winddown.notice")):
                out.append({
                    "kind": "m.winddown.notice",
                    "to": "all",
                    "group": None,
                    "key": "budget",
                    "body": {"reason": "budget", "text": f"Budget is {spent_frac:.0%} spent. Push and submit your work now."},
                })
        return out

    return {"emit": emit}

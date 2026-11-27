"""Stall plugin: emits a notice (and optional restart) when a line goes quiet for N ticks."""


def stall(after: int = 10, restart: bool = False):
    """After {after} ticks without a new record on a line, emit a stall notice."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick":
            return []
        out = []
        for grp in sorted(run.groups):
            last = run.standing(run.line(grp))["tick"]
            if fact["tick"] - last == after:
                out.append({
                    "kind": "m.stall.notice",
                    "to": grp,
                    "group": grp,
                    "key": f"notice:{grp}:{last}",
                    "body": {"text": f"No record on your line for {after} ticks."},
                })
                if restart:
                    for s in sorted(run.seats):
                        if run.group(s) == grp:
                            out.append({
                                "kind": "m.stall.restart",
                                "to": s,
                                "group": grp,
                                "key": f"restart:{s}:{last}",
                                "body": {"seat": s, "fresh_session": True},
                            })
        return out

    return {"emit": emit}

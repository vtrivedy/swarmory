"""Reset plugin: evolutionary island reset after consecutive non-landing submits."""


def reset(after: int = 3, fresh_session: bool = True):
    """After {after} consecutive non-landing submits, restart seat at line standing tip."""
    if after <= 0:
        raise ValueError("reset requires positive after")

    def emit(fact, run):
        if fact["kind"] != "judge.verdict" or fact["body"].get("landed"):
            return []
        sid = fact["body"].get("id")
        if not sid or sid[0] == "judge":
            return []
        seat, line = sid[0], fact["body"]["line"]
        consec = 1
        for f in reversed(run.facts("")):
            if f["kind"] == "m.reset.restart" and f["body"].get("seat") == seat:
                break
            if f["kind"] == "judge.verdict" and (f["body"].get("id") or [None])[0] == seat:
                if f["body"].get("landed"):
                    break
                consec += 1
        if consec < after or consec % after != 0:
            return []
        best = run.standing(line).get("tip")
        body = {"seat": seat, "fresh_session": bool(fresh_session), **({"reset_to": best} if best else {})}
        return [{"kind": "m.reset.restart", "to": seat, "group": run.group(seat),
                 "key": f"rst:{seat}:{fact['body']['submit_seq']}", "body": body}]

    return {"emit": emit}

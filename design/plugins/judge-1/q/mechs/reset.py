def reset(after=3):
    """After {after} judged attempts in a row that did not land, you are restarted fresh."""
    def emit(fact, run):
        if fact["kind"] != "judge.verdict":
            return []
        seat, streak = fact["body"]["seat"], 0
        for f in run.facts("judge.verdict"):
            if f["seq"] <= fact["seq"] and f["body"]["seat"] == seat:
                streak = 0 if f["body"]["landed"] else streak + 1
        if streak and streak % after == 0:
            return [{"kind": "m.reset.restart", "key": f"#reset:{fact['seq']}", "to": seat, "body": {"seat": seat}}]
        return []
    return {"emit": emit}

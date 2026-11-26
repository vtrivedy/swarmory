def lease(ticks):
    """A take holds a target for your group for {ticks} ticks. You may submit only on a target you hold."""
    def holder(run, group, target):
        live = [f for f in run.facts("a.take")
                if f["group"] == group and f["body"]["target"] == target and run.tick - f["tick"] < ticks]
        return live[-1]["by"] if live else None

    def refuse(act, run):
        if act["kind"] not in ("a.take", "a.submit"):
            return None
        held = holder(run, run.group(act["by"]), act["body"]["target"])
        if act["kind"] == "a.take" and held not in (None, act["by"]):
            return ("held", "another seat in your group holds this target")
        if act["kind"] == "a.submit" and held != act["by"]:
            return ("not_held", "take the target first")
    return {"refuse": refuse}

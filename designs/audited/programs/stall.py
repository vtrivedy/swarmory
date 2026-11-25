"""Stall trigger: after `after` verdicts in a row with no record, tell everyone once on chat/general."""
from swarmory.client import Box

box = Box()
after = box.args.get("after", 4)
state = {"streak": 0, "due": [], "posted": set()}


def apply(e: dict):
    if e.get("type") == "verdict" and e["by"] == "judge":
        state["streak"] = 0 if e["landed"] else state["streak"] + 1
        if state["streak"] == after:
            state["due"].append(e["seq"])
    elif e["topic"] == "chat/general" and e["by"] == box.name:
        state["posted"].add(e["key"])


def act():
    for seq in state["due"]:
        if f"stall/{seq}" not in state["posted"]:
            box.append("chat/general", {"text": f"@all {after} attempts in a row without a record. Try another idea."},
                       key=f"stall/{seq}")
            state["posted"].add(f"stall/{seq}")


box.loop(apply, act, ["judge/", "chat/general"], every=0.25)

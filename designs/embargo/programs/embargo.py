"""Embargo: a record from another cell reaches an agent only at the next conference, which falls every `every`
seconds from the start of the run. A seeded draw, logged on embargo/assign with its probability, gives half the
agents a further delay of up to `delay` seconds. A release sets refs/pub/AGENT/ATTEMPT, the only ref of another
cell the agent may fetch, and tells the agent on to/AGENT."""
import math
import random
import time

from swarmory.client import Box

box = Box()
every, most = box.args.get("every", 30), box.args.get("delay", 10)
state = {"start": None, "agents": {}, "attempts": {}, "records": [], "plan": {}, "sent": set()}


def apply(e: dict):
    topic = e["topic"]
    if topic == "sys/boot":
        state["start"] = e["at"]
    elif topic == "sys/box" and e.get("cmd") and not e.get("program"):
        state["agents"][e["name"]] = e["cell"]
    elif e.get("type") == "attempt":
        state["attempts"][e["id"]] = e
    elif e.get("type") == "verdict" and e["landed"] and state["attempts"][e["attempt"]]["by"] != "judge":
        state["records"].append({**e, "cell": topic.split("/")[1]})
    elif topic == "embargo/assign":
        state["plan"][e["agent"]] = e
    elif topic.startswith("to/") and e["by"] == box.name:
        state["sent"].add(e["key"])


def act():
    now, names = time.time(), sorted(state["agents"])
    rng = random.Random(box.seed)
    delayed = set(rng.sample(names, len(names) // 2))
    for name in names:
        if name not in state["plan"]:
            state["plan"][name] = box.append("embargo/assign", {
                "agent": name, "delayed": name in delayed, "p": 0.5,
                "delay": round(random.Random(f"{box.seed}/{name}").uniform(0, most), 3) * (name in delayed)},
                key=f"assign/{name}")
    for name, cell in state["agents"].items():
        for r in state["records"]:
            key = f"news/{name}/{r['attempt']}"
            conference = state["start"] + every * math.ceil((r["at"] - state["start"]) / every)
            release = conference + state["plan"][name]["delay"]
            if r["cell"] == cell or key in state["sent"] or now < release:
                continue
            ref = f"refs/pub/{name}/{r['attempt']}"
            box.ref(ref, r["tip"])
            box.append(f"to/{name}", {"type": "news", "attempt": r["attempt"], "score": r["score"], "from": r["cell"],
                                      "ref": ref, "conference": conference, "release": release}, key=key)
            state["sent"].add(key)


box.loop(apply, act, ["sys/boot", "sys/box", "judge/", "to/", "embargo/"], every=0.25)

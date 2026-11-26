"""The task board as a service: leases on (group, target) for LEASE ticks. It also vetoes a submit on a target the
seat does not hold, through the judge's `judge/admit` bail event."""
from common import LEASE, SEATS


def tasks(fx, cfg):
    takes = []
    fx.on("log/fact", lambda f, replay: takes.append(f) if f["kind"] == "tasks.take" else None)

    def holder(group, target, tick):
        live = [f for f in takes if SEATS[f["by"]] == group and f["body"]["target"] == target
                and tick - f["tick"] < LEASE]
        return live[-1]["by"] if live else None

    class Tasks:
        def take(self, seat, target, tick, key):
            if holder(SEATS[seat], target, tick) not in (None, seat):
                fx.use("log").append(seat, "refusal", {"act": "take", "why": "held"}, key)
                return
            fx.use("log").append(seat, "tasks.take", {"target": target}, key)

    fx.on("judge/admit", lambda seat, target, text, tick:
          None if holder(SEATS[seat], target, tick) == seat else "not_held")
    fx.provide("tasks", Tasks())


tasks.inject = ("log",)

"""A second agent driver as a P plugin. The driver and the act dispatch live in one plugin, so swapping the policy
means a new plugin that provides `agents` again, restart included."""
from common import SEATS, lazy_policy


def agents_lazy(fx, cfg):
    since = {}
    fx.on("log/fact", lambda f, replay:
          since.setdefault(f["body"]["seat"], []).append((f["tick"], f["seq"])) if f["kind"] == "agents.restart" else None)

    class Agents:
        def restart(self, seat, key):
            fx.use("log").append("agents", "agents.restart", {"seat": seat}, key)

    def turn(tick):
        board, tasks, judge = fx.use("board"), fx.use("tasks"), fx.use("judge")
        for seat in sorted(SEATS):
            upto = fx.use("log").append("agents", "agents.turn", {"seat": seat}, f"#turn:{seat}:{tick}")["seq"]  # replay-turn
            seen = [m for m in board.inbox(seat, tick) if m["seq"] < upto
                    and m["tick"] >= max([t for t, s in since.get(seat, []) if s < upto], default=0)]
            for i, act in enumerate(lazy_policy(seat, tick, seen, cfg["seed"])):
                key = f"{seat}:{tick}:{i}"
                if act["kind"] == "take":
                    tasks.take(seat, act["target"], tick, key)
                elif act["kind"] == "submit":
                    judge.submit(seat, act["target"], act["text"], tick, key)
                else:
                    board.post(seat, act["text"], key)
    fx.on("tick", turn)
    fx.provide("agents", Agents())


agents_lazy.inject = ("log", "board", "tasks", "judge")

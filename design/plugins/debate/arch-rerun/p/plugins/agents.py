"""The seats as a plugin: on each tick, each seat reads its board inbox, runs the scripted policy and dispatches its
acts to the task board, the judge and the board. `restart` gives a seat a fresh memory from that tick on."""
from common import SEATS, policy


def agents(fx, cfg):
    since = {}                                                                                                    # B8-reset
    fx.on("log/fact", lambda f, replay: since.setdefault(f["body"]["seat"], []).append((f["tick"], f["seq"]))  # B8-reset
          if f["kind"] == "agents.restart" else None)                                                         # B8-reset

    class Agents:
        def restart(self, seat, key):                                                                             # B8-reset
            fx.use("log").append("agents", "agents.restart", {"seat": seat}, key)                                 # B8-reset

    def turn(tick):
        board, tasks, judge = fx.use("board"), fx.use("tasks"), fx.use("judge")
        for seat in sorted(SEATS):
            upto = fx.use("log").append("agents", "agents.turn", {"seat": seat}, f"#turn:{seat}:{tick}")["seq"]  # replay-turn
            seen = [m for m in board.inbox(seat, tick) if m["seq"] < upto
                    and m["tick"] >= max([t for t, s in since.get(seat, []) if s < upto], default=0)]                        # B8-reset
            for i, act in enumerate(policy(seat, tick, seen, cfg["seed"])):
                key = f"{seat}:{tick}:{i}"
                if act["kind"] == "take":
                    tasks.take(seat, act["target"], tick, key)
                elif act["kind"] == "submit":
                    judge.submit(seat, act["target"], act["text"], tick, key)
                else:
                    board.post(seat, act["text"], key)
    fx.on("tick", turn)
    fx.provide("agents", Agents())


agents.inject = ("log", "board", "tasks", "judge")


def clock(fx, cfg):
    class Clock:
        def run(self, ticks, start=0):
            log = fx.use("log")
            for n in range(start, ticks):
                log.tick = n
                log.append("clock", "sys.tick", {"n": n}, f"#tick:{n}")
                fx.emit("tick", n)
    fx.provide("clock", Clock())


clock.inject = ("log",)

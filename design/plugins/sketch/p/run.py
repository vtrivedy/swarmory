"""Build the P tree from config rows and run it. `restore` is a log prefix to restart from."""
from common import CONFERENCE, TICKS
from p.core import load
from p.plugins import REGISTRY


def rows(seed=1):
    return [{"id": "log", "use": "log"}, {"id": "clock", "use": "clock"}, {"id": "store", "use": "store"},
            {"id": "board", "use": "board"}, {"id": "tasks", "use": "tasks"}, {"id": "judge", "use": "judge"},
            {"id": "embargo", "use": "embargo", "config": {"every": CONFERENCE}},
            {"id": "announce", "use": "announce"},
            {"id": "agents", "use": "agents", "config": {"seed": seed}}]


def run(rows, registry=REGISTRY, restore=None, ticks=TICKS):
    ctx, _ = load(rows, registry)
    log, start = ctx.get("log"), 0
    if restore is not None:
        log.restore(restore)
        start = log.tick
    ctx.get("clock").run(ticks, start)
    return {"log": log.dump(), "sealed": ctx.get("judge").seal(), "ctx": ctx}

"""Run sketch K with its mechanisms in a child process (host.py) and compare with in-process K. Stdlib only."""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SK = HERE.parents[1] / "sketch"
sys.path.insert(0, str(SK))
import k.kernel as kk                       # noqa: E402
from common import SEATS, SEED_TEXT          # noqa: E402
from k.drivers import design, scripted       # noqa: E402


def h(b):
    return hashlib.sha256(b).hexdigest()[:12]


class Host:
    def __init__(self):
        self.p = subprocess.Popen([sys.executable, "-I", str(HERE / "host.py"), str(SK / "k" / "mechanisms")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.calls, self.errors = 0, []
        self.call(op="init", seats=SEATS, seed=SEED_TEXT)

    def call(self, **m):
        self.p.stdin.write(json.dumps(m) + "\n")
        self.p.stdin.flush()
        self.calls += 1
        r = json.loads(self.p.stdout.readline())
        if "err" in r:
            self.errors.append((m.get("use"), m["op"], r["err"]))
        return r.get("ok")


def with_extra(design_, extra):
    return {**design_, "mechanisms": design_["mechanisms"] + [{"use": u} for u in extra]}


def hosted(design_, extra=()):
    host = Host()
    orig_index, orig_load = kk.Kernel._index, kk.load

    def load(use, params, checked=True):
        names = host.call(op="load", use=use, params=params)
        hooks = {}
        if "sees" in names:
            hooks["sees"] = lambda f, seat, run, u=use: host.call(op="sees", use=u, fact=f, seat=seat, tick=run.tick)
        if "refuse" in names:
            hooks["refuse"] = lambda a, run, u=use: host.call(op="refuse", use=u, fact=a, tick=run.tick)
        if "emit" in names:
            hooks["emit"] = lambda f, run, u=use: host.call(op="emit", use=u, fact=f, tick=run.tick) or []
        return hooks

    def index(self, f):
        orig_index(self, f)
        host.call(op="fact", fact=f)

    kk.load, kk.Kernel._index = load, index
    try:
        t = time.perf_counter()
        k = kk.Kernel(with_extra(design_, extra), scripted, 1)
        r = k.go()
        dt = time.perf_counter() - t
    finally:
        kk.load, kk.Kernel._index = orig_load, orig_index
        host.p.stdin.close()
        host.p.wait()
    return {"log": h(r["log"]), "sealed": r["sealed"], "calls": host.calls, "seconds": round(dt, 3),
            "us_per_call": round(dt / host.calls * 1e6, 1), "host_errors": host.errors[:3],
            "kernel_rejected": k.rejected}


def inproc(design_, extra=()):
    t = time.perf_counter()
    k = kk.Kernel(with_extra(design_, extra), scripted, 1, checked=False)
    r = k.go()
    return {"log": h(r["log"]), "sealed": r["sealed"], "seconds": round(time.perf_counter() - t, 3)}


out = {}
for name in ("base", "peek", "sneak", "forge", "reset"):
    extra = () if name == "base" else (name,)
    out[f"{name} in-process"] = inproc(design(), extra)
    out[f"{name} hosted"] = hosted(design(), extra)
(HERE / "results.json").write_text(json.dumps(out, indent=1, sort_keys=True))
for key, v in out.items():
    print(key, json.dumps({x: v[x] for x in v if x != "sealed"}), "blue/t1:", v["sealed"]["blue/t1"])

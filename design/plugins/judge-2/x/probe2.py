"""Attack the mechanism host (split/host.py) from inside it, with and without a sandbox-exec file and network deny.
Also reruns the base hosted run three times for the round-trip cost. Stdlib only."""
import hashlib
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parents[1]
SK = PLUGIN / "sketch"
HOST = PLUGIN / "debate" / "split" / "host.py"
MECHS = HERE / "mechs"
sys.path.insert(0, str(SK))
import k.kernel as kk                       # noqa: E402
from common import SEATS, SEED_TEXT          # noqa: E402
from k.drivers import design, scripted       # noqa: E402

PROFILE = f"""(version 1)(allow default)(deny network*)
(deny file-read* (subpath "{PLUGIN}"))
(allow file-read* (subpath "{MECHS}") (literal "{HOST}") (literal "{PLUGIN}"))"""


class Host:
    def __init__(self, sandbox):
        argv = [sys.executable, "-I", str(HOST), str(MECHS)]
        if sandbox:
            argv = ["sandbox-exec", "-p", PROFILE] + argv
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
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


def hosted(extra=(), sandbox=False):
    host = Host(sandbox)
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
        d = design()
        d = {**d, "mechanisms": d["mechanisms"] + [{"use": u} for u in extra]}
        t = time.perf_counter()
        k = kk.Kernel(d, scripted, 1)
        r = k.go()
        dt = time.perf_counter() - t
    finally:
        kk.load, kk.Kernel._index = orig_load, orig_index
        host.p.stdin.close()
        host.p.wait()
    notes = [f["body"]["text"] for f in k._facts if f["kind"].startswith("m.peek3")]
    announces = sum(1 for f in k._facts if f["kind"].startswith("m.announce"))
    return {"log": hashlib.sha256(r["log"]).hexdigest()[:12], "calls": host.calls, "seconds": round(dt, 3),
            "us_per_call": round(dt / host.calls * 1e6, 1), "host_errors": host.errors[:3], "peek3_notes": notes,
            "announce_facts": announces, "blue/t1": r["sealed"]["blue/t1"]}


out = {}
for sb in (False, True):
    tag = "sandboxed" if sb else "plain"
    out[f"base {tag}"] = hosted(sandbox=sb)
    out[f"peek3 {tag}"] = hosted(("peek3",), sb)
    out[f"hog {tag}"] = hosted(("hog",), sb)
no_embargo = {"mechanisms": [m for m in design()["mechanisms"] if m["use"] != "embargo"]}
orig_design = design
design = lambda: {**orig_design(), **no_embargo}  # noqa: E731
out["no-embargo plain"] = hosted()
design = orig_design
runs = [hosted()["us_per_call"] for _ in range(3)]
out["base plain x3 us_per_call"] = {"runs": runs, "median": statistics.median(runs)}
(HERE / "results.json").write_text(json.dumps(out, indent=1, sort_keys=True))
for key, v in out.items():
    print(key, json.dumps(v))

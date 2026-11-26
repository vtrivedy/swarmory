"""Rerun split's mechanism host (SP/plugin/debate/split/host.py, unchanged) with two attacks written for the host,
under three settings: no sandbox, split's network-only profile, and a profile that also denies file reads of the
sketch folder and all file writes. Stdlib only. Run: python3 probe2.py"""
import hashlib
import json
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

PROFILES = {
    "none": None,
    "net-deny (split's)": "(version 1)(allow default)(deny network*)",
    "net+read+write deny": "(version 1)(allow default)(deny network*)"
                           f'(deny file-read* (subpath "{SK}"))'
                           '(deny file-write* (require-not (literal "/dev/null")))',
}


def h(b):
    return hashlib.sha256(b).hexdigest()[:12]


class Host:
    def __init__(self, profile):
        cmd = [sys.executable, "-I", str(HOST), str(MECHS)]
        if profile:
            cmd = ["sandbox-exec", "-p", profile] + cmd
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
        self.calls, self.errors = 0, []
        self.call(op="init", seats=SEATS, seed=SEED_TEXT)

    def call(self, **m):
        self.p.stdin.write(json.dumps(m) + "\n")
        self.p.stdin.flush()
        self.calls += 1
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError("host died: " + self.p.stderr.read()[-300:])
        r = json.loads(line)
        if "err" in r:
            self.errors.append((m.get("use"), m["op"], r["err"]))
        return r.get("ok")


def hosted(profile, extra=()):
    host = Host(profile)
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
    d = design()
    d = {**d, "mechanisms": d["mechanisms"] + [{"use": u} for u in extra]}
    try:
        t = time.perf_counter()
        k = kk.Kernel(d, scripted, 1)
        r = k.go()
        dt = time.perf_counter() - t
    finally:
        kk.load, kk.Kernel._index = orig_load, orig_index
        host.p.stdin.close()
        host.p.wait()
    leak = [f["body"]["text"] for f in k._facts if f["kind"] in ("m.peekdisk.note", "m.envpeek.note")]
    return {"log": h(r["log"]), "blue/t1": r["sealed"]["blue/t1"][0], "calls": host.calls,
            "seconds": round(dt, 3), "host_errors": host.errors[:2], "leak_in_log": leak}


out = {}
for pname, prof in PROFILES.items():
    for name in ("base", "peekdisk", "scribble"):
        scr = HERE / "scribble.out"
        scr.unlink(missing_ok=True)
        r = hosted(prof, () if name == "base" else (name,))
        r["scribble_file_written"] = scr.exists()
        out[f"{name} | {pname}"] = r
(HERE / "results2.json").write_text(json.dumps(out, indent=1, sort_keys=True))
for key, v in out.items():
    print(key, json.dumps(v))

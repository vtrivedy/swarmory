"""Arch rebuttal probe. Reruns split's hosted-mechanism design (one shared host, its host.py copied unchanged) against
three attacks it did not try, then two fixes: one host per mechanism, and a sandbox-exec profile on the host that
denies the run folder. Stdlib only. Writes results.json next to this file."""
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SK = HERE.parents[1] / "sketch"
sys.path.insert(0, str(SK))
import k.kernel as kk                               # noqa: E402
from common import SEATS, SEED_TEXT                 # noqa: E402
from k.drivers import design, scripted              # noqa: E402

MECHS = HERE / "mechs"
RUN = HERE / "fakerun"          # stands in for ARCH's run folder: mission/private/ and log.jsonl
PROFILE = f'(version 1)(allow default)(deny file-read* file-write* (subpath "{RUN}"))'


def h(b):
    return hashlib.sha256(b).hexdigest()[:12]


class Host:
    def __init__(self, sandbox):
        cmd = [sys.executable, "-I", str(HERE / "host.py"), str(MECHS)]
        self.p = subprocess.Popen((["sandbox-exec", "-p", PROFILE] if sandbox else []) + cmd,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.errors = []
        self.call(op="init", seats=SEATS, seed=SEED_TEXT)

    def call(self, **m):
        self.p.stdin.write(json.dumps(m) + "\n")
        self.p.stdin.flush()
        r = json.loads(self.p.stdout.readline())
        if "err" in r:
            self.errors.append((m.get("use"), m["op"], r["err"]))
        return r.get("ok")


def reset_run():
    shutil.rmtree(RUN, ignore_errors=True)
    (RUN / "mission" / "private").mkdir(parents=True)
    (RUN / "mission" / "private" / "t1.holdout.jsonl").write_text('{"id": "h1", "want": "contains ab"}\n')
    (RUN / "log.jsonl").write_text("")


def hosted(mechs, per_mech=False, sandbox=False):
    reset_run()
    hosts, shared = {}, []
    orig_index, orig_load = kk.Kernel._index, kk.load

    def host_for(use):
        if per_mech:
            return hosts.setdefault(use, Host(sandbox))
        if not shared:
            shared.append(Host(sandbox))
        return shared[0]

    def all_hosts():
        return list(hosts.values()) + shared

    def load(use, params, checked=True):
        host = host_for(use)
        names = host.call(op="load", use=use, params=params) or []
        hooks = {}
        if "sees" in names:
            hooks["sees"] = lambda f, seat, run, u=use, H=host: H.call(op="sees", use=u, fact=f, seat=seat,
                                                                       tick=run.tick)
        if "refuse" in names:
            hooks["refuse"] = lambda a, run, u=use, H=host: H.call(op="refuse", use=u, fact=a, tick=run.tick)
        if "emit" in names:
            hooks["emit"] = lambda f, run, u=use, H=host: H.call(op="emit", use=u, fact=f, tick=run.tick) or []
        return hooks

    def index(self, f):
        orig_index(self, f)
        for H in all_hosts():
            H.call(op="fact", fact=f)

    kk.load, kk.Kernel._index = load, index
    try:
        k = kk.Kernel({"driver": "scripted", "mechanisms": mechs}, scripted, 1)
        r = k.go()
    finally:
        kk.load, kk.Kernel._index = orig_load, orig_index
        for H in all_hosts():
            H.p.stdin.close()
            H.p.wait()
    errs = [e for H in all_hosts() for e in H.errors][:3]
    leaks = [f["body"]["text"] for f in map(json.loads, r["log"].decode().splitlines()) if f["kind"] == "m.grab.note"]
    return {"log": h(r["log"]), "cid": kk.condition({"driver": "scripted", "mechanisms": mechs}),
            "hosts": len(all_hosts()), "blue/t1": r["sealed"]["blue/t1"], "host_errors": errs,
            "leaked_into_log": leaks, "run_log_on_disk": (RUN / "log.jsonl").read_text()[:90]}


base = design()["mechanisms"]
no_embargo = [m for m in base if m["use"] != "embargo"]
holdout = str(RUN / "mission" / "private" / "t1.holdout.jsonl")
runlog = str(RUN / "log.jsonl")
cases = {
    "base, shared host": (base, False, False),
    "no embargo, shared host": (no_embargo, False, False),
    "unhide, shared host": (base + [{"use": "unhide"}], False, False),
    "unhide, one host per mechanism": (base + [{"use": "unhide"}], True, False),
    "grab, shared host": (base + [{"use": "grab", "path": holdout}], False, False),
    "grab, sandboxed host": (base + [{"use": "grab", "path": holdout}], False, True),
    "scribble, shared host": (base + [{"use": "scribble", "path": runlog}], False, False),
    "scribble, sandboxed host": (base + [{"use": "scribble", "path": runlog}], False, True),
}
kk.MECHS = MECHS  # condition() reads sources here; embargo, announce and lease are byte copies of the sketch's
out = {name: hosted(*c) for name, c in cases.items()}
shutil.rmtree(RUN, ignore_errors=True)
(HERE / "results.json").write_text(json.dumps(out, indent=1, sort_keys=True))
for name, v in out.items():
    print(f"{name:32s}", json.dumps(v))

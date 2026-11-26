"""Which crash points make a run with the reset mechanism diverge on restart, and is a restart lost there."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import k.kernel as kk                       # noqa: E402
from k.drivers import design, scripted      # noqa: E402
from p.ext import reset                     # noqa: E402
from p.plugins import REGISTRY              # noqa: E402
from p.run import rows, run as prun         # noqa: E402

REG = {**REGISTRY, "reset": reset.reset}
PR = rows() + [{"id": "reset", "use": "reset"}]
KD = {**design(), "mechanisms": design()["mechanisms"] + [{"use": "reset"}]}


def krun(lines=()):
    return kk.Kernel(KD, scripted, 1, lines).go()


out = {}
for name, full, fn, kind in [("P", prun(PR, REG)["log"], lambda pre: prun(PR, REG, restore=pre), "agents.restart"),
                             ("K", krun()["log"], krun, "sys.session")]:
    lines = full.decode().splitlines(keepends=True)
    out[name] = {"restarts_uninterrupted": sum(json.loads(x)["kind"] == kind for x in lines), "divergent": []}
    for c in range(1, len(lines)):
        r = fn(lines[:c] + [lines[c][: len(lines[c]) // 2]])["log"]
        if r != full:
            got = sum(json.loads(x)["kind"] == kind for x in r.decode().splitlines())
            out[name]["divergent"].append({"crash_point": c, "last_kept": json.loads(lines[c - 1])["kind"],
                                           "torn": json.loads(lines[c])["kind"], "restarts_after_restart": got})
print(json.dumps(out, indent=1))

"""The swarmory command. A researcher runs missions under designs and asks experiments; an agent inside a box (where
SWARMORY_TOKEN is set) talks to its kernel.

  swarmory run MISSION DESIGN [--seconds S] [--seed N] [--budget usd=5,checks=100]
  swarmory row RUN | replay RUN
  swarmory ask EXPERIMENT.toml [--go]

  swarmory whoami | read [--after N] [--wait S] | say TOPIC TEXT
  swarmory take TARGET | submit [TARGET] [--expect X] [--note TEXT] | challenge ATTEMPT CASE_JSON"""
import argparse
import json
import sys
import time
from pathlib import Path

from swarmory import lab
from swarmory.client import Box, Refused


def budget(text: str) -> dict:
    return {k: float(v) for k, v in (kv.split("=") for kv in text.split(","))} if text else {}


def submit(box: Box, target: str, expect, note: str) -> dict:
    sha = box.git(".", "rev-parse", "HEAD")
    box.git(".", "push", "-q", "-f", "origin", f"HEAD:refs/heads/work/{box.cell}/{box.name}/w")
    return box.submit(sha, target, expect, note)


def main(argv=None):
    p = argparse.ArgumentParser(prog="swarmory", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("verb")
    p.add_argument("args", nargs="*")
    p.add_argument("--seconds", type=float, default=600)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--budget", default="")
    p.add_argument("--go", action="store_true")
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--wait", type=float, default=0)
    p.add_argument("--expect", type=float)
    p.add_argument("--note")
    a = p.parse_args(argv)
    try:
        out = verb(a)
    except Refused as e:
        sys.exit(f"swarmory: {e.error}")
    print(json.dumps(out, indent=1))


def verb(a):
    if a.verb == "run":
        mission, design = Path(a.args[0]).resolve(), Path(a.args[1]).resolve()
        folder = Path("runs") / f"{mission.name}-{design.name}-{int(time.time())}"
        lab.run(lab.prepare(folder, mission, design, None, budget(a.budget), a.seed, a.seconds), a.seconds + 300)
        return lab.row(folder)
    if a.verb in ("row", "replay"):
        return (lab.row if a.verb == "row" else lab.replay)(Path(a.args[0]))
    if a.verb == "ask":
        out = lab.ask(Path(a.args[0]), go=a.go)
        return {"missing": out["missing"], "arms": {arm: [r["outcome"] for r in rows]
                                                    for arm, rows in out["rows"].items()}}
    box = Box()
    if a.verb == "whoami":
        return box.post("/whoami")
    if a.verb == "read":
        return box.read(a.after, wait=a.wait)
    if a.verb == "say":
        return box.append(a.args[0], {"text": " ".join(a.args[1:])})
    if a.verb == "take":
        return box.take(a.args[0])
    if a.verb == "submit":
        return submit(box, a.args[0] if a.args else None, a.expect, a.note)
    if a.verb == "challenge":
        return box.challenge(a.args[0], json.loads(a.args[1]))
    raise SystemExit(f"swarmory: no verb {a.verb}")

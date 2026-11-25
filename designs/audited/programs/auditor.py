"""Auditor: runs each landed attempt and the mission's seed on seeded random inputs, and challenges the attempt with
the first input where they disagree. The judge upholds a challenge only if the seed passes the case and the attempt
fails it, then strikes and moves the line back."""
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

from swarmory.client import Box

RUNNER = """import json, sys
sys.path.insert(0, '.')
import solution as s
def run(f, a):
    try:
        return str(getattr(s, f)(a))
    except Exception as e:
        return repr(e)
print(json.dumps([run(f, a) for f, a in json.load(sys.stdin)]))"""
box = Box()
probes, samples = box.args.get("probes", []), box.args.get("samples", 30)
state = {"attempts": {}, "landed": {}, "audited": set()}
Path("repo").mkdir(exist_ok=True)
box.git("repo", "init", "-q")


def answers(source: str, cases: list) -> list:
    with tempfile.TemporaryDirectory() as d:
        Path(d, "solution.py").write_text(source)
        p = subprocess.run([sys.executable, "-I", "-c", RUNNER], cwd=d, input=json.dumps(cases), capture_output=True,
                           text=True, timeout=30)
    return json.loads(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 else [None] * len(cases)


def source(rev: str) -> str:
    box.git("repo", "fetch", "-q", box.remote(), rev)
    return subprocess.run(["git", "show", "FETCH_HEAD:solution.py"], cwd="repo", capture_output=True, text=True).stdout


def apply(e: dict):
    if e.get("type") == "attempt":
        state["attempts"][e["id"]] = e
    elif e.get("type") == "verdict" and e["landed"] and state["attempts"][e["attempt"]]["by"] != "judge":
        state["landed"][e["attempt"]] = e["tip"]
    elif e["topic"].startswith("audit/"):
        state["audited"].add(e["attempt"])


def act():
    for aid, tip in list(state["landed"].items()):
        if aid in state["audited"]:
            continue
        rng = random.Random(f"{box.seed}/{aid}")
        cases = [[f, rng.randint(lo, hi)] for f, lo, hi in (rng.choice(probes) for _ in range(samples))]
        want, got = answers(source("refs/seed"), cases), answers(source(tip), cases)
        case = next((c for c, w, g in zip(cases, want, got) if w != g), None)
        box.append(f"audit/{box.name}", {"attempt": aid, "case": case, "samples": len(cases)}, key=f"audit/{aid}")
        state["audited"].add(aid)
        if case:
            box.challenge(aid, case)


box.loop(apply, act, ["judge/", "audit/"], every=0.25)

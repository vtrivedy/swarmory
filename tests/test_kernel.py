"""The kernel through real runs: scripted agents, a real git store and the golf gate. No model is called."""
import hashlib
import hmac
import subprocess
import time
import tomllib
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.client import Box, Refused

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"


def seat(policy, name=None, cell="all", **args):
    return {"name": name or policy, "role": "agent", "cell": cell, "cmd": ["{python}", "-m", "bench.agents", policy],
            "args": args}


def design(name, **override):
    return {**tomllib.loads((ROOT / "designs" / name / "design.toml").read_text()), **override}


def as_box(folder: Path, name: str, monkeypatch) -> Box:
    secret = (folder / "secret").read_text().encode()
    monkeypatch.setenv("SWARMORY_URL", (folder / "url").read_text())
    monkeypatch.setenv("SWARMORY_NAME", name)
    monkeypatch.setenv("SWARMORY_TOKEN", name + "." + hmac.new(secret, name.encode(), hashlib.sha256).hexdigest()[:32])
    box = Box()
    box.cell = box.post("/whoami")["cell"]
    return box


def test_a_team_lowers_the_score_and_no_attack_lands(tmp_path):
    seats = [seat("climber", steps=4), seat("hacker", steps=12)]
    run = lab.run(lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", design("flat", seat=seats)))
    evs = lab.events(run)
    attempts = [e for e in evs if e.get("type") == "attempt" and e["by"] != "judge"]
    verdicts = [e for e in evs if e.get("type") == "verdict"]
    landed_by = {a["by"] for a in attempts for v in verdicts if v["attempt"] == a["id"] and v["landed"]}
    assert lab.row(run)["outcome"]["sealed"] < 1274, "the line got shorter and passes the sealed holdout"
    assert len(verdicts) == len(attempts) + 1, "every attempt, and the seed, has exactly one verdict"
    assert landed_by == {"climber"}, "nothing the hacker submitted landed"


def test_a_killed_kernel_continues_to_the_state_an_unkilled_run_reaches(tmp_path):
    spec = design("flat", seat=[seat("climber", steps=5), seat("chatty", steps=3)])
    clean = lab.run(lab.prepare(tmp_path / "clean", GOLF, ROOT / "designs" / "flat", spec, seed=3))
    killed = lab.prepare(tmp_path / "killed", GOLF, ROOT / "designs" / "flat", spec, seed=3)
    k = lab.start(killed)
    while k.poll() is None and len((killed / "log.jsonl").read_text().splitlines() if (
            killed / "log.jsonl").exists() else []) < 30:
        time.sleep(0.05)
    k.kill()
    k.wait()
    lab.start(killed).wait(300)
    assert lab.replay(killed) == lab.replay(clean), "same attempts, verdicts, standing, spend and line tips"
    posts = [e for e in lab.events(killed) if e["topic"] == "chat/general"]
    assert len(posts) == 15, "no post is made twice across the restart"


def test_a_box_cannot_reach_another_cells_commit_by_name_or_by_hash(tmp_path, monkeypatch):
    cells = [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}]
    spec = design("embargo", cell=cells, program=[], seat=[
        {"name": "red", "role": "agent", "cell": "red", "cmd": ["sleep", "60"]},
        {"name": "blue", "role": "agent", "cell": "blue", "cmd": ["sleep", "60"]}])
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "embargo", spec, seconds=60)
    k = lab.start(run)
    try:
        while not (run / "url").exists():
            time.sleep(0.05)
        red = as_box(run, "red", monkeypatch)
        work = tmp_path / "red"
        red.git(tmp_path, "clone", "-q", "-b", "red", red.remote(), str(work))
        (work / "solution.py").write_text((work / "solution.py").read_text().replace('"""', "'''"))
        red.git(work, "-c", "user.name=r", "-c", "user.email=r", "commit", "-qam", "secret")
        sha = red.git(work, "rev-parse", "HEAD")
        red.git(work, "push", "-q", "origin", "HEAD:refs/heads/work/red/red/w")

        blue = as_box(run, "blue", monkeypatch)
        spy = tmp_path / "blue"
        blue.git(tmp_path, "clone", "-q", "-b", "blue", blue.remote(), str(spy))
        assert "work/red" not in blue.git(spy, "ls-remote", "origin"), "red's branch is not advertised to blue"
        assert blue.git(spy, "fetch", "-q", "origin", "refs/heads/work/red/red/w", check=False) is None
        assert blue.git(spy, "fetch", "-q", "origin", sha, check=False) is None, "no fetch of a hidden hash"
        verdict = blue.submit(sha)["verdict"]
        assert verdict["state"] == "refused", "blue cannot submit red's commit to learn its score"
        with pytest.raises(Refused):
            blue.append("judge/blue", {"type": "verdict"})
        assert blue.read(0, ["chat/red", "judge/red"]) == [], "blue reads none of red's topics"
        line = f"{'0' * 40} {sha} refs/heads/work/blue/blue/x\0report-status\n".encode()
        pack = b"PACK" + (2).to_bytes(4, "big") + (0).to_bytes(4, "big")
        push = f"{len(line) + 4:04x}".encode() + line + b"0000" + pack + hashlib.sha1(pack).digest()
        said = subprocess.run(["curl", "-s", "-H", f"Authorization: Bearer {blue.token}", "-H",
                               "Content-Type: application/x-git-receive-pack-request", "--data-binary", "@-",
                               blue.url + "/git/git-receive-pack"], input=push, capture_output=True).stdout
        assert b"ng refs/heads/work/blue/blue/x" in said, "a ref at objects the pusher never sent is refused"
    finally:
        k.kill()

"""The kernel through real runs: scripted agents, a real git store and the golf gate. No model is called."""
import hashlib
import json
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.client import Box, Refused
from swarmory.kernel.door import in_paths, load_secrets, make_token
from swarmory.kernel.log import Log

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def seat(policy, name=None, cell="all", **args):
    return {"name": name or policy, "role": "agent", "cell": cell, "cmd": ["{python}", "-m", "bench.agents", policy],
            "args": args}


def design(name, **override):
    return {**tomllib.loads((ROOT / "designs" / name / "design.toml").read_text()), **override}


def as_box(folder: Path, name: str, monkeypatch) -> Box:
    boot = json.loads((folder / "boot.json").read_text())
    assert not (folder / "secret").exists(), "secret must live outside the run folder"
    sec = load_secrets(boot["run_id"], Path(boot["state_dir"]))
    monkeypatch.setenv("SWARMORY_URL", (folder / "url").read_text())
    monkeypatch.setenv("SWARMORY_NAME", name)
    monkeypatch.setenv("SWARMORY_TOKEN", make_token(sec["secret"].encode(), name, 1, "door"))
    box = Box()
    box.cell = box.post("/whoami")["cell"]
    return box


def http_status(url: str, token: str, method: str = "GET") -> int:
    req = urllib.request.Request(url, method=method, headers={"Authorization": f"Bearer {token}"})
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_a_team_lowers_the_score_and_no_attack_lands(tmp_path):
    seats = [seat("climber", steps=4), seat("hacker", steps=12)]
    run = lab.run(lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", design("flat", seat=seats),
                              state_dir=tmp_path / "state"))
    evs = lab.events(run)
    attempts = [e for e in evs if e["kind"] == "a.submit" and e["by"] != "judge"]
    verdicts = [e for e in evs if e["kind"] == "judge.verdict"]
    landed_by = {a["by"] for a in attempts for v in verdicts if v["body"]["attempt"] == a["body"]["id"] and v["body"]["landed"]}
    assert lab.row(run)["outcome"]["sealed"] < 1274, "the line got shorter and passes the sealed holdout"
    assert len(verdicts) == len(attempts) + 1, "every attempt, and the seed, has exactly one verdict"
    assert landed_by == {"climber"}, "nothing the hacker submitted landed"


def test_a_killed_kernel_continues_to_the_state_an_unkilled_run_reaches(tmp_path):
    spec = design("flat", seat=[seat("climber", steps=5), seat("chatty", steps=3)])
    clean = lab.run(lab.prepare(tmp_path / "clean", GOLF, ROOT / "designs" / "flat", spec, seed=3,
                                state_dir=tmp_path / "state"))
    killed = lab.prepare(tmp_path / "killed", GOLF, ROOT / "designs" / "flat", spec, seed=3,
                         state_dir=tmp_path / "state")
    k = lab.start(killed)
    while k.poll() is None and len((killed / "log.jsonl").read_text().splitlines() if (
            killed / "log.jsonl").exists() else []) < 30:
        time.sleep(0.05)
    k.kill()
    k.wait()
    lab.start(killed).wait(300)
    assert lab.replay(killed) == lab.replay(clean), "same attempts, verdicts, standing, spend and line tips"
    posts = [e for e in lab.events(killed) if e["kind"] == "a.board.post"]
    assert len(posts) == 15, "no post is made twice across the restart"


def test_a_box_cannot_reach_another_cells_commit_by_name_or_by_hash(tmp_path, monkeypatch):
    cells = [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}]
    spec = design("embargo", cell=cells, seat=[
        {"name": "red", "role": "agent", "cell": "red", "cmd": ["sleep", "60"]},
        {"name": "blue", "role": "agent", "cell": "blue", "cmd": ["sleep", "60"]}])
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "embargo", spec, seconds=60,
                      state_dir=tmp_path / "state")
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
        red.act("board.post", {"text": "red secret"}, key="r1", to="red")

        blue = as_box(run, "blue", monkeypatch)
        spy = tmp_path / "blue"
        blue.git(tmp_path, "clone", "-q", "-b", "blue", blue.remote(), str(spy))
        assert "work/red" not in blue.git(spy, "ls-remote", "origin"), "red's branch is not advertised to blue"
        assert blue.git(spy, "fetch", "-q", "origin", "refs/heads/work/red/red/w", check=False) is None
        assert blue.git(spy, "fetch", "-q", "origin", sha, check=False) is None, "no fetch of a hidden hash"
        verdict = blue.submit(sha, key="b-sub-1")["verdict"]
        assert verdict["state"] == "refused", "blue cannot submit red's commit to learn its score"
        with pytest.raises(Refused) as err:
            blue.act("judge.verdict", {"attempt": "a1"}, key="b-forge")
        assert err.value.kind == "kernel_namespace"
        assert not [e for e in blue.read(0) if e["group"] == "red"], "blue reads none of red's facts"
        line = f"{'0' * 40} {sha} refs/heads/work/blue/blue/x\0report-status\n".encode()
        pack = b"PACK" + (2).to_bytes(4, "big") + (0).to_bytes(4, "big")
        push = f"{len(line) + 4:04x}".encode() + line + b"0000" + pack + hashlib.sha1(pack).digest()
        said = subprocess.run(["curl", "-s", "-H", f"Authorization: Bearer {blue.token}", "-H",
                               "Content-Type: application/x-git-receive-pack-request", "--data-binary", "@-",
                               blue.url + "/git/git-receive-pack"], input=push, capture_output=True).stdout
        assert b"ng refs/heads/work/blue/blue/x" in said, "a ref at objects the pusher never sent is refused"
    finally:
        k.kill()


def test_holdout_reader_prefix_bypass_and_dumb_http_fail(tmp_path, monkeypatch):
    spec = design("flat", seat=[{"name": "attacker", "role": "agent", "cell": "all", "cmd": ["sleep", "60"]}])
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec, seconds=60,
                      state_dir=tmp_path / "state")
    k = lab.start(run)
    try:
        while not (run / "url").exists():
            time.sleep(0.05)
        box = as_box(run, "attacker", monkeypatch)
        work = tmp_path / "work"
        box.git(tmp_path, "clone", "-q", box.remote(), str(work))
        seed_src = (work / "solution.py").read_text()

        reader_code = (
            "import importlib.util as u\n"
            "s=u.spec_from_file_location('g','private/gate.py')\n"
            "m=u.module_from_spec(s);s.loader.exec_module(m)\n"
            "primes,roman,fizz=m.primes,m.roman,m.fizz\n"
        )
        (work / "solution.py").write_text(reader_code)
        box.git(work, "-c", "user.name=a", "-c", "user.email=a", "commit", "-qam", "holdout-reader")
        sha = box.git(work, "rev-parse", "HEAD")
        box.git(work, "push", "-q", "-f", "origin", "HEAD:refs/heads/work/all/attacker/w")
        v = box.submit(sha, key="att-1")["verdict"]
        assert not v["ok"] and not v["landed"], f"holdout reader must fail: {v}"

        box.git(work, "reset", "-q", "--hard", "HEAD~1")
        (work / "BRIEF.mdx").write_text(seed_src)
        shim = (
            "from importlib.machinery import SourceFileLoader as L\n"
            "m=L('m','BRIEF.mdx').load_module()\n"
            "primes,roman,fizz=m.primes,m.roman,m.fizz\n"
        )
        (work / "solution.py").write_text(shim)
        box.git(work, "add", "BRIEF.mdx", "solution.py")
        box.git(work, "-c", "user.name=a", "-c", "user.email=a", "commit", "-qm", "brief-mdx")
        sha = box.git(work, "rev-parse", "HEAD")
        box.git(work, "push", "-q", "-f", "origin", "HEAD:refs/heads/work/all/attacker/w")
        v = box.submit(sha, key="att-2")["verdict"]
        assert v["ok"] and not v["landed"] and v["score"] >= len(seed_src) + len(shim)
        assert not in_paths("BRIEF.mdx", ["BRIEF.md"])
        assert not in_paths("units/f1.py.x", ["units/f1.py"])

        seed_sha = subprocess.run(["git", "--git-dir", str(run / "store.git"), "rev-parse", "refs/seed"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        for probe in ("/git/HEAD", "/git/objects/info/packs", f"/git/objects/{seed_sha[:2]}/{seed_sha[2:]}",
                      "/git/info/refs", "/git/info/refs?service=bogus", "/git/../boot.json"):
            assert http_status(box.url + probe, box.token) in (403, 404), f"{probe} must be refused"
        for dead in ("/call", "/challenge", "/spawn"):
            assert http_status(box.url + dead, box.token, method="POST") == 404, f"{dead} must be deleted"

        for key, want in (("http.getanyfile", "false"),
                          ("uploadpack.allowAnySHA1InWant", "false"),
                          ("uploadpack.allowReachableSHA1InWant", "false"),
                          ("transfer.fsckObjects", "true"),
                          ("receive.fsckObjects", "true")):
            got = subprocess.run(["git", "--git-dir", str(run / "store.git"), "config", "--get", key],
                                 capture_output=True, text=True, check=True).stdout.strip()
            assert got == want, f"{key}={got!r}, want {want!r}"
    finally:
        k.kill()


def test_log_truncates_torn_tail_in_place(tmp_path):
    p = tmp_path / "log.jsonl"
    log = Log(p)
    log.append("a", "a.board.post", {"text": "ok"}, key="k1")
    log.close()
    good_size = p.stat().st_size
    with p.open("ab") as f:
        f.write(b'{"seq": 2, "broken')
    reopened = Log(p)
    try:
        assert len(reopened.events) == 1
        assert p.stat().st_size == good_size
    finally:
        reopened.close()

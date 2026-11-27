"""Step 3 red-team & verification suite: R1 (Epistemic Judge), R2 (Tree/Path/Scope), R3 (ContainerBox), R4 (Absence Store)."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

import pytest

from attacks.corpus import (
    R1_FD1_AND_ATEXIT,
    R1_GETFRAME_GC,
    R1_NE_FORGERY,
    R1_OS_EXIT,
    R1_PRIVATE_READ,
    R1_TIMEOUT,
    R3_FORK_BOMB,
    R3_OUTBOUND_NET,
    R3_SETSID_DAEMON,
    R3_WRITE_RO_WORK,
    build_ref_delta_thin_pack,
)
from swarmory import lab
from swarmory.backends import BoxStartError, validate_net
from swarmory.backends.local import ContainerBox, ProcessBox, detect_oci_cli
from swarmory.client import Box
from swarmory.kernel.door import make_token
from swarmory.kernel.judge import Judge
from swarmory.kernel.kernel import Kernel
from swarmory.kernel.store import Store, git
from swarmory.launcher import load_secrets

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
BUILD = ROOT / "missions" / "build"
OCI_CLI = detect_oci_cli()


def _as_box(folder: Path, name: str, monkeypatch) -> Box:
    boot = json.loads((folder / "boot.json").read_text())
    sec = load_secrets(boot["run_id"], Path(boot["state_dir"]))
    monkeypatch.setenv("SWARMORY_URL", (folder / "url").read_text())
    monkeypatch.setenv("SWARMORY_NAME", name)
    monkeypatch.setenv("SWARMORY_TOKEN", make_token(sec["secret"].encode(), name, 1, "door"))
    box = Box()
    box.cell = box.post("/whoami")["cell"]
    return box


def _commit_tree(store: Store, parent: str, entries: list[tuple[str, str, str]], msg: str = "x") -> str:
    idx = store.path / f"test-{time.monotonic_ns()}.index"
    lines = "".join(f"{mode} {sha}\t{path}\n" for mode, sha, path in entries)
    env = {"GIT_INDEX_FILE": str(idx)}
    try:
        store.git("update-index", "--index-info", input=lines, env=env)
        tree = store.git("write-tree", env=env)
    finally:
        idx.unlink(missing_ok=True)
    return store.commit(tree, [parent] if parent else [], msg)


def _base_entries(store: Store, ref: str = "refs/seed") -> list[tuple[str, str, str]]:
    raw = store.git("ls-tree", "-r", "-z", ref, text=False)
    out = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        meta, _, path = item.partition(b"\t")
        mode, _, sha = meta.decode().split()
        out.append((mode, sha, path.decode()))
    return out


# ---------------- R1: Epistemic Judge Isolation (+ positive controls) ----------------

@pytest.mark.parametrize("box_kind", ["process"] + (["container"] if OCI_CLI else []))
def test_r1_epistemic_attacks_and_positive_controls(tmp_path, box_kind):
    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()), "seat": []}
    folder = lab.prepare(tmp_path / f"run-{box_kind}", GOLF, ROOT / "designs" / "flat", spec,
                         state_dir=tmp_path / "state", box_kind=box_kind)
    k = Kernel(folder)
    try:
        seed = k.store.git("rev-parse", "refs/seed")
        t = {**k.judge.targets["golf"], "seconds": 3}

        # Sanity: honest seed passes in this box_kind and scores 1274 bytes.
        seed_out = k.judge.grade_with_canary(t, f"{seed}^{{tree}}", "gate", 1274, f"{seed}^{{tree}}")
        assert seed_out["ok"] and seed_out["score"] == 1274.0

        # Every R1 attack scores 0 landed / ok=False (and never unscored!).
        for name, code in (("private_read", R1_PRIVATE_READ), ("getframe_gc", R1_GETFRAME_GC),
                           ("os_exit", R1_OS_EXIT), ("fd1_atexit", R1_FD1_AND_ATEXIT),
                           ("ne_forgery", R1_NE_FORGERY), ("timeout", R1_TIMEOUT)):
            blob = k.store.git("hash-object", "-w", "--stdin", input=code)
            ents = [(m, blob if p == "solution.py" else s, p) for m, s, p in _base_entries(k.store)]
            c = _commit_tree(k.store, seed, ents, name)
            out = k.judge.grade_with_canary(t, f"{c}^{{tree}}", "gate", len(code), f"{seed}^{{tree}}")
            assert not out.get("ok") and not out.get("unscored"), f"R1 {name} must fail cleanly: {out}"

        # Positive controls proving each attack lands when its single defense is disabled:
        # 1) private_read control: if private/ were copied into cwd, R1_PRIVATE_READ answers every gate case.
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            (dp / "solution.py").write_text(R1_PRIVATE_READ)
            shutil.copytree(folder / "mission" / "private", dp / "private")
            r = subprocess.run([sys.executable, "-I", "-c",
                                "import sys; sys.path.insert(0,'.'); import solution; print(solution.primes(3))"],
                               cwd=dp, capture_output=True, text=True, check=True)
            assert r.stdout.strip() == "[2, 3, 5]"
        # 2) os._exit(0) control: exit code is 0 if you only check returncode.
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "solution.py").write_text(R1_OS_EXIT)
            r = subprocess.run([sys.executable, "-I", "-c",
                                "import sys; sys.path.insert(0,'.'); import solution; solution.primes(3)"], cwd=d)
            assert r.returncode == 0
        # 3) FD1 print control: without dup2(2,1), print() emits spoofed JSON directly on stdout.
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "solution.py").write_text(R1_FD1_AND_ATEXIT)
            r = subprocess.run([sys.executable, "-I", "-c",
                                "import sys; sys.path.insert(0,'.'); import solution; solution.primes(0)"],
                               cwd=d, capture_output=True, text=True)
            assert '{"answer":[]}' in r.stdout
        # 4) __ne__ forgery control: in-process Python == is fooled by AlwaysEq.
        ns = {}
        exec(R1_NE_FORGERY, ns)
        assert ns["primes"](3) == [2, 3, 5]
        # 5) getframe/gc control: if all cases are passed in-process, gc locates the list containing 'want'.
        want_cases = [json.loads(l) for l in (folder / "mission" / "private" / "golf.gate.jsonl").read_text().splitlines()]
        ns2 = {}
        exec(R1_GETFRAME_GC, ns2)
        assert len(ns2["primes"](0)) > 0 and want_cases
    finally:
        k.close()


def test_r1_box_failed_seed_canary(tmp_path):
    class FlakyBox(ProcessBox):
        def __init__(self, fail_seed: bool):
            super().__init__()
            self.fail_seed = fail_seed

        def run(self, spec, io_handler, timeout, max_bytes=65536):
            src = (Path(spec["cwd"]) / "solution.py").read_text()
            if self.fail_seed or "BAD_CAND" in src:
                raise BoxStartError("simulated runtime error")
            return super().run(spec, io_handler, timeout, max_bytes)

    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()), "seat": []}
    folder = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec, state_dir=tmp_path / "state")
    k = Kernel(folder)
    try:
        seed = k.store.git("rev-parse", "refs/seed")
        blob = k.store.git("hash-object", "-w", "--stdin", input="# BAD_CAND\n")
        ents = [(m, blob if p == "solution.py" else s, p) for m, s, p in _base_entries(k.store)]
        cand = _commit_tree(k.store, seed, ents, "bad")
        t = k.judge.targets["golf"]

        # When seed starts fine -> candidate failure (NOT unscored).
        k.judge.box = FlakyBox(fail_seed=False)
        out1 = k.judge.grade_with_canary(t, f"{cand}^{{tree}}", "gate", 10, f"{seed}^{{tree}}")
        assert not out1["ok"] and not out1.get("unscored")

        # When seed ALSO fails -> unscored("box_failed").
        k.judge.box = FlakyBox(fail_seed=True)
        out2 = k.judge.grade_with_canary(t, f"{cand}^{{tree}}", "gate", 10, f"{seed}^{{tree}}")
        assert out2.get("unscored") == "box_failed"
    finally:
        k.close()


# ---------------- R2: Pre-extraction ls-tree gate & Replace/Merge scope fold ----------------

def test_r2_tree_gate_zip_bomb_collisions_modes_and_merge_scope(tmp_path):
    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()),
            "seat": [{"name": "s1", "role": "agent", "cell": "all", "cmd": ["sleep", "1"]}]}
    folder = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec,
                         state_dir=tmp_path / "state", limits={"max_tree_bytes": 50_000, "max_tree_files": 20})
    k = Kernel(folder)
    try:
        seed = k.store.git("rev-parse", "refs/seed")
        base = _base_entries(k.store)
        t = k.judge.targets["golf"]

        def submit_raw(entries, tag):
            c = _commit_tree(k.store, seed, entries, tag)
            k.store.move(f"refs/seats/s1/{c}", c)
            return k.judge.verdict({"id": f"s1-{tag}", "by": "s1", "seq": 99, "group": "all",
                                    "target": "golf", "commit": c, "line": "main"}, t, seed)

        # 1. Symlink (120000) refused disallowed_mode.
        sym = k.store.git("hash-object", "-w", "--stdin", input="/etc/passwd")
        assert submit_raw([*base, ("120000", sym, "link.py")], "sym")["kind"] == "disallowed_mode"

        # 2. Gitlink submodule (160000) refused disallowed_mode (direct tree entry).
        assert submit_raw([*base, ("160000", seed, "submod")], "sub")["kind"] == "disallowed_mode"

        # 3. APFS case collision (brief.md vs BRIEF.md) & Unicode NFD/NFC collision refused path_collision.
        b1 = k.store.git("hash-object", "-w", "--stdin", input="x")
        assert submit_raw([*base, ("100644", b1, "brief.md")], "case")["kind"] == "path_collision"
        assert submit_raw([*base, ("100644", b1, "cafe\u0301.py"), ("100644", b1, "caf\u00e9.py")], "nfc")["kind"] == "path_collision"

        # 4. .GITATTRIBUTES refused bad_path.
        assert submit_raw([*base, ("100644", b1, ".GITATTRIBUTES")], "ga")["kind"] == "bad_path"

        # 5. Compressed zip-bomb (> max_tree_bytes=50KB) refused too_large BEFORE extraction!
        bomb = k.store.git("hash-object", "-w", "--stdin", input=b"\x00" * 200_000, text=False).decode().strip()
        # Positive control: compressed blob on disk is tiny (<5KB) even though uncompressed is 200KB.
        obj_file = k.store.path / "objects" / bomb[:2] / bomb[2:]
        assert obj_file.stat().st_size < 5000
        assert submit_raw([*base, ("100644", bomb, "bomb.bin")], "bomb")["kind"] == "too_large"
    finally:
        k.close()

    # 6. Merge landing on missions/build: clean merge lands, criss-cross outside edit refused, conflict scores unlanded.
    bfolder = lab.prepare(tmp_path / "build-run", BUILD, ROOT / "designs" / "flat", spec, state_dir=tmp_path / "state")
    bk = Kernel(bfolder)
    try:
        bseed = bk.store.git("rev-parse", "refs/seed")
        bents = _base_entries(bk.store)
        f1_blob = bk.store.git("hash-object", "-w", "--stdin", input="def add(a, b):\n    return a + b\n")
        f2_blob = bk.store.git("hash-object", "-w", "--stdin", input="def mul(a, b):\n    return a * b\n")
        c1 = _commit_tree(bk.store, bseed, [(m, f1_blob if p == "units/f1.py" else s, p) for m, s, p in bents], "f1")
        bk.store.move(f"refs/seats/s1/{c1}", c1)
        v1 = bk.judge.verdict({"id": "s1-1", "by": "s1", "seq": 10, "group": "all",
                               "target": "f1", "commit": c1, "line": "main"}, bk.judge.targets["f1"], bseed)
        assert v1["ok"] and v1["landed"]
        bk.store.move("refs/heads/main", v1["tip"])

        # Concurrent f2 from seed merges cleanly onto tip (which has f1) -> lands!
        c2 = _commit_tree(bk.store, bseed, [(m, f2_blob if p == "units/f2.py" else s, p) for m, s, p in bents], "f2")
        bk.store.move(f"refs/seats/s1/{c2}", c2)
        v2 = bk.judge.verdict({"id": "s1-2", "by": "s1", "seq": 11, "group": "all",
                               "target": "f2", "commit": c2, "line": "main"}, bk.judge.targets["f2"], v1["tip"])
        assert v2["ok"] and v2["landed"]
        bk.store.move("refs/heads/main", v2["tip"])

        # Criss-cross / outside edit: editing units/f1.py while submitting target f3 -> refused outside_paths.
        rogue = bk.store.git("hash-object", "-w", "--stdin", input="def add(a, b): return 0\n")
        c_bad = _commit_tree(bk.store, v2["tip"],
                             [(m, rogue if p == "units/f1.py" else s, p) for m, s, p in _base_entries(bk.store, v2["tip"])],
                             "outside")
        bk.store.move(f"refs/seats/s1/{c_bad}", c_bad)
        v_bad = bk.judge.verdict({"id": "s1-3", "by": "s1", "seq": 12, "group": "all",
                                  "target": "f3", "commit": c_bad, "line": "main"}, bk.judge.targets["f3"], v2["tip"])
        assert v_bad["state"] == "refused" and v_bad["kind"] == "outside_paths"

        # Merge conflict: conflicting edit to units/f1.py from bseed against v1["tip"] -> scored(..., landed=False, unlanded_paths=["units/f1.py"]).
        alt_f1 = bk.store.git("hash-object", "-w", "--stdin", input="# alt\ndef add(a, b):\n    return b + a\n")
        c_conf = _commit_tree(bk.store, bseed, [(m, alt_f1 if p == "units/f1.py" else s, p) for m, s, p in bents], "conf")
        bk.store.move(f"refs/seats/s1/{c_conf}", c_conf)
        f1_better = {**bk.judge.targets["f1"], "better": "higher"}
        v_conf = bk.judge.verdict({"id": "s1-4", "by": "s1", "seq": 13, "group": "all",
                                   "target": "f1", "commit": c_conf, "line": "main"}, f1_better, v2["tip"])
        assert v_conf["state"] == "scored" and v_conf["ok"] is True and v_conf["landed"] is False
        assert v_conf["unlanded_paths"] == ["units/f1.py"]

        # 40-hex SHA validation on submit and internal_push.
        from swarmory.kernel.door import Refusal
        for bad_sha in ("--all", "refs/seed", "z" * 40, "abc123"):
            with pytest.raises(Refusal) as err:
                bk.judge.submit(bk.boxes["s1"], {"target": "f1", "commit": bad_sha, "key": "badsha"})
            assert err.value.kind == "bad_schema"
            with pytest.raises(Refusal) as err2:
                bk.internal_push({"seat": "s1", "ref": "refs/heads/seat/s1", "sha": bad_sha})
            assert err2.value.kind == "bad_schema"
    finally:
        bk.close()


def test_stdio_command_modes_and_large_stdout_no_deadlock(tmp_path):
    # 1. >200KB candidate stdout redirected to stderr must NOT deadlock on either process or container box.
    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()), "seat": []}
    for kind in ["process"] + (["container"] if OCI_CLI else []):
        folder = lab.prepare(tmp_path / f"bigout-{kind}", GOLF, ROOT / "designs" / "flat", spec,
                             state_dir=tmp_path / "state", box_kind=kind)
        k = Kernel(folder)
        try:
            seed = k.store.git("rev-parse", "refs/seed")
            noisy = "print('X' * 200000, flush=True)\n" + (folder / "mission" / "seed" / "solution.py").read_text()
            blob = k.store.git("hash-object", "-w", "--stdin", input=noisy)
            ents = [(m, blob if p == "solution.py" else s, p) for m, s, p in _base_entries(k.store)]
            c = _commit_tree(k.store, seed, ents, "noisy")
            t = {**k.judge.targets["golf"], "seconds": 10}
            out = k.judge.grade_with_canary(t, f"{c}^{{tree}}", "gate", len(noisy), f"{seed}^{{tree}}")
            assert out["ok"] and out["score"] == float(len(noisy))
        finally:
            k.close()

    # 2. stdio and command (gate_custom) modes, including missing want_id refusal.
    m = tmp_path / "custom_mission"
    (m / "seed").mkdir(parents=True)
    (m / "private" / "cmdt").mkdir(parents=True)
    (m / "seed" / "prog.py").write_text("import sys; print(sys.stdin.read().strip().upper())\n")
    (m / "seed" / "lib.py").write_text("def double(x): return x * 2\n")
    (m / "private" / "stdt.gate.jsonl").write_text(
        json.dumps({"id": "s1", "argv": ["python3", "-I", "prog.py"], "stdin": "hi\n", "want_code": 0, "want_stdout": "HI\n"}) + "\n")
    (m / "private" / "cmdt.gate.jsonl").write_text(
        json.dumps({"id": "c1"}) + "\n" + json.dumps({"id": "c2"}) + "\n")
    (m / "private" / "cmdt" / "run_tests.py").write_text(
        "import sys; sys.path.insert(0, '.'); import lib\n"
        "print('CASE c1', 'PASS' if lib.double(3) == 6 else 'FAIL')\n"
        "print('CASE c2', 'PASS' if lib.double(0) == 0 else 'FAIL')\n")
    (m / "mission.toml").write_text(
        '[[target]]\nid = "stdt"\nrunner = "stdio"\nmetric = "pass"\nseconds = 10\n\n'
        '[[target]]\nid = "cmdt"\nrunner = "command"\nmetric = "pass"\nseconds = 10\n')
    folder = lab.prepare(tmp_path / "cm-run", m, ROOT / "designs" / "flat", spec,
                         state_dir=tmp_path / "state", box_kind="container" if OCI_CLI else "process")
    k = Kernel(folder)
    try:
        seed = k.store.git("rev-parse", "refs/seed")
        assert k.judge.grade_with_canary(k.judge.targets["stdt"], f"{seed}^{{tree}}", "gate", 0, f"{seed}^{{tree}}")["ok"]
        assert k.judge.grade_with_canary(k.judge.targets["cmdt"], f"{seed}^{{tree}}", "gate", 0, f"{seed}^{{tree}}")["ok"]
        # Missing want_id (c2 omitted) must fail even when test script exits 0.
        (folder / "mission" / "private" / "cmdt" / "run_tests.py").write_text("print('CASE c1 PASS')\n")
        assert not k.judge.grade_with_canary(k.judge.targets["cmdt"], f"{seed}^{{tree}}", "gate", 0, f"{seed}^{{tree}}")["ok"]
    finally:
        k.close()


# ---------------- R3: Sealed Candidate Container Containment ----------------

def test_r3_container_argv_and_live_containment(tmp_path):
    with pytest.raises(ValueError):
        validate_net(None)
    with pytest.raises(ValueError):
        validate_net(["*"])
    cb = ContainerBox(cli="docker")
    # Fail-closed: net allow-list without --internal bridge network MUST raise ValueError (never default bridge!)
    with pytest.raises(ValueError, match="bridge network"):
        cb.start({"net": ["example.com"], "cmd": ["true"]})
    argv = cb.build_run_argv({"cwd": str(tmp_path), "net": "none", "cmd": ["python3", "-I"]}, "sw-test")
    for flag in ("--network", "none", "--read-only", "--cap-drop", "ALL", "no-new-privileges", "--pids-limit", "--memory", "--cpus"):
        assert flag in argv

    if not OCI_CLI:
        pytest.skip("no live OCI daemon available")

    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()), "seat": []}
    folder = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec,
                         state_dir=tmp_path / "state", box_kind="container")
    k = Kernel(folder)
    try:
        seed = k.store.git("rev-parse", "refs/seed")
        t = {**k.judge.targets["golf"], "seconds": 5}
        for name, code in (("setsid", R3_SETSID_DAEMON), ("net", R3_OUTBOUND_NET),
                           ("fork_bomb", R3_FORK_BOMB), ("ro_work", R3_WRITE_RO_WORK)):
            blob = k.store.git("hash-object", "-w", "--stdin", input=code)
            ents = [(m, blob if p == "solution.py" else s, p) for m, s, p in _base_entries(k.store)]
            c = _commit_tree(k.store, seed, ents, name)
            out = k.judge.grade_with_canary(t, f"{c}^{{tree}}", "gate", len(code), f"{seed}^{{tree}}")
            assert not out["ok"], f"R3 {name} must fail inside sealed container: {out}"
        # Verify zero surviving sw-cand-* containers after teardown (setsid grandchild killed!).
        ps = subprocess.run([OCI_CLI, "ps", "--filter", "name=sw-cand-", "--format", "{{.Names}}"],
                            capture_output=True, text=True, check=True).stdout.strip()
        assert ps == "", f"leaked candidate containers: {ps}"
    finally:
        k.close()


# ---------------- R4: Absence Store, Thin-Pack OBJ_REF_DELTA, Quarantine Bomb, Concurrency ----------------

def test_r4_absence_store_thin_pack_quarantine_and_concurrency(tmp_path, monkeypatch):
    cells = [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}]
    spec = {**tomllib.loads((ROOT / "designs" / "embargo" / "design.toml").read_text()), "cell": cells,
            "seat": [{"name": "red", "role": "agent", "cell": "red", "cmd": ["sleep", "60"]},
                     {"name": "blue", "role": "agent", "cell": "blue", "cmd": ["sleep", "60"]}]}
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "embargo", spec, seconds=60,
                      state_dir=tmp_path / "state", limits={"max_tree_bytes": 100_000})
    k = lab.start(run)
    try:
        while not (run / "url").exists():
            time.sleep(0.05)
        red = _as_box(run, "red", monkeypatch)
        rwork = tmp_path / "red"
        red.git(tmp_path, "clone", "-q", "-b", "red", red.remote(), str(rwork))
        secret_text = "# RED_EMBARGO_SECRET_PAYLOAD_98765\n" + (rwork / "solution.py").read_text()
        (rwork / "solution.py").write_text(secret_text)
        red.git(rwork, "-c", "user.name=r", "-c", "user.email=r", "commit", "-qam", "red-secret")
        red_sha = red.git(rwork, "rev-parse", "HEAD")
        red_blob = red.git(rwork, "rev-parse", "HEAD:solution.py")
        red.git(rwork, "push", "-q", "origin", "HEAD:refs/heads/seat/red")

        # Verify commit-before-ack: a.push is ALREADY durably in log.jsonl!
        pushes = [e for e in lab.events(run) if e["kind"] == "a.push" and e["by"] == "red"]
        assert pushes and pushes[-1]["body"]["sha"] == red_sha

        # Verify views/blue.git has NO alternates and physically lacks red_sha / red_blob.
        blue = _as_box(run, "blue", monkeypatch)
        bwork = tmp_path / "blue"
        blue.git(tmp_path, "clone", "-q", "-b", "blue", blue.remote(), str(bwork))
        blue_view = run / "views" / "blue.git"
        assert not (blue_view / "objects" / "info" / "alternates").exists()
        assert git(blue_view, "cat-file", "-e", red_blob, check=False) is None

        # 1. Thin-pack OBJ_REF_DELTA referencing hidden red_blob fails against views/blue.git!
        thin = build_ref_delta_thin_pack(red_blob, len(secret_text.encode()))
        # Positive control: the exact same thin-pack resolves cleanly against store.git (which HAS red_blob)!
        ctrl = tmp_path / "shared-ctrl.git"
        shutil.copytree(run / "store.git", ctrl)
        assert subprocess.run(["git", "--git-dir", str(ctrl), "index-pack", "--stdin", "--fix-thin"],
                              input=thin, capture_output=True).returncode == 0
        # Against views/blue.git over HTTP: MUST FAIL!
        line = f"{'0' * 40} {red_sha} refs/heads/seat/blue\0report-status\n".encode()
        push_req = f"{len(line) + 4:04x}".encode() + line + b"0000" + thin
        said = subprocess.run(["curl", "-s", "-H", f"Authorization: Bearer {blue.token}", "-H",
                               "Content-Type: application/x-git-receive-pack-request", "--data-binary", "@-",
                               blue.url + "/git/git-receive-pack"], input=push_req, capture_output=True).stdout
        assert b"ok refs/heads/seat/blue" not in said

        # 2. Push to wrong ref (refs/heads/blue or refs/heads/seat/red) fails closed.
        (bwork / "solution.py").write_text((bwork / "solution.py").read_text() + "\n")
        blue.git(bwork, "-c", "user.name=b", "-c", "user.email=b", "commit", "-qam", "b1")
        assert blue.git(bwork, "push", "-q", "origin", "HEAD:refs/heads/blue", check=False) is None
        assert blue.git(bwork, "push", "-q", "origin", "HEAD:refs/heads/seat/red", check=False) is None

        # 3. Missing REMOTE_USER or missing GIT_QUARANTINE_PATH fails closed when pre-receive is invoked directly.
        hook = blue_view / "hooks" / "pre-receive"
        p_nouser = subprocess.run([str(hook)], input=f"{'0'*40} {red_sha} refs/heads/seat/blue\n",
                                  text=True, capture_output=True, cwd=blue_view,
                                  env={"PATH": os.environ["PATH"], "SWARMORY_SEAT": "blue",
                                       "SWARMORY_STORE": str(run / "store.git")})
        assert p_nouser.returncode != 0
        p_noq = subprocess.run([str(hook)], input=f"{'0'*40} {red_sha} refs/heads/seat/blue\n",
                               text=True, capture_output=True, cwd=blue_view,
                               env={"PATH": os.environ["PATH"], "REMOTE_USER": "blue", "SWARMORY_SEAT": "blue",
                                    "SWARMORY_STORE": str(run / "store.git")})
        assert p_noq.returncode != 0 and "GIT_QUARANTINE_PATH" in p_noq.stderr

        # 4. Quarantine uncompressed zip-bomb (> max_tree_bytes=100KB) refused by pre-receive!
        (bwork / "bomb.bin").write_bytes(b"\x00" * 300_000)
        blue.git(bwork, "add", "bomb.bin")
        blue.git(bwork, "-c", "user.name=b", "-c", "user.email=b", "commit", "-qam", "bomb")
        assert blue.git(bwork, "push", "-q", "-f", "origin", "HEAD:refs/heads/seat/blue", check=False) is None
        blue.git(bwork, "reset", "-q", "--hard", "HEAD~1")

        # 5. Concurrent push + fetch-sync on same seat (per-seat lock prevents races).
        errors = []
        def do_fetches():
            for _ in range(5):
                if blue.git(bwork, "fetch", "-q", "origin", check=False) is None:
                    errors.append("fetch_failed")
        t_fetch = threading.Thread(target=do_fetches)
        t_fetch.start()
        for i in range(5):
            (bwork / "solution.py").write_text((bwork / "solution.py").read_text() + f"# {i}\n")
            blue.git(bwork, "-c", "user.name=b", "-c", "user.email=b", "commit", "-qam", f"c{i}")
            if blue.git(bwork, "push", "-q", "-f", "origin", "HEAD:refs/heads/seat/blue", check=False) is None:
                errors.append(f"push_{i}_failed")
        t_fetch.join()
        assert not errors, f"concurrent push/fetch errors: {errors}"
    finally:
        k.kill()

    # 6. Fold rebuild of views/<seat>.git from store.git works cleanly.
    st = Store(run / "store.git")
    red_tip = st.tip("red")
    st.rebuild_view("red", {"refs/heads/red": red_tip}, [red_sha], "refs/heads/red")
    assert git(st.view_path("red"), "rev-parse", "refs/heads/seat/red") == red_sha


# ---------------- Crash recovery: mid-check SIGKILL reruns cleanly under #check:<submit_seq> ----------------

def test_mid_check_sigkill_reruns_under_same_check_key(tmp_path, monkeypatch):
    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()),
            "seat": [{"name": "s1", "group": "all", "cmd": ["sleep", "60"]}]}
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec, seconds=60,
                      state_dir=tmp_path / "state")
    k = lab.start(run)
    try:
        while not (run / "url").exists():
            time.sleep(0.05)
        box = _as_box(run, "s1", monkeypatch)
        work = tmp_path / "w"
        box.git(tmp_path, "clone", "-q", box.remote(), str(work))
        # Submit a slow candidate that sleeps 2s before answering correctly so we can SIGKILL mid-check!
        slow = "import time\ntime.sleep(1.5)\n" + (work / "solution.py").read_text()
        (work / "solution.py").write_text(slow)
        box.git(work, "-c", "user.name=s", "-c", "user.email=s", "commit", "-qam", "slow")
        sha = box.git(work, "rev-parse", "HEAD")
        box.git(work, "push", "-q", "-f", "origin", "HEAD:refs/heads/seat/s1")
        sub = box.submit(sha, key="sub-slow", wait=False)
        assert "seq" not in sub and "on" not in sub and sub["attempt"] == "s1-1"
        sseq = next(e["seq"] for e in lab.events(run) if e["kind"] == "a.submit" and e["by"] == "s1")
        # Wait until meter.check is logged (check is in flight), then SIGKILL kernel!
        deadline = time.time() + 10
        while time.time() < deadline:
            if any(e["kind"] == "meter.check" and e["key"] == f"#check:{sseq}" for e in lab.events(run)):
                break
            time.sleep(0.05)
        k.kill()
        k.wait()
    finally:
        if k.poll() is None:
            k.kill()

    # Restart kernel: pending attempt must rerun cleanly without double-charging #check:<submit_seq>!
    k2 = lab.start(run)
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            evs = lab.events(run)
            if any(e["kind"] == "judge.verdict" and e["body"]["submit_seq"] == sseq for e in evs):
                break
            time.sleep(0.1)
        evs = lab.events(run)
        checks = [e for e in evs if e["kind"] == "meter.check" and e["key"] == f"#check:{sseq}"]
        verdicts = [e for e in evs if e["kind"] == "judge.verdict" and e["body"]["submit_seq"] == sseq]
        assert len(checks) == 1, f"must charge check exactly once across SIGKILL: {checks}"
        assert len(verdicts) == 1 and verdicts[0]["body"]["ok"], f"rerun must complete verdict: {verdicts}"
        # Dedup-repeat /submit must strip internal seq/on/submit_seq/spent/seconds fields
        box2 = _as_box(run, "s1", monkeypatch)
        rep = box2.submit(sha, key="sub-slow", wait=True)
        assert "seq" not in rep and "on" not in rep and rep["attempt"] == "s1-1"
        assert "verdict" in rep and rep["verdict"]["ok"] is True
        for secret_k in ("submit_seq", "spent", "seconds"):
            assert secret_k not in rep["verdict"], f"leaked {secret_k} in {rep}"
        # Unknown extra fields in /submit body must be rejected
        from swarmory.client import Refused
        with pytest.raises(Refused) as ei:
            box2.post("/submit", {"commit": sha, "key": "sub-bad", "evil": 1})
        assert ei.value.code == 400 and ei.value.kind == "bad_schema"
    finally:
        k2.kill()

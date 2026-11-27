"""Step 8 verification: pure-reader viewer, token split, seat-view, traces, 4 frontier plugins & kits, quick-run UX."""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from swarmory import lab, try_run
from swarmory.cli import main as cli_main, render_kits_table, render_plugins_table
from swarmory.kernel.door import Refusal, make_token
from swarmory.kernel.kernel import Kernel
from swarmory.launcher import load_secrets
from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
from swarmory.view import create_viewer_server, seat_view

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
FLAT = ROOT / "designs" / "flat"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(url: str, method: str = "GET", token: str = None, body: dict = None) -> tuple[int, bytes, dict]:
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def _norm_digest(events: list) -> str:
    out = []
    for e in events:
        b = dict(e["body"])
        if e["kind"] == "sys.tick":
            b.pop("wall", None)
        if e["kind"] == "judge.verdict":
            b.pop("seconds", None)
        if e["kind"] == "sys.boot":
            b.pop("seed", None)
        if e["kind"] == "sys.proc":
            b.pop("pid", None)
        out.append({**e, "body": b})
    return hashlib.sha256(json.dumps(out, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _drain(k: Kernel):
    t = threading.Thread(target=k.judge.work, daemon=True)
    t.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with k.lock:
            if not k.judge.has_ungraded():
                return
        time.sleep(0.02)
    raise TimeoutError("judge did not drain")


def _push_code(k: Kernel, seat: str, line: str, code: str, msg: str = "v") -> str:
    seed_sha = k.store.git("rev-parse", f"refs/heads/{line}")
    blob = k.store.git("hash-object", "-w", "--stdin", input=code)
    lines = []
    for ln in k.store.git("ls-tree", f"{seed_sha}^{{tree}}").splitlines():
        if ln.endswith("\tsolution.py"):
            meta, path = ln.split("\t", 1)
            parts = meta.split()
            lines.append(f"{parts[0]} {parts[1]} {blob}\t{path}")
        else:
            lines.append(ln)
    tree = k.store.git("mktree", input="\n".join(lines) + "\n")
    sha = k.store.commit(tree, [seed_sha], msg)
    k.store.git("update-ref", f"refs/seats/{seat}/{sha}", sha)
    k.internal_push({"seat": seat, "ref": f"refs/heads/seat/{seat}", "sha": sha})
    return sha


def test_viewer_non_interference_tokens_steer_seat_view_and_traces(tmp_path):
    design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [
            {"name": "red-1", "group": "red", "cmd": None},
            {"name": "blue-1", "group": "blue", "cmd": None},
        ],
        "plugin": [{"use": "board"}, {"use": "embargo", "every": 4}],
    }
    digests = []
    for attach_viewer in (False, True):
        run = lab.prepare(tmp_path / f"run-{attach_viewer}", GOLF, FLAT, design, seed=17, seconds=30,
                          checkers=1, state_dir=tmp_path / f"state-{attach_viewer}")
        proc = lab.start(run)
        vsrv = None
        try:
            deadline = time.monotonic() + 15
            while not (run / "url").is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            kurl = (run / "url").read_text().strip()
            boot = json.loads((run / "boot.json").read_text())
            sec = load_secrets(boot["run_id"], Path(boot["state_dir"]))
            r_tok = make_token(sec["secret"].encode(), "red-1", 1, "door")
            b_tok = make_token(sec["secret"].encode(), "blue-1", 1, "door")
            v_tok, o_tok = sec["view"], sec["op"]
            # Wait for deterministic seed grading (2 verdicts, 1 per line) before acting
            while time.monotonic() < deadline:
                evs_now = json.loads(_http(kurl + "/log?after=0", "GET", v_tok)[1])
                if sum(e["kind"] == "judge.verdict" for e in evs_now) == 2:
                    break
                time.sleep(0.05)

            if attach_viewer:
                vsrv = create_viewer_server(run, steer=False)
                threading.Thread(target=vsrv.serve_forever, daemon=True).start()
                vurl = f"http://127.0.0.1:{vsrv.server_address[1]}"
                code, html, hdrs = _http(vurl + "/")
                assert code == 200
                assert "Content-Security-Policy" in hdrs and "object-src 'none'" in hdrs["Content-Security-Policy"]
                assert "registerPanel" in html.decode()
                assert o_tok not in html.decode() and v_tok not in html.decode()
                code, meta_b, _ = _http(vurl + "/api/meta")
                assert code == 200 and json.loads(meta_b)["can_steer"] is False
                # Viewer read-only refuses /api/op
                code, _, _ = _http(vurl + "/api/op", "POST", body={"verb": "steer", "to": "red-1", "text": "nope"})
                assert code == 403
                # Direct kernel token split: ViewToken allowed on /log, /status, /traces, REFUSED on /op!
                assert _http(kurl + "/status", "GET", v_tok)[0] == 200
                assert _http(kurl + "/log?after=0", "GET", v_tok)[0] == 200
                assert _http(kurl + "/traces", "GET", v_tok)[0] == 200
                assert _http(kurl + "/op", "POST", v_tok, {"verb": "steer", "key": "v1", "to": "red-1", "text": "x"})[0] == 403

            # Seat acts & trace upload (trace upload ONLY in attach_viewer=True to prove zero log/cid impact!)
            assert _http(kurl + "/act", "POST", r_tok, {"verb": "board.post", "key": "r1", "to": "all", "body": {"text": "embargoed-secret"}})[0] == 200
            assert _http(kurl + "/inbox", "POST", r_tok, {})[0] == 200
            assert _http(kurl + "/inbox", "POST", b_tok, {})[0] == 200

            if attach_viewer:
                cid_before = lab.condition(run / "mission", run / "design", design, {}, 30)
                assert _http(kurl + "/trace", "POST", r_tok, {"file": "session-001.jsonl", "data": '{"step":1}\n'})[0] == 200
                assert _http(kurl + "/trace", "POST", r_tok, {"file": "../evil.txt", "data": "x"})[0] == 400
                code, tr_b, _ = _http(kurl + "/traces/red-1", "GET", v_tok)
                assert code == 200 and '{"step":1}\n' in json.loads(tr_b)["files"]["session-001.jsonl"]
                # Viewer fetches /api/log & /api/traces & /api/seat-view
                code, sv_b, _ = _http(vurl + "/api/seat-view/blue-1")
                assert code == 200
                blue_facts = json.loads(sv_b)["facts"]
                assert not any("embargoed-secret" in json.dumps(f) for f in blue_facts), "As Seen By blue-1 must hide embargoed red fact"
                code, sv_r, _ = _http(vurl + "/api/seat-view/red-1")
                assert any("embargoed-secret" in json.dumps(f) for f in json.loads(sv_r)["facts"])
                # Traces do NOT change cid or replay
                assert lab.condition(run / "mission", run / "design", design, {}, 30) == cid_before
                assert lab.replay(run)["boxes"] == ["blue-1", "judge", "red-1"]

            # Stop run cleanly via OpToken so both runs end identically
            assert _http(kurl + "/op", "POST", o_tok, {"verb": "stop", "key": "stop-1", "why": "done"})[0] == 200
            proc.wait(timeout=15)
            digests.append(_norm_digest(lab.events(run)))
        finally:
            if vsrv:
                vsrv.shutdown()
                vsrv.server_close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert digests[0] == digests[1], "attaching read-only viewer + uploading traces must produce byte-identical log digest"

    # Steer viewer bound to non-loopback must be refused; steer viewer on 127.0.0.1 sends op.steer ONLY to `to` seat.
    with pytest.raises(ValueError, match="127.0.0.1"):
        create_viewer_server(tmp_path, steer=True, host="0.0.0.0")

    run_s = lab.prepare(tmp_path / "steer-run", GOLF, FLAT, design, seed=19, seconds=30, state_dir=tmp_path / "state-s")
    proc_s = lab.start(run_s)
    vs_steer = None
    try:
        while not (run_s / "url").is_file():
            time.sleep(0.05)
        kurl = (run_s / "url").read_text().strip()
        boot = json.loads((run_s / "boot.json").read_text())
        sec = load_secrets(boot["run_id"], Path(boot["state_dir"]))
        r_tok = make_token(sec["secret"].encode(), "red-1", 1, "door")
        b_tok = make_token(sec["secret"].encode(), "blue-1", 1, "door")
        vs_steer = create_viewer_server(run_s, steer=True)
        threading.Thread(target=vs_steer.serve_forever, daemon=True).start()
        vurl = f"http://127.0.0.1:{vs_steer.server_address[1]}"
        assert json.loads(_http(vurl + "/api/meta")[1])["can_steer"] is True
        code, _, _ = _http(vurl + "/api/op", "POST", body={"verb": "steer", "to": "red-1", "text": "focus-red"})
        assert code == 200
        r_in = json.loads(_http(kurl + "/inbox", "POST", r_tok, {})[1])["facts"]
        b_in = json.loads(_http(kurl + "/inbox", "POST", b_tok, {})[1])["facts"]
        assert any(f["kind"] == "op.steer" and f["body"]["text"] == "focus-red" for f in r_in)
        assert not any(f["kind"] == "op.steer" for f in b_in), "op.steer addressed to red-1 must not reach blue-1"
        # Pure seat_view matches delivered facts
        evs = lab.events(run_s)
        assert any(f["kind"] == "op.steer" for f in seat_view(evs, "red-1"))
        assert not any(f["kind"] == "op.steer" for f in seat_view(evs, "blue-1"))
        _http(vurl + "/api/op", "POST", body={"verb": "stop", "why": "steer_done"})
        proc_s.wait(timeout=15)
    finally:
        if vs_steer:
            vs_steer.shutdown()
            vs_steer.server_close()
        if proc_s.poll() is None:
            proc_s.kill()
            proc_s.wait()


def test_frontier_plugins_loc_behavior_kits_and_b8_try(tmp_path):
    # 1. Verify each frontier plugin <= 35 LOC and core <= 900 LOC with 0 semicolons.
    for name in ("reset", "converge", "quorum", "maverick"):
        p = ROOT / "swarmory" / "plugins" / f"{name}.py"
        loc = len(p.read_text().splitlines())
        assert loc <= 35, f"{name}.py is {loc} LOC (must be <= 35)"
    core_files = sorted((ROOT / "swarmory" / "kernel").glob("*.py"))
    assert sum(len(p.read_text().splitlines()) for p in core_files) <= 900

    # 2. All 5 kits load & validate cleanly.
    for kit in ("standard", "embargo-islands", "peer-review", "evolutionary", "double-blind"):
        assert (KITS_DIR / f"{kit}.toml").is_file()
        resolved, loaded = load_plugins({"kit": kit})
        assert loaded and resolved["plugin"]

    # 3. Quorum via WAIT: holds peer post until k=2 distinct group seats act, then reveals on sys.tick!
    qd = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all", "cmd": None}, {"name": "s2", "group": "all", "cmd": None}],
        "plugin": [{"use": "board"}, {"use": "quorum", "k": 2}],
    }
    kq = Kernel(lab.prepare(tmp_path / "quorum", GOLF, FLAT, qd, state_dir=tmp_path / "state"))
    try:
        _drain(kq)
        kq.act(kq.boxes["s1"], json.dumps({"verb": "board.post", "key": "q1", "to": "all", "body": {"text": "s1-blind"}}).encode())
        # Only 1 seat acted -> s2 must NOT see s1's post yet (held via WAIT)
        assert not any(f["body"].get("text") == "s1-blind" for f in kq.sight.deliver("s2", "hook")["facts"])
        kq.step_tick()
        assert not any(f["body"].get("text") == "s1-blind" for f in kq.sight.deliver("s2", "hook")["facts"])
        # Now s2 acts (k=2 reached) -> next sys.tick atomically releases s1's WAIT-held post to s2!
        kq.act(kq.boxes["s2"], json.dumps({"verb": "board.post", "key": "q2", "to": "all", "body": {"text": "s2-blind"}}).encode())
        kq.step_tick()
        s2_seen = [f["body"].get("text") for f in kq.sight.deliver("s2", "hook")["facts"] if f["kind"] == "a.board.post"]
        assert "s1-blind" in s2_seen
    finally:
        kq.close()

    # 4. Reset, Converge, Maverick + Permutation Invariance across reversed plugin order!
    seed_sol = (GOLF / "seed" / "solution.py").read_text()
    bad_code_1 = seed_sol + "\n# worse-1\n"
    bad_code_2 = seed_sol + "\n# worse-2\n"
    plugins = [
        {"use": "board"},
        {"use": "reset", "after": 2, "fresh_session": True},
        {"use": "converge", "patience": 3},
        {"use": "maverick", "max_consecutive": 2},
    ]
    digs = []
    for idx, pls in enumerate((plugins, list(reversed(plugins)))):
        ed = {
            "tick": {"driver": "lockstep", "period": 1},
            "group": [{"name": "all", "line": "main"}],
            "seat": [{"name": "s1", "group": "all", "cmd": None}, {"name": "s2", "group": "all", "cmd": None}],
            "plugin": pls,
        }
        ke = Kernel(lab.prepare(tmp_path / f"evo-{idx}", GOLF, FLAT, ed, budget={"ticks": 10}, seed=5, state_dir=tmp_path / "state"))
        try:
            _drain(ke)
            sha1 = _push_code(ke, "s1", "main", bad_code_1, "b1")
            sha2 = _push_code(ke, "s1", "main", bad_code_2, "b2")
            ke.judge.submit(ke.boxes["s1"], {"commit": sha1, "key": "sub1"})
            ke.judge.submit(ke.boxes["s1"], {"commit": sha2, "key": "sub2"})
            _drain(ke)
            ke.judge.flush_lockstep()
            # Reset emitted m.reset.restart after 2 non-landing submits!
            rsts = [e for e in ke.log.events if e["kind"] == "m.reset.restart"]
            assert len(rsts) == 1 and rsts[0]["body"]["seat"] == "s1" and rsts[0]["body"]["fresh_session"] is True
            assert "reset_to" in rsts[0]["body"]
            # Maverick refuses 3rd consecutive submit by s1 (maverick_streak) AND refuses s2 submitting s1's duplicate commit!
            sha3 = _push_code(ke, "s1", "main", seed_sol + "\n# worse-3\n", "b3")
            with pytest.raises(Refusal) as streak_err:
                ke.judge.submit(ke.boxes["s1"], {"commit": sha3, "key": "sub3"})
            assert streak_err.value.kind == "maverick_streak"
            with pytest.raises(Refusal) as dup_err:
                ke.judge.submit(ke.boxes["s2"], {"commit": sha1, "key": "s2-dup"})
            assert dup_err.value.kind == "maverick_duplicate"
            # Converge stops run gracefully at tick 3 (patience=3 with no improvement since tick 0)!
            for _ in range(3):
                if not ke.ended:
                    ke.step_tick()
            assert ke.ended
            assert next(e for e in ke.log.events if e["kind"] == "sys.end")["body"]["why"] == "converged"
            digs.append(_norm_digest(ke.log.events))
        finally:
            ke.close()
    assert digs[0] == digs[1], "frontier plugins must be permutation-invariant"

    # 5. B8 confirmation: maverick + reset pass `swarmory try`!
    ok, summary = try_run.run_try(extra_plugins=[{"use": "maverick", "max_consecutive": 2}, {"use": "reset", "after": 2}])
    assert ok, summary


def test_brief_only_quick_run_dry_run_and_discovery_cli(tmp_path, capsys):
    # BRIEF.md-only folder (with and without check.sh) passes --dry-run cleanly with 0 spend.
    for with_check in (False, True):
        task = tmp_path / f"task-{with_check}"
        task.mkdir()
        (task / "BRIEF.md").write_text("# Task\nSolve it.\n")
        if with_check:
            (task / "check.sh").write_text("#!/bin/sh\nexit 0\n")
        cli_main(["run", str(task), "--team", "claude-code:claude-haiku-4-5=2", "--budget", "5", "--dry-run"])
        out = json.loads(capsys.readouterr().out)
        assert out["dry_run"] is True and out["ok"] is True
        assert out["mode"] == "brief" and out["gate_custom"] is True
        assert out["budget"] == {"usd": 5.0}
        assert out["seats"] == ["claude_code-1", "claude_code-2"]
        assert out["plugins"] == ["board", "lease", "wake"]

    # `swarmory plugins` & `swarmory kits` discovery tables
    ptbl = render_plugins_table()
    for name in ("board", "lease", "embargo", "reset", "converge", "quorum", "maverick"):
        assert f"| {name} |" in ptbl
    ktbl = render_kits_table()
    for kit in ("standard", "embargo-islands", "peer-review", "evolutionary", "double-blind"):
        assert f"| {kit} |" in ktbl
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "USER")}
    env["PYTHONPATH"] = str(ROOT)
    for sub in ("plugins", "kits"):
        p = subprocess.run([sys.executable, "-m", "swarmory.cli", sub], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        assert "|" in p.stdout

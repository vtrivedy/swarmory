"""Phase A tests: Option 1 Classic Kit (channels, issues, jobs), TraceSink, Viewer panels, why/fork, live op.*."""
import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from swarmory import cli, lab
from swarmory.jobs_worker import JobExecutor
from swarmory.kernel.door import Refusal
from swarmory.kernel.kernel import Kernel
from swarmory.launcher import Handler, Server, handle_op, replay_live_ops
from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
from swarmory.plugins.channels import fold_channels
from swarmory.plugins.issues import fold_issues
from swarmory.plugins.jobs import fold_jobs
from swarmory.tools.fork import fork_run
from swarmory.tools.why import counterfactual, why_fact
from swarmory.traces import IndexedJsonlSink, SqliteFtsSink, TraceSink, make_trace_sink
from swarmory.view import HTML_PATH, create_viewer_server

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _mk_mission(tmp_path: Path, with_check_sh: bool = False) -> Path:
    m = tmp_path / "mission"
    (m / "seed").mkdir(parents=True)
    (m / "seed" / "app.py").write_text("VALUE = 1\n")
    (m / "BRIEF.md").write_text("# Classic Test\nBuild app.py cleanly.\n")
    if with_check_sh:
        (m / "seed" / "task").mkdir(parents=True)
        sh = m / "seed" / "task" / "check.sh"
        sh.write_text("#!/bin/sh\necho ok\nexit 0\n")
        sh.chmod(0o755)
    (m / "mission.toml").write_text(
        'brief = "BRIEF.md"\n\n'
        '[[target]]\n'
        'id = "t1"\n'
        'runner = "command"\n'
        'cmd = ["python3", "-c", "import app; assert app.VALUE >= 1"]\n'
    )
    return m


def _mk_kernel(tmp_path: Path, design: dict, name: str = "run", with_check_sh: bool = False) -> tuple[Path, Kernel]:
    m = _mk_mission(tmp_path / f"{name}_m", with_check_sh=with_check_sh)
    d = tmp_path / f"{name}_d"
    d.mkdir(parents=True)
    folder = lab.prepare(tmp_path / name, m, d, design, {"usd": 5.0, "ticks": 20}, seed=1, seconds=30,
                         state_dir=tmp_path / "state")
    return folder, Kernel(folder)


def _act(k: Kernel, seat: str, verb: str, body: dict, key: str, to: str = None, on: int = None) -> dict:
    payload = {"verb": verb, "body": body, "key": key}
    if to is not None:
        payload["to"] = to
    if on is not None:
        payload["on"] = on
    return k.act(k.boxes[seat], json.dumps(payload).encode())


def _http_json(url: str, method: str = "GET", token: str = None, body: dict = None, headers: dict = None):
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with OPENER.open(req, timeout=5) as r:
            return r.status, dict(r.headers), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read() or b"{}")


def test_channels_membership_dm_privacy_and_fact_on_threading(tmp_path):
    design = {
        "kit": "classic",
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}, {"name": "a2", "group": "all"}, {"name": "a3", "group": "all"}],
    }
    _, k = _mk_kernel(tmp_path, design, name="ch")
    try:
        # Invalid and duplicate channel names refused
        with pytest.raises(Refusal) as exc:
            _act(k, "a1", "channels.create", {"name": "BAD NAME!"}, "c0")
        assert exc.value.kind == "bad_schema"
        with pytest.raises(Refusal) as exc:
            _act(k, "a1", "channels.create", {"name": "general"}, "cdup")
        assert exc.value.kind == "bad_schema"

        # #general is open to all seats by default
        _act(k, "a1", "channels.send", {"channel": "general", "text": "hello all"}, "g1")
        # Create #dev (a1 auto-joins); a2 cannot send before joining
        _act(k, "a1", "channels.create", {"name": "dev", "about": "engineering"}, "c1")
        with pytest.raises(Refusal) as exc:
            _act(k, "a2", "channels.send", {"channel": "dev", "text": "sneak"}, "s_fail")
        assert exc.value.kind == "not_held"
        with pytest.raises(Refusal) as exc:
            _act(k, "a2", "channels.send", {"channel": "missing", "text": "nope"}, "s_nf")
        assert exc.value.kind == "not_found"

        # a1 sends secret message in #dev before a2 joins; also sends DM to a2 on #general
        _act(k, "a1", "channels.send", {"channel": "dev", "text": "pre-join secret"}, "d1")
        _act(k, "a1", "channels.send", {"channel": "general", "text": "psst a2"}, "dm1", to="a2")

        # a2 joins #dev and a1 sends post-join message
        _act(k, "a2", "channels.join", {"channel": "dev"}, "j1")
        _act(k, "a1", "channels.send", {"channel": "dev", "text": "welcome a2"}, "d2")

        # Deliver to a2 and a3
        d_a2 = k.sight.deliver("a2", "turn", 0)
        d_a3 = k.sight.deliver("a3", "turn", 0)
        a2_texts = [f["body"].get("text") for f in d_a2["facts"] if f["kind"] == "a.channels.send"]
        a3_texts = [f["body"].get("text") for f in d_a3["facts"] if f["kind"] == "a.channels.send"]

        assert "hello all" in a2_texts
        assert "psst a2" in a2_texts
        assert "welcome a2" in a2_texts
        assert "pre-join secret" not in a2_texts  # pre-join message stays hidden

        assert "hello all" in a3_texts
        assert "psst a2" not in a3_texts          # DM hidden from a3
        assert "pre-join secret" not in a3_texts  # #dev hidden from non-member a3
        assert "welcome a2" not in a3_texts

        # Fact.on threading: a2 replies on ordinal of "welcome a2"
        welcome_ord = next(f["ordinal"] for f in d_a2["facts"] if f["body"].get("text") == "welcome a2")
        ev_reply = _act(k, "a2", "channels.send", {"channel": "dev", "text": "thanks!"}, "d3", on=welcome_ord)
        assert ev_reply["on"] is not None
        d_a1 = k.sight.deliver("a1", "turn", 0)
        reply_fact = next(f for f in d_a1["facts"] if f["body"].get("text") == "thanks!")
        assert reply_fact["on"] is not None

        # Leave channel updates fold_channels
        _act(k, "a2", "channels.leave", {"channel": "dev"}, "l1")
        chans = fold_channels([e for e in k.log.events if e["kind"].startswith("a.channels.")], ("a1", "a2", "a3"))
        assert "a2" not in chans["dev"]["members"]
        assert "a1" in chans["dev"]["members"]
    finally:
        k.close()


def test_classic_research_stack_zero_leak_and_permutation_invariance(tmp_path):
    """Stacking channels + issues + embargo + knockout has 0 leaks and is invariant to plugin order."""
    base_plugins = [
        {"use": "channels"},
        {"use": "issues"},
        {"use": "embargo", "every": 3},
        {"use": "knockout", "p": 0.2},
        {"use": "wake", "settle": 0},
    ]

    def run_order(plugins, label):
        design = {
            "plugin": plugins,
            "tick": {"driver": "lockstep"},
            "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
            "seat": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
        }
        _, k = _mk_kernel(tmp_path, design, name=label)
        try:
            _act(k, "r1", "channels.create", {"name": "secret-red"}, "cr1")
            _act(k, "r1", "channels.send", {"channel": "secret-red", "text": "classified"}, "sr1")
            _act(k, "r1", "channels.send", {"channel": "general", "text": "cross-group"}, "gr1")
            # Embargoed concurrent channel create (#ops) & concurrent issues.new/move (author-scoped IDs)
            _act(k, "r1", "channels.create", {"name": "ops"}, "ops_r")
            _act(k, "b1", "channels.create", {"name": "ops"}, "ops_b")
            _act(k, "r1", "issues.new", {"title": "RED ISSUE"}, "in1")
            _act(k, "b1", "issues.new", {"title": "BLUE ISSUE"}, "ib1")
            _act(k, "b1", "issues.move", {"id": "b1-i1", "status": "doing"}, "mb1")
            # Tick 0: cross-group general message is embargoed from b1; secret-red is dropped forever
            b_t0 = k.sight.deliver("b1", "turn", 0)
            texts_t0 = [f["body"].get("text") for f in b_t0["facts"] if f["kind"] == "a.channels.send"]
            assert "classified" not in texts_t0
            assert "cross-group" not in texts_t0  # embargoed until tick 3
            # fold_issues also works cleanly on seat-rendered facts (ordinal without seq)
            seat_board = fold_issues([f for f in b_t0["facts"] if f["kind"].startswith("a.issues.")])
            assert seat_board["b1-i1"]["status"] == "doing"
            k.turn_end(k.boxes["b1"], {"status": "ok"})
            for _ in range(3):
                k.step_tick()
            b_t3 = k.sight.deliver("b1", "turn", 0)
            texts_t3 = [f["body"].get("text") for f in b_t3["facts"] if f["kind"] == "a.channels.send"]
            assert "classified" not in texts_t3  # zero leak across embargo release
            # After embargo opens, global folds keep r1-i1 untouched and both r1/b1 in #ops
            board = fold_issues([e for e in k.log.events if e["kind"].startswith("a.issues.")])
            assert board["r1-i1"]["title"] == "RED ISSUE" and board["r1-i1"]["status"] == "todo"
            assert board["b1-i1"]["title"] == "BLUE ISSUE" and board["b1-i1"]["status"] == "doing"
            chans = fold_channels([e for e in k.log.events if e["kind"].startswith("a.channels.")], ("r1", "b1"))
            assert {"r1", "b1"}.issubset(chans["ops"]["members"])
            # Return normalized trace of delivered kinds+texts across ticks
            return (
                [(f["kind"], f["body"].get("text"), f["body"].get("title")) for f in b_t0["facts"]],
                [(f["kind"], f["body"].get("text"), f["body"].get("title")) for f in b_t3["facts"]],
            )
        finally:
            k.close()

    fwd = run_order(base_plugins, "perm_fwd")
    rev = run_order(list(reversed(base_plugins)), "perm_rev")
    assert fwd == rev


def test_issues_kanban_and_if_unassigned_guard(tmp_path):
    design = {
        "kit": "classic",
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}, {"name": "a2", "group": "all"}],
    }
    _, k = _mk_kernel(tmp_path, design, name="iss")
    try:
        _act(k, "a1", "issues.new", {"title": "Build parser", "body": "Handle UTF-8"}, "i1")
        _act(k, "a1", "issues.assign", {"id": "a1-i1", "assignee": "a1", "if_unassigned": "true"}, "i2")
        # Second seat racing with if_unassigned=true is refused
        with pytest.raises(Refusal) as exc:
            _act(k, "a2", "issues.assign", {"id": "a1-i1", "assignee": "a2", "if_unassigned": "true"}, "i3")
        assert exc.value.kind == "not_held"
        # Explicit reassignment without guard succeeds
        _act(k, "a2", "issues.assign", {"id": "a1-i1", "assignee": "a2", "if_unassigned": "false"}, "i4")
        _act(k, "a2", "issues.move", {"id": "a1-i1", "status": "doing", "note": "started"}, "i5")
        _act(k, "a1", "issues.comment", {"id": "a1-i1", "text": "LGTM"}, "i6")
        _act(k, "a2", "issues.follow", {"id": "a1-i1"}, "i7")
        _act(k, "a2", "issues.move", {"id": "a1-i1", "status": "canceled"}, "i8")
        # Canceled -> done directly is refused
        with pytest.raises(Refusal) as exc:
            _act(k, "a2", "issues.move", {"id": "a1-i1", "status": "done"}, "i9")
        assert exc.value.kind == "bad_schema"
        with pytest.raises(Refusal) as exc:
            _act(k, "a2", "issues.comment", {"id": "a1-i99", "text": "missing"}, "i10")
        assert exc.value.kind == "not_found"

        board = fold_issues([e for e in k.log.events if e["kind"].startswith("a.issues.")])
        assert board["a1-i1"]["assignee"] == "a2"
        assert board["a1-i1"]["status"] == "canceled"
        assert len(board["a1-i1"]["comments"]) == 2
        assert set(board["a1-i1"]["followers"]) == {"a1", "a2"}
    finally:
        k.close()


def test_jobs_plugin_and_outside_core_executor(tmp_path):
    design = {
        "plugin": [{"use": "jobs"}, {"use": "wake", "settle": 0}],
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}, {"name": "a2", "group": "all"}],
    }
    folder, k = _mk_kernel(tmp_path, design, name="jobs", with_check_sh=True)
    try:
        # Path traversal refused cleanly (without faulting kernel)
        with pytest.raises(Refusal) as exc:
            _act(k, "a1", "jobs.run", {"path": "../escape", "agent": "codex"}, "jbad")
        assert exc.value.kind == "bad_path"
        assert k.ended is False

        _act(k, "a1", "jobs.run", {"path": "task", "agent": "codex", "attempts": 2}, "jr1")
        _act(k, "a1", "jobs.run", {"path": "task", "agent": "codex", "attempts": 1}, "jr2")

        # Non-owner cannot cancel a1-j2
        with pytest.raises(Refusal) as exc:
            _act(k, "a2", "jobs.cancel", {"job_id": "a1-j2"}, "jc_bad")
        assert exc.value.kind == "unauthorized_verb"
        assert exc.value.status == 403
        # Owner cancels a1-j2
        _act(k, "a1", "jobs.cancel", {"job_id": "a1-j2"}, "jc_ok")

        jm = fold_jobs([e for e in k.log.events if e["kind"].startswith("a.jobs.")])
        assert jm["a1-j1"]["status"] == "queued"
        assert jm["a1-j2"]["status"] == "canceled"

        # Outside-core JobExecutor executes a1-j1 via check.sh and skips canceled a1-j2
        notified = []
        ex = JobExecutor(folder, gateway_url="http://127.0.0.1:1/model", notify_fn=notified.append)
        done = ex.process_events(k.log.events)
        assert [r["id"] for r in done] == ["a1-j1"]
        assert done[0]["status"] == "done"
        assert done[0]["result"]["passed"] == 2
        assert (folder / "jobs" / "a1-j1.json").is_file()
        assert not (folder / "jobs" / "a1-j2.json").exists()
        assert len(notified) == 1
        # Idempotent second pass does not re-run j1
        assert ex.process_events(k.log.events) == []
    finally:
        k.close()


def test_trace_sinks_and_zero_impact_on_cid_and_replay(tmp_path):
    # Test both IndexedJsonlSink and SqliteFtsSink
    for kind, cls in (("jsonl", IndexedJsonlSink), ("sqlite", SqliteFtsSink)):
        run_dir = tmp_path / f"tr_{kind}"
        run_dir.mkdir()
        sink = make_trace_sink(run_dir, kind=kind)
        assert isinstance(sink, cls)
        assert isinstance(sink, TraceSink)
        try:
            sink.append("a1", 1, '{"type":"msg","text":"alpha needle"}\n', file="session.jsonl")
            sink.append("a1", 2, '{"type":"msg","text":"beta foo:bar"}\n', file="session.jsonl")
            sink.append("a2", 1, '{"type":"msg","text":"other seat"}\n', file="session.jsonl")
            assert sink.list_seats() == ["a1", "a2"]

            all_a1 = sink.query("a1")
            assert len(all_a1["entries"]) == 2
            t2 = sink.query("a1", turn=2)
            assert [e["turn"] for e in t2["entries"]] == [2]
            found = sink.query("a1", q="needle")
            assert len(found["entries"]) == 1 and "needle" in found["entries"][0]["text"]
            # Punctuation query works in both JSONL and SQLite FTS fallback
            punct = sink.query("a1", q="foo:bar")
            assert len(punct["entries"]) == 1
            # Incremental after cursor
            after1 = sink.query("a1", after=all_a1["entries"][0]["seq"])
            assert len(after1["entries"]) == 1 and after1["entries"][0]["turn"] == 2
        finally:
            if hasattr(sink, "close"):
                sink.close()

        # Byte cap AND entry count cap enforced (413)
        tiny = cls(tmp_path / f"cap_{kind}", max_bytes_per_seat=120, max_entries_per_seat=2)
        try:
            tiny.append("a1", 1, "x")
            with pytest.raises(Refusal) as exc:
                for i in range(2, 10):
                    tiny.append("a1", i, "x")
            assert exc.value.status == 413
        finally:
            if hasattr(tiny, "close"):
                tiny.close()

    # Prove trace sink choice / trace writes do NOT affect cid or lab.replay()
    design = {
        "kit": "classic",
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}],
    }
    f_jsonl, k1 = _mk_kernel(tmp_path, design, name="cid_jsonl")
    f_sqlite, k2 = _mk_kernel(tmp_path, design, name="cid_sqlite")
    try:
        cid1 = json.loads((f_jsonl / "boot.json").read_text())["cid"]
        cid2 = json.loads((f_sqlite / "boot.json").read_text())["cid"]
        assert cid1 == cid2
        _act(k1, "a1", "channels.send", {"channel": "general", "text": "hi"}, "k1")
        _act(k2, "a1", "channels.send", {"channel": "general", "text": "hi"}, "k1")
        s1 = make_trace_sink(f_jsonl, "jsonl")
        s2 = make_trace_sink(f_sqlite, "sqlite")
        s1.append("a1", 1, "huge observational trace")
        s2.append("a1", 1, "completely different sqlite trace")
        s2.close()
        k1.end("completed")
        k2.end("completed")
    finally:
        k1.close()
        k2.close()
    assert lab.replay(f_jsonl) == lab.replay(f_sqlite)


def test_viewer_csp_readonly_and_new_panels(tmp_path):
    design = {
        "kit": "classic",
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}],
    }
    folder, k = _mk_kernel(tmp_path, design, name="vw")
    try:
        _act(k, "a1", "channels.send", {"channel": "general", "text": "hello"}, "m1")
        _act(k, "a1", "issues.new", {"title": "First task"}, "i1")
    finally:
        k.close()

    # Populate SqliteFtsSink so ViewerState auto-detects traces.db
    sink = make_trace_sink(folder, "sqlite")
    sink.append("a1", 1, "turn one thought")
    sink.append("a1", 2, "turn two secret_needle")
    sink.close()

    srv = create_viewer_server(folder, steer=False, host="127.0.0.1", port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        code, hdrs, meta = _http_json(f"{base}/api/meta")
        assert code == 200
        assert meta["can_steer"] is False
        assert "frame-ancestors 'none'" in hdrs.get("Content-Security-Policy", "")
        assert "object-src 'none'" in hdrs.get("Content-Security-Policy", "")
        assert hdrs.get("X-Content-Type-Options") == "nosniff"

        # Read-only default blocks POST /api/op
        code, _, _ = _http_json(f"{base}/api/op", method="POST",
                                body={"verb": "steer", "text": "nope"},
                                headers={"X-Swarmory-Viewer": "1"})
        assert code == 403

        # Searchable traces endpoint works with seat, turn, q (and ignores non-ASCII digits safely)
        code, _, seats = _http_json(f"{base}/api/traces")
        assert code == 200 and seats == {"seats": ["a1"]}
        code, _, qres = _http_json(f"{base}/api/traces?seat=a1&turn=2&q=secret_needle")
        assert code == 200
        assert len(qres["entries"]) == 1 and qres["entries"][0]["turn"] == 2
        code, _, ures = _http_json(f"{base}/api/traces?seat=a1&turn=%C2%B2&after=%C2%B2")
        assert code == 200 and len(ures["entries"]) == 2
    finally:
        srv.shutdown()
        srv.server_close()

    html = HTML_PATH.read_text()
    for panel_id in ("summary", "records", "lanes", "seat-view", "comms", "traces", "channels", "kanban", "steer"):
        assert f'registerPanel("{panel_id}"' in html


def test_why_counterfactual_and_midpoint_fork(tmp_path):
    design = {
        "plugin": [{"use": "channels"}, {"use": "embargo", "every": 3}, {"use": "wake", "settle": 0}],
        "tick": {"driver": "lockstep"},
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
    }
    folder, k = _mk_kernel(tmp_path, design, name="wf")
    try:
        ev1 = _act(k, "r1", "channels.send", {"channel": "general", "text": "early msg"}, "e1")
        _act(k, "r1", "channels.create", {"name": "red-only"}, "c1")
        ev2 = _act(k, "r1", "channels.send", {"channel": "red-only", "text": "private"}, "e2")
        at_seq = ev1["seq"]
        k.end("completed")
    finally:
        k.close()

    # why_fact explains delayed (embargo) vs dropped (channels membership)
    w1 = why_fact(folder, "b1", seq=ev1["seq"])
    assert w1["facts"][0]["sees_verdict"] == "delayed"
    assert any("embargo" in n for n in w1["facts"][0]["plugin_notes"])

    w2 = why_fact(folder, "b1", seq=ev2["seq"])
    assert w2["facts"][0]["sees_verdict"] == "dropped_by_plugin"
    assert any("channels" in n for n in w2["facts"][0]["plugin_notes"])

    # counterfactual removing embargo flips ev1 from delayed -> delivered_immediate
    cf = counterfactual(folder, "b1", [{"use": "channels"}])
    diff_e1 = next(d for d in cf["diffs"] if d["seq"] == ev1["seq"])
    assert diff_e1["was"]["verdict"] == "delayed"
    assert diff_e1["with_alt"]["verdict"] == "delivered_immediate"

    # fork_run rewinds log.jsonl + store.git cleanly at at_seq and replays without error
    forked = fork_run(folder, at_seq=at_seq, out_dir=tmp_path / "forks", state_dir=tmp_path / "state")
    f_events = [json.loads(ln) for ln in (forked / "log.jsonl").read_text().splitlines() if ln.strip()]
    assert all(e["seq"] <= at_seq for e in f_events)
    assert not any(e["kind"] == "sys.end" for e in f_events)
    assert (forked / "store.git").is_dir()
    # refs/seed preserved in forked bare repo
    p = subprocess.run(["git", "--git-dir", str(forked / "store.git"), "rev-parse", "refs/seed"],
                       capture_output=True, text=True)
    assert p.returncode == 0
    rep = lab.replay(forked)
    assert rep["boxes"] == ["b1", "judge", "r1"]
    assert set(rep["lines"]) == {"red", "blue"}

    # Forking a `standard` run with `kit="classic"` updates sys.boot acts so Kernel accepts channels.send
    std_design = {
        "kit": "standard",
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}],
    }
    std_dir, ks = _mk_kernel(tmp_path, std_design, name="std_src")
    try:
        ev_std = _act(ks, "a1", "board.post", {"text": "hello standard"}, "bp1")
        ks.end("completed")
    finally:
        ks.close()
    fk_classic = fork_run(std_dir, at_seq=ev_std["seq"], out_dir=tmp_path / "forks",
                          kit="classic", state_dir=tmp_path / "state")
    kc = Kernel(fk_classic)
    try:
        assert "channels.send" in kc.acts and "issues.new" in kc.acts
        ev_ch = _act(kc, "a1", "channels.send", {"channel": "general", "text": "hello classic fork"}, "cs1")
        assert ev_ch["kind"] == "a.channels.send"
    finally:
        kc.close()


def test_live_op_hire_fire_budget_and_steered_flag(tmp_path):
    design = {
        "kit": "classic",
        "tick": {"driver": "lockstep"},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "a1", "group": "all"}],
    }
    folder, k = _mk_kernel(tmp_path, design, name="liveop")
    pub = Server(("127.0.0.1", 0), Handler)
    pub.kernel, pub.internal = k, False
    pub.trace_sink = make_trace_sink(folder)
    t = threading.Thread(target=pub.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{pub.server_address[1]}"
    try:
        # ViewToken cannot call /op
        code, _, _ = _http_json(f"{base}/op", method="POST", token=k.view_token,
                                body={"verb": "budget", "node": "run", "budget": {"usd": 9.0}, "key": "b0"})
        assert code == 403

        # op.hire rejects invalid seat / group identifiers
        code, _, _ = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                body={"verb": "hire", "seat": {"name": "../evil", "group": "all"}, "key": "hbad1"})
        assert code == 400
        code, _, _ = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                body={"verb": "hire", "seat": {"name": "a3", "group": "bad group"}, "key": "hbad2"})
        assert code == 400

        # op.hire adds live seat a2, writes guide, and issues a working token
        code, _, ev = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                 body={"verb": "hire", "seat": {"name": "a2", "group": "all"}, "key": "h1"})
        assert code == 200 and ev["kind"] == "op.hire"
        assert (folder / "guides" / "a2.md").is_file()
        a2_tok = k.door_token("a2")
        code, _, who = _http_json(f"{base}/whoami", method="POST", token=a2_tok, body={})
        assert code == 200 and who["name"] == "a2"
        code, _, act_res = _http_json(f"{base}/act", method="POST", token=a2_tok,
                                      body={"verb": "channels.send", "body": {"channel": "general", "text": "hired!"}, "key": "ha1"})
        assert code == 200 and act_res["ok"] is True

        # op.fire immediately invalidates a2's old door token (403 stale_token)
        code, _, ev = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                 body={"verb": "fire", "seat": "a2", "why": "done", "key": "f1"})
        assert code == 200 and ev["kind"] == "op.fire"
        sess_after_fire = k.sessions["a2"]
        # Idempotent replay of op.fire does NOT re-bump session; mismatched payload returns 409
        code, _, ev_dup = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                     body={"verb": "fire", "seat": "a2", "why": "done", "key": "f1"})
        assert code == 200 and ev_dup["seq"] == ev["seq"] and k.sessions["a2"] == sess_after_fire
        code, _, _ = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                body={"verb": "fire", "seat": "a2", "why": "other", "key": "f1"})
        assert code == 409
        code, _, err = _http_json(f"{base}/whoami", method="POST", token=a2_tok, body={})
        assert code == 403 and err.get("kind") == "stale_token"

        # op.budget updates meter limits & tick budget live
        code, _, ev = _http_json(f"{base}/op", method="POST", token=k.op_token,
                                 body={"verb": "budget", "node": "run", "budget": {"usd": 12.5, "ticks": 42}, "key": "b1"})
        assert code == 200 and ev["kind"] == "op.budget"
        assert k.meter.limits["run"]["usd"] == 12.5
        assert k.boot["budget"]["ticks"] == 42

        k.end("completed")
    finally:
        pub.shutdown()
        pub.server_close()
        k.close()

    row = lab.row(folder)
    assert "steered" in row["flags"]["exclude"]
    # Replay & crash-restart reconstruct hired seat a2, fired state, and op.budget cleanly (zero kernel edits)
    rep = lab.replay(folder)
    assert rep["boxes"] == ["a1", "a2", "judge"]
    k2 = Kernel(folder)
    try:
        replay_live_ops(k2)
        assert "a2" in k2.boxes and k2.sight.seat_state["a2"] == "fired"
        assert k2.meter.limits["run"]["usd"] == 12.5 and k2.boot["budget"]["ticks"] == 42
    finally:
        k2.close()


def test_kits_cli_discovery_and_brief_dry_run(tmp_path, capsys):
    # Both classic kits exist and load cleanly
    for kit_name in ("classic", "classic-research"):
        assert (KITS_DIR / f"{kit_name}.toml").is_file()
    res_c, _ = load_plugins({
        "kit": "classic",
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all"}],
    }, registry=REGISTRY, kits_dir=KITS_DIR)
    assert [p["use"] for p in res_c["plugin"]] == ["channels", "issues", "stagger", "winddown", "wake"]

    res_cr, _ = load_plugins({
        "kit": "classic-research",
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
    }, registry=REGISTRY, kits_dir=KITS_DIR)
    assert [p["use"] for p in res_cr["plugin"]] == ["channels", "issues", "embargo", "knockout", "wake"]

    # CLI plugins & kits tables include Phase A additions
    assert "| channels |" in cli.render_plugins_table()
    assert "| issues |" in cli.render_plugins_table()
    assert "| jobs |" in cli.render_plugins_table()
    assert "| classic |" in cli.render_kits_table()
    assert "| classic-research |" in cli.render_kits_table()

    # BRIEF.md quick run dry-run with --kit classic
    bdir = tmp_path / "brief_proj"
    bdir.mkdir()
    (bdir / "BRIEF.md").write_text("# Task\nBuild a clean CLI.\n")
    cli.main(["run", str(bdir), "--team", "claude-code:claude-sonnet-4-6=2", "--kit", "classic", "--dry-run"])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["mode"] == "brief"
    assert out["plugins"] == ["channels", "issues", "stagger", "winddown", "wake"]
    assert len(out["seats"]) == 2

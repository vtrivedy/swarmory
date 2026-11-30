"""Aggressive end-to-end & 250-agent full-stack scale tests for Swarmory v4."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import tracemalloc

import httpx
import pytest

from swarmory.cli import (
    _run_try_checks,
    build_status_report,
    export_run_bundle,
    git_apply_run,
    git_diff_run,
    main as cli_main,
)
from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.proxy.server import ProxyServer, create_app as create_proxy_app
from swarmory.registry import compute_cid, get_extensions_registry, get_harnesses_registry, get_sandboxes_registry, load_extensions
from swarmory.server import create_app
from swarmory.tools import compare_runs, fork_run, why_event
from swarmory.traces import TraceStore, export_trajectories
from swarmory.viewer import ViewerState, create_viewer_app

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_secrets() -> dict[str, str]:
    return {
        "secret": secrets.token_hex(32),
        "op": secrets.token_hex(16),
        "view": secrets.token_hex(16),
        "gateway": secrets.token_hex(16),
    }


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
        env=({**os.environ, **env} if env else None),
    )
    return res.stdout.strip()


# 1. `swarmory try` across chat, team (git.land w/o judge), eval (embargo + external .py ext)
def test_swarmory_try_cli_and_subprocess():
    res = asyncio.run(_run_try_checks())
    assert res["ok"] is True
    assert [c["name"] for c in res["checks"]] == [
        "chat_no_git",
        "team_git_land_no_judge",
        "eval_embargo_external_ext",
    ]
    assert cli_main(["try", "--json"]) == 0
    assert {"channels", "issues", "git_repo", "jobs", "review", "stall", "wake", "stagger", "winddown", "judge", "embargo"} <= set(get_extensions_registry())
    assert {"claude-code", "codex", "agy", "mock"} <= set(get_harnesses_registry())
    assert {"local", "modal"} <= set(get_sandboxes_registry())


# 2. TraceStore FTS5 cross-seat search, quota cache, Viewer RO 403, rich viz API endpoints
@pytest.mark.asyncio
async def test_traces_fts5_viewer_ro_and_html_loc(tmp_path: Path):
    html_text = (REPO_ROOT / "swarmory" / "viewer" / "view.html").read_text(encoding="utf-8")
    for marker in ("Patterns &amp; Communication Map", "Private DMs", "What ", "Session Trace", "/api/commits", "/api/agent/"):
        assert marker in html_text, f"view.html missing expected UI marker {marker!r}"

    sec = _make_secrets()
    design = load_design({
        "kit": "chat",
        "group": [{"name": "all", "branch": "main"}],
        "seat": [{"name": "alice", "group": "all"}, {"name": "bob", "group": "all"}],
    }, kits_dir=KITS_DIR)
    exts, hashes = load_extensions(design["extension"])
    rt = Runtime(tmp_path / "run", {**design, "run_id": "viewer-test", "cid": compute_cid(design, hashes), "brief": "# Demo Brief\nBuild something great."}, sec, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                h_alice = {"Authorization": f"Bearer {rt.seat_token('alice')}"}
                h_bob = {"Authorization": f"Bearer {rt.seat_token('bob')}"}
                h_view = {"Authorization": f"Bearer {rt.view_token}"}

                await client.post("/act", headers=h_alice, json={"action": "channels.send", "key": "m1", "body": {"channel": "general", "text": "hello team"}})
                await client.post("/act", headers=h_alice, json={"action": "channels.send", "key": "dm1", "to": "bob", "body": {"channel": "general", "text": "private note"}})
                await client.post("/traces/append", headers=h_alice, content=b'{"turn":1,"kind":"tool","text":"running pytest on parser module"}\n{"turn":1,"kind":"msg","text":"fixed edge case"}\n')
                await client.post("/traces/append", headers=h_bob, content=b'{"turn":1,"kind":"stderr","text":"timeout connecting to parser cache"}\n')

                # Cross-seat FTS5 search
                r_all = await client.get("/api/traces?q=parser&limit=50", headers=h_view)
                assert r_all.status_code == 200
                items = r_all.json()["items"]
                assert len(items) == 2
                assert {it["seat"] for it in items} == {"alice", "bob"}

                # Chronological per-agent trace endpoint
                r_tr = await client.get("/api/agent/alice/trace?after=0&limit=50", headers=h_view)
                assert r_tr.status_code == 200
                tr_json = r_tr.json()
                assert tr_json["seat"] == "alice" and tr_json["total"] == 2 and [x["kind"] for x in tr_json["items"]] == ["tool", "msg"]

                # Seat + kind filtered FTS5 search
                r_bob = await client.get("/api/traces?q=parser&seat=bob&kind=stderr", headers=h_view)
                assert r_bob.status_code == 200 and len(r_bob.json()["items"]) == 1

                # Viewer HTML + brief + commits (empty on chat) + cached summary + events with topics + RO 403 enforcement
                assert (await client.get("/")).status_code == 200
                assert "Demo Brief" in (await client.get("/api/brief", headers=h_view)).json()["text"]
                assert (await client.get("/api/commits", headers=h_view)).json()["commits"] == []
                sm = (await client.get("/api/summary", headers=h_view)).json()
                assert sm["run_id"] == "viewer-test" and len(sm["seats"]) == 2
                evp = (await client.get("/api/events?after=0&limit=50", headers=h_view)).json()
                assert len(evp["events"]) >= 5
                dm_evs = [e for e in evp["events"] if e["kind"] == "a.channels.send" and e.get("to") == "bob"]
                assert len(dm_evs) == 1 and sorted(dm_evs[0].get("topics") or []) == ["seat:alice", "seat:bob"]
                assert (await client.post("/api/op", headers=h_view, json={"action": "stop", "key": "x"})).status_code == 403
                assert (await client.delete("/api/events", headers=h_view)).status_code == 403

        # Standalone offline viewer over exported folder
        vs = ViewerState(run_dir=tmp_path / "run", view_token="vtok")
        try:
            vapp = create_viewer_app(vs)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=vapp), base_url="http://v") as vc:
                assert (await vc.get("/api/summary", headers={"Authorization": "Bearer vtok"})).json()["mode"] == "offline"
                assert (await vc.post("/api/steer", headers={"Authorization": "Bearer vtok"})).status_code == 403
                assert (await vc.get("/api/summary")).status_code == 403
        finally:
            vs.close()

        # Quota enforcement + path traversal guard on TraceStore
        ts = TraceStore(tmp_path / "quota_traces", max_bytes_per_seat=120, max_entries_per_seat=5)
        try:
            ts.append_jsonl("alice", '{"kind":"msg","text":"ok"}\n')
            with pytest.raises(Exception) as exc:
                ts.append_jsonl("alice", '{"kind":"msg","text":"' + ("x" * 200) + '"}\n')
            assert getattr(exc.value, "status", None) == 413
            for bad_file in ("../../evil.err", "../escape.err", "sub/a.err", ".hidden.err", "bad.txt"):
                with pytest.raises(Exception) as exc_p:
                    ts.append_jsonl("alice", "boom\n", file=bad_file)
                assert getattr(exc_p.value, "status", None) == 400
            # Valid .err filename succeeds cleanly inside root
            ts.append_jsonl("alice", "err\n", file="session-001.err")
            assert (tmp_path / "quota_traces" / "alice.session-001.err").is_file()
        finally:
            ts.close()
    finally:
        rt.close()


# 2b. Agent CLI subprocess tests (act, git-credential, inbox --hook) running with stdlib ONLY
@pytest.mark.asyncio
async def test_agent_cli_stdlib_only_act_credential_and_inbox(tmp_path: Path):
    import sys
    import uvicorn

    sec = _make_secrets()
    design = load_design({
        "kit": "chat",
        "group": [{"name": "all", "branch": "main"}],
        "seat": [{"name": "alice", "group": "all"}, {"name": "bob", "group": "all"}],
    }, kits_dir=KITS_DIR)
    exts, hashes = load_extensions(design["extension"])
    rt = Runtime(tmp_path / "run", {**design, "run_id": "agent-cli-test", "cid": compute_cid(design, hashes)}, sec, extensions=exts)
    app = create_app(rt)
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    srv = uvicorn.Server(cfg)
    srv_task = asyncio.create_task(srv.serve())
    try:
        while not srv.started:
            await asyncio.sleep(0.02)
        port = srv.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        # Block httpx, starlette, uvicorn inside subprocess to prove 100% stdlib-only agent CLI
        stdlib_blocker = (
            "import sys\n"
            "class _Block:\n"
            "    def find_spec(self, name, *a):\n"
            "        if name.split('.')[0] in ('httpx', 'starlette', 'uvicorn'):\n"
            "            raise ModuleNotFoundError(f'blocked {name}')\n"
            "sys.meta_path.insert(0, _Block())\n"
            "from swarmory.cli import main\n"
            "raise SystemExit(main(sys.argv[1:]))\n"
        )
        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(REPO_ROOT),
            "SWARMORY_URL": base_url,
            "SWARMORY_SEAT": "alice",
            "SWARMORY_SEAT_TOKEN": rt.seat_token("alice"),
            "SWARMORY_DIR": str(tmp_path / "alice_dir"),
            "SWARMORY_HARNESS": "claude-code",
        }
        (tmp_path / "alice_dir").mkdir()

        # 1. `swarmory act channels.send --channel general --text "hi @bob"` + `issues.open --tags bug` list coercion
        p_act = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "act", "channels.send", "--channel", "general", "--text", "hi @bob"],
            env=base_env, capture_output=True, text=True, check=True,
        )
        act_out = json.loads(p_act.stdout)
        assert act_out["kind"] == "a.channels.send" and act_out["body"]["text"] == "hi @bob"

        p_iss = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "act", "issues.open", "--title", "Fix bug", "--tags", "bug"],
            env=base_env, capture_output=True, text=True, check=True,
        )
        iss_out = json.loads(p_iss.stdout)
        assert iss_out["kind"] == "a.issues.open" and iss_out["body"]["tags"] == ["bug"]

        # 1b. `swarmory read <ext>` & `swarmory read brief` (100% stdlib-only GET /view/<ext>)
        p_read_iss = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "read", "issues"],
            env=base_env, capture_output=True, text=True, check=True,
        )
        read_iss = json.loads(p_read_iss.stdout)
        assert read_iss["counts"]["total"] == 1 and read_iss["issues"][0]["title"] == "Fix bug"

        p_read_brief = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "read", "brief"],
            env=base_env, capture_output=True, text=True, check=True,
        )
        read_brief = json.loads(p_read_brief.stdout)
        assert "alice" in read_brief["seats"] and "issues" in read_brief["sections"]

        # 2. `swarmory git-credential get` (matching host returns token; foreign host returns empty)
        p_gc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "git-credential", "get"],
            input=f"protocol=http\nhost=127.0.0.1:{port}\n\n",
            env=base_env, capture_output=True, text=True, check=True,
        )
        assert f"username=alice\npassword={rt.seat_token('alice')}\n" == p_gc.stdout
        p_gc_bad = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "git-credential", "get"],
            input="protocol=https\nhost=evil.example.com\n\n",
            env=base_env, capture_output=True, text=True, check=True,
        )
        assert p_gc_bad.stdout == ""

        # 3. `swarmory inbox --hook` for bob receives alice's message as hook JSON, second call is silent
        bob_env = {**base_env, "SWARMORY_SEAT": "bob", "SWARMORY_SEAT_TOKEN": rt.seat_token("bob"), "SWARMORY_DIR": str(tmp_path / "bob_dir")}
        (tmp_path / "bob_dir").mkdir()
        p_in = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "inbox", "--hook"],
            env=bob_env, capture_output=True, text=True, check=True,
        )
        hook_json = json.loads(p_in.stdout)
        assert "hi @bob" in hook_json["hookSpecificOutput"]["additionalContext"]
        p_in2 = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", stdlib_blocker, "inbox", "--hook"],
            env=bob_env, capture_output=True, text=True, check=True,
        )
        assert p_in2.stdout.strip() == ""
    finally:
        srv.should_exit = True
        await srv_task
        rt.close()


# 3. diff / apply, why (seen_cursor watermarks), fork (SQLite + git ref rewind), compare, export, self-explaining status
@pytest.mark.asyncio
async def test_diff_apply_why_fork_compare_export_and_status(tmp_path: Path):
    sec = _make_secrets()
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    # Also init a target repo matching seed so `swarmory apply` can apply the patch cleanly
    target_repo = tmp_path / "target_repo"
    target_repo.mkdir()
    (target_repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(target_repo, "init")
    _git(target_repo, "config", "user.email", "t@test")
    _git(target_repo, "config", "user.name", "t")
    _git(target_repo, "add", ".")
    _git(target_repo, "commit", "-m", "seed")

    design = load_design({
        "kit": "team",
        "group": [{"name": "all", "branch": "main"}],
        "seat": [{"name": "dev1", "group": "all"}, {"name": "dev2", "group": "all"}],
    }, kits_dir=KITS_DIR)
    exts, hashes = load_extensions([
        ({**e, "seed_path": str(seed_dir)} if e.get("use") == "git_repo" else e)
        for e in design["extension"]
    ])
    run_a = tmp_path / "run_a"
    rt = Runtime(run_a, {**design, "run_id": "run-a", "cid": compute_cid(design, hashes)}, sec, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            git_ext = rt.exts.by_name["git_repo"]
            seed_tip = git_ext.branch_tip("main")

            # dev1 chats, charges USD, pushes commit 1 & lands on main
            msg_ev = rt.act("dev1", json.dumps({"action": "channels.send", "key": "ch-1", "body": {"channel": "general", "text": "starting calc"}}).encode())
            rt.internal_charge({"call": "c1", "seat": "dev1", "usd": 0.15, "tokens": 500})
            work = tmp_path / "work"
            subprocess.run(["git", "clone", str(run_a / "store.git"), str(work)], check=True, capture_output=True)
            _git(work, "config", "user.email", "dev1@test")
            _git(work, "config", "user.name", "dev1")
            (work / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
            _git(work, "add", "calc.py")
            _git(work, "commit", "-m", "add mul")
            sha1 = _git(work, "rev-parse", "HEAD")
            _git(work, "push", "origin", "HEAD:refs/seats/dev1/head", env={"REMOTE_USER": "dev1", "SWARMORY_SEAT": "dev1"})
            git_ext.record_push(rt, "dev1", sha1, "refs/seats/dev1/head", 128)
            rt.act("dev1", json.dumps({"action": "git.land", "key": "land-1", "body": {"commit": sha1, "branch": "main"}}).encode())
            for _ in range(100):
                if git_ext.branch_tip("main") != seed_tip:
                    break
                await asyncio.sleep(0.02)
            tip1 = git_ext.branch_tip("main")
            assert tip1 and tip1 != seed_tip
            fork_seq = rt.log.last_seq()

            # dev2 delivers and records seen_cursor watermark via turn_end + posts score + pushes commit 2 & lands
            deliv = rt.deliver("dev2", after=0)
            rt.turn_end("dev2", {"seen_cursor": deliv["cursor"], "call_id": "c2"})
            rt.append("ext:bench", "bench.score", {"target": "calc", "score": 0.92, "by": "dev1"}, key="#score:1", group="all")
            rt.internal_pause({"seat": "dev2", "seconds": 30.0, "reason": "upstream_429"})

            (work / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
            _git(work, "add", "calc.py")
            _git(work, "commit", "-m", "add sub")
            sha2 = _git(work, "rev-parse", "HEAD")
            _git(work, "push", "origin", "HEAD:refs/seats/dev1/head", env={"REMOTE_USER": "dev1", "SWARMORY_SEAT": "dev1"})
            git_ext.record_push(rt, "dev1", sha2, "refs/seats/dev1/head", 128)
            rt.act("dev1", json.dumps({"action": "git.land", "key": "land-2", "body": {"commit": sha2, "branch": "main"}}).encode())
            for _ in range(100):
                if git_ext.branch_tip("main") != tip1:
                    break
                await asyncio.sleep(0.02)
            tip2 = git_ext.branch_tip("main")
            assert tip2 and tip2 != tip1
    finally:
        rt.close()

    # diff & apply
    diff_txt = git_diff_run(run_a, branch="main")
    assert "def mul" in diff_txt and "def sub" in diff_txt
    git_apply_run(run_a, target_repo, branch="main", check_only=True)
    git_apply_run(run_a, target_repo, branch="main")
    assert "def sub" in (target_repo / "calc.py").read_text(encoding="utf-8")

    # self-explaining status
    st = build_status_report(run_a)
    assert st["health"] == "paused"
    assert any("paused" in r for r in st["reasons"])
    assert st["main_pulse"]["lands"] == 2
    assert st["seats"]["dev2"]["state"] == "paused"

    # why (O(1) seen_cursor watermark proof)
    w = why_event(run_a, "dev2", seq=msg_ev.seq)
    assert w["max_seen_cursor"] >= msg_ev.seq
    assert w["events"][0]["verdict"] == "seen"

    # fork at fork_seq -> SQLite truncated AND git refs rewound to tip1 & sha1!
    forked = fork_run(run_a, fork_seq, tmp_path / "forks")
    rewound_main = subprocess.run(["git", "--git-dir", str(forked / "store.git"), "rev-parse", "refs/heads/main"], capture_output=True, text=True, check=True).stdout.strip()
    rewound_seat = subprocess.run(["git", "--git-dir", str(forked / "store.git"), "rev-parse", "refs/seats/dev1/head"], capture_output=True, text=True, check=True).stdout.strip()
    assert rewound_main == tip1
    assert rewound_seat == sha1

    # export bundle & trajectories
    bundle_res = export_run_bundle(run_a, tmp_path / "exported_bundle", fmt="bundle")
    assert "events.sqlite" in bundle_res["files"]
    traj_file = tmp_path / "trajectories.jsonl"
    traj_res = export_run_bundle(run_a, traj_file, fmt="trajectories")
    assert traj_res["trajectories"] >= 2 and traj_file.is_file()

    # compare (equal-budget)
    run_b = tmp_path / "run_b"
    rt_b = Runtime(run_b, {"run_id": "run-b", "seats": [{"name": "dev1", "group": "all"}, {"name": "dev2", "group": "all"}]}, sec)
    try:
        rt_b.internal_charge({"call": "b1", "seat": "dev1", "usd": 0.10, "tokens": 300})
        rt_b.append("ext:bench", "bench.score", {"target": "calc", "score": 0.70, "by": "dev1"}, key="#score:b1", group="all")
    finally:
        rt_b.close()
    cmp = compare_runs([run_a, run_b], equal_budget=True)
    assert cmp["budget_usd"] == pytest.approx(0.10)
    assert len(cmp["runs"]) == 2
    assert cmp["runs"][0]["messages"] == 1
    assert cmp["runs"][0]["broadcasts"] == 1
    assert cmp["runs"][1]["best_score"]["calc"] == pytest.approx(0.70)


# 4. 250-agent full-stack concurrent scale test (channels + issues.claim_next + git.land + streaming proxy + traces)
@pytest.mark.asyncio
async def test_250_agent_full_stack_scale(tmp_path: Path):
    n_seats = 250
    n_issues = 100
    n_lands = 12
    sec = _make_secrets()
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "README.md").write_text("# scale seed\n", encoding="utf-8")

    seats = [{"name": f"seat-{i:03d}", "group": "all", "model": "openai/gpt-5.4-mini"} for i in range(n_seats)]
    design = load_design({
        "kit": "team",
        "group": [{"name": "all", "branch": "main"}],
        "seat": [{"name": "seat", "group": "all", "model": "openai/gpt-5.4-mini"}],
    }, kits_dir=KITS_DIR)
    design["seats"] = seats
    exts, hashes = load_extensions([
        ({**e, "seed_path": str(seed_dir)} if e.get("use") == "git_repo" else e)
        for e in design["extension"]
    ])
    run_dir = tmp_path / "scale_run"
    rt = Runtime(
        run_dir,
        {
            **design, "run_id": "scale-250",
            "budget": {"usd": 500.0}, "cid": compute_cid(design, hashes),
        },
        sec,
        extensions=exts,
    )
    server_app = create_app(rt)

    # Mock upstream OpenAI SSE responder for ProxyServer
    sse_payload = (
        b'data: {"id":"cmpl-1","object":"chat.completion.chunk","model":"gpt-5.4-mini","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
        b'data: {"id":"cmpl-1","object":"chat.completion.chunk","model":"gpt-5.4-mini","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":1000,"completion_tokens":100,"total_tokens":1100,"prompt_tokens_details":{"cached_tokens":800}}}\n\n'
        b"data: [DONE]\n\n"
    )

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_payload)

    tracemalloc.start()
    try:
        async with server_app.router.lifespan_context(server_app):
            server_transport = httpx.ASGITransport(app=server_app)
            proxy = ProxyServer(
                env={"OPENAI_API_KEY": "test-key"},
                runs={"scale-250": ("http://server", rt.gw_auth)},
                default_run="scale-250",
                upstream_transport=httpx.MockTransport(_mock_upstream),
                internal_transport=server_transport,
            )
            proxy_app = create_proxy_app(proxy)

            async with proxy_app.router.lifespan_context(proxy_app):
                proxy_transport = httpx.ASGITransport(app=proxy_app)
                async with (
                    httpx.AsyncClient(transport=server_transport, base_url="http://server") as sc,
                    httpx.AsyncClient(transport=proxy_transport, base_url="http://proxy") as pc,
                ):
                    git_ext = rt.exts.by_name["git_repo"]
                    seed_tip = git_ext.branch_tip("main")

                    # Seed 100 independent issues for the 250 seats to race on
                    h0 = {"Authorization": f"Bearer {rt.seat_token('seat-000')}"}
                    for idx in range(n_issues):
                        r = await sc.post("/act", headers=h0, json={"action": "issues.open", "key": f"open-{idx}", "body": {"title": f"task-{idx}"}})
                        assert r.status_code == 200

                    # Pre-prepare n_lands non-conflicting commits in bare store for concurrent git.land
                    land_commits: list[tuple[str, str]] = []
                    work = tmp_path / "scale_work"
                    subprocess.run(["git", "clone", str(run_dir / "store.git"), str(work)], check=True, capture_output=True)
                    _git(work, "config", "user.email", "scale@test")
                    _git(work, "config", "user.name", "scale")
                    for idx in range(n_lands):
                        sname = f"seat-{idx:03d}"
                        _git(work, "checkout", "-B", f"b-{idx}", seed_tip)
                        (work / f"f_{idx:03d}.txt").write_text(f"by {sname}\n", encoding="utf-8")
                        _git(work, "add", f"f_{idx:03d}.txt")
                        _git(work, "commit", "-m", f"add f_{idx:03d}")
                        sha = _git(work, "rev-parse", "HEAD")
                        _git(work, "push", "origin", f"HEAD:refs/seats/{sname}/head", env={"REMOTE_USER": sname, "SWARMORY_SEAT": sname})
                        git_ext.record_push(rt, sname, sha, f"refs/seats/{sname}/head", 64)
                        land_commits.append((sname, sha))

                    t0 = time.monotonic()

                    async def _run_seat(idx: int) -> tuple[bool, int]:
                        name = f"seat-{idx:03d}"
                        sh = {"Authorization": f"Bearer {rt.seat_token(name)}"}
                        # 1. Heartbeat + channel message
                        assert (await sc.post("/heartbeat", headers=sh, json={})).status_code == 200
                        r_ch = await sc.post("/act", headers=sh, json={"action": "channels.send", "key": f"ch-{idx}", "body": {"channel": "general", "text": f"hello from {name}"}})
                        assert r_ch.status_code == 200

                        # 2. Race on issues.claim_next
                        r_cl = await sc.post("/act", headers=sh, json={"action": "issues.claim_next", "key": f"cl-{idx}", "body": {}})
                        claimed = r_cl.status_code == 200

                        # 3. Streaming LLM call through ProxyServer
                        pr = await pc.post(
                            "/model/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {rt.proxy_token(name)}", "X-Swarmory-Run": "scale-250"},
                            json={"model": "gpt-5.4-mini", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                        )
                        assert pr.status_code == 200 and b"[DONE]" in pr.content

                        # 4. Concurrent git.land for first n_lands seats
                        if idx < n_lands:
                            _, sha = land_commits[idx]
                            rl = await sc.post("/act", headers=sh, json={"action": "git.land", "key": f"land-{idx}", "body": {"commit": sha, "branch": "main"}})
                            assert rl.status_code == 200

                        # 5. Live trace append + deliver
                        rt_tr = await sc.post("/traces/append", headers=sh, content=f'{{"turn":1,"kind":"msg","text":"done {name}"}}\n'.encode())
                        assert rt_tr.status_code == 200
                        dl = await sc.get("/deliver?after=0&limit=50&wait=0", headers=sh)
                        assert dl.status_code == 200 and dl.json()["status"] in ("ok", "wait")
                        return claimed, len(dl.json()["events"])

                    res_list = await asyncio.gather(*(_run_seat(i) for i in range(n_seats)))
                    # Wait for all n_lands merge-tree landings to settle
                    for _ in range(250):
                        if git_ext.snapshot({"group": "all"}, rt.view())["total_lands"] >= n_lands:
                            break
                        await asyncio.sleep(0.02)
                    elapsed = time.monotonic() - t0
                    _, peak_bytes = tracemalloc.get_traced_memory()

                    claimed_total = sum(1 for c, _ in res_list if c)
                    assert claimed_total == n_issues, f"expected exact {n_issues} unique claims, got {claimed_total}"
                    assert git_ext.snapshot({"group": "all"}, rt.view())["total_lands"] == n_lands
                    assert rt.budgets.spent_of("run", "tokens") == n_seats * 1100
                    assert rt.budgets.spent_of("run", "usd") > 0.0
                    assert elapsed < 25.0, f"250-agent scale test took {elapsed:.2f}s"
                    assert peak_bytes < 160 * 1024 * 1024, f"peak RAM too high: {peak_bytes / (1 << 20):.1f} MiB"

            await proxy.aclose()
    finally:
        tracemalloc.stop()
        rt.close()


# 5. Stream 3 regressions: run <plain_dir> --goal, --mission, standalone view (/api/meta,/api/status,/api/view/issues i1),
#    global op.steer under embargo, budget-cap -> raise -> resume, GET /brief.md, async op.stop
@pytest.mark.asyncio
async def test_stream3_run_config_viewer_embargo_steer_and_budget_resume(tmp_path: Path):
    from swarmory.cli import build_parser, prepare_run_config
    from swarmory.extensions.embargo import EmbargoExtension
    from swarmory.extensions.issues import IssuesExtension

    # 1. `swarmory run <plain_dir> --goal "..."` stages BRIEF.md into BOTH run_dir and seeded repo (team & chat)
    plain = tmp_path / "proj"
    plain.mkdir()
    (plain / "main.py").write_text("x = 1\n", encoding="utf-8")
    ns_team = build_parser().parse_args(["run", str(plain), "--team", "mock:mock=2", "--kit", "team", "--goal", "Build calculator", "--out", str(tmp_path / "runs")])
    cfg_t, rdir_t, seed_t, _, brief_t, staged_t = prepare_run_config(ns_team)
    try:
        assert brief_t == "Build calculator\n"
        assert (rdir_t / "BRIEF.md").read_text(encoding="utf-8") == "Build calculator\n"
        assert seed_t is not None and (seed_t / "BRIEF.md").read_text(encoding="utf-8") == "Build calculator\n"
        assert (seed_t / "main.py").is_file()
        assert cfg_t["sandbox_kind"] == "local"
    finally:
        if staged_t:
            import shutil
            shutil.rmtree(staged_t, ignore_errors=True)

    ns_chat = build_parser().parse_args(["run", str(plain), "--team", "mock:mock=2", "--kit", "chat", "--goal", "Discuss plan", "--out", str(tmp_path / "runs")])
    cfg_c, rdir_c, seed_c, _, _, staged_c = prepare_run_config(ns_chat)
    assert (rdir_c / "BRIEF.md").read_text(encoding="utf-8") == "Discuss plan\n"
    assert staged_c is None and seed_c == plain.resolve()

    # 2. `--mission` loads mission.toml into cfg["mission"] and cfg["mission_dir"]
    mdir = tmp_path / "m1"
    (mdir / "seed").mkdir(parents=True)
    (mdir / "seed" / "sol.py").write_text("ans = 1\n", encoding="utf-8")
    (mdir / "mission.toml").write_text('brief = "solve"\n[[target]]\nid = "t1"\nrunner = "command"\nmetric = "pass"\n', encoding="utf-8")
    ns_m = build_parser().parse_args(["run", "--mission", str(mdir), "--team", "mock:mock=1", "--kit", "eval", "--out", str(tmp_path / "runs")])
    cfg_m, _, seed_m, mdir_out, _, staged_m = prepare_run_config(ns_m)
    try:
        assert cfg_m["mission"]["target"][0]["id"] == "t1"
        assert Path(cfg_m["mission_dir"]) == mdir.resolve() and mdir_out == mdir.resolve()
        assert seed_m is not None and (seed_m / "sol.py").is_file()
    finally:
        if staged_m:
            import shutil
            shutil.rmtree(staged_m, ignore_errors=True)

    # 3. Standalone `swarmory view` returns 200 on /api/meta, /api/status, /api/view/issues (i1 IDs!) + budget_usd
    sec = _make_secrets()
    vrun = tmp_path / "view_run"
    rt_v = Runtime(vrun, {"run_id": "v-run", "budget": {"usd": 4.5}, "seats": [{"name": "a1", "group": "all"}]}, sec, extensions=[IssuesExtension()])
    (vrun / "config.json").write_text(json.dumps({"run_id": "v-run", "budget": {"usd": 4.5}}), encoding="utf-8")
    rt_v.act("a1", json.dumps({"action": "issues.open", "key": "o1", "body": {"title": "Real ID check", "tags": ["bug"]}}).encode())
    rt_v.close()
    vs = ViewerState(run_dir=vrun, view_token="vtok")
    try:
        vapp = create_viewer_app(vs)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=vapp), base_url="http://v") as vc:
            hdr = {"Authorization": "Bearer vtok"}
            assert (await vc.get("/api/meta", headers=hdr)).status_code == 200
            assert (await vc.get("/api/status", headers=hdr)).status_code == 200
            sm = (await vc.get("/api/summary", headers=hdr)).json()
            assert sm["budget_usd"] == pytest.approx(4.5)
            iss_r = await vc.get("/api/view/issues", headers=hdr)
            assert iss_r.status_code == 200
            assert iss_r.json()["issues"][0]["id"] == "i1"
    finally:
        vs.close()

    # 4. Global op.steer under embargo reaches ALL groups + instant embargo wakeups on op.budget/op.stop + /healthz stop_done
    from swarmory.core import BaseExtension

    stop_gate = asyncio.Event()

    class SlowStopExt(BaseExtension):
        name = "slow_stop"

        async def on_stop(self, srt, why: str) -> None:
            await asyncio.wait_for(stop_gate.wait(), timeout=2.0)

    emb_dir = tmp_path / "emb_steer"
    rt_e = Runtime(
        emb_dir,
        {
            "run_id": "emb-steer", "embargo": True, "budget": {"usd": 0.10}, "brief": "# Mission Goal\nShip it.\n",
            "groups": [{"name": "red"}, {"name": "blue"}],
            "seats": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
        },
        sec,
        extensions=[EmbargoExtension(), SlowStopExt()],
    )
    op_seen: list[str] = []
    app_e = create_app(rt_e, op_callback=lambda ev: op_seen.append(ev.kind))
    try:
        async with app_e.router.lifespan_context(app_e):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_e), base_url="http://e") as c:
                h_r = {"Authorization": f"Bearer {rt_e.seat_token('r1')}"}
                h_b = {"Authorization": f"Bearer {rt_e.seat_token('b1')}"}
                h_op = {"Authorization": f"Bearer {rt_e.op_token}"}
                h_v = {"Authorization": f"Bearer {rt_e.view_token}"}

                # GET /brief.md & GET /api/meta & /healthz stop_done=False
                assert "Ship it." in (await c.get("/brief.md", headers=h_r)).text
                assert (await c.get("/api/meta", headers=h_v)).json()["mode"] == "live"
                assert (await c.get("/healthz")).json()["stop_done"] is False

                # Global op.steer reaches both red and blue under embargo
                assert (await c.post("/op", headers=h_op, json={"action": "steer", "key": "st-1", "text": "wrap up soon"})).status_code == 200
                assert "op.steer" in op_seen
                dr = (await c.get("/deliver?after=0&wait=0", headers=h_r)).json()
                db = (await c.get("/deliver?after=0&wait=0", headers=h_b)).json()
                assert [e["kind"] for e in dr["events"]] == ["op.steer"]
                assert [e["kind"] for e in db["events"]] == ["op.steer"]

                # Budget cap -> deliver returns budget_spent -> embargoed long-poll wakes IMMEDIATELY (<1s) on op.budget
                rt_e.internal_charge({"call": "c-cap", "seat": "r1", "usd": 0.12, "tokens": 500})
                assert (await c.get("/deliver?after=0&wait=0", headers=h_r)).json()["status"] == "budget_spent"
                t0 = time.monotonic()
                wait_task = asyncio.create_task(c.get(f"/deliver?after={dr['cursor']}&wait=5", headers=h_r))
                await asyncio.sleep(0.05)
                assert (await c.post("/op", headers=h_op, json={"action": "budget", "key": "bg-1", "node": "run", "limits": {"usd": 5.0}})).status_code == 200
                resumed = await wait_task
                assert resumed.status_code == 200 and resumed.json()["status"] == "ok"
                assert (time.monotonic() - t0) < 1.0, "embargoed seat did not wake immediately on op.budget"

                # Embargoed seat blocked on /deliver wakes IMMEDIATELY on op.stop + /healthz stop_done flips after on_stop finishes
                t1 = time.monotonic()
                stop_wait = asyncio.create_task(c.get(f"/deliver?after={db['cursor']}&wait=5", headers=h_b))
                await asyncio.sleep(0.05)
                st_r = await c.post("/op", headers=h_op, json={"action": "stop", "key": "stop-1", "why": "done"})
                assert st_r.status_code == 200 and rt_e.ended is True
                ended_res = await stop_wait
                assert ended_res.json()["status"] == "ended"
                assert (time.monotonic() - t1) < 1.0, "embargoed seat did not wake immediately on op.stop"
                assert (await c.get("/healthz")).json()["stop_done"] is False
                stop_gate.set()
                await asyncio.sleep(0.05)
                assert (await c.get("/healthz")).json()["stop_done"] is True
    finally:
        stop_gate.set()
        rt_e.close()


def test_cli_long_goal_over_255_chars_and_plain_why(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """Regression: --goal strings > 255 bytes must not raise ENAMETOOLONG, and plain `swarmory why` works without --json."""
    from swarmory.cli import build_parser, main as cli_main, prepare_run_config

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "a.py").write_text("x = 1\n", encoding="utf-8")
    long_goal = "Implement feature " + ("x" * 350) + " and verify tests pass."
    args = build_parser().parse_args([
        "run", str(seed), "--kit", "team", "--team", "mock:mock=1",
        "--goal", long_goal, "--out", str(tmp_path / "runs"),
    ])
    cfg, run_dir, _seed, _mdir, brief, staged = prepare_run_config(args)
    try:
        assert brief == long_goal + "\n"
        assert (run_dir / "BRIEF.md").read_text(encoding="utf-8") == long_goal + "\n"
    finally:
        if staged is not None:
            import shutil
            shutil.rmtree(staged, ignore_errors=True)

    # Plain-text `swarmory why <run> <seat>` (without --json) must not raise UnboundLocalError
    why_dir = tmp_path / "why_plain"
    rt = Runtime(why_dir, {"run_id": "why-plain", "groups": [{"name": "all"}], "seats": [{"name": "s1"}]},
                 {"secret": "s" * 32, "op": "op", "view": "vw", "gateway": "gw"})
    try:
        rt.op({"action": "steer", "key": "st1", "text": "hello"})
    finally:
        rt.close()
    assert cli_main(["why", str(why_dir), "s1"]) == 0
    out = capsys.readouterr().out
    assert "why run=why_plain seat=s1" in out and "op.steer" in out


@pytest.mark.asyncio
async def test_viewer_commits_short_sha_land_and_binary_apply(tmp_path: Path):
    """Verify /api/commits, /api/commit diff drawer, short-SHA/HEAD/omitted git.land, and binary git_apply_run."""
    from swarmory.extensions.git_repo import GitRepoExtension, build_tree, commit_tree, run_git

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    target = tmp_path / "target"
    target.mkdir()
    (target / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(target)], check=True)
    subprocess.run(["git", "-C", str(target), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(target), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(target), "add", "."], check=True)
    subprocess.run(["git", "-C", str(target), "commit", "-q", "-m", "init"], check=True)

    sec = _make_secrets()
    design = load_design({
        "kit": "team",
        "group": [{"name": "all", "branch": "main"}],
        "seat": [{"name": "alice", "group": "all"}],
    }, kits_dir=KITS_DIR)
    exts, hashes = load_extensions(design["extension"])
    git_ext = next(e for e in exts if isinstance(e, GitRepoExtension))
    git_ext.seed_path = seed
    run_dir = tmp_path / "run_git"
    rt = Runtime(run_dir, {**design, "run_id": "git-viz-test", "cid": compute_cid(design, hashes)}, sec, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            store = git_ext.store_path
            base = git_ext.branch_tip("main")
            assert base is not None

            def _push_blob(rel: str, data: bytes, parent: str, msg: str) -> str:
                blob = run_git(store, "hash-object", "-w", "--stdin", input=data, text=False).decode().strip()
                entries = {"app.py": ("100644", run_git(store, "rev-parse", f"{parent}:app.py"), 6), rel: ("100644", blob, len(data))}
                tree = build_tree(store, entries)
                sha = commit_tree(store, tree, [parent], msg, author="alice")
                run_git(store, "update-ref", "refs/seats/alice/head", sha)
                git_ext.record_push(rt, "alice", sha, "refs/seats/alice/head", len(data))
                return sha

            # 1. Land with short 8-char SHA
            sha1 = _push_blob("feat.py", b"y = 2\n", base, "add feat")
            rt.act("alice", json.dumps({"action": "git.land", "key": "l-short", "body": {"commit": sha1[:8]}}).encode())
            await git_ext.drain()
            assert git_ext.branch_tip("main") == sha1

            # 2. Land binary file with omitted --commit (defaults to latest seat head)
            bin_bytes = b"\x00\x01\x02\x89PNG\r\n\x1a\n\xff\xfe"
            sha2 = _push_blob("icon.bin", bin_bytes, sha1, "add binary icon")
            rt.act("alice", json.dumps({"action": "git.land", "key": "l-omit", "body": {}}).encode())
            await git_ext.drain()
            assert git_ext.branch_tip("main") == sha2

            # 3. /api/commits + /api/commit diff endpoint
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                hv = {"Authorization": f"Bearer {rt.view_token}"}
                rc = await client.get("/api/commits", headers=hv)
                assert rc.status_code == 200
                cjs = rc.json()
                assert len(cjs["commits"]) == 2
                assert cjs["seat_heads"]["alice"] == sha2
                rd = await client.get(f"/api/commit?sha={sha1[:8]}", headers=hv)
                assert rd.status_code == 200
                djs = rd.json()
                assert djs["sha"] == sha1 and "+y = 2" in djs["patch"]
                assert any(f["path"] == "feat.py" and f["add"] == 1 for f in djs["files"])

            # 4. Binary patch applies cleanly via git_apply_run (--full-index --binary)
            git_apply_run(run_dir, target, branch="main")
            assert (target / "icon.bin").read_bytes() == bin_bytes
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_viewer_custom_extension_auto_panel_and_custom_ui(tmp_path: Path):
    """Verify custom extensions auto-appear in live & offline viewer summaries, and --ui swaps served HTML."""
    from swarmory.cli import build_parser
    from swarmory.core.extensions import BaseExtension, EmittedEvent

    class VotesExtension(BaseExtension):
        name = "votes"
        actions = {"votes.cast": {"choice": ("str", 32)}}

        def __init__(self) -> None:
            self.tallies: dict[str, int] = {}
            self.ballots: list[dict[str, str]] = []

        def on_event(self, ev) -> None:
            if ev.kind == "a.votes.cast":
                ch = ev.body["choice"]
                self.tallies[ch] = self.tallies.get(ch, 0) + 1
                self.ballots.append({"seat": ev.by, "choice": ch})

        def emit(self, ev, view) -> list[EmittedEvent]:
            if ev.kind == "a.votes.cast":
                return [EmittedEvent(kind="votes.tallied", key=f"tally:{ev.seq}", body={"tallies": dict(self.tallies)})]
            return []

        def snapshot(self, params, view) -> dict:
            return {"total_votes": len(self.ballots), "leading": max(self.tallies, key=self.tallies.get) if self.tallies else "", "ballots": list(self.ballots)}

    sec = _make_secrets()
    design = load_design({
        "kit": "chat",
        "group": [{"name": "all"}],
        "seat": [{"name": "alice", "group": "all"}, {"name": "bob", "group": "all"}],
    }, kits_dir=KITS_DIR)
    exts, hashes = load_extensions(design["extension"])
    exts.append(VotesExtension())
    run_dir = tmp_path / "run_votes"
    rt = Runtime(run_dir, {**design, "run_id": "votes-run", "cid": compute_cid(design, hashes)}, sec, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ha = {"Authorization": f"Bearer {rt.seat_token('alice')}"}
                hb = {"Authorization": f"Bearer {rt.seat_token('bob')}"}
                hv = {"Authorization": f"Bearer {rt.view_token}"}

                assert (await client.post("/act", headers=ha, json={"action": "votes.cast", "key": "v1", "body": {"choice": "plan-a"}})).status_code == 200
                assert (await client.post("/act", headers=hb, json={"action": "votes.cast", "key": "v2", "body": {"choice": "plan-a"}})).status_code == 200

                # Live viewer exposes custom extension snapshot in /api/summary and /api/view/votes
                sm = (await client.get("/api/summary", headers=hv)).json()
                assert sm["sections"]["votes"]["total_votes"] == 2
                assert sm["sections"]["votes"]["leading"] == "plan-a"
                rv = (await client.get("/api/view/votes", headers=hv)).json()
                assert len(rv["ballots"]) == 2
    finally:
        rt.close()

    # Offline viewer auto-folds custom extension events into sections["votes"] and supports custom --ui HTML
    custom_html = tmp_path / "custom_ui.html"
    custom_html.write_text("<!doctype html><html><body>CUSTOM SWARMORY UI</body></html>", encoding="utf-8")
    vs = ViewerState(run_dir=run_dir, ui_path=custom_html)
    try:
        vapp = create_viewer_app(vs)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=vapp), base_url="http://v") as vc:
            idx = await vc.get("/")
            assert idx.status_code == 200 and "CUSTOM SWARMORY UI" in idx.text
            off_sm = (await vc.get("/api/summary")).json()
            assert off_sm["sections"]["votes"]["count"] == 4  # 2 casts + 2 tallies
            assert off_sm["sections"]["votes"]["by_seat"] == {"alice": 1, "bob": 1}
            off_ext = (await vc.get("/api/view/votes")).json()
            assert off_ext["count"] == 4
    finally:
        vs.close()

    with pytest.raises(FileNotFoundError):
        ViewerState(run_dir=run_dir, ui_path=tmp_path / "missing.html")

    parsed = build_parser().parse_args(["view", str(run_dir), "--ui", str(custom_html)])
    assert parsed.ui == str(custom_html)
    assert "Auto-rendered plugin panel" in (REPO_ROOT / "swarmory" / "viewer" / "view.html").read_text(encoding="utf-8")


def test_mcp_stdio_end_to_end(tmp_path: Path):
    """Real stdio subprocess E2E test of `swarmory mcp`: initialize, tools/list, try, launch, live ops, inspect, diff, apply, fork, compare, why, stop."""
    import sys
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "hello.txt").write_text("seed\n", encoding="utf-8")
    runs_dir = tmp_path / "runs"

    proc = subprocess.Popen(
        [sys.executable, "-m", "swarmory.cli", "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
    )
    assert proc.stdin is not None and proc.stdout is not None
    req_id = 0

    def rpc(method: str, params: dict | None = None, *, lsp: bool = False) -> dict:
        nonlocal req_id
        req_id += 1
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, **({"params": params} if params is not None else {})}
        raw = json.dumps(msg).encode("utf-8")
        if lsp:
            proc.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
        else:
            proc.stdin.write(raw + b"\n")
        proc.stdin.flush()
        if lsp:
            hdr = proc.stdout.readline().decode("ascii").strip()
            assert hdr.lower().startswith("content-length:")
            length = int(hdr.split(":", 1)[1].strip())
            assert proc.stdout.readline() in (b"\r\n", b"\n")
            return json.loads(proc.stdout.read(length).decode("utf-8"))
        return json.loads(proc.stdout.readline().decode("utf-8"))

    def call(tool: str, args: dict | None = None, *, lsp: bool = False) -> tuple[bool, dict]:
        resp = rpc("tools/call", {"name": tool, "arguments": args or {}}, lsp=lsp)
        assert "result" in resp, resp
        res = resp["result"]
        return bool(res.get("isError")), json.loads(res["content"][0]["text"])

    try:
        # 1. Initialize + tools/list (test both JSONL and Content-Length framing)
        init = rpc("initialize", {"protocolVersion": "2024-11-05", "clientInfo": {"name": "pytest"}})
        assert init["result"]["serverInfo"]["name"] == "swarmory"
        tl = rpc("tools/list", lsp=True)
        tool_names = {t["name"] for t in tl["result"]["tools"]}
        assert {"swarmory_try", "swarmory_launch", "swarmory_status", "swarmory_inspect", "swarmory_steer", "swarmory_budget", "swarmory_seat", "swarmory_stop", "swarmory_diff", "swarmory_apply", "swarmory_why", "swarmory_fork", "swarmory_compare", "swarmory_runs"} <= tool_names

        # 2. Zero-spend swarmory_try via MCP
        err, tr = call("swarmory_try")
        assert not err and tr["ok"] is True and len(tr["checks"]) == 3

        # 3. Launch a real local mock team run via MCP (never leaks tokens!)
        err, launched = call("swarmory_launch", {
            "repo": str(seed), "team": "mock:mock=2", "kit": "team",
            "goal": "Build demo feature", "sandbox": "local",
            "budget": 1.0, "seconds": 30, "out": str(runs_dir), "wait_ready_seconds": 8.0,
        })
        assert not err and launched["run_dir"] and launched["run_id"], launched
        assert "op_token" not in json.dumps(launched) and "view_token" not in json.dumps(launched)
        run_dir = Path(launched["run_dir"])

        # Wait briefly until live.json or events.sqlite settles
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not (run_dir / "events.sqlite").is_file():
            time.sleep(0.1)

        # 4. Live ops (if still running) + status + runs + inspect
        if (run_dir / "live.json").is_file():
            call("swarmory_steer", {"run": str(run_dir), "text": "wrap up cleanly"})
            call("swarmory_budget", {"run": str(run_dir), "node": "run", "usd": 2.0})
            call("swarmory_stop", {"run": str(run_dir), "why": "mcp_e2e_done"})

        # Wait for launched subprocess to finish cleanly
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            err_s, st = call("swarmory_status", {"run": str(run_dir)})
            if not err_s and st.get("ended"):
                break
            time.sleep(0.15)

        err_r, rlist = call("swarmory_runs", {"out": str(runs_dir)})
        assert not err_r and any(r["run_id"] == launched["run_id"] for r in rlist["runs"])

        err_sm, sm = call("swarmory_inspect", {"run": str(run_dir), "what": "summary"})
        assert not err_sm and sm["run_id"] == launched["run_id"] and len(sm["seats"]) == 2
        err_ev, evp = call("swarmory_inspect", {"run": str(run_dir), "what": "events", "limit": 50})
        assert not err_ev and len(evp["events"]) >= 2
        err_br, br = call("swarmory_inspect", {"run": str(run_dir), "what": "brief"})
        assert not err_br and "Build demo feature" in br["text"]
        err_df, df = call("swarmory_diff", {"run": str(run_dir), "stat": True})
        assert not err_df and "branch" in df

        # 5. Offline analysis tools via MCP: why, fork, compare
        seat0 = sm["seats"][0]["name"]
        err_w, why_res = call("swarmory_why", {"run": str(run_dir), "seat": seat0})
        assert not err_w and why_res["seat"] == seat0
        err_f, fk = call("swarmory_fork", {"run": str(run_dir), "seq": 1, "out": str(tmp_path / "forks")})
        assert not err_f and fk["at_seq"] == 1 and Path(fk["fork_dir"]).is_dir()
        err_c, cmp_res = call("swarmory_compare", {"run_a": str(run_dir), "run_b": fk["fork_dir"]})
        assert not err_c and len(cmp_res["runs"]) == 2

        # 6. Unknown tool returns isError=True cleanly without crashing stdio loop
        err_u, unk = call("swarmory_does_not_exist")
        assert err_u and "unknown tool" in unk["detail"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
        assert proc.returncode == 0, proc.stderr.read().decode("utf-8", errors="replace")


@pytest.mark.asyncio
async def test_idle_sleep_teammates_guide_live_pricing_and_harbor_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Regression suite for real-run feedback: idle spin fix, teammates/sandbox guide, LiteLLM async pricing, and Harbor jobs (env/config/stderr/max_model_jobs)."""
    from swarmory.extensions.jobs import JobsExtension, _build_clean_env, _build_harbor_env, default_job_runner
    from swarmory.guide import generate_guide
    from swarmory.proxy.usage import parse_litellm, price_usage, refresh_pricing_cache
    from swarmory.worker import SeatWorker

    # 1. Idle spin loop fix: default idle_nudge_seconds=0 sleeps on empty /deliver after turn 1; wakes on real event
    class _FakeClient:
        url = "http://fake"
        def __init__(self, responses: list[dict]):
            self.responses = list(responses)
            self.calls = 0
            self.turn_ends: list[int] = []
        def heartbeat(self, _body: dict) -> dict: return {"ok": True}
        def deliver(self, wait: float = 25.0) -> dict:
            self.calls += 1
            return self.responses.pop(0) if self.responses else {"status": "ended"}
        def turn_end(self, turn: int, **_kw) -> dict:
            self.turn_ends.append(turn)
            return {"status": "ok"}

    fc = _FakeClient([
        {"status": "ok", "events": []},  # turn 1: starts seat
        {"status": "ok", "events": []},  # idle timeout 1 -> must NOT wake LLM
        {"status": "ok", "events": []},  # idle timeout 2 -> must NOT wake LLM
        {"status": "ok", "events": [{"seq": 5, "tick": 1, "by": "bob", "kind": "a.channels.send", "body": {"channel": "general", "text": "@alice ping"}}]},
        {"status": "ended"},
    ])
    wdir = tmp_path / "seat_w"
    wdir.mkdir()
    worker = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(wdir), "SWARMORY_SEAT": "alice", "SWARMORY_TOKEN": "t", "SWARMORY_URL": "http://fake"},
        client=fc,
        idle_nudge_seconds=0.0,
    )
    prompts_seen: list[str] = []
    def _fake_session(turn: int, prompt: str):
        prompts_seen.append(prompt)
        worker.resumable.write_text("1", encoding="utf-8")
        return 0, [], None, ""
    worker.run_session = _fake_session  # type: ignore[method-assign]
    worker.live()
    assert len(prompts_seen) == 2, f"expected 2 turns (start + real event), got {len(prompts_seen)}: {prompts_seen}"
    assert "@alice ping" in prompts_seen[1] and "Continue your work." not in prompts_seen[1]

    # Configurable idle_nudge_seconds > 0 wakes after quiet interval
    fc2 = _FakeClient([{"status": "ok", "events": []}, {"status": "ok", "events": []}, {"status": "ended"}])
    wdir2 = tmp_path / "seat_w2"
    wdir2.mkdir()
    w2 = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(wdir2), "SWARMORY_SEAT": "alice", "SWARMORY_TOKEN": "t", "SWARMORY_URL": "http://fake"},
        client=fc2,
        idle_nudge_seconds=0.01,
    )
    seen2: list[str] = []
    def _fake_s2(turn: int, prompt: str):
        seen2.append(prompt)
        w2.resumable.write_text("1", encoding="utf-8")
        time.sleep(0.02)
        return 0, [], None, ""
    w2.run_session = _fake_s2  # type: ignore[method-assign]
    w2.live()
    assert len(seen2) == 2 and "No new team events" in seen2[1]

    # 2. Teammates & sandbox block in guide (strictly group-scoped!)
    guide = generate_guide(
        {"name": "alice", "group": "red", "model": "claude-opus-5-5"},
        seats=[
            {"name": "alice", "group": "red", "model": "claude-opus-5-5"},
            {"name": "bob", "group": "red", "model": "gpt-6.1-sol"},
            {"name": "secret-blue", "group": "blue", "model": "gpt-6.1-sol"},
        ],
    )
    assert "`bob`" in guide and "secret-blue" not in guide and "Your Sandbox & Coordination" in guide

    # 3. Single-source async LiteLLM pricing + 24h disk cache
    ll_parsed = parse_litellm({
        "claude-opus-5-5": {
            "litellm_provider": "anthropic",
            "input_cost_per_token": 4e-6, "output_cost_per_token": 2e-5, "cache_read_input_token_cost": 2e-7,
        },
        "gpt-6.1-sol": {
            "litellm_provider": "openai",
            "input_cost_per_token": 2e-6, "output_cost_per_token": 1e-5,
            "input_cost_per_token_above_200k_tokens": 4e-6, "output_cost_per_token_above_200k_tokens": 1.5e-5,
        },
    })
    assert abs(price_usage(ll_parsed, "claude-opus-5-5", {"input": 100000, "output": 10000, "cached": 50000}) - (0.4 + 0.2 + 0.01)) < 1e-6
    assert abs(price_usage(ll_parsed, "gpt-6.1-sol", {"input": 250000, "output": 10000}) - (1.0 + 0.15)) < 1e-6

    cache_file = tmp_path / "pricing_cache.json"
    cache_file.write_text(json.dumps({"fetched_at": time.time(), "models": ll_parsed}), encoding="utf-8")
    loaded_cache = await refresh_pricing_cache(cache_path=cache_file, ttl_seconds=3600)
    assert "gpt-6.1-sol" in loaded_cache and "claude-opus-5-5" in loaded_cache

    # 4. Harbor jobs: clean env strips Modal+LLM creds, harbor env preserves Modal (no LLM keys), sealed task.toml, --env + -c config, stderr, max_model_jobs (S8/S9)
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-test-modal")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-test-modal")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    cenv = _build_clean_env(tmp_path)
    assert "MODAL_TOKEN_ID" not in cenv and "ANTHROPIC_API_KEY" not in cenv
    jenv = _build_harbor_env(tmp_path)
    assert jenv.get("MODAL_TOKEN_ID") == "ak-test-modal" and "ANTHROPIC_API_KEY" not in jenv

    invoked_log = tmp_path / "harbor_invoked.txt"
    fake_harbor = tmp_path / "fake_harbor.sh"
    fake_harbor.write_text(
        f"#!/bin/sh\necho \"ARGS:$*\" > {invoked_log}\necho \"MODAL:$MODAL_TOKEN_ID\" >> {invoked_log}\necho boom-on-stderr >&2\nexit 1\n",
        encoding="utf-8",
    )
    fake_harbor.chmod(0o755)
    monkeypatch.setenv("HARBOR", str(fake_harbor))
    repo = tmp_path / "harbor_repo"
    (repo / "tasks" / "t1").mkdir(parents=True)
    (repo / "tasks" / "t1" / "task.toml").write_text('[task]\nname = "t1"\n[environment]\nnetwork_mode = "no-network"\n', encoding="utf-8")
    (repo / "cfg.yaml").write_text("agent: oracle\n", encoding="utf-8")
    jres = default_job_runner({"path": "tasks/t1", "agent": "oracle", "attempts": 1, "env": "modal", "config": "cfg.yaml"}, repo, 10.0)
    assert jres["ok"] is False and jres["env"] == "modal"
    logged = invoked_log.read_text(encoding="utf-8")
    assert "--env modal" in logged and "-c " in logged and "MODAL:ak-test-modal" in logged
    assert "boom-on-stderr" in jres["error"]

    # max_model_jobs (S9): cap model jobs at 1 while allowing oracle/nop concurrently
    def _slow_runner(job, workdir, timeout):
        time.sleep(0.05)
        return {"ok": True, "passed": 1, "total": 1, "trials": []}
    jext = JobsExtension(max_concurrent_swarm=4, max_concurrent_per_seat=4, max_model_jobs=1, runner_fn=_slow_runner)
    sec = _make_secrets()
    rt_j = Runtime(tmp_path / "run_jobs", {"run_id": "jobs-s9", "groups": [{"name": "all"}], "seats": [{"name": "a1", "group": "all"}]}, sec, extensions=[jext])
    try:
        # 1st model job accepted
        rt_j.act("a1", json.dumps({"action": "jobs.run", "key": "mj1", "body": {"path": "tasks/t1", "agent": "claude-code", "model": "claude-opus-5-5"}}).encode())
        # 2nd concurrent model job refused (S9)
        with pytest.raises(Exception) as exc_mj:
            rt_j.act("a1", json.dumps({"action": "jobs.run", "key": "mj2", "body": {"path": "tasks/t1", "agent": "codex", "model": "gpt-6.1-sol"}}).encode())
        assert getattr(exc_mj.value, "status", None) == 429
        # oracle job (model-free) STILL accepted despite model cap!
        rt_j.act("a1", json.dumps({"action": "jobs.run", "key": "or1", "body": {"path": "tasks/t1", "agent": "oracle"}}).encode())
    finally:
        rt_j.close()


def test_cli_budget_design_preservation_none_and_s10_seed_stripping(tmp_path: Path):
    """Verify --budget defaults to None (never clobbers design.toml or --subscription), --budget none uncaps, and S10 seed stripping works."""
    import shutil
    from swarmory.cli import build_parser, prepare_run_config

    design_file = tmp_path / "design.toml"
    design_file.write_text(
        'kit = "chat"\n[budget]\nusd = 12.5\n[[seat]]\nname = "ada"\nharness = "mock"\nmodel = "mock"\n',
        encoding="utf-8",
    )
    # 1. Omitting --budget preserves design.toml [budget] usd
    ns1 = build_parser().parse_args(["run", "--design", str(design_file), "--out", str(tmp_path / "r1")])
    cfg1, *_ = prepare_run_config(ns1)
    assert cfg1["budget"]["usd"] == pytest.approx(12.5)

    # 2. --budget none explicitly uncaps design.toml budget
    ns2 = build_parser().parse_args(["run", "--design", str(design_file), "--budget", "none", "--out", str(tmp_path / "r2")])
    cfg2, *_ = prepare_run_config(ns2)
    assert "usd" not in (cfg2.get("budget") or {})

    # 3. --subscription without --budget does NOT impose a $5 cap
    ns3 = build_parser().parse_args(["run", "--team", "mock:mock=1", "--kit", "chat", "--subscription", "--out", str(tmp_path / "r3")])
    cfg3, *_ = prepare_run_config(ns3)
    assert (cfg3.get("budget") or {}).get("usd") is None

    # 4. S10 seed stripping: strips .env*, *.pem, *.key, out-of-tree symlinks, and AGENTS/CLAUDE/GEMINI.md (unless --keep-agent-docs)
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    seed = tmp_path / "seed_repo"
    (seed / "sub").mkdir(parents=True)
    (seed / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (seed / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (seed / ".env.local").write_text("TOKEN=secret\n", encoding="utf-8")
    (seed / "cert.pem").write_text("PEM", encoding="utf-8")
    (seed / "priv.key").write_text("KEY", encoding="utf-8")
    (seed / "AGENTS.md").write_text("target agent doc", encoding="utf-8")
    (seed / "CLAUDE.md").write_text("target claude doc", encoding="utf-8")
    (seed / "GEMINI.md").write_text("target gemini doc", encoding="utf-8")
    (seed / "sub" / "CLAUDE.md").write_text("nested claude doc", encoding="utf-8")
    os.symlink(str(outside), seed / "escape_link.txt")
    os.symlink("app.py", seed / "ok_link.py")

    ns_strip = build_parser().parse_args(["run", str(seed), "--team", "mock:mock=1", "--kit", "team", "--out", str(tmp_path / "r4")])
    _, _, eff_seed, _, _, staged = prepare_run_config(ns_strip)
    try:
        assert eff_seed is not None
        assert (eff_seed / "app.py").is_file()
        assert (eff_seed / "ok_link.py").is_symlink()
        for stripped in (".env", ".env.local", "cert.pem", "priv.key", "AGENTS.md", "CLAUDE.md", "GEMINI.md", "sub/CLAUDE.md", "escape_link.txt"):
            assert not (eff_seed / stripped).exists() and not (eff_seed / stripped).is_symlink(), f"{stripped} should be stripped"
    finally:
        if staged:
            shutil.rmtree(staged, ignore_errors=True)

    ns_keep = build_parser().parse_args(["run", str(seed), "--team", "mock:mock=1", "--kit", "team", "--keep-agent-docs", "--out", str(tmp_path / "r5")])
    _, _, eff_keep, _, _, staged_keep = prepare_run_config(ns_keep)
    try:
        assert eff_keep is not None
        assert (eff_keep / "AGENTS.md").is_file() and (eff_keep / "CLAUDE.md").is_file() and (eff_keep / "GEMINI.md").is_file()
        assert not (eff_keep / ".env").exists() and not (eff_keep / "priv.key").exists() and not (eff_keep / "escape_link.txt").is_symlink()
    finally:
        if staged_keep:
            shutil.rmtree(staged_keep, ignore_errors=True)


def test_builtin_verb_schemas_exact_parity():
    """Verify CLI BUILTIN_ACTION_SCHEMAS stays 100% identical to all built-in extension action schemas."""
    from swarmory.cli import BUILTIN_ACTION_SCHEMAS

    reg = get_extensions_registry()
    actual: dict[str, dict] = {}
    for cls in reg.values():
        actual.update(cls().actions)
    assert BUILTIN_ACTION_SCHEMAS == actual


def test_readonly_tracestore_offline_embargo_and_reader_folding(tmp_path: Path):
    """Verify read_only TraceStore never writes to disk (even on 0o555 dir), offline embargo detects use='embargo', and reader folds judge lands, unpriced calls, and clears stale errors."""
    run_dir = tmp_path / "ro_run"
    sec = _make_secrets()
    design = load_design({
        "kit": "eval",
        "group": [{"name": "red", "branch": "red"}, {"name": "blue", "branch": "blue"}],
        "seat": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
    }, kits_dir=KITS_DIR)
    rt = Runtime(run_dir, {**design, "run_id": "ro-embargo"}, sec)
    try:
        # Simulate refusal -> subsequent successful turn (must clear stale last_error), unpriced charge, and judge land
        rt.append("sys", "sys.refusal", {"seat": "r1", "action": "issues.claim_next", "kind": "no_ready_issue", "text": "none"}, key="ref1", to="r1", group="red")
        rt.append("sys", "sys.turn.end", {"seat": "r1", "turn": 1, "status": "ok"}, key="te1", group="red")
        rt.append("meter", "meter.charge", {"call": "u1", "seat": "r1", "usd": None, "unpriced": True, "tokens": 200}, key="u1", group="red")
        rt.append("judge", "judge.score", {"target": "t1", "line": "red", "score": 0.95, "by": "r1", "landed": True, "tip": "a1b2c3d4" * 5}, key="js1", group="red")
    finally:
        rt.close()
    (run_dir / "config.json").write_text(json.dumps({**design, "run_id": "ro-embargo"}), encoding="utf-8")

    # Lock run_dir read-only (0o555) with NO traces/ directory!
    assert not (run_dir / "traces").exists()
    os.chmod(run_dir, 0o555)
    try:
        vs = ViewerState(run_dir=run_dir)
        try:
            assert vs.traces.read_only is True
            assert not (run_dir / "traces").exists(), "read-only ViewerState must never create traces/"
            assert vs.traces.search(q="anything")["items"] == []
            assert vs.traces.seat_trace("r1")["items"] == []
            sm = vs.summary(force=True)
            assert sm["embargo"] is True
            assert sm["main_pulse"]["lands"] == 1
            assert sm["main_pulse"]["tips"]["red"] == "a1b2c3d4" * 5
            assert sm["spent"]["unpriced"] == 1
        finally:
            vs.close()

        st = build_status_report(run_dir)
        assert st["health"] == "healthy", f"stale refusal should clear after turn.end, got {st}"
        assert st["seats"]["r1"]["last_error"] is None
        assert st["seats"]["r1"]["unpriced"] == 1
        assert st["main_pulse"]["lands"] == 1

        w = why_event(run_dir, "r1")
        assert w["embargo"] is True
    finally:
        os.chmod(run_dir, 0o755)


def test_viewer_js_private_dm_fmt_text_and_mcp_child_cleanup(tmp_path: Path):
    """Verify view.html isPrivateMsg/fmtText correctness and MCP server version/notifications/schema/child reaping on EOF."""
    import shutil
    import sys
    from swarmory.mcp import SERVER_INFO, TOOLS, SwarmoryMCPServer

    # 1. Verify view.html isPrivateMsg & fmtText via Node.js if installed
    if shutil.which("node"):
        html_path = REPO_ROOT / "swarmory" / "viewer" / "view.html"
        js_check = (
            "const fs = require('fs');\n"
            f"const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');\n"
            "const src = html.match(/<script>([\\s\\S]*?)<\\/script>/)[1];\n"
            "const esc = s => String(s ?? '').replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
            "const fnPriv = new Function('return (' + src.match(/function isPrivateMsg\\([\\s\\S]*?\\n  \\}/)[0] + ')')();\n"
            "const seats = new Set(['alice', 'bob']);\n"
            "// 2-member topic channel (to=null, topics=['seat:alice','seat:bob']) MUST NOT be a private DM!\n"
            "if (fnPriv({kind:'a.channels.send', to:null, group:'all', topics:['seat:alice','seat:bob']}, seats) !== false) throw new Error('2-member channel misclassified as DM');\n"
            "// Explicit DM to specific seat IS private\n"
            "if (fnPriv({kind:'a.channels.send', to:'bob', group:'all', topics:['seat:alice','seat:bob']}, seats) !== true) throw new Error('real DM missed');\n"
            "// Broadcast to all or group is NOT private\n"
            "if (fnPriv({kind:'a.channels.send', to:'all', group:'all', topics:['all']}, seats) !== false) throw new Error('broadcast misclassified');\n"
            "const fnFmt = new Function('esc', 'lastModel', 'return (' + src.match(/function fmtText\\([\\s\\S]*?\\n  \\}/)[0] + ')')(esc, {issueIds: new Set(['i1']), knownShas: new Set()});\n"
            "const out = fnFmt('Check i32 and i64 and defaced and 12345678 vs i1 and a1b2c3d4');\n"
            "if (out.includes('data-open-issue=\"i32\"') || out.includes('data-open-issue=\"i64\"')) throw new Error('i32/i64 turned into fake issue button: ' + out);\n"
            "if (out.includes('data-open-commit=\"defaced\"') || out.includes('data-open-commit=\"12345678\"')) throw new Error('defaced/digits turned into fake commit button: ' + out);\n"
            "if (!out.includes('data-open-issue=\"i1\"') || !out.includes('data-open-commit=\"a1b2c3d4\"')) throw new Error('real refs not linked: ' + out);\n"
        )
        subprocess.run(["node", "-e", js_check], check=True, capture_output=True, text=True)

    # 2. Verify MCP metadata, schemas, notification silence, and child cleanup on stdin EOF
    assert SERVER_INFO["version"] == "0.5.0"
    by_name = {t["name"]: t["inputSchema"]["properties"] for t in TOOLS}
    assert "seq" in by_name["swarmory_why"]
    assert {"reset_to", "fresh_session"} <= set(by_name["swarmory_seat"])

    srv = SwarmoryMCPServer()
    assert srv.handle_request({"jsonrpc": "2.0", "method": "ping"}) is None
    assert srv.handle_request({"jsonrpc": "2.0", "id": None, "method": "notifications/initialized"}) is None

    # Spawn a real sleep child through MCP server and prove stdin EOF reaps/terminates it!
    child_pid_file = tmp_path / "child.pid"
    mcp_driver = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "import swarmory.mcp as m\n"
        "orig_init = m.SwarmoryMCPServer.__init__\n"
        "def patched_init(self):\n"
        "    orig_init(self)\n"
        "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "    self._procs.append(p)\n"
        f"    Path({json.dumps(str(child_pid_file))}).write_text(str(p.pid))\n"
        "m.SwarmoryMCPServer.__init__ = patched_init\n"
        "raise SystemExit(m.serve_stdio())\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", mcp_driver],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    proc.stdin.flush()
    assert json.loads(proc.stdout.readline().decode())["id"] == 1
    child_pid = int(child_pid_file.read_text().strip())
    # Close stdin -> EOF must trigger srv.shutdown() and kill child_pid!
    proc.stdin.close()
    proc.wait(timeout=10)
    assert proc.returncode == 0
    # Confirm child_pid is dead (os.kill(pid, 0) raises ProcessLookupError)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

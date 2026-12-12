"""Real worker outcomes, session ownership and lifecycle boundaries."""

import asyncio
import json
import subprocess
import sys

import pytest

from swarmory.reader import build_status_report
from swarmory.config import ConfigError, load_design
from swarmory.core import BaseExtension, Refusal, Runtime
from swarmory.extensions import ChannelsExtension
from swarmory.launcher import AsyncLauncher
from swarmory.reader import iter_sqlite_events
from swarmory.server import create_app

SEC = {k: f"test-{k}" for k in ("secret", "proxy", "op", "view")}
CFG = load_design({"team": [{"name": "red", "branch": "integration"}],
                   "agent": [{"name": "ada", "team": "red", "harness": "mock"}]})


def test_live_add_checks_remote_routes_active_roster_and_current_limits(tmp_path):
    from swarmory.launcher import bind_roster_validation

    with Runtime(tmp_path, CFG, SEC) as rt:
        bind_roster_validation(rt, sandbox_kind="modal", env={"SWARMORY_MAX_OAUTH_AGENTS": "1"},
                               proxy_routes={"openai": "oauth"})

        def add(name, harness="codex", model="gpt-6.3-astra"):
            rt.op({"action": "add", "key": name, "agent": dict(name=name, harness=harness, model=model, team="red")})

        with pytest.raises(Refusal, match="no route"):
            add("bea", "agy", "gemini-4-neon")
        add("bea")
        with pytest.raises(Refusal, match="at most 1"):
            add("cat")
        rt.op({"action": "remove", "key": "remove", "agent": "bea"})
        rt.op({"action": "budget", "key": "limit", "scope": "team/red", "limits": {"usd": 2}})
        with pytest.raises(Refusal, match="known price"):
            add("cat", model="gpt-future")
        add("cat")
        assert rt.sessions["cat"] == 1


class Sandbox:
    kind = "local"

    def __init__(self):
        self.starts = []
        self.active = set()
        self.allow = asyncio.Event()
        self.entered = asyncio.Event()

    async def start(self, spec):
        self.starts.append(spec)
        sid = str(len(self.starts))
        self.entered.set()
        await self.allow.wait()
        self.active.add(sid)
        return sid

    async def stop(self, sid):
        self.active.remove(sid)

    async def list_live(self, _):
        return [{"id": sid} for sid in self.active]


@pytest.mark.asyncio
async def test_launch_generation_fences_retries_and_interleaved_start(tmp_path):
    with Runtime(tmp_path, CFG, SEC) as rt:
        sandbox = Sandbox()
        launcher = AsyncLauncher(rt, sandbox, server_url="http://localhost")
        add = {"action": "add", "key": "once", "agent": {"name": "bea", "team": "red", "harness": "mock"}}
        restart = {"action": "restart", "key": "next", "agent": "bea", "fresh_session": True}
        first = asyncio.create_task(launcher.apply_op(add))
        await asyncio.wait_for(sandbox.entered.wait(), timeout=2)
        old_token = rt.agent_token("bea")
        restarted = rt.op(restart)
        sandbox.allow.set()
        await asyncio.gather(first, launcher.apply_op(add), launcher.reconcile_op(restarted), launcher.apply_op(restart))
        assert sandbox.active == {"2"}
        assert [spec["tags"]["gen"] for spec in sandbox.starts] == ["1", "2"]
        assert {spec["env"]["SWARMORY_BRANCH"] for spec in sandbox.starts} == {"integration"}
        assert sandbox.starts[-1]["env"]["SWARMORY_FRESH_SESSION"] == "1"
        with pytest.raises(Refusal):
            rt.verify_agent_token(old_token)
        await launcher.apply_op({"action": "remove", "key": "rm", "agent": "bea"})
        await launcher.apply_op(restart)
        assert not sandbox.active
        before = rt.log.last_seq()
        with pytest.raises(Refusal):
            await launcher.apply_op({**restart, "key": "new"})
        assert rt.log.last_seq() == before
        await launcher.stop_all()


@pytest.mark.asyncio
async def test_live_retry_after_start_failure(tmp_path):
    with Runtime(tmp_path, CFG, SEC) as rt:
        sandbox = Sandbox()
        sandbox.allow.set()
        launcher = AsyncLauncher(rt, sandbox, server_url="http://localhost")
        op = {"action": "add", "key": "retry", "agent": {"name": "bea", "team": "red", "harness": "mock"}}
        start = sandbox.start

        async def fail_once(spec):
            sandbox.start = start
            raise ValueError("start failed")

        sandbox.start = fail_once
        with pytest.raises(ValueError, match="start failed"):
            await launcher.apply_op(op)
        ev = await launcher.apply_op(op)
        assert ev.result["session"] == 1
        assert sandbox.active == {"1"}
        assert sum(e.kind == "op.add" for e in rt.log.iter_events()) == 1
        await launcher.stop_all()


@pytest.mark.parametrize("agent", [{"name": "all"}, {"name": "red"}, {"name": "a", "team": "unknown"},
                                   {"name": "ADa"}, {"name": "bea", "budget": {"tokens": -1}}])
def test_invalid_live_add_leaves_history_unchanged(tmp_path, agent):
    with Runtime(tmp_path, CFG, SEC) as rt:
        before = rt.log.last_seq()
        with pytest.raises(Refusal):
            rt.op({"action": "add", "key": "k", "agent": {"team": "red", **agent}})
        assert rt.log.last_seq() == before


def test_name_conflicts_after_expansion_and_turn_retry(tmp_path):
    with pytest.raises(ConfigError, match="duplicate"):
        load_design({"agent": [{"name": "dev", "count": 2}, {"name": "dev-1"}]})
    with Runtime(tmp_path, CFG, SEC) as rt:
        first = rt.turn_end("ada", {"turn": 1})
        rt.step_tick()
        assert rt.turn_end("ada", {"turn": 1}) == first
        assert rt.turns["ada"] == 1
        rt.op({"action": "restart", "key": "next", "agent": "ada"})
        with pytest.raises(Refusal, match="expected turn"):
            rt.turn_end("ada", {"turn": 1})
        assert rt.turn_end("ada", {"turn": 2})["turn"] == 2


@pytest.mark.asyncio
async def test_cancelling_a_waiter_preserves_accepted_work(tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class Service(BaseExtension):
        name = "slow"

        async def on_commit(self, events, srt):
            if any(ev.kind == "notice" for ev in events):
                started.set()
                await release.wait()
                finished.set()

    with Runtime(tmp_path, CFG, SEC, [Service()]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            rt.append("core", "notice", {})
            await asyncio.wait_for(started.wait(), 1)
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(rt.flush_commits(), 0.05)
            finally:
                release.set()
            await rt.flush_commits()
            assert finished.is_set()


@pytest.mark.asyncio
async def test_commit_drain_includes_completion_handlers(tmp_path):
    class FailsImmediately(BaseExtension):
        name = "immediate"

        async def on_commit(self, events, srt):
            if any(ev.kind == "notice" for ev in events):
                raise OSError("operation failed")

    with Runtime(tmp_path, CFG, SEC, [FailsImmediately()]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            rt.append("core", "notice", {})
            await rt.flush_commits()
            assert rt.service_errors == ["on_commit: OSError"]
        assert rt.log.iter_events()[-1].body["service_errors"] == rt.service_errors


@pytest.mark.asyncio
async def test_startup_failure_unwinds_and_shutdown_settles(tmp_path):
    stopped = []

    class First(BaseExtension):
        name = "first"

        async def on_start(self, srt):
            pass

        async def on_stop(self, srt, reason):
            stopped.append(reason)

    class Fails(BaseExtension):
        name = "bad"

        async def on_start(self, srt):
            raise ValueError("service unavailable")

    with Runtime(tmp_path / "bad", CFG, SEC, [First(), Fails()]) as rt:
        app = create_app(rt)
        with pytest.raises(ValueError, match="service unavailable"):
            async with app.router.lifespan_context(app):
                pytest.fail("startup unexpectedly succeeded")
        assert stopped == ["startup_failed"]
        assert rt.failed and rt.finalized

    class Settles(BaseExtension):
        name = "settles"

        async def on_stop(self, srt, reason):
            srt.rt.internal_charge({"agent": "ada", "call_id": "first", "usd": 0.1, "tokens": 1})

    with Runtime(tmp_path / "good", CFG, SEC, [ChannelsExtension(), Settles()]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            token = rt.proxy_token("ada")
            rt.internal_hold({"token": token, "call_id": "first", "est_usd": 0.4})
            req = {"action": "channels.send", "body": {"text": "first"}, "key": "first"}
            saved = rt.act("ada", json.dumps(req).encode())
            rt.op({"action": "stop", "reason": "enough", "key": "stop"})
            assert rt.ended and not rt.finalized
            with pytest.raises(Refusal):
                rt.internal_hold({"token": token, "call_id": "late", "est_usd": 0.4})
            assert rt.act("ada", json.dumps(req).encode()) == saved
            with pytest.raises(Refusal):
                rt.act("ada", json.dumps({**req, "key": "late"}).encode())
        end = rt.log.get(rt.log.last_seq())
        assert end.kind == "sys.end" and end.body["reason"] == "enough"
        assert end.body["spent"]["usd"] == 0.1 and end.body["unsettled_calls"] == 0


@pytest.mark.parametrize(("codes", "reason", "rc"), [([0], "completed", 0), ([7], "failed", 1),
                                                     ([7, 0], "partial_failure", 1), ([None], "timeout", 0)])
def test_real_worker_exit_outcomes(tmp_path, codes, reason, rc):
    config = tmp_path / "swarmory.toml"
    blocks = []
    for i, code in enumerate(codes):
        script = "import time; time.sleep(20)" if code is None else f"raise SystemExit({code})"
        blocks.append(f'[[agent]]\nname="dev{i}"\ncmd=' + json.dumps(["{python}", "-c", script]))
    config.write_text("\n".join(blocks))
    proc = subprocess.run([sys.executable, "-m", "swarmory.cli", "run", "--config", str(config),
                           "--out", str(tmp_path), "--seconds", "1" if None in codes else "20"],
                          timeout=35, capture_output=True, text=True)
    assert proc.returncode == rc, proc.stderr
    [folder] = tmp_path.glob("run-*")
    report = build_status_report(folder)
    assert report["finalized"] and report["end_reason"] == reason
    assert not (folder / "live.json").exists()
    assert iter_sqlite_events(folder)[0][-1].kind == "sys.end"
    for i, code in enumerate(codes):
        if code is not None:
            exit_info = report["worker_exits"][f"dev{i}"]
            assert exit_info["exit_code"] == code and exit_info["attempt"] == (6 if code else 1)


def test_relaunch_redelivers_only_the_unfinished_turn(tmp_path):
    import time
    from pathlib import Path
    from swarmory.mcp import SwarmoryMCPServer

    script = tmp_path / "crash.py"
    script.write_text("""
import os
from swarmory.worker import AgentWorker
worker = AgentWorker()
original = worker.run_session
def run(turn, prompt):
    path = worker.dir / f"prompt-{turn}"
    if turn == 3 and not (worker.dir / "crash").exists():
        (worker.dir / "crash").write_text(prompt)
        os._exit(7)
    path.write_text(prompt)
    return original(turn, prompt)
worker.run_session = run
worker.live()
""")
    config = tmp_path / "swarmory.toml"
    config.write_text('[[agent]]\nname="dev"\nharness="mock"\ncmd=' + json.dumps(["{python}", str(script)]))
    server = SwarmoryMCPServer()
    try:
        launch = server.call_tool("swarmory_run", {"config": str(config), "out": str(tmp_path), "seconds": 30})
        run = Path(launch["run_dir"])
        agent = run / "agents" / "dev"
        def wait_for_turn(turn):
            end = time.monotonic() + 12
            while time.monotonic() < end:
                events, _ = iter_sqlite_events(run)
                if any(e.kind == "sys.turn.end" and e.body["turn"] == turn for e in events):
                    return
                time.sleep(0.05)
            pytest.fail(f"turn {turn} did not finish: {build_status_report(run)}")
        wait_for_turn(1)
        first = server.call_tool("swarmory_steer", {"run": str(run), "text": "already acknowledged"})
        wait_for_turn(2)
        second = server.call_tool("swarmory_steer", {"run": str(run), "text": "pending on restart"})
        wait_for_turn(3)
        recovered = (agent / "prompt-3").read_text()
        assert "pending on restart" in recovered and "pending on restart" in (agent / "crash").read_text()
        assert "already acknowledged" not in recovered
    finally:
        server.shutdown()
    events, _ = iter_sqlite_events(run)
    [exit_] = [e for e in events if e.kind == "sys.worker_exit"]
    assert exit_.body["exit_code"] == 7 and exit_.body["retry"]
    turns = [e for e in events if e.kind == "sys.turn.end"]
    assert [e.meta["seen_cursor"] for e in turns] == [0, first["seq"], second["seq"]]
    assert [e.body["session"] for e in turns] == [1, 1, 2]


def test_nontransient_harness_errors_exhaust_the_supervisors_retry_limit(tmp_path):
    command = ["{python}", "-c", """import os
os.environ["SWARMORY_MOCK_SCRIPT"] = '{"exit":7,"tokens":{},"stderr":"broken harness"}'
from swarmory.worker import main
main()
"""]
    config = tmp_path / "swarmory.toml"
    config.write_text('[[agent]]\nname="dev"\nharness="mock"\ncmd=' + json.dumps(command))
    proc = subprocess.run([sys.executable, "-m", "swarmory.cli", "run", "--config", str(config),
                           "--out", str(tmp_path), "--seconds", "20"], timeout=30, text=True, capture_output=True)
    [folder] = tmp_path.glob("run-*")
    report = build_status_report(folder)
    assert proc.returncode == 1 and report["end_reason"] == "failed"
    assert report["worker_exits"]["dev"]["attempt"] == 6
    assert report["worker_exits"]["dev"]["exit_code"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("without_waitid", [False, True] if sys.platform == "darwin" else [False])
async def test_worker_exit_releases_its_process_group(tmp_path, monkeypatch, without_waitid):
    import fcntl
    import os
    from swarmory.sandboxes import LocalSandbox

    if without_waitid:
        monkeypatch.delattr(os, "waitid", raising=False)
    # A crashed worker leaves a child holding a file lock. Keep the child bounded even on regression.
    program = """
import fcntl, os, subprocess, sys
lock = open("work.lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4)"], pass_fds=[lock.fileno()])
os._exit(7)
"""
    sb = LocalSandbox(os_sandbox="none")
    sid = await sb.start({"cwd": str(tmp_path), "cmd": [sys.executable, "-c", program]})
    try:
        async with asyncio.timeout(3):
            while await sb.list_live():
                await asyncio.sleep(0.02)
        assert sb.poll_exit(sid) == 7
        await sb.stop(sid)
        with (tmp_path / "work.lock").open() as probe:
            async with asyncio.timeout(1):
                while True:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.02)
    finally:
        sb.close()


@pytest.mark.asyncio
async def test_failed_inventory_still_stops_known_workers_and_records_failure(tmp_path):
    class InventoryDown(Sandbox):
        async def list_live(self, _):
            raise OSError("inventory unavailable")

    with Runtime(tmp_path, CFG, SEC) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            sandbox = InventoryDown()
            sandbox.allow.set()
            launcher = AsyncLauncher(rt, sandbox, server_url="http://localhost")
            await launcher.start_waves()
            assert sandbox.active
            rt.end("operator")
            with pytest.raises(OSError, match="inventory unavailable"):
                await launcher.stop_all()
            assert not sandbox.active
            await launcher.stop_all()
        assert rt.finalized and rt.failed
        assert rt.log.iter_events()[-1].body["service_errors"] == ["worker cleanup: OSError"]

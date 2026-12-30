"""Tests for race-free stop_when_idle quiescence detection and swarmory_wait_idle."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from swarmory.core import BaseExtension, Runtime
from swarmory.extensions.message_board import MessageBoard
from swarmory.launcher import AsyncLauncher
from swarmory.mcp import SwarmoryMCPServer
from swarmory.run import RunOptions, run as run_swarm
from swarmory.sandboxes import make_sandbox
from swarmory.server import create_app
from swarmory.run import _start_local_uvicorn


def _secrets() -> dict[str, str]:
    return {"secret": "s" * 32, "op": "op", "view": "view", "proxy": "proxy"}


def _rt(tmp_path: Path, agents: list[dict[str, Any]], exts: list[Any] | None = None, **extra: Any) -> Runtime:
    cfg = {
        "run_id": "run-000000000001",
        "agents": agents,
        "teams": [{"name": "default"}],
        "budget": {},
        **extra,
    }
    return Runtime(tmp_path, cfg, _secrets(), extensions=exts or [MessageBoard(allow_dms=True)])


def test_idle_state_not_idle_at_boot_and_blocks_on_pending_dm(tmp_path: Path) -> None:
    rt = _rt(tmp_path, [{"name": "alice", "team": "default"}, {"name": "bob", "team": "default"}])
    try:
        # Fresh boot: waiting state alone must NOT count as idle.
        st0 = rt.idle_state()
        assert st0["idle"] is False
        assert "not_parked:alice" in st0["reasons"]
        assert "not_parked:bob" in st0["reasons"]

        # Bob finishes turn 1 at seen_cursor=1 -> bob is parked, alice still active.
        rt.turn_end("bob", {"turn": 1, "status": "ok", "meta": {"seen_cursor": 1}})
        st1 = rt.idle_state()
        assert st1["idle"] is False
        assert "not_parked:alice" in st1["reasons"]

        # Alice sends a DM to Bob during turn 1, then ends turn 1.
        dm_payload = json.dumps({"action": "message-board.send", "key": "k1", "to": "bob", "body": {"text": "check this"}}).encode()
        ev = rt.act("alice", dm_payload)
        rt.turn_end("alice", {"turn": 1, "status": "ok", "meta": {"seen_cursor": ev.seq - 1}})

        # Bob has an unread waking DM -> must NOT report idle!
        st2 = rt.idle_state()
        assert st2["idle"] is False
        assert "pending_wake:bob" in st2["reasons"]

        # Bob receives the DM via deliver -> unparked.
        d = rt.deliver("bob", after=1, wake_only=True)
        assert d["wake"] is True and len(d["events"]) == 1
        assert rt.idle_state()["idle"] is False

        # Bob finishes turn 2 having seen the DM -> now truly idle!
        rt.turn_end("bob", {"turn": 2, "status": "ok", "meta": {"seen_cursor": d["cursor"]}})
        st3 = rt.idle_state()
        assert st3["idle"] is True
        assert st3["reasons"] == []
    finally:
        rt.close()


def test_idle_state_blocks_on_paused_agent_and_restart_generation(tmp_path: Path) -> None:
    rt = _rt(tmp_path, [{"name": "alice", "team": "default"}])
    try:
        rt.turn_end("alice", {"turn": 1, "status": "ok", "meta": {"seen_cursor": 1}})
        assert rt.idle_state()["idle"] is True

        # Paused agent must not report idle.
        rt.internal_pause({"agent": "alice", "seconds": 30.0, "reason": "rate_limit"})
        st_p = rt.idle_state()
        assert st_p["idle"] is False
        assert "paused:alice" in st_p["reasons"]

        # Clear pause into the past, verify idle returns.
        rt.budgets.pauses.clear()
        assert rt.idle_state()["idle"] is True

        # op.restart bumps session generation -> previous parking is invalidated!
        rt.op({"action": "restart", "key": "r1", "agent": "alice", "fresh_session": True})
        st_r = rt.idle_state()
        assert st_r["idle"] is False
        assert "not_parked:alice" in st_r["reasons"]

        # Stale session mark_parked is ignored; current session mark_parked succeeds.
        rt.mark_parked("alice", 1, session=1)
        assert rt.idle_state()["idle"] is False
        rt.mark_parked("alice", rt.log.last_seq(), session=2)
        assert rt.idle_state()["idle"] is True
    finally:
        rt.close()


def test_idle_state_blocks_on_async_on_commit_and_ext_pending_work(tmp_path: Path) -> None:
    gate = asyncio.Event()
    started = asyncio.Event()

    class SlowCommitExt(BaseExtension):
        name = "slow"
        actions = {"ping": {"text": ("str", 100)}}

        def __init__(self) -> None:
            self.busy = False

        def has_pending_work(self) -> bool:
            return self.busy

        async def on_commit(self, events: list[Any], srt: Any) -> None:
            if any(ev.kind == "a.slow.ping" for ev in events):
                started.set()
                await gate.wait()

    async def _run() -> None:
        ext = SlowCommitExt()
        rt = _rt(tmp_path, [{"name": "alice", "team": "default"}], exts=[MessageBoard(), ext])
        try:
            rt.bind_service_loop(asyncio.get_running_loop(), rt)
            rt.turn_end("alice", {"turn": 1, "status": "ok", "meta": {"seen_cursor": 1}})
            await rt.flush_commits()
            assert rt.idle_state()["idle"] is True

            # Extension pending work blocks idle.
            ext.busy = True
            assert "ext_pending:slow" in rt.idle_state()["reasons"]
            ext.busy = False
            assert rt.idle_state()["idle"] is True

            # Async on_commit task blocks idle until completion.
            rt.act("alice", json.dumps({"action": "slow.ping", "key": "p1", "body": {"text": "hi"}}).encode())
            await asyncio.wait_for(started.wait(), timeout=2.0)
            st_c = rt.idle_state()
            assert st_c["idle"] is False
            assert "pending_commits" in st_c["reasons"]

            gate.set()
            await rt.flush_commits()
            assert rt.idle_state()["idle"] is True
            assert rt.try_end_idle() is True
            assert rt.ended is True
            assert rt.end_reason == "idle"
        finally:
            rt.close()

    asyncio.run(_run())


def test_idle_stop_preserves_partial_failure_on_crashed_worker(tmp_path: Path) -> None:
    rt = _rt(tmp_path, [{"name": "alice", "team": "default"}, {"name": "bob", "team": "default"}])
    try:
        rt.turn_end("alice", {"turn": 1, "status": "ok", "meta": {"seen_cursor": 1}})
        rt.append("core", "sys.worker_exit", {"agent": "bob", "session": 1, "exit_code": 1, "attempt": 6, "retry": False}, key="#exit:bob")
        st = rt.idle_state()
        assert st["idle"] is True
        assert st["has_failed"] is True
        assert rt.try_end_idle() is True
        assert rt.end_reason == "partial_failure"
        assert rt.failed is True
    finally:
        rt.close()


def test_fork_flush_has_pending_work() -> None:
    import importlib.util

    ff_path = Path(__file__).resolve().parents[1] / "examples" / "extensions" / "fork_flush.py"
    spec = importlib.util.spec_from_file_location("fork_flush_mod", ff_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ext = mod.ForkFlushExtension(triggers=(0.33, 0.67))
    ext._branch_teams = ["t1", "t2"]
    # Initial fanout blocks idle even if triggers exhausted.
    assert ext.has_pending_work() is True
    ext._next_trigger_idx = len(ext.triggers)
    assert ext.has_pending_work() is True  # Still in multi-team fanout!
    # Once trunk selected on final round, parked loser teams no longer block idle!
    ext._phase = "trunk"
    ext._parked_teams.add("t2")
    assert ext.has_pending_work() is False
    ext._stepping = True
    assert ext.has_pending_work() is True


def test_stop_when_idle_live_mock_run(tmp_path: Path) -> None:
    out_dir = tmp_path / "runs"
    cfg_path = tmp_path / "swarmory.toml"
    cfg_path.write_text(
        """
kit = "chat"
stop_when_idle = true
idle_grace_seconds = 0.2

[[agent]]
name = "alice"
harness = "mock"
model = "mock"

[[agent]]
name = "bob"
harness = "mock"
model = "mock"
""",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    rc = asyncio.run(run_swarm(RunOptions(
        config=str(cfg_path),
        goal="Say hello once and finish.",
        seconds=45,
        out=str(out_dir),
    )))
    elapsed = time.monotonic() - t0
    assert rc == 0
    assert elapsed < 20.0, f"expected fast idle stop, took {elapsed:.1f}s"
    run_dirs = list(out_dir.glob("run-*"))
    assert len(run_dirs) == 1
    from swarmory.reader import build_status_report
    rep = build_status_report(run_dirs[0])
    assert rep["ended"] is True
    assert rep["end_reason"] == "idle"


def test_mcp_wait_idle_observational_and_after_seq(tmp_path: Path) -> None:
    out_dir = tmp_path / "runs"
    cfg_path = tmp_path / "swarmory.toml"
    cfg_path.write_text(
        """
kit = "chat"
stop_when_idle = false

[[agent]]
name = "alice"
harness = "mock"
model = "mock"
""",
        encoding="utf-8",
    )
    srv = SwarmoryMCPServer()
    try:
        started = srv.call_tool("swarmory_run", {
            "config": str(cfg_path),
            "goal": "Say hi once.",
            "seconds": 45,
            "out": str(out_dir),
            "wait_ready_seconds": 10.0,
        })
        run_dir = started["run_dir"]
        w1 = srv.call_tool("swarmory_inspect", {"run": run_dir, "wait_idle": True, "timeout_seconds": 15.0})
        assert w1["state"] == "idle"
        assert w1["idle"] is True
        assert w1["ended"] is False

        # Steer wakes alice and returns seq; wait_idle(after_seq=seq) waits through turn 2.
        st_ev = srv.call_tool("swarmory_steer", {"run": run_dir, "text": "one more update", "to": "alice"})
        w2 = srv.call_tool("swarmory_inspect", {"run": run_dir, "wait_idle": True, "timeout_seconds": 15.0, "after_seq": st_ev["seq"]})
        assert w2["state"] == "idle"
        assert w2["last_seq"] >= st_ev["seq"]
        assert w2["status"]["agents"]["alice"]["turn"] >= 2

        # Stop and verify wait_idle observes ended.
        srv.call_tool("swarmory_stop", {"run": run_dir, "reason": "done"})
        w3 = srv.call_tool("swarmory_inspect", {"run": run_dir, "wait_idle": True, "timeout_seconds": 10.0})
        assert w3["state"] == "ended"
        assert w3["ended"] is True
    finally:
        srv.shutdown()

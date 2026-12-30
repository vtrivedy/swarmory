"""Drive actual MCP processes sharing the same output root."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from swarmory.client import read_live_meta
from swarmory.mcp import SwarmoryMCPServer
from swarmory.reader import build_status_report, iter_sqlite_events


def start_mcp():
    return subprocess.Popen([sys.executable, "-m", "swarmory.cli", "mcp"], text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def launch(proc, out, label, detached=False):
    req = {"id": 7, "jsonrpc": "2.0", "method": "tools/call", "params": {
        "name": "swarmory_run",
        "arguments": {"out": str(out), "goal": label, "agents": "mock:mock", "detached": detached,
                      "stop_when_idle": False, "seconds": 30, "wait_ready_seconds": 10},
    }}
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    data = json.loads(proc.stdout.readline())["result"]
    assert not data["isError"], data
    result = json.loads(data["content"][0]["text"])
    assert result["ready"] and result["running"]
    folder = Path(result["run_dir"])
    assert result["run_id"] == folder.name == read_live_meta(folder)["run_id"]
    assert (folder / "live.json").stat().st_mode & 0o077 == 0
    assert (folder / "instruction.md").read_text().strip() == label
    return folder


def disconnect(proc):
    proc.stdin.close()
    assert proc.wait(timeout=15) == 0


def test_concurrent_launches_cannot_adopt_each_others_run(tmp_path):
    with start_mcp() as left, start_mcp() as right, ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(launch, left, tmp_path, "task A"), pool.submit(launch, right, tmp_path, "task B")
        one, two = a.result(timeout=15), b.result(timeout=15)
        assert one != two
        disconnect(left)
        assert build_status_report(one)["end_reason"] == "mcp_disconnect"
        assert iter_sqlite_events(one)[0][-1].kind == "sys.end"
        assert not (one / "live.json").exists()
        assert not build_status_report(two)["ended"]
        disconnect(right)
        assert build_status_report(two)["finalized"]


def test_detached_launch_can_be_observed_and_stopped_from_a_new_host(tmp_path):
    with start_mcp() as proc:
        folder = launch(proc, tmp_path, "independent run", detached=True)
        disconnect(proc)
    other = SwarmoryMCPServer()
    run = str(folder)
    try:
        assert not other.call_tool("swarmory_inspect", {"run": run, "what": "summary"})["ended"]
        steer = other.call_tool("swarmory_steer", {"run": run, "text": "Finish"})
        assert steer["kind"] == "op.steer"
    finally:
        other.call_tool("swarmory_stop", {"run": run, "reason": "done"})
    deadline = time.monotonic() + 10
    while (folder / "live.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not (folder / "live.json").exists()
    status = build_status_report(folder)
    assert status["finalized"] and status["end_reason"] == "done"


def test_invalid_launch_has_no_side_effects(tmp_path):
    server = SwarmoryMCPServer()
    with pytest.raises(ValueError, match="only one roster"):
        server.call_tool("swarmory_run", {"out": str(tmp_path), "agents": "mock:mock", "config": "swarmory.toml"})
    assert not list(tmp_path.iterdir())


def test_invalid_mcp_arguments_and_launch_failures_are_actionable(tmp_path):
    server = SwarmoryMCPServer()

    def call(name, **args):
        return server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                     "params": {"name": name, "arguments": args}})["result"]

    launch = dict(agents="mock:mock", out=str(tmp_path), seconds=5)
    try:
        for extra in ({"subscription": "false"}, {"no_web": 0}, {"detach": True}, {"out": ""}):
            assert call("swarmory_run", **{**launch, **extra})["isError"]
        # A mistyped option must never become permission to write or import code.
        for name, extra in (("swarmory_inspect", {"wait_idel": True}),
                            ("swarmory_inspect", {"trust_extensions": "false"})):
            result = call(name, run=str(tmp_path), **extra)
            assert result["isError"] and "argument" in result["structuredContent"]["detail"]
        assert not list(tmp_path.iterdir())
        result = call("swarmory_run", **launch, path=str(tmp_path / "missing"))
        failure = result["structuredContent"]
        assert result["isError"] and failure["returncode"] != 0
        assert not failure["running"] and not failure["ready"]
        assert Path(failure["log_path"]).stem == failure["run_id"]
        assert "path not found" in Path(failure["log_path"]).read_text()
    finally:
        server.shutdown()


def test_cli_and_mcp_share_keys_and_respect_explicit_targets(tmp_path, monkeypatch):
    from swarmory.client import Refused

    server = SwarmoryMCPServer()
    with start_mcp() as proc:
        folder = launch(proc, tmp_path, "retry")
        monkeypatch.setenv("SWARMORY_SERVER_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("SWARMORY_OP_TOKEN", "wrong-host")
        run = str(folder)
        def cli(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-m", "swarmory.cli", *args, "--json", "--run", run],
                timeout=10, text=True))

        add = {"run": run, "action": "add", "name": "reader", "harness": "mock", "model": "mock",
               "git_access": "read", "actions": ["task-board.claim_next"], "role": "Reviewer", "key": "add-reader"}
        one = server.call_tool("swarmory_agent", add)
        assert one["seq"] == cli("agent", "add", "reader", "--harness", "mock", "--model", "mock",
                                 "--role", "Reviewer", "--git-access", "read", "--actions", "task-board.claim_next",
                                 "--key", "add-reader")["seq"]
        restart = cli("agent", "restart", "reader", "--key", "twice")
        retry = server.call_tool("swarmory_agent", {"run": run, "action": "restart", "name": "reader", "key": "twice"})
        assert restart == retry and retry["result"]["session"] == 2
        steer = {"run": run, "to": "reader", "text": "check", "key": "review"}
        original = server.call_tool("swarmory_steer", steer)
        assert cli("steer", "check", "--to", "reader", "--key", "review") == original
        with pytest.raises(Refused) as mismatch:
            server.call_tool("swarmory_steer", {**steer, "text": "changed"})
        assert mismatch.value.status == 409
        budget = cli("budget", "run", "--tokens", "500", "--key", "cap")
        assert cli("budget", "run", "--tokens", "500", "--key", "cap") == budget
        cli("agent", "remove", "reader", "--key", "done")
        assert server.call_tool("swarmory_steer", steer) == original
        disconnect(proc)
    events = iter_sqlite_events(folder)[0]
    for kind in ("op.add", "op.restart", "op.steer", "op.budget"):
        assert len([e for e in events if e.kind == kind]) == 1

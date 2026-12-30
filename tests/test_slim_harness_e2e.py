"""Live end-to-end tests for the slim Swarmory research harness surface."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from swarmory.cli import _parse_act_body
from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.extensions import MessageBoard
from swarmory.harbor_agent import SwarmoryAgent
from swarmory.harnesses import get_harness
from swarmory.reader import fold_run_state, inspect_run
from swarmory.registry import load_extensions
from swarmory.run import RunOptions, run as run_swarm

REPO_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _mcp_stdio(*extra_args: str, env: dict[str, str] | None = None):
    proc = subprocess.Popen(
        [sys.executable, "-m", "swarmory.cli", "mcp", *extra_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert proc.stdin is not None and proc.stdout is not None
    req_id = 0

    def rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal req_id
        req_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line, f"MCP closed early: {proc.stderr.read() if proc.stderr else ''}"
        return json.loads(line)

    def call(name: str, arguments: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any]]:
        res = rpc("tools/call", {"name": name, "arguments": arguments or {}})["result"]
        return bool(res.get("isError")), res.get("structuredContent") or json.loads(res["content"][0]["text"])

    try:
        yield rpc, call
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=15) == 0, proc.stderr.read() if proc.stderr else ""


def test_live_stdio_operator_mcp_all_five_tools(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    with _mcp_stdio() as (rpc, call):
        tools = rpc("tools/list")["result"]["tools"]
        assert {t["name"] for t in tools} == {
            "swarmory_run", "swarmory_inspect", "swarmory_steer", "swarmory_agent", "swarmory_stop",
        }

        # 1. Default `swarmory_run(agents=...)` stops automatically when idle.
        err, auto_run = call("swarmory_run", {
            "agents": "mock:mock=1",
            "kit": "chat",
            "goal": "Finish quickly.",
            "seconds": 30,
            "out": str(tmp_path / "auto"),
            "wait_ready_seconds": 10.0,
        })
        assert not err and auto_run["ready"]
        # Wait until the idle grace period expires and the run ends automatically.
        import time
        deadline = time.monotonic() + 15.0
        idle_res: dict[str, Any] = {}
        while time.monotonic() < deadline:
            err, idle_res = call("swarmory_inspect", {
                "run": auto_run["run_dir"], "wait_idle": True, "timeout_seconds": 5.0,
            })
            assert not err
            if idle_res["state"] == "ended":
                break
            time.sleep(0.25)
        assert idle_res["state"] == "ended" and idle_res["end_reason"] == "idle"

        # 2. Persistent interactive run exercising inspect/diff/agent(add,restart,remove)/steer/stop.
        err, live_run = call("swarmory_run", {
            "path": str(seed),
            "agents": "mock:mock=1",
            "plugins": ["task-board", "git"],
            "goal": "Coordinate.",
            "stop_when_idle": False,
            "seconds": 45,
            "out": str(tmp_path / "live"),
            "wait_ready_seconds": 10.0,
        })
        assert not err and live_run["ready"]
        rdir = live_run["run_dir"]

        err, w1 = call("swarmory_inspect", {"run": rdir, "wait_idle": True, "timeout_seconds": 15.0})
        assert not err and w1["state"] == "idle"

        err, summary = call("swarmory_inspect", {"run": rdir, "what": "summary"})
        assert not err and summary["run_id"] == live_run["run_id"] and summary["has_git"] is True

        err, diff = call("swarmory_inspect", {"run": rdir, "what": "diff", "stat": True})
        assert not err and diff["has_git"] is True

        err, added = call("swarmory_agent", {
            "run": rdir, "action": "add", "name": "wren", "harness": "mock", "model": "mock", "key": "add-wren",
        })
        assert not err and added["kind"] == "op.add"

        err, steered = call("swarmory_steer", {
            "run": rdir, "to": "wren", "text": "Check status.", "key": "steer-wren",
        })
        assert not err and steered["kind"] == "op.steer"

        err, restarted = call("swarmory_agent", {
            "run": rdir, "action": "restart", "name": "wren", "fresh_session": True, "key": "rst-wren",
        })
        assert not err and restarted["kind"] == "op.restart"

        err, removed = call("swarmory_agent", {
            "run": rdir, "action": "remove", "name": "wren", "key": "rm-wren",
        })
        assert not err and removed["kind"] == "op.remove"

        err, stopped = call("swarmory_stop", {"run": rdir, "reason": "done", "key": "stop-1"})
        assert not err and stopped["kind"] == "op.stop"

        err, ended = call("swarmory_inspect", {"run": rdir, "wait_idle": True, "timeout_seconds": 10.0})
        assert not err and ended["state"] == "ended" and ended["end_reason"] == "done"


def test_pluggable_custom_harness_and_json_schema_ext_e2e(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()

    # Custom JSON-Schema extension with array-of-objects field.
    (proj / "notes_ext.py").write_text(
        "from swarmory.core import BaseExtension\n"
        "class NotesExtension(BaseExtension):\n"
        "    name = 'notes'\n"
        "    actions = {\n"
        "        'add': {\n"
        "            'type': 'object',\n"
        "            'description': 'Record structured benchmark entries.',\n"
        "            'required': ['title', 'entries'],\n"
        "            'properties': {\n"
        "                'title': {'type': 'string', 'maxLength': 120},\n"
        "                'entries': {\n"
        "                    'type': 'array',\n"
        "                    'items': {\n"
        "                        'type': 'object',\n"
        "                        'required': ['k', 'v'],\n"
        "                        'properties': {'k': {'type': 'string'}, 'v': {'type': 'integer'}},\n"
        "                    },\n"
        "                },\n"
        "            },\n"
        "        }\n"
        "    }\n"
        "    def __init__(self):\n"
        "        self.items = []\n"
        "    def apply_event(self, ev):\n"
        "        if ev.kind == 'a.notes.add':\n"
        "            self.items.append({'by': ev.by, **ev.body})\n"
        "    def read_state(self, params, view):\n"
        "        return {'count': len(self.items), 'items': list(self.items)}\n",
        encoding="utf-8",
    )

    # Worker driver executed by the pluggable custom harness.
    worker_driver = proj / "tiny_driver.py"
    worker_driver.write_text(
        "import json, subprocess, sys\n"
        "proc = subprocess.Popen([sys.executable, '-m', 'swarmory.cli', 'mcp', '--agent'],\n"
        "    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)\n"
        "def rpc(i, m, p=None):\n"
        "    req = {'jsonrpc': '2.0', 'id': i, 'method': m}\n"
        "    if p is not None: req['params'] = p\n"
        "    proc.stdin.write(json.dumps(req) + '\\n'); proc.stdin.flush()\n"
        "    return json.loads(proc.stdout.readline())\n"
        "tools = {t['name'] for t in rpc(1, 'tools/list')['result']['tools']}\n"
        "assert tools == {'send_message', 'read_messages', 'notes_add', 'read_notes'}, tools\n"
        "res = rpc(2, 'tools/call', {'name': 'notes_add', 'arguments': {\n"
        "    'title': 'ablation-1', 'entries': [{'k': 'pass', 'v': 1}, {'k': 'tokens', 'v': 42}],\n"
        "}})['result']\n"
        "assert not res.get('isError'), res\n"
        "rd = rpc(3, 'tools/call', {'name': 'read_notes', 'arguments': {}})['result']['structuredContent']\n"
        "assert rd['count'] == 1 and rd['items'][0]['entries'][1] == {'k': 'tokens', 'v': 42}\n"
        "proc.stdin.close(); assert proc.wait(timeout=10) == 0\n"
        "print(json.dumps({'type': 'text', 'text': 'recorded'}))\n",
        encoding="utf-8",
    )

    # Pluggable BaseHarness loaded via `./tiny_harness.py:TinyHarness`.
    (proj / "tiny_harness.py").write_text(
        "import sys\n"
        "from swarmory.harnesses.base import BaseHarness\n"
        "class TinyHarness(BaseHarness):\n"
        "    name = 'tiny'\n"
        "    def cmd(self, prompt, *, resume=False, model=None, args=None):\n"
        f"        return [sys.executable, {str(worker_driver)!r}]\n"
        "    def _parse_event(self, raw, out, state):\n"
        "        if raw.get('type') == 'text':\n"
        "            out.append({'kind': 'msg', 'text': raw['text']})\n",
        encoding="utf-8",
    )

    harness_spec = f"{proj / 'tiny_harness.py'}:TinyHarness"
    assert get_harness(harness_spec).name == "tiny"

    # Use a relative harness path in swarmory.toml to verify config-relative resolution end-to-end.
    (proj / "swarmory.toml").write_text(
        'stop_when_idle = true\n'
        'idle_grace_seconds = 0.2\n'
        'plugins = ["./notes_ext.py:NotesExtension"]\n'
        '[[agent]]\n'
        'name = "ada"\n'
        'harness = "./tiny_harness.py:TinyHarness"\n'
        'model = "tiny-v1"\n',
        encoding="utf-8",
    )

    out_dir = tmp_path / "runs"
    rc = asyncio.run(run_swarm(RunOptions(
        path=str(proj),
        config=str(proj / "swarmory.toml"),
        goal="Record notes via native MCP.",
        seconds=30,
        out=str(out_dir),
    )))
    assert rc == 0
    run_dir, = out_dir.glob("run-*")
    ins = inspect_run(run_dir, trust_extensions=True)
    assert ins["ended"] is True and ins["end_reason"] == "idle"
    folded = fold_run_state(run_dir, trust_extensions=True)
    assert folded["sections"]["notes"]["items"][0]["entries"] == [{"k": "pass", "v": 1}, {"k": "tokens", "v": 42}]

    # Verify CLI array-of-objects coercion fixes (both JSON array and single JSON object) + bool rejection.
    schema = {
        "notes.add": {
            "type": "object",
            "required": ["title", "entries"],
            "properties": {
                "title": {"type": "string"},
                "count": {"type": "integer"},
                "entries": {"type": "array", "items": {"type": "object", "properties": {"k": {"type": "string"}, "v": {"type": "integer"}}}},
            },
        }
    }
    parsed = _parse_act_body("notes.add", None, None, ["--title", "cli-test", "--entries", '[{"k":"x","v":7}]'], schemas=schema)
    assert parsed == {"title": "cli-test", "entries": [{"k": "x", "v": 7}]}
    parsed_single = _parse_act_body("notes.add", None, None, ["--title", "cli-one", "--entries", '{"k":"y","v":9}'], schemas=schema)
    assert parsed_single == {"title": "cli-one", "entries": [{"k": "y", "v": 9}]}
    from swarmory.cli import _coerce_cli_val
    with pytest.raises(ValueError, match="bool"):
        _coerce_cli_val(True, {"type": "integer"})


def test_review_edge_cases_specs_jsonl_and_container_manifest(tmp_path: Path) -> None:
    from swarmory.config import parse_agents_spec
    from swarmory.mcp import SwarmoryMCPServer
    from swarmory.reader import read_terminal_state
    from swarmory.sandboxes.harbor import PACKAGE_DIR, _CONTAINER_PKG_FILES

    # Custom path.py:Class:model parsing preserves built-in models with colons too.
    parsed = parse_agents_spec("./my_harness.py:MyHarness:tiny-v1=2,codex:ollama:llama3")
    assert [(a["harness"], a["model"]) for a in parsed["agent"]] == [
        ("./my_harness.py:MyHarness", "tiny-v1"),
        ("./my_harness.py:MyHarness", "tiny-v1"),
        ("codex", "ollama:llama3"),
    ]

    # Every file in _CONTAINER_PKG_FILES exists and includes registry.py for custom harnesses.
    assert "registry.py" in _CONTAINER_PKG_FILES
    for rel in _CONTAINER_PKG_FILES:
        assert (PACKAGE_DIR / rel).is_file(), rel

    # read_terminal_state handles JSONL-only archives.
    jdir = tmp_path / "jsonl_archive"
    jdir.mkdir()
    (jdir / "events.jsonl").write_text(
        '{"seq":1,"kind":"sys.boot","body":{}}\n'
        '{"seq":2,"kind":"sys.end","body":{"reason":"idle"}}\n',
        encoding="utf-8",
    )
    assert read_terminal_state(jdir) == {"ended": True, "end_reason": "idle", "last_seq": 2}

    # swarmory_inspect rejects conflicting wait_idle + what and missing run dir for summary.
    srv = SwarmoryMCPServer()
    try:
        with pytest.raises(ValueError, match="wait_idle"):
            srv.call_tool("swarmory_inspect", {"run": str(jdir), "wait_idle": True, "what": "diff"})
        with pytest.raises(FileNotFoundError):
            srv.call_tool("swarmory_inspect", {"run": str(tmp_path / "missing"), "what": "summary"})
    finally:
        srv.shutdown()


def test_channel_native_tools_and_example_extensions(tmp_path: Path) -> None:
    from test_harnesses import _LiveServer

    # With channels=True, worker MCP exposes native channel tools cleanly.
    cfg = {"agents": [{"name": "ada"}, {"name": "bea"}]}
    sec = {k: f"s-{k}" for k in ("secret", "proxy", "op", "view")}
    with _LiveServer(Runtime(tmp_path / "ch", cfg, sec, [MessageBoard(allow_dms=True, channels=True)])) as live:
        env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": live.rt.agent_token("ada"),
               "SWARMORY_AGENT": "ada", "SWARMORY_DIR": str(tmp_path / "ada")}
        with _mcp_stdio("--agent", env=env) as (rpc, call):
            names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
            assert names == {
                "send_message", "read_messages", "create_channel", "invite_channel", "join_channel", "leave_channel",
            }
            err, created = call("create_channel", {"name": "design", "about": "Architecture"})
            assert not err and created["kind"] == "a.message-board.create"

    # Example extensions (`board.py`, `review.py`) load cleanly via path specs.
    design = load_design({
        "plugins": [
            "git",
            f"{REPO_ROOT / 'examples' / 'extensions' / 'board.py'}:BoardExtension",
            f"{REPO_ROOT / 'examples' / 'extensions' / 'review.py'}:ReviewExtension",
        ],
        "agent": [{"name": "ada", "harness": "mock", "model": "mock"}],
    }, kits_dir=KITS_DIR)
    exts, _ = load_extensions(design["extension"])
    assert {"message-board", "git", "board", "review"} <= {e.name for e in exts}

    # Harbor SwarmoryAgent supports both single-agent (count=1) and swarm rosters cleanly.
    solo = SwarmoryAgent(logs_dir=tmp_path / "h1", model_name="mock/mock", count=1, harness="mock")
    swarm = SwarmoryAgent(logs_dir=tmp_path / "h2", agents="mock:mock=3", plugins="task-board,git")
    solo_design = load_design(solo._build_design_dict(workdir="/app"), kits_dir=KITS_DIR)
    swarm_design = load_design(swarm._build_design_dict(workdir="/app"), kits_dir=KITS_DIR)
    assert len(solo_design["agents"]) == 1
    assert len(swarm_design["agents"]) == 3
    assert {"message-board", "task-board", "git"} <= {e["use"] for e in swarm_design["extension"]}

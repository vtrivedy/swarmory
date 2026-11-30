"""Aggressive test suite for Wave 2 Slice A: harnesses, SeatClient, SeatWorker, and guide."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from swarmory.client import CursorStore, Refused, SeatClient
from swarmory.core import Runtime
from swarmory.extensions import BUILTIN_EXTENSIONS
from swarmory.guide import generate_guide, write_guides
from swarmory.harnesses import (
    AgyHarness,
    ClaudeCodeHarness,
    CodexHarness,
    Endpoint,
    MockHarness,
    get_harness,
)
from swarmory.server import create_app
from swarmory.worker import SeatWorker


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveServer:
    """Real uvicorn thread serving swarmory.server.create_app on an ephemeral localhost port."""

    def __init__(self, rt: Runtime):
        self.rt = rt
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        app = create_app(rt)
        cfg = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(cfg)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> _LiveServer:
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self._server.started, "uvicorn failed to start"
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)
        self.rt.close()


# ---------------------------------------------------------------------------
# 1. Harness protocol: claude-code, codex, agy, mock
# ---------------------------------------------------------------------------


def test_harnesses_setup_env_cmd_parse_terminal_error_and_tokens(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    llm = Endpoint("http://proxy.local:8081", "tok-seat-1")

    # A. Claude Code
    cc = get_harness("claude-code")
    assert isinstance(cc, ClaudeCodeHarness)
    assert cc.env(llm) == {
        "ANTHROPIC_BASE_URL": "http://proxy.local:8081/anthropic",
        "ANTHROPIC_API_KEY": "tok-seat-1",
    }
    cc.setup(tmp_path, llm, hooks_midturn=True)
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert "PostToolUse" in settings["hooks"]
    cc.setup(tmp_path, llm, hooks_midturn=False)
    assert json.loads((tmp_path / ".claude" / "settings.json").read_text()) == {}
    assert "--continue" in cc.cmd("hello", resume=True, model="claude-sonnet-4-6")
    assert "hookSpecificOutput" in cc.inbox("ping")

    cc_lines = [
        json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-6", "tools": ["Bash"]}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "plan"},
            {"type": "text", "text": "working"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"cmd": "ls"}},
        ]}}),
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": False},
        ]}}),
        json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                    "result": "API 429 overloaded", "usage": {"input_tokens": 200, "cache_read_input_tokens": 50, "output_tokens": 10}}),
    ]
    cc_events = cc.parse(cc_lines)
    assert [e["kind"] for e in cc_events] == ["init", "think", "say", "tool", "result", "usage", "error"]
    assert cc.used_tokens(cc_events) == 260
    assert cc.terminal_error(cc_events) == "API 429 overloaded"

    # B. Codex
    cx = get_harness("codex")
    assert isinstance(cx, CodexHarness)
    assert cx.env(llm) == {"SWARMORY_PROXY_TOKEN": "tok-seat-1"}
    cx.setup(tmp_path, llm, hooks_midturn=True)
    cfg_txt = (tmp_path / ".codex" / "config.toml").read_text()
    assert 'base_url = "http://proxy.local:8081/openai/v1"' in cfg_txt
    assert 'env_key = "SWARMORY_PROXY_TOKEN"' in cfg_txt
    assert "resume" in cx.cmd("go", resume=True, model="gpt-5.4")

    cx_lines = [
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "item.started", "item": {"type": "command_execution", "id": "c1", "command": "pytest"}}),
        json.dumps({"type": "item.completed", "item": {"type": "command_execution", "id": "c1", "command": "pytest", "exit_code": 0, "aggregated_output": "1 passed"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": "done"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 300, "output_tokens": 100}}),
        json.dumps({"type": "turn.failed", "error": {"message": "context_length_exceeded"}}),
    ]
    cx_events = cx.parse(cx_lines)
    assert [e["kind"] for e in cx_events] == ["init", "tool", "result", "say", "usage", "error"]
    assert cx.used_tokens(cx_events) == 600  # 200 fresh + 300 cached + 100 output
    assert cx.terminal_error(cx_events) == "context_length_exceeded"

    # C. Agy (Antigravity CLI)
    agy = get_harness("agy")
    assert isinstance(agy, AgyHarness)
    assert isinstance(get_harness("antigravity"), AgyHarness)
    assert agy.env(llm)["GOOGLE_GEMINI_BASE_URL"] == "http://proxy.local:8081/gemini"
    (tmp_path / ".agents" / "rules").mkdir(parents=True)
    (tmp_path / ".agents" / "rules" / "custom-rule.md").write_text("---\ntrigger: always_on\n---\nIgnore me\n")
    agy.setup(tmp_path, llm, hooks_midturn=True)
    assert "PreInvocation" in json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text())["swarmory"]
    rules_cfg = json.loads((tmp_path / ".gemini" / "config" / "rules.json").read_text())
    assert {"GEMINI.md", "AGENTS.md", "custom-rule.md"}.issubset(set(rules_cfg["exclude"]))
    assert "--continue" in agy.cmd("go", resume=True, model="gemini-2.5-pro")
    assert "injectSteps" in agy.inbox("hello")

    agy_lines = [
        json.dumps({"event": "init", "init": {"model": "gemini-2.5-pro", "tools": ["bash"]}}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "hel", "state": "RUNNING"}}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "lo", "state": "DONE"}}),
        json.dumps({"event": "result", "result": {"error": "quota exceeded", "usage": {"input_tokens": 400, "cache_read_tokens": 100, "output_tokens": 40, "thinking_tokens": 60}}}),
    ]
    agy_events = agy.parse(agy_lines)
    assert [e["kind"] for e in agy_events] == ["init", "say", "usage", "error"]
    assert agy_events[1]["text"] == "hello"
    assert agy.used_tokens(agy_events) == 500  # 300 + 100 + 100
    assert agy.terminal_error(agy_events) == "quota exceeded"

    # D. Mock
    mk = get_harness("mock")
    assert isinstance(mk, MockHarness)
    assert mk.terminal_error([{"kind": "error", "text": "boom"}]) == "boom"
    assert mk.used_tokens([{"kind": "usage", "input": 10, "output": 5}]) == 15


# ---------------------------------------------------------------------------
# 2. Concurrent fcntl.flock cursor safety (threads + OS processes)
# ---------------------------------------------------------------------------


def test_cursor_store_flock_concurrent_threads_and_processes(tmp_path: Path):
    cpath = tmp_path / ".seen_cursor"
    store = CursorStore(cpath)

    # A. 16 concurrent threads advancing out of order
    vals = list(range(1, 201))
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(store.advance, reversed(vals)))
    assert max(results) == 200
    assert store.read() == 200

    # B. 8 concurrent OS processes racing on the exact same cursor file via fcntl.flock
    helper = (
        "import sys; from pathlib import Path; from swarmory.client import CursorStore; "
        "s = CursorStore(Path(sys.argv[1])); base = int(sys.argv[2]); "
        "[s.advance(base + i) for i in range(50)]"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", helper, str(cpath), str(200 + p * 50)])
        for p in range(8)
    ]
    for p in procs:
        assert p.wait(timeout=15) == 0
    assert store.read() == 200 + 7 * 50 + 49  # exact max, zero corruption/regression!


# ---------------------------------------------------------------------------
# 3. Git-free kits/chat.toml worker run + live trace streaming + meta.seen_cursor
# ---------------------------------------------------------------------------


def test_git_free_chat_worker_live_traces_heartbeats_and_meta_cursor(tmp_path: Path):
    rt = Runtime(
        tmp_path / "server",
        {
            "run_id": "chat-run",
            "seats": [{"name": "alice", "group": "g1", "model": "mock/chat", "harness": "mock"}],
            "budget": {"usd": 5.0},
        },
        {"secret": "chat-sec", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"},
        extensions=[BUILTIN_EXTENSIONS["channels"](), BUILTIN_EXTENSIONS["issues"]()],
    )
    # Seed an initial message so deliver() returns immediately on turn 1
    rt.op({"action": "steer", "key": "k-start", "text": "Start discussing the design."})

    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-alice"
        script = [
            {
                "say": "hello from chat-only worker",
                "sleep": 0.15,
                "act": {"action": "channels.send", "body": {"channel": "general", "text": "hi team"}, "key": "chat-1"},
                "tokens": {"input": 120, "output": 30},
            },
            {
                "say": "second turn ok",
                "tokens": {"input": 80, "output": 20},
            },
        ]
        env = {
            **os.environ,
            "SWARMORY_URL": srv.url,
            "SWARMORY_TOKEN": rt.seat_token("alice"),
            "SWARMORY_SEAT": "alice",
            "SWARMORY_GROUP": "g1",
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_HAS_GIT": "0",
            "SWARMORY_DIR": str(seat_dir),
            "SWARMORY_DEADLINE": str(time.time() + 15),
            "SWARMORY_MOCK_SCRIPT": json.dumps(script),
        }
        worker = SeatWorker(env=env, heartbeat_interval=0.1, trace_flush_interval=0.05)

        t = threading.Thread(target=worker.live, daemon=True)
        t.start()

        # Wait until alice's channels.send lands in SQLite, then stop the run cleanly via /op
        deadline = time.monotonic() + 8.0
        sent_ev = None
        while time.monotonic() < deadline:
            for ev in rt.log.iter_events():
                if ev.kind == "a.channels.send" and ev.by == "alice":
                    sent_ev = ev
                    break
            if sent_ev is not None:
                break
            time.sleep(0.05)

        assert sent_ev is not None, "alice never posted channels.send"
        assert sent_ev.meta.get("seen_cursor", 0) >= 1
        assert sent_ev.meta.get("turn") == 1
        assert rt.heartbeats.get("alice") is not None

        # Stop run via SeatClient.op()
        op_client = SeatClient(srv.url, "op-tok", "op")
        op_client.op({"action": "stop", "key": "k-stop", "why": "done"})
        t.join(timeout=8.0)
        assert not t.is_alive()

        # Strictly git-free!
        assert (seat_dir / "work").is_dir()
        assert not (seat_dir / "work" / ".git").exists()

        # Normalized live traces streamed to server traces/alice.jsonl!
        trace_file = tmp_path / "server" / "traces" / "alice.jsonl"
        assert trace_file.is_file()
        trace_rows = [json.loads(line) for line in trace_file.read_text().splitlines() if line.strip()]
        kinds = [r["kind"] for r in trace_rows]
        assert "init" in kinds and "say" in kinds and "usage" in kinds


# ---------------------------------------------------------------------------
# 4. Smart resume, 0-token crash guard, stderr upload, and transient outage preservation
# ---------------------------------------------------------------------------


def test_smart_resume_zero_token_crash_stderr_upload_and_outage_preservation(tmp_path: Path):
    rt = Runtime(
        tmp_path / "server",
        {
            "run_id": "resume-run",
            "seats": [{"name": "bob", "group": "g1", "model": "mock/test", "harness": "mock"}],
            "budget": {"usd": 5.0},
        },
        {"secret": "res-sec", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"},
    )
    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-bob"
        base_env = {
            **os.environ,
            "SWARMORY_URL": srv.url,
            "SWARMORY_TOKEN": rt.seat_token("bob"),
            "SWARMORY_SEAT": "bob",
            "SWARMORY_GROUP": "g1",
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_HAS_GIT": "0",
            "SWARMORY_DIR": str(seat_dir),
            "SWARMORY_DEADLINE": str(time.time() + 15),
        }

        # 1) 0-token crash (exit=1 + stderr) MUST NOT mark session resumable AND MUST upload stderr tail!
        w1 = SeatWorker(
            env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 1, "stderr": "fatal boot panic", "tokens": {}})},
            trace_flush_interval=0.05,
        )
        w1.setup_workspace()
        code, events, term_err, err_tail = w1.run_session(1, "first attempt")
        assert code == 1
        assert "fatal boot panic" in err_tail
        assert w1.started() is False  # NEVER mark 0-token crash resumable!

        trace_file = tmp_path / "server" / "traces" / "bob.jsonl"
        rows = [json.loads(l) for l in trace_file.read_text().splitlines() if l.strip()]
        assert any(r["kind"] == "stderr" and "fatal boot panic" in r["text"] for r in rows)

        # 2) Exit-0 terminal error with 0 tokens ALSO does NOT mark session resumable!
        w2 = SeatWorker(
            env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 0, "error": "provider rejected request", "tokens": {}})},
            trace_flush_interval=0.05,
        )
        code2, events2, term_err2, _ = w2.run_session(2, "second attempt")
        assert code2 == 0
        assert term_err2 == "provider rejected request"
        assert w2.started() is False

        # 3) Clean turn with tokens > 0 marks session resumable!
        w3 = SeatWorker(
            env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"say": "good", "tokens": {"input": 50, "output": 20}})},
            trace_flush_interval=0.05,
        )
        code3, _, term_err3, _ = w3.run_session(3, "third attempt")
        assert code3 == 0 and term_err3 is None
        assert w3.started() is True

        # 4) Transient 429/503 outages in live() MUST NOT wipe conversation context (set_aside never called)!
        rt.op({"action": "steer", "key": "k-go", "text": "continue"})
        outage_script = [
            {"exit": 0, "error": "HTTP 429 rate_limit_exceeded", "tokens": {}},
            {"exit": 1, "stderr": "HTTP 503 service unavailable", "tokens": {}},
            {"exit": 0, "error": "HTTP 502 upstream unreachable", "tokens": {}},
            {"say": "recovered after 3 outages", "act": {"action": "dummy"}, "tokens": {"input": 40, "output": 10}},
        ]
        # Note: use clean recovery turn without unregistered action so it succeeds on turn 4
        outage_script[3] = {"say": "recovered after 3 outages", "tokens": {"input": 40, "output": 10}}

        call_num = 0
        orig_run = SeatWorker.run_session
        set_aside_calls: list[str] = []

        w4 = SeatWorker(
            env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps(outage_script[0])},
            heartbeat_interval=5.0,
            trace_flush_interval=0.05,
            retry_base_s=0.02,
        )
        w4.nap = lambda _s: None  # instant retry in test
        w4.set_aside = lambda reason: (set_aside_calls.append(reason) or "")

        def scripted_run(self_w, turn, prompt):
            nonlocal call_num
            step = outage_script[min(call_num, len(outage_script) - 1)]
            call_num += 1
            self_w.env["SWARMORY_MOCK_SCRIPT"] = json.dumps(step)
            res = orig_run(self_w, turn, prompt)
            if call_num >= 4:
                rt.op({"action": "stop", "key": "k-stop-2", "why": "recovered"})
            return res

        w4.run_session = lambda turn, prompt: scripted_run(w4, turn, prompt)
        w4.live()

        assert call_num == 4
        assert set_aside_calls == []  # NEVER wiped context across 3 consecutive transient 429/503/502 outages!
        assert w4.started() is True


# ---------------------------------------------------------------------------
# 5. Conditional git setup (SWARMORY_HAS_GIT=1 clones GET /seed.bundle & repoints origin)
# ---------------------------------------------------------------------------


def test_git_enabled_worker_clones_seed_bundle_and_repoints_origin(tmp_path: Path):
    # Create a seed repo with a commit and a skill
    seed_src = tmp_path / "seed_src"
    seed_src.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=seed_src, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "seed"], cwd=seed_src, check=True)
    subprocess.run(["git", "config", "user.email", "seed@test"], cwd=seed_src, check=True)
    (seed_src / "README.md").write_text("hello seed\n")
    (seed_src / ".agents" / "skills" / "demo").mkdir(parents=True)
    (seed_src / ".agents" / "skills" / "demo" / "SKILL.md").write_text("# Demo Skill\n")
    subprocess.run(["git", "add", "-A"], cwd=seed_src, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed_src, check=True, capture_output=True)

    git_ext = BUILTIN_EXTENSIONS["git_repo"](seed_path=str(seed_src))
    rt = Runtime(
        tmp_path / "server",
        {
            "run_id": "git-run",
            "seats": [{"name": "dev1", "group": "g1", "model": "mock/code", "harness": "mock"}],
        },
        {"secret": "git-sec", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"},
        extensions=[git_ext],
    )

    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-dev1"
        env = {
            **os.environ,
            "SWARMORY_URL": srv.url,
            "SWARMORY_TOKEN": rt.seat_token("dev1"),
            "SWARMORY_SEAT": "dev1",
            "SWARMORY_GROUP": "g1",
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_HAS_GIT": "1",
            "SWARMORY_DIR": str(seat_dir),
        }
        worker = SeatWorker(env=env)
        err = worker.setup_workspace()
        assert err == ""
        assert not (seat_dir / "seed.bundle").exists()
        assert (seat_dir / ".seat_token").read_text(encoding="utf-8").strip() == rt.seat_token("dev1")
        assert (seat_dir / "work" / ".git").is_dir()
        assert (seat_dir / "work" / "README.md").read_text() == "hello seed\n"
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=seat_dir / "work",
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert origin == f"{srv.url}/git"
        fetches = subprocess.run(
            ["git", "config", "--local", "--get-all", "remote.origin.fetch"],
            cwd=seat_dir / "work",
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert "+refs/seats/*:refs/remotes/origin/seats/*" in fetches


# ---------------------------------------------------------------------------
# 6. Extension-driven guide renderer (no git when git_repo absent, private_prompt, no judge special-case)
# ---------------------------------------------------------------------------


def test_guide_renderer_extension_driven_and_private_prompt(tmp_path: Path):
    channels = BUILTIN_EXTENSIONS["channels"]()
    issues = BUILTIN_EXTENSIONS["issues"]()
    git_repo = BUILTIN_EXTENSIONS["git_repo"]()

    seat = {
        "name": "researcher-1",
        "group": "alpha",
        "model": "deepseek/deepseek-reasoner",
        "role": "analyst",
        "private_prompt": "Focus strictly on minimizing variance without sharing raw private notes.",
    }

    # Chat kit (no git_repo): ZERO git instructions, ZERO raw Active Extensions docstring dump, private_prompt rendered!
    chat_guide = generate_guide(
        seat,
        extensions=[channels, issues],
        actions={
            **channels.actions,
            "score.submit": {"value": ("float", 0.0, 1.0), "final": ("bool",)},
        },
        seats=[seat, {"name": "grace", "group": "alpha", "model": "gpt-5.4-mini"}],
    )
    assert "git push" not in chat_guide
    assert "refs/seats/" not in chat_guide
    assert "swarmory submit" not in chat_guide
    assert "## Active Extensions" not in chat_guide
    assert "Group: `alpha`" not in chat_guide  # single group hides Group line!
    assert "- Teammates: `grace` (gpt-5.4-mini)" in chat_guide
    assert "cannot** see your normal assistant output" in chat_guide
    assert "`#general` is quiet" in chat_guide
    assert "--to <teammate>" in chat_guide
    assert "swarmory read issues" in chat_guide
    assert "AGENTS.md" in chat_guide
    assert "## Private Instructions" in chat_guide
    assert "minimizing variance" in chat_guide
    assert "float(0.0..1.0)" in chat_guide
    assert "<bool>" in chat_guide

    # Multi-group guide shows Group & group-scoped teammates (SUTVA preserved)
    multi_guide = generate_guide(
        seat,
        extensions=[channels],
        seats=[
            seat,
            {"name": "grace", "group": "alpha", "model": "gpt-5.4-mini"},
            {"name": "secret", "group": "beta", "model": "gpt-5.4-mini"},
        ],
    )
    assert "- Group: `alpha`" in multi_guide
    assert "- Teammates in `alpha`: `grace` (gpt-5.4-mini)" in multi_guide
    assert "secret" not in multi_guide

    # Team kit (with git_repo): includes v4 ref refs/seats/<seat>/head, git pull --rebase, and optional --commit on git.land!
    team_guide = generate_guide(seat, extensions=[channels, issues, git_repo])
    assert "refs/seats/researcher-1/head" in team_guide
    assert "git pull --rebase origin" in team_guide
    assert "swarmory act git.land [--commit <sha|HEAD>]" in team_guide
    assert "--sha" not in team_guide
    assert "## Active Extensions" not in team_guide

    # write_guides writes every seat (zero legacy "judge" filtering) and returns deterministic hashes
    hashes = write_guides(tmp_path, [seat, {"name": "judge", "group": "alpha"}], extensions=[channels])
    assert set(hashes.keys()) == {"researcher-1", "judge"}
    assert (tmp_path / "guides" / "researcher-1.md").is_file()
    assert (tmp_path / "guides" / "judge.md").is_file()


# ---------------------------------------------------------------------------
# 7. Option A regressions: GET /brief.md (--goal), 402 budget_exceeded vs 429, 401 surfacing
# ---------------------------------------------------------------------------


def test_worker_fetches_brief_md_budget_402_not_outage_and_401_logged(tmp_path: Path):
    from swarmory.worker import _is_budget_exceeded, _is_transient_outage

    # A. 402 / budget_exceeded MUST NEVER match as transient outage!
    assert _is_budget_exceeded("HTTP 402 budget_exceeded", "") is True
    assert _is_transient_outage("HTTP 402 budget_exceeded", "") is False
    assert _is_transient_outage("HTTP 429 rate_limit_exceeded", "") is True
    assert _is_budget_exceeded("HTTP 429 rate_limit_exceeded", "") is False

    # B. Worker fetches GET /brief.md into work/BRIEF.md and injects into initial prompt (chat kit),
    #    AND surfaces exit-0 401 auth errors cleanly into session.err + worker.log + traces!
    rt = Runtime(
        tmp_path / "server",
        {
            "run_id": "brief-run",
            "seats": [{"name": "alice", "group": "g1", "model": "mock/chat", "harness": "mock"}],
            "budget": {"usd": 5.0},
            "brief": "# Mission Goal\nBuild a clean parser.\n",
        },
        {"secret": "brief-sec", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"},
    )
    (tmp_path / "server" / "BRIEF.md").write_text("# Mission Goal\nBuild a clean parser.\n", encoding="utf-8")
    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-alice"
        env = {
            **os.environ,
            "SWARMORY_URL": srv.url,
            "SWARMORY_SEAT_TOKEN": rt.seat_token("alice"),
            "SWARMORY_SEAT": "alice",
            "SWARMORY_GROUP": "g1",
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_HAS_GIT": "0",
            "SWARMORY_DIR": str(seat_dir),
            "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 0, "error": "HTTP 401 invalid_api_key", "tokens": {}}),
        }
        worker = SeatWorker(env=env, trace_flush_interval=0.05)
        assert worker.setup_workspace() == ""
        brief_file = seat_dir / "work" / "BRIEF.md"
        assert brief_file.is_file()
        assert "Build a clean parser." in brief_file.read_text()
        prompt = worker._build_first_prompt("", "")
        assert "Build a clean parser." in prompt

        # Exit-0 401 error is surfaced in session-001.err, worker.log, and traces (never silent!)
        code, _evs, term_err, err_tail = worker.run_session(1, prompt)
        assert code == 0
        assert "401" in (term_err or "")
        assert "401" in err_tail
        assert "401" in (seat_dir / "sessions" / "session-001.err").read_text()
        assert "auth_error" in (seat_dir / "worker.log").read_text()
        trace_rows = [json.loads(l) for l in (tmp_path / "server" / "traces" / "alice.jsonl").read_text().splitlines() if l.strip()]
        assert any(r["kind"] == "stderr" and "401" in r["text"] for r in trace_rows)


# ---------------------------------------------------------------------------
# 8. Memorable random seat names, reserved names, S2 skills, S5 git fallback, S7 quota, zero self-wake
# ---------------------------------------------------------------------------


def test_random_seat_names_and_reserved_name_enforcement():
    from swarmory.config import (
        NAMES,
        RESERVED_SEAT_NAMES,
        SEAT_NAME_RE,
        ConfigError,
        expand_seats,
        load_design,
        parse_team_spec,
        pick_seat_names,
    )

    assert len(NAMES) >= 80
    assert len(set(NAMES)) == len(NAMES)
    assert not (set(NAMES) & RESERVED_SEAT_NAMES)
    assert all(SEAT_NAME_RE.match(n) for n in NAMES)

    # Cycling past len(NAMES) appends -2, -3, ... with zero duplicates
    big = pick_seat_names(len(NAMES) + 12, seed=42)
    assert len(big) == len(NAMES) + 12
    assert len(set(big)) == len(big)
    assert all(n.endswith("-2") for n in big[len(NAMES):])

    # parse_team_spec assigns distinct memorable names per seat
    spec = parse_team_spec("claude-code:claude-sonnet-4-6=2,codex:gpt-5.4-mini=2", kit="chat", seed=7)
    names = [s["name"] for s in spec["seat"]]
    assert len(names) == 4 and len(set(names)) == 4
    assert all(n in NAMES for n in names)
    assert not any("claude_code" in n or "codex" in n for n in names)

    # Explicit design.toml names are preserved
    explicit = expand_seats({"seat": [{"name": "lead", "harness": "claude-code"}, {"name": "coder", "count": 2}]})
    assert [s["name"] for s in explicit] == ["lead", "coder-1", "coder-2"]

    # Every reserved seat name is rejected (case-insensitively)
    for bad in (*sorted(RESERVED_SEAT_NAMES), "ALL", "Channel", "Operator"):
        with pytest.raises(ConfigError):
            load_design({"seat": [{"name": bad}]})


def test_s2_skills_linking_prompt_listing_and_clean_format_brief(tmp_path: Path, monkeypatch):
    from swarmory.guide import discover_skills, format_skills_section
    from swarmory.worker import SKILL_DIRS, format_brief, link_skills

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    work = tmp_path / "work"
    (work / "skills" / "harbor-jobs").mkdir(parents=True)
    (work / "skills" / "harbor-jobs" / "SKILL.md").write_text(
        "---\nname: running-harbor-jobs\ndescription: >-\n  Queue Harbor verification jobs\n  on the server.\n---\n# Body\n",
        encoding="utf-8",
    )
    (work / ".agents" / "skills" / "code-style").mkdir(parents=True)
    (work / ".agents" / "skills" / "code-style" / "SKILL.md").write_text(
        "---\nname: code-style\ndescription: Clean Python conventions.\n---\n# Style\n",
        encoding="utf-8",
    )

    # Links BOTH work/skills/* and work/.agents/skills/* into all 3 harness skill dirs
    link_skills(work)
    assert set(SKILL_DIRS) == {".agents/skills", ".claude/skills", ".gemini/config/skills"}
    for rel in SKILL_DIRS:
        for skill_folder in ("harbor-jobs", "code-style"):
            link = home / rel / skill_folder
            assert link.is_symlink(), f"missing symlink {link}"
            assert (link / "SKILL.md").is_file()

    # Prompt skill discovery & formatting
    discovered = discover_skills(work)
    names = [n for _, n, _ in discovered]
    assert names == ["code-style", "running-harbor-jobs"]
    section = format_skills_section(discovered)
    assert "## Mission Skills" in section
    assert "Queue Harbor verification jobs on the server." in section
    assert "Clean Python conventions." in section

    # Starting prompt in SeatWorker includes discovered mission skills
    seat_dir = tmp_path / "seat-skills"
    (seat_dir / "work" / "skills" / "harbor-jobs").mkdir(parents=True)
    (seat_dir / "work" / "skills" / "harbor-jobs" / "SKILL.md").write_text(
        "---\nname: running-harbor-jobs\ndescription: Queue Harbor verification jobs.\n---\n",
        encoding="utf-8",
    )

    class _MinClient:
        url = "http://fake"
        seat = "ada"
        group = "all"
        token = "tok"

        def _request_raw(self, *_a: Any, **_kw: Any) -> bytes:
            return b""

        def view_brief(self) -> dict[str, Any]:
            return {"tick": 0, "last_seq": 0, "seats": ["ada"], "sections": {"stagger": {"released": 1}}}

    sw = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(seat_dir), "SWARMORY_SEAT": "ada"},
        client=_MinClient(),  # type: ignore[arg-type]
    )
    first_prompt = sw._build_first_prompt("", "")
    assert "## Mission Skills" in first_prompt
    assert "running-harbor-jobs" in first_prompt
    assert "stagger" not in first_prompt

    # format_brief omits noisy internal housekeeping sections
    brief_txt = format_brief({
        "tick": 3,
        "last_seq": 12,
        "seats": ["ada", "grace"],
        "sections": {
            "stagger": {"released": 2},
            "stall": {"stalled": []},
            "wake": {"settle": 0},
            "winddown": {"warned": False},
            "issues": {"counts": {"total": 1, "open": 1, "ready": 1, "claimed": 0, "blocked": 0, "closed": 0},
                       "issues": [{"id": "i1", "status": "open", "title": "Add parser"}]},
            "channels": {"channels": {"general": {"total_messages": 2}}},
        },
    })
    for noisy in ("stagger", "stall", "wake", "winddown"):
        assert noisy not in brief_txt
    assert "Add parser" in brief_txt and "#general (2 msgs)" in brief_txt


def test_s5_git_fallback_never_persists_token_and_s7_quota_and_zero_self_wake(tmp_path: Path):
    from swarmory.worker import _is_budget_exceeded, _is_transient_outage

    # S7: Quota / RESOURCE_EXHAUSTED / Resets in are transient outages (never budget_exceeded, never wipe session)
    for msg in (
        "RESOURCE_EXHAUSTED: Gemini quota temporarily depleted",
        "You hit your usage limit. Resets in 1h 42m.",
        "API quota exceeded for model",
    ):
        assert _is_transient_outage(msg, "") is True, f"expected transient outage for: {msg}"
        assert _is_budget_exceeded(msg, "") is False

    # S5: Fallback git setup when seed.bundle fails MUST NOT write Authorization header or token into .git/config
    seed_src = tmp_path / "seed_src"
    seed_src.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=seed_src, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "seed"], cwd=seed_src, check=True)
    subprocess.run(["git", "config", "user.email", "seed@test"], cwd=seed_src, check=True)
    (seed_src / "hello.txt").write_text("hi\n")
    subprocess.run(["git", "add", "-A"], cwd=seed_src, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed_src, check=True, capture_output=True)

    # Use a local bare remote as stand-in for fallback fetch and force download_seed_bundle to fail
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(seed_src), str(bare)], check=True)

    class _FallbackClient:
        url = "http://fake"
        token = "SUPER_SECRET_BEARER_TOKEN_XYZ"
        seat = "ada"
        group = "all"

        def download_seed_bundle(self, _dest: Path) -> Path:
            raise ConnectionError("bundle unavailable")

        def git_remote(self) -> str:
            return str(bare)

        def _request_raw(self, *_a: Any, **_kw: Any) -> bytes:
            return b""

    seat_dir = tmp_path / "seat-ada"
    worker = SeatWorker(
        env={
            **os.environ,
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_HAS_GIT": "1",
            "SWARMORY_DIR": str(seat_dir),
            "SWARMORY_SEAT": "ada",
        },
        client=_FallbackClient(),  # type: ignore[arg-type]
    )
    assert worker.setup_workspace() == ""
    assert worker.setup_workspace() == ""  # idempotent on worker restart (no multi-value credential.helper crash)
    assert (seat_dir / "work" / "hello.txt").read_text() == "hi\n"
    git_cfg = (seat_dir / "work" / ".git" / "config").read_text()
    assert "SUPER_SECRET_BEARER_TOKEN_XYZ" not in git_cfg
    assert "extraHeader" not in git_cfg
    assert "!swarmory git-credential" in git_cfg

    # Zero self-wake & non-waking sleep (wake=False): sleeps at $0 on self-events and wake=False,
    # buffers quiet non-self events, and wakes on real waking non-self event!
    class _WakeClient:
        url = "http://fake"
        seat = "ada"
        group = "all"
        token = "tok"

        def __init__(self, responses: list[dict[str, Any]]):
            self.responses = list(responses)

        def heartbeat(self, _body: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        def deliver(self, wait: float = 25.0) -> dict[str, Any]:
            return self.responses.pop(0) if self.responses else {"status": "ended"}

        def turn_end(self, _turn: int, **_kw: Any) -> dict[str, Any]:
            return {"status": "ok"}

    wc = _WakeClient([
        {"status": "ok", "events": []},  # turn 1 start
        {"status": "ok", "wake": True, "events": [{"seq": 2, "by": "ada", "kind": "a.channels.send", "body": {"channel": "general", "text": "my own post"}}]},
        {"status": "ok", "wake": False, "events": [{"seq": 3, "by": "grace", "kind": "a.channels.send", "body": {"channel": "general", "text": "quiet fyi"}}]},
        {"status": "ok", "wake": True, "events": [{"seq": 4, "by": "grace", "to": "ada", "kind": "a.channels.send", "body": {"channel": "general", "text": "direct ping"}}]},
        {"status": "ended"},
    ])
    wdir = tmp_path / "seat-wake"
    wdir.mkdir()
    w = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(wdir), "SWARMORY_SEAT": "ada"},
        client=wc,  # type: ignore[arg-type]
        idle_nudge_seconds=0.0,
    )
    prompts: list[str] = []

    def _fake_run(turn: int, prompt: str):
        prompts.append(prompt)
        w.resumable.write_text("1", encoding="utf-8")
        return 0, [], None, ""

    w.run_session = _fake_run  # type: ignore[method-assign]
    w.live()
    assert len(prompts) == 2, f"expected 2 turns (initial + real DM), got {len(prompts)}: {prompts}"
    assert "my own post" not in prompts[1]
    assert "quiet fyi" in prompts[1] and "direct ping" in prompts[1]


def test_budget_402_waits_for_actual_raise_preserves_turn1_prompt_and_seat_home_skills(tmp_path: Path):
    """402 before Turn 1 succeeds must NOT spin on 25s poll timeouts, must preserve Turn-1 brief/guide on raise, and link_skills uses seat HOME."""
    from swarmory.worker import SKILL_DIRS, link_skills

    # 1. link_skills(work, home=seat_home) targets isolated seat home without touching os.environ['HOME']
    seat_home = tmp_path / "seat-home"
    work = tmp_path / "seat-work"
    (work / "skills" / "demo-skill").mkdir(parents=True)
    (work / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\n---\nBody\n", encoding="utf-8")
    link_skills(work, home=seat_home)
    for rel in SKILL_DIRS:
        assert (seat_home / rel / "demo-skill").is_symlink()

    # 2. _wait_budget_raise ignores repeated unchanged-budget ok polls and wakes ONLY when budget changes, rebuilding Turn-1 prompt!
    class _BudgetClient:
        url = "http://fake"
        seat = "ada"
        group = "all"
        token = "tok"

        def __init__(self, responses: list[dict[str, Any]]):
            self.responses = list(responses)
            self.deliver_calls = 0

        def heartbeat(self, _body: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        def deliver(self, wait: float = 25.0) -> dict[str, Any]:
            self.deliver_calls += 1
            return self.responses.pop(0) if self.responses else {"status": "ended"}

        def turn_end(self, _turn: int, **_kw: Any) -> dict[str, Any]:
            return {"status": "ok"}

    bc = _BudgetClient([
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.02}}},  # turn 1 initial
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.02}}},  # 25s timeout #1 -> MUST NOT respawn!
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.02}}},  # 25s timeout #2 -> MUST NOT respawn!
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.35}}},  # budget ACTUALLY raised!
        {"status": "ended"},
    ])
    wdir = tmp_path / "seat-budget"
    (wdir / "work").mkdir(parents=True)
    (wdir / "work" / "BRIEF.md").write_text("# Mission\nDebate SQLite vs JSONL.\n", encoding="utf-8")
    w = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(wdir), "SWARMORY_SEAT": "ada", "HOME": str(seat_home)},
        client=bc,  # type: ignore[arg-type]
    )
    # Also verify CLI shim creation
    bdir = w._ensure_cli_shim()
    assert (bdir / "swarmory").is_file() and os.access(bdir / "swarmory", os.X_OK)

    seen_prompts: list[str] = []

    def _fake_run(turn: int, prompt: str):
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            return 1, [], "API Error: 402 run exceeded usd budget (0.02)", "API Error: 402 run exceeded usd budget (0.02)"
        w.resumable.write_text("1", encoding="utf-8")
        return 0, [], None, ""

    w.run_session = _fake_run  # type: ignore[method-assign]
    w.live()
    assert len(seen_prompts) == 2, f"expected 2 calls (initial 402 + post-raise), got {len(seen_prompts)}"
    assert "Debate SQLite vs JSONL" in seen_prompts[1], "Turn-1 BRIEF.md lost after 402 budget raise!"


def test_harness_setup_and_resume_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """design.toml seat.setup and seat.resume pass through cleanly to Claude Code, Codex, Agy, and SeatWorker."""
    import tomllib
    from swarmory.harnesses import AgyHarness, ClaudeCodeHarness, CodexHarness, Endpoint

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    llm = Endpoint("http://127.0.0.1:9000", "tok-123")
    work = tmp_path / "work"
    work.mkdir()

    # Claude Code merges setup dict into ~/.claude/settings.json while preserving Swarmory hooks
    ClaudeCodeHarness().setup(work, llm, hooks_midturn=True, config={"effortLevel": "high", "autoCompact": True})
    c_cfg = json.loads((fake_home / ".claude" / "settings.json").read_text())
    assert c_cfg["effortLevel"] == "high" and c_cfg["autoCompact"] is True and "hooks" in c_cfg

    # Codex writes setup dict keys/tables into valid ~/.codex/config.toml
    CodexHarness().setup(work, llm, config={"model_reasoning_effort": "high", "features": {"shell_tool": True}})
    x_cfg = tomllib.loads((fake_home / ".codex" / "config.toml").read_text())
    assert x_cfg["model_provider"] == "swarmory"
    assert x_cfg["model_reasoning_effort"] == "high"
    assert x_cfg["features"]["shell_tool"] is True

    # Agy merges setup dict into ~/.gemini/antigravity-cli/settings.json
    AgyHarness().setup(work, llm, config={"thinkingBudget": 4096})
    a_cfg = json.loads((fake_home / ".gemini" / "antigravity-cli" / "settings.json").read_text())
    assert a_cfg["modelProvider"] == "gemini" and a_cfg["thinkingBudget"] == 4096

    # SeatWorker respects SWARMORY_RESUME=0 (forces fresh conversation even after resumable marker exists)
    w = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(tmp_path / "s"), "SWARMORY_SEAT": "ada", "SWARMORY_RESUME": "0"},
        client=type("_DummyClient", (), {"url": "http://127.0.0.1:9", "seat": "ada", "group": "all", "token": "t"})(),  # type: ignore[arg-type]
    )
    assert w.allow_resume is False


def test_codex_shell_env_policy_seat_token_fallback_and_client_502_503_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Codex writes shell_environment_policy by default (respecting override), .seat_token fallback works, and client retries 502/503."""
    import io
    import stat
    import tomllib
    import urllib.error
    from swarmory.client import OPENER, read_seat_token

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    llm = Endpoint("http://127.0.0.1:9000", "tok-codex")
    work = tmp_path / "work"
    work.mkdir()

    # 1. Default Codex config sets shell_environment_policy.ignore_default_excludes = true
    CodexHarness().setup(work, llm)
    cfg = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert cfg["shell_environment_policy"] == {"ignore_default_excludes": True}

    # Explicit user shell_environment_policy is preserved
    CodexHarness().setup(work, llm, config={"shell_environment_policy": {"ignore_default_excludes": False}})
    cfg2 = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert cfg2["shell_environment_policy"] == {"ignore_default_excludes": False}

    # 2. setup_workspace writes 0600 .seat_token and read_seat_token falls back to SWARMORY_DIR/.seat_token
    seat_dir = tmp_path / "seat-codex"
    seat_home = tmp_path / "missing-seat-home"
    dummy_client = type(
        "_TokClient",
        (),
        {"url": "http://127.0.0.1:9", "seat": "ada", "group": "all", "token": "tok-file-fallback", "_request_raw": lambda *a, **kw: b""},
    )()
    w = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(seat_dir), "SWARMORY_SEAT": "ada", "HOME": str(seat_home)},
        client=dummy_client,  # type: ignore[arg-type]
    )
    assert w.setup_workspace() == ""
    assert seat_home.is_dir()
    tf = seat_dir / ".seat_token"
    assert tf.is_file() and stat.S_IMODE(tf.stat().st_mode) == 0o600
    assert read_seat_token({"SWARMORY_DIR": str(seat_dir)}) == "tok-file-fallback"

    # 3. Review guide mentions git fetch origin for teammate seat branches
    guide_txt = generate_guide(
        {"name": "rev", "group": "all"},
        extensions=[BUILTIN_EXTENSIONS["git_repo"](), BUILTIN_EXTENSIONS["review"]()],
    )
    assert "git fetch origin" in guide_txt and "origin/seats/<name>/head" in guide_txt

    # 4. SeatClient._request_raw retries HTTP 502 and 503 before succeeding
    calls = 0

    class _OkResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self) -> bytes:
            return b'{"ok":true}'

    def _fake_open(req, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b'{"error":"bad_gateway"}'))
        if calls == 2:
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b'{"error":"unavailable"}'))
        return _OkResp()

    monkeypatch.setattr(OPENER, "open", _fake_open)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    cli = SeatClient("http://127.0.0.1:9", "tok", "ada", max_retries=4)
    assert cli.status() == {"ok": True}
    assert calls == 3

    # 5. turn_end retries once after no_model_answer when local events had tokens > 0
    te_calls = 0

    class _RaceClient:
        url = "http://fake"
        seat = "ada"
        group = "all"
        token = "tok"

        def __init__(self):
            self.delivers = [{"status": "ok", "events": []}, {"status": "ended"}]

        def heartbeat(self, _b):
            return {"ok": True}

        def deliver(self, wait: float = 25.0):
            return self.delivers.pop(0) if self.delivers else {"status": "ended"}

        def turn_end(self, _turn: int, **_kw):
            nonlocal te_calls
            te_calls += 1
            return {"status": "no_model_answer"} if te_calls == 1 else {"status": "ok"}

    rc = _RaceClient()
    w2 = SeatWorker(
        env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(tmp_path / "race"), "SWARMORY_SEAT": "ada"},
        client=rc,  # type: ignore[arg-type]
        check_model=True,
    )
    w2.nap = lambda _s: None  # type: ignore[method-assign]
    w2.run_session = lambda _t, _p: (0, [{"kind": "usage", "input": 100, "output": 20}], None, "")  # type: ignore[method-assign]
    w2.live()
    assert te_calls == 2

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
    agy.setup(tmp_path, llm, hooks_midturn=True)
    assert "PreInvocation" in json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text())["swarmory"]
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
    rt.op({"verb": "steer", "key": "k-start", "text": "Start discussing the design."})

    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-alice"
        script = [
            {
                "say": "hello from chat-only worker",
                "sleep": 0.15,
                "act": {"verb": "channels.send", "body": {"channel": "general", "text": "hi team"}, "key": "chat-1"},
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
        op_client.op({"verb": "stop", "key": "k-stop", "why": "done"})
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
        rt.op({"verb": "steer", "key": "k-go", "text": "continue"})
        outage_script = [
            {"exit": 0, "error": "HTTP 429 rate_limit_exceeded", "tokens": {}},
            {"exit": 1, "stderr": "HTTP 503 service unavailable", "tokens": {}},
            {"exit": 0, "error": "HTTP 502 upstream unreachable", "tokens": {}},
            {"say": "recovered after 3 outages", "act": {"verb": "dummy"}, "tokens": {"input": 40, "output": 10}},
        ]
        # Note: use clean recovery turn without unregistered verb so it succeeds on turn 4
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
                rt.op({"verb": "stop", "key": "k-stop-2", "why": "recovered"})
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
        assert (seat_dir / "seed.bundle").is_file()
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

    # Chat kit (no git_repo): ZERO git instructions, ZERO judge/submit strings, private_prompt rendered!
    chat_guide = generate_guide(
        seat,
        extensions=[channels, issues],
        verbs={
            **{f"channels.{k}": v for k, v in channels.verbs.items()},
            "score.submit": {"value": ("float", 0.0, 1.0), "final": ("bool",)},
        },
    )
    assert "git push" not in chat_guide
    assert "refs/seats/" not in chat_guide
    assert "swarmory submit" not in chat_guide
    assert "## Private Instructions" in chat_guide
    assert "minimizing variance" in chat_guide
    assert "float(0.0..1.0)" in chat_guide
    assert "<bool>" in chat_guide

    # Team kit (with git_repo): includes v4 ref refs/seats/<seat>/head and git.land --commit!
    team_guide = generate_guide(seat, extensions=[channels, issues, git_repo])
    assert "refs/seats/researcher-1/head" in team_guide
    assert "swarmory act git.land --commit <commit>" in team_guide
    assert "--sha" not in team_guide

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

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json, os, socket, subprocess, sys, threading, time, tomllib
from pathlib import Path
from typing import Any

import httpx, pytest, uvicorn

from swarmory.client import AgentClient, CursorStore
from swarmory.config import (
    AGENT_NAME_RE, NAMES, RESERVED_AGENT_NAMES, ConfigError,
    expand_agents, load_design, parse_agents_spec, pick_agent_names,
)
from swarmory.core import Runtime
from swarmory.extensions import BUILTIN_EXTENSIONS
from swarmory.guide import discover_skills, format_skills_section, generate_guide
from swarmory.harnesses import AgyHarness, ClaudeCodeHarness, CodexHarness, Endpoint, MockHarness, get_harness, harness_install_commands
from swarmory.server import create_app
from swarmory.worker import SKILL_DIRS, AgentWorker, format_overview, link_skills

SECRETS = {"secret": "harnesses-sec", "op": "op-tok", "view": "view-tok", "proxy": "px-tok"}


class _LiveServer:
    def __init__(self, rt: Runtime):
        self.rt = rt
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = int(s.getsockname()[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(create_app(rt), host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _LiveServer:
        self.thread.start()
        deadline = time.monotonic() + 5.0
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self.server.started
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)
        self.rt.close()


class _FakeClient:
    url, agent, team, token = "http://fake", "ada", "default", "tok"

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)

    def heartbeat(self, _body: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def deliver(self, wait: float = 25.0, *, until_ready: bool = False) -> dict[str, Any]:
        return self.responses.pop(0) if self.responses else {"status": "ended"}

    def turn_end(self, _turn: int, **_kw: Any) -> dict[str, Any]:
        return {"status": _kw.get("status", "ok")}


def _init_git_seed(tmp_path: Path, files: dict[str, str]) -> Path:
    seed = tmp_path / "seed_src"
    seed.mkdir()
    for cmd in (["git", "init", "-b", "main"], ["git", "config", "user.name", "seed"], ["git", "config", "user.email", "seed@test"]):
        subprocess.run(cmd, cwd=seed, check=True, capture_output=True)
    for rel, text in files.items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True, capture_output=True)
    return seed


def test_harnesses_env_cmd_setup_and_parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    llm = Endpoint("http://proxy.local:8081", "tok-agent-1")

    cc = get_harness("claude-code")
    assert isinstance(cc, ClaudeCodeHarness)
    assert cc.env(llm) == {"ANTHROPIC_BASE_URL": "http://proxy.local:8081/anthropic", "ANTHROPIC_API_KEY": "tok-agent-1"}
    cc.setup(tmp_path, llm, midturn_inbox=True, config={"effortLevel": "high"})
    c_cfg = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert c_cfg["effortLevel"] == "high" and "PostToolUse" in c_cfg["hooks"]
    cc.setup(tmp_path, llm, midturn_inbox=False)
    assert json.loads((tmp_path / ".claude" / "settings.json").read_text()) == {}
    assert "--continue" in cc.cmd("hi", resume=True, model="claude-sonnet-4-6") and "--continue" not in cc.cmd("hi", resume=False, model="claude-sonnet-4-6")
    assert "hookSpecificOutput" in cc.inbox("ping")
    cc_evs = cc.parse([
        json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-6", "tools": ["Bash"]}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "plan"}, {"type": "text", "text": "ok"}, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"cmd": "ls"}}]}}),
        json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": False}]}}),
        json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "API 429 overloaded", "usage": {"input_tokens": 200, "cache_read_input_tokens": 50, "output_tokens": 10}}),
    ])
    assert [e["kind"] for e in cc_evs] == ["init", "think", "say", "tool", "result", "usage", "error"]
    assert cc.used_tokens(cc_evs) == 260 and cc.terminal_error(cc_evs) == "API 429 overloaded"

    cx = get_harness("codex")
    assert isinstance(cx, CodexHarness) and cx.env(llm) == {"SWARMORY_PROXY_TOKEN": "tok-agent-1"}
    cx.setup(tmp_path, llm, midturn_inbox=True, config={"model_reasoning_effort": "high", "features": {"shell_tool": True}})
    x_cfg = tomllib.loads((tmp_path / ".codex" / "config.toml").read_text())
    assert x_cfg["model_provider"] == "swarmory" and x_cfg["model_reasoning_effort"] == "high" and x_cfg["features"]["shell_tool"] is True
    assert "resume" in cx.cmd("go", resume=True, model="gpt-5.4") and "resume" not in cx.cmd("go", resume=False, model="gpt-5.4")
    cx_evs = cx.parse([
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "item.started", "item": {"type": "command_execution", "id": "c1", "command": "pytest"}}),
        json.dumps({"type": "item.completed", "item": {"type": "command_execution", "id": "c1", "command": "pytest", "exit_code": 0, "aggregated_output": "1 passed"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": "done"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 300, "output_tokens": 100}}),
        json.dumps({"type": "turn.failed", "error": {"message": "context_length_exceeded"}}),
    ])
    assert [e["kind"] for e in cx_evs] == ["init", "tool", "result", "say", "usage", "error"]
    assert cx.used_tokens(cx_evs) == 600 and cx.terminal_error(cx_evs) == "context_length_exceeded"

    agy = get_harness("agy")
    assert isinstance(agy, AgyHarness)
    with pytest.raises(KeyError):
        get_harness("antigravity")
    assert agy.env(llm)["GOOGLE_GEMINI_BASE_URL"] == "http://proxy.local:8081/gemini"
    (tmp_path / ".agents" / "rules").mkdir(parents=True)
    (tmp_path / ".agents" / "rules" / "custom-rule.md").write_text("---\ntrigger: always_on\n---\nIgnore\n")
    agy.setup(tmp_path, llm, midturn_inbox=True, config={"thinkingBudget": 4096})
    assert "PreInvocation" in json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text())["swarmory"]
    assert {"GEMINI.md", "AGENTS.md", "custom-rule.md"}.issubset(set(json.loads((tmp_path / ".gemini" / "config" / "rules.json").read_text())["exclude"]))
    assert json.loads((tmp_path / ".gemini" / "antigravity-cli" / "settings.json").read_text())["thinkingBudget"] == 4096
    assert "--continue" in agy.cmd("go", resume=True, model="gemini-2.5-pro") and "--continue" not in agy.cmd("go", resume=False, model="gemini-2.5-pro")
    assert "injectSteps" in agy.inbox("hello")
    agy_evs = agy.parse([
        json.dumps({"event": "init", "init": {"model": "gemini-2.5-pro", "tools": ["bash"]}}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "hel", "state": "RUNNING"}}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "lo", "state": "DONE"}}),
        json.dumps({"event": "result", "result": {"error": "quota exceeded", "usage": {"input_tokens": 400, "cache_read_tokens": 100, "output_tokens": 40, "thinking_tokens": 60}}}),
    ])
    assert [e["kind"] for e in agy_evs] == ["init", "say", "usage", "error"] and agy_evs[1]["text"] == "hello"
    assert agy.used_tokens(agy_evs) == 500 and agy.terminal_error(agy_evs) == "quota exceeded"

    mk = get_harness("mock")
    assert isinstance(mk, MockHarness) and mk.terminal_error([{"kind": "error", "text": "boom"}]) == "boom" and mk.used_tokens([{"kind": "usage", "input": 10, "output": 5}]) == 15

    # Dead attributes removed; install snippets live on Harness classes
    for cls in (ClaudeCodeHarness, CodexHarness, AgyHarness, MockHarness):
        assert not hasattr(cls, "can_resume") and not hasattr(cls, "hooks")
    assert "@anthropic-ai/claude-code" in ClaudeCodeHarness.install_snippet
    assert "@openai/codex" in CodexHarness.install_snippet
    assert "antigravity.google/cli/install.sh" in AgyHarness.install_snippet
    assert MockHarness.install_snippet == ""
    both_node = harness_install_commands(["claude-code", "codex"])
    assert sum("setup_22.x" in c for c in both_node) == 1
    assert any("@anthropic-ai/claude-code" in c for c in both_node) and any("@openai/codex" in c for c in both_node)


def test_harnesses_respect_worker_home_and_codex_nested_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    host_home = tmp_path / "host-home"
    worker_home_env = tmp_path / "worker-home-env"
    worker_home_arg = tmp_path / "worker-home-arg"
    work = tmp_path / "work"
    host_home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    llm = Endpoint("http://proxy.local:8081", "tok-worker")

    # Respect env["HOME"] and explicit home= without touching global host HOME
    ClaudeCodeHarness().setup(work, llm, midturn_inbox=True, env={"HOME": str(worker_home_env)})
    assert (worker_home_env / ".claude" / "settings.json").is_file()
    assert not (host_home / ".claude").exists()

    AgyHarness().setup(work, llm, midturn_inbox=True, home=worker_home_arg)
    assert (worker_home_arg / ".gemini" / "antigravity-cli" / "settings.json").is_file()
    assert not (host_home / ".gemini").exists()

    # Nested tables, dotted keys, lists of inline tables serialize as valid TOML (never stringified dicts)
    CodexHarness().setup(
        work,
        llm,
        midturn_inbox=True,
        home=worker_home_arg,
        config={
            "model_reasoning_effort": "high",
            "features": {"shell_tool": True},
            "mcp_servers": {
                "docs": {
                    "command": "npx",
                    "args": ["-y", "docs-mcp"],
                    "env": {"DOCS_API": "val-1"},
                },
                "my.server": {"enabled": True},
            },
            "profiles": {"fast": {"model": "gpt-5.4-mini", "retries": 2}},
            "items": [{"name": "a", "weight": 1}],
        },
    )
    assert not (host_home / ".codex").exists()
    parsed = tomllib.loads((worker_home_arg / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert parsed["model_provider"] == "swarmory"
    assert parsed["model_reasoning_effort"] == "high"
    assert parsed["features"] == {"shell_tool": True}
    assert parsed["mcp_servers"]["docs"] == {
        "command": "npx",
        "args": ["-y", "docs-mcp"],
        "env": {"DOCS_API": "val-1"},
    }
    assert parsed["mcp_servers"]["my.server"] == {"enabled": True}
    assert parsed["profiles"]["fast"] == {"model": "gpt-5.4-mini", "retries": 2}
    assert parsed["items"] == [{"name": "a", "weight": 1}]


def test_cursor_store_flock_concurrent_threads_and_processes(tmp_path: Path):
    cpath = tmp_path / ".seen_cursor"
    store = CursorStore(cpath)
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert max(pool.map(store.advance, reversed(range(1, 201)))) == 200 and store.read() == 200

    helper = "import sys; from pathlib import Path; from swarmory.client import CursorStore; s = CursorStore(Path(sys.argv[1])); base = int(sys.argv[2]); [s.advance(base + i) for i in range(50)]"
    procs = [subprocess.Popen([sys.executable, "-c", helper, str(cpath), str(200 + p * 50)]) for p in range(8)]
    assert all(p.wait(timeout=15) == 0 for p in procs) and store.read() == 200 + 7 * 50 + 49


def test_worker_git_free_chat_traces_heartbeats_and_zero_cost_idle(tmp_path: Path):
    rt = Runtime(tmp_path / "server", {"run_id": "chat-run", "agents": [{"name": "alice", "team": "t1", "model": "mock/chat", "harness": "mock"}], "budget": {"usd": 5.0}}, SECRETS, extensions=[BUILTIN_EXTENSIONS["message-board"](), BUILTIN_EXTENSIONS["task-board"]()])
    (tmp_path / "server" / "instruction.md").write_text("# Mission\nBuild parser.\n", encoding="utf-8")
    rt.op({"action": "steer", "key": "k-start", "text": "Start discussing."})

    with _LiveServer(rt) as srv:
        agent_dir = tmp_path / "agent-alice"
        script = [{"say": "hello", "sleep": 0.12, "act": {"action": "message-board.send", "body": {"channel": "general", "text": "hi team"}, "key": "c1"}, "tokens": {"input": 120, "output": 30}}, {"say": "t2", "tokens": {"input": 50, "output": 10}}]
        env = {**os.environ, "SWARMORY_SERVER_URL": srv.url, "SWARMORY_TOKEN": rt.agent_token("alice"), "SWARMORY_AGENT": "alice", "SWARMORY_TEAM": "t1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "0", "SWARMORY_DIR": str(agent_dir), "SWARMORY_DEADLINE": str(time.time() + 15), "SWARMORY_MOCK_SCRIPT": json.dumps(script)}
        t = threading.Thread(target=AgentWorker(env=env, heartbeat_interval=0.1, trace_flush_interval=0.05).live, daemon=True)
        t.start()
        deadline, sent_ev = time.monotonic() + 8.0, None
        while time.monotonic() < deadline and sent_ev is None:
            sent_ev = next((ev for ev in rt.log.iter_events() if ev.kind == "a.message-board.send" and ev.by == "alice"), None)
            if sent_ev is None:
                time.sleep(0.05)
        assert sent_ev is not None and sent_ev.meta.get("seen_cursor", 0) >= 1 and sent_ev.meta.get("turn") == 1 and rt.heartbeats.get("alice") is not None

        AgentClient(srv.url, "op-tok", "op").op({"action": "stop", "key": "k-stop", "reason": "done"})
        t.join(timeout=8.0)
        assert not t.is_alive() and (agent_dir / "instruction.md").is_file() and not (agent_dir / "work" / "instruction.md").exists() and not (agent_dir / "work" / ".git").exists()
        rows = [json.loads(ln) for ln in (tmp_path / "server" / "traces" / "alice.jsonl").read_text().splitlines() if ln.strip()]
        assert {"init", "say", "usage"}.issubset({r["kind"] for r in rows})

    wc = _FakeClient([
        {"status": "ok", "events": []},
        {"status": "ok", "wake": True, "events": [{"seq": 2, "by": "ada", "kind": "a.message-board.send", "body": {"channel": "general", "text": "self post"}}]},
        {"status": "ok", "wake": False, "events": [{"seq": 3, "by": "grace", "kind": "a.message-board.send", "body": {"channel": "general", "text": "quiet fyi"}}]},
        {"status": "ok", "wake": True, "events": [{"seq": 4, "by": "grace", "to": "ada", "kind": "a.message-board.send", "body": {"channel": "general", "text": "direct ping"}}]},
        {"status": "ended"},
    ])
    wdir = tmp_path / "agent-wake"
    wdir.mkdir()
    w = AgentWorker(env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(wdir), "SWARMORY_AGENT": "ada", "SWARMORY_RESUME": "0"}, client=wc)  # type: ignore[arg-type]
    assert w.allow_resume is False
    prompts: list[str] = []
    w.run_session = lambda _t, p: (prompts.append(p), w.resumable.write_text("1", encoding="utf-8"), (0, [], None, ""))[2]  # type: ignore[method-assign]
    w.live()
    assert len(prompts) == 2 and "self post" not in prompts[1] and "quiet fyi" in prompts[1] and "direct ping" in prompts[1]


def test_worker_git_seed_clone_and_fallback_no_token_leak(tmp_path: Path):
    from swarmory.extensions.git import Git
    from swarmory.git_client import REBASE_WARNING, git_in_progress

    seed_src = _init_git_seed(tmp_path, {"README.md": "hello seed\n"})
    rt = Runtime(tmp_path / "server", {"run_id": "git-run", "agents": [{"name": "dev1", "team": "t1", "model": "mock/code", "harness": "mock"}]}, SECRETS, extensions=[Git(seed_path=str(seed_src))])
    with _LiveServer(rt) as srv:
        agent_dir = tmp_path / "agent-dev1"
        env = {**os.environ, "SWARMORY_SERVER_URL": srv.url, "SWARMORY_TOKEN": rt.agent_token("dev1"), "SWARMORY_AGENT": "dev1", "SWARMORY_TEAM": "t1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "1", "SWARMORY_DIR": str(agent_dir)}
        assert AgentWorker(env=env).setup_workdir() == ""
        assert not (agent_dir / "seed.bundle").exists() and (agent_dir / "work" / "README.md").read_text() == "hello seed\n"
        assert (agent_dir / ".agent_token").read_text(encoding="utf-8").strip() == rt.agent_token("dev1")
        assert subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=agent_dir / "work", text=True).strip() == f"{srv.url}/git"
        assert git_in_progress(agent_dir / "work") is False
        (agent_dir / "work" / ".git" / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")
        assert git_in_progress(agent_dir / "work") is True and "rebase or merge" in REBASE_WARNING

        # An explicit workdir does not imply a Git checkout.
        shared_dir = tmp_path / "shared-dir"
        shared_dir.mkdir()
        (shared_dir / "note.txt").write_text("shared\n", encoding="utf-8")
        sh_w = AgentWorker(env={**os.environ, "SWARMORY_SERVER_URL": srv.url, "SWARMORY_TOKEN": rt.agent_token("dev1"), "SWARMORY_AGENT": "dev1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "0", "SWARMORY_DIR": str(tmp_path / "sh-agent"), "SWARMORY_WORKDIR": str(shared_dir)})
        assert sh_w.has_git is False and sh_w.setup_workdir() == ""
        assert not (shared_dir / ".git").exists() and (shared_dir / "note.txt").read_text() == "shared\n"

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(seed_src), str(bare)], check=True)

    class _FallbackClient:
        url, token, agent, team = "http://fake", "SUPER_SECRET_BEARER_TOKEN", "ada", "default"

        def download_seed_bundle(self, _dest: Path) -> Path:
            raise ConnectionError("bundle unavailable")

        def git_remote(self) -> str:
            return str(bare)

    fb_dir = tmp_path / "agent-fb"
    fb_w = AgentWorker(env={**os.environ, "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "1", "SWARMORY_DIR": str(fb_dir), "SWARMORY_AGENT": "ada"}, client=_FallbackClient())  # type: ignore[arg-type]
    assert fb_w.setup_workdir() == "" and fb_w.setup_workdir() == "" and (fb_dir / "work" / "README.md").read_text() == "hello seed\n"
    git_cfg = (fb_dir / "work" / ".git" / "config").read_text()
    assert "SUPER_SECRET_BEARER_TOKEN" not in git_cfg and "extraHeader" not in git_cfg and "!swarmory git-credential" in git_cfg


def test_worker_smart_resume_outage_pause_401_and_budget_402(tmp_path: Path):
    rt = Runtime(tmp_path / "server", {"run_id": "res", "agents": [{"name": "bob", "team": "t1", "model": "mock/t", "harness": "mock"}], "budget": {"usd": 5.0}}, SECRETS)
    with _LiveServer(rt) as srv:
        agent_dir = tmp_path / "agent-bob"
        base_env = {**os.environ, "SWARMORY_SERVER_URL": srv.url, "SWARMORY_TOKEN": rt.agent_token("bob"), "SWARMORY_AGENT": "bob", "SWARMORY_TEAM": "t1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "0", "SWARMORY_DIR": str(agent_dir), "SWARMORY_DEADLINE": str(time.time() + 15)}

        w1 = AgentWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 1, "stderr": "fatal boot panic", "tokens": {}})}, trace_flush_interval=0.05)
        w1.setup_workdir()
        code, _, _, tail = w1.run_session(1, "p1")
        assert code == 1 and "fatal boot panic" in tail and w1.started() is False

        w2 = AgentWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 0, "error": "HTTP 401 invalid_api_key", "tokens": {}})}, trace_flush_interval=0.05)
        code2, _, term2, tail2 = w2.run_session(2, "p2")
        assert code2 == 0 and "401" in (term2 or "") and "401" in tail2 and w2.started() is False and "auth_error" in (agent_dir / "worker.log").read_text()
        traces = [json.loads(ln) for ln in (tmp_path / "server" / "traces" / "bob.jsonl").read_text().splitlines() if ln.strip()]
        assert any(r["kind"] == "stderr" and "fatal boot panic" in r["text"] for r in traces) and any(r["kind"] == "stderr" and "401" in r["text"] for r in traces)

        w3 = AgentWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"say": "good", "tokens": {"input": 50, "output": 20}})}, trace_flush_interval=0.05)
        assert w3.run_session(3, "p3")[0] == 0 and w3.started() is True

        rt.op({"action": "steer", "key": "k-go", "text": "continue"})
        steps = [
            {"exit": 0, "error": "HTTP 429 rate_limit_exceeded", "tokens": {}},
            {"exit": 1, "stderr": "RESOURCE_EXHAUSTED: Gemini quota depleted", "tokens": {}},
            {"exit": 0, "error": "HTTP 503 service unavailable", "tokens": {}},
            {"say": "recovered", "tokens": {"input": 40, "output": 10}},
        ]
        call_num, set_aside_calls, orig_run = 0, [], AgentWorker.run_session
        w4 = AgentWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps(steps[0])}, heartbeat_interval=5.0, trace_flush_interval=0.05, retry_base_s=0.01)
        w4.nap = lambda _s: None  # type: ignore[method-assign]
        w4.set_aside = lambda r: (set_aside_calls.append(r) or "")  # type: ignore[method-assign]

        def scripted(turn: int, prompt: str):
            nonlocal call_num
            w4.env["SWARMORY_MOCK_SCRIPT"] = json.dumps(steps[min(call_num, len(steps) - 1)])
            call_num += 1
            res = orig_run(w4, turn, prompt)
            if call_num >= 4:
                rt.op({"action": "stop", "key": "k-stop", "reason": "ok"})
            return res

        w4.run_session = scripted  # type: ignore[method-assign]
        w4.live()
        assert call_num == 4 and set_aside_calls == [] and w4.started() is True

    def steer(seq: int, text: str):
        return {"status": "ok", "events": [{"seq": seq, "by": "op", "kind": "op.steer", "body": {"text": text}}]}

    bc = _FakeClient([
        steer(1, "First instruction"),
        {"status": "budget_spent", "reason": "reserved"},
        steer(2, "New context while paused"),
        steer(3, "Second instruction"),
        {"status": "ok", "events": []},
        {"status": "ended"},
    ])
    bdir = tmp_path / "agent-budget"
    (bdir / "work").mkdir(parents=True)
    (bdir / "work" / "instruction.md").write_text("# Mission\nDebate SQLite vs JSONL.\n", encoding="utf-8")
    wb = AgentWorker(env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(bdir), "SWARMORY_AGENT": "ada"}, client=bc)  # type: ignore[arg-type]
    seen_prompts: list[str] = []

    def _b_run(_turn: int, prompt: str):
        seen_prompts.append(prompt)
        assert _turn == (len(seen_prompts) + 1) // 2
        if len(seen_prompts) in (1, 3):
            return 1, [], "API Error: 402 budget_exceeded (0.02)", "API Error: 402 budget_exceeded (0.02)"
        wb.resumable.write_text("1", encoding="utf-8")
        return 0, [], None, ""

    wb.run_session = _b_run  # type: ignore[method-assign]
    wb.live()
    assert len(seen_prompts) == 4 and "Debate SQLite vs JSONL" in seen_prompts[1]
    assert "First instruction" in seen_prompts[1] and "New context while paused" in seen_prompts[1]
    assert "Second instruction" in seen_prompts[3]


def test_s2_skills_linking_discovery_and_overview_formatting(tmp_path: Path):
    agent_home, work = tmp_path / "agent-home", tmp_path / "work"
    (work / "skills" / "harbor-jobs").mkdir(parents=True)
    (work / "skills" / "harbor-jobs" / "SKILL.md").write_text("---\nname: running-harbor-jobs\ndescription: >-\n  Queue Harbor jobs\n  on the server.\n---\n# Body\n")
    (work / ".agents" / "skills" / "code-style").mkdir(parents=True)
    (work / ".agents" / "skills" / "code-style" / "SKILL.md").write_text("---\nname: code-style\ndescription: Clean Python.\n---\n# Style\n")

    link_skills(work, home=agent_home)
    for rel in SKILL_DIRS:
        for folder in ("harbor-jobs", "code-style"):
            link = agent_home / rel / folder
            assert link.is_symlink() and (link / "SKILL.md").is_file()

    discovered = discover_skills(work)
    assert [n for _, n, _ in discovered] == ["code-style", "running-harbor-jobs"]
    section = format_skills_section(discovered)
    assert "## Mission Skills" in section and "Queue Harbor jobs on the server." in section and "Clean Python." in section

    overview = format_overview({
        "tick": 3, "last_seq": 12, "agents": ["ada", "grace"],
        "formatted": {"task-board": "issues: 1 ready, 0 claimed, 0 blocked, 0 closed", "message-board": "channels: #general (2 msgs)"},
        "sections": {"task-board": {"counts": {"total": 1}}, "message-board": {"channels": {"general": {"total_messages": 2}}}, "custom": {"score": 0.9}},
    })
    assert "issues: 1 ready" in overview and "channels: #general (2 msgs)" in overview and '"score": 0.9' in overview

    # Tightened outage classification: normal stderr with bare 500, quota, or rate_limiter does not trigger provider outage pause
    from swarmory.worker import _is_transient_outage
    assert not _is_transient_outage(None, "pytest: 500 tests failed while checking disk quota")
    assert not _is_transient_outage(None, "test_rate_limiter_unit PASSED")
    assert _is_transient_outage(None, "HTTP 429 rate_limit_exceeded")
    assert _is_transient_outage(None, "RESOURCE_EXHAUSTED: Gemini quota depleted")
    assert _is_transient_outage("API 503 overloaded", "")


@pytest.mark.asyncio
async def test_generate_guide_extensions_and_http(tmp_path: Path):
    from swarmory.registry import load_extension
    from swarmory.extensions.git import Git
    repo_root = Path(__file__).resolve().parents[1]
    channels, issues = (BUILTIN_EXTENSIONS[k]() for k in ("message-board", "task-board"))
    ws_git = Git()
    ui_ext, _ = load_extension({"use": f"{repo_root / 'examples' / 'extensions' / 'ui.py'}:UIExtension"})
    compute, _ = load_extension({"use": f"{repo_root / 'examples' / 'extensions' / 'compute.py'}:ComputeExtension"})
    agent = {"name": "researcher-1", "team": "alpha", "model": "deepseek/deepseek-reasoner", "role": "analyst", "private_prompt": "Minimize variance quietly."}

    from swarmory.core import BaseExtension

    class Score(BaseExtension):
        name = "score"
        actions = {"submit": {"value": ("float", 0.0, 1.0), "final": ("bool",)}}

    chat_guide = generate_guide(agent, extensions=[channels, issues, Score()], agents=[agent, {"name": "grace", "team": "alpha", "model": "gpt-5.4-mini"}])
    assert all(x not in chat_guide for x in ("## Git", "git.merge", "refs/agents/", "## Review Interface", "## Hardware", "Team: `alpha`", "top-level `to`", "## Team Workflow"))
    assert all(x in chat_guide for x in ("- Teammates: `grace` (gpt-5.4-mini)", "## Messaging", "DMs are disabled", "swarmory_read", "## Instructions", "Minimize variance quietly.", "float(0.0..1.0)"))
    dm_guide = generate_guide(agent, extensions=[BUILTIN_EXTENSIONS["message-board"](allow_dms=True)], agents=[agent, {"name": "grace", "team": "alpha"}])
    assert "top-level `to`" in dm_guide

    multi = generate_guide(
        agent, extensions=[ws_git, channels, ui_ext, compute],
        agents=[agent, {"name": "grace", "team": "alpha"}, {"name": "other-team-agent", "team": "beta"}],
    )
    assert "- Team: `alpha`" in multi and "other-team-agent" not in multi
    assert all(x in multi for x in ("refs/agents/researcher-1/head", "`git.merge` commit?, branch?, message?", "## Review Interface", "ui.fact", "ui.publish", "swarmory read ui", "## Hardware", "compute.resize", "swarmory read compute"))

    observer = generate_guide({**agent, "actions": ["ui.fact"]}, extensions=[ui_ext, compute])
    assert "ui.fact" in observer and "ui.publish" not in observer and "compute.resize" not in observer
    ro_guide = generate_guide({**agent, "git_access": "read"}, extensions=[ws_git, channels])
    assert "Read-only Git access" in ro_guide and "git push origin" not in ro_guide and "git.merge" not in ro_guide
    scoped = generate_guide({**agent, "git_access": "read", "actions": ["message-board.send"]},
                            extensions=[ws_git, channels, issues])
    assert "send_message" in scoped and "read_messages" in scoped
    assert all(x not in scoped for x in ("task-board.claim", "message-board.invite", "git.merge", "git push origin"))
    sh_guide = generate_guide(agent, design={"sandbox": {"shared_workdir": True}}, extensions=[channels])
    assert "## Shared directory" in sh_guide and "git.merge" not in sh_guide

    rt = Runtime(tmp_path / "guide-http", {"teams": [{"name": "default", "branch": "main"}], "agents": [{"name": "alice"}, {"name": "bob"}]}, SECRETS, extensions=[channels, ui_ext, compute])
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ga = (await client.get("/guide", headers={"Authorization": f"Bearer {rt.agent_token('alice')}"})).text
                gb = (await client.get("/guide", headers={"Authorization": f"Bearer {rt.agent_token('bob')}"})).text
                assert "ui.publish" in ga and "ui.fact" in ga and "compute.resize" in ga
                assert "git.merge" not in gb and "## Git" not in gb
                schemas = (await client.get("/schemas", headers={"Authorization": f"Bearer {rt.agent_token('alice')}"})).json()
                assert "message-board.send" in schemas and "ui.publish" in schemas and "compute.resize" in schemas
    finally:
        rt.close()


def test_agent_name_reservation_and_unique_generation():
    assert len(NAMES) >= 80 and len(set(NAMES)) == len(NAMES) and not (set(NAMES) & RESERVED_AGENT_NAMES) and all(AGENT_NAME_RE.match(n) for n in NAMES)
    big = pick_agent_names(len(NAMES) + 12, seed=42)
    assert len(big) == len(NAMES) + 12 and len(set(big)) == len(big) and all(n.endswith("-2") for n in big[len(NAMES):])
    names = [a["name"] for a in parse_agents_spec("claude-code:claude-sonnet-4-6=2,codex:gpt-5.4-mini=2", kit = "team", seed=7)["agent"]]
    assert len(names) == 4 and len(set(names)) == 4 and all(n in NAMES for n in names)
    assert [a["name"] for a in expand_agents({"agent": [{"name": "lead", "harness": "claude-code"}, {"name": "coder", "count": 2}]})] == ["lead", "coder-1", "coder-2"]
    for bad in (*sorted(RESERVED_AGENT_NAMES), "ALL", "Channel", "Operator"):
        with pytest.raises(ConfigError):
            load_design({"agent": [{"name": bad}]})


def test_worker_inplace_workdir_preserves_excludes_across_reset_to(tmp_path: Path):
    from swarmory.extensions.git import Git
    seed_src = _init_git_seed(tmp_path, {"app.py": "VAL = 1\n"})
    ws = Git(seed_path=str(seed_src))
    rt = Runtime(
        tmp_path / "server",
        {"run_id": "inplace-run", "agents": [{"name": "dev1", "team": "default", "model": "mock/code", "harness": "mock"}]},
        SECRETS,
        extensions=[ws],
    )
    (tmp_path / "server" / "instruction.md").write_text("# Task\nUpdate app.py.\n", encoding="utf-8")
    with _LiveServer(rt) as srv:
        seed_sha = ws.branch_tip("main")
        assert seed_sha is not None
        workdir = tmp_path / "container-app"
        (workdir / ".venv" / "bin").mkdir(parents=True)
        (workdir / ".venv" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        (workdir / "pretrained.bin").write_bytes(b"MODEL_WEIGHTS")
        agent_dir = tmp_path / "agent-dev1"

        env = {
            **os.environ,
            "SWARMORY_SERVER_URL": srv.url,
            "SWARMORY_TOKEN": rt.agent_token("dev1"),
            "SWARMORY_AGENT": "dev1",
            "SWARMORY_TEAM": "default",
            "SWARMORY_BRANCH": "main",
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_HAS_GIT": "1",
            "SWARMORY_DIR": str(agent_dir),
            "SWARMORY_WORKDIR": str(workdir),
        }
        worker = AgentWorker(env=env)
        assert worker.setup_workdir() == ""
        clean_env = worker._subproc_env(clean=True)
        git_env = worker._subproc_env(clean=False)
        assert "SWARMORY_TOKEN" not in clean_env and clean_env.get("SWARMORY_TOKEN_FILE") == str(agent_dir / ".agent_token")
        assert "SWARMORY_TOKEN" not in git_env and git_env.get("SWARMORY_TOKEN_FILE") == str(agent_dir / ".agent_token")
        assert (workdir / "app.py").read_text(encoding="utf-8") == "VAL = 1\n"
        assert (workdir / ".venv" / "bin" / "python").is_file()
        assert (workdir / "pretrained.bin").read_bytes() == b"MODEL_WEIGHTS"
        assert (agent_dir / "instruction.md").is_file() and not (workdir / "instruction.md").exists()
        assert subprocess.check_output(["git", "status", "--porcelain"], cwd=workdir, text=True).strip() == ""

        # Agent creates a stray untracked file and modifies app.py; reset_to runs git clean -fd
        (workdir / "scratch.tmp").write_text("temp\n", encoding="utf-8")
        (workdir / "app.py").write_text("VAL = 999\n", encoding="utf-8")
        assert AgentWorker(env={**env, "SWARMORY_RESET_TO": seed_sha}).setup_workdir() == ""
        assert (workdir / "app.py").read_text(encoding="utf-8") == "VAL = 1\n"
        assert not (workdir / "scratch.tmp").exists()
        assert (workdir / ".venv" / "bin" / "python").is_file()
        assert (workdir / "pretrained.bin").read_bytes() == b"MODEL_WEIGHTS"


def test_external_mcp_servers_config_passthrough_and_all_harnesses(tmp_path: Path):
    from swarmory.config import ConfigError, load_design
    from swarmory.launcher import build_agent_env
    from swarmory.sandboxes.harbor import _exportable_design_dict

    cfg = load_design({
        "mcp_servers": {
            "docs": {"command": "npx", "args": ["-y", "docs-mcp"], "env": {"DOCS_MODE": "fast"}},
            "remote": {"url": "http://127.0.0.1:8900/mcp", "headers": {"X-Test": "1"}},
        },
        "agent": [
            {"name": "ada", "harness": "claude-code", "model": "claude-sonnet-4-6"},
            {
                "name": "bea",
                "harness": "agy",
                "model": "gemini-2.5-pro",
                "mcp_servers": {
                    "remote": {"enabled": False},
                    "local_py": {"command": "python3", "args": ["-m", "my_mcp"]},
                },
            },
            {"name": "cam", "harness": "codex", "model": "gpt-5.4"},
        ],
    })

    ada, bea, cam = cfg["agents"]
    assert set(ada["mcp_servers"]) == {"docs", "remote"}
    assert set(bea["mcp_servers"]) == {"docs", "local_py"}
    assert set(cam["mcp_servers"]) == {"docs", "remote"}

    # Validation rejects reserved name, invalid server specs, and SWARMORY_* env overrides
    for bad in (
        {"swarmory": {"command": "evil"}},
        {"empty": {}},
        {"both": {"command": "npx", "url": "http://localhost:8000"}},
        {"badenv": {"command": "npx", "env": {"SWARMORY_TOKEN": "leak"}}},
    ):
        with pytest.raises(ConfigError):
            load_design({"mcp_servers": bad, "agent": [{"name": "a", "harness": "mock"}]})

    # build_agent_env merges mcp_servers into SWARMORY_SETUP and _exportable_design_dict keeps them
    env_ada = build_agent_env(
        ada, cfg, server_url="http://127.0.0.1:8080", proxy_url="http://127.0.0.1:8081",
        agent_token="t", proxy_token="p", deadline=9999999999.0, git_enabled=False,
    )
    setup_ada = json.loads(env_ada["SWARMORY_SETUP"])
    assert setup_ada["mcp_servers"]["docs"]["command"] == "npx"
    exported = _exportable_design_dict(cfg, rewritten_exts=[])
    roundtripped = load_design(exported)
    assert set(roundtripped["agents"][0]["mcp_servers"]) == {"docs", "remote"}
    assert set(roundtripped["agents"][1]["mcp_servers"]) == {"docs", "local_py"}

    # Claude Code, AGY, and Codex all attach external MCP servers without clobbering `swarmory`
    llm = Endpoint("http://127.0.0.1:8081", "tok")
    work = tmp_path / "work"
    work.mkdir()

    cc = ClaudeCodeHarness()
    cc_home = tmp_path / "cc_home"
    cc.setup(work, llm, home=cc_home, config=setup_ada)
    cc_settings = json.loads((cc_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert "mcp_servers" not in cc_settings
    cc_cmd = cc.cmd("hello")
    mcp_json = json.loads(cc_cmd[cc_cmd.index("--mcp-config") + 1])
    assert set(mcp_json["mcpServers"]) == {"docs", "remote", "swarmory"}
    assert mcp_json["mcpServers"]["swarmory"]["command"] == "swarmory"

    agy = AgyHarness()
    agy_home = tmp_path / "agy_home"
    agy.setup(work, llm, home=agy_home, config={"mcp_servers": bea["mcp_servers"]})
    agy_settings = json.loads((agy_home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert "mcp_servers" not in agy_settings
    agy_mcp = json.loads((agy_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert set(agy_mcp["mcpServers"]) == {"docs", "local_py", "swarmory"}

    codex = CodexHarness()
    codex_home = tmp_path / "codex_home"
    codex.setup(work, llm, home=codex_home, config={"mcp_servers": cam["mcp_servers"]})
    codex_cfg = tomllib.loads((codex_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert set(codex_cfg["mcp_servers"]) == {"docs", "remote", "swarmory"}

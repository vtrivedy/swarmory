from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json, os, socket, subprocess, sys, threading, time, tomllib
from pathlib import Path
from typing import Any

import httpx, pytest, uvicorn

from swarmory.client import CursorStore, SeatClient
from swarmory.config import (
    NAMES, RESERVED_SEAT_NAMES, SEAT_NAME_RE, ConfigError,
    expand_seats, load_design, parse_team_spec, pick_seat_names,
)
from swarmory.core import Runtime
from swarmory.extensions import BUILTIN_EXTENSIONS
from swarmory.guide import discover_skills, format_skills_section, generate_guide, write_guides
from swarmory.harnesses import AgyHarness, ClaudeCodeHarness, CodexHarness, Endpoint, MockHarness, get_harness
from swarmory.server import create_app
from swarmory.worker import SKILL_DIRS, SeatWorker, format_brief, link_skills

SECRETS = {"secret": "harnesses-sec", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"}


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
    url, seat, group, token = "http://fake", "ada", "all", "tok"

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)

    def heartbeat(self, _body: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def deliver(self, wait: float = 25.0) -> dict[str, Any]:
        return self.responses.pop(0) if self.responses else {"status": "ended"}

    def turn_end(self, _turn: int, **_kw: Any) -> dict[str, Any]:
        return {"status": "ok"}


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
    llm = Endpoint("http://proxy.local:8081", "tok-seat-1")

    cc = get_harness("claude-code")
    assert isinstance(cc, ClaudeCodeHarness)
    assert cc.env(llm) == {"ANTHROPIC_BASE_URL": "http://proxy.local:8081/anthropic", "ANTHROPIC_API_KEY": "tok-seat-1"}
    cc.setup(tmp_path, llm, hooks_midturn=True, config={"effortLevel": "high"})
    c_cfg = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert c_cfg["effortLevel"] == "high" and "PostToolUse" in c_cfg["hooks"]
    cc.setup(tmp_path, llm, hooks_midturn=False)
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
    assert isinstance(cx, CodexHarness) and cx.env(llm) == {"SWARMORY_PROXY_TOKEN": "tok-seat-1"}
    cx.setup(tmp_path, llm, hooks_midturn=True, config={"model_reasoning_effort": "high", "features": {"shell_tool": True}})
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
    assert isinstance(agy, AgyHarness) and isinstance(get_harness("antigravity"), AgyHarness)
    assert agy.env(llm)["GOOGLE_GEMINI_BASE_URL"] == "http://proxy.local:8081/gemini"
    (tmp_path / ".agents" / "rules").mkdir(parents=True)
    (tmp_path / ".agents" / "rules" / "custom-rule.md").write_text("---\ntrigger: always_on\n---\nIgnore\n")
    agy.setup(tmp_path, llm, hooks_midturn=True, config={"thinkingBudget": 4096})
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


def test_cursor_store_flock_concurrent_threads_and_processes(tmp_path: Path):
    cpath = tmp_path / ".seen_cursor"
    store = CursorStore(cpath)
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert max(pool.map(store.advance, reversed(range(1, 201)))) == 200 and store.read() == 200

    helper = "import sys; from pathlib import Path; from swarmory.client import CursorStore; s = CursorStore(Path(sys.argv[1])); base = int(sys.argv[2]); [s.advance(base + i) for i in range(50)]"
    procs = [subprocess.Popen([sys.executable, "-c", helper, str(cpath), str(200 + p * 50)]) for p in range(8)]
    assert all(p.wait(timeout=15) == 0 for p in procs) and store.read() == 200 + 7 * 50 + 49


def test_worker_git_free_chat_traces_heartbeats_and_zero_cost_idle(tmp_path: Path):
    rt = Runtime(tmp_path / "server", {"run_id": "chat-run", "seats": [{"name": "alice", "group": "g1", "model": "mock/chat", "harness": "mock"}], "budget": {"usd": 5.0}}, SECRETS, extensions=[BUILTIN_EXTENSIONS["channels"](), BUILTIN_EXTENSIONS["issues"]()])
    (tmp_path / "server" / "BRIEF.md").write_text("# Mission\nBuild parser.\n", encoding="utf-8")
    rt.op({"action": "steer", "key": "k-start", "text": "Start discussing."})

    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-alice"
        script = [{"say": "hello", "sleep": 0.12, "act": {"action": "channels.send", "body": {"channel": "general", "text": "hi team"}, "key": "c1"}, "tokens": {"input": 120, "output": 30}}, {"say": "t2", "tokens": {"input": 50, "output": 10}}]
        env = {**os.environ, "SWARMORY_URL": srv.url, "SWARMORY_TOKEN": rt.seat_token("alice"), "SWARMORY_SEAT": "alice", "SWARMORY_GROUP": "g1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "0", "SWARMORY_DIR": str(seat_dir), "SWARMORY_DEADLINE": str(time.time() + 15), "SWARMORY_MOCK_SCRIPT": json.dumps(script)}
        t = threading.Thread(target=SeatWorker(env=env, heartbeat_interval=0.1, trace_flush_interval=0.05).live, daemon=True)
        t.start()
        deadline, sent_ev = time.monotonic() + 8.0, None
        while time.monotonic() < deadline and sent_ev is None:
            sent_ev = next((ev for ev in rt.log.iter_events() if ev.kind == "a.channels.send" and ev.by == "alice"), None)
            if sent_ev is None:
                time.sleep(0.05)
        assert sent_ev is not None and sent_ev.meta.get("seen_cursor", 0) >= 1 and sent_ev.meta.get("turn") == 1 and rt.heartbeats.get("alice") is not None

        SeatClient(srv.url, "op-tok", "op").op({"action": "stop", "key": "k-stop", "why": "done"})
        t.join(timeout=8.0)
        assert not t.is_alive() and (seat_dir / "work" / "BRIEF.md").is_file() and not (seat_dir / "work" / ".git").exists()
        rows = [json.loads(ln) for ln in (tmp_path / "server" / "traces" / "alice.jsonl").read_text().splitlines() if ln.strip()]
        assert {"init", "say", "usage"}.issubset({r["kind"] for r in rows})

    wc = _FakeClient([
        {"status": "ok", "events": []},
        {"status": "ok", "wake": True, "events": [{"seq": 2, "by": "ada", "kind": "a.channels.send", "body": {"channel": "general", "text": "self post"}}]},
        {"status": "ok", "wake": False, "events": [{"seq": 3, "by": "grace", "kind": "a.channels.send", "body": {"channel": "general", "text": "quiet fyi"}}]},
        {"status": "ok", "wake": True, "events": [{"seq": 4, "by": "grace", "to": "ada", "kind": "a.channels.send", "body": {"channel": "general", "text": "direct ping"}}]},
        {"status": "ended"},
    ])
    wdir = tmp_path / "seat-wake"
    wdir.mkdir()
    w = SeatWorker(env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(wdir), "SWARMORY_SEAT": "ada", "SWARMORY_RESUME": "0"}, client=wc, idle_nudge_seconds=0.0)  # type: ignore[arg-type]
    assert w.allow_resume is False
    prompts: list[str] = []
    w.run_session = lambda _t, p: (prompts.append(p), w.resumable.write_text("1", encoding="utf-8"), (0, [], None, ""))[2]  # type: ignore[method-assign]
    w.live()
    assert len(prompts) == 2 and "self post" not in prompts[1] and "quiet fyi" in prompts[1] and "direct ping" in prompts[1]


def test_worker_git_seed_clone_and_fallback_no_token_leak(tmp_path: Path):
    seed_src = _init_git_seed(tmp_path, {"README.md": "hello seed\n"})
    rt = Runtime(tmp_path / "server", {"run_id": "git-run", "seats": [{"name": "dev1", "group": "g1", "model": "mock/code", "harness": "mock"}]}, SECRETS, extensions=[BUILTIN_EXTENSIONS["git_repo"](seed_path=str(seed_src))])
    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-dev1"
        env = {**os.environ, "SWARMORY_URL": srv.url, "SWARMORY_TOKEN": rt.seat_token("dev1"), "SWARMORY_SEAT": "dev1", "SWARMORY_GROUP": "g1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "1", "SWARMORY_DIR": str(seat_dir)}
        assert SeatWorker(env=env).setup_workspace() == ""
        assert not (seat_dir / "seed.bundle").exists() and (seat_dir / "work" / "README.md").read_text() == "hello seed\n"
        assert (seat_dir / ".seat_token").read_text(encoding="utf-8").strip() == rt.seat_token("dev1")
        assert subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=seat_dir / "work", text=True).strip() == f"{srv.url}/git"

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(seed_src), str(bare)], check=True)

    class _FallbackClient:
        url, token, seat, group = "http://fake", "SUPER_SECRET_BEARER_TOKEN", "ada", "all"

        def download_seed_bundle(self, _dest: Path) -> Path:
            raise ConnectionError("bundle unavailable")

        def git_remote(self) -> str:
            return str(bare)

    fb_dir = tmp_path / "seat-fb"
    fb_w = SeatWorker(env={**os.environ, "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "1", "SWARMORY_DIR": str(fb_dir), "SWARMORY_SEAT": "ada"}, client=_FallbackClient())  # type: ignore[arg-type]
    assert fb_w.setup_workspace() == "" and fb_w.setup_workspace() == "" and (fb_dir / "work" / "README.md").read_text() == "hello seed\n"
    git_cfg = (fb_dir / "work" / ".git" / "config").read_text()
    assert "SUPER_SECRET_BEARER_TOKEN" not in git_cfg and "extraHeader" not in git_cfg and "!swarmory git-credential" in git_cfg


def test_worker_smart_resume_outage_pause_401_and_budget_402(tmp_path: Path):
    rt = Runtime(tmp_path / "server", {"run_id": "res", "seats": [{"name": "bob", "group": "g1", "model": "mock/t", "harness": "mock"}], "budget": {"usd": 5.0}}, SECRETS)
    with _LiveServer(rt) as srv:
        seat_dir = tmp_path / "seat-bob"
        base_env = {**os.environ, "SWARMORY_URL": srv.url, "SWARMORY_TOKEN": rt.seat_token("bob"), "SWARMORY_SEAT": "bob", "SWARMORY_GROUP": "g1", "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "0", "SWARMORY_DIR": str(seat_dir), "SWARMORY_DEADLINE": str(time.time() + 15)}

        w1 = SeatWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 1, "stderr": "fatal boot panic", "tokens": {}})}, trace_flush_interval=0.05)
        w1.setup_workspace()
        code, _, _, tail = w1.run_session(1, "p1")
        assert code == 1 and "fatal boot panic" in tail and w1.started() is False

        w2 = SeatWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"exit": 0, "error": "HTTP 401 invalid_api_key", "tokens": {}})}, trace_flush_interval=0.05)
        code2, _, term2, tail2 = w2.run_session(2, "p2")
        assert code2 == 0 and "401" in (term2 or "") and "401" in tail2 and w2.started() is False and "auth_error" in (seat_dir / "worker.log").read_text()
        traces = [json.loads(ln) for ln in (tmp_path / "server" / "traces" / "bob.jsonl").read_text().splitlines() if ln.strip()]
        assert any(r["kind"] == "stderr" and "fatal boot panic" in r["text"] for r in traces) and any(r["kind"] == "stderr" and "401" in r["text"] for r in traces)

        w3 = SeatWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps({"say": "good", "tokens": {"input": 50, "output": 20}})}, trace_flush_interval=0.05)
        assert w3.run_session(3, "p3")[0] == 0 and w3.started() is True

        rt.op({"action": "steer", "key": "k-go", "text": "continue"})
        steps = [
            {"exit": 0, "error": "HTTP 429 rate_limit_exceeded", "tokens": {}},
            {"exit": 1, "stderr": "RESOURCE_EXHAUSTED: Gemini quota depleted", "tokens": {}},
            {"exit": 0, "error": "HTTP 503 service unavailable", "tokens": {}},
            {"say": "recovered", "tokens": {"input": 40, "output": 10}},
        ]
        call_num, set_aside_calls, orig_run = 0, [], SeatWorker.run_session
        w4 = SeatWorker(env={**base_env, "SWARMORY_MOCK_SCRIPT": json.dumps(steps[0])}, heartbeat_interval=5.0, trace_flush_interval=0.05, retry_base_s=0.01)
        w4.nap = lambda _s: None  # type: ignore[method-assign]
        w4.set_aside = lambda r: (set_aside_calls.append(r) or "")  # type: ignore[method-assign]

        def scripted(turn: int, prompt: str):
            nonlocal call_num
            w4.env["SWARMORY_MOCK_SCRIPT"] = json.dumps(steps[min(call_num, len(steps) - 1)])
            call_num += 1
            res = orig_run(w4, turn, prompt)
            if call_num >= 4:
                rt.op({"action": "stop", "key": "k-stop", "why": "ok"})
            return res

        w4.run_session = scripted  # type: ignore[method-assign]
        w4.live()
        assert call_num == 4 and set_aside_calls == [] and w4.started() is True

    bc = _FakeClient([
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.02}}},
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.02}}},
        {"status": "ok", "events": [], "budget": {"run": {"usd": 0.35}}},
        {"status": "ended"},
    ])
    bdir = tmp_path / "seat-budget"
    (bdir / "work").mkdir(parents=True)
    (bdir / "work" / "BRIEF.md").write_text("# Mission\nDebate SQLite vs JSONL.\n", encoding="utf-8")
    wb = SeatWorker(env={"SWARMORY_HARNESS": "mock", "SWARMORY_DIR": str(bdir), "SWARMORY_SEAT": "ada"}, client=bc)  # type: ignore[arg-type]
    seen_prompts: list[str] = []

    def _b_run(_turn: int, prompt: str):
        seen_prompts.append(prompt)
        if len(seen_prompts) == 1:
            return 1, [], "API Error: 402 budget_exceeded (0.02)", "API Error: 402 budget_exceeded (0.02)"
        wb.resumable.write_text("1", encoding="utf-8")
        return 0, [], None, ""

    wb.run_session = _b_run  # type: ignore[method-assign]
    wb.live()
    assert len(seen_prompts) == 2 and "Debate SQLite vs JSONL" in seen_prompts[1]


def test_s2_skills_linking_discovery_and_brief_formatting(tmp_path: Path):
    seat_home, work = tmp_path / "seat-home", tmp_path / "work"
    (work / "skills" / "harbor-jobs").mkdir(parents=True)
    (work / "skills" / "harbor-jobs" / "SKILL.md").write_text("---\nname: running-harbor-jobs\ndescription: >-\n  Queue Harbor jobs\n  on the server.\n---\n# Body\n")
    (work / ".agents" / "skills" / "code-style").mkdir(parents=True)
    (work / ".agents" / "skills" / "code-style" / "SKILL.md").write_text("---\nname: code-style\ndescription: Clean Python.\n---\n# Style\n")

    link_skills(work, home=seat_home)
    for rel in SKILL_DIRS:
        for folder in ("harbor-jobs", "code-style"):
            link = seat_home / rel / folder
            assert link.is_symlink() and (link / "SKILL.md").is_file()

    discovered = discover_skills(work)
    assert [n for _, n, _ in discovered] == ["code-style", "running-harbor-jobs"]
    section = format_skills_section(discovered)
    assert "## Mission Skills" in section and "Queue Harbor jobs on the server." in section and "Clean Python." in section

    brief = format_brief({"tick": 3, "last_seq": 12, "seats": ["ada", "grace"], "sections": {"stagger": {"released": 2}, "stall": {"stalled": []}, "wake": {"settle": 0}, "winddown": {"warned": False}, "issues": {"counts": {"total": 1, "open": 1, "ready": 1, "claimed": 0, "blocked": 0, "closed": 0}, "issues": [{"id": "i1", "status": "open", "title": "Add parser"}]}, "channels": {"channels": {"general": {"total_messages": 2}}}}})
    assert all(k not in brief for k in ("stagger", "stall", "wake", "winddown")) and "Add parser" in brief and "#general (2 msgs)" in brief


@pytest.mark.asyncio
async def test_generate_guide_extensions_proxy_services_and_http(tmp_path: Path):
    channels, issues, git_repo, pages, compute = (BUILTIN_EXTENSIONS[k]() for k in ("channels", "issues", "git_repo", "pages", "compute"))
    seat = {"name": "researcher-1", "group": "alpha", "model": "deepseek/deepseek-reasoner", "role": "analyst", "private_prompt": "Minimize variance quietly."}

    chat_guide = generate_guide(seat, extensions=[channels, issues], actions={**channels.actions, "score.submit": {"value": ("float", 0.0, 1.0), "final": ("bool",)}}, seats=[seat, {"name": "grace", "group": "alpha", "model": "gpt-5.4-mini"}])
    assert all(x not in chat_guide for x in ("git push", "refs/seats/", "## Review Pages", "## Hardware", "Group: `alpha`"))
    assert all(x in chat_guide for x in ("- Teammates: `grace` (gpt-5.4-mini)", "`#general` is quiet", "--to <teammate>", "swarmory read issues", "## Private Instructions", "Minimize variance quietly.", "float(0.0..1.0)"))

    multi = generate_guide(
        seat, extensions=[channels, git_repo, pages, compute],
        seats=[seat, {"name": "grace", "group": "alpha"}, {"name": "other-team-seat", "group": "beta"}],
        design={"proxy_service": [{"name": "exa", "seats": ["researcher-1"], "allow_methods": ["POST"], "allow_paths": ["/search"]}, {"name": "admin-only", "seats": ["grace"], "allow_methods": ["GET"], "allow_paths": ["/*"]}]},
    )
    assert "- Group: `alpha`" in multi and "other-team-seat" not in multi and "admin-only" not in multi
    assert all(x in multi for x in ("refs/seats/researcher-1/head", "swarmory act git.land", "## Review Pages", "pages.publish", "swarmory read pages", "## Hardware", "compute.resize", "swarmory read compute", "## Proxied Services", "$SWARMORY_PROXY_URL/svc/exa"))
    assert set(write_guides(tmp_path, [seat, {"name": "judge", "group": "alpha"}], extensions=[channels])) == {"researcher-1", "judge"} and (tmp_path / "guides" / "judge.md").is_file()

    rt = Runtime(tmp_path / "guide-http", {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}, {"name": "bob"}], "proxy_service": [{"name": "exa", "seats": ["alice"], "allow_methods": ["POST"], "allow_paths": ["/search"]}]}, SECRETS, extensions=[channels, pages, compute])
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ga = (await client.get("/guide", headers={"Authorization": f"Bearer {rt.seat_token('alice')}"})).text
                gb = (await client.get("/guide", headers={"Authorization": f"Bearer {rt.seat_token('bob')}"})).text
                assert "$SWARMORY_PROXY_URL/svc/exa" in ga and "pages.publish" in ga and "compute.resize" in ga
                assert "exa" not in gb and "git push" not in gb
    finally:
        rt.close()


def test_seat_name_reservation_and_unique_generation():
    assert len(NAMES) >= 80 and len(set(NAMES)) == len(NAMES) and not (set(NAMES) & RESERVED_SEAT_NAMES) and all(SEAT_NAME_RE.match(n) for n in NAMES)
    big = pick_seat_names(len(NAMES) + 12, seed=42)
    assert len(big) == len(NAMES) + 12 and len(set(big)) == len(big) and all(n.endswith("-2") for n in big[len(NAMES):])
    names = [s["name"] for s in parse_team_spec("claude-code:claude-sonnet-4-6=2,codex:gpt-5.4-mini=2", kit="chat", seed=7)["seat"]]
    assert len(names) == 4 and len(set(names)) == 4 and all(n in NAMES for n in names)
    assert [s["name"] for s in expand_seats({"seat": [{"name": "lead", "harness": "claude-code"}, {"name": "coder", "count": 2}]})] == ["lead", "coder-1", "coder-2"]
    for bad in (*sorted(RESERVED_SEAT_NAMES), "ALL", "Channel", "Operator"):
        with pytest.raises(ConfigError):
            load_design({"seat": [{"name": bad}]})

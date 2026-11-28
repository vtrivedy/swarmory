"""Step 7 offline fixture tests: native Anthropic, OpenAI (Responses + Chat + ChatGPT OAuth), Gemini routes & all 6 harnesses."""
import base64
import http.client
import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.gateway import Gateway, start_gateway_server
from swarmory.harness import HARNESSES, get_harness
from swarmory.harness.base import Endpoint
from swarmory.kernel.kernel import Kernel
from swarmory.launcher import Handler, PreflightError, UnixServer, preflight
from swarmory.pricing import STATIC_PRICES, model_provider

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"


class MockProvider:
    """Multi-provider offline mock HTTP server for Anthropic, OpenAI (Responses & Chat), and Gemini."""

    def __init__(self):
        self.received: list[dict] = []
        self.mode = "ok"
        parent = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return None

            def do_POST(self):
                cl = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(cl) or b"{}") if cl else {}
                parent.received.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if parent.mode == "429":
                    data = b'{"error":{"message":"rate limited"}}'
                    self.send_response(429)
                    self.send_header("Retry-After", "2")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if parent.mode == "500":
                    data = b'{"error":{"message":"outage"}}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if parent.mode == "broken":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    self.wfile.write(b'data: {"type":"partial"}\n\n')
                    self.wfile.flush()
                    self.close_connection = True
                    return
                # Provider-specific normal responses
                if "messages" in self.path:
                    resp = {
                        "id": "msg_a", "model": "claude-sonnet-4-6-20260514",
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500,
                                  "cache_creation_input_tokens": 300,
                                  "cache_creation": {"ephemeral_1h_input_tokens": 100}, "output_tokens": 200},
                    }
                    data = json.dumps(resp).encode()
                    ctype = "application/json"
                elif "responses" in self.path:
                    # SSE Responses stream
                    ev = {"type": "response.completed", "response": {
                        "id": "resp_1", "model": "gpt-5.4-2026-03-05",
                        "usage": {"input_tokens": 2000, "output_tokens": 300,
                                  "input_tokens_details": {"cached_tokens": 800}},
                    }}
                    data = f"data: {json.dumps(ev)}\n\n".encode()
                    ctype = "text/event-stream"
                elif "chat/completions" in self.path:
                    resp = {
                        "id": "cmpl_1", "model": "gpt-5.4",
                        "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                        "usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                                  "prompt_tokens_details": {"cached_tokens": 400}},
                    }
                    data = json.dumps(resp).encode()
                    ctype = "application/json"
                else:
                    # Gemini generateContent / streamGenerateContent
                    resp = [{
                        "modelVersion": "gemini-2.5-pro-001",
                        "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                        "usageMetadata": {"promptTokenCount": 3000, "cachedContentTokenCount": 1000,
                                          "candidatesTokenCount": 250, "thoughtsTokenCount": 50},
                    }]
                    data = json.dumps(resp).encode()
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _gw_post(port: int, path: str, headers: dict, body: dict) -> tuple[int, dict]:
    raw = json.dumps(body).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("POST", path, body=raw, headers={"Content-Type": "application/json", "Content-Length": str(len(raw)), **headers})
        r = conn.getresponse()
        data = r.read()
        try:
            return r.status, json.loads(data) if data else {}
        except ValueError:
            return r.status, {"raw": data.decode(errors="replace")}
    finally:
        conn.close()


def _fake_codex_auth_json(exp_offset: int = 3600) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + exp_offset}).encode()).decode().rstrip("=")
    jwt = f"hdr.{claims}.sig"
    return json.dumps({"tokens": {"access_token": jwt, "account_id": "acct-test-123"}})


def test_native_routes_pricing_spoofing_stripping_outage_and_broken(tmp_path):
    """All 3 native routes (Anthropic, OpenAI Responses+Chat, Gemini): pricing, snapshot fallback, spoofing, sealed stripping, outage pause, broken stream."""
    mock = MockProvider()
    design_dir = tmp_path / "design"
    design_dir.mkdir()
    (design_dir / "design.toml").write_text("")
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [
            {"name": "s_ant", "group": "g1", "harness": "claude-code", "model": "claude-sonnet-4-6"},
            {"name": "s_oai", "group": "g1", "harness": "codex", "model": "gpt-5.4"},
            {"name": "s_gem", "group": "g1", "harness": "antigravity", "model": "gemini-2.5-pro"},
            {"name": "s_pi", "group": "g1", "harness": "pi", "model": "openai/gpt-5.4"},
        ],
        "plugin": [{"use": "board"}],
    }
    run_dir, state_dir = tmp_path / "run", tmp_path / "state"
    lab.prepare(run_dir, GOLF, design_dir, design=design, budget={"usd": 5.0, "ticks": 10},
                state_dir=state_dir, box_kind="container")
    boot_json = json.loads((run_dir / "boot.json").read_text())
    assert "claude-sonnet-4-6" in boot_json["model_meta"] and "gpt-5.4" in boot_json["model_meta"]
    assert "gemini-2.5-pro" in boot_json["model_meta"]

    k = Kernel(run_dir)
    run_id = k.boot["run_id"]
    sock_dir = Path(tempfile.mkdtemp(prefix="sw-r7-"))
    int_sock = sock_dir / "internal.sock"
    int_srv = UnixServer(str(int_sock), Handler)
    int_srv.kernel, int_srv.internal = k, True
    os.chmod(int_sock, 0o660)
    threading.Thread(target=int_srv.serve_forever, daemon=True).start()

    gw = Gateway(
        env={
            "SWARMORY_PROXY_ANTHROPIC": mock.url, "ANTHROPIC_API_KEY": "k-ant",
            "SWARMORY_PROXY_OPENAI": mock.url, "OPENAI_API_KEY": "k-oai",
            "SWARMORY_PROXY_GEMINI": mock.url, "GEMINI_API_KEY": "k-gem",
        },
        runs={run_id: (str(int_sock), k.gw_auth)},
        default_run=run_id,
        outage_base_s=1.0,
    )
    gw.boot_run(run_id)
    gw_srv, _ = start_gateway_server(gw, host="127.0.0.1", port=0)
    gw_port = gw_srv.server_address[1]
    try:
        # 1. Anthropic route + snapshot pricing + sealed tool strip
        c, _ = _gw_post(gw_port, "/model/anthropic/v1/messages", {"x-api-key": k.gw_token("s_ant")},
                        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}],
                         "tools": [{"name": "bash"}, {"type": "web_search_20250305", "name": "web_search"}]})
        assert c == 200
        assert [t["name"] for t in mock.received[-1]["body"]["tools"]] == ["bash"]
        ch_ant = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert ch_ant["model"] == "claude-sonnet-4-6-20260514"
        exp_ant = round(1000 * 3e-6 + 500 * 0.3e-6 + 200 * 3.75e-6 + 100 * 6e-6 + 200 * 15e-6, 8)
        assert ch_ant["usd"] == pytest.approx(exp_ant, abs=1e-9)

        # 2. OpenAI /v1/responses (SSE) + cached_tokens + sealed web_search/mcp stripping
        c, _ = _gw_post(gw_port, "/model/openai/v1/responses", {"Authorization": f"Bearer {k.gw_token('s_oai')}"},
                        {"model": "gpt-5.4", "input": "hi", "stream": True,
                         "tools": [{"type": "function", "name": "shell"}, {"type": "web_search_preview"}, {"type": "mcp"}]})
        assert c == 200
        assert [t["name"] for t in mock.received[-1]["body"]["tools"]] == ["shell"]
        assert mock.received[-1]["headers"].get("authorization") == "Bearer k-oai"
        ch_oai = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert ch_oai["model"] == "gpt-5.4-2026-03-05"
        assert (ch_oai["input"], ch_oai["cached"], ch_oai["output"]) == (1200, 800, 300)
        exp_oai = round(1200 * 2.5e-6 + 800 * 0.25e-6 + 300 * 15e-6, 8)
        assert ch_oai["usd"] == pytest.approx(exp_oai, abs=1e-9)

        # 3. OpenAI /v1/chat/completions with multi-provider pi seat (openai/gpt-5.4 sending bare gpt-5.4) + stream_options injection
        c, _ = _gw_post(gw_port, "/model/openai/v1/chat/completions", {"Authorization": f"Bearer {k.gw_token('s_pi')}"},
                        {"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}], "stream": True})
        assert c == 200
        assert mock.received[-1]["body"]["stream_options"]["include_usage"] is True
        ch_chat = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert (ch_chat["input"], ch_chat["cached"], ch_chat["output"]) == (600, 400, 100)

        # 4. Gemini route + usageMetadata (cached + thoughts) + sealed google_search/url_context strip
        c, _ = _gw_post(gw_port, "/model/gemini/v1beta/models/gemini-2.5-pro:streamGenerateContent",
                        {"x-goog-api-key": k.gw_token("s_gem")},
                        {"contents": [{"parts": [{"text": "hi"}]}],
                         "tools": [{"functionDeclarations": [{"name": "run"}]}, {"googleSearch": {}}, {"url_context": {}}]})
        assert c == 200
        assert mock.received[-1]["headers"].get("x-goog-api-key") == "k-gem"
        assert mock.received[-1]["body"]["tools"] == [{"functionDeclarations": [{"name": "run"}]}]
        ch_gem = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert ch_gem["model"] == "gemini-2.5-pro-001"
        assert (ch_gem["input"], ch_gem["cached"], ch_gem["output"]) == (2000, 1000, 300)
        exp_gem = round(2000 * 1.25e-6 + 1000 * 0.3125e-6 + 300 * 10e-6, 8)
        assert ch_gem["usd"] == pytest.approx(exp_gem, abs=1e-9)

        # 5. Model spoofing refused on OpenAI & Gemini before calling upstream; exact dated snapshot accepted
        before = len(mock.received)
        assert _gw_post(gw_port, "/model/openai/v1/responses", {"Authorization": f"Bearer {k.gw_token('s_oai')}"},
                        {"model": "gpt-5-codex", "input": "spoof"})[0] == 403
        assert _gw_post(gw_port, "/model/gemini/v1beta/models/gemini-2.5-flash:generateContent",
                        {"x-goog-api-key": k.gw_token("s_gem")}, {"contents": []})[0] == 403
        assert _gw_post(gw_port, "/model/anthropic/v1/messages", {"x-api-key": k.gw_token("s_ant")},
                        {"model": "claude-opus-4-6", "messages": [{"role": "user", "content": "spoof"}]})[0] == 403
        assert len(mock.received) == before
        assert _gw_post(gw_port, "/model/anthropic/v1/messages", {"x-api-key": k.gw_token("s_ant")},
                        {"model": "claude-sonnet-4-6-20260514", "messages": [{"role": "user", "content": "ok"}]})[0] == 200
        assert len(mock.received) == before + 1

        # 6. Outage pause (429 + 500) on OpenAI & Gemini
        mock.mode = "429"
        assert _gw_post(gw_port, "/model/openai/v1/responses", {"Authorization": f"Bearer {k.gw_token('s_oai')}"},
                        {"model": "gpt-5.4", "input": "hi"})[0] == 429
        mock.mode = "500"
        assert _gw_post(gw_port, "/model/gemini/v1beta/models/gemini-2.5-pro:generateContent",
                        {"x-goog-api-key": k.gw_token("s_gem")}, {"contents": []})[0] == 500
        pauses = [e["body"] for e in k.log.events if e["kind"] == "meter.pause"]
        assert [(p["seat"], p["why"]) for p in pauses] == [("s_oai", "rate_limit"), ("s_gem", "outage")]

        # 7. Broken stream -> usd=None, held_usd retained, Exclude.cost_unknown
        mock.mode = "broken"
        spent_before = k.meter.spent["run"]["usd"]
        _gw_post(gw_port, "/model/openai/v1/responses", {"Authorization": f"Bearer {k.gw_token('s_oai')}"},
                 {"model": "gpt-5.4", "input": "x" * 16000, "stream": True})
        ch_brk = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert ch_brk["usd"] is None and ch_brk["incomplete"] is True and ch_brk["held_usd"] > 0
        assert k.meter.spent["run"]["usd"] == pytest.approx(spent_before + ch_brk["held_usd"], abs=1e-9)
        assert "cost_unknown" in lab.row(run_dir)["exclude"]

        # 8. OpenAI ChatGPT OAuth subscription signing (strips v1/, sets chatgpt-account-id)
        gw.subscription = True
        gw.env["CODEX_AUTH_JSON"] = _fake_codex_auth_json(3600)
        mock.mode = "ok"
        c, _ = _gw_post(gw_port, "/model/openai/v1/responses", {"Authorization": f"Bearer {k.gw_token('s_oai')}"},
                        {"model": "gpt-5.4", "input": "sub"})
        assert c == 200
        up_sub = mock.received[-1]
        assert up_sub["path"] == "/responses"  # v1/ stripped for ChatGPT Codex endpoint
        assert up_sub["headers"].get("chatgpt-account-id") == "acct-test-123"
        assert up_sub["headers"].get("authorization", "").startswith("Bearer hdr.")
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        int_srv.shutdown()
        int_srv.server_close()
        k.close()
        mock.close()


def test_all_six_harnesses_drivers_and_preflight(tmp_path, monkeypatch):
    """All 6 harnesses registered, isolated configs/hooks, Codex SWARMORY_GW_TOKEN, DeepAgents ephemeral cache, preflight."""
    assert {h.name for h in HARNESSES} == {"claude-code", "codex", "pi", "deepagents", "antigravity", "command"}
    assert model_provider("gemini-2.5-pro") == "google"
    assert model_provider("google/gemini-2.5-flash") == "google"
    assert model_provider("gpt-5.4") == "openai"

    monkeypatch.setenv("HOME", str(tmp_path))
    llm = Endpoint("http://front:8080/r/r1/model", "s1.1.gw")

    # Codex: SWARMORY_GW_TOKEN (never SWARMORY_TOKEN), config.toml, hooks toggle, flags, signin
    codex = get_harness("codex")
    assert codex.providers == ("openai",) and codex.can_resume and codex.hooks
    assert codex.env(llm) == {"SWARMORY_GW_TOKEN": "s1.1.gw"}
    codex.prepare(str(tmp_path), llm, model="gpt-5.4", hooks_midturn=True)
    cfg = (tmp_path / ".codex" / "config.toml").read_text()
    assert 'env_key = "SWARMORY_GW_TOKEN"' in cfg and "project_doc_max_bytes = 0" in cfg and "supports_websockets = false" in cfg
    assert "PostToolUse" in json.loads((tmp_path / ".codex" / "hooks.json").read_text())["hooks"]
    codex.prepare(str(tmp_path), llm, model="gpt-5.4", hooks_midturn=False)
    assert json.loads((tmp_path / ".codex" / "hooks.json").read_text()) == {}
    cmd = codex.command("hi", True, "gpt-5.4", [])
    assert "--dangerously-bypass-hook-trust" in cmd and "resume" in cmd and "--last" in cmd
    login = codex.signin(_fake_codex_auth_json(3600))
    assert login is not None and login.upstream == "https://chatgpt.com/backend-api/codex"
    hdrs, pth = login.sign({}, "v1/responses")
    assert pth == "responses" and hdrs["chatgpt-account-id"] == "acct-test-123"

    # pi: multi-provider + tool_result extension toggle + models.json
    pi = get_harness("pi")
    assert pi.providers == ("anthropic", "openai", "google")
    pi.prepare(str(tmp_path), llm, model="google/gemini-2.5-pro",
               meta={"max_input_tokens": 1000000, "supports_reasoning": True}, hooks_midturn=True)
    assert (tmp_path / ".pi" / "agent" / "extensions" / "swarmory.ts").is_file()
    mjson = json.loads((tmp_path / ".pi" / "agent" / "models.json").read_text())
    assert mjson["providers"]["google"]["api"] == "google-generative-ai"
    pi.prepare(str(tmp_path), llm, model="anthropic/claude-sonnet-4-6", meta={"supports_reasoning": True}, hooks_midturn=False)
    assert not (tmp_path / ".pi" / "agent" / "extensions" / "swarmory.ts").exists()
    mjson_a = json.loads((tmp_path / ".pi" / "agent" / "models.json").read_text())
    assert "reasoning" not in mjson_a["providers"]["anthropic"]["models"][0]

    # DeepAgents: ephemeral per-box UV_CACHE_DIR under seat HOME + hooks toggle
    da = get_harness("deepagents")
    assert da.providers == ("anthropic", "openai", "google")
    da_env = da.env(llm)
    assert Path(da_env["UV_CACHE_DIR"]).is_relative_to(tmp_path)
    da.prepare(str(tmp_path), llm, model="openai/gpt-5.4", hooks_midturn=True)
    assert (tmp_path / ".deepagents" / "hooks_enabled").is_file()
    da.prepare(str(tmp_path), llm, model="openai/gpt-5.4", hooks_midturn=False)
    assert not (tmp_path / ".deepagents" / "hooks_enabled").exists()

    # Antigravity: ("google",), PreInvocation hook toggle
    agy = get_harness("antigravity")
    assert agy.providers == ("google",)
    agy.prepare(str(tmp_path), llm, model="gemini-2.5-pro", hooks_midturn=True)
    assert "PreInvocation" in json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text())["swarmory"]
    agy.prepare(str(tmp_path), llm, model="gemini-2.5-pro", hooks_midturn=False)
    assert json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text()) == {}

    # Command: can_resume=False, hooks=False, providers=()
    cmd_h = get_harness("command")
    assert cmd_h.can_resume is False and cmd_h.hooks is False and cmd_h.providers == ()
    custom = get_harness("command", {"run": "mycli --model {model_id} {prompt}"})
    assert custom.command("hello", False, "openai/gpt-5.4", []) == ["mycli", "--model", "gpt-5.4", "hello"]

    # Preflight provider compatibility & capability enforcement across all 6 harnesses
    preflight({"tick": {"driver": "wall"}, "seat": [
        {"name": "a", "harness": "codex", "model": "gpt-5.4"},
        {"name": "b", "harness": "antigravity", "model": "gemini-2.5-pro"},
        {"name": "c", "harness": "pi", "model": "google/gemini-2.5-pro"},
        {"name": "d", "harness": "deepagents", "model": "anthropic/claude-sonnet-4-6"},
        {"name": "e", "harness": "command"},
    ]})
    for bad_seat in (
        {"name": "x", "harness": "codex", "model": "claude-sonnet-4-6"},
        {"name": "x", "harness": "antigravity", "model": "gpt-5.4"},
        {"name": "x", "harness": "claude-code", "model": "gemini-2.5-pro"},
    ):
        with pytest.raises(PreflightError):
            preflight({"tick": {"driver": "wall"}, "seat": [bad_seat]})
    with pytest.raises(PreflightError):
        preflight({"tick": {"driver": "wall"}, "hooks_midturn": True, "seat": [{"name": "e", "harness": "command"}]})
    with pytest.raises(PreflightError):
        preflight({"tick": {"driver": "wall"}, "resume": True, "seat": [{"name": "e", "harness": "command"}]})


def test_git_http_basic_auth_challenge_and_accept(tmp_path):
    """Unauthenticated /git/ returns 401 Basic challenge so git invokes credential helper; Basic token succeeds."""
    import base64
    from swarmory.launcher import Server
    design_dir = tmp_path / "design"
    design_dir.mkdir()
    (design_dir / "design.toml").write_text("")
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [{"name": "s1", "group": "g1", "harness": "codex", "model": "gpt-5.4"}],
        "plugin": [{"use": "board"}],
    }
    run_dir, state_dir = tmp_path / "run", tmp_path / "state"
    lab.prepare(run_dir, GOLF, design_dir, design=design, budget={"usd": 1.0, "ticks": 2},
                state_dir=state_dir, box_kind="process")
    k = Kernel(run_dir)
    pub = Server(("127.0.0.1", 0), Handler)
    pub.kernel, pub.internal = k, False
    t = threading.Thread(target=pub.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", pub.server_address[1], timeout=10)
        conn.request("GET", "/git/info/refs?service=git-upload-pack")
        r1 = conn.getresponse()
        r1.read()
        assert r1.status == 401
        assert "Basic" in (r1.getheader("WWW-Authenticate") or "")
        conn.close()

        creds = base64.b64encode(f"swarmory:{k.door_token('s1')}".encode()).decode()
        conn = http.client.HTTPConnection("127.0.0.1", pub.server_address[1], timeout=10)
        conn.request("GET", "/git/info/refs?service=git-upload-pack", headers={"Authorization": f"Basic {creds}"})
        r2 = conn.getresponse()
        body = r2.read()
        assert r2.status == 200 and b"git-upload-pack" in body
        conn.close()
    finally:
        pub.shutdown()
        pub.server_close()
        k.close()


def test_step7_audit_regressions(tmp_path, monkeypatch):
    """Regressions: plan-vs-prepare cid parity, Command spec + clean setup env, strict snapshot pricing + Gemini ?key=, bare pi/deepagents, driver_ast."""
    from swarmory.gateway_routes import GeminiRoute
    from swarmory.launcher import Launcher
    from swarmory.pricing import is_model_snapshot, price_usage
    from swarmory.worker import Worker

    # 1. plan()/condition() and prepare() produce identical cid for real models with budget.usd
    ddir = tmp_path / "d_cid"
    ddir.mkdir()
    (ddir / "design.toml").write_text(
        '[tick]\ndriver = "lockstep"\n'
        '[[group]]\nname = "g1"\nline = "main"\n'
        '[[seat]]\nname = "a1"\ngroup = "g1"\nharness = "claude-code"\nmodel = "claude-sonnet-4-6"\n'
        '[[plugin]]\nuse = "board"\n'
    )
    exp_toml = tmp_path / "experiment.toml"
    exp_toml.write_text(
        f'question = "cid parity"\nmission = "{GOLF}"\nreplicates = 1\nseconds = 60\n'
        '[budget]\nusd = 2.0\nticks = 5\n'
        '[arms.arm]\ndesign = "d_cid"\n'
    )
    planned = lab.plan(exp_toml)
    run_dir = tmp_path / "run_cid"
    lab.prepare(run_dir, GOLF, ddir, budget={"usd": 2.0, "ticks": 5}, seconds=60, state_dir=tmp_path / "st_cid")
    boot = json.loads((run_dir / "boot.json").read_text())
    assert boot["cid"] == planned[0]["cid"], "plan() and prepare() must compute identical cid with budget.usd"

    # 2. Command harness spec forwarded from Launcher to Worker + setup subprocess env stripped of worker secrets
    monkeypatch.setenv("HOME", str(tmp_path / "cmd_home"))
    (tmp_path / "cmd_home").mkdir()
    d_cmd = tmp_path / "d_cmd"
    d_cmd.mkdir()
    (d_cmd / "design.toml").write_text("")
    setup_out = tmp_path / "setup_env.txt"
    cmd_design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [{
            "name": "c1", "group": "g1", "harness": "command",
            "run": "echo {model_id} {prompt}", "resume": "echo resume {prompt}",
            "setup": f"env > {setup_out}",
        }],
        "plugin": [{"use": "board"}],
    }
    cmd_run = tmp_path / "run_cmd"
    lab.prepare(cmd_run, GOLF, d_cmd, design=cmd_design, state_dir=tmp_path / "st_cmd")
    k = Kernel(cmd_run)
    try:
        k.url = "http://127.0.0.1:1"
        _, senv, _ = Launcher(k).build_seat_env(k.boxes["c1"])
        assert "SWARMORY_HARNESS_SPEC" in senv
        w = Worker(env=senv, box=type("B", (), {"url": "http://127.0.0.1:1"})())
        assert w.harness.run == "echo {model_id} {prompt}" and w.harness.can_resume is True
        assert w.harness.command("go", False, "openai/gpt-5.4", []) == ["echo", "gpt-5.4", "go"]
        monkeypatch.setenv("SWARMORY_GW_TOKEN", "leak-gw")
        monkeypatch.setenv("SWARMORY_TOKEN", "leak-door")
        monkeypatch.setenv("PYTHONPATH", "/leak/py")
        w.harness.prepare(str(tmp_path), Endpoint("http://gw/model", "gw.tok"), model="openai/gpt-5.4")
        dumped = setup_out.read_text()
        assert "SWARMORY_GW_TOKEN=" not in dumped and "SWARMORY_TOKEN=" not in dumped and "PYTHONPATH=" not in dumped
    finally:
        k.close()

    # 3. Strict snapshot matching (gpt-5.4-mini must NOT fall back to gpt-5.4) + Gemini ?key= stripped
    assert is_model_snapshot("claude-haiku-4-5-20251001", "claude-haiku-4-5")
    assert is_model_snapshot("gpt-5.4-2026-03-05", "gpt-5.4")
    assert is_model_snapshot("gemini-2.5-pro-001", "gemini-2.5-pro")
    assert not is_model_snapshot("gpt-5.4-mini", "gpt-5.4")
    assert not is_model_snapshot("gpt-5-codex", "gpt-5")
    prices_only_54 = {"gpt-5.4": {"input_cost_per_token": 2.5e-6, "output_cost_per_token": 15e-6}}
    assert price_usage(prices_only_54, "gpt-5.4-mini", {"input": 100, "output": 10}, asked_model="gpt-5.4") is None
    assert price_usage(prices_only_54, "gpt-5.4-2026-03-05", {"input": 100, "output": 10}, asked_model="gpt-5.4") is not None
    gem = GeminiRoute()
    _, hdrs, up_path = gem.forward("v1beta/models/*:streamGenerateContent", {"contents": []}, {},
                                   "v1beta/models/gemini-2.5-pro:streamGenerateContent", "alt=sse&key=seat-override",
                                   True, lambda h, p: ({**h, "x-goog-api-key": "real-key"}, p))
    assert up_path == "v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    assert "key=" not in up_path and hdrs["x-goog-api-key"] == "real-key"

    # 4. Bare model names on pi (gpt-5.4 -> openai, gemini-2.5-pro -> google) + deepagents_session.py in driver_ast
    pi_home = tmp_path / "pi_home"
    pi_home.mkdir()
    monkeypatch.setenv("HOME", str(pi_home))
    pi = get_harness("pi")
    pi.prepare(str(pi_home), Endpoint("http://front/model", "tok"), model="gpt-5.4")
    mjson = json.loads((pi_home / ".pi" / "agent" / "models.json").read_text())
    assert "openai" in mjson["providers"] and mjson["providers"]["openai"]["api"] == "openai-responses"
    assert "--model" in pi.command("hi", False, "gpt-5.4", []) and "openai/gpt-5.4" in pi.command("hi", False, "gpt-5.4", [])

    prov_da = lab.collect_provenance({"seat": [{"name": "d1", "harness": "deepagents", "model": "gpt-5.4"}]})
    expected_da = lab._hash_paths_ast([
        lab.SWARMORY_DIR / "harness" / "deepagents.py",
        lab.SWARMORY_DIR / "harness" / "deepagents_session.py",
    ])
    assert prov_da["driver_ast"]["d1"] == expected_da

    # 5. Live-run regressions: sealed OpenAI v1/responses forces store=False (blocks server-side persistence + satisfies ChatGPT Codex)
    from swarmory.gateway_routes import OpenAIRoute
    oai = OpenAIRoute()
    out_b, _, _ = oai.forward("v1/responses", {"model": "gpt-5.4", "input": "hi", "store": True, "previous_response_id": "r1"},
                              {}, "v1/responses", "", True, lambda h, p: (h, p))
    out_d = json.loads(out_b)
    assert out_d["store"] is False and "previous_response_id" not in out_d

    # 6. Live-run regression: cli `swarmory submit` is non-blocking under lockstep (prevents tick-boundary deadlock)
    from swarmory import cli
    seen_wait = []
    class _FakeSubmitBox:
        name = "s1"
        def git(self, repo, *args, **kw):
            return "a" * 40 if "rev-parse" in args else ""
        def submit(self, sha, target, expect, note, key=None, wait=True):
            seen_wait.append(wait)
            return {"attempt": "s1-1"}
    monkeypatch.setattr(cli, "Box", _FakeSubmitBox)
    monkeypatch.setenv("SWARMORY_TICK_DRIVER", "lockstep")
    cli.main(["submit", "golf"])
    monkeypatch.setenv("SWARMORY_TICK_DRIVER", "wall")
    cli.main(["submit", "golf"])
    assert seen_wait == [False, True]

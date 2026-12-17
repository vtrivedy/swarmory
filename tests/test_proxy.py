from __future__ import annotations

import asyncio, base64, gzip, json, os, stat, time
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse

from swarmory.core import OverBudget, Refusal, Runtime
from swarmory.proxy import (
    FALLBACK_PRICES, HttpMeter, InProcessMeter, OAuthError, OAuthManager,
    OAuthNonRefreshableError, OAuthRefreshError, ProxyServer, UsageExtractor,
    create_app, estimate_usd, load_pricing_catalog,
    model_provider, mount_proxy, price_usage, resolve_codex_auth,
    resolve_max_oauth_agents, split_model, strip_provider,
)
from swarmory.server import create_app as create_server_app

TEST_PRICES: dict[str, dict[str, Any]] = {
    "claude-sonnet-4-6": {
        "input_cost_per_token": 3e-6, "output_cost_per_token": 15e-6,
        "cache_read_input_token_cost": 0.3e-6, "cache_creation_input_token_cost": 3.75e-6,
        "cache_creation_input_token_cost_above_1hr": 6e-6, "input_cost_per_token_above_200k_tokens": 6e-6,
        "output_cost_per_token_above_200k_tokens": 22.5e-6, "web_search_cost_per_request": 0.01,
    },
    "gpt-5.4": {"input_cost_per_token": 2.5e-6, "output_cost_per_token": 15e-6, "cache_read_input_token_cost": 0.25e-6},
    "gpt-5.4-mini": {"input_cost_per_token": 0.75e-6, "output_cost_per_token": 4.5e-6, "cache_read_input_token_cost": 0.075e-6},
    "gemini-2.5-pro": {"input_cost_per_token": 1.25e-6, "output_cost_per_token": 10e-6, "cache_read_input_token_cost": 0.125e-6},
    "gemini-2.5-flash": {"input_cost_per_token": 0.3e-6, "output_cost_per_token": 2.5e-6, "cache_read_input_token_cost": 0.03e-6},
}


def _jwt(exp: float) -> str:
    b64 = lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'HS256'})}.{b64({'exp': int(exp)})}.sig"


class _AsyncBytes(httpx.AsyncByteStream):
    def __init__(self, agen): self._agen = agen
    async def __aiter__(self):
        async for chunk in self._agen: yield chunk
    async def aclose(self) -> None: await self._agen.aclose()


def _sse(*chunks: bytes, sleep_after: float = 0.0, ready: asyncio.Event | None = None) -> httpx.Response:
    async def gen():
        for chunk in chunks:
            yield chunk
            await asyncio.sleep(0)
        if ready is not None:
            ready.set()
        if sleep_after > 0:
            await asyncio.sleep(sleep_after)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_AsyncBytes(gen()))


class FakeInternal:
    def __init__(
        self,
        *,
        run_id: str = "run-1",
        proxy_auth: str = "px-secret",
        agents: list[dict[str, Any]] | None = None,
        no_web: bool = False,
        prices: dict[str, dict[str, Any]] | None = None,
        limits: dict[str, Any] | None = None,
    ):
        self.run_id, self.proxy_auth = run_id, proxy_auth
        self.agents = agents or [
            {"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"},
            {"name": "a2", "team": "t1", "model": "openai/gpt-5.4", "harness": "codex"},
            {"name": "a4", "team": "t1", "model": "google/gemini-2.5-pro", "harness": "agy"},
            {"name": "a5", "team": "t1", "model": "openai/Qwen/Qwen3-Coder-30B-A3B-Instruct", "harness": "codex"},
        ]
        self.no_web = no_web
        self.prices = TEST_PRICES if prices is None else prices
        self.limits = limits or {}
        self.holds: dict[str, dict[str, Any]] = {}
        self.hold_log: list[dict[str, Any]] = []
        self.charges: list[dict[str, Any]] = []
        self.pauses: list[dict[str, Any]] = []
        self.turns: dict[str, int] = {}
        self.boot_calls = 0

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") != f"Bearer {self.proxy_auth}":
            return httpx.Response(403, json={"error": "forbidden"})
        if req.url.path == "/internal/boot":
            self.boot_calls += 1
            return httpx.Response(200, json={
                "run_id": self.run_id, "config_hash": "cfg",
                "prices": self.prices, "no_web": self.no_web, "limits": self.limits,
            })
        b = json.loads(req.content)
        if req.url.path == "/internal/hold":
            agent = (b.get("token") or "").split(".", 1)[0] if "." in (b.get("token") or "") else ""
            info = next((a for a in self.agents if a["name"] == agent), None)
            if info is None:
                return httpx.Response(403, json={"error": "invalid token"})
            if b.get("check_only"):
                return httpx.Response(200, json={"ok": True, "agent": agent, "team": info.get("team"), "model": info.get("model")})
            call_id = b["call_id"]
            self.turns[agent] = self.turns.get(agent, 0) + 1
            self.holds[call_id] = b
            self.hold_log.append(b)
            return httpx.Response(200, json={
                "ok": True, "call_id": call_id, "agent": agent, "team": info.get("team"),
                "harness": info.get("harness"),
                "harness_count": sum(a.get("harness") == info.get("harness") for a in self.agents),
                "model": info.get("model"), "turn": self.turns[agent], "est_usd": b.get("est_usd", 0.0),
            })
        if req.url.path == "/internal/charge":
            self.holds.pop(b.get("call_id", ""), None)
            self.charges.append(b)
            return httpx.Response(200, json={"ok": True, "seq": len(self.charges), "call_id": b.get("call_id"), "usd": b.get("usd"), "tokens": b.get("tokens", 0)})
        if req.url.path == "/internal/pause":
            self.holds.pop(b.get("release_call_id", ""), None)
            self.pauses.append(b)
            return httpx.Response(200, json={"ok": True, "seq": len(self.pauses), "agent": b.get("agent")})
        return httpx.Response(404, json={"error": "not_found"})


def _make_proxy(internal: FakeInternal, upstream_handler, *, env: dict[str, str] | None = None, **kw: Any) -> tuple[ProxyServer, Starlette]:
    proxy = ProxyServer(
        env={"ANTHROPIC_API_KEY": "sk-ant-real", "OPENAI_API_KEY": "sk-oai-real", "GEMINI_API_KEY": "gem-real", **(env or {})},
        runs={internal.run_id: ("http://internal.test", internal.proxy_auth)}, default_run=internal.run_id,
        upstream_transport=httpx.MockTransport(upstream_handler), internal_transport=httpx.MockTransport(internal.handle), **kw,
    )
    return proxy, create_app(proxy)


def _client(app: Starlette) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test")


def test_model_splitting_and_static_pricing():
    assert split_model("Qwen/Qwen3-Coder-30B-A3B-Instruct") == (None, "Qwen/Qwen3-Coder-30B-A3B-Instruct")
    assert strip_provider("Qwen/Qwen3-Coder-30B-A3B-Instruct") == "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert split_model("openai/Qwen/Qwen3-Coder-30B-A3B-Instruct") == ("openai", "Qwen/Qwen3-Coder-30B-A3B-Instruct")
    assert (model_provider("gemini/gemini-2.5-pro"), model_provider("claude-sonnet-4-6"), model_provider("gpt-5.4-mini")) == ("google", "anthropic", "openai")

    catalog = load_pricing_catalog({"custom-model": {"input_cost_per_token": 1e-6, "output_cost_per_token": 4e-6}})
    assert "claude-sonnet-4-6" in catalog and "claude-sonnet-4-6" in FALLBACK_PRICES
    assert price_usage(catalog, "custom-model", {"input": 1000, "output": 500}) == pytest.approx(0.003, abs=1e-8)

    usd = price_usage(TEST_PRICES, "claude-sonnet-4-6-20260501", {"input": 1000, "cached": 2000, "written": 300, "written_1h": 200, "output": 400, "web_searches": 3}, asked_model="anthropic/claude-sonnet-4-6")
    assert usd == pytest.approx(1000 * 3e-6 + 2000 * 0.3e-6 + 300 * 3.75e-6 + 200 * 6e-6 + 400 * 15e-6 + 3 * 0.01, abs=1e-8)
    assert price_usage(TEST_PRICES, "claude-sonnet-4-6", {"input": 210_000, "output": 1000}) == pytest.approx(210_000 * 6e-6 + 1000 * 22.5e-6, abs=1e-8)
    assert price_usage(TEST_PRICES, "gpt-5.4", {"input": 50_000, "output": 10_000}, self_hosted=True) == 0.0
    assert estimate_usd(TEST_PRICES, "gpt-5.4", 16000, self_hosted=True) == 0.0
    assert price_usage(TEST_PRICES, "unknown-model", {"input": 5000, "output": 1000}) is None
    assert estimate_usd(TEST_PRICES, "unknown-model", 16000) == 0.0


def test_usage_extractor_streaming_and_non_streaming():
    ant = UsageExtractor("anthropic", "text/event-stream")
    ant_s = (
        b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-sonnet-4-6-20260501","usage":'
        b'{"input_tokens":1200,"cache_read_input_tokens":4000,"cache_creation_input_tokens":500,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":300,"ephemeral_1h_input_tokens":200},"output_tokens":10}}}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":650,"server_tool_use":{"web_search_requests":2}}}\n\n'
    )
    for i in range(0, len(ant_s), 13): ant.feed(ant_s[i : i + 13])
    sa = ant.finish()
    assert (sa.model, sa.input, sa.cached, sa.written, sa.written_1h, sa.output, sa.web_searches, sa.completed) == ("claude-sonnet-4-6-20260501", 1200, 4000, 300, 200, 650, 2, True)

    oai = UsageExtractor("openai", "application/json")
    oai.feed(json.dumps({"model": "gpt-5.4", "choices": [{"finish_reason": "stop", "usage": {"prompt_tokens": 500, "cached_tokens": 200, "cache_write_tokens": 100, "completion_tokens": 80, "reasoning_tokens": 30}}]}).encode())
    so = oai.finish()
    assert (so.input, so.cached, so.written, so.output, so.reasoning, so.total_tokens) == (200, 200, 100, 80, 30, 580)

    gem = UsageExtractor("gemini", "application/json")
    gem_arr = json.dumps([
        {"modelVersion": "gemini-2.5-pro", "candidates": [{"content": {"parts": [{"text": 'a {b} "c"'}]}}], "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 20}},
        {"modelVersion": "gemini-2.5-pro", "candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 1000, "toolUsePromptTokenCount": 250, "cachedContentTokenCount": 300, "candidatesTokenCount": 120, "thoughtsTokenCount": 80}},
    ]).encode()
    half = len(gem_arr) // 2
    for i in range(0, half, 7): gem.feed(gem_arr[i : min(i + 7, half)])
    assert gem.summary.completed is False
    for i in range(half, len(gem_arr), 7): gem.feed(gem_arr[i : i + 7])
    sg = gem.finish()
    assert (sg.input, sg.cached, sg.output, sg.reasoning, sg.completed) == (950, 300, 200, 80, True)

    gb = UsageExtractor("gemini", "application/json")
    gb.feed(json.dumps({"modelVersion": "gemini-2.5-pro", "promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 250}}).encode())
    assert gb.finish().completed is True


@pytest.mark.asyncio
async def test_passthrough_zero_mutations_and_no_web_stripping():
    captured: list[dict[str, Any]] = []

    async def upstream(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        captured.append({"url": url, "headers": dict(req.headers), "body": json.loads(req.content)})
        if "chat/completions" in url:
            gz = gzip.compress(b'data: {"model":"gpt-5.4","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n')
            return httpx.Response(200, headers={"content-type": "text/event-stream", "content-encoding": "gzip", "content-length": str(len(gz)), "x-up": "ok"}, content=gz)
        if "googleapis" in url:
            return httpx.Response(200, json={"modelVersion": "gemini-2.5-pro", "candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20}})
        if "openai.com" in url:
            return httpx.Response(200, json={"model": "gpt-5.4", "status": "completed", "usage": {"input_tokens": 50, "output_tokens": 10}})
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "stop_reason": "end_turn", "usage": {"input_tokens": 100, "output_tokens": 50}})

    req_ant = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 64,
        "tools": [
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "bash_20250124", "name": "bash"},
            {"type": "computer_20250124", "name": "computer"},
            {"name": "WebSearch", "input_schema": {"type": "object"}},
            {"name": "WebFetch", "input_schema": {"type": "object"}},
            {"name": "Bash", "input_schema": {"type": "object"}},
            {"name": "edit_file", "input_schema": {"type": "object"}},
        ],
        "mcp_servers": [{"name": "docs", "url": "https://example.invalid/mcp"}],
        "custom_flag": {"nested": True},
    }
    p1, app1 = _make_proxy(FakeInternal(no_web=False), upstream, env={"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "google-fallback-key"})
    async with _client(app1) as c:
        assert (await c.get("/healthz")).json() == {"ok": True}
        assert (await c.get("/svc/anything/v1/x", headers={"authorization": "Bearer a1.s1.sig"})).status_code == 404
        assert (await c.get("/anthropic/v1/models", headers={"x-api-key": "a1.s1.sig"})).json()["data"][0]["id"] == "claude-sonnet-4-6"
        assert (await c.post("/anthropic/v1/messages/count_tokens", headers={"x-api-key": "a1.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).json()["input_tokens"] >= 1
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig", "anthropic-beta": "web-search-2025-03-05,prompt-caching-2024-07-31", "cookie": "s=1", "x-trace": "keep"}, json=req_ant)).status_code == 200
        assert captured[-1]["body"] == req_ant and captured[-1]["headers"]["x-api-key"] == "sk-ant-real" and "cookie" not in captured[-1]["headers"] and captured[-1]["headers"]["x-trace"] == "keep"

        ro_s = await c.post("/openai/v1/chat/completions", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}], "stream": True})
        assert ro_s.status_code == 200 and "content-encoding" not in {k.lower() for k in ro_s.headers} and ro_s.headers.get("x-up") == "ok" and captured[-1]["body"]["stream_options"] == {"include_usage": True}
        assert (await c.post("/openai/v1/chat/completions", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}], "stream": False})).status_code == 200 and "stream_options" not in captured[-1]["body"]
        assert (await c.post("/openai/v1/responses", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "input": "hi", "store": True})).status_code == 200 and captured[-1]["body"]["store"] is True

        assert (await c.post("/gemini/v1beta/models/gemini-2.5-pro:streamGenerateContent?key=a4.s1.sig&alt=sse", json={"contents": [{"parts": [{"text": "hi"}]}]})).status_code == 200
        assert "key=" not in captured[-1]["url"] and "alt=sse" in captured[-1]["url"] and captured[-1]["headers"]["x-goog-api-key"] == "google-fallback-key"
    await p1.aclose()

    # no_web=True strips hosted tools, mcp_servers, non-cache Anthropic betas, and forces store=False on OpenAI responses.
    p2, app2 = _make_proxy(FakeInternal(no_web=True), upstream)
    async with _client(app2) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig", "anthropic-beta": "prompt-caching-2024-07-31,web-search-2025-03-05,mcp-client-2025-04-04"}, json=req_ant)).status_code == 200
        assert [t["name"] for t in captured[-1]["body"]["tools"]] == ["Bash", "edit_file"]
        assert "mcp_servers" not in captured[-1]["body"]
        assert captured[-1]["headers"]["anthropic-beta"] == "prompt-caching-2024-07-31"
        assert (await c.post("/openai/v1/responses", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "input": "hi", "store": True})).status_code == 200
        assert captured[-1]["body"]["store"] is False
        assert (await c.post("/openai/v1/chat/completions", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}], "store": True})).status_code == 200
        assert "store" not in captured[-1]["body"]
        assert (await c.post("/gemini/v1beta/models/gemini-2.5-pro:generateContent", headers={"x-goog-api-key": "a4.s1.sig"}, json={"contents": [{"parts": [{"text": "hi"}]}], "tools": [{"googleSearch": {}, "urlContext": {}}, {"functionDeclarations": [{"name": "edit_file"}]}]})).status_code == 200
        assert captured[-1]["body"]["tools"] == [{"functionDeclarations": [{"name": "edit_file"}]}] and captured[-1]["headers"]["x-goog-api-key"] == "gem-real"
    await p2.aclose()

    # Anthropic OAuth under no_web=True MUST preserve oauth-2025-04-20 beta header.
    p4, app4 = _make_proxy(FakeInternal(no_web=True), upstream, env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-live"}, subscription=True)
    async with _client(app4) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig", "anthropic-beta": "prompt-caching-2024-07-31,web-search-2025-03-05"}, json=req_ant)).status_code == 200
        betas = captured[-1]["headers"]["anthropic-beta"].split(",")
        assert "oauth-2025-04-20" in betas and "prompt-caching-2024-07-31" in betas and "web-search-2025-03-05" not in betas
    await p4.aclose()


@pytest.mark.asyncio
async def test_colocated_inprocess_meter_and_mount_proxy(tmp_path: Path):
    rt = Runtime(
        tmp_path / "run-inproc",
        {
            "run_id": "local-co",
            "agents": [
                {"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"},
                {"name": "a2", "team": "t1", "model": "openai/gpt-5.4", "harness": "codex"},
                {"name": "a4", "team": "t1", "model": "google/gemini-2.5-pro", "harness": "agy"},
            ],
            "budget": {"usd": 0.045},
            "prices": TEST_PRICES,
        },
        {"secret": "s3cr3t", "op": "op", "view": "view", "proxy": "px"},
    )
    seen: list[str] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if "anthropic" in str(req.url):
            return _sse(
                b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6","usage":{"input_tokens":1000}}}\n\n',
                b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":500,"server_tool_use":{"web_search_requests":1}}}\n\n',
            )
        if "googleapis" in str(req.url):
            return httpx.Response(200, json={"modelVersion": "gemini-2.5-pro", "candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20}})
        return httpx.Response(200, json={"model": "gpt-5.4", "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 20}})

    proxy = ProxyServer(
        env={"ANTHROPIC_API_KEY": "sk-ant", "OPENAI_API_KEY": "sk-oai", "GEMINI_API_KEY": "sk-gem"},
        meter=InProcessMeter(rt),
        upstream_transport=httpx.MockTransport(upstream),
    )
    assert proxy._internal_client is None  # zero HTTP client created for InProcessMeter
    app = mount_proxy(create_server_app(rt), proxy)
    try:
        async with _client(app) as c:
            # Coordinator routes still work on the same Starlette app.
            assert (await c.get("/healthz")).json()["run_id"] == "local-co"
            # Forged token returns 403 via InProcessMeter (Refusal -> 403).
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.1.bad"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 403
            # Model mismatch returns 403 via InProcessMeter.
            assert (await c.post("/openai/v1/responses", headers={"authorization": f"Bearer {rt.proxy_token('a1')}"}, json={"model": "gpt-5.4", "input": "hi"})).status_code == 403
            # Valid Anthropic, OpenAI, and Gemini routes all work in-process; legacy route prefixes return 404.
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}], "stream": True})).status_code == 200
            assert (await c.post("/openai/v1/responses", headers={"authorization": f"Bearer {rt.proxy_token('a2')}"}, json={"model": "gpt-5.4", "input": "hi"})).status_code == 200
            assert (await c.post("/gemini/v1beta/models/gemini-2.5-pro:generateContent", headers={"x-goog-api-key": rt.proxy_token("a4")}, json={"contents": [{"parts": [{"text": "hi"}]}]})).status_code == 200
            assert (await c.post("/model/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "legacy"}]})).status_code == 404
            assert (await c.post("/google/v1beta/models/gemini-2.5-pro:generateContent", headers={"x-goog-api-key": rt.proxy_token("a4")}, json={"contents": [{"parts": [{"text": "legacy"}]}]})).status_code == 404
            assert (await c.post("/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "legacy"}]})).status_code == 404
            # Budget exceeded (0.0205 + 0.00055 + 0.000325 < 0.025, one more Anthropic call pushes over or triggers 402).
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "again"}], "stream": True})).status_code == 200
            r_over = await c.post("/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "over"}]})
            assert r_over.status_code == 402 and r_over.headers.get("x-swarmory-reason") == "budget_exceeded"
        assert len(seen) == 4 and len(rt.budgets.holds) == 0
    finally:
        await proxy.aclose()
        rt.close()


@pytest.mark.asyncio
async def test_http_meter_standalone_create_app(tmp_path: Path):
    rt = Runtime(
        tmp_path / "run-http",
        {"run_id": "cloud-run", "agents": [{"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"}], "budget": {"usd": 1.0}, "prices": TEST_PRICES},
        {"secret": "s", "op": "op", "view": "v", "proxy": "px-cloud"},
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_server_app(rt))) as internal_client:
        meter = HttpMeter("http://coord.internal", "px-cloud", internal_client)
        proxy = ProxyServer(
            env={"ANTHROPIC_API_KEY": "sk-ant"},
            meter=meter,
            default_run="cloud-run",
            upstream_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"model": "claude-sonnet-4-6", "stop_reason": "end_turn", "usage": {"input_tokens": 500, "output_tokens": 100}})),
        )
        try:
            async with _client(create_app(proxy)) as c:
                r = await c.post("/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
                assert r.status_code == 200
            assert rt.view().spent("agent/a1", "tokens") == 600
        finally:
            await proxy.aclose()
            rt.close()


@pytest.mark.asyncio
async def test_unpriced_and_self_hosted_upstream_proxy(tmp_path: Path):
    captured: list[dict[str, Any]] = []

    async def upstream(req: httpx.Request) -> httpx.Response:
        captured.append({"url": str(req.url), "headers": dict(req.headers)})
        if "anthropic" in str(req.url):
            return httpx.Response(200, json={"model": "claude-unreleased-99", "stop_reason": "end_turn", "usage": {"input_tokens": 500, "output_tokens": 200}})
        return _sse(
            b'data: {"model":"Qwen/Qwen3-Coder-30B-A3B-Instruct","choices":[{"delta":{"content":"hello "}}]}\n\n',
            b'data: {"model":"Qwen/Qwen3-Coder-30B-A3B-Instruct","choices":[{"delta":{"content":"world"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10000,"completion_tokens":2000}}\n\ndata: [DONE]\n\n',
        )

    int_u = FakeInternal(agents=[{"name": "a1", "team": "t1", "model": "anthropic/claude-unreleased-99", "harness": "claude-code"}])
    pu, appu = _make_proxy(int_u, upstream)
    async with _client(appu) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig"}, json={"model": "claude-unreleased-99", "messages": [{"role": "user", "content": "hi"}]})).status_code == 200
    assert int_u.charges[-1]["usd"] is None and int_u.charges[-1]["unpriced"] is True and int_u.charges[-1]["tokens"] == 700
    await pu.aclose()

    rec_dir, int_sh = tmp_path / "llm_calls", FakeInternal()
    psh, appsh = _make_proxy(int_sh, upstream, upstream_proxy="http://local-vllm.test:8000", record_llm_dir=rec_dir)
    async with _client(appsh) as c:
        assert (await c.post("/openai/v1/chat/completions", headers={"authorization": "Bearer a5.s1.sig"}, json={"model": "Qwen/Qwen3-Coder-30B-A3B-Instruct", "messages": [{"role": "user", "content": "hi"}], "stream": True})).status_code == 200
    assert captured[-1]["url"] == "http://local-vllm.test:8000/v1/chat/completions" and "authorization" not in captured[-1]["headers"]
    assert int_sh.charges[-1]["usd"] == 0.0 and int_sh.charges[-1]["unpriced"] is False and int_sh.charges[-1]["tokens"] == 12000
    row = json.loads((rec_dir / "a5.jsonl").read_text().strip())
    assert row["usd"] == 0.0 and row["response"]["text"] == "hello world" and row["finish_reason"] == "stop"
    await psh.aclose()

    pk, appk = _make_proxy(FakeInternal(), upstream, env={"SWARMORY_UPSTREAM_PROXY_KEY": "up-key"}, upstream_proxy="http://local-vllm.test:8000")
    async with _client(appk) as c:
        assert (await c.post("/openai/v1/chat/completions", headers={"authorization": "Bearer a5.s1.sig"}, json={"model": "Qwen/Qwen3-Coder-30B-A3B-Instruct", "messages": [{"role": "user", "content": "hi"}]})).status_code == 200
    assert captured[-1]["headers"]["authorization"] == "Bearer up-key"
    await pk.aclose()


@pytest.mark.asyncio
async def test_budget_402_vs_rate_limit_429_and_unauth_rejection(tmp_path: Path):
    rt = Runtime(tmp_path / "run-bud", {"run_id": "e2e-run", "agents": [{"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"}], "budget": {"usd": 0.02}, "prices": TEST_PRICES}, {"secret": "s3cr3t", "op": "op", "view": "view", "proxy": "px"})
    tok = rt.proxy_token("a1")
    ok_sse = lambda _r: _sse(
        b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6","usage":{"input_tokens":1000}}}\n\n',
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":500,"server_tool_use":{"web_search_requests":1}}}\n\n',
    )
    p = ProxyServer(env={"ANTHROPIC_API_KEY": "sk-ant"}, runs={"e2e-run": ("http://core.local", "px")}, default_run="e2e-run", upstream_transport=httpx.MockTransport(ok_sse), internal_transport=httpx.ASGITransport(app=create_server_app(rt)))
    async with _client(create_app(p)) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": tok}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}], "stream": True})).status_code == 200
        assert rt.view().spent("run", "usd") == pytest.approx(0.0205, abs=1e-8) and rt.view().spent("agent/a1", "tokens") == 1500
        r2 = await c.post("/anthropic/v1/messages", headers={"x-api-key": tok}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "again"}], "stream": True})
        assert r2.status_code == 402 and r2.headers.get("x-swarmory-reason") == "budget_exceeded" and r2.json()["error"]["type"] == "budget_exceeded" and rt.budgets.paused_wait("a1") == 0.0
    await p.aclose(); rt.close()

    rate_up = lambda req: httpx.Response(429, headers=({} if req.headers.get("x-no-ra") == "1" else {"retry-after": "3"}), json={"error": "rate limit"})
    int_a, int_b = FakeInternal(run_id="run-A"), FakeInternal(run_id="run-B")
    p_rl = ProxyServer(env={"ANTHROPIC_API_KEY": "sk-ant"}, runs={"run-A": ("http://a.test", int_a.proxy_auth), "run-B": ("http://b.test", int_b.proxy_auth)}, outage_base_s=60.0, upstream_transport=httpx.MockTransport(rate_up), internal_transport=httpx.MockTransport(lambda req: int_a.handle(req) if "a.test" in str(req.url) else int_b.handle(req)))
    async with _client(create_app(p_rl)) as c:
        for _ in range(2):
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig", "x-swarmory-run": "run-A"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 429
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig", "x-swarmory-run": "run-B", "x-no-ra": "1"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 429
    assert [x["seconds"] for x in int_a.pauses] == [pytest.approx(3.0, abs=0.1), pytest.approx(3.0, abs=0.1)]
    assert [x["seconds"] for x in int_b.pauses] == [pytest.approx(60.0, abs=0.1), pytest.approx(120.0, abs=0.1)]
    await p_rl.aclose()

    rt_sec = Runtime(tmp_path / "run-sec", {"run_id": "sec", "agents": [{"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"}], "budget": {"usd": 5.0}}, {"secret": "real-s", "op": "op", "view": "v", "proxy": "px"})
    refreshes = 0

    def fail_ref(_req: httpx.Request) -> httpx.Response:
        nonlocal refreshes; refreshes += 1
        return httpx.Response(400, json={"error": "invalid_grant"})

    exp_blob = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-old", "refreshToken": "rt-old", "expiresAt": int((time.time() - 120) * 1000)}})
    up_c = httpx.AsyncClient(transport=httpx.MockTransport(fail_ref))
    p_sec = ProxyServer(env={"CLAUDE_CODE_OAUTH_TOKEN": exp_blob}, runs={"sec": ("http://core.local", "px")}, default_run="sec", subscription=True, upstream_transport=httpx.MockTransport(fail_ref), internal_transport=httpx.ASGITransport(app=create_server_app(rt_sec)), oauth_manager=OAuthManager({"CLAUDE_CODE_OAUTH_TOKEN": exp_blob}, http_client=up_c))
    async with _client(create_app(p_sec)) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.1.forged"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 403
        assert refreshes == 0 and rt_sec.budgets.paused_wait("a1") == 0.0 and len(rt_sec.budgets.holds) == 0
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": rt_sec.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 503
        assert refreshes == 1 and rt_sec.budgets.paused_wait("a1") > 0.0 and len(rt_sec.budgets.holds) == 0
    await up_c.aclose(); await p_sec.aclose(); rt_sec.close()

    int_m = FakeInternal()
    pm, appm = _make_proxy(int_m, lambda _r: httpx.Response(200, json={}), env={"ANTHROPIC_API_KEY": ""})
    async with _client(appm) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 503
    assert len(int_m.holds) == 0 and int_m.charges[-1]["aborted"] is True and int_m.charges[-1]["usd"] == 0.0
    await pm.aclose()


@pytest.mark.asyncio
async def test_pause_retries_on_transient_errors_and_releases_hold():
    internal = FakeInternal()
    pause_attempts = 0

    def flaky_internal(req: httpx.Request) -> httpx.Response:
        nonlocal pause_attempts
        if req.url.path == "/internal/pause":
            pause_attempts += 1
            if pause_attempts == 1:
                raise httpx.ConnectError("transient coordinator hiccup")
            if pause_attempts == 2:
                return httpx.Response(503, json={"error": "overloaded"})
        return internal.handle(req)

    proxy = ProxyServer(
        env={"ANTHROPIC_API_KEY": "sk-ant"},
        runs={internal.run_id: ("http://internal.test", internal.proxy_auth)},
        default_run=internal.run_id,
        pause_retries=4,
        upstream_transport=httpx.MockTransport(lambda _r: httpx.Response(429, headers={"retry-after": "5"}, json={"error": "rate limit"})),
        internal_transport=httpx.MockTransport(flaky_internal),
    )
    try:
        async with _client(create_app(proxy)) as c:
            r = await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 429
        assert pause_attempts == 3 and len(internal.pauses) == 1 and len(internal.holds) == 0
    finally:
        await proxy.aclose()


@pytest.mark.asyncio
async def test_stream_cancel_and_codex_early_close_settlement():
    async def _cancel(first_chunks: list[bytes]) -> dict[str, Any]:
        ready, internal = asyncio.Event(), FakeInternal()
        proxy, _ = _make_proxy(internal, lambda _r: _sse(*first_chunks, sleep_after=5.0, ready=ready))
        raw, sent = json.dumps({"model": "gpt-5.4", "stream": True, "input": "hi"}).encode(), False
        scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/openai/v1/responses", "raw_path": b"/openai/v1/responses", "query_string": b"", "headers": [(b"authorization", b"Bearer a2.s1.sig"), (b"content-type", b"application/json")]}

        async def receive():
            nonlocal sent
            if not sent: sent = True; return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}

        resp = await proxy.handle(Request(scope, receive))
        assert isinstance(resp, StreamingResponse)

        async def consume():
            async for _ in resp.body_iterator:
                if ready.is_set(): await asyncio.sleep(0)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(ready.wait(), timeout=2.0)
        await asyncio.sleep(0.02); task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        await proxy.aclose()
        assert len(internal.holds) == 0 and len(internal.charges) == 1
        return internal.charges[0]

    ch_zero = await _cancel([b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1","model":"gpt-5.4"}}\n\n'])
    assert ch_zero["incomplete"] is True and ch_zero["tokens"] == 0 and ch_zero["unpriced"] is False and ch_zero["usd"] == 0.0
    ch_done = await _cancel([
        b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n',
        b'data: {"type":"response.completed","response":{"model":"gpt-5.4","status":"completed","usage":{"input_tokens":4000,"input_tokens_details":{"cached_tokens":2000},"output_tokens":500,"output_tokens_details":{"reasoning_tokens":100}}}}\n\n',
    ])
    assert ch_done["incomplete"] is False and ch_done["tokens"] == 4500 and ch_done["usage"]["reasoning"] == 100
    assert ch_done["usd"] == pytest.approx(round(2000 * 2.5e-6 + 2000 * 0.25e-6 + 500 * 15e-6, 8), abs=1e-8)


@pytest.mark.asyncio
async def test_oauth_agent_cap_single_flight_401_refresh_and_non_refreshable(tmp_path: Path):
    eleven = [{"name": f"a{i}", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(11)]
    p11, app11 = _make_proxy(FakeInternal(agents=eleven), lambda _r: httpx.Response(200, json={}), env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-ok"}, subscription=True)
    async with _client(app11) as c:
        r11 = await c.post("/anthropic/v1/messages", headers={"x-api-key": "a0.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
    assert r11.status_code == 403 and "<= 10" in r11.text
    await p11.aclose()

    refreshes = 0

    async def up_401(req: httpx.Request) -> httpx.Response:
        nonlocal refreshes
        if "oauth/token" in str(req.url):
            refreshes += 1; await asyncio.sleep(0.03)
            return httpx.Response(200, json={"access_token": "sk-ant-oat01-fresh", "refresh_token": "rt-2", "expires_in": 7200})
        if req.headers.get("authorization") == "Bearer sk-ant-oat01-stale":
            return httpx.Response(401, json={"error": {"type": "authentication_error", "message": "revoked"}})
        assert req.headers["authorization"] == "Bearer sk-ant-oat01-fresh"
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 5}})

    oauth_dir = tmp_path / "oauth-store"
    stale_blob = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-stale", "refreshToken": "rt-1", "expiresAt": int((time.time() + 3600) * 1000)}})
    ten = [{"name": f"a{i}", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(10)]
    up_c = httpx.AsyncClient(transport=httpx.MockTransport(up_401))
    mgr = OAuthManager({"CLAUDE_CODE_OAUTH_TOKEN": stale_blob}, http_client=up_c, oauth_dir=oauth_dir)
    p10, app10 = _make_proxy(FakeInternal(agents=ten), up_401, env={"CLAUDE_CODE_OAUTH_TOKEN": stale_blob}, subscription=True, oauth_manager=mgr)
    async with _client(app10) as c:
        resps = await asyncio.gather(*(c.post("/anthropic/v1/messages", headers={"x-api-key": f"a{i}.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": f"hi {i}"}]}) for i in range(10)))
    auth_file = oauth_dir / "anthropic.json"
    assert all(r.status_code == 200 for r in resps) and refreshes == 1 and stat.S_IMODE(os.stat(auth_file).st_mode) == 0o600
    assert json.loads(auth_file.read_text())["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-fresh"
    await up_c.aclose(); await p10.aclose()

    int_raw = FakeInternal()
    p_raw, app_raw = _make_proxy(int_raw, lambda _r: httpx.Response(401, json={"error": {"type": "authentication_error", "message": "expired"}}), env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-raw-setup"}, subscription=True)
    async with _client(app_raw) as c:
        r_raw = await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
    assert r_raw.status_code == 401 and r_raw.json()["error"]["type"] == "authentication_error" and "sk-ant-oat01-raw-setup" not in r_raw.text
    assert len(int_raw.pauses) == 0 and len(int_raw.holds) == 0 and int_raw.charges[-1]["aborted"] is True and issubclass(OAuthNonRefreshableError, OAuthRefreshError)
    await p_raw.aclose()

    captured: list[dict[str, Any]] = []
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": _jwt(time.time() + 3600), "refresh_token": "rt", "account_id": "acct-local"}}))
    int_cx = FakeInternal()
    p_cx, app_cx = _make_proxy(int_cx, lambda req: (captured.append({"url": str(req.url), "headers": dict(req.headers), "body": json.loads(req.content)}) or httpx.Response(200, json={"model": "gpt-5.4", "status": "completed", "usage": {"input_tokens": 50, "output_tokens": 10}})), env={"HOME": str(tmp_path)}, subscription=True)
    async with _client(app_cx) as c:
        assert (await c.post("/openai/v1/responses", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "input": "hi", "store": True})).status_code == 200
    assert captured[-1]["url"] == "https://chatgpt.com/backend-api/codex/responses" and captured[-1]["headers"]["chatgpt-account-id"] == "acct-local" and captured[-1]["body"]["store"] is False and int_cx.charges[-1]["subscription"] is True
    await p_cx.aclose()


@pytest.mark.asyncio
async def test_concurrent_sse_streams_exact_usd():
    n = 30
    agents = [{"name": f"agent-{i}", "team": f"t{i % 3}", "model": ("anthropic/claude-sonnet-4-6" if i % 3 == 0 else ("google/gemini-2.5-flash" if i % 3 == 1 else "openai/gpt-5.4-mini")), "harness": "claude-code" if i % 3 == 0 else ("agy" if i % 3 == 1 else "codex")} for i in range(n)]
    internal = FakeInternal(agents=agents)

    def sse_up(req: httpx.Request) -> httpx.Response:
        url, body = str(req.url), json.loads(req.content)
        idx = int(body["metadata"]["i"]) if "metadata" in body else int(body["contents"][0]["parts"][0]["text"])
        if "anthropic" in url:
            return _sse(
                f'data: {{"type":"message_start","message":{{"model":"claude-sonnet-4-6","usage":{{"input_tokens":{1000 + idx},"cache_read_input_tokens":500,"cache_creation_input_tokens":200,"cache_creation":{{"ephemeral_1h_input_tokens":50}}}}}}}}\n\n'.encode(),
                f'data: {{"type":"message_delta","delta":{{"stop_reason":"end_turn"}},"usage":{{"output_tokens":{200 + idx},"server_tool_use":{{"web_search_requests":1}}}}}}\n\n'.encode(),
            )
        if "googleapis" in url:
            return _sse(f'data: {{"modelVersion":"gemini-2.5-flash","candidates":[{{"finishReason":"STOP"}}],"usageMetadata":{{"promptTokenCount":{5000 + idx},"cachedContentTokenCount":4000,"candidatesTokenCount":{300 + idx},"thoughtsTokenCount":100}}}}\n\n'.encode())
        return _sse(f'data: {{"model":"gpt-5.4-mini","choices":[{{"delta":{{}},"finish_reason":"stop"}}],"usage":{{"prompt_tokens":{2000 + idx},"prompt_tokens_details":{{"cached_tokens":1000}},"completion_tokens":{150 + idx}}}}}\n\ndata: [DONE]\n\n'.encode())

    proxy, app = _make_proxy(internal, sse_up)
    expected = sum(
        round((1000 + i) * 3e-6 + 500 * 0.3e-6 + 150 * 3.75e-6 + 50 * 6e-6 + (200 + i) * 15e-6 + 0.01, 8) if i % 3 == 0
        else (round((1000 + i) * 0.3e-6 + 4000 * 0.03e-6 + (400 + i) * 2.5e-6, 8) if i % 3 == 1
              else round((1000 + i) * 0.75e-6 + 1000 * 0.075e-6 + (150 + i) * 4.5e-6, 8))
        for i in range(n)
    )
    async with _client(app) as c:
        async def one(i: int):
            p, h, b = (
                ("/anthropic/v1/messages", {"x-api-key": f"agent-{i}.s1.sig"}, {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "go"}], "stream": True, "metadata": {"i": i}}) if i % 3 == 0
                else (("/gemini/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", {"x-goog-api-key": f"agent-{i}.s1.sig"}, {"contents": [{"parts": [{"text": str(i)}]}]}) if i % 3 == 1
                      else ("/openai/v1/chat/completions", {"authorization": f"Bearer agent-{i}.s1.sig"}, {"model": "gpt-5.4-mini", "messages": [{"role": "user", "content": "go"}], "stream": True, "metadata": {"i": i}}))
            )
            async with c.stream("POST", p, headers=h, json=b) as r:
                assert r.status_code == 200; await r.aread()
        await asyncio.gather(*(one(i) for i in range(n)))
    assert len(internal.charges) == n and len(internal.holds) == 0 and sum(float(x["usd"]) for x in internal.charges) == pytest.approx(expected, abs=1e-6)
    await proxy.aclose()


@pytest.mark.asyncio
async def test_responses_compact_gemini_model_get_job_token_and_pause_clear(tmp_path: Path):
    seen: list[str] = []
    internal = FakeInternal(
        agents=[{"name": "a2", "team": "t1", "model": "openai/gpt-6.2-astra", "harness": "codex"}, {"name": "a4", "team": "t1", "model": "google/gemini-4-neon", "harness": "agy"}],
        prices={"gpt-6.2-astra": {"input_cost_per_token": 2e-6, "output_cost_per_token": 10e-6}},
    )
    proxy, app = _make_proxy(internal, lambda req: (seen.append(str(req.url)) or httpx.Response(200, json={"model": "gpt-6.2-astra", "status": "completed", "usage": {"input_tokens": 200, "output_tokens": 50}})))
    async with _client(app) as c:
        rc = await c.post("/openai/v1/responses/compact", headers={"authorization": "Bearer a2.1.sig"}, json={"model": "gpt-6.2-astra", "input": "compact"})
        assert rc.status_code == 200 and seen[-1].endswith("/v1/responses/compact") and internal.charges[-1]["usd"] > 0
        rg = await c.get("/gemini/v1beta/models/gemini-4-neon", headers={"x-goog-api-key": "a4.1.sig"})
        assert rg.status_code == 200 and rg.json()["name"] == "models/gemini-4-neon"
    await proxy.aclose()

    rt = Runtime(tmp_path / "rt", {"run_id": "jt", "agents": [{"name": "a1", "team": "t1", "model": "anthropic/claude-opus-4-6"}], "budget": {"usd": 0.5}}, {"secret": "s", "op": "op", "view": "v", "proxy": "px"})
    try:
        with pytest.raises(Refusal) as mm:
            rt.internal_hold({"token": rt.proxy_token("a1"), "call_id": "c-s", "est_usd": 0.05, "model": "gpt-6.2-astra"})
        assert mm.value.kind == "model_mismatch"
        jtok = rt.scoped_proxy_token("a1", "job:j1")
        assert rt.internal_hold({"token": jtok, "call_id": "c-j", "est_usd": 0.1, "model": "gpt-6.2-astra"})["ok"] is True
        with pytest.raises(OverBudget):
            rt.internal_hold({"token": jtok, "call_id": "c-o", "est_usd": 1.0, "model": "gpt-6.2-astra"})
        rt.internal_pause({"agent": "a1", "seconds": 120.0, "reason": "rate_limit"})
        assert rt.budgets.paused_wait("a1") > 0
        rt.internal_charge({"call_id": "c-j", "agent": "a1", "model": "gpt-6.2-astra", "usd": 0.05, "tokens": 100})
        assert rt.budgets.paused_wait("a1") == 0.0
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_live_holds_route_credentials_and_bound_the_current_roster():
    seen_hdrs: list[dict[str, str]] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        seen_hdrs.append(dict(req.headers))
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "stop_reason": "end_turn", "usage": {"input_tokens": 50, "output_tokens": 10}})

    agents = [{"name": f"a{i}", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(10)]
    internal = FakeInternal(agents=agents)
    proxy, app = _make_proxy(internal, upstream, env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-live", "ANTHROPIC_API_KEY": "sk-ant-api"}, subscription=True)
    try:
        async with _client(app) as c:
            r0 = await c.post("/anthropic/v1/messages", headers={"x-api-key": "a0.1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r0.status_code == 200 and seen_hdrs[-1]["authorization"] == "Bearer sk-ant-oat01-live" and internal.charges[-1]["subscription"] is True
            assert internal.boot_calls == 1

            # A raw command and a subscribed worker can use the same model.
            internal.agents.append({"name": "dyn-raw", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": None})
            r_raw = await c.post("/anthropic/v1/messages", headers={"x-api-key": "dyn-raw.1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r_raw.status_code == 200 and seen_hdrs[-1].get("x-api-key") == "sk-ant-api" and "authorization" not in seen_hdrs[-1]
            assert internal.hold_log[-1]["model"] == "claude-sonnet-4-6"
            assert internal.charges[-1]["subscription"] is False and internal.charges[-1]["asked_model"] == "anthropic/claude-sonnet-4-6"

            # The cap applies immediately, including to an existing worker.
            internal.agents.append({"name": "dyn-cc", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"})
            r_cap = await c.post("/anthropic/v1/messages", headers={"x-api-key": "dyn-cc.1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r_cap.status_code == 403 and "<= 10" in r_cap.text
            r_prior = await c.post("/anthropic/v1/messages", headers={"x-api-key": "a0.1.sig"}, json={"model": "claude-sonnet-4-6"})
            assert r_prior.status_code == 403 and len(seen_hdrs) == 2
            internal.agents.pop(1)
            r_after = await c.post("/anthropic/v1/messages", headers={"x-api-key": "dyn-cc.1.sig"}, json={"model": "claude-sonnet-4-6"})
            assert r_after.status_code == 200 and internal.charges[-1]["subscription"]
            assert internal.boot_calls == 1 and not internal.holds
    finally:
        await proxy.aclose()


@pytest.mark.asyncio
async def test_bounded_run_cache_eviction_and_streak_reset():
    internals = {f"run-{i}": FakeInternal(run_id=f"run-{i}") for i in range(4)}
    fail_once = {"flag": True}

    def upstream(_req: httpx.Request) -> httpx.Response:
        if fail_once["flag"]:
            fail_once["flag"] = False
            return httpx.Response(503, json={"error": "boom"})
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 5}})

    proxy = ProxyServer(
        env={"ANTHROPIC_API_KEY": "sk-ant"},
        runs={rid: (f"http://{rid}.test", it.proxy_auth) for rid, it in internals.items()},
        max_cached_runs=2,
        upstream_transport=httpx.MockTransport(upstream),
        internal_transport=httpx.MockTransport(lambda req: internals[req.url.host.split(".")[0]].handle(req)),
    )
    try:
        async with _client(create_app(proxy)) as c:
            # First call on run-0 hits 503 (bumps streak), second succeeds (resets/pops streak).
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.1.sig", "x-swarmory-run": "run-0"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 503
            assert proxy._run_states["run-0"].streaks.get("a1") == 1
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.1.sig", "x-swarmory-run": "run-0"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 200
            assert "a1" not in proxy._run_states["run-0"].streaks

            # Accessing run-1, run-2, run-3 evicts older runs keeping cache <= max_cached_runs=2.
            for rid in ("run-1", "run-2", "run-3"):
                assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.1.sig", "x-swarmory-run": rid}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 200
            assert list(proxy._run_states) == ["run-2", "run-3"]
            proxy.evict_run("run-2")
            assert list(proxy._run_states) == ["run-3"]
    finally:
        await proxy.aclose()


def test_resolve_codex_auth_sources_and_validation(tmp_path: Path):
    partial = json.dumps({"tokens": {"access_token": "tok-only"}})
    full = json.dumps({"tokens": {"access_token": "tok-full", "account_id": "acct-1"}})

    assert resolve_codex_auth({"CODEX_AUTH_JSON": partial}, allow_default_home=False, require_tokens=False) == (partial, None)
    raw, err = resolve_codex_auth({"CODEX_AUTH_JSON": partial}, allow_default_home=False, require_tokens=True)
    assert raw is None and err and "account_id" in err

    auth_file = tmp_path / "custom-auth.json"
    auth_file.write_text(full, encoding="utf-8")
    assert resolve_codex_auth({"CODEX_AUTH_JSON": str(auth_file)}, allow_default_home=False, require_tokens=True) == (full, None)

    codex_dir = tmp_path / "cxhome"
    codex_dir.mkdir()
    (codex_dir / "auth.json").write_text(full, encoding="utf-8")
    assert resolve_codex_auth({"CODEX_HOME": str(codex_dir)}, allow_default_home=False, require_tokens=True) == (full, None)

    fake_home = tmp_path / "fhome"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".codex" / "auth.json").write_text(full, encoding="utf-8")
    assert resolve_codex_auth({"HOME": str(fake_home)}, allow_default_home=False, require_tokens=True) == (full, None)

    assert resolve_codex_auth({"CODEX_AUTH_JSON": "not-json"}, allow_default_home=False)[0] is None
    assert resolve_codex_auth({}, allow_default_home=False)[0] is None


def test_configurable_max_oauth_agents_and_sentinel_fix():
    from swarmory.launcher import PreflightError, preflight

    assert resolve_max_oauth_agents({}) == 10
    assert resolve_max_oauth_agents({}, limit=25) == 25
    assert resolve_max_oauth_agents({}, limit=0) is None
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "none"}) is None
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "20"}) == 20
    # Sentinel bug fix: explicit limit=10 MUST NOT be silently overridden by SWARMORY_MAX_OAUTH_AGENTS!
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "20"}, limit=10) == 10
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "20"}, limit=0) is None
    with pytest.raises(OAuthError):
        resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "bogus"})

    mgr = OAuthManager({"SWARMORY_MAX_OAUTH_AGENTS": "0"})
    mgr.check_agent_limit(50)  # unlimited

    mgr_default = OAuthManager({})
    mgr_default.check_agent_limit(13, max_agents=0)
    mgr_default.check_agent_limit(13, max_agents=13)
    with pytest.raises(OAuthError):
        mgr_default.check_agent_limit(13, max_agents=12)

    agents = [{"name": f"a{i}", "harness": "claude-code", "model": "claude-haiku-4-5"} for i in range(13)]
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-live"}
    with pytest.raises(PreflightError):
        preflight({"agents": agents}, env=env, subscription=True, check_cli=False, verify_keys=False)
    assert preflight({"agents": agents, "limits": {"max_oauth_agents": 0}}, env=env, subscription=True, check_cli=False, verify_keys=False)["oauth_agents"] == 13
    assert preflight({"agents": agents}, env={**env, "SWARMORY_MAX_OAUTH_AGENTS": "20"}, subscription=True, check_cli=False, verify_keys=False)["oauth_agents"] == 13


@pytest.mark.asyncio
async def test_mixed_provider_subscription_oauth_and_inprocess_meter_sqlite_retry(tmp_path: Path):
    import sqlite3

    # 1. Mixed-provider --subscription: 8 Claude + 4 Gemini (total 12) and 8 Claude + 4 Codex (total 12) both succeed under default cap 10.
    mixed_agents = [
        *[{"name": f"c{i}", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(8)],
        *[{"name": f"g{i}", "team": "t1", "model": "google/gemini-2.5-pro", "harness": "agy"} for i in range(4)],
        *[{"name": f"x{i}", "team": "t1", "model": "openai/gpt-5.4", "harness": "codex"} for i in range(4)],
    ]
    codex_json = json.dumps({"tokens": {"access_token": _jwt(time.time() + 3600), "refresh_token": "rt", "account_id": "acct-mix"}})

    def mixed_up(req: httpx.Request) -> httpx.Response:
        if "googleapis" in str(req.url):
            return httpx.Response(200, json={"modelVersion": "gemini-2.5-pro", "candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 5}})
        if "chatgpt.com" in str(req.url):
            return httpx.Response(200, json={"model": "gpt-5.4", "status": "completed", "usage": {"input_tokens": 20, "output_tokens": 5}})
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "stop_reason": "end_turn", "usage": {"input_tokens": 20, "output_tokens": 5}})

    p_mix, app_mix = _make_proxy(
        FakeInternal(agents=mixed_agents),
        mixed_up,
        env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-mix", "CODEX_AUTH_JSON": codex_json, "GEMINI_API_KEY": "gem-mix"},
        subscription=True,
    )
    try:
        async with _client(app_mix) as c:
            assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "c0.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})).status_code == 200
            assert (await c.post("/openai/v1/responses", headers={"authorization": "Bearer x0.s1.sig"}, json={"model": "gpt-5.4", "input": "hi"})).status_code == 200
            assert (await c.post("/gemini/v1beta/models/gemini-2.5-pro:generateContent", headers={"x-goog-api-key": "g0.s1.sig"}, json={"contents": [{"parts": [{"text": "hi"}]}]})).status_code == 200
    finally:
        await p_mix.aclose()

    # 2. InProcessMeter catches transient sqlite3.OperationalError so _post_charge & _post_pause retry cleanly without aborting _stream_body.
    rt = Runtime(
        tmp_path / "run-busy",
        {"run_id": "busy-run", "agents": [{"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"}], "budget": {"usd": 5.0}, "prices": TEST_PRICES},
        {"secret": "s", "op": "op", "view": "v", "proxy": "px"},
    )
    orig_charge, orig_pause = rt.internal_charge, rt.internal_pause
    charge_calls, pause_calls = 0, 0

    def flaky_charge(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal charge_calls
        charge_calls += 1
        if charge_calls <= 2:
            raise sqlite3.OperationalError("database is locked")
        return orig_charge(payload)

    def flaky_pause(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal pause_calls
        pause_calls += 1
        if pause_calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return orig_pause(payload)

    rt.internal_charge, rt.internal_pause = flaky_charge, flaky_pause  # type: ignore[method-assign]
    mode = {"code": 200}

    def busy_up(_req: httpx.Request) -> httpx.Response:
        if mode["code"] == 429:
            return httpx.Response(429, headers={"retry-after": "3"}, json={"error": "rate limit"})
        return httpx.Response(200, json={"model": "claude-sonnet-4-6", "stop_reason": "end_turn", "usage": {"input_tokens": 100, "output_tokens": 50}})

    p_busy = ProxyServer(env={"ANTHROPIC_API_KEY": "sk-ant"}, meter=InProcessMeter(rt), charge_retries=5, pause_retries=4, upstream_transport=httpx.MockTransport(busy_up))
    try:
        async with _client(create_app(p_busy)) as c:
            r_ok = await c.post("/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r_ok.status_code == 200 and charge_calls == 3 and len(rt.budgets.holds) == 0
            assert rt.view().spent("agent/a1", "tokens") == 150

            mode["code"] = 429
            r_429 = await c.post("/anthropic/v1/messages", headers={"x-api-key": rt.proxy_token("a1")}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r_429.status_code == 429 and pause_calls == 2 and len(rt.budgets.holds) == 0 and rt.budgets.paused_wait("a1") > 0
    finally:
        await p_busy.aclose()
        rt.close()


def test_no_web_keeps_local_mcp_functions_and_strips_all_hosted_connectors():
    from swarmory.proxy.server import _strip_hosted_tools

    local = {"type": "namespace", "name": "mcp__swarmory", "tools": [{"type": "function", "name": "swarmory_act"}]}
    body = {"input": [], "container": {}, "mcp_servers": [], "context_management": {},
            "tools": [local, {"type": "mcp", "server_label": "remote"}, {"type": "web_search"}]}
    assert _strip_hosted_tools("openai", body, {})
    assert body == {"input": [], "tools": [local], "store": False}
    fn = {"name": "mcp__swarmory__swarmory_read", "input_schema": {"type": "object"}}
    anthropic = {"tools": [fn, {"type": "mcp_toolset", "mcp_server_name": "remote"}]}
    assert _strip_hosted_tools("anthropic", anthropic, {})
    assert anthropic["tools"] == [fn]


@pytest.mark.asyncio
async def test_record_llm_survives_cancellation_during_settle(tmp_path: Path):
    """When a streaming client disconnects early (e.g. Codex SSE EOF), both charge AND llm_calls recording finish."""
    from swarmory.proxy.credentials import ROUTES, SignedRequest
    from swarmory.proxy.server import _CallCtx
    from swarmory.proxy.usage import UsageExtractor

    rec_dir = tmp_path / "llm_calls"
    gate = asyncio.Event()
    int_f = FakeInternal()
    orig_charge = int_f.handle

    def slow_internal(req: httpx.Request) -> httpx.Response:
        return orig_charge(req)

    p = ProxyServer(
        env={"OPENAI_API_KEY": "sk-oai"},
        runs={"run-1": ("http://core.local", int_f.proxy_auth)},
        default_run="run-1",
        record_llm_dir=rec_dir,
        internal_transport=httpx.MockTransport(slow_internal),
    )
    orig_post_charge = p._post_charge

    async def gated_post_charge(meter, payload, *, run_id):
        await gate.wait()
        return await orig_post_charge(meter, payload, run_id=run_id)

    p._post_charge = gated_post_charge  # type: ignore[method-assign]
    route = next(r for r in ROUTES if r.name == "openai")
    ctx = _CallCtx(
        run_id="run-1", call_id="c-codex-1", agent="terra-1", team="default",
        session=1, turn=1, hold_model="gpt-6.1-terra", route=route, subpath="v1/responses",
        clean_q="", method="POST", base_headers={}, req_dict={"model": "gpt-6.1-terra", "input": "hi"},
        out_body=b"{}", signed=SignedRequest(sign=lambda h, p: (h, p), base_url="https://api.openai.com"),
        prices={}, meter=p._get_meter("run-1"), use_sub=True, agent_count=1, max_oauth_agents=None,
    )
    ext = UsageExtractor("openai", "text/event-stream", record=True)
    ext.feed(b'data: {"type":"response.completed","response":{"model":"gpt-6.1-terra","status":"completed","usage":{"input_tokens":100,"output_tokens":20}}}\n\n')

    try:
        task = asyncio.create_task(p._settle_call(ctx, ext, status=200, t0=0.0, disconnected=True))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        gate.set()
        for _ in range(50):
            if (rec_dir / "terra-1.jsonl").is_file():
                break
            await asyncio.sleep(0.01)
        assert (rec_dir / "terra-1.jsonl").is_file()
        row = json.loads((rec_dir / "terra-1.jsonl").read_text(encoding="utf-8").strip())
        assert row["call_id"] == "c-codex-1" and row["agent"] == "terra-1" and row["model"] == "gpt-6.1-terra"
    finally:
        await p.aclose()

    # Explicit record_llm_dir=False overrides SWARMORY_RECORD_LLM_DIR env var.
    p_off = ProxyServer(env={"SWARMORY_RECORD_LLM_DIR": str(rec_dir)}, default_run="run-1", record_llm_dir=False)
    try:
        assert p_off.record_llm_dir is None
    finally:
        await p_off.aclose()

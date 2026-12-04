from __future__ import annotations

import asyncio, base64, gzip, json, os, stat, time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse

from swarmory.config import load_proxy_policy, load_proxy_services
from swarmory.core import Runtime
from swarmory.proxy import (
    OAuthManager, OAuthNonRefreshableError, OAuthRefreshError, ProxyServer, UsageExtractor,
    create_app, estimate_usd, model_provider, parse_litellm, price_usage,
    refresh_pricing_cache, resolve_codex_auth, split_model, strip_provider,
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
    def __init__(self, *, run_id: str = "run-1", proxy_auth: str = "px-secret", agents: list[dict[str, Any]] | None = None,
                 proxy_policy: dict[str, Any] | None = None, prices: dict[str, dict[str, Any]] | None = None):
        self.run_id, self.proxy_auth = run_id, proxy_auth
        self.agents = agents or [
            {"name": "a1", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"},
            {"name": "a2", "team": "t1", "model": "openai/gpt-5.4", "harness": "codex"},
            {"name": "a4", "team": "t1", "model": "google/gemini-2.5-pro", "harness": "agy"},
            {"name": "a5", "team": "t1", "model": "openai/Qwen/Qwen3-Coder-30B-A3B-Instruct", "harness": "codex"},
        ]
        self.proxy_policy, self.prices = proxy_policy or {}, (TEST_PRICES if prices is None else prices)
        self.holds, self.charges, self.pauses, self.turns = {}, [], [], {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") != f"Bearer {self.proxy_auth}":
            return httpx.Response(403, json={"error": "forbidden"})
        if req.url.path == "/internal/boot":
            return httpx.Response(200, json={"run_id": self.run_id, "config_hash": "cfg", "agents": self.agents, "teams": ["t1"], "prices": self.prices, "proxy_policy": self.proxy_policy, "limits": {}})
        b = json.loads(req.content)
        if req.url.path == "/internal/hold":
            agent = (b.get("token") or "").split(".", 1)[0] if "." in (b.get("token") or "") else ""
            info = next((a for a in self.agents if a["name"] == agent), None)
            if info is None: return httpx.Response(403, json={"error": "invalid token"})
            if b.get("check_only"): return httpx.Response(200, json={"ok": True, "agent": agent, "team": info.get("team"), "model": info.get("model"), "proxy_policy": self.proxy_policy})
            call_id = b["call_id"]; self.turns[agent] = self.turns.get(agent, 0) + 1; self.holds[call_id] = b
            return httpx.Response(200, json={"ok": True, "call_id": call_id, "agent": agent, "team": info.get("team"), "model": info.get("model"), "turn": self.turns[agent], "est_usd": b.get("est_usd", 0.0), "proxy_policy": self.proxy_policy})
        if req.url.path == "/internal/charge":
            self.holds.pop(b.get("call_id", ""), None); self.charges.append(b)
            return httpx.Response(200, json={"ok": True, "seq": len(self.charges), "call_id": b.get("call_id"), "usd": b.get("usd"), "tokens": b.get("tokens", 0)})
        if req.url.path == "/internal/pause":
            self.holds.pop(b.get("release_call_id", ""), None); self.pauses.append(b)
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


async def _raw_asgi_call(app: Starlette, method: str, raw_path: bytes, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http", "path": raw_path.decode("latin-1"), "raw_path": raw_path, "query_string": b"", "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    sent, status, resp_hdrs, chunks = False, 500, {}, []

    async def receive():
        nonlocal sent
        if not sent: sent = True; return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"]); resp_hdrs.update({k.decode("latin-1").lower(): v.decode("latin-1") for k, v in (msg.get("headers") or ())})
        elif msg["type"] == "http.response.body": chunks.append(msg.get("body") or b"")

    await app(scope, receive, send)
    return status, resp_hdrs, b"".join(chunks)


def test_model_splitting_and_litellm_pricing(tmp_path: Path):
    assert split_model("Qwen/Qwen3-Coder-30B-A3B-Instruct") == (None, "Qwen/Qwen3-Coder-30B-A3B-Instruct")
    assert strip_provider("Qwen/Qwen3-Coder-30B-A3B-Instruct") == "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert split_model("openai/Qwen/Qwen3-Coder-30B-A3B-Instruct") == ("openai", "Qwen/Qwen3-Coder-30B-A3B-Instruct")
    assert (model_provider("gemini/gemini-2.5-pro"), model_provider("claude-sonnet-4-6"), model_provider("gpt-5.4-mini")) == ("google", "anthropic", "openai")

    parsed = parse_litellm({
        "bedrock/anthropic.claude-opus-4-6": {"litellm_provider": "bedrock", "input_cost_per_token": 99e-6, "output_cost_per_token": 99e-6},
        "vertex_ai/gemini-2.5-pro": {"litellm_provider": "vertex_ai-language-models", "input_cost_per_token": 9.9e-6, "output_cost_per_token": 9.9e-6},
        "gemini/gemini-2.5-pro": {"litellm_provider": "gemini", "input_cost_per_token": 1.25e-6, "output_cost_per_token": 10e-6, "cache_read_input_token_cost": 0.125e-6},
        "vertex_ai/gemini-vertex-only": {"litellm_provider": "vertex_ai-language-models", "input_cost_per_token": 1.5e-6, "output_cost_per_token": 8e-6},
        "openai/gpt-6.2-sol": {"litellm_provider": "openai", "input_cost_per_token": 2e-6, "output_cost_per_token": 10e-6},
        "ft:gpt-4o:org": {"litellm_provider": "openai", "input_cost_per_token": 3e-6, "output_cost_per_token": 12e-6},
    })
    assert set(parsed) == {"gemini-2.5-pro", "gemini-vertex-only", "gpt-6.2-sol"}
    assert parsed["gemini-2.5-pro"]["input_cost_per_token"] == pytest.approx(1.25e-6)

    usd = price_usage(TEST_PRICES, "claude-sonnet-4-6-20260501", {"input": 1000, "cached": 2000, "written": 300, "written_1h": 200, "output": 400, "web_searches": 3}, asked_model="anthropic/claude-sonnet-4-6")
    assert usd == pytest.approx(1000 * 3e-6 + 2000 * 0.3e-6 + 300 * 3.75e-6 + 200 * 6e-6 + 400 * 15e-6 + 3 * 0.01, abs=1e-8)
    assert price_usage(TEST_PRICES, "claude-sonnet-4-6", {"input": 210_000, "output": 1000}) == pytest.approx(210_000 * 6e-6 + 1000 * 22.5e-6, abs=1e-8)
    assert price_usage(TEST_PRICES, "gpt-5.4", {"input": 50_000, "output": 10_000}, self_hosted=True) == 0.0 and estimate_usd(TEST_PRICES, "gpt-5.4", 16000, self_hosted=True) == 0.0
    assert price_usage(TEST_PRICES, "unknown-model", {"input": 5000, "output": 1000}) is None and estimate_usd(TEST_PRICES, "unknown-model", 16000) == 0.0

    local_prices = tmp_path / "local.json"
    local_prices.write_text(json.dumps({"gpt-7.0-local": {"litellm_provider": "openai", "input_cost_per_token": 1e-6, "output_cost_per_token": 4e-6}}))
    loaded = asyncio.run(refresh_pricing_cache(cache_path=tmp_path / "c.json", url=str(local_prices), force=True))
    assert price_usage(loaded, "gpt-7.0-local", {"input": 1000, "output": 500}) == pytest.approx(0.003, abs=1e-8)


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
async def test_passthrough_zero_mutations_and_declarative_policy():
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
    p1, app1 = _make_proxy(FakeInternal(proxy_policy={}), upstream, env={"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "google-fallback-key"})
    async with _client(app1) as c:
        assert (await c.get("/healthz")).json() == {"ok": True}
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

    policy = load_proxy_policy({"no_hosted_tools": True, "strip_betas": ["interleaved-thinking-2025-05-14"], "strip_headers": ["x-debug-leak"]})
    p2, app2 = _make_proxy(FakeInternal(proxy_policy=policy), upstream)
    async with _client(app2) as c:
        assert (await c.post("/anthropic/v1/messages", headers={"x-api-key": "a1.s1.sig", "anthropic-beta": "prompt-caching-2024-07-31,interleaved-thinking-2025-05-14,web-search-2025-03-05", "x-debug-leak": "s"}, json=req_ant)).status_code == 200
        assert [t["name"] for t in captured[-1]["body"]["tools"]] == ["Bash", "edit_file"] and "mcp_servers" not in captured[-1]["body"] and "x-debug-leak" not in captured[-1]["headers"] and captured[-1]["headers"]["anthropic-beta"] == "prompt-caching-2024-07-31"
        assert (await c.post("/openai/v1/responses", headers={"authorization": "Bearer a2.s1.sig"}, json={"model": "gpt-5.4", "input": "hi", "store": True})).status_code == 200 and captured[-1]["body"]["store"] is False
        assert (await c.post("/gemini/v1beta/models/gemini-2.5-pro:generateContent", headers={"x-goog-api-key": "a4.s1.sig"}, json={"contents": [{"parts": [{"text": "hi"}]}], "tools": [{"googleSearch": {}, "urlContext": {}}, {"functionDeclarations": [{"name": "edit_file"}]}]})).status_code == 200
        assert captured[-1]["body"]["tools"] == [{"functionDeclarations": [{"name": "edit_file"}]}] and captured[-1]["headers"]["x-goog-api-key"] == "gem-real"
    await p2.aclose()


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
    p_sec = ProxyServer(env={"CLAUDE_CODE_OAUTH_TOKEN": exp_blob}, runs={"sec": ("http://core.local", "px")}, default_run="sec", subscription=True, upstream_transport=httpx.MockTransport(fail_ref), internal_transport=httpx.ASGITransport(app=create_server_app(rt_sec)), oauth_manager=OAuthManager({"CLAUDE_CODE_OAUTH_TOKEN": exp_blob}, http_client=up_c, modal=False))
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

    auth_file = tmp_path / "claude-creds.json"
    stale_blob = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-stale", "refreshToken": "rt-1", "expiresAt": int((time.time() + 3600) * 1000)}})
    ten = [{"name": f"a{i}", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(10)]
    up_c = httpx.AsyncClient(transport=httpx.MockTransport(up_401))
    mgr = OAuthManager({"CLAUDE_CODE_OAUTH_TOKEN": stale_blob}, http_client=up_c, local_auth_files={"anthropic": auth_file}, modal=False)
    p10, app10 = _make_proxy(FakeInternal(agents=ten), up_401, env={"CLAUDE_CODE_OAUTH_TOKEN": stale_blob}, subscription=True, oauth_manager=mgr)
    async with _client(app10) as c:
        resps = await asyncio.gather(*(c.post("/anthropic/v1/messages", headers={"x-api-key": f"a{i}.s1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": f"hi {i}"}]}) for i in range(10)))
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


def _make_svc_stack(tmp_path: Path, services: list[dict[str, Any]], upstream_handler, *, env: dict[str, str] | None = None):
    rt = Runtime(tmp_path / "svc-run", {"run_id": "svc-run", "agents": [{"name": "a1", "team": "t1"}, {"name": "a2", "team": "t1"}], "proxy_service": load_proxy_services(services)}, {"secret": "svc-hmac", "op": "op", "view": "v", "proxy": "px"})
    proxy = ProxyServer(env=env or {}, runs={"svc-run": ("http://core.local", "px")}, default_run="svc-run", upstream_transport=httpx.MockTransport(upstream_handler), internal_transport=httpx.ASGITransport(app=create_server_app(rt)))
    return rt, proxy, create_app(proxy)


@pytest.mark.asyncio
async def test_proxy_services_auth_modes_and_sse_streaming(tmp_path: Path):
    seen: list[dict[str, Any]] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        seen.append({"url": str(req.url), "headers": dict(req.headers)})
        if req.url.path.endswith("/sse"):
            return _sse(b"event: endpoint\ndata: /messages\n\n", b'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n')
        return httpx.Response(200, json={"ok": True})

    services = [
        {"name": "bearer-svc", "upstream": "https://api.bearer.test", "secret_env": "SVC_B", "auth": "bearer", "allow_methods": ["POST"], "allow_paths": ["/v1/*"]},
        {"name": "hdr-svc", "upstream": "https://api.hdr.test", "secret_env": "SVC_H", "auth": "header:X-Service-Key", "allow_methods": ["GET"], "allow_paths": ["/items/*"]},
        {"name": "qry-svc", "upstream": "https://api.qry.test", "secret_env": "SVC_Q", "auth": "query:api_key", "allow_methods": ["GET"], "allow_paths": ["/search"]},
        {"name": "pub-mcp", "upstream": "https://mcp.public.test", "auth": "none", "allow_methods": ["GET"], "allow_paths": ["/sse"]},
    ]
    rt, proxy, app = _make_svc_stack(tmp_path, services, upstream, env={"SVC_B": "tok-b", "SVC_H": "tok-h", "SVC_Q": "tok-q"})
    tok = rt.proxy_token("a1")
    try:
        async with _client(app) as c:
            assert (await c.post("/svc/bearer-svc/v1/run", headers={"authorization": f"Bearer {tok}", "x-api-key": tok, "cookie": "c=1"}, json={"q": 1})).status_code == 200
            assert seen[-1]["headers"]["authorization"] == "Bearer tok-b" and "x-api-key" not in seen[-1]["headers"] and "cookie" not in seen[-1]["headers"]
            assert (await c.get("/svc/hdr-svc/items/42", headers={"authorization": f"Bearer {tok}"})).status_code == 200
            assert seen[-1]["headers"]["x-service-key"] == "tok-h" and "authorization" not in seen[-1]["headers"]
            assert (await c.get(f"/svc/qry-svc/search?key={tok}&q=hello&api_key=spoofed")).status_code == 200
            assert dict(parse_qsl(urlsplit(seen[-1]["url"]).query)) == {"q": "hello", "api_key": "tok-q"}
            async with c.stream("GET", "/svc/pub-mcp/sse", headers={"authorization": f"Bearer {tok}"}) as r4:
                assert r4.status_code == 200 and "text/event-stream" in r4.headers["content-type"]
                body = b"".join([ch async for ch in r4.aiter_bytes()])
            assert b"event: endpoint" in body and b'"ok":true' in body and "authorization" not in seen[-1]["headers"]
    finally:
        await proxy.aclose(); rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "method", "raw_path", "token_kind", "want_status"),
    [
        ("unknown_service", "GET", b"/svc/nope/v1/x", "a1", 404),
        ("missing_token", "GET", b"/svc/no-secret/v1/x", "none", 401),
        ("bad_token", "GET", b"/svc/no-secret/v1/x", "bad", 403),
        ("stale_token", "GET", b"/svc/no-secret/v1/x", "stale", 403),
        ("disallowed_method", "DELETE", b"/svc/docs/v1/x", "a1", 405),
        ("disallowed_path", "GET", b"/svc/docs/admin/secret", "a1", 403),
        ("traversal_dotdot", "GET", b"/svc/docs/v1/../admin", "a1", 400),
        ("traversal_pct_dot", "GET", b"/svc/docs/v1/%2e%2e/admin", "a1", 400),
        ("traversal_pct_slash", "GET", b"/svc/docs/v1%2fsecret", "a1", 400),
        ("traversal_backslash", "GET", b"/svc/docs/v1\\secret", "a1", 400),
        ("agent_not_allowed", "GET", b"/svc/docs/v1/x", "a2", 403),
        ("missing_secret_env", "GET", b"/svc/no-secret/v1/x", "a1", 503),
        ("redirect_not_followed", "GET", b"/svc/docs/v1/redir", "a1", 302),
    ],
)
async def test_proxy_services_fail_closed_matrix(tmp_path: Path, case: str, method: str, raw_path: bytes, token_kind: str, want_status: int):
    calls: list[str] = []
    services = [
        {"name": "docs", "upstream": "https://docs.test", "secret_env": "DOCS_KEY", "auth": "bearer", "allow_methods": ["GET"], "allow_paths": ["/v1/*"], "agents": ["a1"]},
        {"name": "no-secret", "upstream": "https://nos.test", "secret_env": "UNSET_SVC_KEY", "auth": "bearer", "allow_methods": ["GET"], "allow_paths": ["/v1/*"]},
    ]
    rt, proxy, app = _make_svc_stack(tmp_path, services, lambda req: (calls.append(str(req.url)) or (httpx.Response(302, headers={"location": "https://evil.example/steal"}) if req.url.path.endswith("/redir") else httpx.Response(200, json={"ok": True}))), env={"DOCS_KEY": "real-docs-secret"})
    try:
        stale_tok = rt.proxy_token("a1")
        if token_kind == "stale": rt.op({"action": "restart", "key": "k-rst", "agent": "a1"})
        tok = {"a1": rt.proxy_token("a1"), "a2": rt.proxy_token("a2"), "bad": "a1.1.forged", "stale": stale_tok, "none": ""}[token_kind]
        status, hdrs, _ = await _raw_asgi_call(app, method, raw_path, headers=({"authorization": f"Bearer {tok}"} if tok else {}))
        assert status == want_status
        assert (hdrs.get("location") == "https://evil.example/steal" and len(calls) == 1) if case == "redirect_not_followed" else (calls == [])
    finally:
        await proxy.aclose(); rt.close()


@pytest.mark.asyncio
async def test_responses_compact_gemini_model_get_job_token_and_pause_clear(tmp_path: Path):
    from swarmory.core import OverBudget, Refusal, Runtime

    seen: list[str] = []
    internal = FakeInternal(
        agents=[{"name": "a2", "team": "t1", "model": "openai/gpt-6.2-astra", "harness": "codex"}, {"name": "a4", "team": "t1", "model": "google/gemini-4-neon", "harness": "agy"}],
        prices={"gpt-6.2-astra": {"input_cost_per_token": 2e-6, "output_cost_per_token": 10e-6}},
    )
    proxy, app = _make_proxy(internal, lambda req: (seen.append(str(req.url)) or httpx.Response(200, json={"model": "gpt-6.2-astra", "status": "completed", "usage": {"input_tokens": 200, "output_tokens": 50}})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as c:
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
        jtok = rt.job_proxy_token("a1", "j1")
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
async def test_dynamic_op_add_refreshes_boot_cache_and_blocks_non_oauth_harness():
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

            # Dynamically add an 11th agent with harness=None: boot_cache must refresh and harness=None must NOT get OAuth.
            internal.agents.append({"name": "dyn-raw", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": None})
            r_raw = await c.post("/anthropic/v1/messages", headers={"x-api-key": "dyn-raw.1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r_raw.status_code == 200 and seen_hdrs[-1].get("x-api-key") == "sk-ant-api" and "authorization" not in seen_hdrs[-1]
            assert internal.charges[-1]["subscription"] is False and internal.charges[-1]["asked_model"] == "anthropic/claude-sonnet-4-6"

            # Dynamically add an OAuth agent pushing agent_count > 10: refreshed boot_cache must enforce MAX_OAUTH_AGENTS.
            internal.agents.append({"name": "dyn-cc", "team": "t1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"})
            r_cap = await c.post("/anthropic/v1/messages", headers={"x-api-key": "dyn-cc.1.sig"}, json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]})
            assert r_cap.status_code == 403 and "<= 10" in r_cap.text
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


def test_configurable_max_oauth_agents():
    from swarmory.launcher import PreflightError, preflight
    from swarmory.proxy.credentials import OAuthError, OAuthManager, resolve_max_oauth_agents

    assert resolve_max_oauth_agents({}) == 10
    assert resolve_max_oauth_agents({}, limit=25) == 25
    assert resolve_max_oauth_agents({}, limit=0) is None
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "none"}) is None
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "20"}) == 20
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "20"}, limit=10) == 20
    assert resolve_max_oauth_agents({"SWARMORY_MAX_OAUTH_AGENTS": "20"}, limit=0) is None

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

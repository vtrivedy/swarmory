"""Aggressive test suite for Swarmory v4 minimal-mutation async proxy."""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import os
import stat
import time
import tracemalloc
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from swarmory.proxy import (
    FALLBACK_PRICES,
    KNOWN_PROVIDERS,
    MAX_OAUTH_SEATS,
    OAuthError,
    OAuthManager,
    OAuthNonRefreshableError,
    OAuthRefreshError,
    ProxyServer,
    UsageExtractor,
    create_app,
    estimate_usd,
    load_pricing_catalog,
    model_provider,
    parse_litellm,
    price_usage,
    refresh_pricing_cache,
    resolve_route,
    split_model,
    strip_provider,
)


def _make_jwt(exp: float) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).rstrip(b"=").decode()
    pay = base64.urlsafe_b64encode(json.dumps({"exp": int(exp)}).encode()).rstrip(b"=").decode()
    return f"{hdr}.{pay}.sig"


class _AsyncBytes(httpx.AsyncByteStream):
    """Wrap an async bytes generator as an httpx.AsyncByteStream for MockTransport."""

    def __init__(self, agen):
        self._agen = agen

    async def __aiter__(self):
        async for chunk in self._agen:
            yield chunk

    async def aclose(self) -> None:
        await self._agen.aclose()


class FakeInternalServer:
    """In-process Starlette mock for Swarmory /internal/{boot,hold,charge,pause}."""

    def __init__(
        self,
        *,
        run_id: str = "run-1",
        gw_auth: str = "gw-secret-token",
        seats: list[dict[str, Any]] | None = None,
        proxy_policy: dict[str, Any] | None = None,
        prices: dict[str, dict[str, Any]] | None = None,
        sealed: bool = False,
        charge_delay_s: float = 0.0,
    ):
        self.run_id = run_id
        self.gw_auth = gw_auth
        self.seats = seats or [
            {"name": "a1", "group": "g1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"},
            {"name": "a2", "group": "g1", "model": "openai/gpt-5.4", "harness": "codex"},
            {"name": "a4", "group": "g1", "model": "google/gemini-2.5-pro", "harness": "agy"},
            {"name": "a5", "group": "g1", "model": "openai/Qwen/Qwen3-Coder-30B-A3B-Instruct", "harness": "codex"},
        ]
        self.proxy_policy = proxy_policy or {}
        self.prices = prices or {}
        self.sealed = sealed
        self.charge_delay_s = charge_delay_s
        self.holds: dict[str, dict[str, Any]] = {}
        self.charges: list[dict[str, Any]] = []
        self.pauses: list[dict[str, Any]] = []
        self.turn_counter: dict[str, int] = {}

    def asgi_app(self) -> Starlette:
        async def boot(request: Request) -> Response:
            if request.headers.get("authorization") != f"Bearer {self.gw_auth}":
                return JSONResponse({"error": "forbidden"}, status_code=403)
            return JSONResponse({
                "run_id": self.run_id,
                "cid": "cid-test",
                "seats": self.seats,
                "groups": ["g1"],
                "prices": self.prices,
                "proxy_policy": self.proxy_policy,
                "limits": {},
                "sealed": self.sealed,
            })

        async def hold(request: Request) -> Response:
            if request.headers.get("authorization") != f"Bearer {self.gw_auth}":
                return JSONResponse({"error": "forbidden"}, status_code=403)
            body = await request.json()
            token = body.get("token") or body.get("gw_token") or ""
            seat = token.split(".", 1)[0] if "." in token else ""
            info = next((s for s in self.seats if s["name"] == seat), None)
            if info is None:
                return JSONResponse({"error": "invalid token"}, status_code=403)
            if body.get("check_only"):
                return JSONResponse({
                    "ok": True,
                    "seat": seat,
                    "group": info.get("group"),
                    "model": info.get("model"),
                    "proxy_policy": self.proxy_policy,
                })
            call_id = body["call_id"]
            self.turn_counter[seat] = self.turn_counter.get(seat, 0) + 1
            self.holds[call_id] = body
            return JSONResponse({
                "ok": True,
                "call_id": call_id,
                "seat": seat,
                "group": info.get("group"),
                "model": info.get("model"),
                "turn": self.turn_counter[seat],
                "est_usd": body.get("est_usd", 0.0),
                "proxy_policy": self.proxy_policy,
            })

        async def charge(request: Request) -> Response:
            if request.headers.get("authorization") != f"Bearer {self.gw_auth}":
                return JSONResponse({"error": "forbidden"}, status_code=403)
            body = await request.json()
            if self.charge_delay_s > 0:
                await asyncio.sleep(self.charge_delay_s)
            self.holds.pop(body.get("call_id", ""), None)
            self.charges.append(body)
            return JSONResponse({
                "ok": True,
                "seq": len(self.charges),
                "call_id": body.get("call_id"),
                "usd": body.get("usd"),
                "tokens": body.get("tokens", 0),
            })

        async def pause(request: Request) -> Response:
            if request.headers.get("authorization") != f"Bearer {self.gw_auth}":
                return JSONResponse({"error": "forbidden"}, status_code=403)
            body = await request.json()
            self.holds.pop(body.get("release_call_id", ""), None)
            self.pauses.append(body)
            return JSONResponse({"ok": True, "seq": len(self.pauses), "seat": body.get("seat")})

        return Starlette(
            routes=[
                Route("/internal/boot", boot, methods=["GET", "POST"]),
                Route("/internal/hold", hold, methods=["POST"]),
                Route("/internal/charge", charge, methods=["POST"]),
                Route("/internal/pause", pause, methods=["POST"]),
            ]
        )


def _make_proxy(
    internal: FakeInternalServer,
    upstream_handler,
    *,
    env: dict[str, str] | None = None,
    subscription: bool = False,
    upstream_proxy: str | None = None,
    record_llm_dir: Path | None = None,
    oauth_manager: OAuthManager | None = None,
    pricing_transport: httpx.AsyncBaseTransport | None = None,
    pricing_cache_path: Path | None = None,
) -> tuple[ProxyServer, Starlette]:
    full_env = {
        "ANTHROPIC_API_KEY": "sk-ant-test-real",
        "OPENAI_API_KEY": "sk-openai-test-real",
        "GEMINI_API_KEY": "gem-test-real",
        **(env or {}),
    }
    proxy = ProxyServer(
        env=full_env,
        runs={internal.run_id: ("http://internal.test", internal.gw_auth)},
        default_run=internal.run_id,
        subscription=subscription,
        upstream_proxy=upstream_proxy,
        record_llm_dir=record_llm_dir,
        upstream_transport=httpx.MockTransport(upstream_handler),
        internal_transport=httpx.ASGITransport(app=internal.asgi_app()),
        pricing_transport=pricing_transport,
        pricing_cache_path=pricing_cache_path,
        oauth_manager=oauth_manager,
    )
    return proxy, create_app(proxy)


# ---------------------------------------------------------------------------
# 1. Provider splitting, embedded fallback, LiteLLM parser, and pricing tests
# ---------------------------------------------------------------------------


def test_known_providers_routes_and_accurate_fallback_pricing():
    assert KNOWN_PROVIDERS == frozenset({"anthropic", "openai", "google", "gemini"})
    # pricing_catalog.json is deleted!
    assert not (Path(__file__).resolve().parent.parent / "swarmory" / "proxy" / "pricing_catalog.json").exists()

    # Only 3 real routes exist; dead routes are gone
    assert resolve_route("POST", "/anthropic/v1/messages") is not None
    assert resolve_route("POST", "/openai/v1/responses") is not None
    assert resolve_route("POST", "/gemini/v1beta/models/gemini-2.5-pro:generateContent") is not None
    for dead in (
        "/deepseek/v1/chat/completions",
        "/openrouter/v1/chat/completions",
        "/hf/v1/chat/completions",
        "/vllm/v1/chat/completions",
        "/compat/v1/chat/completions",
    ):
        assert resolve_route("POST", dead) is None, f"dead route {dead} must not resolve"

    # Org-namespaced open models MUST NEVER lose their org prefix
    assert split_model("Qwen/Qwen3-Coder-30B-A3B-Instruct") == (None, "Qwen/Qwen3-Coder-30B-A3B-Instruct")
    assert strip_provider("Qwen/Qwen3-Coder-30B-A3B-Instruct") == "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert split_model("openai/Qwen/Qwen3-Coder-30B-A3B-Instruct") == ("openai", "Qwen/Qwen3-Coder-30B-A3B-Instruct")
    assert model_provider("gemini/gemini-2.5-pro") == "google"
    assert model_provider("claude-sonnet-4-6") == "anthropic"
    assert model_provider("gpt-5.4-mini") == "openai"

    cat = load_pricing_catalog()
    assert len(FALLBACK_PRICES) <= 20
    # Verify exact corrected fallback rates
    assert cat["claude-opus-4-6"]["input_cost_per_token"] == pytest.approx(5e-6)
    assert cat["claude-opus-4-6"]["output_cost_per_token"] == pytest.approx(25e-6)
    assert cat["claude-opus-4-6"]["cache_creation_input_token_cost_above_1hr"] == pytest.approx(10e-6)
    assert cat["claude-opus-4-5"]["input_cost_per_token"] == pytest.approx(5e-6)
    assert cat["claude-opus-4-5"]["output_cost_per_token"] == pytest.approx(25e-6)
    assert cat["claude-opus-4-5"]["cache_creation_input_token_cost_above_1hr"] == pytest.approx(10e-6)
    assert cat["claude-opus-5-5"]["input_cost_per_token"] == pytest.approx(4e-6)
    assert cat["claude-opus-5-5"]["output_cost_per_token"] == pytest.approx(20e-6)
    assert cat["claude-haiku-4-5"]["input_cost_per_token"] == pytest.approx(1e-6)
    assert cat["claude-haiku-4-5"]["output_cost_per_token"] == pytest.approx(5e-6)
    assert cat["gpt-5.4-mini"]["input_cost_per_token"] == pytest.approx(0.75e-6)
    assert cat["gpt-5.4-mini"]["output_cost_per_token"] == pytest.approx(4.5e-6)
    assert cat["gpt-6.1-sol"]["input_cost_per_token"] == pytest.approx(2e-6)
    assert cat["gpt-6.1-sol"]["output_cost_per_token"] == pytest.approx(10e-6)
    assert cat["gemini-2.5-pro"]["input_cost_per_token"] == pytest.approx(1.25e-6)
    assert cat["gemini-2.5-pro"]["cache_read_input_token_cost"] == pytest.approx(0.125e-6)
    assert cat["gemini-2.5-flash"]["input_cost_per_token"] == pytest.approx(0.3e-6)
    assert cat["gemini-2.5-flash"]["output_cost_per_token"] == pytest.approx(2.5e-6)


def test_pricing_tiers_web_search_self_hosted_and_unpriced():
    cat = load_pricing_catalog()

    # Anthropic 5m + 1h cache + web_search billing
    usd = price_usage(
        cat,
        "claude-sonnet-4-6-20260501",
        {
            "input": 1000,
            "cached": 2000,
            "written": 300,
            "written_1h": 200,
            "output": 400,
            "web_searches": 3,
        },
        asked_model="anthropic/claude-sonnet-4-6",
    )
    expected = (
        1000 * 3e-6
        + 2000 * 0.3e-6
        + 300 * 3.75e-6
        + 200 * 6e-6
        + 400 * 15e-6
        + 3 * 0.01
    )
    assert usd == pytest.approx(expected, abs=1e-8)

    # Opus 4.6 corrected $5/$25 + $10/MTok 1h cache
    usd_opus = price_usage(
        cat,
        "claude-opus-4-6",
        {"input": 1000, "cached": 2000, "written": 400, "written_1h": 500, "output": 200},
    )
    expected_opus = 1000 * 5e-6 + 2000 * 0.5e-6 + 400 * 6.25e-6 + 500 * 10e-6 + 200 * 25e-6
    assert usd_opus == pytest.approx(expected_opus, abs=1e-8)

    # Anthropic >200k long-context tier
    usd_long = price_usage(
        cat,
        "claude-sonnet-4-6",
        {"input": 210_000, "cached": 0, "written": 0, "written_1h": 0, "output": 1000},
    )
    assert usd_long == pytest.approx(210_000 * 6e-6 + 1000 * 22.5e-6, abs=1e-8)

    # Self-hosted --upstream-proxy defaults strictly to $0.00
    assert price_usage(cat, "gpt-5.4", {"input": 50_000, "output": 10_000}, self_hosted=True) == 0.0
    assert estimate_usd(cat, "gpt-5.4", 16000, self_hosted=True) == 0.0

    # Unpriced / unknown model returns None from price_usage and 0.0 from estimate_usd (NEVER fake $0.01!)
    assert price_usage(cat, "brand-new-unknown-model", {"input": 5000, "output": 1000}) is None
    assert estimate_usd(cat, "brand-new-unknown-model", 16000) == 0.0


def test_parse_litellm_filters_providers_and_prevents_collisions():
    raw = {
        "sample_spec": {"litellm_provider": "openai", "input_cost_per_token": 9.99, "output_cost_per_token": 9.99},
        # Non-native providers MUST be excluded
        "bedrock/anthropic.claude-opus-4-6": {
            "litellm_provider": "bedrock",
            "input_cost_per_token": 99e-6,
            "output_cost_per_token": 99e-6,
        },
        "openrouter/claude-opus-4-6": {
            "litellm_provider": "openrouter",
            "input_cost_per_token": 88e-6,
            "output_cost_per_token": 88e-6,
        },
        "deepseek/deepseek-reasoner": {
            "litellm_provider": "deepseek",
            "input_cost_per_token": 0.28e-6,
            "output_cost_per_token": 0.42e-6,
        },
        # Vertex appears BEFORE gemini in dict order -> gemini MUST still win bare key!
        "vertex_ai/gemini-2.5-pro": {
            "litellm_provider": "vertex_ai-language-models",
            "input_cost_per_token": 9.99e-6,
            "output_cost_per_token": 9.99e-6,
        },
        "gemini/gemini-2.5-pro": {
            "litellm_provider": "gemini",
            "input_cost_per_token": 1.25e-6,
            "output_cost_per_token": 10e-6,
            "cache_read_input_token_cost": 0.125e-6,
        },
        # Vertex-only model still included when no gemini row exists
        "vertex_ai/gemini-vertex-special": {
            "litellm_provider": "vertex_ai-language-models",
            "input_cost_per_token": 1.5e-6,
            "output_cost_per_token": 8e-6,
        },
        # Anthropic & OpenAI native rows
        "claude-opus-4-6": {
            "litellm_provider": "anthropic",
            "input_cost_per_token": 5e-6,
            "output_cost_per_token": 25e-6,
            "cache_creation_input_token_cost_above_1hr": 10e-6,
        },
        "openai/gpt-6.2-sol": {
            "litellm_provider": "openai",
            "input_cost_per_token": 2e-6,
            "output_cost_per_token": 10e-6,
        },
        # Fine-tune row skipped
        "ft:gpt-4o:my-org": {
            "litellm_provider": "openai",
            "input_cost_per_token": 3e-6,
            "output_cost_per_token": 12e-6,
        },
    }
    parsed = parse_litellm(raw)
    assert set(parsed.keys()) == {"gemini-2.5-pro", "gemini-vertex-special", "claude-opus-4-6", "gpt-6.2-sol"}
    assert parsed["gemini-2.5-pro"]["input_cost_per_token"] == pytest.approx(1.25e-6)
    assert parsed["gemini-2.5-pro"]["cache_read_input_token_cost"] == pytest.approx(0.125e-6)
    assert parsed["claude-opus-4-6"]["cache_creation_input_token_cost_above_1hr"] == pytest.approx(10e-6)


@pytest.mark.asyncio
async def test_async_pricing_refresh_lifespan_and_env_override(tmp_path: Path):
    fetches: list[str] = []
    litellm_payload = {
        "claude-opus-4-6": {
            "litellm_provider": "anthropic",
            "input_cost_per_token": 4.5e-6,
            "output_cost_per_token": 22.5e-6,
            "cache_creation_input_token_cost": 5.625e-6,
            # Intentionally omit 1h rate to verify we do NOT retain a stale 1h rate via partial merge!
        },
        "gpt-6.2-sol": {
            "litellm_provider": "openai",
            "input_cost_per_token": 2e-6,
            "output_cost_per_token": 10e-6,
        },
        "bedrock/ignored-model": {
            "litellm_provider": "bedrock",
            "input_cost_per_token": 1e-6,
            "output_cost_per_token": 2e-6,
        },
    }

    async def pricing_handler(request: httpx.Request) -> httpx.Response:
        fetches.append(str(request.url))
        return httpx.Response(200, json=litellm_payload)

    cache_file = tmp_path / "pricing_cache.json"
    internal = FakeInternalServer()
    proxy, app = _make_proxy(
        internal,
        lambda req: httpx.Response(200, json={}),
        env={"SWARMORY_PROXY_PRICES": "https://prices.test/litellm.json"},
        pricing_transport=httpx.MockTransport(pricing_handler),
        pricing_cache_path=cache_file,
    )

    # Lifespan startup asynchronously fetches LiteLLM JSON without blocking
    async with app.router.lifespan_context(app):
        for _ in range(50):
            if "gpt-6.2-sol" in proxy.base_prices:
                break
            await asyncio.sleep(0.01)
        assert fetches == ["https://prices.test/litellm.json"]
        assert "gpt-6.2-sol" in proxy.base_prices
        assert "ignored-model" not in proxy.base_prices
        # Atomic entry replacement: stale 1h cache rate from fallback was NOT mixed into updated Opus 4.6!
        assert "cache_creation_input_token_cost_above_1hr" not in proxy.base_prices["claude-opus-4-6"]
        assert proxy.base_prices["claude-opus-4-6"]["input_cost_per_token"] == pytest.approx(4.5e-6)
        assert cache_file.is_file()

    # Local file override via SWARMORY_PROXY_PRICES also works cleanly
    local_prices = tmp_path / "local_litellm.json"
    local_prices.write_text(
        json.dumps({"gpt-7.0-local": {"litellm_provider": "openai", "input_cost_per_token": 1e-6, "output_cost_per_token": 4e-6}}),
        encoding="utf-8",
    )
    loaded = await refresh_pricing_cache(cache_path=tmp_path / "c2.json", url=str(local_prices), force=True)
    assert "gpt-7.0-local" in loaded


def test_usage_extractor_protocols_cache_writes_gemini_non_stream_and_large_json():
    # 1. Anthropic split message_start + message_delta + web_search across tiny chunks
    ant = UsageExtractor("anthropic", "text/event-stream")
    ant_stream = (
        b'event: message_start\n'
        b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6-20260501","usage":'
        b'{"input_tokens":1200,"cache_read_input_tokens":4000,"cache_creation_input_tokens":500,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":300,"ephemeral_1h_input_tokens":200},'
        b'"output_tokens":10}}}\n\n'
        b'event: message_delta\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":650,"server_tool_use":{"web_search_requests":2}}}\n\n'
    )
    for i in range(0, len(ant_stream), 13):
        ant.feed(ant_stream[i : i + 13])
    s_ant = ant.finish()
    assert s_ant.model == "claude-sonnet-4-6-20260501"
    assert s_ant.input == 1200
    assert s_ant.cached == 4000
    assert s_ant.written == 300
    assert s_ant.written_1h == 200
    assert s_ant.output == 650
    assert s_ant.web_searches == 2
    assert s_ant.finish_reason == "end_turn"
    assert s_ant.completed is True

    # 2. OpenAI-compat cache-write does NOT double-count fresh tokens!
    compat = UsageExtractor("openai", "application/json")
    compat.feed(
        json.dumps({
            "model": "gpt-5.4",
            "choices": [{
                "finish_reason": "stop",
                "usage": {
                    "prompt_tokens": 500,
                    "cached_tokens": 200,
                    "cache_write_tokens": 100,
                    "completion_tokens": 80,
                    "reasoning_tokens": 30,
                },
            }],
        }).encode()
    )
    s_compat = compat.finish()
    assert s_compat.input == 200  # 500 - 200 - 100 (NO double-counting!)
    assert s_compat.cached == 200
    assert s_compat.written == 100
    assert s_compat.output == 80
    assert s_compat.reasoning == 30
    assert s_compat.total_tokens == 580

    # 3. Gemini streaming JSON array `[{...}, {...}]` split into 7-byte chunks with escaped quotes & braces
    gem = UsageExtractor("gemini", "application/json")
    gem_arr = json.dumps([
        {
            "modelVersion": "gemini-2.5-pro",
            "candidates": [{"content": {"parts": [{"text": 'hello {braces} \\"quoted\\" \\\\ end'}]}}],
            "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 20},
        },
        {
            "modelVersion": "gemini-2.5-pro",
            "candidates": [{"content": {"parts": [{"text": " world"}]}, "finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "toolUsePromptTokenCount": 250,
                "cachedContentTokenCount": 300,
                "candidatesTokenCount": 120,
                "thoughtsTokenCount": 80,
            },
        },
    ]).encode()
    # Mid-stream after chunk 1 (no finishReason yet), completed must still be False
    half = len(gem_arr) // 2
    for i in range(0, half, 7):
        gem.feed(gem_arr[i : min(i + 7, half)])
    assert gem.summary.completed is False
    for i in range(half, len(gem_arr), 7):
        gem.feed(gem_arr[i : i + 7])
    s_gem = gem.finish()
    assert s_gem.model == "gemini-2.5-pro"
    assert s_gem.input == 950  # (1000 + 250) - 300
    assert s_gem.cached == 300
    assert s_gem.output == 200  # 120 + 80
    assert s_gem.reasoning == 80
    assert s_gem.finish_reason == "STOP"
    assert s_gem.completed is True

    # 4. Gemini non-stream response WITHOUT finishReason (e.g. safety block) MUST set completed=True!
    gem_ns = UsageExtractor("gemini", "application/json")
    gem_ns.feed(
        json.dumps({
            "modelVersion": "gemini-2.5-pro",
            "promptFeedback": {"blockReason": "SAFETY"},
            "usageMetadata": {"promptTokenCount": 250, "candidatesTokenCount": 0},
        }).encode()
    )
    s_ns = gem_ns.finish()
    assert s_ns.completed is True
    assert s_ns.input == 250

    # 5. Fast _feed_json on a large 512 KB JSON payload with escaped quotes/braces
    big_text = ('abc {def} "ghi" \\ ' * 30_000)
    big_payload = json.dumps({
        "model": "claude-sonnet-4-6",
        "content": [{"type": "text", "text": big_text}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 123, "output_tokens": 456},
    }).encode()
    big_ext = UsageExtractor("anthropic", "application/json")
    t0 = time.monotonic()
    for i in range(0, len(big_payload), 65536):
        big_ext.feed(big_payload[i : i + 65536])
    s_big = big_ext.finish()
    elapsed = time.monotonic() - t0
    assert s_big.input == 123 and s_big.output == 456 and s_big.completed is True
    assert elapsed < 0.5, f"_feed_json took unexpectedly long on 512 KB payload: {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# 2. Zero field whitelist / zero default stripping vs declarative proxy_policy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_passthrough_zero_whitelist_and_declarative_policy():
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": json.loads(request.content),
        })
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "model": "claude-sonnet-4-6",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        )

    # A. Default: ZERO field whitelists, ZERO tool stripping (even when sealed=True without policy!)
    internal = FakeInternalServer(sealed=True, proxy_policy={})
    proxy, app = _make_proxy(internal, upstream)
    req_payload = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 128,
        "tools": [
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "mcp", "name": "mcp_docs"},
            {"name": "bash", "input_schema": {"type": "object"}},
        ],
        "mcp_servers": [{"name": "docs", "url": "https://example.invalid/mcp"}],
        "custom_experimental_flag": {"nested": True},
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        r = await client.post(
            "/anthropic/v1/messages",
            headers={
                "x-api-key": "a1.s1.sig",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "web-search-2025-03-05,prompt-caching-2024-07-31",
                "cookie": "secret=should-strip",
                "x-custom-trace": "keep-me",
            },
            json=req_payload,
        )
    assert r.status_code == 200
    assert len(captured) == 1
    sent = captured[0]
    assert sent["body"] == req_payload
    assert sent["headers"]["x-api-key"] == "sk-ant-test-real"
    assert "cookie" not in sent["headers"]
    assert sent["headers"]["x-custom-trace"] == "keep-me"
    assert sent["headers"]["anthropic-beta"] == "web-search-2025-03-05,prompt-caching-2024-07-31"
    assert internal.charges[-1]["subscription"] is False
    assert internal.charges[-1]["unpriced"] is False
    await proxy.aclose()

    # B. Explicit declarative proxy_policy strips ONLY what is configured
    captured.clear()
    internal_pol = FakeInternalServer(
        proxy_policy={
            "strip_tool_prefixes": ["web_search", "mcp"],
            "allowed_anthropic_betas": ["prompt-caching-2024-07-31"],
            "strip_fields": ["mcp_servers"],
        }
    )
    proxy2, app2 = _make_proxy(internal_pol, upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://proxy.test") as client:
        r2 = await client.post(
            "/anthropic/v1/messages",
            headers={
                "x-api-key": "a1.s1.sig",
                "anthropic-beta": "web-search-2025-03-05,prompt-caching-2024-07-31",
            },
            json=req_payload,
        )
    assert r2.status_code == 200
    sent2 = captured[0]
    assert [t["name"] for t in sent2["body"]["tools"]] == ["bash"]
    assert "mcp_servers" not in sent2["body"]
    assert sent2["body"]["custom_experimental_flag"] == {"nested": True}
    assert sent2["headers"]["anthropic-beta"] == "prompt-caching-2024-07-31"
    await proxy2.aclose()


# ---------------------------------------------------------------------------
# 3. Minimal mutations, GOOGLE_API_KEY support, unpriced charges, Codex OAuth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_minimal_mutations_gzip_and_google_api_key_fallback():
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        if "chat/completions" in str(request.url):
            raw_sse = (
                b'data: {"model":"gpt-5.4","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\n'
                b'data: [DONE]\n\n'
            )
            gz = gzip.compress(raw_sse)
            return httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "content-encoding": "gzip",
                    "content-length": str(len(gz)),
                    "x-upstream-id": "req-123",
                },
                content=gz,
            )
        if "generativelanguage.googleapis.com" in str(request.url):
            payload = json.dumps([{
                "modelVersion": "gemini-2.5-pro",
                "candidates": [{"content": {"parts": [{"text": "gem"}]}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "toolUsePromptTokenCount": 200,
                    "cachedContentTokenCount": 200,
                    "candidatesTokenCount": 50,
                    "thoughtsTokenCount": 50,
                },
            }]).encode()
            return httpx.Response(200, headers={"content-type": "application/json"}, content=payload)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"model": "gpt-5.4", "status": "completed", "usage": {"input_tokens": 50, "output_tokens": 10}},
        )

    internal = FakeInternalServer()
    # Set ONLY GOOGLE_API_KEY (unset GEMINI_API_KEY) to prove GeminiRoute accepts both!
    proxy, app = _make_proxy(internal, upstream, env={"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "google-fallback-key"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        # 1) Streaming chat/completions injects stream_options.include_usage=True AND strips gzip Content-Encoding
        r1 = await client.post(
            "/openai/v1/chat/completions",
            headers={"authorization": "Bearer a2.s1.sig"},
            json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        assert r1.status_code == 200
        assert "content-encoding" not in {k.lower() for k in r1.headers}
        assert "content-length" not in {k.lower() for k in r1.headers}
        assert r1.headers.get("x-upstream-id") == "req-123"
        assert b'"content":"ok"' in r1.content
        assert captured[-1]["body"]["stream_options"] == {"include_usage": True}

        # 2) Non-streaming chat/completions does NOT inject stream_options
        r2 = await client.post(
            "/openai/v1/chat/completions",
            headers={"authorization": "Bearer a2.s1.sig"},
            json={"model": "gpt-5.4", "messages": [{"role": "user", "content": "hi"}], "stream": False},
        )
        assert r2.status_code == 200
        assert "stream_options" not in captured[-1]["body"]

        # 3) Gemini accepts GOOGLE_API_KEY, strips ?key=, preserves ?alt=sse, uses corrected $0.125/MTok cache read
        r3 = await client.post(
            "/gemini/v1beta/models/gemini-2.5-pro:streamGenerateContent?key=a4.s1.sig&alt=sse",
            json={"contents": [{"parts": [{"text": "hi"}]}]},
        )
        assert r3.status_code == 200
        assert "key=" not in captured[-1]["url"]
        assert "alt=sse" in captured[-1]["url"]
        assert captured[-1]["headers"]["x-goog-api-key"] == "google-fallback-key"
        gem_charge = internal.charges[-1]
        assert gem_charge["usage"]["input"] == 1000
        assert gem_charge["usage"]["cached"] == 200
        assert gem_charge["usage"]["output"] == 100
        assert gem_charge["usage"]["reasoning"] == 50
        expected_gem_usd = round(1000 * 1.25e-6 + 200 * 0.125e-6 + 100 * 10e-6, 8)
        assert gem_charge["usd"] == pytest.approx(expected_gem_usd, abs=1e-8)

    await proxy.aclose()


@pytest.mark.asyncio
async def test_unpriced_model_never_fabricates_usd():
    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "model": "claude-unreleased-99",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 500, "output_tokens": 200},
            },
        )

    internal = FakeInternalServer(
        seats=[{"name": "a1", "group": "g1", "model": "anthropic/claude-unreleased-99", "harness": "claude-code"}]
    )
    proxy, app = _make_proxy(internal, upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        r = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": "a1.s1.sig"},
            json={"model": "claude-unreleased-99", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert r.status_code == 200
    assert len(internal.charges) == 1
    ch = internal.charges[0]
    assert ch["usd"] is None
    assert ch["unpriced"] is True
    assert ch["held_usd"] is None
    assert ch["tokens"] == 700
    await proxy.aclose()


@pytest.mark.asyncio
async def test_codex_oauth_local_auth_json_fallback_and_subscription_tag(tmp_path: Path):
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": json.loads(request.content),
        })
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"model": "gpt-5.4", "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
        )

    # Write local ~/.codex/auth.json WITHOUT setting CODEX_AUTH_JSON!
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "auth.json").write_text(
        json.dumps({
            "tokens": {
                "access_token": _make_jwt(time.time() + 3600),
                "refresh_token": "rt-codex-local",
                "account_id": "acct-local-999",
            }
        }),
        encoding="utf-8",
    )

    internal = FakeInternalServer()
    proxy, app = _make_proxy(internal, upstream, env={"HOME": str(tmp_path)}, subscription=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        r = await client.post(
            "/openai/v1/responses",
            headers={"authorization": "Bearer a2.s1.sig"},
            json={"model": "gpt-5.4", "input": "hi", "store": True},
        )
    assert r.status_code == 200
    assert captured[0]["url"] == "https://chatgpt.com/backend-api/codex/responses"
    assert captured[0]["headers"]["chatgpt-account-id"] == "acct-local-999"
    assert captured[0]["body"]["store"] is False
    assert internal.charges[-1]["subscription"] is True
    await proxy.aclose()

    # Explicit CODEX_AUTH_JSON takes precedence over local ~/.codex/auth.json
    captured.clear()
    explicit_blob = json.dumps({
        "tokens": {
            "access_token": _make_jwt(time.time() + 3600),
            "refresh_token": "rt-codex-env",
            "account_id": "acct-env-123",
        }
    })
    internal2 = FakeInternalServer()
    proxy2, app2 = _make_proxy(internal2, upstream, env={"HOME": str(tmp_path), "CODEX_AUTH_JSON": explicit_blob}, subscription=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://proxy.test") as client:
        r2 = await client.post(
            "/openai/v1/responses",
            headers={"authorization": "Bearer a2.s1.sig"},
            json={"model": "gpt-5.4", "input": "hi"},
        )
    assert r2.status_code == 200
    assert captured[0]["headers"]["chatgpt-account-id"] == "acct-env-123"
    await proxy2.aclose()


# ---------------------------------------------------------------------------
# 4. --upstream-proxy override on openai (keyless, never leaks OPENAI_API_KEY, $0.00)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upstream_proxy_overrides_openai_keyless_zero_usd():
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "headers": dict(request.headers), "body": json.loads(request.content)})
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "model": "Qwen/Qwen3-Coder-30B-A3B-Instruct",
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 10000, "completion_tokens": 2000},
            },
        )

    internal = FakeInternalServer()
    # Even with OPENAI_API_KEY set in env, --upstream-proxy routes to local-vllm.test keyless (NEVER leaks OPENAI_API_KEY)!
    proxy, app = _make_proxy(internal, upstream, upstream_proxy="http://local-vllm.test:8000")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        rv = await client.post(
            "/openai/v1/chat/completions",
            headers={"authorization": "Bearer a5.s1.sig"},
            json={"model": "Qwen/Qwen3-Coder-30B-A3B-Instruct", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert rv.status_code == 200
        assert captured[0]["url"] == "http://local-vllm.test:8000/v1/chat/completions"
        assert "authorization" not in captured[0]["headers"]
        assert internal.charges[-1]["usd"] == 0.0
        assert internal.charges[-1]["unpriced"] is False
        assert internal.charges[-1]["tokens"] == 12000

        # Dead /vllm/ route returns 404
        r_dead = await client.post(
            "/vllm/v1/chat/completions",
            headers={"authorization": "Bearer a5.s1.sig"},
            json={"model": "Qwen/Qwen3-Coder-30B-A3B-Instruct", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_dead.status_code == 404

    await proxy.aclose()

    # With SWARMORY_UPSTREAM_PROXY_KEY set, sends that key (never OPENAI_API_KEY)
    captured.clear()
    internal2 = FakeInternalServer()
    proxy2, app2 = _make_proxy(
        internal2,
        upstream,
        env={"SWARMORY_UPSTREAM_PROXY_KEY": "up-secret-key"},
        upstream_proxy="http://local-vllm.test:8000",
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://proxy.test") as client:
        r2 = await client.post(
            "/openai/v1/chat/completions",
            headers={"authorization": "Bearer a5.s1.sig"},
            json={"model": "Qwen/Qwen3-Coder-30B-A3B-Instruct", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert r2.status_code == 200
    assert captured[0]["headers"]["authorization"] == "Bearer up-secret-key"
    assert internal2.charges[-1]["usd"] == 0.0
    await proxy2.aclose()


# ---------------------------------------------------------------------------
# 5. OAuth <=10 seat guard, single-flight refresh, raw setup-token 401 fail-fast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_seat_guard_single_flight_refresh_and_setup_token_401(tmp_path: Path):
    # A. >10 seats rejected!
    with pytest.raises(OAuthError):
        OAuthManager.check_seat_limit(MAX_OAUTH_SEATS + 1)
    OAuthManager.check_seat_limit(MAX_OAUTH_SEATS)

    eleven_seats = [{"name": f"s{i}", "group": "g1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(11)]
    internal_11 = FakeInternalServer(seats=eleven_seats)
    proxy_11, app_11 = _make_proxy(
        internal_11,
        lambda req: httpx.Response(200, json={}),
        env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-valid"},
        subscription=True,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_11), base_url="http://proxy.test") as client:
        r = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": "s0.s1.sig"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert r.status_code == 403
    assert "<= 10" in r.text
    await proxy_11.aclose()

    # B. Single-flight refresh across 10 concurrent expired-token requests + atomic 0600 persist
    refresh_calls = 0

    async def refresh_and_api(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if "oauth/token" in str(request.url):
            refresh_calls += 1
            await asyncio.sleep(0.05)
            return httpx.Response(
                200,
                json={
                    "access_token": "sk-ant-oat01-fresh",
                    "refresh_token": "rt-new-2",
                    "expires_in": 7200,
                },
            )
        assert request.headers["authorization"] == "Bearer sk-ant-oat01-fresh"
        assert "oauth-2025-04-20" in request.headers["anthropic-beta"]
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 5}},
        )

    auth_file = tmp_path / "claude-creds.json"
    expired_blob = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-ant-oat01-expired",
            "refreshToken": "rt-old-1",
            "expiresAt": int((time.time() - 60) * 1000),
        }
    })
    ten_seats = [{"name": f"s{i}", "group": "g1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"} for i in range(10)]
    internal_10 = FakeInternalServer(seats=ten_seats)
    env_10 = {"CLAUDE_CODE_OAUTH_TOKEN": expired_blob}
    up_client = httpx.AsyncClient(transport=httpx.MockTransport(refresh_and_api))
    mgr = OAuthManager(env_10, http_client=up_client, local_auth_files={"anthropic": auth_file}, modal=False)
    proxy_10, app_10 = _make_proxy(
        internal_10,
        refresh_and_api,
        env=env_10,
        subscription=True,
        oauth_manager=mgr,
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_10), base_url="http://proxy.test") as client:
        resps = await asyncio.gather(*(
            client.post(
                "/anthropic/v1/messages",
                headers={"x-api-key": f"s{i}.s1.sig"},
                json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": f"hi {i}"}]},
            )
            for i in range(10)
        ))
    assert all(r.status_code == 200 for r in resps)
    assert refresh_calls == 1
    assert auth_file.is_file()
    assert stat.S_IMODE(os.stat(auth_file).st_mode) == 0o600
    saved = json.loads(auth_file.read_text())
    assert saved["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-fresh"
    await up_client.aclose()
    await proxy_10.aclose()

    # C. Modal mode persists to container-local /tmp (Volume-free!)
    mgr_modal = OAuthManager({"MODAL_TASK_ID": "ta-123"}, modal=None)
    assert mgr_modal.modal is True
    assert str(mgr_modal.persist_path_for("openai")).startswith("/tmp/swarmory-oauth/")

    # D. Failed refresh on refreshable token triggers /internal/pause with reason="auth_error"
    async def fail_refresh(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    internal_fail = FakeInternalServer()
    fail_client = httpx.AsyncClient(transport=httpx.MockTransport(fail_refresh))
    mgr_fail = OAuthManager({"CLAUDE_CODE_OAUTH_TOKEN": expired_blob}, http_client=fail_client, modal=False)
    with pytest.raises(OAuthRefreshError):
        await mgr_fail.preflight("anthropic", seat_count=2, min_ttl_s=300.0)

    proxy_fail, app_fail = _make_proxy(
        internal_fail,
        fail_refresh,
        env={"CLAUDE_CODE_OAUTH_TOKEN": expired_blob},
        subscription=True,
        oauth_manager=mgr_fail,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_fail), base_url="http://proxy.test") as client:
        rf = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": "a1.s1.sig"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert rf.status_code == 503
    assert len(internal_fail.pauses) == 1
    assert internal_fail.pauses[0]["reason"] == "auth_error"
    await fail_client.aclose()
    await proxy_fail.aclose()

    # E. Raw `claude setup-token` (refresh_token=None) receiving 401 MUST fail clearly with 401 (NO 300s pause loop!)
    internal_raw = FakeInternalServer()
    proxy_raw, app_raw = _make_proxy(
        internal_raw,
        lambda req: httpx.Response(401, json={"error": {"type": "authentication_error", "message": "expired"}}),
        env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-raw-setup-token"},
        subscription=True,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_raw), base_url="http://proxy.test") as client:
        r_raw = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": "a1.s1.sig"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert r_raw.status_code == 401
    assert r_raw.json()["error"]["type"] == "authentication_error"
    assert "no refresh_token" in r_raw.json()["error"]["message"]
    assert "sk-ant-oat01-raw-setup-token" not in r_raw.text  # never leak token!
    assert len(internal_raw.pauses) == 0  # NEVER loop 300s forever!
    assert len(internal_raw.holds) == 0
    assert internal_raw.charges[-1]["aborted"] is True
    assert issubclass(OAuthNonRefreshableError, OAuthRefreshError)
    await proxy_raw.aclose()


# ---------------------------------------------------------------------------
# 6. Shielded charge BEFORE stream close, 429 Retry-After respect, & --record-llm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shield_charge_before_eof_retry_after_and_record_llm(tmp_path: Path):
    # A. Verify charge completes BEFORE downstream stream EOF + --record-llm writes clean JSONL
    async def sse_upstream(request: httpx.Request) -> httpx.Response:
        async def gen():
            yield b'data: {"model":"vllm-qwen","choices":[{"delta":{"content":"hello "}}]}\n\n'
            yield b'data: {"model":"vllm-qwen","choices":[{"delta":{"content":"world"},"finish_reason":"stop"}],"usage":{"prompt_tokens":50,"completion_tokens":3}}\n\n'
            yield b'data: [DONE]\n\n'

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_AsyncBytes(gen()))

    rec_dir = tmp_path / "llm_calls"
    internal = FakeInternalServer(charge_delay_s=0.04)
    proxy, app = _make_proxy(
        internal,
        sse_upstream,
        upstream_proxy="http://local-vllm.test:8000",
        record_llm_dir=rec_dir,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        async with client.stream(
            "POST",
            "/openai/v1/chat/completions",
            headers={"authorization": "Bearer a5.s1.sig"},
            json={"model": "vllm-qwen", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        ) as resp:
            assert resp.status_code == 200
            chunks = [c async for c in resp.aiter_bytes()]
        assert len(internal.charges) == 1
        assert len(internal.holds) == 0
        assert b"world" in b"".join(chunks)

    rec_file = rec_dir / "a5.jsonl"
    assert rec_file.is_file()
    row = json.loads(rec_file.read_text().strip())
    assert set(row.keys()) == {"call_id", "seat", "group", "turn", "model", "request", "response", "usage", "usd", "finish_reason"}
    assert row["seat"] == "a5"
    assert row["group"] == "g1"
    assert row["turn"] == 1
    assert row["usd"] == 0.0
    assert row["finish_reason"] == "stop"
    assert row["response"]["text"] == "hello world"
    assert "token_ids" not in row["response"]
    assert "logprobs" not in row["response"]
    await proxy.aclose()

    # B. Explicit short Retry-After on repeated 429s is respected (NO forced 60 * 2**streak!),
    # while missing Retry-After uses per-(run_id, seat) exponential backoff.
    call_n = 0

    async def rate_limited(request: httpx.Request) -> httpx.Response:
        nonlocal call_n
        call_n += 1
        if request.headers.get("x-no-retry-after") == "1":
            return httpx.Response(429, json={"error": "rate limit"})
        return httpx.Response(429, headers={"retry-after": "3"}, json={"error": "rate limit"})

    int_a = FakeInternalServer(run_id="run-A")
    int_b = FakeInternalServer(run_id="run-B")
    p_multi = ProxyServer(
        env={"ANTHROPIC_API_KEY": "sk-ant-test"},
        runs={"run-A": ("http://a.test", int_a.gw_auth), "run-B": ("http://b.test", int_b.gw_auth)},
        outage_base_s=60.0,
        upstream_transport=httpx.MockTransport(rate_limited),
        internal_transport=httpx.MockTransport(
            lambda req: httpx.ASGITransport(app=int_a.asgi_app() if "a.test" in str(req.url) else int_b.asgi_app()).handle_async_request(req)
        ),
    )
    app_multi = create_app(p_multi)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_multi), base_url="http://proxy.test") as client:
        # Two consecutive 429s WITH Retry-After: 3 -> BOTH respect 3s (never 120s!)
        for _ in range(2):
            r = await client.post(
                "/anthropic/v1/messages",
                headers={"x-api-key": "a1.s1.sig", "x-swarmory-run": "run-A"},
                json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r.status_code == 429
        # Without Retry-After on run-B -> streak 0 -> 60s, streak 1 -> 120s (isolated from run-A)
        for _ in range(2):
            rb = await client.post(
                "/anthropic/v1/messages",
                headers={"x-api-key": "a1.s1.sig", "x-swarmory-run": "run-B", "x-no-retry-after": "1"},
                json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert rb.status_code == 429

    assert [p["seconds"] for p in int_a.pauses] == [pytest.approx(3.0, abs=0.1), pytest.approx(3.0, abs=0.1)]
    assert [p["seconds"] for p in int_b.pauses] == [pytest.approx(60.0, abs=0.1), pytest.approx(120.0, abs=0.1)]
    assert p_multi.streak[("run-A", "a1")] == 2
    assert p_multi.streak[("run-B", "a1")] == 2
    await p_multi.aclose()


# ---------------------------------------------------------------------------
# 7. 250 concurrent mock SSE streams — exact USD accounting & bounded RAM
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_250_concurrent_sse_streams_exact_usd_and_bounded_ram():
    n_streams = 250
    seats = [
        {
            "name": f"seat-{i}",
            "group": f"g{i % 5}",
            "model": (
                "anthropic/claude-sonnet-4-6"
                if i % 3 == 0
                else ("google/gemini-2.5-flash" if i % 3 == 1 else "openai/gpt-5.4-mini")
            ),
            "harness": "claude-code" if i % 3 == 0 else ("agy" if i % 3 == 1 else "codex"),
        }
        for i in range(n_streams)
    ]
    internal = FakeInternalServer(seats=seats)
    filler = "x" * 1024

    async def mock_sse_upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content)
        idx = int(body["metadata"]["stream_idx"]) if "metadata" in body else int(body["contents"][0]["parts"][0]["text"])

        async def gen():
            if "api.anthropic.com" in url:
                yield (
                    f'data: {{"type":"message_start","message":{{"model":"claude-sonnet-4-6","usage":'
                    f'{{"input_tokens":{1000 + idx},"cache_read_input_tokens":500,'
                    f'"cache_creation_input_tokens":200,"cache_creation":{{"ephemeral_1h_input_tokens":50}}}}}}}}\n\n'
                ).encode()
                for _ in range(16):
                    yield f'data: {{"type":"content_block_delta","delta":{{"type":"text_delta","text":"{filler}"}}}}\n\n'.encode()
                    await asyncio.sleep(0)
                yield (
                    f'data: {{"type":"message_delta","delta":{{"stop_reason":"end_turn"}},'
                    f'"usage":{{"output_tokens":{200 + idx},"server_tool_use":{{"web_search_requests":1}}}}}}\n\n'
                ).encode()
            elif "generativelanguage.googleapis.com" in url:
                for _ in range(16):
                    yield f'data: {{"modelVersion":"gemini-2.5-flash","candidates":[{{"content":{{"parts":[{{"text":"{filler}"}}]}}}}]}}\n\n'.encode()
                    await asyncio.sleep(0)
                yield (
                    f'data: {{"modelVersion":"gemini-2.5-flash","candidates":[{{"finishReason":"STOP"}}],'
                    f'"usageMetadata":{{"promptTokenCount":{5000 + idx},"cachedContentTokenCount":4000,'
                    f'"candidatesTokenCount":{300 + idx},"thoughtsTokenCount":100}}}}\n\n'
                ).encode()
            else:
                for _ in range(16):
                    yield f'data: {{"model":"gpt-5.4-mini","choices":[{{"delta":{{"content":"{filler}"}}}}]}}\n\n'.encode()
                    await asyncio.sleep(0)
                yield (
                    f'data: {{"model":"gpt-5.4-mini","choices":[{{"delta":{{}},"finish_reason":"stop"}}],'
                    f'"usage":{{"prompt_tokens":{2000 + idx},"prompt_tokens_details":{{"cached_tokens":1000}},'
                    f'"completion_tokens":{150 + idx}}}}}\n\n'
                    'data: [DONE]\n\n'
                ).encode()

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_AsyncBytes(gen()))

    proxy, app = _make_proxy(internal, mock_sse_upstream)
    await proxy.boot_run(internal.run_id)

    expected_total_usd = 0.0
    for i in range(n_streams):
        if i % 3 == 0:
            expected_total_usd += round(
                (1000 + i) * 3e-6 + 500 * 0.3e-6 + 150 * 3.75e-6 + 50 * 6e-6 + (200 + i) * 15e-6 + 0.01,
                8,
            )
        elif i % 3 == 1:
            expected_total_usd += round(
                (1000 + i) * 0.3e-6 + 4000 * 0.03e-6 + (400 + i) * 2.5e-6,
                8,
            )
        else:
            expected_total_usd += round(
                (1000 + i) * 0.75e-6 + 1000 * 0.075e-6 + (150 + i) * 4.5e-6,
                8,
            )

    tracemalloc.start()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
            limits=httpx.Limits(max_connections=300, max_keepalive_connections=300),
        ) as client:

            async def run_one(i: int) -> int:
                if i % 3 == 0:
                    path = "/anthropic/v1/messages"
                    hdrs = {"x-api-key": f"seat-{i}.s1.sig"}
                    body = {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "go"}], "stream": True, "metadata": {"stream_idx": i}}
                elif i % 3 == 1:
                    path = "/gemini/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
                    hdrs = {"x-goog-api-key": f"seat-{i}.s1.sig"}
                    body = {"contents": [{"parts": [{"text": str(i)}]}]}
                else:
                    path = "/openai/v1/chat/completions"
                    hdrs = {"authorization": f"Bearer seat-{i}.s1.sig"}
                    body = {"model": "gpt-5.4-mini", "messages": [{"role": "user", "content": "go"}], "stream": True, "metadata": {"stream_idx": i}}

                byte_count = 0
                async with client.stream("POST", path, headers=hdrs, json=body) as resp:
                    assert resp.status_code == 200
                    async for chunk in resp.aiter_bytes():
                        byte_count += len(chunk)
                return byte_count

            counts = await asyncio.gather(*(run_one(i) for i in range(n_streams)))
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(counts) == n_streams
    assert all(c > 16_000 for c in counts)
    assert len(internal.charges) == n_streams
    assert len(internal.holds) == 0
    actual_total_usd = sum(float(c["usd"]) for c in internal.charges)
    assert actual_total_usd == pytest.approx(expected_total_usd, abs=1e-6)
    assert peak_bytes < 64 << 20, f"Peak memory unexpectedly high: {peak_bytes / (1 << 20):.2f} MiB"
    await proxy.aclose()


@pytest.mark.asyncio
async def test_midstream_cancel_settles_hold_and_aux_routes():
    started = asyncio.Event()

    async def slow_sse(request: httpx.Request) -> httpx.Response:
        async def gen():
            yield b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6","usage":{"input_tokens":500}}}\n\n'
            started.set()
            await asyncio.sleep(5.0)
            yield b'data: {"type":"message_stop"}\n\n'

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_AsyncBytes(gen()))

    internal = FakeInternalServer(charge_delay_s=0.02)
    proxy, app = _make_proxy(internal, slow_sse)

    body_bytes = json.dumps({
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }).encode()
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/anthropic/v1/messages",
        "raw_path": b"/anthropic/v1/messages",
        "query_string": b"",
        "headers": [
            (b"x-api-key", b"a1.s1.sig"),
            (b"content-type", b"application/json"),
        ],
    }

    async def receive():
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    stream_resp = await proxy.handle(Request(scope, receive))
    assert isinstance(stream_resp, StreamingResponse)

    async def consume_until_cancelled():
        async for _ in stream_resp.body_iterator:
            pass

    task = asyncio.create_task(consume_until_cancelled())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(internal.charges) == 1
    assert internal.charges[0]["incomplete"] is True
    assert len(internal.holds) == 0

    # /healthz, /v1/models, /v1/messages/count_tokens
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        assert (await client.get("/healthz")).json() == {"ok": True}
        rm = await client.get("/anthropic/v1/models", headers={"x-api-key": "a1.s1.sig"})
        assert rm.status_code == 200
        assert rm.json()["data"][0]["id"] == "claude-sonnet-4-6"
        rc = await client.post(
            "/anthropic/v1/messages/count_tokens",
            headers={"x-api-key": "a1.s1.sig"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hello world"}]},
        )
        assert rc.status_code == 200
        assert rc.json()["input_tokens"] >= 1
    await proxy.aclose()

    # Gemini declarative policy strip
    seen_gem: list[dict[str, Any]] = []

    async def gem_upstream(request: httpx.Request) -> httpx.Response:
        seen_gem.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "modelVersion": "gemini-2.5-pro",
                "candidates": [{"finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20},
            },
        )

    int_gem = FakeInternalServer(
        proxy_policy={
            "strip_gemini_tool_keys": ["google_search", "url_context"],
            "strip_fields": ["cachedContent"],
        }
    )
    p_gem, app_gem = _make_proxy(int_gem, gem_upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_gem), base_url="http://proxy.test") as client:
        rgem = await client.post(
            "/gemini/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"x-goog-api-key": "a4.s1.sig"},
            json={
                "contents": [{"parts": [{"text": "hi"}]}],
                "cachedContent": "cached/123",
                "tools": [
                    {"google_search": {}, "url_context": {}},
                    {"functionDeclarations": [{"name": "bash"}]},
                ],
            },
        )
        assert rgem.status_code == 200
        assert "cachedContent" not in seen_gem[0]
        assert seen_gem[0]["tools"] == [{"functionDeclarations": [{"name": "bash"}]}]
    await p_gem.aclose()


@pytest.mark.asyncio
async def test_live_integration_with_v4_core_runtime_and_server(tmp_path: Path):
    """End-to-end test wiring ProxyServer directly to v4 core Runtime + Starlette server."""
    from swarmory.core import Runtime
    from swarmory.server import create_app as create_server_app

    rt = Runtime(
        tmp_path / "run",
        {
            "run_id": "e2e-v4",
            "seats": [{"name": "coder-1", "group": "g1", "model": "anthropic/claude-sonnet-4-6"}],
            "budget": {"usd": 0.02},
            "proxy_policy": {},
        },
        {"secret": "s3cr3t-v4", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok-v4"},
    )
    core_app = create_server_app(rt)
    tok = rt.proxy_token("coder-1")

    async def upstream(request: httpx.Request) -> httpx.Response:
        async def gen():
            yield b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6","usage":{"input_tokens":1000}}}\n\n'
            yield b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":500,"server_tool_use":{"web_search_requests":1}}}\n\n'

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_AsyncBytes(gen()))

    proxy = ProxyServer(
        env={"ANTHROPIC_API_KEY": "sk-ant-live-mock"},
        runs={"e2e-v4": ("http://core.local", "gw-tok-v4")},
        default_run="e2e-v4",
        upstream_transport=httpx.MockTransport(upstream),
        internal_transport=httpx.ASGITransport(app=core_app),
    )
    proxy_app = create_app(proxy)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.test") as client:
        r1 = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": tok},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        assert r1.status_code == 200
        assert rt.view().spent("run", "usd") == pytest.approx(0.0205, abs=1e-8)
        assert rt.view().spent("seat/coder-1", "tokens") == 1500

        r2 = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": tok},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "again"}], "stream": True},
        )
        assert r2.status_code == 402
        assert r2.headers.get("x-swarmory-reason") == "budget_exceeded"
        assert r2.json()["error"]["type"] == "budget_exceeded"

    await proxy.aclose()
    rt.close()


@pytest.mark.asyncio
async def test_unauthenticated_token_never_triggers_oauth_refresh_or_pause(tmp_path: Path):
    """Security regression: forged tokens targeting a real seat MUST NOT trigger OAuth refresh or /internal/pause."""
    from swarmory.core import Runtime
    from swarmory.server import create_app as create_server_app

    rt = Runtime(
        tmp_path / "run",
        {
            "run_id": "sec-oauth",
            "seats": [{"name": "a1", "group": "g1", "model": "anthropic/claude-sonnet-4-6", "harness": "claude-code"}],
            "budget": {"usd": 5.0},
        },
        {"secret": "real-secret", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"},
    )
    core_app = create_server_app(rt)

    refresh_attempts = 0

    async def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_attempts
        refresh_attempts += 1
        return httpx.Response(400, json={"error": "invalid_grant"})

    expired_blob = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-ant-oat01-expired",
            "refreshToken": "rt-expired",
            "expiresAt": int((time.time() - 120) * 1000),
        }
    })
    up_client = httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called))
    mgr = OAuthManager({"CLAUDE_CODE_OAUTH_TOKEN": expired_blob}, http_client=up_client, modal=False)
    proxy = ProxyServer(
        env={"CLAUDE_CODE_OAUTH_TOKEN": expired_blob},
        runs={"sec-oauth": ("http://core.local", "gw-tok")},
        default_run="sec-oauth",
        subscription=True,
        upstream_transport=httpx.MockTransport(fail_if_called),
        internal_transport=httpx.ASGITransport(app=core_app),
        oauth_manager=mgr,
    )
    proxy_app = create_app(proxy)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy.test") as client:
        r_bad = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": "a1.1.forgedsig"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_bad.status_code == 403
        assert refresh_attempts == 0
        assert rt.budgets.paused_wait("a1") == 0.0
        assert len(rt.budgets.holds) == 0

        r_real = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": rt.proxy_token("a1")},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_real.status_code == 503
        assert refresh_attempts == 1
        assert rt.budgets.paused_wait("a1") > 0.0
        assert len(rt.budgets.holds) == 0

    await up_client.aclose()
    await proxy.aclose()
    rt.close()

    internal_missing = FakeInternalServer()
    p_missing = ProxyServer(
        env={},
        runs={internal_missing.run_id: ("http://internal.test", internal_missing.gw_auth)},
        default_run=internal_missing.run_id,
        upstream_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        internal_transport=httpx.ASGITransport(app=internal_missing.asgi_app()),
    )
    app_missing = create_app(p_missing)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_missing), base_url="http://proxy.test") as client:
        rm = await client.post(
            "/anthropic/v1/messages",
            headers={"x-api-key": "a1.s1.sig"},
            json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert rm.status_code == 503
    assert len(internal_missing.holds) == 0
    assert internal_missing.charges[-1]["aborted"] is True
    assert internal_missing.charges[-1]["usd"] == 0.0
    await p_missing.aclose()


@pytest.mark.asyncio
async def test_load_proxy_policy_wired_into_proxy_server():
    """Contract regression: swarmory.config.load_proxy_policy() output works directly with ProxyServer."""
    from swarmory.config import load_proxy_policy

    assert load_proxy_policy({}) == {}

    blind_policy = load_proxy_policy({
        "blind": True,
        "strip_betas": ["interleaved-thinking-2025-05-14"],
        "strip_headers": ["x-debug-leak"],
    })
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": json.loads(request.content),
        })
        if "anthropic" in str(request.url):
            return httpx.Response(200, json={"model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 5}})
        if "openai" in str(request.url):
            return httpx.Response(200, json={"model": "gpt-5.4", "usage": {"input_tokens": 10, "output_tokens": 5}})
        return httpx.Response(
            200,
            json={"modelVersion": "gemini-2.5-pro", "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}},
        )

    internal = FakeInternalServer(proxy_policy=blind_policy)
    proxy, app = _make_proxy(internal, upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        ra = await client.post(
            "/anthropic/v1/messages",
            headers={
                "x-api-key": "a1.s1.sig",
                "anthropic-beta": "prompt-caching-2024-07-31,interleaved-thinking-2025-05-14,web-search-2025-03-05",
                "x-debug-leak": "secret",
            },
            json={
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": "hi"}],
                "mcp_servers": [{"name": "docs"}],
                "tools": [
                    {"type": "web_search_20250305", "name": "web_search"},
                    {"name": "edit_file", "input_schema": {"type": "object"}},
                ],
            },
        )
        assert ra.status_code == 200
        assert "mcp_servers" not in captured[-1]["body"]
        assert [t["name"] for t in captured[-1]["body"]["tools"]] == ["edit_file"]
        assert captured[-1]["headers"]["anthropic-beta"] == "prompt-caching-2024-07-31"
        assert "x-debug-leak" not in captured[-1]["headers"]

        ro = await client.post(
            "/openai/v1/responses",
            headers={"authorization": "Bearer a2.s1.sig"},
            json={"model": "gpt-5.4", "input": "hi", "store": True},
        )
        assert ro.status_code == 200
        assert captured[-1]["body"]["store"] is False

        rg = await client.post(
            "/gemini/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"x-goog-api-key": "a4.s1.sig"},
            json={
                "contents": [{"parts": [{"text": "hi"}]}],
                "tools": [{"googleSearch": {}, "urlContext": {}}, {"functionDeclarations": [{"name": "edit_file"}]}],
            },
        )
        assert rg.status_code == 200
        assert captured[-1]["body"]["tools"] == [{"functionDeclarations": [{"name": "edit_file"}]}]

    await proxy.aclose()


@pytest.mark.asyncio
async def test_codex_early_close_after_response_completed_bills_exact_usd():
    """Regression: Codex closes socket right after SSE response.completed -> exact USD, incomplete=False!"""
    got_completed = asyncio.Event()

    async def codex_sse(request: httpx.Request) -> httpx.Response:
        async def gen():
            yield b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n'
            yield (
                b'data: {"type":"response.completed","response":{"model":"gpt-5.4","status":"completed",'
                b'"usage":{"input_tokens":4000,"input_tokens_details":{"cached_tokens":2000},'
                b'"output_tokens":500,"output_tokens_details":{"reasoning_tokens":100}}}}\n\n'
            )
            got_completed.set()
            await asyncio.sleep(5.0)

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_AsyncBytes(gen()))

    internal = FakeInternalServer()
    proxy, _app = _make_proxy(internal, codex_sse)
    body_bytes = json.dumps({"model": "gpt-5.4", "input": "hi", "stream": True}).encode()
    scope = {
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/openai/v1/responses", "raw_path": b"/openai/v1/responses", "query_string": b"",
        "headers": [(b"authorization", b"Bearer a2.s1.sig"), (b"content-type", b"application/json")],
    }

    async def receive():
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    stream_resp = await proxy.handle(Request(scope, receive))
    assert isinstance(stream_resp, StreamingResponse)

    async def consume_until_completed():
        async for _chunk in stream_resp.body_iterator:
            if got_completed.is_set():
                await asyncio.sleep(0)

    task = asyncio.create_task(consume_until_completed())
    await asyncio.wait_for(got_completed.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(internal.charges) == 1
    assert len(internal.holds) == 0
    ch = internal.charges[0]
    assert ch["incomplete"] is False
    expected = round(2000 * 2.5e-6 + 2000 * 0.25e-6 + 500 * 15e-6, 8)
    assert ch["usd"] == pytest.approx(expected, abs=1e-8)
    assert ch["tokens"] == 4500
    assert ch["usage"]["reasoning"] == 100
    await proxy.aclose()


@pytest.mark.asyncio
async def test_budget_exceeded_402_distinct_from_rate_limit_429():
    """Over-budget hold returns 402 + budget_exceeded (never 429); upstream 429 stays 429 + pause."""
    class OverBudgetInternal(FakeInternalServer):
        def asgi_app(self) -> Starlette:
            app = super().asgi_app()
            async def deny_hold(request: Request) -> Response:
                return JSONResponse({"error": "over_budget", "detail": "run usd limit reached"}, status_code=402)
            app.router.routes[1] = Route("/internal/hold", deny_hold, methods=["POST"])
            return app

    internal = OverBudgetInternal()
    proxy, app = _make_proxy(internal, lambda req: httpx.Response(200, json={}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        r_openai = await client.post(
            "/openai/v1/responses",
            headers={"authorization": "Bearer a2.s1.sig"},
            json={"model": "gpt-5.4", "input": "hi"},
        )
        assert r_openai.status_code == 402
        assert r_openai.headers.get("x-swarmory-reason") == "budget_exceeded"
        assert r_openai.json()["error"]["type"] == "budget_exceeded"
        assert len(internal.pauses) == 0
    await proxy.aclose()


@pytest.mark.asyncio
async def test_interrupted_zero_token_priced_stream_not_marked_unpriced():
    """A priced model's stream cut off before any tokens arrive (e.g. op.stop) records usd=0.0, unpriced=False, incomplete=True."""
    started = asyncio.Event()

    class HangingZeroTokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            yield b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1","model":"gpt-5.4"}}\n\n'
            await asyncio.sleep(60)

    async def upstream(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=HangingZeroTokenStream())

    internal = FakeInternalServer()
    proxy, _app = _make_proxy(internal, upstream)
    req_body = json.dumps({"model": "gpt-5.4", "stream": True, "input": "hi"}).encode("utf-8")
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/openai/v1/responses", "raw_path": b"/openai/v1/responses", "query_string": b"",
        "headers": [(b"authorization", b"Bearer a2.s1.sig"), (b"content-type", b"application/json")],
        "path_params": {"path": "openai/v1/responses"},
    }
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": req_body, "more_body": False}
        return {"type": "http.disconnect"}

    stream_resp = await proxy.handle(Request(scope, receive))

    async def consume():
        async for _chunk in stream_resp.body_iterator:
            if started.is_set():
                await asyncio.sleep(0)

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(internal.charges) == 1
    ch = internal.charges[0]
    assert ch["incomplete"] is True
    assert ch["tokens"] == 0
    assert ch["unpriced"] is False
    assert ch["usd"] == 0.0
    await proxy.aclose()


@pytest.mark.asyncio
async def test_audit_fixes_frontier_prices_routes_job_token_and_pause_clear(tmp_path: Path):
    """Frontier fallback prices, /responses/compact, Gemini GET /models/<model>, job_proxy_token, and pause clear on charge."""
    from swarmory.core import OverBudget, Refusal, Runtime

    # 1. Frontier models present in FALLBACK_PRICES and priced accurately
    assert "gpt-6.2-astra" in FALLBACK_PRICES
    assert "gemini-4-neon" in FALLBACK_PRICES
    assert len(FALLBACK_PRICES) <= 20
    assert price_usage(FALLBACK_PRICES, "gpt-6.2-astra", {"input": 1_000_000, "output": 0}) > 0
    assert price_usage(FALLBACK_PRICES, "gemini-4-neon", {"input": 1_000_000, "output": 0}) > 0

    # 2. Codex /openai/v1/responses/compact and Gemini GET /v1beta/models/<model> & /v1/models/<model>
    assert resolve_route("POST", "/openai/v1/responses/compact") is not None
    assert resolve_route("GET", "/gemini/v1beta/models/gemini-4-neon") is not None
    assert resolve_route("GET", "/gemini/v1/models/gemini-2.5-pro") is not None

    captured_urls: list[str] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"model": "gpt-6.2-astra", "status": "completed", "usage": {"input_tokens": 200, "output_tokens": 50}},
        )

    internal = FakeInternalServer(
        seats=[
            {"name": "a2", "group": "g1", "model": "openai/gpt-6.2-astra", "harness": "codex"},
            {"name": "a4", "group": "g1", "model": "google/gemini-4-neon", "harness": "agy"},
        ]
    )
    proxy, app = _make_proxy(internal, upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
        rc = await client.post(
            "/openai/v1/responses/compact",
            headers={"authorization": "Bearer a2.1.sig"},
            json={"model": "gpt-6.2-astra", "input": "compact me"},
        )
        assert rc.status_code == 200
        assert captured_urls[-1].endswith("/v1/responses/compact")
        assert internal.charges[-1]["usd"] > 0

        rg = await client.get("/gemini/v1beta/models/gemini-4-neon", headers={"x-goog-api-key": "a4.1.sig"})
        assert rg.status_code == 200
        assert rg.json()["name"] == "models/gemini-4-neon"
        rg2 = await client.get("/gemini/v1/models/gemini-4-neon", headers={"x-goog-api-key": "a4.1.sig"})
        assert rg2.status_code == 200
        assert rg2.json()["name"] == "models/gemini-4-neon"
    await proxy.aclose()

    # 3. job_proxy_token bypasses cross-model model_mismatch while still enforcing budget + hold_ttl=300
    rt = Runtime(
        tmp_path / "rt",
        {
            "run_id": "job-tok-run",
            "seats": [{"name": "a1", "group": "g1", "model": "anthropic/claude-opus-4-6"}],
            "budget": {"usd": 0.5},
        },
        {"secret": "sec-job", "op": "op", "view": "view", "gateway": "gw"},
    )
    try:
        assert rt.budgets.hold_ttl == 300.0
        # Normal proxy token still rejects cross-provider model
        with pytest.raises(Refusal) as mm:
            rt.internal_hold({"token": rt.proxy_token("a1"), "call_id": "c-seat", "est_usd": 0.05, "model": "gpt-6.2-astra"})
        assert mm.value.kind == "model_mismatch"

        # Job proxy token allows cross-model call while enforcing budget cap
        jtok = rt.job_proxy_token("a1", "j1")
        h = rt.internal_hold({"token": jtok, "call_id": "c-job-ok", "est_usd": 0.1, "model": "gpt-6.2-astra"})
        assert h["ok"] is True and h["seat"] == "a1"
        with pytest.raises(OverBudget):
            rt.internal_hold({"token": jtok, "call_id": "c-job-over", "est_usd": 1.0, "model": "gpt-6.2-astra"})

        # 4. Lingering pause on seat is cleared when a successful meter.charge arrives
        rt.internal_pause({"seat": "a1", "seconds": 120.0, "reason": "rate_limit"})
        assert rt.budgets.paused_wait("a1") > 0
        rt.internal_charge({"call_id": "c-job-ok", "seat": "a1", "model": "gpt-6.2-astra", "usd": 0.05, "tokens": 100})
        assert rt.budgets.paused_wait("a1") == 0.0
        assert rt.turn_end("a1", {"turn": 1, "check_model": True})["status"] == "ok"
    finally:
        rt.close()

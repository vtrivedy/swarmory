"""End-to-end tests for Swarmory v4 external credential service proxying (/svc/<name>/<subpath>)."""

from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from starlette.applications import Starlette

from swarmory.config import load_design
from swarmory.core import Runtime
from swarmory.proxy import ProxyServer, create_app as create_proxy_app
from swarmory.server import create_app as create_server_app


class _AsyncBytes(httpx.AsyncByteStream):
    def __init__(self, agen):
        self._agen = agen

    async def __aiter__(self):
        async for chunk in self._agen:
            yield chunk

    async def aclose(self) -> None:
        await self._agen.aclose()


def _make_stack(
    tmp_path: Path,
    *,
    proxy_services: list[dict[str, Any]],
    upstream_handler,
    env: dict[str, str] | None = None,
    seats: list[dict[str, Any]] | None = None,
) -> tuple[Runtime, ProxyServer, Starlette]:
    secrets_cfg = {
        "secret": secrets.token_hex(32),
        "op": secrets.token_hex(16),
        "view": secrets.token_hex(16),
        "gateway": secrets.token_hex(16),
    }
    design = load_design({
        "seat": seats or [
            {"name": "ada", "model": "google/gemini-2.5-pro"},
            {"name": "bram", "model": "google/gemini-2.5-pro"},
        ],
        "proxy_service": proxy_services,
    })
    design["run_id"] = "svc-run-1"
    rt = Runtime(tmp_path / "run", design, secrets_cfg)
    srv_app = create_server_app(rt)
    proxy = ProxyServer(
        env=dict(env or {}),
        runs={"svc-run-1": ("http://internal.test", secrets_cfg["gateway"])},
        default_run="svc-run-1",
        upstream_transport=httpx.MockTransport(upstream_handler),
        internal_transport=httpx.ASGITransport(app=srv_app),
    )
    return rt, proxy, create_proxy_app(proxy)


async def _raw_asgi_request(
    app: Starlette,
    *,
    method: str,
    path: str,
    raw_path: bytes,
    headers: list[tuple[bytes, bytes]],
    body: bytes = b"",
    query_string: bytes = b"",
) -> tuple[int, bytes]:
    """Send an exact wire-level ASGI HTTP request without client-side URL normalization."""
    sent_body = False
    status_holder: list[int] = []
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            status_holder.append(msg["status"])
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": raw_path,
        "query_string": query_string,
        "headers": headers,
        "server": ("proxy.test", 80),
        "client": ("127.0.0.1", 12345),
    }
    await app(scope, receive, send)
    return status_holder[0], b"".join(chunks)


@pytest.mark.asyncio
async def test_bearer_service_injects_secret_strips_client_auth_and_supports_verbs(tmp_path: Path):
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({
            "method": request.method,
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": request.content,
        })
        if request.method == "HEAD":
            return httpx.Response(204, headers={"x-ratelimit-remaining": "4999"})
        return httpx.Response(
            201 if request.method == "POST" else 200,
            headers={"content-type": "application/json", "x-upstream-tag": "ok"},
            json={"repo": "myorg/app", "method": request.method},
        )

    rt, proxy, app = _make_stack(
        tmp_path,
        proxy_services=[
            {
                "name": "github",
                "upstream": "https://api.github.com/",
                "secret_env": "GITHUB_TOKEN",
                "auth": "bearer",
                "allow_methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
                "allow_paths": ["/repos/myorg/*"],
            }
        ],
        upstream_handler=upstream,
        env={"GITHUB_TOKEN": "ghp_real_secret_123"},
    )
    ada_tok = rt.proxy_token("ada")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
            r_get = await client.get(
                "/svc/github/repos/myorg/app?per_page=10",
                headers={
                    "authorization": f"Bearer {ada_tok}",
                    "cookie": "session=must-strip",
                    "accept": "application/vnd.github+json",
                },
            )
            assert r_get.status_code == 200
            assert r_get.json() == {"repo": "myorg/app", "method": "GET"}
            assert r_get.headers.get("x-upstream-tag") == "ok"

            sent = captured[-1]
            assert sent["method"] == "GET"
            assert sent["url"] == "https://api.github.com/repos/myorg/app?per_page=10"
            assert sent["headers"]["authorization"] == "Bearer ghp_real_secret_123"
            assert ada_tok not in sent["headers"]["authorization"]
            assert "cookie" not in sent["headers"]
            assert "x-api-key" not in sent["headers"]
            assert sent["headers"]["accept"] == "application/vnd.github+json"

            # Client authenticating via x-api-key also has x-api-key stripped before upstream call
            r_xak = await client.get(
                "/svc/github/repos/myorg/app/",
                headers={"x-api-key": ada_tok},
            )
            assert r_xak.status_code == 200
            assert captured[-1]["url"] == "https://api.github.com/repos/myorg/app/"
            assert "x-api-key" not in captured[-1]["headers"]
            assert captured[-1]["headers"]["authorization"] == "Bearer ghp_real_secret_123"

            # POST, PATCH, PUT, DELETE, HEAD all pass through with preserved content-type/body
            r_post = await client.post(
                "/svc/github/repos/myorg/app/issues",
                headers={"authorization": f"Bearer {ada_tok}", "content-type": "application/json"},
                json={"title": "bug"},
            )
            assert r_post.status_code == 201
            assert json.loads(captured[-1]["body"]) == {"title": "bug"}
            assert captured[-1]["headers"]["content-type"] == "application/json"

            for verb in ("PATCH", "PUT", "DELETE", "HEAD"):
                r_v = await client.request(
                    verb,
                    "/svc/github/repos/myorg/app/items/1",
                    headers={"authorization": f"Bearer {ada_tok}"},
                )
                assert r_v.status_code == (204 if verb == "HEAD" else 200)
                assert captured[-1]["method"] == verb
    finally:
        await proxy.aclose()
        rt.close()


@pytest.mark.asyncio
async def test_custom_header_query_and_none_auth_modes(tmp_path: Path):
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "query": parse_qsl(urlsplit(str(request.url)).query, keep_blank_values=True),
        })
        return httpx.Response(200, json={"ok": True})

    rt, proxy, app = _make_stack(
        tmp_path,
        proxy_services=[
            {
                "name": "hdrsvc",
                "upstream": "https://hdr.example.test",
                "secret_env": "CUSTOM_HDR_SECRET",
                "auth": "header:X-Custom-Key",
                "allow_paths": ["/*"],
            },
            {
                "name": "qsvc",
                "upstream": "https://query.example.test/v1",
                "secret_env": "QUERY_API_SECRET",
                "auth": "query:api_key",
                "allow_paths": ["/*"],
            },
            {
                "name": "pubsvc",
                "upstream": "https://public.example.test",
                "auth": "none",
                "allow_paths": ["/*"],
            },
        ],
        upstream_handler=upstream,
        env={
            "CUSTOM_HDR_SECRET": "hdr-secret-xyz",
            "QUERY_API_SECRET": "qry-secret-999",
        },
    )
    ada_tok = rt.proxy_token("ada")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
            # 1. header:X-Custom-Key replaces any client-supplied X-Custom-Key and strips proxy Bearer token
            r1 = await client.get(
                "/svc/hdrsvc/data/items",
                headers={
                    "authorization": f"Bearer {ada_tok}",
                    "X-Custom-Key": "client-spoofed-value",
                },
            )
            assert r1.status_code == 200
            s1 = captured[-1]
            assert s1["url"] == "https://hdr.example.test/data/items"
            assert s1["headers"]["x-custom-key"] == "hdr-secret-xyz"
            assert "authorization" not in s1["headers"]

            # 2. query:api_key strips client-supplied api_key (including duplicates/case variants) and appends real secret once
            r2 = await client.get(
                "/svc/qsvc/search?q=swarm&api_key=spoof1&API_KEY=spoof2&limit=5",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r2.status_code == 200
            s2 = captured[-1]
            assert urlsplit(s2["url"]).path == "/v1/search"
            assert "authorization" not in s2["headers"]
            assert s2["query"] == [("q", "swarm"), ("limit", "5"), ("api_key", "qry-secret-999")]

            # 3. auth="none" injects no upstream auth and still strips Swarmory proxy token
            r3 = await client.get(
                "/svc/pubsvc/status?verbose=1",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r3.status_code == 200
            s3 = captured[-1]
            assert s3["url"] == "https://public.example.test/status?verbose=1"
            assert "authorization" not in s3["headers"]
            assert "x-api-key" not in s3["headers"]

            # 4. Empty subpath normalizes to "/"
            r4 = await client.get(
                "/svc/pubsvc",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r4.status_code == 200
            assert captured[-1]["url"] == "https://public.example.test/"
    finally:
        await proxy.aclose()
        rt.close()


@pytest.mark.asyncio
async def test_streaming_sse_mcp_passthrough(tmp_path: Path):
    async def upstream(request: httpx.Request) -> httpx.Response:
        async def _events():
            yield b"event: endpoint\ndata: /messages?session=1\n\n"
            await asyncio.sleep(0.01)
            yield b'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'

        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
            stream=_AsyncBytes(_events()),
        )

    rt, proxy, app = _make_stack(
        tmp_path,
        proxy_services=[
            {
                "name": "mcp",
                "upstream": "https://mcp.example.test",
                "secret_env": "MCP_TOKEN",
                "auth": "bearer",
                "allow_paths": ["/sse", "/messages"],
            }
        ],
        upstream_handler=upstream,
        env={"MCP_TOKEN": "mcp-secret-token"},
    )
    ada_tok = rt.proxy_token("ada")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
            received: list[bytes] = []
            async with client.stream(
                "GET",
                "/svc/mcp/sse",
                headers={"authorization": f"Bearer {ada_tok}", "accept": "text/event-stream"},
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers.get("content-type", "").startswith("text/event-stream")
                async for chunk in resp.aiter_bytes():
                    received.append(chunk)
            joined = b"".join(received)
            assert b"event: endpoint" in joined
            assert b'"jsonrpc":"2.0"' in joined
    finally:
        await proxy.aclose()
        rt.close()


@pytest.mark.asyncio
async def test_fail_closed_security_checks_and_no_redirect_follow(tmp_path: Path):
    upstream_calls: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        upstream_calls.append({"method": request.method, "url": str(request.url), "headers": dict(request.headers)})
        if request.url.path.endswith("/redirect"):
            return httpx.Response(
                302,
                headers={"location": "https://evil.attacker.invalid/steal"},
            )
        if request.url.path.endswith("/boom"):
            raise httpx.ConnectError(f"failed to reach {request.url}")
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    rt, proxy, app = _make_stack(
        tmp_path,
        proxy_services=[
            {
                "name": "github",
                "upstream": "https://api.github.com",
                "secret_env": "GITHUB_TOKEN",
                "auth": "bearer",
                "allow_methods": ["GET", "POST"],
                "allow_paths": ["/repos/myorg/*"],
                "seats": ["ada"],
            },
            {
                "name": "missing_secret",
                "upstream": "https://missing.example.test",
                "secret_env": "UNSET_SECRET_VAR",
                "auth": "bearer",
                "allow_paths": ["/*"],
            },
            {
                "name": "qboom",
                "upstream": "https://boom.example.test",
                "secret_env": "BOOM_QUERY_SECRET",
                "auth": "query:api_key",
                "allow_paths": ["/*"],
            },
        ],
        upstream_handler=upstream,
        env={
            "GITHUB_TOKEN": "ghp_super_secret",
            "BOOM_QUERY_SECRET": "ultra-secret-query-val",
        },
    )
    ada_tok = rt.proxy_token("ada")
    bram_tok = rt.proxy_token("bram")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
            # 1. Unknown service -> 404
            r = await client.get("/svc/unknown/anything", headers={"authorization": f"Bearer {ada_tok}"})
            assert r.status_code == 404
            assert upstream_calls == []

            # 2. Missing proxy token -> 401
            r = await client.get("/svc/github/repos/myorg/app")
            assert r.status_code == 401
            assert upstream_calls == []

            # 3. Invalid proxy token -> 403, even on missing_secret service (proves auth runs BEFORE reading env secret!)
            r = await client.get(
                "/svc/missing_secret/ping",
                headers={"authorization": "Bearer ada.1.badsignature"},
            )
            assert r.status_code == 403
            assert upstream_calls == []

            # 4. Disallowed HTTP method -> 405
            r = await client.delete(
                "/svc/github/repos/myorg/app",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r.status_code == 405
            assert upstream_calls == []

            # 5. Disallowed paths -> 403
            for bad_path in ("/svc/github/user", "/svc/github/repos/other/x"):
                r = await client.get(bad_path, headers={"authorization": f"Bearer {ada_tok}"})
                assert r.status_code == 403
            assert upstream_calls == []

            # 6. Path traversal via percent-encoding (%2e%2e, %2f, %5c) -> 400
            for trav in (
                "/svc/github/repos/myorg/%2e%2e/other",
                "/svc/github/repos/myorg/%2E%2E/other",
                "/svc/github/repos/myorg/a%2fb",
                "/svc/github/repos/myorg/a%5cb",
                "/svc/github/repos/myorg/a%00b",
            ):
                r = await client.get(trav, headers={"authorization": f"Bearer {ada_tok}"})
                assert r.status_code == 400, f"expected 400 for {trav}, got {r.status_code}"
            assert upstream_calls == []

            # 6b. Literal '..', '.', and backslash sent at raw ASGI layer -> 400
            auth_hdr = [(b"authorization", f"Bearer {ada_tok}".encode())]
            for raw_p in (
                b"/svc/github/repos/myorg/../other",
                b"/svc/github/repos/myorg/./app",
                b"/svc/github/repos/myorg/a\\b",
            ):
                status, _ = await _raw_asgi_request(
                    app,
                    method="GET",
                    path=raw_p.decode("latin-1"),
                    raw_path=raw_p,
                    headers=auth_hdr,
                )
                assert status == 400, f"expected 400 for {raw_p!r}, got {status}"
            assert upstream_calls == []

            # 7. Seat allowlist: bram rejected (403), ada allowed (200)
            r_bram = await client.get(
                "/svc/github/repos/myorg/app",
                headers={"authorization": f"Bearer {bram_tok}"},
            )
            assert r_bram.status_code == 403
            assert upstream_calls == []

            r_ada = await client.get(
                "/svc/github/repos/myorg/app",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r_ada.status_code == 200
            assert len(upstream_calls) == 1

            # 8. Missing secret env var -> 503 (never calls upstream with empty auth)
            before = len(upstream_calls)
            r_miss = await client.get(
                "/svc/missing_secret/ping",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r_miss.status_code == 503
            assert len(upstream_calls) == before

            # 9. Redirect 302 returned directly without following or leaking secret
            before = len(upstream_calls)
            r_redir = await client.get(
                "/svc/github/repos/myorg/redirect",
                headers={"authorization": f"Bearer {ada_tok}"},
                follow_redirects=False,
            )
            assert r_redir.status_code == 302
            assert r_redir.headers.get("location") == "https://evil.attacker.invalid/steal"
            assert len(upstream_calls) == before + 1
            assert upstream_calls[-1]["url"] == "https://api.github.com/repos/myorg/redirect"

            # 10. Upstream HTTPError returns 502 and NEVER leaks query secret in error response
            r_boom = await client.get(
                "/svc/qboom/boom",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r_boom.status_code == 502
            assert "ultra-secret-query-val" not in r_boom.text

            # 11. Stale token after seat restart -> 403 (upstream never called)
            rt.op({"action": "restart", "seat": "ada", "key": "op-restart-ada"})
            before = len(upstream_calls)
            r_stale = await client.get(
                "/svc/github/repos/myorg/app",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r_stale.status_code == 403
            assert len(upstream_calls) == before
            # Fresh token works again
            fresh_tok = rt.proxy_token("ada")
            r_fresh = await client.get(
                "/svc/github/repos/myorg/app",
                headers={"authorization": f"Bearer {fresh_tok}"},
            )
            assert r_fresh.status_code == 200
            assert len(upstream_calls) == before + 1

            # 12. Per-seat per-service rate limit -> 429
            statuses = []
            for _ in range(32):
                rr = await client.get(
                    "/svc/github/repos/myorg/app",
                    headers={"authorization": f"Bearer {fresh_tok}"},
                )
                statuses.append(rr.status_code)
            assert 429 in statuses
    finally:
        await proxy.aclose()
        rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_cfg", "expected_key", "prefix"),
    [
        ({"GEMINI_API_KEY": "gem-primary-key", "GITHUB_TOKEN": "ghp_coexist"}, "gem-primary-key", "gemini"),
        ({"GOOGLE_API_KEY": "goog-fallback-key", "GITHUB_TOKEN": "ghp_coexist"}, "goog-fallback-key", "google"),
    ],
)
async def test_google_gemini_llm_route_coexists_with_proxy_services(
    tmp_path: Path,
    env_cfg: dict[str, str],
    expected_key: str,
    prefix: str,
):
    captured: list[dict[str, Any]] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "headers": dict(request.headers)})
        if "generativelanguage.googleapis.com" in str(request.url):
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={
                    "modelVersion": "gemini-2.5-pro",
                    "candidates": [{"content": {"parts": [{"text": "hello"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 50},
                },
            )
        return httpx.Response(200, json={"service": "github", "ok": True})

    rt, proxy, app = _make_stack(
        tmp_path,
        proxy_services=[
            {
                "name": "github",
                "upstream": "https://api.github.com",
                "secret_env": "GITHUB_TOKEN",
                "auth": "bearer",
                "allow_paths": ["/repos/myorg/*"],
            }
        ],
        upstream_handler=upstream,
        env=env_cfg,
    )
    ada_tok = rt.proxy_token("ada")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.test") as client:
            # 1. External credential service works
            r_svc = await client.get(
                "/svc/github/repos/myorg/app",
                headers={"authorization": f"Bearer {ada_tok}"},
            )
            assert r_svc.status_code == 200
            assert r_svc.json() == {"service": "github", "ok": True}
            assert captured[-1]["headers"]["authorization"] == "Bearer ghp_coexist"

            # 2. Google/Gemini LLM route works on the exact same ProxyServer instance
            r_gem = await client.post(
                f"/{prefix}/v1beta/models/gemini-2.5-pro:generateContent?key={ada_tok}",
                json={"contents": [{"parts": [{"text": "hi"}]}]},
            )
            assert r_gem.status_code == 200
            assert captured[-1]["headers"]["x-goog-api-key"] == expected_key
            assert "key=" not in captured[-1]["url"]
            assert captured[-1]["url"] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"

            # Verify Gemini call was metered in Runtime while /svc/github did not create fake LLM spend
            charges = [ev for ev in rt.log.iter_events() if ev.kind == "meter.charge"]
            assert len(charges) == 1
            assert charges[0].body["seat"] == "ada"
            assert charges[0].body["tokens"] == 450
    finally:
        await proxy.aclose()
        rt.close()

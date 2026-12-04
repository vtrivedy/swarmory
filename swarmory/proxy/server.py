"""Stateless async minimal-mutation LLM proxy (Starlette + httpx, Volume-free)."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import math
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route as StarletteRoute

from swarmory.proxy.credentials import (
    OAuthError,
    OAuthManager,
    OAuthNonRefreshableError,
    OAuthRefreshError,
    Route,
    SignedRequest,
    resolve_route,
)
from swarmory.proxy.usage import (
    FALLBACK_PRICES,
    UsageExtractor,
    estimate_usd,
    is_model_snapshot,
    load_pricing_catalog,
    lookup_price,
    merge_pricing_tables,
    price_usage,
    refresh_pricing_cache,
    strip_provider,
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SAFE_AGENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DAY_S, MAX_BODY_BYTES, ERROR_SNIPPET_BYTES = 24 * 3600, 32 << 20, 4096
RATE_WINDOW_S, RATE_LIMIT = 60.0, 30
DEFAULT_PRICING_REFRESH_S = 3600.0
OAUTH_HARNESSES = frozenset({"claude-code", "codex"})
_BAD_SUBPATH_TOKENS: tuple[str, ...] = ("\x00", "\r", "\n", "\\", "%2e", "%2f", "%5c", "%00")

STRIP_REQ_HEADERS: frozenset[str] = frozenset({
    "authorization", "x-api-key", "x-goog-api-key", "cookie", "x-swarmory-run",
    "host", "connection", "content-length", "transfer-encoding", "keep-alive",
    "proxy-connection", "te", "upgrade", "accept-encoding",
})
STRIP_RESP_HEADERS: frozenset[str] = frozenset({
    "content-encoding", "content-length", "transfer-encoding",
    "connection", "keep-alive", "proxy-connection", "te", "upgrade",
})


@dataclass
class _CallCtx:
    run_id: str
    server_url: str
    auth: str
    route: Route
    signed: SignedRequest
    use_sub: bool
    agent_count: int
    max_oauth_agents: int | None
    method: str
    subpath: str
    clean_q: str
    base_headers: dict[str, str]
    out_body: bytes
    req_dict: dict[str, Any]
    call_id: str
    agent: str
    team: str | None
    turn: int | None
    hold_model: str
    prices: dict[str, dict[str, Any]]


def _explicit_retry_delay(headers: httpx.Headers | dict[str, str], body: bytes) -> float | None:
    """Parse explicit upstream Retry-After header or JSON retryDelay/resets_* hint, or None if absent."""
    wait: float | None = None
    if after := (headers.get("retry-after") or "").strip():
        try:
            wait = float(after)
        except ValueError:
            with contextlib.suppress(TypeError, ValueError):
                wait = parsedate_to_datetime(after).timestamp() - time.time()
    if wait is None and (m := re.search(rb'"(retryDelay|resets_in_seconds|resets_at)"\s*:\s*"?(\d+(?:\.\d+)?)s?"?\s*[,}\]]', body)):
        wait = float(m[2]) - (time.time() if m[1] == b"resets_at" else 0.0)
    if wait is None or not math.isfinite(wait):
        return None
    return min(max(1.0, wait), DAY_S)


def _extract_client_token_with_source(request: Request) -> tuple[str, bool]:
    auth = request.headers.get("authorization") or ""
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    if hdr_tok := (request.headers.get("x-api-key") or request.headers.get("x-goog-api-key") or bearer).strip():
        return hdr_tok, False
    q_tok = (request.query_params.get("key") or "").strip()
    return q_tok, bool(q_tok)


def _filter_csv_header(headers: dict[str, str], name: str, keep: Callable[[str], bool]) -> None:
    if name not in headers:
        return
    kept = [tok for raw in headers[name].split(",") if (tok := raw.strip()) and keep(tok)]
    if kept:
        headers[name] = ",".join(kept)
    else:
        headers.pop(name, None)


def _apply_proxy_policy(
    req: dict[str, Any], headers: dict[str, str], proto: str, route_key: str, policy: dict[str, Any]
) -> bool:
    """Apply ONLY explicitly configured declarative `proxy_policy` rules (empty `{}` is a no-op)."""
    if not policy:
        return False
    mutated = False
    for fld in policy.get("strip_fields") or ():
        if isinstance(fld, str) and fld in req:
            req.pop(fld, None)
            mutated = True
    if policy.get("force_store_false") and proto == "openai":
        if route_key.endswith("responses") and req.get("store") is not False:
            req["store"], mutated = False, True
        elif not route_key.endswith("responses") and "store" in req:
            req.pop("store", None)
            mutated = True

    prefixes = tuple(str(p).lower() for p in (policy.get("strip_tool_prefixes") or ()) if isinstance(p, str) and p)
    gkeys = frozenset(str(k) for k in (policy.get("strip_gemini_tool_keys") or ()) if isinstance(k, str) and k)
    if isinstance(req.get("tools"), list) and (prefixes or gkeys):
        kept = []
        for t in req["tools"]:
            if not isinstance(t, dict):
                kept.append(t)
                continue
            if proto == "gemini":
                nt = {k: v for k, v in t.items() if k not in gkeys and not k.lower().startswith(prefixes)}
                mutated = mutated or len(nt) != len(t)
                if nt:
                    kept.append(nt)
            else:
                fn = t.get("function") if isinstance(t.get("function"), dict) else {}
                vals = (str(t.get("type") or "").lower(), str(t.get("name") or "").lower(), str(fn.get("name") or "").lower())
                if prefixes and any(v.startswith(prefixes) for v in vals):
                    mutated = True
                    continue
                kept.append(t)
        if len(kept) != len(req["tools"]):
            mutated = True
        req["tools"] = kept

    if proto == "anthropic" and isinstance(allow := policy.get("allowed_anthropic_betas"), (list, tuple)):
        allow_set = {str(b).strip() for b in allow if isinstance(b, str) and b.strip()}
        _filter_csv_header(headers, "anthropic-beta", lambda b: b in allow_set)

    if isinstance(deny := policy.get("strip_betas"), (list, tuple)):
        deny_set = {str(b).strip().lower() for b in deny if isinstance(b, str) and b.strip()}
        if deny_set:
            for hname in ("anthropic-beta", "openai-beta"):
                _filter_csv_header(headers, hname, lambda b, ds=deny_set: b.lower() not in ds)

    for h in policy.get("strip_headers") or ():
        if isinstance(h, str) and h.strip():
            headers.pop(h.strip().lower(), None)
    return mutated


def _match_service_path(raw_path: str) -> tuple[str, str] | None:
    p = raw_path.lstrip("/")
    if not p.startswith("svc/"):
        return None
    name, _, subpath = p[4:].partition("/")
    return (name, subpath) if name else None


def _normalize_service_subpath(raw_subpath: str) -> str | None:
    if any(tok in raw_subpath.lower() for tok in _BAD_SUBPATH_TOKENS):
        return None
    segments = raw_subpath.split("/")
    if any(seg in (".", "..") for seg in segments):
        return None
    kept = [seg for seg in segments if seg]
    if not kept:
        return "/"
    return "/" + "/".join(kept) + ("/" if raw_subpath.endswith("/") else "")


def _clean_query(query: str, *, strip_key: bool) -> str:
    if not query or not strip_key:
        return query
    return urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() != "key"])


def _apply_service_auth(
    svc: dict[str, Any],
    env: dict[str, str],
    headers: dict[str, str],
    raw_query: str,
    *,
    strip_query_key: bool = False,
) -> tuple[dict[str, str], str, str | None]:
    auth_mode = str(svc.get("auth") or "bearer")
    out_hdrs = dict(headers)
    clean_q = _clean_query(raw_query, strip_key=strip_query_key)
    if auth_mode == "none":
        return out_hdrs, clean_q, None

    secret_env = svc.get("secret_env")
    val = (env.get(secret_env) or "").strip() if isinstance(secret_env, str) and secret_env else ""
    if not val:
        return out_hdrs, raw_query, f"service {svc.get('name')!r} credential unavailable ({secret_env})"

    if auth_mode == "bearer":
        out_hdrs["authorization"] = f"Bearer {val}"
        return out_hdrs, clean_q, None
    if auth_mode.startswith("header:"):
        if hdr_name := auth_mode.removeprefix("header:").strip():
            out_hdrs[hdr_name.lower()] = val
            return out_hdrs, clean_q, None
        return out_hdrs, raw_query, f"service {svc.get('name')!r} has invalid auth header"
    if auth_mode.startswith("query:"):
        if param := auth_mode.removeprefix("query:").strip():
            pairs = [(k, v) for k, v in parse_qsl(clean_q, keep_blank_values=True) if k.lower() != param.lower()]
            pairs.append((param, val))
            return out_hdrs, urlencode(pairs), None
        return out_hdrs, raw_query, f"service {svc.get('name')!r} has invalid auth query param"
    return out_hdrs, raw_query, f"service {svc.get('name')!r} has unsupported auth mode"


def _forward_headers(raw_headers: Any, *, force_json: bool = True) -> dict[str, str]:
    out = {k.lower(): v for k, v in raw_headers.items() if k.lower() not in STRIP_REQ_HEADERS}
    if force_json:
        out["content-type"] = "application/json"
    return out


def _downstream_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in STRIP_RESP_HEADERS}


def _missing_cred_label(route: Route, *, use_sub: bool) -> str:
    if use_sub and route.login_var:
        return str(route.login_var)
    return " or ".join(route.env_keys)


def _agent_info(boot: dict[str, Any], name: str) -> dict[str, Any] | None:
    if not name:
        return None
    return next((a for a in (boot.get("agents") or ()) if isinstance(a, dict) and a.get("name") == name), None)


async def _read_bounded(resp: httpx.Response, limit: int) -> bytes:
    buf = bytearray()
    try:
        async for chunk in resp.aiter_bytes():
            if len(buf) < limit:
                buf.extend(chunk[: limit - len(buf)])
    finally:
        await resp.aclose()
    return bytes(buf)


class ProxyServer:
    """Stateless async minimal-mutation pass-through LLM proxy."""

    def __init__(
        self,
        *,
        env: dict[str, str] | None = None,
        runs: dict[str, tuple[str, str]] | None = None,
        default_run: str | None = None,
        subscription: bool = False,
        upstream_proxy: str | None = None,
        record_llm_dir: str | Path | None = None,
        upstream_timeout: float = 900.0,
        charge_retries: int = 8,
        outage_base_s: float = 60.0,
        pricing_refresh_s: float = DEFAULT_PRICING_REFRESH_S,
        pricing_cache_path: str | Path | None = None,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        internal_transport: httpx.AsyncBaseTransport | None = None,
        pricing_transport: httpx.AsyncBaseTransport | None = None,
        oauth_manager: OAuthManager | None = None,
    ):
        self.env = dict(os.environ if env is None else env)
        self.runs: dict[str, tuple[str, str]] = dict(runs or {})
        self.default_run = default_run
        self.subscription = subscription
        self.upstream_proxy = (upstream_proxy or self.env.get("SWARMORY_UPSTREAM_PROXY") or "").strip() or None
        rec = record_llm_dir or self.env.get("SWARMORY_RECORD_LLM_DIR")
        self.record_llm_dir = Path(rec) if rec else None
        self.charge_retries, self.outage_base_s = charge_retries, outage_base_s
        self.pricing_refresh_s = float(pricing_refresh_s)
        self._pricing_cache_path = Path(pricing_cache_path) if pricing_cache_path else None
        self._pricing_transport = pricing_transport

        self._upstream_client = httpx.AsyncClient(
            http2=False,
            limits=httpx.Limits(max_connections=600, max_keepalive_connections=200),
            timeout=httpx.Timeout(connect=15.0, read=upstream_timeout, write=60.0, pool=30.0),
            transport=upstream_transport,
        )
        self._internal_client = httpx.AsyncClient(
            http2=False,
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=15.0),
            transport=internal_transport,
        )
        self._pricing_client = httpx.AsyncClient(
            http2=False,
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=10.0),
            follow_redirects=True,
            transport=pricing_transport,
        )
        self.oauth = oauth_manager or OAuthManager(self.env, http_client=self._upstream_client)
        self.base_prices: dict[str, dict[str, Any]] = load_pricing_catalog(cache_path=self._pricing_cache_path)
        self.boot_cache: dict[str, dict[str, Any]] = {}
        self.prices_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self.streak: dict[tuple[str, str], int] = {}
        self.rate_hist: dict[tuple[str, str, str], deque[float]] = {}
        self.avg_usd: dict[str, tuple[float, int]] = {}
        self._record_locks: dict[str, asyncio.Lock] = {}
        self._pricing_task: asyncio.Task[None] | None = None

    def _should_refresh_prices(self) -> bool:
        if self.env.get("SWARMORY_PRICING_OFFLINE", "").lower() in ("1", "true"):
            return False
        if self._pricing_transport is not None or (self.env.get("SWARMORY_PRICING_URL") or "").strip():
            return True
        return "PYTEST_CURRENT_TEST" not in os.environ

    def _prices_for_run(self, boot: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return merge_pricing_tables(self.base_prices, boot.get("prices"))

    async def refresh_prices(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """Asynchronously refresh LiteLLM pricing without blocking the event loop."""
        if not force and not self._should_refresh_prices():
            return self.base_prices
        fetched = await refresh_pricing_cache(
            client=self._pricing_client,
            cache_path=self._pricing_cache_path,
            url=(self.env.get("SWARMORY_PRICING_URL") or "").strip() or None,
            ttl_seconds=self.pricing_refresh_s,
            force=force,
        )
        if fetched:
            self.base_prices = merge_pricing_tables(FALLBACK_PRICES, fetched)
            for rid, boot in self.boot_cache.items():
                self.prices_cache[rid] = self._prices_for_run(boot)
        return self.base_prices

    def start_pricing_refresh(self) -> None:
        if self._pricing_task is not None or not self._should_refresh_prices():
            return

        async def _loop() -> None:
            while True:
                with contextlib.suppress(Exception):
                    await self.refresh_prices()
                await asyncio.sleep(max(1.0, self.pricing_refresh_s))

        self._pricing_task = asyncio.create_task(_loop())

    async def aclose(self) -> None:
        if self._pricing_task is not None:
            self._pricing_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pricing_task
            self._pricing_task = None
        for client in (self._pricing_client, self._upstream_client, self._internal_client):
            await client.aclose()

    async def _internal_json(
        self, server_url: str, auth: str, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        url = f"{server_url.rstrip('/')}{path}"
        hdrs = {"Authorization": f"Bearer {auth}"}
        resp = await (
            self._internal_client.get(url, headers=hdrs)
            if method == "GET"
            else self._internal_client.post(url, headers=hdrs, json=body or {})
        )
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"error": resp.text}
        return resp.status_code, data if isinstance(data, dict) else {"data": data}

    async def boot_run(self, run_id: str) -> dict[str, Any]:
        target = self.runs.get(run_id) if (run_id and RUN_ID_RE.match(run_id)) else None
        if not target:
            raise LookupError(f"unknown run {run_id!r}")
        code, data = await self._internal_json(target[0], target[1], "GET", "/internal/boot")
        if code != 200:
            raise RuntimeError(f"internal boot failed ({code}): {data}")
        self.boot_cache[run_id] = data
        self.prices_cache[run_id] = self._prices_for_run(data)
        return data

    def _rate_ok(self, run_id: str, agent: str, route_key: str) -> bool:
        now = time.monotonic()
        q = self.rate_hist.setdefault((run_id, agent, route_key), deque())
        while q and now - q[0] > RATE_WINDOW_S:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return False
        q.append(now)
        return True

    async def _post_charge(self, server_url: str, auth: str, payload: dict[str, Any], *, run_id: str | None = None) -> bool:
        for attempt in range(max(1, self.charge_retries)):
            try:
                code, resp = await self._internal_json(server_url, auth, "POST", "/internal/charge", payload)
                if code == 200:
                    usd = resp.get("usd") if resp.get("usd") is not None else (resp.get("body") or {}).get("usd")
                    if run_id and isinstance(usd, (int, float)) and usd > 0:
                        u, n = self.avg_usd.get(run_id, (0.0, 0))
                        self.avg_usd[run_id] = (u + float(usd), n + 1)
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
        return False

    async def _post_aborted(
        self, server_url: str, auth: str, *, call_id: str, agent: str, model: str, status: int, run_id: str, ms: int = 0, use_sub: bool = False
    ) -> None:
        payload = {
            "call_id": call_id, "agent": agent, "model": model, "asked_model": model,
            "usd": 0.0, "unpriced": False, "subscription": use_sub, "tokens": 0, "usage": {},
            "aborted": True, "incomplete": False, "status": status, "ms": ms,
        }
        await asyncio.shield(self._post_charge(server_url, auth, payload, run_id=run_id))

    async def _post_pause(self, server_url: str, auth: str, agent: str, reason: str, wait_s: float, call_id: str) -> None:
        with contextlib.suppress(httpx.HTTPError):
            await self._internal_json(
                server_url, auth, "POST", "/internal/pause",
                {"agent": agent, "reason": reason, "seconds": round(wait_s, 3), "until_wall": round(time.time() + wait_s, 3), "release_call_id": call_id},
            )

    def _canonical_model(self, boot: dict[str, Any], agent_hint: str, route_name: str, asked: str) -> str:
        if (info := _agent_info(boot, agent_hint)) and (cfg := info.get("model")):
            if cfg in (asked, f"{route_name}/{asked}", f"gemini/{asked}") or is_model_snapshot(asked, cfg):
                return str(cfg)
        return asked

    def _uses_sub(self, agent_info: dict[str, Any] | None) -> bool:
        return bool(self.subscription and agent_info and agent_info.get("harness") in OAUTH_HARNESSES)

    def _is_self_hosted(self, route: Route, *, use_sub: bool) -> bool:
        if use_sub and route.login_var:
            return False
        return bool(route.self_hosted) or (route.protocol == "openai" and bool(self.upstream_proxy))

    async def _sign_or_error(
        self,
        route: Route,
        *,
        server_url: str,
        auth: str,
        run_id: str,
        call_id: str,
        agent: str,
        model: str,
        use_sub: bool,
        agent_count: int,
        max_oauth_agents: int | None = None,
        force_refresh: bool = False,
        failed_token: str | None = None,
        ms: int = 0,
    ) -> tuple[SignedRequest | None, Response | None]:
        try:
            signed = (
                await self.oauth.get_signed(
                    route.name, agent_count=agent_count, max_agents=max_oauth_agents,
                    force_refresh=force_refresh, failed_token=failed_token,
                )
                if (use_sub and route.login_var)
                else route.sign_api_key(self.env, upstream_proxy=self.upstream_proxy)
            )
        except OAuthNonRefreshableError as exc:
            await self._post_aborted(server_url, auth, call_id=call_id, agent=agent, model=model, status=401, run_id=run_id, ms=ms, use_sub=use_sub)
            return None, JSONResponse(route.error_body(401, str(exc), error_type="authentication_error"), status_code=401)
        except OAuthRefreshError as exc:
            await asyncio.shield(self._post_pause(server_url, auth, agent, "auth_error", 300.0, call_id))
            return None, JSONResponse(route.error_body(503, str(exc)), status_code=503)
        except OAuthError as exc:
            if force_refresh:
                await asyncio.shield(self._post_pause(server_url, auth, agent, "auth_error", 300.0, call_id))
                return None, JSONResponse(route.error_body(503, str(exc)), status_code=503)
            await self._post_aborted(server_url, auth, call_id=call_id, agent=agent, model=model, status=403, run_id=run_id, ms=ms, use_sub=use_sub)
            return None, JSONResponse(route.error_body(403, str(exc)), status_code=403)
        if signed is None:
            if force_refresh:
                await asyncio.shield(self._post_pause(server_url, auth, agent, "auth_error", 300.0, call_id))
                return None, JSONResponse(route.error_body(503, "OAuth credentials unavailable"), status_code=503)
            await self._post_aborted(server_url, auth, call_id=call_id, agent=agent, model=model, status=503, run_id=run_id, ms=ms, use_sub=use_sub)
            msg = f"proxy holds no {route.name} credential ({_missing_cred_label(route, use_sub=use_sub)})"
            return None, JSONResponse(route.error_body(503, msg), status_code=503)
        return signed, None

    async def _prepare_request(
        self, request: Request, run_id: str, err_fn: Callable[[int, str], dict[str, Any]]
    ) -> tuple[bytes, str, bool, dict[str, Any], Response | None]:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return b"", "", False, {}, JSONResponse(err_fn(413, "request exceeds 32 MB"), status_code=413)
        token, from_query = _extract_client_token_with_source(request)
        if not token:
            return b"", "", False, {}, JSONResponse(err_fn(401, "missing proxy token"), status_code=401)
        try:
            boot = self.boot_cache[run_id] if run_id in self.boot_cache else await self.boot_run(run_id)
        except Exception as exc:
            return b"", "", False, {}, JSONResponse(err_fn(503, f"server unavailable: {exc}"), status_code=503)
        return body, token, from_query, boot, None

    async def _check_auth(
        self,
        server_url: str,
        auth: str,
        token: str,
        run_id: str,
        rate_key: str,
        err_fn: Callable[[int, str], dict[str, Any]],
        *,
        prefix: str = "chk",
        allowed_agents: list[str] | None = None,
        rate_msg: str = "non-model route rate limit exceeded",
        agent_msg: str = "agent not allowed",
        hide_exc_msg: bool = False,
    ) -> tuple[dict[str, Any] | None, Response | None]:
        try:
            code, info = await self._internal_json(
                server_url, auth, "POST", "/internal/hold",
                {"token": token, "call_id": f"{prefix}-{secrets.token_hex(6)}", "est_usd": 0.0, "check_only": True},
            )
        except httpx.HTTPError as exc:
            detail = type(exc).__name__ if hide_exc_msg else str(exc)
            return None, JSONResponse(err_fn(503, f"server check failed: {detail}"), status_code=503)
        if code != 200:
            return None, JSONResponse(err_fn(code, info.get("detail") or info.get("error", "unauthorized")), status_code=code)
        agent = str(info.get("agent") or "")
        if allowed_agents is not None and agent not in allowed_agents:
            return None, JSONResponse(err_fn(403, agent_msg.format(agent=agent)), status_code=403)
        if not self._rate_ok(run_id, agent, rate_key):
            return None, JSONResponse(err_fn(429, rate_msg), status_code=429)
        return info, None

    async def _record_llm_call(
        self, ctx: _CallCtx, model: str, resp_body: dict[str, Any], usage: dict[str, Any], usd: float | None, finish_reason: str | None
    ) -> None:
        if self.record_llm_dir is None:
            return
        safe = SAFE_AGENT_RE.sub("_", ctx.agent).strip(".") or "unknown"
        line = json.dumps({
            "call_id": ctx.call_id, "agent": ctx.agent, "team": ctx.team, "turn": ctx.turn,
            "model": model, "request": ctx.req_dict, "response": resp_body,
            "usage": usage, "usd": usd, "finish_reason": finish_reason,
        }, ensure_ascii=False) + "\n"
        async with self._record_locks.setdefault(safe, asyncio.Lock()):
            self.record_llm_dir.mkdir(parents=True, exist_ok=True)
            with (self.record_llm_dir / f"{safe}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line)

    async def handle(self, request: Request) -> Response:
        run_id = (request.headers.get("x-swarmory-run") or self.default_run or "").strip()
        target = self.runs.get(run_id) if (run_id and RUN_ID_RE.match(run_id)) else None
        if not target:
            return JSONResponse({"error": "unknown run"}, status_code=404)
        server_url, auth = target

        raw_b = request.scope.get("raw_path")
        raw_req_path = raw_b.decode("latin-1").split("?", 1)[0] if isinstance(raw_b, (bytes, bytearray)) and raw_b else request.url.path
        if (svc_hit := _match_service_path(raw_req_path)) is not None:
            return await self._handle_service(request, run_id, server_url, auth, svc_hit[0], svc_hit[1])

        resolved = resolve_route(request.method, request.url.path)
        if not resolved:
            return JSONResponse({"error": f"proxy does not serve {request.method} {request.url.path}"}, status_code=404)
        route, is_model_call, route_key, subpath, path_model = resolved

        body, token, _from_q, boot, err_resp = await self._prepare_request(request, run_id, route.error_body)
        if err_resp is not None:
            return err_resp

        prices = self.prices_cache.setdefault(run_id, self._prices_for_run(boot))
        if not is_model_call:
            return await self._handle_aux(run_id, server_url, auth, route, route_key, token, body, prices, path_model=path_model)

        try:
            req = json.loads(body) if body else None
        except (ValueError, RecursionError):
            req = None
        if not isinstance(req, dict):
            return JSONResponse(route.error_body(400, "JSON object body required"), status_code=400)
        asked = (req.get("model") if isinstance(req.get("model"), str) else "") or (path_model or "")
        if not asked:
            return JSONResponse(route.error_body(400, "model is required"), status_code=400)

        agent_hint = token.rsplit(".", 2)[0] if "." in token else ""
        hint_sub = self._uses_sub(_agent_info(boot, agent_hint))
        hold_model = self._canonical_model(boot, agent_hint, route.name, asked)
        call_id = f"c-{secrets.token_hex(8)}"
        u, n = self.avg_usd.get(run_id, (0.0, 0))
        est = estimate_usd(prices, hold_model, len(body), (u / n) if n else 0.0, self_hosted=self._is_self_hosted(route, use_sub=hint_sub))

        # Authenticate token & reserve hold BEFORE refreshing boot_cache, touching OAuth, or pausing agents!
        try:
            code, hold = await self._internal_json(
                server_url, auth, "POST", "/internal/hold",
                {"token": token, "call_id": call_id, "est_usd": est, "model": hold_model},
            )
        except httpx.HTTPError as exc:
            return JSONResponse(route.error_body(503, f"server hold failed: {exc}"), status_code=503)
        if code != 200:
            msg = hold.get("detail") or hold.get("error", "hold refused")
            if code == 402:
                return JSONResponse(
                    route.error_body(402, msg, error_type="budget_exceeded"),
                    status_code=402,
                    headers={"X-Swarmory-Reason": "budget_exceeded"},
                )
            return JSONResponse(route.error_body(code, msg), status_code=code)

        agent = str(hold.get("agent") or agent_hint)
        agent_info = _agent_info(boot, agent)
        if agent_info is None:
            # Refresh cached boot metadata when an agent was added dynamically via op.add.
            with contextlib.suppress(Exception):
                boot = await self.boot_run(run_id)
                prices = self.prices_cache[run_id]
                agent_info = _agent_info(boot, agent)
        agents = boot.get("agents") or ()
        agent_count = len(agents) if isinstance(agents, list) else 1
        boot_limits = boot.get("limits") if isinstance(boot.get("limits"), dict) else {}
        max_oauth_agents = boot_limits.get("max_oauth_agents")
        use_sub = self._uses_sub(agent_info)
        hold_model = self._canonical_model(boot, agent, route.name, asked)
        policy = hold.get("proxy_policy") if isinstance(hold.get("proxy_policy"), dict) else (boot.get("proxy_policy") if isinstance(boot.get("proxy_policy"), dict) else {})

        signed, sign_err = await self._sign_or_error(
            route, server_url=server_url, auth=auth, run_id=run_id, call_id=call_id,
            agent=agent, model=hold_model, use_sub=use_sub, agent_count=agent_count, max_oauth_agents=max_oauth_agents,
        )
        if sign_err is not None or signed is None:
            return sign_err or JSONResponse(route.error_body(503, "credentials unavailable"), status_code=503)

        mutated = False
        if route_key.endswith("chat/completions") and req.get("stream") is True:
            opts = req.get("stream_options") if isinstance(req.get("stream_options"), dict) else {}
            if opts.get("include_usage") is not True:
                req["stream_options"], mutated = {**opts, "include_usage": True}, True
        if signed.is_codex_oauth and route_key.endswith("responses") and req.get("store") is not False:
            req["store"], mutated = False, True

        base_headers = _forward_headers(request.headers)
        if _apply_proxy_policy(req, base_headers, route.protocol, route_key, policy):
            mutated = True
        out_body = json.dumps(req, ensure_ascii=False).encode("utf-8") if mutated else body

        ctx = _CallCtx(
            run_id=run_id, server_url=server_url, auth=auth, route=route, signed=signed, use_sub=use_sub,
            agent_count=agent_count, max_oauth_agents=max_oauth_agents, method=request.method, subpath=subpath,
            clean_q=_clean_query(request.url.query, strip_key=(route.protocol == "gemini")),
            base_headers=base_headers, out_body=out_body, req_dict=req, call_id=call_id, agent=agent,
            team=hold.get("team") or (agent_info or {}).get("team"), turn=hold.get("turn"),
            hold_model=hold_model, prices=prices,
        )
        return await self._forward_upstream(ctx)

    async def _handle_service(
        self, request: Request, run_id: str, server_url: str, auth: str, svc_name: str, raw_subpath: str
    ) -> Response:
        svc_err = lambda _s, m: {"error": m}
        body, token, token_from_query, boot, err_resp = await self._prepare_request(request, run_id, svc_err)
        if err_resp is not None:
            return err_resp

        svc = next((s for s in (boot.get("proxy_services") or ()) if isinstance(s, dict) and s.get("name") == svc_name), None)
        if svc is None:
            return JSONResponse({"error": f"unknown proxy service {svc_name!r}"}, status_code=404)
        method = request.method.upper()
        if method not in (svc.get("allow_methods") or ()):
            return JSONResponse({"error": f"method {method} not allowed for service {svc_name!r}"}, status_code=405)
        norm_path = _normalize_service_subpath(raw_subpath)
        if norm_path is None:
            return JSONResponse({"error": "invalid service path"}, status_code=400)
        if not any(fnmatch.fnmatchcase(norm_path, pat) for pat in (svc.get("allow_paths") or ())):
            return JSONResponse({"error": f"path {norm_path!r} not allowed for service {svc_name!r}"}, status_code=403)

        _info, auth_resp = await self._check_auth(
            server_url, auth, token, run_id, f"svc:{svc_name}", svc_err,
            prefix="svc", allowed_agents=svc.get("agents"),
            rate_msg=f"rate limit exceeded for service {svc_name!r}",
            agent_msg=f"agent {{agent!r}} not allowed for service {svc_name!r}",
            hide_exc_msg=True,
        )
        if auth_resp is not None:
            return auth_resp

        up_hdrs, query_str, auth_err = _apply_service_auth(
            svc, self.env, _forward_headers(request.headers, force_json=False), request.url.query, strip_query_key=token_from_query
        )
        if auth_err is not None:
            return JSONResponse({"error": auth_err}, status_code=503)

        upstream_url = str(svc["upstream"]).rstrip("/") + norm_path + (f"?{query_str}" if query_str else "")
        req = self._upstream_client.build_request(method, upstream_url, headers=up_hdrs, content=body or None)
        try:
            resp = await self._upstream_client.send(req, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            return JSONResponse({"error": f"upstream request failed for service {svc_name!r}: {type(exc).__name__}"}, status_code=502)

        async def _stream_svc():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            except httpx.HTTPError:
                pass
            finally:
                with contextlib.suppress(Exception):
                    await resp.aclose()

        return StreamingResponse(_stream_svc(), status_code=resp.status_code, headers=_downstream_headers(resp.headers))

    async def _handle_aux(
        self, run_id: str, server_url: str, auth: str, route: Route, route_key: str, token: str, body: bytes, prices: dict[str, Any], *, path_model: str | None = None
    ) -> Response:
        info, err_resp = await self._check_auth(server_url, auth, token, run_id, route_key, route.error_body)
        if err_resp is not None or info is None:
            return err_resp or JSONResponse(route.error_body(403, "unauthorized"), status_code=403)
        if route_key.endswith("/models/*") and path_model:
            return JSONResponse({"name": f"models/{path_model}", "displayName": path_model, "supportedGenerationMethods": ["generateContent", "countTokens"]})
        if route_key.endswith("/models") or route_key == "models":
            models = [strip_provider(info["model"])] if info.get("model") else sorted(prices)
            return JSONResponse(route.static_models(models))
        est_toks = max(1, len(body) // 4)
        return JSONResponse({"input_tokens": est_toks, "totalTokens": est_toks})

    async def _open_upstream(self, ctx: _CallCtx) -> httpx.Response:
        path_q = ctx.subpath + (f"?{ctx.clean_q}" if ctx.clean_q else "")
        up_hdrs, up_path = ctx.signed.sign(dict(ctx.base_headers), path_q)
        url = ctx.signed.base_url.rstrip("/") + "/" + up_path.lstrip("/")
        return await self._upstream_client.send(
            self._upstream_client.build_request(ctx.method, url, headers=up_hdrs, content=ctx.out_body),
            stream=True,
        )

    async def _settle_call(self, ctx: _CallCtx, extractor: UsageExtractor, *, status: int, t0: float, disconnected: bool) -> None:
        summary = extractor.finish()
        used = summary.to_dict()
        resp_model = summary.model or ctx.hold_model
        toks = summary.total_tokens
        has_usage = toks > 0 or summary.web_searches > 0
        # If terminal completion arrived (e.g. Codex closing socket right after response.completed), never mark incomplete.
        incomplete = disconnected and not summary.completed
        if ctx.signed.self_hosted:
            usd: float | None = 0.0
            unpriced = False
        elif has_usage:
            computed = price_usage(ctx.prices, resp_model, used, asked_model=ctx.hold_model, self_hosted=False)
            usd, unpriced = (None, True) if computed is None else (computed, False)
        else:
            unpriced = (not incomplete) or (lookup_price(ctx.prices, resp_model, ctx.hold_model) is None)
            usd = 0.0 if (incomplete and not unpriced) else None

        if not incomplete:
            self.streak[(ctx.run_id, ctx.agent)] = 0
        payload = {
            "call_id": ctx.call_id, "agent": ctx.agent, "model": resp_model, "asked_model": ctx.hold_model,
            "usd": usd, "unpriced": unpriced, "subscription": ctx.use_sub, "tokens": toks, "usage": used,
            "aborted": False, "incomplete": incomplete, "status": status, "ms": int((time.monotonic() - t0) * 1000),
        }
        await asyncio.shield(self._post_charge(ctx.server_url, ctx.auth, payload, run_id=ctx.run_id))
        if self.record_llm_dir is not None:
            await asyncio.shield(self._record_llm_call(ctx, resp_model, extractor.recorded_response(), used, usd, summary.finish_reason))

    async def _forward_upstream(self, ctx: _CallCtx) -> Response:
        t0, skey = time.monotonic(), (ctx.run_id, ctx.agent)
        try:
            resp = await self._open_upstream(ctx)
        except httpx.HTTPError as exc:
            streak = self.streak.get(skey, 0)
            self.streak[skey] = streak + 1
            await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.agent, "outage", min(self.outage_base_s * (2 ** streak), 3600.0), ctx.call_id))
            return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        # Single-flight OAuth refresh + 1 retry on 401 (non-refreshable tokens fail cleanly with 401!)
        if resp.status_code == 401 and ctx.signed.is_oauth:
            await resp.aclose()
            refreshed, sign_err = await self._sign_or_error(
                ctx.route, server_url=ctx.server_url, auth=ctx.auth, run_id=ctx.run_id, call_id=ctx.call_id,
                agent=ctx.agent, model=ctx.hold_model, use_sub=ctx.use_sub, agent_count=ctx.agent_count,
                max_oauth_agents=ctx.max_oauth_agents,
                force_refresh=True, failed_token=ctx.signed.token_snapshot, ms=int((time.monotonic() - t0) * 1000),
            )
            if sign_err is not None or refreshed is None:
                return sign_err or JSONResponse(ctx.route.error_body(503, "OAuth credentials unavailable"), status_code=503)
            ctx.signed = refreshed
            try:
                resp = await self._open_upstream(ctx)
            except httpx.HTTPError as exc:
                await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.agent, "outage", self.outage_base_s, ctx.call_id))
                return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        status, resp_headers = resp.status_code, _downstream_headers(resp.headers)
        if status == 429 or status >= 500:
            err_body = await _read_bounded(resp, ERROR_SNIPPET_BYTES)
            streak = self.streak.get(skey, 0)
            self.streak[skey] = streak + 1
            explicit = _explicit_retry_delay(resp.headers, err_body)
            wait_s = explicit if explicit is not None else min(self.outage_base_s * (2 ** streak), 3600.0)
            await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.agent, "rate_limit" if status == 429 else "outage", wait_s, ctx.call_id))
            return Response(content=err_body, status_code=status, headers=resp_headers)

        if not 200 <= status < 300:
            err_body = await _read_bounded(resp, MAX_BODY_BYTES)
            await self._post_aborted(
                ctx.server_url, ctx.auth, call_id=ctx.call_id, agent=ctx.agent, model=ctx.hold_model,
                status=status, run_id=ctx.run_id, ms=int((time.monotonic() - t0) * 1000), use_sub=ctx.use_sub,
            )
            return Response(content=err_body, status_code=status, headers=resp_headers)

        extractor = UsageExtractor(ctx.route.protocol, resp.headers.get("content-type", ""), record=(self.record_llm_dir is not None))

        async def _stream_body():
            eof_reached = settled = False
            try:
                async for chunk in resp.aiter_bytes():
                    extractor.feed(chunk)
                    yield chunk
                eof_reached = True
                with contextlib.suppress(Exception):
                    await resp.aclose()
                settled = True
                await self._settle_call(ctx, extractor, status=status, t0=t0, disconnected=False)
            except httpx.HTTPError:
                pass
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await resp.aclose()
                if not settled:
                    settled = True
                    await self._settle_call(ctx, extractor, status=status, t0=t0, disconnected=True)
                raise
            finally:
                if not settled:
                    with contextlib.suppress(Exception):
                        await resp.aclose()
                    settled = True
                    await self._settle_call(ctx, extractor, status=status, t0=t0, disconnected=not eof_reached)

        return StreamingResponse(_stream_body(), status_code=status, headers=resp_headers)


def create_app(proxy: ProxyServer) -> Starlette:
    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        proxy.start_pricing_refresh()
        try:
            yield
        finally:
            await proxy.aclose()

    return Starlette(
        routes=[
            StarletteRoute("/healthz", lambda _req: JSONResponse({"ok": True}), methods=["GET"]),
            StarletteRoute("/{path:path}", proxy.handle, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]),
        ],
        lifespan=lifespan,
    )

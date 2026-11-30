"""Stateless async minimal-mutation LLM proxy (Starlette + httpx, Volume-free)."""

from __future__ import annotations

import argparse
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
from typing import Any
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
    OpenAICompatRoute,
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
SAFE_SEAT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DAY_S, MAX_BODY_BYTES, ERROR_SNIPPET_BYTES = 24 * 3600, 32 << 20, 4096
RATE_WINDOW_S, RATE_LIMIT = 60.0, 30
DEFAULT_PRICING_REFRESH_S = 3600.0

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
    route: Any
    signed: SignedRequest
    use_sub: bool
    seat_count: int
    method: str
    subpath: str
    clean_q: str
    base_headers: dict[str, str]
    out_body: bytes
    req_dict: dict[str, Any]
    call_id: str
    seat: str
    group: str | None
    turn: int | None
    hold_model: str
    est: float
    prices: dict[str, dict[str, Any]]


def _explicit_retry_delay(headers: httpx.Headers | dict[str, str], body: bytes) -> float | None:
    """Parse explicit upstream Retry-After header or JSON retryDelay/resets_* hint, or None if absent."""
    after = (headers.get("retry-after") or "").strip()
    wait: float | None = None
    if after:
        try:
            wait = float(after)
        except ValueError:
            try:
                wait = parsedate_to_datetime(after).timestamp() - time.time()
            except (TypeError, ValueError):
                wait = None
    if wait is None:
        m = re.search(rb'"(retryDelay|resets_in_seconds|resets_at)"\s*:\s*"?(\d+(?:\.\d+)?)s?"?\s*[,}\]]', body)
        if m:
            wait = float(m[2]) - (time.time() if m[1] == b"resets_at" else 0.0)
    if wait is None or not math.isfinite(wait):
        return None
    return min(max(1.0, wait), DAY_S)


def _retry_delay(headers: httpx.Headers | dict[str, str], body: bytes, default_s: float = 60.0) -> float:
    explicit = _explicit_retry_delay(headers, body)
    return explicit if explicit is not None else default_s


def _extract_client_token_with_source(request: Request) -> tuple[str, bool]:
    auth = request.headers.get("authorization") or ""
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    hdr_tok = (
        request.headers.get("x-api-key")
        or request.headers.get("x-goog-api-key")
        or bearer
        or ""
    ).strip()
    if hdr_tok:
        return hdr_tok, False
    q_tok = (request.query_params.get("key") or "").strip()
    return q_tok, bool(q_tok)


def _extract_client_token(request: Request) -> str:
    return _extract_client_token_with_source(request)[0]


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
            req["store"] = False
            mutated = True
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

    if proto == "anthropic" and isinstance(allow := policy.get("allowed_anthropic_betas"), (list, tuple)) and "anthropic-beta" in headers:
        allow_set = {str(b).strip() for b in allow if isinstance(b, str) and b.strip()}
        safe = [b.strip() for b in headers["anthropic-beta"].split(",") if b.strip() in allow_set]
        if safe:
            headers["anthropic-beta"] = ",".join(safe)
        else:
            headers.pop("anthropic-beta", None)

    if isinstance(deny := policy.get("strip_betas"), (list, tuple)):
        deny_set = {str(b).strip().lower() for b in deny if isinstance(b, str) and b.strip()}
        for hname in ("anthropic-beta", "openai-beta"):
            if deny_set and hname in headers:
                kept_b = [b.strip() for b in headers[hname].split(",") if b.strip().lower() not in deny_set]
                if kept_b:
                    headers[hname] = ",".join(kept_b)
                else:
                    headers.pop(hname, None)

    for h in policy.get("strip_headers") or ():
        if isinstance(h, str) and h.strip():
            headers.pop(h.strip().lower(), None)
    return mutated


_BAD_SUBPATH_TOKENS: tuple[str, ...] = ("\x00", "\r", "\n", "\\", "%2e", "%2f", "%5c", "%00")


def _match_service_path(raw_path: str) -> tuple[str, str] | None:
    p = raw_path.lstrip("/")
    if not p.startswith("svc/"):
        return None
    rest = p[4:]
    if "/" in rest:
        name, subpath = rest.split("/", 1)
    else:
        name, subpath = rest, ""
    return (name, subpath) if name else None


def _normalize_service_subpath(raw_subpath: str) -> str | None:
    low = raw_subpath.lower()
    if any(tok in low for tok in _BAD_SUBPATH_TOKENS):
        return None
    if not raw_subpath:
        return "/"
    segments = raw_subpath.split("/")
    if any(seg in (".", "..") for seg in segments):
        return None
    kept = [seg for seg in segments if seg]
    if not kept:
        return "/"
    trailing = "/" if raw_subpath.endswith("/") else ""
    return "/" + "/".join(kept) + trailing


def _apply_service_auth(
    svc: dict[str, Any],
    env: dict[str, str],
    headers: dict[str, str],
    raw_query: str,
    *,
    strip_query_key: bool = False,
) -> tuple[dict[str, str], str, str | None]:
    auth_mode = str(svc.get("auth") or "bearer")
    secret_env = svc.get("secret_env")
    out_hdrs = dict(headers)
    if auth_mode == "none":
        return out_hdrs, _clean_query(raw_query, strip_key=strip_query_key), None

    val = (env.get(secret_env) or "").strip() if isinstance(secret_env, str) and secret_env else ""
    if not val:
        return out_hdrs, raw_query, f"service {svc.get('name')!r} credential unavailable ({secret_env})"

    if auth_mode == "bearer":
        out_hdrs["authorization"] = f"Bearer {val}"
        return out_hdrs, _clean_query(raw_query, strip_key=strip_query_key), None
    if auth_mode.startswith("header:"):
        hdr_name = auth_mode[len("header:"):].strip()
        if not hdr_name:
            return out_hdrs, raw_query, f"service {svc.get('name')!r} has invalid auth header"
        out_hdrs[hdr_name.lower()] = val
        return out_hdrs, _clean_query(raw_query, strip_key=strip_query_key), None
    if auth_mode.startswith("query:"):
        param = auth_mode[len("query:"):].strip()
        if not param:
            return out_hdrs, raw_query, f"service {svc.get('name')!r} has invalid auth query param"
        drop = {param.lower()} | ({"key"} if strip_query_key else set())
        pairs = [(k, v) for k, v in parse_qsl(raw_query, keep_blank_values=True) if k.lower() not in drop]
        pairs.append((param, val))
        return out_hdrs, urlencode(pairs), None
    return out_hdrs, raw_query, f"service {svc.get('name')!r} has unsupported auth mode"


def _forward_headers(raw_headers: Any, *, force_json: bool = True) -> dict[str, str]:
    out = {k.lower(): v for k, v in raw_headers.items() if k.lower() not in STRIP_REQ_HEADERS}
    if force_json:
        out["content-type"] = "application/json"
    return out


def _clean_query(query: str, *, strip_key: bool) -> str:
    if not query or not strip_key:
        return query
    return urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() != "key"])


def _downstream_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in STRIP_RESP_HEADERS}


def _missing_cred_label(route: Any, *, use_sub: bool) -> str:
    if use_sub and route.login_var:
        return str(route.login_var)
    if keys := getattr(route, "env_keys", None):
        return " or ".join(keys)
    return str(route.env_key)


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
        self._uds_clients: dict[str, httpx.AsyncClient] = {}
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
        if self._pricing_transport is not None or (self.env.get("SWARMORY_PROXY_PRICES") or "").strip():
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
            url=(self.env.get("SWARMORY_PROXY_PRICES") or "").strip() or None,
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
        await self._pricing_client.aclose()
        await self._upstream_client.aclose()
        await self._internal_client.aclose()
        for c in self._uds_clients.values():
            await c.aclose()
        self._uds_clients.clear()

    def _internal_http(self, server_url: str) -> tuple[httpx.AsyncClient, str]:
        if server_url.startswith("unix://"):
            uds = server_url[len("unix://"):]
            if uds not in self._uds_clients:
                self._uds_clients[uds] = httpx.AsyncClient(http2=False, transport=httpx.AsyncHTTPTransport(uds=uds), timeout=15.0)
            return self._uds_clients[uds], "http://localhost"
        return self._internal_client, server_url.rstrip("/")

    async def _internal_json(
        self, server_url: str, auth: str, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        client, base = self._internal_http(server_url)
        hdrs = {"Authorization": f"Bearer {auth}"}
        resp = await (client.get(f"{base}{path}", headers=hdrs) if method == "GET" else client.post(f"{base}{path}", headers=hdrs, json=body or {}))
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

    def _rate_ok(self, run_id: str, seat: str, route_key: str) -> bool:
        now = time.monotonic()
        q = self.rate_hist.setdefault((run_id, seat, route_key), deque())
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
        self,
        server_url: str,
        auth: str,
        *,
        call_id: str,
        seat: str,
        model: str,
        status: int,
        run_id: str,
        ms: int = 0,
        use_sub: bool = False,
    ) -> None:
        await asyncio.shield(
            self._post_charge(
                server_url,
                auth,
                {
                    "call_id": call_id,
                    "seat": seat,
                    "model": model,
                    "asked_model": model,
                    "usd": 0.0,
                    "unpriced": False,
                    "subscription": use_sub,
                    "tokens": 0,
                    "usage": {},
                    "aborted": True,
                    "incomplete": False,
                    "status": status,
                    "ms": ms,
                },
                run_id=run_id,
            )
        )

    async def _post_pause(self, server_url: str, auth: str, seat: str, reason: str, wait_s: float, call_id: str) -> None:
        with contextlib.suppress(httpx.HTTPError):
            await self._internal_json(
                server_url,
                auth,
                "POST",
                "/internal/pause",
                {
                    "seat": seat,
                    "reason": reason,
                    "seconds": round(wait_s, 3),
                    "until_wall": round(time.time() + wait_s, 3),
                    "release_call_id": call_id,
                },
            )

    def _canonical_model(self, boot: dict[str, Any], seat_hint: str, route_name: str, asked: str) -> str:
        for s in boot.get("seats") or ():
            if s.get("name") == seat_hint and (cfg := s.get("model")):
                if cfg in (asked, f"{route_name}/{asked}", f"gemini/{asked}") or is_model_snapshot(asked, cfg):
                    return str(cfg)
        return asked

    def _is_self_hosted(self, route: Any, *, use_sub: bool) -> bool:
        if use_sub and route.login_var:
            return False
        return bool(route.self_hosted) or (isinstance(route, OpenAICompatRoute) and bool(self.upstream_proxy))

    async def _sign_route(
        self, route: Any, *, use_sub: bool, seat_count: int, force_refresh: bool = False, failed_token: str | None = None
    ) -> SignedRequest | None:
        if use_sub and route.login_var:
            return await self.oauth.get_signed(route.name, seat_count=seat_count, force_refresh=force_refresh, failed_token=failed_token)
        return route.sign_api_key(self.env, upstream_proxy=self.upstream_proxy)

    async def _record_llm_call(
        self,
        ctx: _CallCtx,
        model: str,
        resp_body: dict[str, Any],
        usage: dict[str, Any],
        usd: float | None,
        finish_reason: str | None,
    ) -> None:
        if self.record_llm_dir is None:
            return
        safe = SAFE_SEAT_RE.sub("_", ctx.seat).strip(".") or "unknown"
        line = json.dumps({
            "call_id": ctx.call_id,
            "seat": ctx.seat,
            "group": ctx.group,
            "turn": ctx.turn,
            "model": model,
            "request": ctx.req_dict,
            "response": resp_body,
            "usage": usage,
            "usd": usd,
            "finish_reason": finish_reason,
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

        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse(route.error_body(413, "request exceeds 32 MB"), status_code=413)
        token = _extract_client_token(request)
        if not token:
            return JSONResponse(route.error_body(401, "missing proxy token"), status_code=401)
        try:
            boot = self.boot_cache[run_id] if run_id in self.boot_cache else await self.boot_run(run_id)
        except Exception as exc:
            return JSONResponse(route.error_body(503, f"server unavailable: {exc}"), status_code=503)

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

        seat_hint = token.rsplit(".", 2)[0] if "." in token else ""
        seats = boot.get("seats") or ()
        seat_count = len(seats) if isinstance(seats, list) else 1
        hint_info = next((s for s in seats if isinstance(s, dict) and s.get("name") == seat_hint), {})
        hint_sub = self.subscription and hint_info.get("harness") in ("claude-code", "codex", None)

        hold_model = self._canonical_model(boot, seat_hint, route.name, asked)
        call_id = f"c-{secrets.token_hex(8)}"
        u, n = self.avg_usd.get(run_id, (0.0, 0))
        est = estimate_usd(prices, hold_model, len(body), (u / n) if n else 0.0, self_hosted=self._is_self_hosted(route, use_sub=hint_sub))

        # Authenticate token & reserve hold BEFORE touching OAuth or pausing seats!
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

        seat = str(hold.get("seat") or seat_hint)
        seat_info = next((s for s in seats if isinstance(s, dict) and s.get("name") == seat), {})
        use_sub = self.subscription and seat_info.get("harness") in ("claude-code", "codex", None)
        policy = hold.get("proxy_policy") if isinstance(hold.get("proxy_policy"), dict) else (boot.get("proxy_policy") if isinstance(boot.get("proxy_policy"), dict) else {})

        try:
            signed = await self._sign_route(route, use_sub=use_sub, seat_count=seat_count)
        except OAuthNonRefreshableError as exc:
            await self._post_aborted(server_url, auth, call_id=call_id, seat=seat, model=hold_model, status=401, run_id=run_id, use_sub=use_sub)
            return JSONResponse(route.error_body(401, str(exc), error_type="authentication_error"), status_code=401)
        except OAuthRefreshError as exc:
            await asyncio.shield(self._post_pause(server_url, auth, seat, "auth_error", 300.0, call_id))
            return JSONResponse(route.error_body(503, str(exc)), status_code=503)
        except OAuthError as exc:
            await self._post_aborted(server_url, auth, call_id=call_id, seat=seat, model=hold_model, status=403, run_id=run_id, use_sub=use_sub)
            return JSONResponse(route.error_body(403, str(exc)), status_code=403)
        if signed is None:
            await self._post_aborted(server_url, auth, call_id=call_id, seat=seat, model=hold_model, status=503, run_id=run_id, use_sub=use_sub)
            return JSONResponse(
                route.error_body(503, f"proxy holds no {route.name} credential ({_missing_cred_label(route, use_sub=use_sub)})"),
                status_code=503,
            )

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
            run_id=run_id,
            server_url=server_url,
            auth=auth,
            route=route,
            signed=signed,
            use_sub=use_sub,
            seat_count=seat_count,
            method=request.method,
            subpath=subpath,
            clean_q=_clean_query(request.url.query, strip_key=(route.protocol == "gemini")),
            base_headers=base_headers,
            out_body=out_body,
            req_dict=req,
            call_id=call_id,
            seat=seat,
            group=hold.get("group") or seat_info.get("group"),
            turn=hold.get("turn"),
            hold_model=hold_model,
            est=est,
            prices=prices,
        )
        return await self._forward_upstream(ctx)

    async def _authorize_service(
        self,
        server_url: str,
        auth: str,
        token: str,
        run_id: str,
        svc_name: str,
        svc: dict[str, Any],
    ) -> tuple[str | None, Response | None]:
        try:
            code, info = await self._internal_json(
                server_url, auth, "POST", "/internal/hold",
                {"token": token, "call_id": f"svc-{secrets.token_hex(6)}", "est_usd": 0.0, "check_only": True},
            )
        except httpx.HTTPError as exc:
            return None, JSONResponse({"error": f"server check failed: {type(exc).__name__}"}, status_code=503)
        if code != 200:
            return None, JSONResponse({"error": info.get("detail") or info.get("error", "unauthorized")}, status_code=code)
        seat = str(info.get("seat") or "")
        allowed_seats = svc.get("seats")
        if allowed_seats is not None and seat not in allowed_seats:
            return None, JSONResponse({"error": f"seat {seat!r} not allowed for service {svc_name!r}"}, status_code=403)
        if not self._rate_ok(run_id, seat, f"svc:{svc_name}"):
            return None, JSONResponse({"error": f"rate limit exceeded for service {svc_name!r}"}, status_code=429)
        return seat, None

    async def _handle_service(
        self,
        request: Request,
        run_id: str,
        server_url: str,
        auth: str,
        svc_name: str,
        raw_subpath: str,
    ) -> Response:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"error": "request exceeds 32 MB"}, status_code=413)
        token, token_from_query = _extract_client_token_with_source(request)
        if not token:
            return JSONResponse({"error": "missing proxy token"}, status_code=401)
        try:
            boot = self.boot_cache[run_id] if run_id in self.boot_cache else await self.boot_run(run_id)
        except Exception as exc:
            return JSONResponse({"error": f"server unavailable: {exc}"}, status_code=503)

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

        _seat, auth_resp = await self._authorize_service(server_url, auth, token, run_id, svc_name, svc)
        if auth_resp is not None:
            return auth_resp

        base_headers = _forward_headers(request.headers, force_json=False)
        up_hdrs, query_str, auth_err = _apply_service_auth(
            svc, self.env, base_headers, request.url.query, strip_query_key=token_from_query
        )
        if auth_err is not None:
            return JSONResponse({"error": auth_err}, status_code=503)

        upstream_url = str(svc["upstream"]).rstrip("/") + norm_path + (f"?{query_str}" if query_str else "")
        req = self._upstream_client.build_request(
            method,
            upstream_url,
            headers=up_hdrs,
            content=body or None,
        )
        try:
            resp = await self._upstream_client.send(req, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": f"upstream request failed for service {svc_name!r}: {type(exc).__name__}"},
                status_code=502,
            )

        async def _stream_svc():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            except httpx.HTTPError:
                pass
            finally:
                with contextlib.suppress(Exception):
                    await resp.aclose()

        return StreamingResponse(
            _stream_svc(),
            status_code=resp.status_code,
            headers=_downstream_headers(resp.headers),
        )

    async def _handle_aux(
        self,
        run_id: str,
        server_url: str,
        auth: str,
        route: Any,
        route_key: str,
        token: str,
        body: bytes,
        prices: dict[str, Any],
        *,
        path_model: str | None = None,
    ) -> Response:
        try:
            code, info = await self._internal_json(
                server_url, auth, "POST", "/internal/hold",
                {"token": token, "call_id": f"chk-{secrets.token_hex(6)}", "est_usd": 0.0, "check_only": True},
            )
        except httpx.HTTPError as exc:
            return JSONResponse(route.error_body(503, f"server check failed: {exc}"), status_code=503)
        if code != 200:
            return JSONResponse(route.error_body(code, info.get("detail") or info.get("error", "unauthorized")), status_code=code)
        if not self._rate_ok(run_id, str(info.get("seat") or ""), route_key):
            return JSONResponse(route.error_body(429, "non-model route rate limit exceeded"), status_code=429)
        if route_key.endswith("/models/*") and path_model:
            return JSONResponse(
                {
                    "name": f"models/{path_model}",
                    "displayName": path_model,
                    "supportedGenerationMethods": ["generateContent", "countTokens"],
                },
                status_code=200,
            )
        if route_key.endswith("/models") or route_key == "models":
            models = [strip_provider(info["model"])] if info.get("model") else sorted(prices)
            return JSONResponse(route.static_models(models), status_code=200)
        est_toks = max(1, len(body) // 4)
        return JSONResponse({"input_tokens": est_toks, "totalTokens": est_toks}, status_code=200)

    async def _open_upstream(self, ctx: _CallCtx) -> httpx.Response:
        path_q = ctx.subpath + (f"?{ctx.clean_q}" if ctx.clean_q else "")
        up_hdrs, up_path = ctx.signed.sign(dict(ctx.base_headers), path_q)
        url = ctx.signed.base_url.rstrip("/") + "/" + up_path.lstrip("/")
        return await self._upstream_client.send(
            self._upstream_client.build_request(ctx.method, url, headers=up_hdrs, content=ctx.out_body),
            stream=True,
        )

    async def _forward_upstream(self, ctx: _CallCtx) -> Response:
        t0, skey = time.monotonic(), (ctx.run_id, ctx.seat)
        try:
            resp = await self._open_upstream(ctx)
        except httpx.HTTPError as exc:
            streak = self.streak.get(skey, 0)
            self.streak[skey] = streak + 1
            await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.seat, "outage", min(self.outage_base_s * (2 ** streak), 3600.0), ctx.call_id))
            return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        # Single-flight OAuth refresh + 1 retry on 401 (non-refreshable tokens fail cleanly with 401!)
        if resp.status_code == 401 and ctx.signed.is_oauth and ctx.signed.oauth_provider:
            await resp.aclose()
            try:
                refreshed = await self._sign_route(ctx.route, use_sub=ctx.use_sub, seat_count=ctx.seat_count, force_refresh=True, failed_token=ctx.signed.token_snapshot)
            except OAuthNonRefreshableError as exc:
                await self._post_aborted(
                    ctx.server_url,
                    ctx.auth,
                    call_id=ctx.call_id,
                    seat=ctx.seat,
                    model=ctx.hold_model,
                    status=401,
                    run_id=ctx.run_id,
                    ms=int((time.monotonic() - t0) * 1000),
                    use_sub=ctx.use_sub,
                )
                return JSONResponse(ctx.route.error_body(401, str(exc), error_type="authentication_error"), status_code=401)
            except OAuthError as exc:
                await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.seat, "auth_error", 300.0, ctx.call_id))
                return JSONResponse(ctx.route.error_body(503, str(exc)), status_code=503)
            if refreshed is None:
                await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.seat, "auth_error", 300.0, ctx.call_id))
                return JSONResponse(ctx.route.error_body(503, "OAuth credentials unavailable"), status_code=503)
            ctx.signed = refreshed
            try:
                resp = await self._open_upstream(ctx)
            except httpx.HTTPError as exc:
                await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.seat, "outage", self.outage_base_s, ctx.call_id))
                return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        status, resp_headers = resp.status_code, _downstream_headers(resp.headers)
        if status == 429 or status >= 500:
            err_body = bytearray()
            try:
                async for chunk in resp.aiter_bytes():
                    if len(err_body) < ERROR_SNIPPET_BYTES:
                        err_body.extend(chunk[: ERROR_SNIPPET_BYTES - len(err_body)])
            finally:
                await resp.aclose()
            streak = self.streak.get(skey, 0)
            self.streak[skey] = streak + 1
            explicit = _explicit_retry_delay(resp.headers, bytes(err_body))
            wait_s = explicit if explicit is not None else min(self.outage_base_s * (2 ** streak), 3600.0)
            await asyncio.shield(self._post_pause(ctx.server_url, ctx.auth, ctx.seat, "rate_limit" if status == 429 else "outage", wait_s, ctx.call_id))
            return Response(content=bytes(err_body), status_code=status, headers=resp_headers)

        if not 200 <= status < 300:
            err_chunks = bytearray()
            try:
                async for chunk in resp.aiter_bytes():
                    if len(err_chunks) < MAX_BODY_BYTES:
                        err_chunks.extend(chunk[: MAX_BODY_BYTES - len(err_chunks)])
            finally:
                await resp.aclose()
            await self._post_aborted(
                ctx.server_url,
                ctx.auth,
                call_id=ctx.call_id,
                seat=ctx.seat,
                model=ctx.hold_model,
                status=status,
                run_id=ctx.run_id,
                ms=int((time.monotonic() - t0) * 1000),
                use_sub=ctx.use_sub,
            )
            return Response(content=bytes(err_chunks), status_code=status, headers=resp_headers)

        extractor = UsageExtractor(ctx.route.protocol, resp.headers.get("content-type", ""), record=(self.record_llm_dir is not None))

        async def _stream_body():
            eof_reached = settled = False

            async def _settle(disconnected: bool) -> None:
                nonlocal settled
                if settled:
                    return
                settled = True
                summary = extractor.finish()
                used = summary.to_dict()
                resp_model = summary.model or ctx.hold_model
                toks = summary.total_tokens
                has_usage = toks > 0 or summary.web_searches > 0
                # If terminal completion arrived (e.g. Codex closing socket right after response.completed),
                # never mark incomplete and always price real usage!
                incomplete = disconnected and not summary.completed
                if ctx.signed.self_hosted:
                    usd: float | None = 0.0
                    unpriced = False
                elif has_usage:
                    computed = price_usage(ctx.prices, resp_model, used, asked_model=ctx.hold_model, self_hosted=False)
                    if computed is None:
                        usd = None
                        unpriced = True
                    else:
                        usd = computed
                        unpriced = False
                else:
                    # Never fabricate fake $0.01 spend when usage is missing or model is unpriced.
                    unpriced = (not incomplete) or (lookup_price(ctx.prices, resp_model, ctx.hold_model) is None)
                    usd = 0.0 if (incomplete and not unpriced) else None

                if not incomplete:
                    self.streak[skey] = 0
                payload = {
                    "call_id": ctx.call_id,
                    "seat": ctx.seat,
                    "model": resp_model,
                    "asked_model": ctx.hold_model,
                    "usd": usd,
                    "unpriced": unpriced,
                    "subscription": ctx.use_sub,
                    "held_usd": None,
                    "tokens": toks,
                    "usage": used,
                    "aborted": False,
                    "incomplete": incomplete,
                    "status": status,
                    "ms": int((time.monotonic() - t0) * 1000),
                }
                await asyncio.shield(self._post_charge(ctx.server_url, ctx.auth, payload, run_id=ctx.run_id))
                if self.record_llm_dir is not None:
                    await asyncio.shield(self._record_llm_call(ctx, resp_model, extractor.recorded_response(), used, usd, summary.finish_reason))

            try:
                async for chunk in resp.aiter_bytes():
                    extractor.feed(chunk)
                    yield chunk
                eof_reached = True
                with contextlib.suppress(Exception):
                    await resp.aclose()
                await _settle(disconnected=False)
            except httpx.HTTPError:
                pass
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await resp.aclose()
                if not settled:
                    await _settle(disconnected=True)
                raise
            finally:
                if not settled:
                    with contextlib.suppress(Exception):
                        await resp.aclose()
                    await _settle(disconnected=not eof_reached)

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
            StarletteRoute(
                "/{path:path}",
                proxy.handle,
                methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
            ),
        ],
        lifespan=lifespan,
    )


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    ap = argparse.ArgumentParser(prog="swarmory.proxy")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--run", dest="run_id", help="Default run id")
    ap.add_argument("--server-url", help="Swarmory server URL (http://... or unix:///path)")
    ap.add_argument("--gw-auth", help="Internal proxy auth token")
    ap.add_argument("--gw-auth-file", help="Path to 0640 file containing gw_auth token")
    ap.add_argument("--subscription", action="store_true", help="Enable OAuth subscription mode (<=10 seats)")
    ap.add_argument("--upstream-proxy", help="Optional self-hosted upstream OpenAI-compatible URL ($0.00 default)")
    ap.add_argument("--record-llm", dest="record_llm_dir", help="Opt-in directory for llm_calls/<seat>.jsonl")
    ns = ap.parse_args(argv)
    auth = ns.gw_auth or (Path(ns.gw_auth_file).read_text(encoding="utf-8").strip() if ns.gw_auth_file else "")
    runs = {ns.run_id: (ns.server_url, auth)} if (ns.run_id and ns.server_url and auth) else {}
    proxy = ProxyServer(runs=runs, default_run=ns.run_id, subscription=ns.subscription, upstream_proxy=ns.upstream_proxy, record_llm_dir=ns.record_llm_dir)
    uvicorn.run(create_app(proxy), host=ns.host, port=ns.port, log_level="warning")


if __name__ == "__main__":
    main()

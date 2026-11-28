"""Stateless async minimal-mutation LLM proxy (Starlette + httpx, Volume-free)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import time
from collections import deque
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
    OAuthRefreshError,
    OpenAICompatRoute,
    SignedRequest,
    resolve_route,
)
from swarmory.proxy.usage import (
    UsageExtractor,
    estimate_usd,
    is_model_snapshot,
    load_pricing_catalog,
    price_usage,
    strip_provider,
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SAFE_SEAT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DAY_S = 24 * 3600
MAX_BODY_BYTES = 32 << 20
RATE_WINDOW_S = 60.0
RATE_LIMIT = 30
ERROR_SNIPPET_BYTES = 4096

# Client headers stripped before forwarding upstream (auth + hop-by-hop).
STRIP_REQ_HEADERS: frozenset[str] = frozenset({
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "cookie",
    "x-swarmory-run",
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "keep-alive",
    "proxy-connection",
    "te",
    "upgrade",
    "accept-encoding",
})

# Upstream response headers stripped before sending downstream (aiter_bytes() yields decoded bytes).
STRIP_RESP_HEADERS: frozenset[str] = frozenset({
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "upgrade",
})


def _busy_status(status: int) -> bool:
    return status == 429 or status >= 500


def _retry_delay(headers: httpx.Headers | dict[str, str], body: bytes, default_s: float = 60.0) -> float:
    after = (headers.get("retry-after") or "").strip()
    wait: float
    try:
        wait = float(after)
    except ValueError:
        try:
            wait = parsedate_to_datetime(after).timestamp() - time.time()
        except (TypeError, ValueError):
            m = re.search(
                rb'"(retryDelay|resets_in_seconds|resets_at)"\s*:\s*"?(\d+(?:\.\d+)?)s?"?\s*[,}\]]',
                body,
            )
            if m:
                wait = float(m[2]) - (time.time() if m[1] == b"resets_at" else 0.0)
            else:
                wait = default_s
    return min(max(1.0, wait), DAY_S) if math.isfinite(wait) else default_s


def _extract_client_token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    q_key = request.query_params.get("key") or ""
    return (
        request.headers.get("x-api-key")
        or request.headers.get("x-goog-api-key")
        or bearer
        or q_key
    ).strip()


def _apply_proxy_policy(
    req: dict[str, Any],
    headers: dict[str, str],
    route_protocol: str,
    route_key: str,
    policy: dict[str, Any],
) -> bool:
    """Apply ONLY explicitly configured declarative `proxy_policy` rules.

    Default `policy == {}` performs ZERO mutations.
    Returns True if `req` was mutated.
    """
    if not policy:
        return False
    mutated = False

    strip_fields = policy.get("strip_fields")
    if isinstance(strip_fields, (list, tuple)):
        for fld in strip_fields:
            if isinstance(fld, str) and fld in req:
                req.pop(fld, None)
                mutated = True

    if policy.get("force_store_false") and route_protocol == "openai":
        if route_key.endswith("responses"):
            if req.get("store") is not False:
                req["store"] = False
                mutated = True
        elif "store" in req:
            req.pop("store", None)
            mutated = True

    strip_prefixes_raw = policy.get("strip_tool_prefixes")
    strip_prefixes = tuple(
        str(p).lower() for p in (strip_prefixes_raw or ()) if isinstance(p, str) and p
    )
    gemini_keys_raw = policy.get("strip_gemini_tool_keys")
    gemini_keys = frozenset(
        str(k) for k in (gemini_keys_raw or ()) if isinstance(k, str) and k
    )

    if isinstance(req.get("tools"), list) and (strip_prefixes or gemini_keys):
        if route_protocol == "gemini":
            kept_g = []
            for t in req["tools"]:
                if not isinstance(t, dict):
                    kept_g.append(t)
                    continue
                nt = {
                    k: v
                    for k, v in t.items()
                    if k not in gemini_keys and not k.lower().startswith(strip_prefixes)
                }
                if len(nt) != len(t):
                    mutated = True
                if nt:
                    kept_g.append(nt)
            if len(kept_g) != len(req["tools"]):
                mutated = True
            req["tools"] = kept_g
        elif strip_prefixes:
            kept = []
            for t in req["tools"]:
                if not isinstance(t, dict):
                    kept.append(t)
                    continue
                ttype = str(t.get("type") or "").lower()
                tname = str(t.get("name") or "").lower()
                fn = t.get("function") if isinstance(t.get("function"), dict) else {}
                fname = str(fn.get("name") or "").lower()
                if (
                    ttype.startswith(strip_prefixes)
                    or tname.startswith(strip_prefixes)
                    or fname.startswith(strip_prefixes)
                ):
                    mutated = True
                    continue
                kept.append(t)
            req["tools"] = kept

    allowed_betas = policy.get("allowed_anthropic_betas")
    if route_protocol == "anthropic" and isinstance(allowed_betas, (list, tuple)) and "anthropic-beta" in headers:
        allow_set = {str(b).strip() for b in allowed_betas if isinstance(b, str) and b.strip()}
        safe = [b.strip() for b in headers["anthropic-beta"].split(",") if b.strip() in allow_set]
        if safe:
            headers["anthropic-beta"] = ",".join(safe)
        else:
            headers.pop("anthropic-beta", None)

    strip_betas = policy.get("strip_betas")
    if isinstance(strip_betas, (list, tuple)):
        deny_betas = {str(b).strip().lower() for b in strip_betas if isinstance(b, str) and b.strip()}
        if deny_betas:
            for hdr_name in ("anthropic-beta", "openai-beta"):
                if hdr_name in headers:
                    kept_b = [b.strip() for b in headers[hdr_name].split(",") if b.strip().lower() not in deny_betas]
                    if kept_b:
                        headers[hdr_name] = ",".join(kept_b)
                    else:
                        headers.pop(hdr_name, None)

    strip_headers = policy.get("strip_headers")
    if isinstance(strip_headers, (list, tuple)):
        for h in strip_headers:
            if isinstance(h, str) and h.strip():
                headers.pop(h.strip().lower(), None)

    return mutated


def _forward_headers(raw_headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in raw_headers.items():
        kl = k.lower()
        if kl in STRIP_REQ_HEADERS:
            continue
        out[kl] = v
    out["content-type"] = "application/json"
    return out


def _clean_query(query: str, *, strip_key: bool) -> str:
    if not query:
        return ""
    if not strip_key:
        return query
    pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() != "key"]
    return urlencode(pairs)


def _downstream_headers(headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in STRIP_RESP_HEADERS:
            continue
        out[k] = v
    return out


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
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        internal_transport: httpx.AsyncBaseTransport | None = None,
        oauth_manager: OAuthManager | None = None,
    ):
        self.env = dict(os.environ if env is None else env)
        self.runs: dict[str, tuple[str, str]] = dict(runs or {})
        self.default_run = default_run
        self.subscription = subscription
        self.upstream_proxy = (
            upstream_proxy or self.env.get("SWARMORY_UPSTREAM_PROXY") or ""
        ).strip() or None
        rec = record_llm_dir or self.env.get("SWARMORY_RECORD_LLM_DIR")
        self.record_llm_dir = Path(rec) if rec else None
        self.upstream_timeout = upstream_timeout
        self.charge_retries = charge_retries
        self.outage_base_s = outage_base_s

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
        self._uds_clients: dict[str, httpx.AsyncClient] = {}

        self.oauth = oauth_manager or OAuthManager(self.env, http_client=self._upstream_client)
        self.boot_cache: dict[str, dict[str, Any]] = {}
        self.prices_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self.streak: dict[tuple[str, str], int] = {}
        self.rate_hist: dict[tuple[str, str, str], deque[float]] = {}
        self.avg_usd: dict[str, tuple[float, int]] = {}
        self._record_locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        await self._upstream_client.aclose()
        await self._internal_client.aclose()
        for client in self._uds_clients.values():
            await client.aclose()
        self._uds_clients.clear()

    def register_run(self, run_id: str, server_url: str, gw_auth: str) -> None:
        self.runs[run_id] = (server_url.rstrip("/"), gw_auth)
        self.boot_cache.pop(run_id, None)
        self.prices_cache.pop(run_id, None)

    def _run_target(self, run_id: str) -> tuple[str, str] | None:
        if not run_id or not RUN_ID_RE.match(run_id):
            return None
        return self.runs.get(run_id)

    def _internal_http(self, server_url: str) -> tuple[httpx.AsyncClient, str]:
        if server_url.startswith("unix://"):
            uds_path = server_url[len("unix://"):]
            client = self._uds_clients.get(uds_path)
            if client is None:
                client = httpx.AsyncClient(
                    http2=False,
                    transport=httpx.AsyncHTTPTransport(uds=uds_path),
                    timeout=httpx.Timeout(15.0),
                )
                self._uds_clients[uds_path] = client
            return client, "http://localhost"
        return self._internal_client, server_url.rstrip("/")

    async def _internal_json(
        self,
        server_url: str,
        auth: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        client, base = self._internal_http(server_url)
        headers = {"Authorization": f"Bearer {auth}"}
        if method == "GET":
            resp = await client.get(f"{base}{path}", headers=headers)
        else:
            resp = await client.post(f"{base}{path}", headers=headers, json=body or {})
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"error": resp.text}
        return resp.status_code, data if isinstance(data, dict) else {"data": data}

    async def boot_run(self, run_id: str) -> dict[str, Any]:
        target = self._run_target(run_id)
        if not target:
            raise LookupError(f"unknown run {run_id!r}")
        server_url, auth = target
        code, data = await self._internal_json(server_url, auth, "GET", "/internal/boot")
        if code != 200:
            raise RuntimeError(f"internal boot failed ({code}): {data}")
        self.boot_cache[run_id] = data
        self.prices_cache[run_id] = load_pricing_catalog(data.get("prices"))
        return data

    async def _boot_info(self, run_id: str) -> dict[str, Any]:
        if run_id in self.boot_cache:
            return self.boot_cache[run_id]
        return await self.boot_run(run_id)

    def _prices_for(self, run_id: str, boot: dict[str, Any]) -> dict[str, dict[str, Any]]:
        cached = self.prices_cache.get(run_id)
        if cached is None:
            cached = load_pricing_catalog(boot.get("prices"))
            self.prices_cache[run_id] = cached
        return cached

    def _rate_ok(self, run_id: str, seat: str, route_key: str) -> bool:
        now = time.monotonic()
        key = (run_id, seat, route_key)
        q = self.rate_hist.setdefault(key, deque())
        while q and now - q[0] > RATE_WINDOW_S:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return False
        q.append(now)
        return True

    async def _post_charge(
        self,
        server_url: str,
        auth: str,
        payload: dict[str, Any],
        *,
        run_id: str | None = None,
    ) -> bool:
        for attempt in range(max(1, self.charge_retries)):
            try:
                code, resp = await self._internal_json(server_url, auth, "POST", "/internal/charge", payload)
                if code == 200:
                    usd = resp.get("usd")
                    if usd is None and isinstance(resp.get("body"), dict):
                        usd = resp["body"].get("usd")
                    if run_id and isinstance(usd, (int, float)) and usd > 0:
                        tot_u, tot_n = self.avg_usd.get(run_id, (0.0, 0))
                        self.avg_usd[run_id] = (tot_u + float(usd), tot_n + 1)
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
        return False

    async def _post_pause(
        self,
        server_url: str,
        auth: str,
        seat: str,
        reason: str,
        wait_s: float,
        call_id: str,
    ) -> None:
        payload = {
            "seat": seat,
            "reason": reason,
            "seconds": round(wait_s, 3),
            "until_wall": round(time.time() + wait_s, 3),
            "release_call_id": call_id,
        }
        try:
            await self._internal_json(server_url, auth, "POST", "/internal/pause", payload)
        except httpx.HTTPError:
            pass

    def _canonical_hold_model(
        self, boot: dict[str, Any], seat_hint: str, route_name: str, asked: str
    ) -> str:
        for s in boot.get("seats") or ():
            if s.get("name") == seat_hint and (cfg := s.get("model")):
                if (
                    cfg in (asked, f"{route_name}/{asked}", f"gemini/{asked}")
                    or is_model_snapshot(asked, cfg)
                ):
                    return str(cfg)
        return asked

    def _is_self_hosted(self, route: Any, *, use_sub: bool) -> bool:
        if use_sub and route.login_var:
            return False
        if route.self_hosted:
            return True
        if isinstance(route, OpenAICompatRoute) or route.name == "openai":
            key = (self.env.get(route.env_key) or "").strip()
            return bool(self.upstream_proxy) and not key
        return False

    async def _release_hold_aborted(
        self,
        server_url: str,
        auth: str,
        *,
        call_id: str,
        seat: str,
        model: str,
        status: int,
        run_id: str,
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
                    "tokens": 0,
                    "usage": {},
                    "aborted": True,
                    "incomplete": False,
                    "status": status,
                    "ms": 0,
                },
                run_id=run_id,
            )
        )

    async def _sign_route(
        self,
        route: Any,
        *,
        use_sub: bool,
        seat_count: int,
        force_refresh: bool = False,
        failed_token: str | None = None,
    ) -> SignedRequest | None:
        if use_sub and route.login_var:
            return await self.oauth.get_signed(
                route.name,
                seat_count=seat_count,
                force_refresh=force_refresh,
                failed_token=failed_token,
            )
        if isinstance(route, OpenAICompatRoute) or route.name == "openai":
            return route.sign_api_key(self.env, upstream_proxy=self.upstream_proxy)
        return route.sign_api_key(self.env)

    async def _record_llm_call(
        self,
        *,
        call_id: str,
        seat: str,
        group: str | None,
        turn: int | None,
        model: str,
        request_body: dict[str, Any],
        response_body: dict[str, Any],
        usage: dict[str, Any],
        usd: float | None,
        finish_reason: str | None,
    ) -> None:
        if self.record_llm_dir is None:
            return
        safe_seat = SAFE_SEAT_RE.sub("_", seat).strip(".") or "unknown"
        lock = self._record_locks.setdefault(safe_seat, asyncio.Lock())
        record = {
            "call_id": call_id,
            "seat": seat,
            "group": group,
            "turn": turn,
            "model": model,
            "request": request_body,
            "response": response_body,
            "usage": usage,
            "usd": usd,
            "finish_reason": finish_reason,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        async with lock:
            self.record_llm_dir.mkdir(parents=True, exist_ok=True)
            path = self.record_llm_dir / f"{safe_seat}.jsonl"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    async def handle(self, request: Request) -> Response:
        raw_path = request.url.path
        query = request.url.query
        run_id = (request.headers.get("x-swarmory-run") or self.default_run or "").strip()
        target = self._run_target(run_id)
        if not target:
            return JSONResponse({"error": "unknown run"}, status_code=404)
        server_url, auth = target

        resolved = resolve_route(request.method, raw_path)
        if not resolved:
            return JSONResponse(
                {"error": f"proxy does not serve {request.method} {raw_path}"}, status_code=404
            )
        route, is_model_call, route_key, subpath, path_model = resolved

        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse(route.error_body(413, "request exceeds 32 MB"), status_code=413)

        token = _extract_client_token(request)
        if not token:
            return JSONResponse(route.error_body(401, "missing proxy token"), status_code=401)

        try:
            boot = await self._boot_info(run_id)
        except Exception as exc:
            return JSONResponse(route.error_body(503, f"server unavailable: {exc}"), status_code=503)

        if not is_model_call:
            try:
                code, info = await self._internal_json(
                    server_url,
                    auth,
                    "POST",
                    "/internal/hold",
                    {
                        "token": token,
                        "call_id": f"chk-{secrets.token_hex(6)}",
                        "est_usd": 0.0,
                        "check_only": True,
                    },
                )
            except httpx.HTTPError as exc:
                return JSONResponse(route.error_body(503, f"server check failed: {exc}"), status_code=503)
            if code != 200:
                return JSONResponse(
                    route.error_body(code, info.get("detail") or info.get("error", "unauthorized")), status_code=code
                )
            seat = str(info.get("seat") or "")
            if not self._rate_ok(run_id, seat, route_key):
                return JSONResponse(
                    route.error_body(429, "non-model route rate limit exceeded"), status_code=429
                )
            if route_key.endswith("/models") or route_key == "models":
                models = (
                    [strip_provider(info["model"])]
                    if info.get("model")
                    else sorted(self._prices_for(run_id, boot))
                )
                return JSONResponse(route.static_models(models), status_code=200)
            est_toks = max(1, len(body) // 4)
            return JSONResponse({"input_tokens": est_toks, "totalTokens": est_toks}, status_code=200)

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
        hint_use_sub = self.subscription and hint_info.get("harness") in ("claude-code", "codex", None)

        prices = self._prices_for(run_id, boot)
        hold_model = self._canonical_hold_model(boot, seat_hint, route.name, asked)
        call_id = f"c-{secrets.token_hex(8)}"
        tot_u, tot_n = self.avg_usd.get(run_id, (0.0, 0))
        est = estimate_usd(
            prices,
            hold_model,
            len(body),
            (tot_u / tot_n) if tot_n else 0.0,
            self_hosted=self._is_self_hosted(route, use_sub=hint_use_sub),
        )

        # Authenticate client token & reserve hold BEFORE touching OAuth or pausing seats!
        try:
            code, hold = await self._internal_json(
                server_url,
                auth,
                "POST",
                "/internal/hold",
                {
                    "token": token,
                    "call_id": call_id,
                    "est_usd": est,
                    "model": hold_model,
                },
            )
        except httpx.HTTPError as exc:
            return JSONResponse(route.error_body(503, f"server hold failed: {exc}"), status_code=503)
        if code != 200:
            err_code = 429 if code == 402 else code
            return JSONResponse(
                route.error_body(err_code, hold.get("detail") or hold.get("error", "hold refused")), status_code=err_code
            )

        seat = str(hold.get("seat") or seat_hint)
        seat_info = next((s for s in seats if isinstance(s, dict) and s.get("name") == seat), {})
        use_sub = self.subscription and seat_info.get("harness") in ("claude-code", "codex", None)
        group = hold.get("group") or seat_info.get("group")
        turn = hold.get("turn")
        policy = hold.get("proxy_policy")
        if not isinstance(policy, dict):
            policy = boot.get("proxy_policy") if isinstance(boot.get("proxy_policy"), dict) else {}

        try:
            signed = await self._sign_route(route, use_sub=use_sub, seat_count=seat_count)
        except OAuthRefreshError as exc:
            await asyncio.shield(self._post_pause(server_url, auth, seat, "auth_error", 300.0, call_id))
            return JSONResponse(route.error_body(503, str(exc)), status_code=503)
        except OAuthError as exc:
            await self._release_hold_aborted(
                server_url, auth, call_id=call_id, seat=seat, model=hold_model, status=403, run_id=run_id
            )
            return JSONResponse(route.error_body(403, str(exc)), status_code=403)

        if signed is None:
            await self._release_hold_aborted(
                server_url, auth, call_id=call_id, seat=seat, model=hold_model, status=503, run_id=run_id
            )
            what = route.login_var if use_sub else route.env_key
            return JSONResponse(
                route.error_body(503, f"proxy holds no {route.name} credential ({what})"),
                status_code=503,
            )

        # Minimal mutations ONLY:
        mutated = False
        if route_key.endswith("chat/completions") and req.get("stream") is True:
            opts = req.get("stream_options") if isinstance(req.get("stream_options"), dict) else {}
            if opts.get("include_usage") is not True:
                req["stream_options"] = {**opts, "include_usage": True}
                mutated = True

        if signed.is_codex_oauth and route_key.endswith("responses"):
            if req.get("store") is not False:
                req["store"] = False
                mutated = True

        base_headers = _forward_headers(request.headers)
        if _apply_proxy_policy(req, base_headers, route.protocol, route_key, policy):
            mutated = True

        out_body = json.dumps(req, ensure_ascii=False).encode("utf-8") if mutated else body
        clean_q = _clean_query(query, strip_key=(route.protocol == "gemini"))

        return await self._forward_upstream(
            run_id=run_id,
            server_url=server_url,
            auth=auth,
            route=route,
            signed=signed,
            use_sub=use_sub,
            seat_count=seat_count,
            method=request.method,
            subpath=subpath,
            clean_q=clean_q,
            base_headers=base_headers,
            out_body=out_body,
            req_dict=req,
            call_id=call_id,
            seat=seat,
            group=group,
            turn=turn,
            hold_model=hold_model,
            est=est,
            prices=prices,
        )

    async def _open_upstream(
        self,
        signed: SignedRequest,
        method: str,
        subpath: str,
        clean_q: str,
        base_headers: dict[str, str],
        out_body: bytes,
    ) -> httpx.Response:
        path_with_q = subpath + (f"?{clean_q}" if clean_q else "")
        up_headers, up_path = signed.sign(dict(base_headers), path_with_q)
        url = signed.base_url.rstrip("/") + "/" + up_path.lstrip("/")
        req = self._upstream_client.build_request(method, url, headers=up_headers, content=out_body)
        return await self._upstream_client.send(req, stream=True)

    async def _forward_upstream(
        self,
        *,
        run_id: str,
        server_url: str,
        auth: str,
        route: Any,
        signed: SignedRequest,
        use_sub: bool,
        seat_count: int,
        method: str,
        subpath: str,
        clean_q: str,
        base_headers: dict[str, str],
        out_body: bytes,
        req_dict: dict[str, Any],
        call_id: str,
        seat: str,
        group: str | None,
        turn: int | None,
        hold_model: str,
        est: float,
        prices: dict[str, dict[str, Any]],
    ) -> Response:
        t0 = time.monotonic()
        streak_key = (run_id, seat)
        try:
            resp = await self._open_upstream(signed, method, subpath, clean_q, base_headers, out_body)
        except httpx.HTTPError as exc:
            streak = self.streak.get(streak_key, 0)
            self.streak[streak_key] = streak + 1
            wait_s = min(self.outage_base_s * (2 ** streak), 3600.0)
            await asyncio.shield(self._post_pause(server_url, auth, seat, "outage", wait_s, call_id))
            return JSONResponse(route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        # Single-flight OAuth refresh + 1 retry on 401
        if resp.status_code == 401 and signed.is_oauth and signed.oauth_provider:
            await resp.aclose()
            try:
                signed = await self._sign_route(
                    route,
                    use_sub=use_sub,
                    seat_count=seat_count,
                    force_refresh=True,
                    failed_token=signed.token_snapshot,
                )
            except OAuthError as exc:
                await asyncio.shield(self._post_pause(server_url, auth, seat, "auth_error", 300.0, call_id))
                return JSONResponse(route.error_body(503, str(exc)), status_code=503)
            if signed is None:
                await asyncio.shield(
                    self._post_pause(server_url, auth, seat, "auth_error", 300.0, call_id)
                )
                return JSONResponse(route.error_body(503, "OAuth credentials unavailable"), status_code=503)
            try:
                resp = await self._open_upstream(signed, method, subpath, clean_q, base_headers, out_body)
            except httpx.HTTPError as exc:
                await asyncio.shield(self._post_pause(server_url, auth, seat, "outage", self.outage_base_s, call_id))
                return JSONResponse(route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        status = resp.status_code
        resp_headers = _downstream_headers(resp.headers)

        # Error responses (429 / 5xx / 4xx) are bounded & settled immediately.
        if _busy_status(status):
            err_body = bytearray()
            try:
                async for chunk in resp.aiter_bytes():
                    if len(err_body) < ERROR_SNIPPET_BYTES:
                        err_body.extend(chunk[: ERROR_SNIPPET_BYTES - len(err_body)])
            finally:
                await resp.aclose()
            streak = self.streak.get(streak_key, 0)
            self.streak[streak_key] = streak + 1
            base_wait = _retry_delay(resp.headers, bytes(err_body), self.outage_base_s)
            wait_s = max(base_wait, min(self.outage_base_s * (2 ** streak), 3600.0) if streak else 0.0)
            reason = "rate_limit" if status == 429 else "outage"
            await asyncio.shield(self._post_pause(server_url, auth, seat, reason, wait_s, call_id))
            return Response(content=bytes(err_body), status_code=status, headers=resp_headers)

        if not 200 <= status < 300:
            err_chunks = bytearray()
            try:
                async for chunk in resp.aiter_bytes():
                    if len(err_chunks) < MAX_BODY_BYTES:
                        err_chunks.extend(chunk[: MAX_BODY_BYTES - len(err_chunks)])
            finally:
                await resp.aclose()
            ms = int((time.monotonic() - t0) * 1000)
            await asyncio.shield(
                self._post_charge(
                    server_url,
                    auth,
                    {
                        "call_id": call_id,
                        "seat": seat,
                        "model": hold_model,
                        "asked_model": hold_model,
                        "usd": 0.0,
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
            return Response(content=bytes(err_chunks), status_code=status, headers=resp_headers)

        content_type = resp.headers.get("content-type", "")
        extractor = UsageExtractor(
            route.protocol,
            content_type,
            record=(self.record_llm_dir is not None),
        )

        async def _stream_body():
            completed = False
            settled = False

            async def _settle(incomplete: bool) -> None:
                nonlocal settled
                if settled:
                    return
                settled = True
                ms = int((time.monotonic() - t0) * 1000)
                summary = extractor.finish()
                used_dict = summary.to_dict()
                resp_model = summary.model or hold_model
                toks = summary.total_tokens

                if incomplete:
                    usd: float = est
                elif toks == 0 and summary.provider_cost is None and summary.web_searches == 0:
                    usd = 0.0 if signed.self_hosted else est
                else:
                    computed = price_usage(
                        prices,
                        resp_model,
                        used_dict,
                        asked_model=hold_model,
                        self_hosted=signed.self_hosted,
                    )
                    usd = est if computed is None else computed

                if not incomplete:
                    self.streak[streak_key] = 0

                payload = {
                    "call_id": call_id,
                    "seat": seat,
                    "model": resp_model,
                    "asked_model": hold_model,
                    "usd": usd,
                    "held_usd": est if incomplete else None,
                    "tokens": toks,
                    "usage": used_dict,
                    "aborted": False,
                    "incomplete": incomplete,
                    "status": status,
                    "ms": ms,
                }
                # Shield charge BEFORE downstream SSE stream closes!
                await asyncio.shield(self._post_charge(server_url, auth, payload, run_id=run_id))
                if self.record_llm_dir is not None:
                    await asyncio.shield(
                        self._record_llm_call(
                            call_id=call_id,
                            seat=seat,
                            group=group,
                            turn=turn,
                            model=resp_model,
                            request_body=req_dict,
                            response_body=extractor.recorded_response(),
                            usage=used_dict,
                            usd=usd,
                            finish_reason=summary.finish_reason,
                        )
                    )

            try:
                async for chunk in resp.aiter_bytes():
                    extractor.feed(chunk)
                    yield chunk
                completed = True
            except httpx.HTTPError:
                pass
            except asyncio.CancelledError:
                await resp.aclose()
                await _settle(incomplete=True)
                raise
            finally:
                if not settled:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                    await _settle(incomplete=not completed)

        return StreamingResponse(_stream_body(), status_code=status, headers=resp_headers)


def create_app(proxy: ProxyServer) -> Starlette:
    """Create the Starlette ASGI application for local uvicorn or Modal `@app.asgi_app`."""

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        try:
            yield
        finally:
            await proxy.aclose()

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def dispatch(request: Request) -> Response:
        return await proxy.handle(request)

    return Starlette(
        routes=[
            StarletteRoute("/healthz", healthz, methods=["GET"]),
            StarletteRoute("/{path:path}", dispatch, methods=["GET", "POST"]),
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
    proxy = ProxyServer(
        runs=runs,
        default_run=ns.run_id,
        subscription=ns.subscription,
        upstream_proxy=ns.upstream_proxy,
        record_llm_dir=ns.record_llm_dir,
    )
    app = create_app(proxy)
    uvicorn.run(app, host=ns.host, port=ns.port, log_level="warning")


if __name__ == "__main__":
    main()

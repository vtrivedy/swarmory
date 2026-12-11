"""Stateless async minimal-mutation LLM proxy (Starlette + httpx)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Protocol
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
    UsageExtractor,
    estimate_usd,
    is_model_snapshot,
    load_pricing_catalog,
    lookup_price,
    merge_pricing_tables,
    price_usage,
    strip_provider,
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SAFE_AGENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DAY_S, MAX_BODY_BYTES, ERROR_SNIPPET_BYTES = 24 * 3600, 32 << 20, 4096
MAX_CACHED_RUNS, MAX_STREAK_AGENTS, MAX_RECORD_LOCKS = 64, 1024, 256
OAUTH_HARNESSES = frozenset({"claude-code", "codex"})
PROXY_ROUTE_PREFIXES: tuple[str, ...] = ("/anthropic", "/openai", "/gemini", "/google", "/model", "/v1")

STRIP_REQ_HEADERS: frozenset[str] = frozenset({
    "authorization", "x-api-key", "x-goog-api-key", "cookie", "x-swarmory-run",
    "host", "connection", "content-length", "transfer-encoding", "keep-alive",
    "proxy-connection", "te", "upgrade", "accept-encoding",
})
STRIP_RESP_HEADERS: frozenset[str] = frozenset({
    "content-encoding", "content-length", "transfer-encoding",
    "connection", "keep-alive", "proxy-connection", "te", "upgrade",
})

_HOSTED_STRIP_FIELDS: tuple[str, ...] = ("mcp_servers", "container", "context_management")
_HOSTED_TOOL_PREFIXES: tuple[str, ...] = (
    "web_search", "websearch", "web_fetch", "webfetch", "mcp", "computer_", "bash_", "code_execution",
)
_GEMINI_HOSTED_TOOL_KEYS: frozenset[str] = frozenset({
    "googleSearch", "google_search", "googleSearchRetrieval", "urlContext", "url_context", "codeExecution", "code_execution",
})
_ALLOWED_ANTHROPIC_BETAS: frozenset[str] = frozenset({
    "prompt-caching-2024-07-31", "extended-cache-ttl-2025-04-11", "interleaved-thinking-2025-05-14",
})


class Meter(Protocol):
    """4-method metering contract between ProxyServer and a Swarmory runtime."""

    async def boot(self) -> tuple[int, dict[str, Any]]: ...
    async def hold(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...
    async def charge(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...
    async def pause(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...


class InProcessMeter:
    """Zero-HTTP Meter calling Runtime.internal_* directly in-process (co-located local mode)."""

    def __init__(self, runtime: Any):
        self.runtime = runtime

    async def _call(self, fn: Callable[..., dict[str, Any]], *args: Any) -> tuple[int, dict[str, Any]]:
        try:
            data = await asyncio.to_thread(fn, *args)
            return 200, data if isinstance(data, dict) else {"data": data}
        except PermissionError as exc:
            return 403, {"error": "forbidden", "detail": str(exc)}
        except ValueError as exc:
            return 400, {"error": "bad_schema", "detail": str(exc)}
        except Exception as exc:
            status = getattr(exc, "status", None)
            kind = getattr(exc, "kind", None)
            if isinstance(status, int) and isinstance(kind, str):
                return status, {"error": kind, "detail": getattr(exc, "text", None) or str(exc)}
            if type(exc).__name__ == "KeyMismatch":
                return 409, {"error": "key_mismatch", "detail": str(exc)}
            raise

    async def boot(self) -> tuple[int, dict[str, Any]]:
        return await self._call(self.runtime.internal_boot)

    async def hold(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._call(self.runtime.internal_hold, req)

    async def charge(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._call(self.runtime.internal_charge, req)

    async def pause(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._call(self.runtime.internal_pause, req)


class HttpMeter:
    """HTTP Meter for split-secret cloud mode talking to coordinator `/internal/*` endpoints."""

    def __init__(self, server_url: str, proxy_auth: str, client: httpx.AsyncClient):
        self.server_url = server_url.rstrip("/")
        self.proxy_auth = proxy_auth
        self.client = client

    async def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = f"{self.server_url}{path}"
        hdrs = {"Authorization": f"Bearer {self.proxy_auth}"}
        resp = await (
            self.client.get(url, headers=hdrs)
            if method == "GET"
            else self.client.post(url, headers=hdrs, json=body or {})
        )
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"error": resp.text}
        return resp.status_code, data if isinstance(data, dict) else {"data": data}

    async def boot(self) -> tuple[int, dict[str, Any]]:
        return await self._req("GET", "/internal/boot")

    async def hold(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._req("POST", "/internal/hold", req)

    async def charge(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._req("POST", "/internal/charge", req)

    async def pause(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._req("POST", "/internal/pause", req)


@dataclass
class _RunState:
    boot: dict[str, Any]
    prices: dict[str, dict[str, Any]]
    avg_usd: tuple[float, int] = (0.0, 0)
    streaks: OrderedDict[str, int] = field(default_factory=OrderedDict)

    def bump_streak(self, agent: str) -> int:
        val = self.streaks.get(agent, 0)
        self.streaks[agent] = val + 1
        self.streaks.move_to_end(agent)
        while len(self.streaks) > MAX_STREAK_AGENTS:
            self.streaks.popitem(last=False)
        return val

    def reset_streak(self, agent: str) -> None:
        self.streaks.pop(agent, None)


@dataclass
class _CallCtx:
    run_id: str
    meter: Meter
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


def _explicit_retry_delay(headers: httpx.Headers | dict[str, str], body: bytes, *, now: float | None = None) -> float | None:
    """Parse explicit upstream Retry-After header or JSON retryDelay/resets_* hint, or None if absent."""
    ts = time.time() if now is None else now
    wait: float | None = None
    if after := (headers.get("retry-after") or "").strip():
        try:
            wait = float(after)
        except ValueError:
            with contextlib.suppress(TypeError, ValueError):
                wait = parsedate_to_datetime(after).timestamp() - ts
    if wait is None and (m := re.search(rb'"(retryDelay|resets_in_seconds|resets_at)"\s*:\s*"?(\d+(?:\.\d+)?)s?"?\s*[,}\]]', body)):
        wait = float(m[2]) - (ts if m[1] == b"resets_at" else 0.0)
    if wait is None or not math.isfinite(wait):
        return None
    return min(max(1.0, wait), DAY_S)


def _extract_client_token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    if hdr_tok := (request.headers.get("x-api-key") or request.headers.get("x-goog-api-key") or bearer).strip():
        return hdr_tok
    return (request.query_params.get("key") or "").strip()


def _filter_csv_header(headers: dict[str, str], name: str, keep: Callable[[str], bool]) -> None:
    if name not in headers:
        return
    kept = [tok for raw in headers[name].split(",") if (tok := raw.strip()) and keep(tok)]
    if kept:
        headers[name] = ",".join(kept)
    else:
        headers.pop(name, None)


def _strip_hosted_tools(
    protocol: str, body: dict[str, Any], headers: dict[str, str], *, route_key: str = ""
) -> bool:
    """Strip provider-hosted web/execution tools and non-cache Anthropic betas when `no_web` is enabled."""
    mutated = False
    for fld in _HOSTED_STRIP_FIELDS:
        if fld in body:
            body.pop(fld, None)
            mutated = True

    if protocol == "openai":
        is_responses = route_key.endswith("responses") or (not route_key and "input" in body)
        if is_responses and body.get("store") is not False:
            body["store"], mutated = False, True
        elif not is_responses and "store" in body:
            body.pop("store", None)
            mutated = True

    if isinstance(body.get("tools"), list):
        kept = []
        for t in body["tools"]:
            if not isinstance(t, dict):
                kept.append(t)
                continue
            if protocol == "gemini":
                nt = {
                    k: v
                    for k, v in t.items()
                    if k not in _GEMINI_HOSTED_TOOL_KEYS and not k.lower().startswith(_HOSTED_TOOL_PREFIXES)
                }
                if len(nt) != len(t):
                    mutated = True
                if nt:
                    kept.append(nt)
            else:
                fn = t.get("function") if isinstance(t.get("function"), dict) else {}
                vals = (
                    str(t.get("type") or "").lower(),
                    str(t.get("name") or "").lower(),
                    str(fn.get("name") or "").lower(),
                )
                if any(v.startswith(_HOSTED_TOOL_PREFIXES) for v in vals):
                    mutated = True
                    continue
                kept.append(t)
        if len(kept) != len(body["tools"]):
            mutated = True
        body["tools"] = kept

    if protocol == "anthropic":
        _filter_csv_header(headers, "anthropic-beta", lambda b: b in _ALLOWED_ANTHROPIC_BETAS)

    return mutated


def _is_no_web(boot: dict[str, Any], hold: dict[str, Any] | None = None) -> bool:
    h = hold if isinstance(hold, dict) else {}
    b = boot if isinstance(boot, dict) else {}
    h_pol = h.get("proxy_policy") if isinstance(h.get("proxy_policy"), dict) else {}
    b_pol = b.get("proxy_policy") if isinstance(b.get("proxy_policy"), dict) else {}
    return bool(h.get("no_web") or h_pol.get("no_hosted_tools") or b.get("no_web") or b_pol.get("no_hosted_tools"))


def _clean_query(query: str, *, strip_key: bool) -> str:
    if not query or not strip_key:
        return query
    return urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() != "key"])


def _forward_headers(raw_headers: Any) -> dict[str, str]:
    out = {k.lower(): v for k, v in raw_headers.items() if k.lower() not in STRIP_REQ_HEADERS}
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


def _infer_meter_run_id(meter: Meter) -> str:
    rt = getattr(meter, "runtime", None)
    cfg = getattr(rt, "config", None)
    folder = getattr(rt, "folder", None)
    cand = (cfg.get("run_id") if isinstance(cfg, dict) else None) or (folder.name if folder is not None else None)
    if isinstance(cand, str) and RUN_ID_RE.match(cand):
        return cand
    return "default"


class ProxyServer:
    """Stateless async minimal-mutation pass-through LLM proxy."""

    def __init__(
        self,
        *,
        env: dict[str, str] | None = None,
        meter: Meter | None = None,
        meters: dict[str, Meter] | None = None,
        runs: dict[str, tuple[str, str]] | None = None,
        default_run: str | None = None,
        subscription: bool = False,
        upstream_proxy: str | None = None,
        record_llm_dir: str | Path | None = None,
        oauth_dir: str | Path | None = None,
        upstream_timeout: float = 900.0,
        charge_retries: int = 8,
        pause_retries: int = 4,
        outage_base_s: float = 60.0,
        max_cached_runs: int = MAX_CACHED_RUNS,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        internal_transport: httpx.AsyncBaseTransport | None = None,
        oauth_manager: OAuthManager | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.env = dict(os.environ if env is None else env)
        self.default_run = default_run
        self.subscription = subscription
        self.upstream_proxy = (upstream_proxy or self.env.get("SWARMORY_UPSTREAM_PROXY") or "").strip() or None
        rec = record_llm_dir or self.env.get("SWARMORY_RECORD_LLM_DIR")
        self.record_llm_dir = Path(rec) if rec else None
        self.charge_retries = max(1, int(charge_retries))
        self.pause_retries = max(1, int(pause_retries))
        self.outage_base_s = float(outage_base_s)
        self.max_cached_runs = max(1, int(max_cached_runs))
        self._clock = clock
        self._monotonic = monotonic

        self._upstream_client = httpx.AsyncClient(
            http2=False,
            limits=httpx.Limits(max_connections=600, max_keepalive_connections=200),
            timeout=httpx.Timeout(connect=15.0, read=upstream_timeout, write=60.0, pool=30.0),
            transport=upstream_transport,
        )
        self._internal_client: httpx.AsyncClient | None = (
            httpx.AsyncClient(
                http2=False,
                limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
                timeout=httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=15.0),
                transport=internal_transport,
            )
            if (runs or internal_transport is not None)
            else None
        )

        self.meters: dict[str, Meter] = dict(meters or {})
        for rid, (server_url, auth) in (runs or {}).items():
            assert self._internal_client is not None
            self.meters[rid] = HttpMeter(server_url, auth, self._internal_client)
        if meter is not None:
            rid = self.default_run or _infer_meter_run_id(meter)
            self.meters[rid] = meter
            if self.default_run is None:
                self.default_run = rid

        self.oauth = oauth_manager or OAuthManager(
            self.env, http_client=self._upstream_client, oauth_dir=oauth_dir, clock=clock
        )
        self.base_prices: dict[str, dict[str, Any]] = load_pricing_catalog()
        self._run_states: OrderedDict[str, _RunState] = OrderedDict()
        self._record_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()

    def routes(self) -> list[StarletteRoute]:
        """Return Starlette routes for mounting directly onto a co-located Swarmory server."""
        return [
            StarletteRoute(f"{prefix}/{{path:path}}", self.handle, methods=["GET", "POST"])
            for prefix in PROXY_ROUTE_PREFIXES
        ]

    def evict_run(self, run_id: str) -> None:
        """Drop cached per-run state for `run_id`."""
        self._run_states.pop(run_id, None)

    async def aclose(self) -> None:
        await self._upstream_client.aclose()
        if self._internal_client is not None:
            await self._internal_client.aclose()

    def _prices_for_run(self, boot: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return merge_pricing_tables(self.base_prices, boot.get("prices"))

    def _get_meter(self, run_id: str) -> Meter | None:
        return self.meters.get(run_id) if (run_id and RUN_ID_RE.match(run_id)) else None

    def _get_run_state(self, run_id: str) -> _RunState | None:
        st = self._run_states.get(run_id)
        if st is not None:
            self._run_states.move_to_end(run_id)
        return st

    async def boot_run(self, run_id: str) -> dict[str, Any]:
        meter = self._get_meter(run_id)
        if meter is None:
            raise LookupError(f"unknown run {run_id!r}")
        code, data = await meter.boot()
        if code != 200:
            raise RuntimeError(f"internal boot failed ({code}): {data}")
        prices = self._prices_for_run(data)
        if run_id in self._run_states:
            st = self._run_states[run_id]
            st.boot = data
            st.prices = prices
            self._run_states.move_to_end(run_id)
        else:
            self._run_states[run_id] = _RunState(boot=data, prices=prices)
            while len(self._run_states) > self.max_cached_runs:
                self._run_states.popitem(last=False)
        return data

    async def _post_charge(self, meter: Meter, payload: dict[str, Any], *, run_id: str | None = None) -> bool:
        for attempt in range(self.charge_retries):
            try:
                code, resp = await meter.charge(payload)
                if code == 200:
                    usd = resp.get("usd") if resp.get("usd") is not None else (resp.get("body") or {}).get("usd")
                    if run_id and isinstance(usd, (int, float)) and usd > 0:
                        if st := self._get_run_state(run_id):
                            u, n = st.avg_usd
                            st.avg_usd = (u + float(usd), n + 1)
                    return True
                if 400 <= code < 500:
                    return False
            except (httpx.HTTPError, OSError):
                pass
            if attempt + 1 < self.charge_retries:
                await asyncio.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
        return False

    async def _post_aborted(
        self, meter: Meter, *, call_id: str, agent: str, model: str, status: int, run_id: str, ms: int = 0, use_sub: bool = False
    ) -> None:
        payload = {
            "call_id": call_id, "agent": agent, "model": model, "asked_model": model,
            "usd": 0.0, "unpriced": False, "subscription": use_sub, "tokens": 0, "usage": {},
            "aborted": True, "incomplete": False, "status": status, "ms": ms,
        }
        await asyncio.shield(self._post_charge(meter, payload, run_id=run_id))

    async def _post_pause(self, meter: Meter, agent: str, reason: str, wait_s: float, call_id: str) -> bool:
        payload = {
            "agent": agent,
            "reason": reason,
            "seconds": round(wait_s, 3),
            "until_wall": round(self._clock() + wait_s, 3),
            "release_call_id": call_id,
        }
        for attempt in range(self.pause_retries):
            try:
                code, _resp = await meter.pause(payload)
                if code == 200:
                    return True
                if 400 <= code < 500:
                    return False
            except (httpx.HTTPError, OSError):
                pass
            if attempt + 1 < self.pause_retries:
                await asyncio.sleep(min(0.05 * (2 ** min(attempt, 4)), 1.0))
        return False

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
        meter: Meter,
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
            await self._post_aborted(meter, call_id=call_id, agent=agent, model=model, status=401, run_id=run_id, ms=ms, use_sub=use_sub)
            return None, JSONResponse(route.error_body(401, str(exc), error_type="authentication_error"), status_code=401)
        except OAuthRefreshError as exc:
            await asyncio.shield(self._post_pause(meter, agent, "auth_error", 300.0, call_id))
            return None, JSONResponse(route.error_body(503, str(exc)), status_code=503)
        except OAuthError as exc:
            if force_refresh:
                await asyncio.shield(self._post_pause(meter, agent, "auth_error", 300.0, call_id))
                return None, JSONResponse(route.error_body(503, str(exc)), status_code=503)
            await self._post_aborted(meter, call_id=call_id, agent=agent, model=model, status=403, run_id=run_id, ms=ms, use_sub=use_sub)
            return None, JSONResponse(route.error_body(403, str(exc)), status_code=403)
        if signed is None:
            if force_refresh:
                await asyncio.shield(self._post_pause(meter, agent, "auth_error", 300.0, call_id))
                return None, JSONResponse(route.error_body(503, "OAuth credentials unavailable"), status_code=503)
            await self._post_aborted(meter, call_id=call_id, agent=agent, model=model, status=503, run_id=run_id, ms=ms, use_sub=use_sub)
            msg = f"proxy holds no {route.name} credential ({_missing_cred_label(route, use_sub=use_sub)})"
            return None, JSONResponse(route.error_body(503, msg), status_code=503)
        return signed, None

    async def _prepare_request(
        self, request: Request, run_id: str, err_fn: Callable[[int, str], dict[str, Any]]
    ) -> tuple[bytes, str, dict[str, Any], dict[str, dict[str, Any]], Response | None]:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return b"", "", {}, {}, JSONResponse(err_fn(413, "request exceeds 32 MB"), status_code=413)
        token = _extract_client_token(request)
        if not token:
            return b"", "", {}, {}, JSONResponse(err_fn(401, "missing proxy token"), status_code=401)
        st = self._get_run_state(run_id)
        if st is None:
            try:
                await self.boot_run(run_id)
                st = self._get_run_state(run_id)
            except Exception as exc:
                return b"", "", {}, {}, JSONResponse(err_fn(503, f"server unavailable: {exc}"), status_code=503)
        assert st is not None
        return body, token, st.boot, st.prices, None

    def _get_record_lock(self, safe_agent: str) -> asyncio.Lock:
        lock = self._record_locks.get(safe_agent)
        if lock is not None:
            self._record_locks.move_to_end(safe_agent)
            return lock
        lock = asyncio.Lock()
        self._record_locks[safe_agent] = lock
        if len(self._record_locks) > MAX_RECORD_LOCKS:
            for key in list(self._record_locks):
                if key != safe_agent and not self._record_locks[key].locked():
                    self._record_locks.pop(key, None)
                    if len(self._record_locks) <= MAX_RECORD_LOCKS:
                        break
        return lock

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
        async with self._get_record_lock(safe):
            self.record_llm_dir.mkdir(parents=True, exist_ok=True)
            with (self.record_llm_dir / f"{safe}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line)

    async def handle(self, request: Request) -> Response:
        run_id = (request.headers.get("x-swarmory-run") or self.default_run or "").strip()
        meter = self._get_meter(run_id)
        if meter is None:
            return JSONResponse({"error": "unknown run"}, status_code=404)

        resolved = resolve_route(request.method, request.url.path)
        if not resolved:
            return JSONResponse({"error": f"proxy does not serve {request.method} {request.url.path}"}, status_code=404)
        route, is_model_call, route_key, subpath, path_model = resolved

        body, token, boot, prices, err_resp = await self._prepare_request(request, run_id, route.error_body)
        if err_resp is not None:
            return err_resp

        if not is_model_call:
            return await self._handle_aux(meter, route, route_key, token, body, prices, path_model=path_model)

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
        # Refresh boot_cache BEFORE hold if a dynamically added agent (op.add) is missing.
        if agent_hint and _agent_info(boot, agent_hint) is None:
            with contextlib.suppress(Exception):
                boot = await self.boot_run(run_id)
                if st := self._get_run_state(run_id):
                    prices = st.prices

        hint_sub = self._uses_sub(_agent_info(boot, agent_hint))
        hold_model = self._canonical_model(boot, agent_hint, route.name, asked)
        call_id = f"c-{secrets.token_hex(8)}"
        st = self._get_run_state(run_id)
        u, n = st.avg_usd if st is not None else (0.0, 0)
        est = estimate_usd(prices, hold_model, len(body), (u / n) if n else 0.0, self_hosted=self._is_self_hosted(route, use_sub=hint_sub))

        # Authenticate token & reserve hold BEFORE touching OAuth or pausing agents.
        try:
            code, hold = await meter.hold({"token": token, "call_id": call_id, "est_usd": est, "model": hold_model})
        except (httpx.HTTPError, OSError) as exc:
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
            with contextlib.suppress(Exception):
                boot = await self.boot_run(run_id)
                if st := self._get_run_state(run_id):
                    prices = st.prices
                agent_info = _agent_info(boot, agent)
        agents = boot.get("agents") or ()
        agent_count = len(agents) if isinstance(agents, list) else 1
        boot_limits = boot.get("limits") if isinstance(boot.get("limits"), dict) else {}
        max_oauth_agents = boot_limits.get("max_oauth_agents")
        use_sub = self._uses_sub(agent_info)
        hold_model = self._canonical_model(boot, agent, route.name, asked)

        signed, sign_err = await self._sign_or_error(
            route, meter=meter, run_id=run_id, call_id=call_id, agent=agent, model=hold_model,
            use_sub=use_sub, agent_count=agent_count, max_oauth_agents=max_oauth_agents,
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
        if _is_no_web(boot, hold) and _strip_hosted_tools(route.protocol, req, base_headers, route_key=route_key):
            mutated = True
        out_body = json.dumps(req, ensure_ascii=False).encode("utf-8") if mutated else body

        ctx = _CallCtx(
            run_id=run_id, meter=meter, route=route, signed=signed, use_sub=use_sub,
            agent_count=agent_count, max_oauth_agents=max_oauth_agents, method=request.method, subpath=subpath,
            clean_q=_clean_query(request.url.query, strip_key=(route.protocol == "gemini")),
            base_headers=base_headers, out_body=out_body, req_dict=req, call_id=call_id, agent=agent,
            team=hold.get("team") or (agent_info or {}).get("team"), turn=hold.get("turn"),
            hold_model=hold_model, prices=prices,
        )
        return await self._forward_upstream(ctx)

    async def _handle_aux(
        self, meter: Meter, route: Route, route_key: str, token: str, body: bytes, prices: dict[str, Any], *, path_model: str | None = None
    ) -> Response:
        try:
            code, info = await meter.hold(
                {"token": token, "call_id": f"chk-{secrets.token_hex(6)}", "est_usd": 0.0, "check_only": True}
            )
        except (httpx.HTTPError, OSError) as exc:
            return JSONResponse(route.error_body(503, f"server check failed: {exc}"), status_code=503)
        if code != 200:
            return JSONResponse(route.error_body(code, info.get("detail") or info.get("error", "unauthorized")), status_code=code)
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
            if st := self._get_run_state(ctx.run_id):
                st.reset_streak(ctx.agent)
        payload = {
            "call_id": ctx.call_id, "agent": ctx.agent, "model": resp_model, "asked_model": ctx.hold_model,
            "usd": usd, "unpriced": unpriced, "subscription": ctx.use_sub, "tokens": toks, "usage": used,
            "aborted": False, "incomplete": incomplete, "status": status, "ms": int((self._monotonic() - t0) * 1000),
        }
        await asyncio.shield(self._post_charge(ctx.meter, payload, run_id=ctx.run_id))
        if self.record_llm_dir is not None:
            await asyncio.shield(self._record_llm_call(ctx, resp_model, extractor.recorded_response(), used, usd, summary.finish_reason))

    def _bump_streak(self, run_id: str, agent: str) -> int:
        st = self._get_run_state(run_id)
        return st.bump_streak(agent) if st is not None else 0

    async def _forward_upstream(self, ctx: _CallCtx) -> Response:
        t0 = self._monotonic()
        try:
            resp = await self._open_upstream(ctx)
        except httpx.HTTPError as exc:
            streak = self._bump_streak(ctx.run_id, ctx.agent)
            await asyncio.shield(self._post_pause(ctx.meter, ctx.agent, "outage", min(self.outage_base_s * (2 ** streak), 3600.0), ctx.call_id))
            return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        # Single-flight OAuth refresh + 1 retry on 401 (non-refreshable tokens fail cleanly with 401!)
        if resp.status_code == 401 and ctx.signed.is_oauth:
            await resp.aclose()
            refreshed, sign_err = await self._sign_or_error(
                ctx.route, meter=ctx.meter, run_id=ctx.run_id, call_id=ctx.call_id,
                agent=ctx.agent, model=ctx.hold_model, use_sub=ctx.use_sub, agent_count=ctx.agent_count,
                max_oauth_agents=ctx.max_oauth_agents,
                force_refresh=True, failed_token=ctx.signed.token_snapshot, ms=int((self._monotonic() - t0) * 1000),
            )
            if sign_err is not None or refreshed is None:
                return sign_err or JSONResponse(ctx.route.error_body(503, "OAuth credentials unavailable"), status_code=503)
            ctx.signed = refreshed
            try:
                resp = await self._open_upstream(ctx)
            except httpx.HTTPError as exc:
                await asyncio.shield(self._post_pause(ctx.meter, ctx.agent, "outage", self.outage_base_s, ctx.call_id))
                return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        status, resp_headers = resp.status_code, _downstream_headers(resp.headers)
        if status == 429 or status >= 500:
            err_body = await _read_bounded(resp, ERROR_SNIPPET_BYTES)
            streak = self._bump_streak(ctx.run_id, ctx.agent)
            explicit = _explicit_retry_delay(resp.headers, err_body, now=self._clock())
            wait_s = explicit if explicit is not None else min(self.outage_base_s * (2 ** streak), 3600.0)
            await asyncio.shield(self._post_pause(ctx.meter, ctx.agent, "rate_limit" if status == 429 else "outage", wait_s, ctx.call_id))
            return Response(content=err_body, status_code=status, headers=resp_headers)

        if not 200 <= status < 300:
            err_body = await _read_bounded(resp, MAX_BODY_BYTES)
            await self._post_aborted(
                ctx.meter, call_id=ctx.call_id, agent=ctx.agent, model=ctx.hold_model,
                status=status, run_id=ctx.run_id, ms=int((self._monotonic() - t0) * 1000), use_sub=ctx.use_sub,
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


def mount_proxy(app: Starlette, proxy: ProxyServer) -> Starlette:
    """Mount proxy routes onto an existing Starlette app (caller closes `proxy.aclose()` on shutdown)."""
    app.router.routes.extend(proxy.routes())
    app.state.proxy = proxy
    return app


def create_app(proxy: ProxyServer) -> Starlette:
    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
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


create_proxy_app = create_app

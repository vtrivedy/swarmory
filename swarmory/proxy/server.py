"""Stateless async minimal-mutation LLM proxy (Starlette + httpx)."""
from __future__ import annotations

import asyncio, contextlib, json, math, os, re, secrets, sqlite3, time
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
    OAUTH_HARNESS_PROVIDER, OAUTH_HARNESSES, OAuthError, OAuthManager,
    OAuthNonRefreshableError, OAuthRefreshError, Route, SignedRequest, resolve_route,
)
from swarmory.models import is_model_snapshot, strip_provider
from swarmory.proxy.usage import (
    UsageExtractor, estimate_usd, load_pricing_catalog,
    lookup_price, merge_pricing_tables, price_usage,
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
SAFE_AGENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DAY_S, MAX_BODY_BYTES, ERROR_SNIPPET_BYTES = 24 * 3600, 32 << 20, 4096
MAX_CACHED_RUNS, MAX_STREAK_AGENTS, MAX_RECORD_LOCKS = 64, 1024, 256
PROXY_ROUTE_PREFIXES: tuple[str, ...] = ("/anthropic", "/openai", "/gemini")

STRIP_REQ_HEADERS = frozenset({
    "authorization", "x-api-key", "x-goog-api-key", "cookie", "x-swarmory-run", "host",
    "connection", "content-length", "transfer-encoding", "keep-alive", "proxy-connection", "te", "upgrade", "accept-encoding",
})
STRIP_RESP_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding", "connection", "keep-alive", "proxy-connection", "te", "upgrade"})
_HOSTED_STRIP_FIELDS = ("mcp_servers", "container", "context_management")
_HOSTED_TOOL_PREFIXES = ("web_search", "websearch", "web_fetch", "webfetch", "computer_", "bash_", "code_execution")
_GEMINI_HOSTED_KEYS = frozenset({"googleSearch", "google_search", "googleSearchRetrieval", "urlContext", "url_context", "codeExecution", "code_execution"})
_ALLOWED_ANTHROPIC_BETAS = frozenset({"prompt-caching-2024-07-31", "extended-cache-ttl-2025-04-11", "interleaved-thinking-2025-05-14"})


class Meter(Protocol):
    """4-method metering contract between ProxyServer and a Swarmory runtime."""

    async def boot(self) -> tuple[int, dict[str, Any]]: ...
    async def hold(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...
    async def charge(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...
    async def pause(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...


class InProcessMeter:
    """Zero-HTTP Meter calling Runtime.internal_* directly in-process (co-located mode)."""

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
        except sqlite3.OperationalError as exc:
            return 503, {"error": "db_busy", "detail": str(exc)}
        except Exception as exc:
            status, kind = getattr(exc, "status", None), getattr(exc, "kind", None)
            if isinstance(status, int) and isinstance(kind, str):
                return status, {"error": kind, "detail": getattr(exc, "text", None) or str(exc)}
            if type(exc).__name__ == "KeyMismatch":
                return 409, {"error": "key_mismatch", "detail": str(exc)}
            return 500, {"error": "internal_error", "detail": str(exc)}

    async def boot(self) -> tuple[int, dict[str, Any]]: return await self._call(self.runtime.internal_boot)
    async def hold(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: return await self._call(self.runtime.internal_hold, req)
    async def charge(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: return await self._call(self.runtime.internal_charge, req)
    async def pause(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: return await self._call(self.runtime.internal_pause, req)


class HttpMeter:
    """HTTP Meter for split-secret cloud mode talking to coordinator `/internal/*` endpoints."""

    def __init__(self, server_url: str, proxy_auth: str, client: httpx.AsyncClient):
        self.server_url, self.proxy_auth, self.client = server_url.rstrip("/"), proxy_auth, client

    async def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url, hdrs = f"{self.server_url}{path}", {"Authorization": f"Bearer {self.proxy_auth}"}
        resp = await (self.client.get(url, headers=hdrs) if method == "GET" else self.client.post(url, headers=hdrs, json=body or {}))
        try: data = resp.json() if resp.content else {}
        except ValueError: data = {"error": resp.text}
        return resp.status_code, data if isinstance(data, dict) else {"data": data}

    async def boot(self) -> tuple[int, dict[str, Any]]: return await self._req("GET", "/internal/boot")
    async def hold(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: return await self._req("POST", "/internal/hold", req)
    async def charge(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: return await self._req("POST", "/internal/charge", req)
    async def pause(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]: return await self._req("POST", "/internal/pause", req)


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
    session: int | None
    turn: int | None
    hold_model: str
    prices: dict[str, dict[str, Any]]


def _explicit_retry_delay(headers: httpx.Headers | dict[str, str], body: bytes, *, now: float | None = None) -> float | None:
    """Parse explicit upstream Retry-After header or JSON retryDelay/resets_* hint, or None if absent."""
    ts, wait = (time.time() if now is None else now), None
    if after := (headers.get("retry-after") or "").strip():
        try: wait = float(after)
        except ValueError:
            with contextlib.suppress(TypeError, ValueError):
                wait = parsedate_to_datetime(after).timestamp() - ts
    if wait is None and (m := re.search(rb'"(retryDelay|resets_in_seconds|resets_at)"\s*:\s*"?(\d+(?:\.\d+)?)s?"?\s*[,}\]]', body)):
        wait = float(m[2]) - (ts if m[1] == b"resets_at" else 0.0)
    return min(max(1.0, wait), DAY_S) if (wait is not None and math.isfinite(wait)) else None


def _extract_client_token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    return (request.headers.get("x-api-key") or request.headers.get("x-goog-api-key") or bearer or request.query_params.get("key") or "").strip()


def _strip_hosted_tools(protocol: str, body: dict[str, Any], headers: dict[str, str], *, route_key: str = "") -> bool:
    """Strip provider-hosted web/execution tools and non-cache Anthropic betas when `no_web` is enabled."""
    mutated = False
    for field in _HOSTED_STRIP_FIELDS:
        if field in body:
            del body[field]
            mutated = True
    if protocol == "openai":
        is_resp = route_key.endswith("responses") or (not route_key and "input" in body)
        if is_resp and body.get("store") is not False:
            body["store"], mutated = False, True
        elif not is_resp and "store" in body:
            body.pop("store", None)
            mutated = True
    if isinstance(body.get("tools"), list):
        kept = []
        for t in body["tools"]:
            if not isinstance(t, dict):
                kept.append(t)
            elif protocol == "gemini":
                nt = {k: v for k, v in t.items() if k not in _GEMINI_HOSTED_KEYS and not k.lower().startswith(_HOSTED_TOOL_PREFIXES)}
                mutated = mutated or len(nt) != len(t)
                if nt: kept.append(nt)
            else:
                fn = t.get("function") if isinstance(t.get("function"), dict) else {}
                vals = (str(t.get("type") or "").lower(), str(t.get("name") or "").lower(), str(fn.get("name") or "").lower())
                # Provider MCP connectors are tool types. Local MCP functions and
                # namespaces merely have names such as mcp__swarmory.
                if vals[0].startswith("mcp") or any(v.startswith(_HOSTED_TOOL_PREFIXES) for v in vals):
                    mutated = True
                else:
                    kept.append(t)
        if len(kept) != len(body["tools"]):
            mutated = True
        body["tools"] = kept
    if protocol == "anthropic" and "anthropic-beta" in headers:
        kept_b = [b for raw in headers["anthropic-beta"].split(",") if (b := raw.strip()) and b in _ALLOWED_ANTHROPIC_BETAS]
        if kept_b: headers["anthropic-beta"] = ",".join(kept_b)
        else: headers.pop("anthropic-beta", None)
    return mutated


def _agent_info(boot: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((a for a in (boot.get("agents") or ()) if isinstance(a, dict) and a.get("name") == name), None) if name else None


def _oauth_agent_count(boot: dict[str, Any], route_name: str) -> int:
    agents = boot.get("agents")
    if not isinstance(agents, list):
        return 1
    return sum(1 for a in agents if isinstance(a, dict) and OAUTH_HARNESS_PROVIDER.get(str(a.get("harness") or "")) == route_name)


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
    cfg, folder = getattr(rt, "config", None), getattr(rt, "folder", None)
    cand = (cfg.get("run_id") if isinstance(cfg, dict) else None) or (folder.name if folder is not None else None)
    return cand if (isinstance(cand, str) and RUN_ID_RE.match(cand)) else "default"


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
        self.default_run, self.subscription = default_run, subscription
        self.upstream_proxy = (upstream_proxy or self.env.get("SWARMORY_UPSTREAM_PROXY") or "").strip() or None
        rec = record_llm_dir or self.env.get("SWARMORY_RECORD_LLM_DIR")
        self.record_llm_dir = Path(rec) if rec else None
        self.charge_retries, self.pause_retries = max(1, int(charge_retries)), max(1, int(pause_retries))
        self.outage_base_s, self.max_cached_runs = float(outage_base_s), max(1, int(max_cached_runs))
        self._clock, self._monotonic = clock, monotonic

        self._upstream_client = httpx.AsyncClient(
            http2=False, limits=httpx.Limits(max_connections=600, max_keepalive_connections=200),
            timeout=httpx.Timeout(connect=15.0, read=upstream_timeout, write=60.0, pool=30.0), transport=upstream_transport,
        )
        self._internal_client: httpx.AsyncClient | None = (
            httpx.AsyncClient(
                http2=False, limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
                timeout=httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=15.0), transport=internal_transport,
            )
            if (runs or internal_transport is not None) else None
        )

        self.meters: dict[str, Meter] = dict(meters or {})
        for rid, (server_url, auth) in (runs or {}).items():
            assert self._internal_client is not None
            self.meters[rid] = HttpMeter(server_url, auth, self._internal_client)
        if meter is not None:
            rid = self.default_run or _infer_meter_run_id(meter)
            self.meters[rid] = meter
            self.default_run = self.default_run or rid

        self.oauth = oauth_manager or OAuthManager(self.env, http_client=self._upstream_client, oauth_dir=oauth_dir, clock=clock)
        self.base_prices: dict[str, dict[str, Any]] = load_pricing_catalog()
        self._run_states: OrderedDict[str, _RunState] = OrderedDict()
        self._record_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()

    def routes(self) -> list[StarletteRoute]:
        return [StarletteRoute(f"{p}/{{path:path}}", self.handle, methods=["GET", "POST"]) for p in PROXY_ROUTE_PREFIXES]

    def evict_run(self, run_id: str) -> None:
        self._run_states.pop(run_id, None)

    async def aclose(self) -> None:
        await self._upstream_client.aclose()
        if self._internal_client is not None:
            await self._internal_client.aclose()

    def _get_meter(self, run_id: str) -> Meter | None:
        return self.meters.get(run_id) if (run_id and RUN_ID_RE.match(run_id)) else None

    def _get_run_state(self, run_id: str) -> _RunState | None:
        if (st := self._run_states.get(run_id)) is not None:
            self._run_states.move_to_end(run_id)
        return st

    async def boot_run(self, run_id: str) -> dict[str, Any]:
        if (meter := self._get_meter(run_id)) is None:
            raise LookupError(f"unknown run {run_id!r}")
        code, data = await meter.boot()
        if code != 200:
            raise RuntimeError(f"internal boot failed ({code}): {data}")
        prices = merge_pricing_tables(self.base_prices, data.get("prices"))
        if run_id in self._run_states:
            st = self._run_states[run_id]
            st.boot, st.prices = data, prices
            self._run_states.move_to_end(run_id)
        else:
            self._run_states[run_id] = _RunState(boot=data, prices=prices)
            while len(self._run_states) > self.max_cached_runs:
                self._run_states.popitem(last=False)
        return data

    async def _retry_meter(self, call: Callable[[dict[str, Any]], Any], payload: dict[str, Any], retries: int) -> dict[str, Any] | None:
        for attempt in range(retries):
            try:
                code, resp = await call(payload)
                if code == 200:
                    return resp
                if 400 <= code < 500:
                    return None
            except Exception:
                pass
            if attempt + 1 < retries:
                await asyncio.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
        return None

    async def _post_charge(self, meter: Meter, payload: dict[str, Any], *, run_id: str | None = None) -> bool:
        if (resp := await self._retry_meter(meter.charge, payload, self.charge_retries)) is None:
            return False
        usd = resp.get("usd")
        if run_id and isinstance(usd, (int, float)) and usd > 0 and (st := self._get_run_state(run_id)):
            u, n = st.avg_usd
            st.avg_usd = (u + float(usd), n + 1)
        return True

    async def _post_aborted(self, meter: Meter, *, call_id: str, agent: str, model: str, status: int, run_id: str, ms: int = 0, use_sub: bool = False) -> None:
        payload = {
            "call_id": call_id, "agent": agent, "model": model, "asked_model": model, "usd": 0.0,
            "unpriced": False, "subscription": use_sub, "tokens": 0, "usage": {}, "aborted": True, "incomplete": False, "status": status, "ms": ms,
        }
        await asyncio.shield(self._post_charge(meter, payload, run_id=run_id))

    async def _post_pause(self, meter: Meter, agent: str, reason: str, wait_s: float, call_id: str) -> bool:
        payload = {"agent": agent, "reason": reason, "seconds": round(wait_s, 3), "until_wall": round(self._clock() + wait_s, 3), "release_call_id": call_id}
        return await self._retry_meter(meter.pause, payload, self.pause_retries) is not None

    def _canonical_model(self, boot: dict[str, Any], agent: str, route_name: str, asked: str) -> str:
        if (info := _agent_info(boot, agent)) and (cfg := info.get("model")):
            if cfg in (asked, f"{route_name}/{asked}", f"gemini/{asked}") or is_model_snapshot(asked, cfg):
                return str(cfg)
        return asked

    def _uses_sub(self, agent_info: dict[str, Any] | None) -> bool:
        return bool(self.subscription and agent_info and agent_info.get("harness") in OAUTH_HARNESSES)

    def _is_self_hosted(self, route: Route, *, use_sub: bool) -> bool:
        return False if (use_sub and route.login_var) else (bool(route.self_hosted) or (route.protocol == "openai" and bool(self.upstream_proxy)))

    async def _sign_or_error(
        self, route: Route, *, meter: Meter, run_id: str, call_id: str, agent: str, model: str,
        use_sub: bool, agent_count: int, max_oauth_agents: int | None = None,
        force_refresh: bool = False, failed_token: str | None = None, ms: int = 0,
    ) -> tuple[SignedRequest | None, Response | None]:
        pause_msg: str | None = None
        abort_err: tuple[int, str, str] | None = None
        try:
            signed = (
                await self.oauth.get_signed(route.name, agent_count=agent_count, max_agents=max_oauth_agents, force_refresh=force_refresh, failed_token=failed_token)
                if (use_sub and route.login_var)
                else route.sign_api_key(self.env, upstream_proxy=self.upstream_proxy)
            )
            if signed is not None:
                return signed, None
            if force_refresh:
                pause_msg = "OAuth credentials unavailable"
            else:
                lbl = str(route.login_var) if (use_sub and route.login_var) else " or ".join(route.env_keys)
                abort_err = (503, f"proxy holds no {route.name} credential ({lbl})", "proxy_error")
        except OAuthNonRefreshableError as exc:
            abort_err = (401, str(exc), "authentication_error")
        except OAuthRefreshError as exc:
            pause_msg = str(exc)
        except OAuthError as exc:
            if force_refresh: pause_msg = str(exc)
            else: abort_err = (403, str(exc), "proxy_error")
        if pause_msg is not None:
            await asyncio.shield(self._post_pause(meter, agent, "auth_error", 300.0, call_id))
            return None, JSONResponse(route.error_body(503, pause_msg), status_code=503)
        assert abort_err is not None
        code, msg, etype = abort_err
        await self._post_aborted(meter, call_id=call_id, agent=agent, model=model, status=code, run_id=run_id, ms=ms, use_sub=use_sub)
        return None, JSONResponse(route.error_body(code, msg, error_type=etype), status_code=code)

    async def _prepare_request(self, request: Request, run_id: str, err_fn: Callable[[int, str], dict[str, Any]]) -> tuple[bytes, str, _RunState | None, Response | None]:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return b"", "", None, JSONResponse(err_fn(413, "request exceeds 32 MB"), status_code=413)
        if not (token := _extract_client_token(request)):
            return b"", "", None, JSONResponse(err_fn(401, "missing proxy token"), status_code=401)
        if (st := self._get_run_state(run_id)) is None:
            try:
                await self.boot_run(run_id)
                st = self._get_run_state(run_id)
            except Exception as exc:
                return b"", "", None, JSONResponse(err_fn(503, f"server unavailable: {exc}"), status_code=503)
        return body, token, st, None

    def _get_record_lock(self, safe_agent: str) -> asyncio.Lock:
        if (lock := self._record_locks.get(safe_agent)) is not None:
            self._record_locks.move_to_end(safe_agent)
            return lock
        lock = self._record_locks[safe_agent] = asyncio.Lock()
        if len(self._record_locks) > MAX_RECORD_LOCKS:
            for k in list(self._record_locks):
                if k != safe_agent and not self._record_locks[k].locked():
                    self._record_locks.pop(k, None)
                    if len(self._record_locks) <= MAX_RECORD_LOCKS:
                        break
        return lock

    async def _record_llm_call(self, ctx: _CallCtx, model: str, resp_body: dict[str, Any], usage: dict[str, Any], usd: float | None, finish_reason: str | None) -> None:
        if self.record_llm_dir is None:
            return
        safe = SAFE_AGENT_RE.sub("_", ctx.agent).strip(".") or "unknown"
        line = json.dumps({
            "call_id": ctx.call_id, "agent": ctx.agent, "team": ctx.team, "turn": ctx.turn, "model": model,
            "request": ctx.req_dict, "response": resp_body, "usage": usage, "usd": usd, "finish_reason": finish_reason,
        }, ensure_ascii=False) + "\n"
        async with self._get_record_lock(safe):
            self.record_llm_dir.mkdir(parents=True, exist_ok=True)
            with (self.record_llm_dir / f"{safe}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line)

    async def _refresh_agent_boot(self, run_id: str, agent: str, boot: dict[str, Any], prices: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any] | None]:
        info = _agent_info(boot, agent)
        if agent and info is None:
            with contextlib.suppress(Exception):
                boot = await self.boot_run(run_id)
                if st := self._get_run_state(run_id):
                    prices = st.prices
                info = _agent_info(boot, agent)
        return boot, prices, info

    async def handle(self, request: Request) -> Response:
        run_id = (request.headers.get("x-swarmory-run") or self.default_run or "").strip()
        if (meter := self._get_meter(run_id)) is None:
            return JSONResponse({"error": "unknown run"}, status_code=404)
        if not (resolved := resolve_route(request.method, request.url.path)):
            return JSONResponse({"error": f"proxy does not serve {request.method} {request.url.path}"}, status_code=404)
        route, is_model_call, route_key, subpath, path_model = resolved

        body, token, st, err_resp = await self._prepare_request(request, run_id, route.error_body)
        if err_resp is not None or st is None:
            return err_resp or JSONResponse(route.error_body(503, "server unavailable"), status_code=503)
        boot, prices = st.boot, st.prices
        if not is_model_call:
            return await self._handle_aux(meter, route, route_key, token, body, prices, path_model=path_model)

        try: req = json.loads(body) if body else None
        except (ValueError, RecursionError): req = None
        if not isinstance(req, dict):
            return JSONResponse(route.error_body(400, "JSON object body required"), status_code=400)
        if not (asked := (req.get("model") if isinstance(req.get("model"), str) else "") or (path_model or "")):
            return JSONResponse(route.error_body(400, "model is required"), status_code=400)

        agent_hint = token.rsplit(".", 2)[0] if "." in token else ""
        # Refresh boot_cache BEFORE hold if a dynamically added agent (op.add) is missing.
        boot, prices, hint_info = await self._refresh_agent_boot(run_id, agent_hint, boot, prices)
        hold_model, call_id = self._canonical_model(boot, agent_hint, route.name, asked), f"c-{secrets.token_hex(8)}"
        u, n = st.avg_usd
        self_hosted = self._is_self_hosted(route, use_sub=self._uses_sub(hint_info))
        est = estimate_usd(prices, hold_model, len(body), (u / n) if n else 0.0, self_hosted=self_hosted)

        # Authenticate token & reserve hold BEFORE touching OAuth or pausing agents.
        try:
            code, hold = await meter.hold({
                "token": token, "call_id": call_id, "est_usd": est, "model": hold_model,
                "priced": self_hosted or lookup_price(prices, hold_model) is not None,
                "provider": route.name,
            })
        except (httpx.HTTPError, OSError, sqlite3.Error) as exc:
            return JSONResponse(route.error_body(503, f"server hold failed: {exc}"), status_code=503)
        if code != 200:
            msg = hold.get("detail") or hold.get("error", "hold refused")
            if code == 402:
                return JSONResponse(route.error_body(402, msg, error_type="budget_exceeded"), status_code=402, headers={"X-Swarmory-Reason": "budget_exceeded"})
            return JSONResponse(route.error_body(code, msg), status_code=code)

        agent = str(hold.get("agent") or agent_hint)
        boot, prices, agent_info = await self._refresh_agent_boot(run_id, agent, boot, prices)
        agent_count = _oauth_agent_count(boot, route.name)
        max_oauth = (boot.get("limits") if isinstance(boot.get("limits"), dict) else {}).get("max_oauth_agents")
        use_sub, hold_model = self._uses_sub(agent_info), self._canonical_model(boot, agent, route.name, asked)

        signed, sign_err = await self._sign_or_error(
            route, meter=meter, run_id=run_id, call_id=call_id, agent=agent, model=hold_model,
            use_sub=use_sub, agent_count=agent_count, max_oauth_agents=max_oauth,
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

        base_headers = {k.lower(): v for k, v in request.headers.items() if k.lower() not in STRIP_REQ_HEADERS}
        base_headers["content-type"] = "application/json"
        if bool((hold or {}).get("no_web") or boot.get("no_web")) and _strip_hosted_tools(route.protocol, req, base_headers, route_key=route_key):
            mutated = True
        raw_q = request.url.query
        clean_q = urlencode([(k, v) for k, v in parse_qsl(raw_q, keep_blank_values=True) if k.lower() != "key"]) if (raw_q and route.protocol == "gemini") else raw_q

        ctx = _CallCtx(
            run_id=run_id, meter=meter, route=route, signed=signed, use_sub=use_sub, agent_count=agent_count, max_oauth_agents=max_oauth,
            method=request.method, subpath=subpath, clean_q=clean_q, base_headers=base_headers,
            out_body=(json.dumps(req, ensure_ascii=False).encode("utf-8") if mutated else body), req_dict=req, call_id=call_id,
            agent=agent, team=hold.get("team") or (agent_info or {}).get("team"), session=hold.get("session"), turn=hold.get("turn"),
            hold_model=hold_model, prices=prices,
        )
        return await self._forward_upstream(ctx)

    async def _handle_aux(self, meter: Meter, route: Route, route_key: str, token: str, body: bytes, prices: dict[str, Any], *, path_model: str | None = None) -> Response:
        try:
            code, info = await meter.hold({"token": token, "call_id": f"chk-{secrets.token_hex(6)}", "est_usd": 0.0, "check_only": True})
        except (httpx.HTTPError, OSError, sqlite3.Error) as exc:
            return JSONResponse(route.error_body(503, f"server check failed: {exc}"), status_code=503)
        if code != 200:
            return JSONResponse(route.error_body(code, info.get("detail") or info.get("error", "unauthorized")), status_code=code)
        if route_key.endswith("/models/*") and path_model:
            return JSONResponse({"name": f"models/{path_model}", "displayName": path_model, "supportedGenerationMethods": ["generateContent", "countTokens"]})
        if route_key.endswith("/models") or route_key == "models":
            return JSONResponse(route.static_models([strip_provider(info["model"])] if info.get("model") else sorted(prices)))
        est_toks = max(1, len(body) // 4)
        return JSONResponse({"input_tokens": est_toks, "totalTokens": est_toks})

    async def _open_upstream(self, ctx: _CallCtx) -> httpx.Response:
        up_hdrs, up_path = ctx.signed.sign(dict(ctx.base_headers), ctx.subpath + (f"?{ctx.clean_q}" if ctx.clean_q else ""))
        url = ctx.signed.base_url.rstrip("/") + "/" + up_path.lstrip("/")
        return await self._upstream_client.send(self._upstream_client.build_request(ctx.method, url, headers=up_hdrs, content=ctx.out_body), stream=True)

    async def _settle_call(self, ctx: _CallCtx, extractor: UsageExtractor, *, status: int, t0: float, disconnected: bool) -> None:
        summary = extractor.finish()
        used, resp_model, toks = summary.to_dict(), summary.model or ctx.hold_model, summary.total_tokens
        incomplete = disconnected and not summary.completed
        if ctx.signed.self_hosted:
            usd: float | None = 0.0
            unpriced = False
        elif toks > 0 or summary.web_searches > 0:
            computed = price_usage(ctx.prices, resp_model, used, asked_model=ctx.hold_model, self_hosted=False)
            usd, unpriced = (None, True) if computed is None else (computed, False)
        else:
            unpriced = (not incomplete) or (lookup_price(ctx.prices, resp_model, ctx.hold_model) is None)
            usd = 0.0 if (incomplete and not unpriced) else None
        if not incomplete and (st := self._get_run_state(ctx.run_id)):
            st.streaks.pop(ctx.agent, None)
        payload = {
            "call_id": ctx.call_id, "agent": ctx.agent, "model": resp_model, "asked_model": ctx.hold_model, "usd": usd,
            "session": ctx.session, "turn": ctx.turn,
            "unpriced": unpriced, "subscription": ctx.use_sub, "tokens": toks, "usage": used,
            "aborted": False, "incomplete": incomplete, "status": status, "ms": int((self._monotonic() - t0) * 1000),
        }
        await asyncio.shield(self._post_charge(ctx.meter, payload, run_id=ctx.run_id))
        if self.record_llm_dir is not None:
            await asyncio.shield(self._record_llm_call(ctx, resp_model, extractor.recorded_response(), used, usd, summary.finish_reason))

    def _bump_streak(self, run_id: str, agent: str) -> int:
        return st.bump_streak(agent) if (st := self._get_run_state(run_id)) is not None else 0

    async def _forward_upstream(self, ctx: _CallCtx) -> Response:
        t0 = self._monotonic()
        try:
            resp = await self._open_upstream(ctx)
        except httpx.HTTPError as exc:
            wait = min(self.outage_base_s * (2 ** self._bump_streak(ctx.run_id, ctx.agent)), 3600.0)
            await asyncio.shield(self._post_pause(ctx.meter, ctx.agent, "outage", wait, ctx.call_id))
            return JSONResponse(ctx.route.error_body(502, f"upstream unreachable: {exc}"), status_code=502)

        # Single-flight OAuth refresh + 1 retry on 401 (non-refreshable tokens fail cleanly with 401).
        if resp.status_code == 401 and ctx.signed.is_oauth:
            await resp.aclose()
            refreshed, sign_err = await self._sign_or_error(
                ctx.route, meter=ctx.meter, run_id=ctx.run_id, call_id=ctx.call_id, agent=ctx.agent, model=ctx.hold_model,
                use_sub=ctx.use_sub, agent_count=ctx.agent_count, max_oauth_agents=ctx.max_oauth_agents,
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

        status = resp.status_code
        resp_headers = {k: v for k, v in resp.headers.items() if k.lower() not in STRIP_RESP_HEADERS}
        if status == 429 or status >= 500:
            err_body = await _read_bounded(resp, ERROR_SNIPPET_BYTES)
            streak = self._bump_streak(ctx.run_id, ctx.agent)
            explicit = _explicit_retry_delay(resp.headers, err_body, now=self._clock())
            wait_s = explicit if explicit is not None else min(self.outage_base_s * (2 ** streak), 3600.0)
            await asyncio.shield(self._post_pause(ctx.meter, ctx.agent, "rate_limit" if status == 429 else "outage", wait_s, ctx.call_id))
            return Response(content=err_body, status_code=status, headers=resp_headers)

        if not 200 <= status < 300:
            err_body = await _read_bounded(resp, MAX_BODY_BYTES)
            await self._post_aborted(ctx.meter, call_id=ctx.call_id, agent=ctx.agent, model=ctx.hold_model, status=status, run_id=ctx.run_id, ms=int((self._monotonic() - t0) * 1000), use_sub=ctx.use_sub)
            return Response(content=err_body, status_code=status, headers=resp_headers)

        extractor = UsageExtractor(ctx.route.protocol, resp.headers.get("content-type", ""), record=(self.record_llm_dir is not None))

        async def _stream_body():
            eof_reached = settled = False
            try:
                async for chunk in resp.aiter_bytes():
                    extractor.feed(chunk)
                    yield chunk
                eof_reached = True
            except httpx.HTTPError:
                pass
            finally:
                if not settled:
                    settled = True
                    with contextlib.suppress(Exception):
                        await resp.aclose()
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
        try: yield
        finally: await proxy.aclose()

    return Starlette(
        routes=[
            StarletteRoute("/healthz", lambda _req: JSONResponse({"ok": True}), methods=["GET"]),
            StarletteRoute("/{path:path}", proxy.handle, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]),
        ],
        lifespan=lifespan,
    )

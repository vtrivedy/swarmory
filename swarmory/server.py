"""Unified async Starlette/Uvicorn server shell wrapping pure sync Runtime."""
import asyncio
from contextlib import asynccontextmanager
import hmac, inspect, json, logging, time
from typing import Any, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from swarmory.core import KeyMismatch, OverBudget, Refusal, Runtime
from swarmory.traces import TraceStore
from swarmory.viewer.server import ViewerState, viewer_routes

MAX_WAIT_S, MAX_TRACE_BYTES = 30.0, 2 * 1024 * 1024
logger = logging.getLogger(__name__)


class WakeupHub:
    """Per-topic and per-agent asyncio.Event wakeup hub bridged from sync Runtime commits."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._topics: dict[str, asyncio.Event] = {}
        self._agents: dict[str, asyncio.Event] = {}

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def capture(self, topics: tuple[str, ...], agent: str) -> list[asyncio.Event]:
        return [*(self._topics.setdefault(t, asyncio.Event()) for t in topics), self._agents.setdefault(agent, asyncio.Event())]

    def _fire(self, topics: set[str], agents: set[str]) -> None:
        if "all" in topics:
            for d in (self._topics, self._agents):
                for ev in d.values():
                    ev.set()
                d.clear()
            return
        for d, keys in ((self._topics, topics), (self._agents, agents)):
            for k in keys:
                if (ev := d.pop(k, None)) is not None:
                    ev.set()

    def notify(self, topics: set[str], agents: set[str]) -> None:
        if (not topics and not agents) or self._loop is None or self._loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._fire(topics, agents)
        else:
            self._loop.call_soon_threadsafe(self._fire, set(topics), set(agents))

    def wake_all(self) -> None:
        self.notify(set(self._topics) | {"all"}, set(self._agents))


def _bearer(r: Request) -> str:
    a = r.headers.get("authorization") or ""
    return a[7:].strip() if a.lower().startswith("bearer ") else ""


def _err(st: int, k: str, d: str) -> JSONResponse:
    return JSONResponse({"error": k, "detail": d}, status_code=st)


class ServerRuntime:
    """Async shell context passed to ServiceExtension hooks and route handlers."""

    def __init__(self, runtime: Runtime, *, op_callback: Callable[[Any], Any] | None = None):
        self.rt = runtime
        self.folder, self.config, self.proxy_auth = runtime.folder, runtime.config, runtime.proxy_auth
        self.hub, self.op_callback = WakeupHub(), op_callback
        self.traces_dir = self.folder / "traces"
        self.traces = TraceStore(self.traces_dir)
        self.viewer = ViewerState(runtime=runtime, traces=self.traces)
        self._services: list[Any] = []
        self._stop_done = False
        self._prev_on_commit = runtime._on_commit
        runtime._on_commit = self._on_commit

    def _on_commit(self, events: list, wake_topics: set[str], wake_agents: set[str]) -> None:
        if self._prev_on_commit:
            self._prev_on_commit(events, wake_topics, wake_agents)
        self.hub.notify(wake_topics, wake_agents)

    def auth_agent(self, req: Request) -> dict[str, Any]:
        return self.rt.verify_agent_token(_bearer(req))

    def auth_proxy(self, req: Request) -> None:
        if not (tok := _bearer(req)) or not hmac.compare_digest(tok, self.rt.proxy_auth):
            raise Refusal("unauthorized", "invalid proxy auth", 403)

    def auth_op(self, req: Request) -> None:
        if not (tok := _bearer(req)) or not hmac.compare_digest(tok, self.rt.op_token):
            raise Refusal("unauthorized", "operator token required", 403)

    def auth_view(self, req: Request) -> dict[str, Any] | None:
        if not (tok := _bearer(req)):
            raise Refusal("unauthorized", "missing token", 403)
        return None if (hmac.compare_digest(tok, self.rt.view_token) or hmac.compare_digest(tok, self.rt.op_token)) else self.rt.verify_agent_token(tok)

    async def apply_op(self, body: dict[str, Any]) -> Any:
        ev = self.rt.op(body)
        if self.op_callback is not None:
            res = self.op_callback(ev)
            if inspect.isawaitable(res):
                await res
        return ev

    async def start_extensions(self) -> None:
        for service in (self.rt.workspace, *self.rt.exts.list):
            if fn := getattr(service, "on_start", None):
                await fn(self)
            self._services.append(service)

    async def stop_extensions(self, reason: str) -> None:
        self.hub.wake_all()
        await self.rt.flush_commits()
        while self._services:
            service = self._services.pop()
            if fn := getattr(service, "on_stop", None):
                try:
                    await fn(self, reason)
                except Exception as exc:
                    name = getattr(service, "name", type(service).__name__)
                    self.rt.service_errors.append(f"{name}.on_stop: {type(exc).__name__}")
                    logger.exception("%s on_stop failed", name)
                await self.rt.flush_commits()
        self._stop_done = True


def build_overview(rt: Runtime, view: Any) -> dict[str, Any]:
    sections: dict[str, Any] = {}
    formatted: dict[str, str] = {}
    if (ws := getattr(rt, "workspace", None)) is not None and getattr(ws, "mode", "none") == "git":
        if snap := ws.read_state({"compact": True}, view):
            sections["git"] = snap
            if line := ws.format_overview(snap, view):
                formatted["git"] = str(line)
    for ext in rt.exts.list:
        if (fn := getattr(ext, "read_state", None)) and (snap := fn({"compact": True}, view)):
            sections[ext.name] = snap
            if (fmt := getattr(ext, "format_overview", None)) and (line := fmt(snap, view)):
                formatted[ext.name] = str(line)
    return {
        "tick": view.tick,
        "last_seq": view.last_seq,
        "ended": rt.ended,
        "agents": list(view.agents),
        "teams": list(view.teams),
        "sections": sections,
        "formatted": formatted,
    }


def create_app(
    runtime: Runtime,
    *,
    op_callback: Callable[[Any], Any] | None = None,
    proxy: Any | None = None,
) -> Starlette:
    srt = ServerRuntime(runtime, op_callback=op_callback)

    async def _tick_loop() -> None:
        interval = max(0.05, float(runtime.tick_cfg.get("interval_seconds", 30)))
        while not runtime.ended:
            await asyncio.sleep(interval)
            if runtime.ended or runtime.log._closed:
                break
            try:
                runtime.step_tick()
            except Exception:
                logger.exception("timer step_tick failed")

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        loop = asyncio.get_running_loop()
        srt.hub.bind_loop(loop)
        runtime.bind_service_loop(loop, srt)
        ttask = None
        try:
            try:
                await srt.start_extensions()
            except BaseException:
                runtime.end("startup_failed")
                raise
            ttask = asyncio.create_task(_tick_loop())
            yield
        finally:
            if ttask is not None:
                ttask.cancel()
                await asyncio.gather(ttask, return_exceptions=True)
            if not runtime.ended:
                runtime.end("shutdown")
            try:
                await srt.stop_extensions(runtime.end_reason or "shutdown")
                if proxy is not None:
                    await proxy.aclose()
            except Exception as exc:
                runtime.service_errors.append(f"shutdown: {type(exc).__name__}")
                raise
            finally:
                runtime.bind_service_loop(None)
                runtime.finalize()
                srt.traces.close()

    async def handle_act(req: Request) -> Response:
        raw = await req.body()
        ev = runtime.act(srt.auth_agent(req)["name"], raw)
        return JSONResponse({**ev.to_dict(include_meta=False), "woke_count": runtime.woke_count(ev.seq)})

    def _agent_budget_limits(agent: str, tm: str) -> dict[str, dict[str, float]]:
        scopes = ("run", f"team/{tm}", f"agent/{agent}")
        return {s: {k: float(v) for k, v in sorted(lims.items())} for s in scopes if (lims := runtime.budgets.limits.get(s))}

    async def handle_deliver(req: Request) -> Response:
        info = srt.auth_agent(req)
        agent, tm = info["name"], info["team"]
        after, limit, wait = max(0, int(req.query_params.get("after", "0"))), min(500, max(1, int(req.query_params.get("limit", "50")))), min(MAX_WAIT_S, max(0.0, float(req.query_params.get("wait", "0"))))
        topics, deadline, was_budget_spent, was_wait = ("all", f"team:{tm}", f"agent:{agent}"), time.monotonic() + wait, False, False
        start_budget = _agent_budget_limits(agent, tm)
        while True:
            evs = srt.hub.capture(topics, agent)
            left = deadline - time.monotonic()
            srt.auth_agent(req)  # A session may have changed during the long poll.
            res = runtime.deliver(agent, after=after, limit=limit, wake_only=(wait > 0))
            cur_budget = _agent_budget_limits(agent, tm)
            budget_changed = cur_budget != start_budget
            if (res["events"] and (res.get("wake", True) or res.get("has_more"))) or res["status"] in ("ended", "paused", "removed") or ((was_budget_spent or was_wait) and res["status"] == "ok") or budget_changed or wait <= 0 or left <= 0:
                res["budget"] = cur_budget
                return JSONResponse(res)
            was_budget_spent = was_budget_spent or (res["status"] == "budget_spent")
            was_wait = was_wait or (res["status"] == "wait")
            tasks = [asyncio.create_task(e.wait()) for e in evs]
            try:
                await asyncio.wait(tasks, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def handle_traces_append(req: Request) -> Response:
        agent, raw = srt.auth_agent(req)["name"], await req.body()
        if len(raw) > MAX_TRACE_BYTES:
            return _err(413, "too_large", "trace chunk exceeds limit")
        turn, fname = req.query_params.get("turn"), req.query_params.get("file")
        return JSONResponse(srt.traces.append_jsonl(agent, raw, turn=int(turn) if turn else None, file=fname))

    async def handle_state_ext(req: Request) -> Response:
        ai = srt.auth_view(req)
        name = req.path_params["ext"]
        ext = runtime.exts.by_name.get(name)
        if ext is None and (ws := getattr(runtime, "workspace", None)) is not None:
            if name == "workspace" or (name == "git" and getattr(ws, "mode", "none") == "git"):
                ext = ws
        if ext is None:
            return _err(404, "not_found", f"unknown extension {name!r}")
        view = runtime.view(viewer_agent=ai["name"] if ai else None)
        if fn := getattr(ext, "async_read_state", None):
            return JSONResponse(await fn(dict(req.query_params), view))
        return JSONResponse(ext.read_state(dict(req.query_params), view) if hasattr(ext, "read_state") else {})

    async def handle_guide(req: Request) -> Response:
        from swarmory.guide import generate_guide
        ai = srt.auth_agent(req)
        v = runtime.view(viewer_agent=ai["name"])
        vis_agents = [runtime.agents[a] for a in v.agents if a in runtime.agents]
        text = generate_guide(
            ai, extensions=runtime.exts.list, workspace=runtime.workspace,
            actions=runtime.all_actions(), design=runtime.config, agents=vis_agents, view=v,
        )
        return Response(content=text, media_type="text/markdown; charset=utf-8")

    async def handle_schemas(req: Request) -> Response:
        srt.auth_view(req)
        return JSONResponse(runtime.action_schemas())

    async def handle_brief_md(req: Request) -> Response:
        srt.auth_view(req)
        text = srt.viewer.brief_text()
        if not text and not (srt.folder / "instruction.md").is_file():
            return _err(404, "not_found", "no instruction.md configured")
        return Response(content=text, media_type="text/markdown; charset=utf-8")

    async def handle_op(req: Request) -> Response:
        srt.auth_op(req)
        ev = await srt.apply_op(await req.json())
        return JSONResponse(ev.to_dict(include_meta=False))

    async def handle_status(req: Request) -> Response:
        ai = srt.auth_view(req)
        if ai is not None and len(runtime.teams) > 1:
            tm, view = ai["team"], runtime.view(viewer_agent=ai["name"])
            return JSONResponse({
                "run_id": runtime.config.get("run_id") or runtime.folder.name, "tick": runtime.tick, "ended": runtime.ended, "team": tm,
                "spent": {ax: runtime.budgets.spent_of(f"team/{tm}", ax) for ax in sorted(runtime.budgets.axes)},
                "agents": {a: {"team": tm, "state": view.agent_state(a), "turn": view.turn(a), "heartbeat": view.last_heartbeat(a)} for a in view.agents},
            })
        return JSONResponse(runtime.status())

    def _agent_post(fn: Callable[[str, dict], dict]):
        async def _h(req: Request) -> Response:
            raw = await req.body()
            return JSONResponse(fn(srt.auth_agent(req)["name"], json.loads(raw) if raw else {}))
        return _h

    def _proxy_call(fn: Callable[[dict], dict]):
        async def _h(req: Request) -> Response:
            srt.auth_proxy(req)
            raw = await req.body()
            return JSONResponse(fn(json.loads(raw) if raw else {}))
        return _h

    async def handle_state_overview(req: Request) -> Response:
        ai = srt.auth_view(req)
        return JSONResponse(build_overview(runtime, runtime.view(viewer_agent=ai["name"] if ai else None)))

    routes: list[Route] = [
        *viewer_routes(srt.viewer),
        Route("/healthz", lambda _r: JSONResponse({"ok": True, "run_id": runtime.config.get("run_id") or runtime.folder.name, "ended": runtime.ended, "stop_done": srt._stop_done}), methods=["GET"]),
        Route("/guide", handle_guide, methods=["GET"]),
        Route("/schemas", handle_schemas, methods=["GET"]),
        Route("/instruction.md", handle_brief_md, methods=["GET"]),
        Route("/act", handle_act, methods=["POST"]),
        Route("/deliver", handle_deliver, methods=["GET"]),
        Route("/heartbeat", _agent_post(runtime.heartbeat), methods=["POST"]),
        Route("/turn-end", _agent_post(runtime.turn_end), methods=["POST"]),
        Route("/traces/append", handle_traces_append, methods=["POST"]),
        Route("/state/overview", handle_state_overview, methods=["GET"]),
        Route("/state/{ext}", handle_state_ext, methods=["GET"]),
        Route("/op", handle_op, methods=["POST"]),
        Route("/status", handle_status, methods=["GET"]),
        Route("/internal/boot", _proxy_call(runtime.internal_boot), methods=["GET", "POST"]),
        Route("/internal/hold", _proxy_call(runtime.internal_hold), methods=["POST"]),
        Route("/internal/charge", _proxy_call(runtime.internal_charge), methods=["POST"]),
        Route("/internal/pause", _proxy_call(runtime.internal_pause), methods=["POST"]),
    ]
    if (ws := getattr(runtime, "workspace", None)) is not None and (fn := getattr(ws, "http_routes", None)):
        routes.extend(fn(srt) or ())
    for ext in runtime.exts.list:
        if fn := getattr(ext, "http_routes", None):
            routes.extend(fn(srt) or ())

    app = Starlette(
        routes=routes, lifespan=lifespan,
        exception_handlers={
            OverBudget: lambda _r, e: _err(e.status, e.kind, e.text),
            Refusal: lambda _r, e: _err(e.status, e.kind, e.text),
            KeyMismatch: lambda _r, e: _err(409, "key_mismatch", str(e)),
            PermissionError: lambda _r, e: _err(403, "forbidden", str(e)),
            ValueError: lambda _r, e: _err(400, "bad_schema", str(e)),
        },
    )
    app.state.server_runtime = srt
    if proxy is not None:
        from swarmory.proxy.server import mount_proxy
        mount_proxy(app, proxy)
    return app

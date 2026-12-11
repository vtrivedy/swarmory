"""Unified async Starlette/Uvicorn server shell wrapping pure sync Runtime."""
import asyncio
from contextlib import asynccontextmanager
import hashlib, hmac, inspect, json, logging, shutil, sqlite3, subprocess, time
from pathlib import Path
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


def _git_refs_hash(store_git: Path) -> str | None:
    try:
        proc = subprocess.run(["git", "--git-dir", str(store_git), "for-each-ref"], capture_output=True, timeout=10.0)
        if proc.returncode == 0:
            return hashlib.sha256(proc.stdout).hexdigest()
    except Exception:
        pass
    return None


class ServerRuntime:
    """Async shell context passed to ServiceExtension hooks and route handlers."""

    def __init__(self, runtime: Runtime, *, backup_dir: Path | None = None, backup_interval: float = 45.0,
                 op_callback: Callable[[Any], Any] | None = None, on_backup: Callable[[Path], Any] | None = None):
        self.rt = self.runtime = runtime
        self.folder, self.config, self.proxy_auth = runtime.folder, runtime.config, runtime.proxy_auth
        self.hub, self.backup_dir, self.backup_interval = WakeupHub(), (Path(backup_dir) if backup_dir else None), float(backup_interval)
        self.op_callback, self.on_backup = op_callback, on_backup
        self.traces_dir = self.folder / "traces"
        self.traces = TraceStore(self.traces_dir)
        self.viewer = ViewerState(runtime=runtime, traces=self.traces)
        self._stopped_exts, self._stop_done, self._stop_tasks = False, False, []
        self._last_git_refs_hash: str | None = None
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

    def backup_now(self) -> Path | None:
        if not self.backup_dir:
            return None
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        dest = self.rt.backup_to(self.backup_dir / "events.sqlite")
        for fn in ("config.json", "instruction.md"):
            if (src := self.folder / fn).is_file():
                shutil.copy2(src, self.backup_dir / fn)
        if not (self.backup_dir / "config.json").is_file():
            (self.backup_dir / "config.json").write_text(json.dumps(self.config, indent=2), encoding="utf-8")
        if self.traces_dir.is_dir():
            dst_tr = self.backup_dir / "traces"
            dst_tr.mkdir(parents=True, exist_ok=True)
            for f in self.traces_dir.iterdir():
                if f.is_file() and f.name == "traces.sqlite":
                    tmp = dst_tr / "traces.sqlite.tmp"
                    with sqlite3.connect(str(f)) as sc, sqlite3.connect(str(tmp)) as dc:
                        sc.backup(dc)
                    tmp.replace(dst_tr / "traces.sqlite")
                elif f.is_file() and not f.name.endswith(("-wal", "-shm", ".tmp")):
                    shutil.copy2(f, dst_tr / f.name)
        if (store_git := self.folder / "store.git").is_dir():
            dst_git, tmp_git = self.backup_dir / "store.git", self.backup_dir / "store.git.tmp"
            refs_hash = _git_refs_hash(store_git)
            if refs_hash is None or refs_hash != self._last_git_refs_hash or not dst_git.is_dir():
                def _safe_copy2(src: str, dst: str) -> str:
                    try:
                        return shutil.copy2(src, dst)
                    except FileNotFoundError:
                        return dst

                shutil.rmtree(tmp_git, ignore_errors=True)
                try:
                    shutil.copytree(store_git, tmp_git, copy_function=_safe_copy2, ignore_dangling_symlinks=True)
                    shutil.rmtree(dst_git, ignore_errors=True)
                    tmp_git.replace(dst_git)
                    if refs_hash is not None:
                        self._last_git_refs_hash = refs_hash
                except (FileNotFoundError, shutil.Error) as exc:
                    logger.warning("transient store.git backup error: %s", exc)
                    shutil.rmtree(tmp_git, ignore_errors=True)
        if self.on_backup:
            self.on_backup(self.backup_dir)
        return dest

    async def apply_op(self, body: dict[str, Any]) -> Any:
        ev = self.rt.op(body)
        if self.op_callback is not None:
            res = self.op_callback(ev)
            if inspect.isawaitable(res):
                await res
        if body.get("action") == "stop":
            self._stop_tasks.append(asyncio.create_task(self.stop_extensions(str(body.get("reason", "operator")))))
        return ev

    async def stop_extensions(self, reason: str) -> None:
        if self._stopped_exts:
            return
        self._stopped_exts = True
        self.hub.wake_all()
        try:
            for ext in reversed(self.rt.exts.list):
                if fn := getattr(ext, "on_stop", None):
                    try:
                        await fn(self, reason)
                    except Exception:
                        logger.exception("extension %s on_stop failed", getattr(ext, "name", ext))
            if self.backup_dir and not self.rt.log._closed:
                try:
                    await asyncio.to_thread(self.backup_now)
                except Exception:
                    logger.exception("final backup_now failed")
        finally:
            self._stop_done = True


def build_overview(rt: Runtime, view: Any) -> dict[str, Any]:
    sections = {ext.name: snap for ext in rt.exts.list if (fn := getattr(ext, "read_state", None)) and (snap := fn({"compact": True}, view))}
    return {"tick": view.tick, "last_seq": view.last_seq, "ended": rt.ended, "agents": list(view.agents), "teams": list(view.teams), "sections": sections}


def create_app(runtime: Runtime, *, backup_dir: Path | None = None, backup_interval: float = 45.0,
               op_callback: Callable[[Any], Any] | None = None, on_backup: Callable[[Path], Any] | None = None) -> Starlette:
    srt = ServerRuntime(runtime, backup_dir=backup_dir, backup_interval=backup_interval, op_callback=op_callback, on_backup=on_backup)

    async def _backup_loop() -> None:
        while not runtime.ended:
            await asyncio.sleep(srt.backup_interval)
            if srt.backup_dir and not runtime.log._closed:
                try:
                    await asyncio.to_thread(srt.backup_now)
                except Exception:
                    logger.exception("periodic backup_now failed")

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
        srt.hub.bind_loop(asyncio.get_running_loop())
        for ext in runtime.exts.list:
            if fn := getattr(ext, "on_start", None):
                await fn(srt)
        btask = asyncio.create_task(_backup_loop()) if srt.backup_dir else None
        ttask = asyncio.create_task(_tick_loop()) if runtime.tick_driver == "timer" else None
        try:
            yield
        finally:
            for task in (ttask, btask):
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if srt._stop_tasks:
                await asyncio.gather(*srt._stop_tasks, return_exceptions=True)
            await srt.stop_extensions("shutdown")
            srt.traces.close()

    async def handle_act(req: Request) -> Response:
        ev = runtime.act(srt.auth_agent(req)["name"], await req.body())
        return JSONResponse({**ev.to_dict(include_meta=False), "woke_count": runtime.woke_count(ev.seq)})

    def _agent_budget_limits(agent: str, tm: str) -> dict[str, dict[str, float]]:
        scopes = ("run", f"team/{tm}", f"agent/{agent}")
        return {s: {k: float(v) for k, v in sorted(lims.items())} for s in scopes if (lims := runtime.budgets.limits.get(s))}

    async def handle_deliver(req: Request) -> Response:
        info = srt.auth_agent(req)
        agent, tm = info["name"], info["team"]
        after, limit, wait = max(0, int(req.query_params.get("after", "0"))), min(500, max(1, int(req.query_params.get("limit", "50")))), min(MAX_WAIT_S, max(0.0, float(req.query_params.get("wait", "0"))))
        topics, deadline, was_budget_spent, was_wait = ((f"team:{tm}", f"agent:{agent}") if runtime.isolated else ("all", f"team:{tm}", f"agent:{agent}")), time.monotonic() + wait, False, False
        start_budget = _agent_budget_limits(agent, tm)
        while True:
            evs = srt.hub.capture(topics, agent)
            left = deadline - time.monotonic()
            res = runtime.deliver(agent, after=after, limit=limit, wake_only=(wait > 0))
            cur_budget = _agent_budget_limits(agent, tm)
            budget_changed = cur_budget != start_budget
            if (res["events"] and (res.get("wake", True) or res.get("has_more"))) or res["status"] in ("ended", "paused", "removed") or ((was_budget_spent or was_wait) and res["status"] == "ok") or budget_changed or wait <= 0 or left <= 0:
                res["budget"] = cur_budget
                if res.get("status") == "ok" and (res.get("wake", True) or after == 0):
                    ctx_parts: list[str] = []
                    v_ctx: Any = None
                    for ext in runtime.exts.list:
                        async_fn = getattr(ext, "async_inbox_context", None)
                        sync_fn = getattr(ext, "inbox_context", None)
                        if not callable(async_fn) and not callable(sync_fn):
                            continue
                        if v_ctx is None:
                            v_ctx = runtime.view(viewer_agent=agent)
                        try:
                            if callable(async_fn):
                                chunk = await async_fn(agent, v_ctx)
                            else:
                                def _run_sync(f=sync_fn, a=agent, v=v_ctx):
                                    with runtime.lock:
                                        return f(a, v)
                                chunk = await asyncio.to_thread(_run_sync)
                            if chunk and str(chunk).strip():
                                ctx_parts.append(str(chunk).strip())
                        except Exception:
                            logger.exception("extension %s inbox_context failed", getattr(ext, "name", ext))
                    if ctx_parts:
                        res["context"] = "\n\n".join(ctx_parts)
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
        if (ext := runtime.exts.by_name.get(name := req.path_params["ext"])) is None:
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
        text = generate_guide(ai, extensions=runtime.exts.list, actions=runtime.exts.actions, design=runtime.config, agents=vis_agents, view=v)
        return Response(content=text, media_type="text/markdown; charset=utf-8")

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
        if ai is not None and runtime.isolated:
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
    return app

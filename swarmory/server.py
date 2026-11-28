"""Unified async Starlette/Uvicorn server shell wrapping pure sync Runtime."""
import asyncio
from contextlib import asynccontextmanager
import hmac
import json
from pathlib import Path
import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from swarmory.core import KeyMismatch, OverBudget, Refusal, Runtime
from swarmory.traces import TraceStore
from swarmory.viewer.server import VIEW_HTML_PATH, ViewerState

MAX_WAIT_S = 30.0
MAX_TRACE_BYTES = 2 * 1024 * 1024


class WakeupHub:
    """Per-topic and per-seat asyncio.Event wakeup hub bridged from sync Runtime commits."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._topics: dict[str, asyncio.Event] = {}
        self._seats: dict[str, asyncio.Event] = {}

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def capture(self, topics: tuple[str, ...], seat: str) -> list[asyncio.Event]:
        evs = [self._topics.setdefault(t, asyncio.Event()) for t in topics]
        evs.append(self._seats.setdefault(seat, asyncio.Event()))
        return evs

    def _fire(self, topics: set[str], seats: set[str]) -> None:
        for t in topics:
            if (ev := self._topics.pop(t, None)) is not None:
                ev.set()
        for s in seats:
            if (ev := self._seats.pop(s, None)) is not None:
                ev.set()

    def notify(self, topics: set[str], seats: set[str]) -> None:
        if not topics and not seats:
            return
        if self._loop is None or self._loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._fire(topics, seats)
        else:
            self._loop.call_soon_threadsafe(self._fire, set(topics), set(seats))

    def wake_all(self) -> None:
        self.notify(set(self._topics) | {"all"}, set(self._seats))


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


def _err(status: int, kind: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": kind, "detail": detail}, status_code=status)


class ServerRuntime:
    """Async shell context passed to ServiceExtension hooks and route handlers."""

    def __init__(self, runtime: Runtime, *, backup_dir: Path | None = None, backup_interval: float = 45.0):
        self.rt = runtime
        self.runtime = runtime
        self.folder = runtime.folder
        self.config = runtime.config
        self.gw_auth = runtime.gw_auth
        self.hub = WakeupHub()
        self.backup_dir = Path(backup_dir) if backup_dir else None
        self.backup_interval = float(backup_interval)
        self.traces_dir = self.folder / "traces"
        self.traces = TraceStore(self.traces_dir)
        self.viewer = ViewerState(runtime=runtime, traces=self.traces)
        self._prev_on_commit = runtime._on_commit
        runtime._on_commit = self._on_commit

    def _on_commit(self, events: list, wake_topics: set[str], wake_seats: set[str]) -> None:
        if self._prev_on_commit:
            self._prev_on_commit(events, wake_topics, wake_seats)
        self.hub.notify(wake_topics, wake_seats)

    def notify_wake(self, topics: set[str] | None = None, seats: set[str] | None = None) -> None:
        self.hub.notify(topics or set(), seats or set())

    def auth_seat(self, request: Request) -> dict[str, Any]:
        return self.rt.verify_seat_token(_bearer(request))

    def auth_gw(self, request: Request) -> None:
        tok = _bearer(request)
        if not tok or not hmac.compare_digest(tok, self.rt.gw_auth):
            raise Refusal("unauthorized", "invalid gateway auth", 403)

    def auth_op(self, request: Request) -> None:
        tok = _bearer(request)
        if not tok or not hmac.compare_digest(tok, self.rt.op_token):
            raise Refusal("unauthorized", "operator token required", 403)

    def auth_view(self, request: Request) -> dict[str, Any] | None:
        tok = _bearer(request)
        if not tok:
            raise Refusal("unauthorized", "missing token", 403)
        if hmac.compare_digest(tok, self.rt.view_token) or hmac.compare_digest(tok, self.rt.op_token):
            return None
        return self.rt.verify_seat_token(tok)

    def auth_ro_api(self, request: Request) -> None:
        tok = _bearer(request)
        if not tok or not (hmac.compare_digest(tok, self.rt.view_token) or hmac.compare_digest(tok, self.rt.op_token)):
            raise Refusal("unauthorized", "viewer token required", 403)

    def backup_now(self) -> Path | None:
        if not self.backup_dir:
            return None
        import shutil
        import sqlite3

        self.backup_dir.mkdir(parents=True, exist_ok=True)
        dest = self.rt.backup_to(self.backup_dir / "events.sqlite")
        # Persist config.json, traces (SQLite + JSONL), and store.git if present
        cfg_src = self.folder / "config.json"
        if cfg_src.is_file():
            shutil.copy2(cfg_src, self.backup_dir / "config.json")
        else:
            (self.backup_dir / "config.json").write_text(json.dumps(self.config, indent=2), encoding="utf-8")
        tr_db = self.folder / "traces.sqlite"
        if tr_db.is_file():
            tr_dst = self.backup_dir / "traces.sqlite"
            tr_tmp = self.backup_dir / "traces.sqlite.tmp"
            with sqlite3.connect(str(tr_db)) as src_c, sqlite3.connect(str(tr_tmp)) as dst_c:
                src_c.backup(dst_c)
            tr_tmp.replace(tr_dst)
        if self.traces_dir.is_dir():
            dst_tr = self.backup_dir / "traces"
            dst_tr.mkdir(parents=True, exist_ok=True)
            for f in self.traces_dir.iterdir():
                if f.is_file():
                    shutil.copy2(f, dst_tr / f.name)
        store_git = self.folder / "store.git"
        if store_git.is_dir():
            dst_git = self.backup_dir / "store.git"
            tmp_git = self.backup_dir / "store.git.tmp"
            if tmp_git.exists():
                shutil.rmtree(tmp_git, ignore_errors=True)
            shutil.copytree(store_git, tmp_git)
            if dst_git.exists():
                shutil.rmtree(dst_git, ignore_errors=True)
            tmp_git.replace(dst_git)
        return dest


def build_brief(rt: Runtime, view: Any) -> dict[str, Any]:
    """Generic 25-LOC fold over every loaded extension's compact snapshot."""
    sections: dict[str, Any] = {}
    for ext in rt.exts.list:
        if fn := getattr(ext, "snapshot", None):
            snap = fn({"compact": True}, view)
            if snap:
                sections[ext.name] = snap
    return {
        "tick": view.tick,
        "last_seq": view.last_seq,
        "ended": rt.ended,
        "seats": list(view.seats),
        "groups": list(view.groups),
        "sections": sections,
    }


def create_app(runtime: Runtime, *, backup_dir: Path | None = None, backup_interval: float = 45.0) -> Starlette:
    srt = ServerRuntime(runtime, backup_dir=backup_dir, backup_interval=backup_interval)

    async def _backup_loop() -> None:
        while not runtime.ended:
            await asyncio.sleep(srt.backup_interval)
            if srt.backup_dir and not runtime.log._closed:
                await asyncio.to_thread(srt.backup_now)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        srt.hub.bind_loop(asyncio.get_running_loop())
        for ext in runtime.exts.list:
            if fn := getattr(ext, "on_start", None):
                await fn(srt)
        backup_task = asyncio.create_task(_backup_loop()) if srt.backup_dir else None
        try:
            yield
        finally:
            if backup_task:
                backup_task.cancel()
                try:
                    await backup_task
                except asyncio.CancelledError:
                    pass
            srt.hub.wake_all()
            for ext in reversed(runtime.exts.list):
                if fn := getattr(ext, "on_stop", None):
                    await fn(srt, "shutdown")
            if srt.backup_dir and not runtime.log._closed:
                await asyncio.to_thread(srt.backup_now)
            srt.traces.close()

    async def handle_act(request: Request) -> Response:
        seat = srt.auth_seat(request)["name"]
        raw = await request.body()
        ev = runtime.act(seat, raw)
        return JSONResponse({**ev.to_dict(include_meta=False), "woke_count": runtime.woke_count(ev.seq)})

    async def handle_deliver(request: Request) -> Response:
        info = srt.auth_seat(request)
        seat, grp = info["name"], info["group"]
        after = max(0, int(request.query_params.get("after", "0")))
        limit = min(500, max(1, int(request.query_params.get("limit", "50"))))
        wait = min(MAX_WAIT_S, max(0.0, float(request.query_params.get("wait", "0"))))
        topics = (f"group:{grp}", f"seat:{seat}") if runtime.embargoed else ("all", f"group:{grp}", f"seat:{seat}")
        deadline = time.monotonic() + wait
        while True:
            evs = srt.hub.capture(topics, seat)
            res = runtime.deliver(seat, after=after, limit=limit)
            if res["events"] or res["status"] in ("ended", "paused", "removed") or wait <= 0:
                return JSONResponse(res)
            left = deadline - time.monotonic()
            if left <= 0:
                return JSONResponse(res)
            tasks = [asyncio.create_task(e.wait()) for e in evs]
            try:
                await asyncio.wait(tasks, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def handle_heartbeat(request: Request) -> Response:
        seat = srt.auth_seat(request)["name"]
        raw = await request.body()
        body = json.loads(raw) if raw else {}
        return JSONResponse(runtime.heartbeat(seat, body))

    async def handle_turn_end(request: Request) -> Response:
        seat = srt.auth_seat(request)["name"]
        raw = await request.body()
        body = json.loads(raw) if raw else {}
        return JSONResponse(runtime.turn_end(seat, body))

    async def handle_traces_append(request: Request) -> Response:
        seat = srt.auth_seat(request)["name"]
        raw = await request.body()
        if len(raw) > MAX_TRACE_BYTES:
            return _err(413, "too_large", "trace chunk exceeds limit")
        ct = (request.headers.get("content-type") or "").lower()
        turn = request.query_params.get("turn")
        fname = request.query_params.get("file")
        if "application/json" in ct and raw.startswith(b"{"):
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict) and ("chunk" in obj or "lines" in obj):
                    chunk = obj["chunk"] if "chunk" in obj else "\n".join(json.dumps(x) if isinstance(x, dict) else str(x) for x in obj["lines"])
                    return JSONResponse(srt.traces.append_jsonl(seat, chunk, turn=obj.get("turn"), file=obj.get("file")))
            except ValueError:
                pass
        return JSONResponse(srt.traces.append_jsonl(seat, raw, turn=int(turn) if turn else None, file=fname))

    async def handle_view_brief(request: Request) -> Response:
        seat_info = srt.auth_view(request)
        view = runtime.view(viewer_seat=seat_info["name"] if seat_info else None)
        return JSONResponse(build_brief(runtime, view))

    async def handle_view_ext(request: Request) -> Response:
        seat_info = srt.auth_view(request)
        name = request.path_params["ext"]
        ext = runtime.exts.by_name.get(name)
        if ext is None:
            return _err(404, "not_found", f"unknown extension {name!r}")
        view = runtime.view(viewer_seat=seat_info["name"] if seat_info else None)
        snap = ext.snapshot(dict(request.query_params), view) if hasattr(ext, "snapshot") else {}
        return JSONResponse(snap)

    async def handle_guide(request: Request) -> Response:
        seat_info = srt.auth_seat(request)
        seat_name = seat_info["name"]
        guide_file = srt.folder / "guides" / f"{seat_name}.md"
        if guide_file.is_file():
            text = guide_file.read_text(encoding="utf-8")
        else:
            from swarmory.guide import generate_guide

            text = generate_guide(
                seat_info,
                extensions=runtime.exts.list,
                verbs=runtime.exts.verbs,
                mission=runtime.config.get("mission"),
                design=runtime.config,
            )
        return Response(content=text, media_type="text/markdown; charset=utf-8")

    async def handle_healthz(_request: Request) -> Response:
        return JSONResponse({"ok": True, "run_id": runtime.config.get("run_id") or runtime.folder.name, "ended": runtime.ended})

    async def handle_op(request: Request) -> Response:
        srt.auth_op(request)
        body = await request.json()
        ev = runtime.op(body)
        if body.get("verb") == "stop" and srt.backup_dir and not runtime.log._closed:
            await asyncio.to_thread(srt.backup_now)
        return JSONResponse(ev.to_dict(include_meta=False))

    async def handle_status(request: Request) -> Response:
        seat_info = srt.auth_view(request)
        if seat_info is not None and runtime.embargoed:
            grp = seat_info["group"]
            view = runtime.view(viewer_seat=seat_info["name"])
            return JSONResponse({
                "run_id": runtime.config.get("run_id") or runtime.folder.name,
                "tick": runtime.tick,
                "ended": runtime.ended,
                "group": grp,
                "spent": {ax: runtime.budgets.spent_of(f"group/{grp}", ax) for ax in sorted(runtime.budgets.axes)},
                "seats": {
                    s: {
                        "group": grp,
                        "state": view.seat_state(s),
                        "turn": view.turn(s),
                        "heartbeat": view.last_heartbeat(s),
                    }
                    for s in view.seats
                },
            })
        return JSONResponse(runtime.status())

    async def handle_index(_request: Request) -> Response:
        return HTMLResponse(VIEW_HTML_PATH.read_text(encoding="utf-8"))

    async def handle_api_summary(request: Request) -> Response:
        srt.auth_ro_api(request)
        return JSONResponse(srt.viewer.summary())

    async def handle_api_traces(request: Request) -> Response:
        srt.auth_ro_api(request)
        qp = request.query_params
        return JSONResponse(
            srt.traces.search(
                q=qp.get("q") or None,
                seat=qp.get("seat") or None,
                kind=qp.get("kind") or None,
                after=max(0, int(qp.get("after", "0"))),
                limit=min(500, max(1, int(qp.get("limit", "50")))),
            )
        )

    async def handle_api_status(request: Request) -> Response:
        srt.auth_ro_api(request)
        return JSONResponse(runtime.status())

    async def handle_api_events(request: Request) -> Response:
        srt.auth_ro_api(request)
        after = max(0, int(request.query_params.get("after", "0")))
        limit = min(500, max(1, int(request.query_params.get("limit", "100"))))
        evs = runtime.log.iter_events(after=after, limit=limit)
        return JSONResponse({"events": [e.to_dict(include_meta=True) for e in evs], "last_seq": runtime.log.last_seq()})

    async def handle_api_view_brief(request: Request) -> Response:
        srt.auth_ro_api(request)
        return JSONResponse(build_brief(runtime, runtime.view()))

    async def handle_api_view_ext(request: Request) -> Response:
        srt.auth_ro_api(request)
        name = request.path_params["ext"]
        ext = runtime.exts.by_name.get(name)
        if ext is None:
            return _err(404, "not_found", f"unknown extension {name!r}")
        return JSONResponse(ext.snapshot(dict(request.query_params), runtime.view()) if hasattr(ext, "snapshot") else {})

    async def handle_api_write_forbidden(request: Request) -> Response:
        srt.auth_ro_api(request)
        return _err(403, "read_only", "viewer API is read-only")

    async def handle_internal_boot(request: Request) -> Response:
        srt.auth_gw(request)
        raw = await request.body()
        body = json.loads(raw) if raw else {}
        return JSONResponse(runtime.internal_boot(body))

    async def handle_internal_hold(request: Request) -> Response:
        srt.auth_gw(request)
        return JSONResponse(runtime.internal_hold(await request.json()))

    async def handle_internal_charge(request: Request) -> Response:
        srt.auth_gw(request)
        return JSONResponse(runtime.internal_charge(await request.json()))

    async def handle_internal_pause(request: Request) -> Response:
        srt.auth_gw(request)
        return JSONResponse(runtime.internal_pause(await request.json()))

    routes: list[Route] = [
        Route("/", handle_index, methods=["GET"]),
        Route("/healthz", handle_healthz, methods=["GET"]),
        Route("/guide", handle_guide, methods=["GET"]),
        Route("/act", handle_act, methods=["POST"]),
        Route("/deliver", handle_deliver, methods=["GET"]),
        Route("/heartbeat", handle_heartbeat, methods=["POST"]),
        Route("/turn-end", handle_turn_end, methods=["POST"]),
        Route("/traces/append", handle_traces_append, methods=["POST"]),
        Route("/view/brief", handle_view_brief, methods=["GET"]),
        Route("/view/{ext}", handle_view_ext, methods=["GET"]),
        Route("/op", handle_op, methods=["POST"]),
        Route("/status", handle_status, methods=["GET"]),
        Route("/api/summary", handle_api_summary, methods=["GET"]),
        Route("/api/traces", handle_api_traces, methods=["GET"]),
        Route("/api/status", handle_api_status, methods=["GET"]),
        Route("/api/events", handle_api_events, methods=["GET"]),
        Route("/api/view/brief", handle_api_view_brief, methods=["GET"]),
        Route("/api/view/{ext}", handle_api_view_ext, methods=["GET"]),
        Route("/api/{path:path}", handle_api_write_forbidden, methods=["POST", "PUT", "PATCH", "DELETE"]),
        Route("/internal/boot", handle_internal_boot, methods=["GET", "POST"]),
        Route("/internal/hold", handle_internal_hold, methods=["POST"]),
        Route("/internal/charge", handle_internal_charge, methods=["POST"]),
        Route("/internal/pause", handle_internal_pause, methods=["POST"]),
    ]
    for ext in runtime.exts.list:
        if fn := getattr(ext, "routes", None):
            routes.extend(fn(srt) or ())

    async def on_refusal(_req: Request, exc: Refusal) -> Response:
        return _err(exc.status, exc.kind, exc.text)

    async def on_key_mismatch(_req: Request, exc: KeyMismatch) -> Response:
        return _err(409, "key_mismatch", str(exc))

    async def on_perm(_req: Request, exc: PermissionError) -> Response:
        return _err(403, "forbidden", str(exc))

    async def on_bad_value(_req: Request, exc: ValueError) -> Response:
        return _err(400, "bad_schema", str(exc))

    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        exception_handlers={
            OverBudget: on_refusal,
            Refusal: on_refusal,
            KeyMismatch: on_key_mismatch,
            PermissionError: on_perm,
            ValueError: on_bad_value,
        },
    )
    app.state.server_runtime = srt
    return app

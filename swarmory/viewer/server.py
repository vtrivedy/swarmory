"""Lean read-only Viewer server: 2-5s cached snapshot, paginated /api/events, FTS5 /api/traces, RO ViewToken."""
import hmac
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from swarmory.traces import TraceStore

VIEW_HTML_PATH = Path(__file__).with_name("view.html")


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.query_params.get("token", "").strip()


class ViewerState:
    """Shared 2-5s TTL cached summary over either a live Runtime or an exported run folder."""

    def __init__(
        self,
        *,
        runtime: Any | None = None,
        run_dir: Path | None = None,
        traces: TraceStore | None = None,
        view_token: str | None = None,
        op_token: str | None = None,
        cache_ttl: float = 2.5,
    ):
        self.runtime = runtime
        self.run_dir = Path(run_dir) if run_dir else (runtime.folder if runtime is not None else None)
        if self.run_dir is None:
            raise ValueError("ViewerState requires runtime or run_dir")
        self.view_token = view_token if view_token is not None else (runtime.view_token if runtime else "")
        self.op_token = op_token if op_token is not None else (runtime.op_token if runtime else "")
        self.cache_ttl = float(cache_ttl)
        self._owns_traces = traces is None
        self.traces = traces or TraceStore(self.run_dir / "traces")
        self._cache_at = 0.0
        self._cache_val: dict[str, Any] | None = None

    def check_auth(self, request: Request) -> None:
        if not self.view_token and not self.op_token:
            return
        tok = _bearer(request)
        ok_v = bool(self.view_token) and hmac.compare_digest(tok, self.view_token)
        ok_o = bool(self.op_token) and hmac.compare_digest(tok, self.op_token)
        if not (ok_v or ok_o):
            raise PermissionError("valid viewer token required")

    def summary(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._cache_val is not None and (now - self._cache_at) < self.cache_ttl:
            return self._cache_val
        data = self._build_live_summary() if self.runtime is not None else self._build_offline_summary()
        self._cache_val = data
        self._cache_at = now
        return data

    def _build_live_summary(self) -> dict[str, Any]:
        rt = self.runtime
        st = rt.status()
        view = rt.view()
        sections: dict[str, Any] = {}
        for ext in rt.exts.list:
            if fn := getattr(ext, "snapshot", None):
                snap = fn({}, view)
                if snap:
                    sections[ext.name] = snap
        now_wall = time.time()
        seats_out = []
        for name, info in sorted(rt.seats.items()):
            hb = rt.heartbeats.get(name)
            pw = rt.budgets.paused_wait(name)
            state = rt.seat_states.get(name, "waiting")
            if pw > 0 and state != "removed":
                state = "paused"
            seats_out.append({
                "name": name,
                "group": info.get("group", "all"),
                "model": info.get("model", ""),
                "harness": info.get("harness", ""),
                "state": state,
                "turn": rt.turns.get(name, 0),
                "usd": rt.budgets.spent_of(f"seat/{name}", "usd"),
                "tokens": int(rt.budgets.spent_of(f"seat/{name}", "tokens")),
                "heartbeat_age_s": round(now_wall - hb, 1) if hb else None,
                "paused_wait_s": round(pw, 1) if pw > 0 else 0.0,
            })
        git_snap = sections.get("git_repo") or {}
        g_snaps = list((git_snap.get("groups") or {}).values()) if "groups" in git_snap else ([git_snap] if git_snap else [])
        tips = {g["branch"]: g["tip"] for g in g_snaps if g.get("branch") and g.get("tip")}
        lands_total = sum(int(g.get("total_lands", 0)) for g in g_snaps)
        pushes_total = sum(int(g.get("total_pushes", 0)) for g in g_snaps)
        budget_usd = rt.budgets.limits.get("run", {}).get("usd")
        return {
            "mode": "live",
            "run_id": st["run_id"],
            "tick": st["tick"],
            "ended": st["ended"],
            "last_seq": st["last_seq"],
            "spent": st["spent"],
            "budget_usd": budget_usd,
            "main_pulse": {
                "tips": tips,
                "lands": lands_total,
                "pushes": pushes_total,
            },
            "seats": seats_out,
            "sections": sections,
        }

    def _build_offline_summary(self) -> dict[str, Any]:
        db = self.run_dir / "events.sqlite"
        seats: dict[str, dict[str, Any]] = {}
        spent = {"usd": 0.0, "tokens": 0}
        tick, ended, last_seq, run_id, budget_usd = 0, False, 0, self.run_dir.name, None
        channels_msgs: list[dict[str, Any]] = []
        issues: dict[str, dict[str, Any]] = {}
        lands, pushes, tips = 0, 0, {}
        if db.is_file():
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                for seq, ts, tk, by, kind, bjson in conn.execute(
                    "SELECT seq, ts, tick, by, kind, body_json FROM events ORDER BY seq ASC"
                ):
                    last_seq, tick = seq, max(tick, tk)
                    b = json.loads(bjson)
                    if kind == "sys.boot":
                        run_id = b.get("run_id") or run_id
                        for s in b.get("seats") or ():
                            seats[s["name"]] = {
                                "name": s["name"], "group": s.get("group", "all"), "model": s.get("model", ""),
                                "harness": s.get("harness", ""), "state": "waiting", "turn": 0, "usd": 0.0, "tokens": 0,
                                "heartbeat_age_s": None, "paused_wait_s": 0.0,
                            }
                    elif kind == "op.add":
                        s = b["seat"]
                        seats[s["name"]] = {
                            "name": s["name"], "group": s.get("group", "all"), "model": s.get("model", ""),
                            "harness": s.get("harness", ""), "state": "waiting", "turn": 0, "usd": 0.0, "tokens": 0,
                            "heartbeat_age_s": None, "paused_wait_s": 0.0,
                        }
                    elif kind == "op.remove" and b.get("seat") in seats:
                        seats[b["seat"]]["state"] = "removed"
                    elif kind == "sys.turn.end" and b.get("seat") in seats:
                        seats[b["seat"]]["turn"] = max(seats[b["seat"]]["turn"], int(b.get("turn", 0)))
                    elif kind == "sys.end":
                        ended = True
                    elif kind == "meter.charge" and not b.get("aborted"):
                        usd = float(b.get("usd") or 0.0)
                        toks = int(b.get("tokens") or 0)
                        spent["usd"] = round(spent["usd"] + usd, 6)
                        spent["tokens"] += toks
                        if (sn := b.get("seat")) in seats:
                            seats[sn]["usd"] = round(seats[sn]["usd"] + usd, 6)
                            seats[sn]["tokens"] += toks
                    elif kind == "git.push":
                        pushes += 1
                    elif kind == "git.landed":
                        lands += 1
                        if b.get("branch") and b.get("tip"):
                            tips[b["branch"]] = b["tip"]
                    elif kind == "a.channels.send":
                        channels_msgs.append({"seq": seq, "by": by, "channel": b.get("channel", "general"), "text": b.get("text", ""), "thread_id": b.get("thread_id")})
                    elif kind == "a.issues.open":
                        iid = b.get("id") or f"i-{seq}"
                        issues[iid] = {"id": iid, "title": b.get("title", ""), "status": "open", "assignee": None, "by": by}
                    elif kind == "a.issues.claim" and b.get("id") in issues:
                        issues[b["id"]]["status"], issues[b["id"]]["assignee"] = "claimed", by
                    elif kind == "a.issues.close" and b.get("id") in issues:
                        issues[b["id"]]["status"] = "closed"
            finally:
                conn.close()
        return {
            "mode": "offline",
            "run_id": run_id,
            "tick": tick,
            "ended": ended,
            "last_seq": last_seq,
            "spent": spent,
            "budget_usd": budget_usd,
            "main_pulse": {"tips": tips, "lands": lands, "pushes": pushes},
            "seats": [seats[k] for k in sorted(seats)],
            "sections": {
                "channels": {"recent": channels_msgs[-50:]},
                "issues": {"issues": list(issues.values())},
            },
        }

    def events_page(self, after: int = 0, limit: int = 100) -> dict[str, Any]:
        lim = min(500, max(1, int(limit)))
        if self.runtime is not None:
            evs = self.runtime.log.iter_events(after=after, limit=lim)
            return {"events": [e.to_dict(include_meta=True) for e in evs], "last_seq": self.runtime.log.last_seq()}
        db = self.run_dir / "events.sqlite"
        if not db.is_file():
            return {"events": [], "last_seq": 0}
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT seq,ts,tick,by,kind,key,on_seq,to_seat,group_name,body_json,meta_json "
                "FROM events WHERE seq>? ORDER BY seq ASC LIMIT ?",
                (int(after), lim),
            ).fetchall()
            last_seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
            evs = [
                {
                    "seq": r[0], "ts": r[1], "tick": r[2], "by": r[3], "kind": r[4], "key": r[5],
                    "on": r[6], "to": r[7], "group": r[8], "body": json.loads(r[9]),
                    **({"meta": m} if (m := json.loads(r[10])) else {}),
                }
                for r in rows
            ]
            return {"events": evs, "last_seq": last_seq}
        finally:
            conn.close()

    def close(self) -> None:
        if self._owns_traces:
            self.traces.close()


def viewer_routes(state: ViewerState) -> list[Route]:
    async def handle_index(_request: Request) -> Response:
        return HTMLResponse(VIEW_HTML_PATH.read_text(encoding="utf-8"))

    async def handle_summary(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse(state.summary())

    async def handle_events(request: Request) -> Response:
        state.check_auth(request)
        after = max(0, int(request.query_params.get("after", "0")))
        limit = min(500, max(1, int(request.query_params.get("limit", "100"))))
        return JSONResponse(state.events_page(after=after, limit=limit))

    async def handle_traces(request: Request) -> Response:
        state.check_auth(request)
        qp = request.query_params
        return JSONResponse(
            state.traces.search(
                q=qp.get("q") or None,
                seat=qp.get("seat") or None,
                kind=qp.get("kind") or None,
                after=max(0, int(qp.get("after", "0"))),
                limit=min(500, max(1, int(qp.get("limit", "50")))),
            )
        )

    async def handle_write_forbidden(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse({"error": "read_only", "detail": "viewer API is read-only"}, status_code=403)

    return [
        Route("/", handle_index, methods=["GET"]),
        Route("/api/summary", handle_summary, methods=["GET"]),
        Route("/api/events", handle_events, methods=["GET"]),
        Route("/api/traces", handle_traces, methods=["GET"]),
        Route("/api/{path:path}", handle_write_forbidden, methods=["POST", "PUT", "PATCH", "DELETE"]),
    ]


def create_viewer_app(state: ViewerState) -> Starlette:
    async def on_perm(_req: Request, exc: PermissionError) -> Response:
        return JSONResponse({"error": "forbidden", "detail": str(exc)}, status_code=403)

    async def on_val(_req: Request, exc: ValueError) -> Response:
        return JSONResponse({"error": "bad_schema", "detail": str(exc)}, status_code=400)

    app = Starlette(
        routes=viewer_routes(state),
        exception_handlers={PermissionError: on_perm, ValueError: on_val},
    )
    app.state.viewer_state = state
    return app

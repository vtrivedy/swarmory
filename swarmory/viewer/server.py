"""Read-only Viewer server: cached summary, events with routing topics, git commits/diffs, traces & FTS5 search."""
import asyncio
import hmac
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from swarmory.reader import connect_sqlite_ro, fold_run_state, iter_sqlite_events, load_run_config
from swarmory.traces import TraceStore

VIEW_HTML_PATH = Path(__file__).with_name("view.html")
SHA_QUERY_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
MAX_PATCH_BYTES = 256 * 1024


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    return auth[7:].strip() if auth.lower().startswith("bearer ") else request.query_params.get("token", "").strip()


def _git(store: Path, *args: str) -> str | None:
    if not store.is_dir():
        return None
    p = subprocess.run(
        ["git", "--git-dir", str(store), *args],
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, **GIT_ENV},
    )
    return p.stdout if p.returncode == 0 else None


def _brief_title(text: str) -> str:
    for line in (text or "").splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            return s[:120]
    return ""


class ViewerState:
    """Shared 2.5s TTL cached summary + read-only events/commits/traces over live Runtime or exported run folder."""

    def __init__(
        self,
        *,
        runtime: Any | None = None,
        run_dir: Path | None = None,
        traces: TraceStore | None = None,
        view_token: str | None = None,
        op_token: str | None = None,
        cache_ttl: float = 2.5,
        ui_path: Path | None = None,
    ):
        self.runtime = runtime
        self.run_dir = Path(run_dir) if run_dir else (runtime.folder if runtime is not None else None)
        if self.run_dir is None:
            raise ValueError("ViewerState requires runtime or run_dir")
        if ui_path is not None:
            resolved_ui = Path(ui_path).expanduser().resolve()
            if not resolved_ui.is_file():
                raise FileNotFoundError(f"custom viewer UI not found: {resolved_ui}")
            self.ui_path = resolved_ui
        else:
            self.ui_path = VIEW_HTML_PATH
        self.view_token = view_token if view_token is not None else (runtime.view_token if runtime else "")
        self.op_token = op_token if op_token is not None else (runtime.op_token if runtime else "")
        self.cache_ttl = float(cache_ttl)
        self._owns_traces = traces is None
        self.traces = traces or TraceStore(self.run_dir / "traces", read_only=(runtime is None))
        self._cache_at = 0.0
        self._cache_val: dict[str, Any] | None = None
        self._commits_cache: dict[str, tuple[str, dict[str, Any]]] = {}

    def check_auth(self, request: Request) -> None:
        if not self.view_token and not self.op_token:
            return
        tok = _bearer(request)
        if not ((self.view_token and hmac.compare_digest(tok, self.view_token)) or (self.op_token and hmac.compare_digest(tok, self.op_token))):
            raise PermissionError("valid viewer token required")

    def brief_text(self) -> str:
        if (bf := self.run_dir / "BRIEF.md").is_file():
            return bf.read_text(encoding="utf-8", errors="replace")
        if self.runtime is not None and (b := self.runtime.config.get("brief")):
            return str(b)
        cfg = load_run_config(self.run_dir)
        return str(cfg.get("brief") or "")

    def summary(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._cache_val is not None and (now - self._cache_at) < self.cache_ttl:
            return self._cache_val
        data = self._build_live_summary() if self.runtime is not None else self._build_offline_summary()
        self._cache_val, self._cache_at = data, now
        return data

    def _build_live_summary(self) -> dict[str, Any]:
        rt = self.runtime
        st, view, now_wall = rt.status(), rt.view(), time.time()
        sections = {ext.name: snap for ext in rt.exts.list if (fn := getattr(ext, "snapshot", None)) and (snap := fn({}, view))}
        seats_out = []
        for name, info in sorted(rt.seats.items()):
            hb, pw = rt.heartbeats.get(name), rt.budgets.paused_wait(name)
            state = "paused" if (pw > 0 and rt.seat_states.get(name) != "removed") else rt.seat_states.get(name, "waiting")
            seats_out.append({
                "name": name, "group": info.get("group", "all"), "model": info.get("model", ""),
                "harness": info.get("harness", ""), "state": state, "turn": rt.turns.get(name, 0),
                "usd": rt.budgets.spent_of(f"seat/{name}", "usd"), "tokens": int(rt.budgets.spent_of(f"seat/{name}", "tokens")),
                "heartbeat_age_s": round(now_wall - hb, 1) if hb else None, "paused_wait_s": round(pw, 1) if pw > 0 else 0.0,
            })
        git_snap = sections.get("git_repo") or {}
        g_snaps = list((git_snap.get("groups") or {}).values()) if "groups" in git_snap else ([git_snap] if git_snap else [])
        tips = {g["branch"]: g["tip"] for g in g_snaps if g.get("branch") and g.get("tip")}
        groups = sorted(rt.groups) if getattr(rt, "groups", None) else sorted({s["group"] for s in seats_out} or {"all"})
        spent = {**st["spent"], "unpriced": int(st.get("unpriced", 0))}
        return {
            "mode": "live", "run_id": st["run_id"], "cid": rt.config.get("cid", ""), "tick": st["tick"],
            "ended": st["ended"], "last_seq": st["last_seq"], "spent": spent,
            "budget_usd": rt.budgets.limits.get("run", {}).get("usd"),
            "groups": groups, "embargo": bool(getattr(rt, "embargoed", False)),
            "has_git": (self.run_dir / "store.git").is_dir(),
            "main_pulse": {"tips": tips, "lands": sum(int(g.get("total_lands", 0)) for g in g_snaps), "pushes": sum(int(g.get("total_pushes", 0)) for g in g_snaps)},
            "seats": seats_out, "sections": sections,
        }

    def _build_offline_summary(self) -> dict[str, Any]:
        if not (self.run_dir / "events.sqlite").is_file():
            return {"mode": "offline", "run_id": self.run_dir.name, "cid": "", "tick": 0, "ended": False, "last_seq": 0,
                    "spent": {"usd": 0.0, "tokens": 0}, "budget_usd": None, "groups": ["all"], "embargo": False,
                    "has_git": (self.run_dir / "store.git").is_dir(),
                    "main_pulse": {"tips": {}, "lands": 0, "pushes": 0}, "seats": [], "sections": {}}
        f = fold_run_state(self.run_dir)
        cfg = load_run_config(self.run_dir)
        now = time.time()
        seats_out = [
            {
                "name": name, "group": i["group"], "model": i["model"], "harness": i["harness"],
                "state": "paused" if (i["paused_until"] > now and i["state"] != "removed") else i["state"],
                "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"],
                "heartbeat_age_s": None, "paused_wait_s": round(max(0.0, i["paused_until"] - now), 1),
            }
            for name, i in sorted(f["seats"].items())
        ]
        groups = sorted({s["group"] for s in seats_out} or {"all"})
        ext_uses = {e.get("use") for e in (cfg.get("extension") or []) if isinstance(e, dict)}
        embargo = bool(cfg.get("embargo")) or ("embargo" in ext_uses)
        return {
            "mode": "offline", "run_id": f["run_id"], "cid": f["cid"], "tick": f["tick"], "ended": f["ended"],
            "last_seq": f["last_seq"], "spent": f["spent"], "budget_usd": f["budget_usd"],
            "groups": groups, "embargo": embargo,
            "has_git": (self.run_dir / "store.git").is_dir(),
            "main_pulse": f["main_pulse"], "seats": seats_out, "sections": f["sections"],
        }

    def meta(self) -> dict[str, Any]:
        s = self.summary()
        return {
            "mode": s["mode"], "run_id": s["run_id"], "cid": s.get("cid", ""), "can_steer": False,
            "ended": s["ended"], "tick": s["tick"], "seats": len(s["seats"]),
            "groups": s.get("groups", ["all"]), "embargo": bool(s.get("embargo", False)),
            "has_git": bool(s.get("has_git", False)), "budget_usd": s.get("budget_usd"),
            "brief_title": _brief_title(self.brief_text()),
        }

    def status_dict(self) -> dict[str, Any]:
        if self.runtime is not None:
            return self.runtime.status()
        s = self.summary()
        return {"run_id": s["run_id"], "tick": s["tick"], "ended": s["ended"], "last_seq": s["last_seq"], "spent": s["spent"],
                "seats": {x["name"]: {"group": x["group"], "state": x["state"], "turn": x["turn"], "heartbeat": None} for x in s["seats"]}}

    def view_ext(self, name: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if self.runtime is not None:
            ext = self.runtime.exts.by_name.get(name)
            return None if ext is None else (ext.snapshot(params, self.runtime.view()) if hasattr(ext, "snapshot") else {})
        return self.summary()["sections"].get(name)

    def _topics_for_range(self, min_seq: int, max_seq: int) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        if self.runtime is not None:
            with self.runtime.log.lock:
                rows = self.runtime.log.conn.execute(
                    "SELECT event_seq, topic FROM event_topics WHERE event_seq BETWEEN ? AND ? ORDER BY event_seq, topic",
                    (int(min_seq), int(max_seq)),
                ).fetchall()
        else:
            db = self.run_dir / "events.sqlite"
            if not db.is_file():
                return out
            conn = connect_sqlite_ro(db)
            try:
                rows = conn.execute(
                    "SELECT event_seq, topic FROM event_topics WHERE event_seq BETWEEN ? AND ? ORDER BY event_seq, topic",
                    (int(min_seq), int(max_seq)),
                ).fetchall()
            finally:
                conn.close()
        for eseq, topic in rows:
            out.setdefault(int(eseq), []).append(str(topic))
        return out

    def events_page(self, after: int = 0, limit: int = 100) -> dict[str, Any]:
        lim = min(2000, max(1, int(limit)))
        if self.runtime is not None:
            evs = self.runtime.log.iter_events(after=after, limit=lim)
            last_seq = self.runtime.log.last_seq()
        else:
            if not (self.run_dir / "events.sqlite").is_file():
                return {"events": [], "last_seq": 0}
            evs, last_seq = iter_sqlite_events(self.run_dir, after=after, limit=lim)
        topics_map = self._topics_for_range(evs[0].seq, evs[-1].seq) if evs else {}
        items = []
        for e in evs:
            d = e.to_dict(include_meta=True)
            if tlist := topics_map.get(e.seq):
                d["topics"] = tlist
            items.append(d)
        return {"events": items, "last_seq": last_seq}

    def commits(self, *, branch: str | None = None, limit: int = 500) -> dict[str, Any]:
        store = self.run_dir / "store.git"
        if not store.is_dir():
            return {"commits": [], "branches": {}, "seat_heads": {}, "seed": None}
        refs_raw = _git(store, "for-each-ref", "--format=%(refname) %(objectname)") or ""
        branches: dict[str, str] = {}
        seat_heads: dict[str, str] = {}
        seed: str | None = None
        for ln in refs_raw.splitlines():
            parts = ln.split(" ", 1)
            if len(parts) != 2:
                continue
            ref, sha = parts
            if ref.startswith("refs/heads/"):
                branches[ref[len("refs/heads/"):]] = sha
            elif ref.startswith("refs/seats/") and ref.endswith("/head"):
                seat_heads[ref[len("refs/seats/"):-len("/head")]] = sha
            elif ref == "refs/seed":
                seed = sha

        lim = min(1000, max(1, int(limit)))
        target_branches = [branch] if (branch and branch in branches) else sorted(branches)
        cache_key = f"{branch or '*'}:{lim}"
        tip_sig = "|".join(f"{b}={branches.get(b, '')}" for b in target_branches) + f"|seed={seed or ''}"
        cached = self._commits_cache.get(cache_key)
        if cached and cached[0] == tip_sig:
            return {**cached[1], "branches": branches, "seat_heads": seat_heads, "seed": seed}

        seen: dict[str, dict[str, Any]] = {}
        sep = "\x1e"
        fmt = f"{sep}%H%x1f%P%x1f%an%x1f%ct%x1f%s"
        for br in target_branches:
            rev = f"{seed}..refs/heads/{br}" if seed else f"refs/heads/{br}"
            out = _git(store, "log", f"-n{lim}", f"--format={fmt}", "--numstat", rev)
            if out is None:
                continue
            for block in out.split(sep):
                if not block.strip():
                    continue
                lines = block.splitlines()
                hdr = lines[0].split("\x1f")
                if len(hdr) < 5:
                    continue
                sha, parents_s, author, ct_s, subj = hdr[0], hdr[1], hdr[2], hdr[3], hdr[4]
                if sha in seen:
                    if br not in seen[sha]["branches"]:
                        seen[sha]["branches"].append(br)
                    continue
                files, add, dele = 0, 0, 0
                for fl in lines[1:]:
                    if "\t" not in fl:
                        continue
                    a_s, d_s, *_ = fl.split("\t")
                    files += 1
                    if a_s.isdigit():
                        add += int(a_s)
                    if d_s.isdigit():
                        dele += int(d_s)
                seen[sha] = {
                    "sha": sha, "short": sha[:8], "parents": parents_s.split() if parents_s else [],
                    "author": author, "ts": int(ct_s) if ct_s.isdigit() else 0, "subject": subj,
                    "branch": br, "branches": [br], "files": files, "add": add, "del": dele,
                }
        ordered = sorted(seen.values(), key=lambda c: c["ts"], reverse=True)[:lim]
        res = {"commits": ordered, "branches": branches, "seat_heads": seat_heads, "seed": seed}
        self._commits_cache[cache_key] = (tip_sig, res)
        return res

    def commit_detail(self, sha: str) -> dict[str, Any] | None:
        if not SHA_QUERY_RE.match(sha or ""):
            raise ValueError("commit sha must be 7-40 lowercase hex chars")
        store = self.run_dir / "store.git"
        if not store.is_dir():
            return None
        meta_out = _git(store, "show", "-s", "--format=%H%x1f%P%x1f%an%x1f%ct%x1f%s%x1f%b", sha)
        if not meta_out:
            return None
        parts = meta_out.rstrip("\n").split("\x1f", 5)
        if len(parts) < 5:
            return None
        full_sha, parents_s, author, ct_s, subj = parts[:5]
        body = parts[5].strip() if len(parts) > 5 else ""
        ns_out = _git(store, "show", "--format=", "--numstat", "-m", "--first-parent", full_sha) or ""
        files = []
        for ln in ns_out.splitlines():
            if "\t" not in ln:
                continue
            a_s, d_s, path = ln.split("\t", 2)
            files.append({"path": path, "add": int(a_s) if a_s.isdigit() else 0, "del": int(d_s) if d_s.isdigit() else 0, "binary": a_s == "-"})
        patch = _git(store, "show", "--format=", "--patch", "--no-color", "-m", "--first-parent", full_sha) or ""
        truncated = len(patch.encode("utf-8", errors="replace")) > MAX_PATCH_BYTES
        if truncated:
            patch = patch[:MAX_PATCH_BYTES] + "\n... [diff truncated at 256 KB] ..."
        return {
            "sha": full_sha, "short": full_sha[:8], "parents": parents_s.split() if parents_s else [],
            "author": author, "ts": int(ct_s) if ct_s.isdigit() else 0,
            "subject": subj, "body": body, "files": files, "patch": patch, "truncated": truncated,
        }

    def close(self) -> None:
        if self._owns_traces:
            self.traces.close()


def viewer_routes(state: ViewerState) -> list[Route]:
    async def handle_index(_request: Request) -> Response:
        return HTMLResponse(await asyncio.to_thread(state.ui_path.read_text, encoding="utf-8"))

    async def handle_meta(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse(await asyncio.to_thread(state.meta))

    async def handle_brief(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse({"text": await asyncio.to_thread(state.brief_text)})

    async def handle_summary(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse(await asyncio.to_thread(state.summary))

    async def handle_status(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse(await asyncio.to_thread(state.status_dict))

    async def handle_events(request: Request) -> Response:
        state.check_auth(request)
        after = max(0, int(request.query_params.get("after", "0")))
        limit = min(2000, max(1, int(request.query_params.get("limit", "100"))))
        return JSONResponse(await asyncio.to_thread(state.events_page, after=after, limit=limit))

    async def handle_commits(request: Request) -> Response:
        state.check_auth(request)
        qp = request.query_params
        branch = qp.get("branch") or None
        limit = min(1000, max(1, int(qp.get("limit", "500"))))
        return JSONResponse(await asyncio.to_thread(state.commits, branch=branch, limit=limit))

    async def handle_commit(request: Request) -> Response:
        state.check_auth(request)
        sha = (request.query_params.get("sha") or "").strip().lower()
        detail = await asyncio.to_thread(state.commit_detail, sha)
        if detail is None:
            return JSONResponse({"error": "not_found", "detail": f"commit {sha!r} not found"}, status_code=404)
        return JSONResponse(detail)

    async def handle_traces(request: Request) -> Response:
        state.check_auth(request)
        qp = request.query_params
        res = await asyncio.to_thread(
            state.traces.search,
            q=qp.get("q") or None,
            seat=qp.get("seat") or None,
            kind=qp.get("kind") or None,
            after=max(0, int(qp.get("after", "0"))),
            limit=min(500, max(1, int(qp.get("limit", "50")))),
        )
        return JSONResponse(res)

    async def handle_agent_trace(request: Request) -> Response:
        state.check_auth(request)
        seat = request.path_params["seat"]
        qp = request.query_params
        res = await asyncio.to_thread(
            state.traces.seat_trace,
            seat,
            after=max(0, int(qp.get("after", "0"))),
            limit=min(2000, max(1, int(qp.get("limit", "1000")))),
        )
        return JSONResponse(res)

    async def handle_view_brief(request: Request) -> Response:
        state.check_auth(request)
        s = await asyncio.to_thread(state.summary)
        return JSONResponse({"tick": s["tick"], "last_seq": s["last_seq"], "ended": s["ended"], "seats": [x["name"] for x in s["seats"]], "groups": s.get("groups", ["all"]), "sections": s["sections"]})

    async def handle_view_ext(request: Request) -> Response:
        state.check_auth(request)
        name = request.path_params["ext"]
        snap = await asyncio.to_thread(state.view_ext, name, dict(request.query_params))
        if snap is None:
            return JSONResponse({"error": "not_found", "detail": f"unknown extension {name!r}"}, status_code=404)
        return JSONResponse(snap)

    async def handle_write_forbidden(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse({"error": "read_only", "detail": "viewer API is read-only"}, status_code=403)

    return [
        Route("/", handle_index, methods=["GET"]),
        Route("/api/meta", handle_meta, methods=["GET"]),
        Route("/api/brief", handle_brief, methods=["GET"]),
        Route("/api/summary", handle_summary, methods=["GET"]),
        Route("/api/status", handle_status, methods=["GET"]),
        Route("/api/events", handle_events, methods=["GET"]),
        Route("/api/commits", handle_commits, methods=["GET"]),
        Route("/api/commit", handle_commit, methods=["GET"]),
        Route("/api/traces", handle_traces, methods=["GET"]),
        Route("/api/agent/{seat}/trace", handle_agent_trace, methods=["GET"]),
        Route("/api/view/brief", handle_view_brief, methods=["GET"]),
        Route("/api/view/{ext}", handle_view_ext, methods=["GET"]),
        Route("/api/{path:path}", handle_write_forbidden, methods=["POST", "PUT", "PATCH", "DELETE"]),
    ]


def create_viewer_app(state: ViewerState) -> Starlette:
    async def on_perm(_req: Request, exc: PermissionError) -> Response:
        return JSONResponse({"error": "forbidden", "detail": str(exc)}, status_code=403)

    async def on_val(_req: Request, exc: ValueError) -> Response:
        return JSONResponse({"error": "bad_schema", "detail": str(exc)}, status_code=400)

    app = Starlette(routes=viewer_routes(state), exception_handlers={PermissionError: on_perm, ValueError: on_val})
    app.state.viewer_state = state
    return app

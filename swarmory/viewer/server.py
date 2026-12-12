"""Read-only Viewer server: cached summary, events with routing topics, git commits/diffs, traces & search."""
import asyncio
import hmac
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from swarmory.core.auth import Refusal
from swarmory.gitutil import read_git_blob_checked, run_git
from swarmory.paths import check_path, norm_rel_path
from swarmory.reader import (
    connect_sqlite_ro,
    effective_agent_state,
    fold_run_state,
    has_event_source,
    iter_sqlite_events,
    load_run_config,
    replay,
)
from swarmory.traces import TraceStore

VIEW_HTML_PATH = Path(__file__).with_name("view.html")
SHA_QUERY_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
REF_QUERY_RE = re.compile(r"^[A-Za-z0-9._/-]{1,80}\Z")
MAX_PATCH_BYTES = 256 * 1024
_TOPICS_SQL = "SELECT event_seq, topic FROM event_topics WHERE event_seq BETWEEN ? AND ? ORDER BY event_seq, topic"


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    return auth[7:].strip() if auth.lower().startswith("bearer ") else request.query_params.get("token", "").strip()


def _git(store: Path, *args: str) -> str | None:
    if not store.is_dir():
        return None
    raw = run_git(store, *args, check=False, text=False)
    return raw.decode("utf-8", errors="replace") if raw is not None else None


def _brief_title(text: str) -> str:
    for line in (text or "").splitlines():
        if s := line.strip().lstrip("#").strip():
            return s[:120]
    return ""


def _parse_commit_hdr(hdr: list[str]) -> dict[str, Any]:
    sha, parents_s, author, ct_s, subj = hdr[:5]
    return {
        "sha": sha, "short": sha[:8], "parents": parents_s.split() if parents_s else [],
        "author": author, "ts": int(ct_s) if ct_s.isdigit() else 0, "subject": subj,
    }


def _parse_numstat(lines: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ln in lines:
        if "\t" not in ln:
            continue
        a_s, d_s, *rest = ln.split("\t", 2)
        out.append({"path": rest[0] if rest else "", "add": int(a_s) if a_s.isdigit() else 0, "del": int(d_s) if d_s.isdigit() else 0, "binary": a_s == "-"})
    return out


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
        trust_extensions: bool = False,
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
        self.trust_extensions = bool(trust_extensions)
        self._owns_traces = traces is None
        self.traces = traces or TraceStore(self.run_dir / "traces", read_only=(runtime is None))
        self._cache_lock = threading.Lock()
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
        if (bf := self.run_dir / "instruction.md").is_file():
            return bf.read_text(encoding="utf-8", errors="replace")
        if self.runtime is not None and (b := self.runtime.config.get("brief")):
            return str(b)
        cfg = load_run_config(self.run_dir)
        return str(cfg.get("brief") or "")

    def summary(self, *, force: bool = False) -> dict[str, Any]:
        with self._cache_lock:
            now = time.monotonic()
            if not force and self._cache_val is not None and (now - self._cache_at) < self.cache_ttl:
                return self._cache_val
            data = self._build_live_summary() if self.runtime is not None else self._build_offline_summary()
            self._cache_val, self._cache_at = data, now
            return data

    def _store_path(self) -> Path:
        ws = getattr(self.runtime, "workspace", None) if self.runtime is not None else None
        sp = getattr(ws, "maybe_store_path", None)
        return sp if sp is not None else (self.run_dir / "store.git")

    def _build_live_summary(self) -> dict[str, Any]:
        rt = self.runtime
        st, view, now_wall = rt.status(), rt.view(), time.time()
        sections = {ext.name: snap for ext in rt.exts.list if (fn := getattr(ext, "read_state", None)) and (snap := fn({}, view))}
        ws = getattr(rt, "workspace", None)
        if ws is not None and getattr(ws, "mode", "none") == "git" and (ws_snap := ws.read_state({}, view)):
            sections["git"] = ws_snap
        agents_out = []
        for name, info in sorted(rt.agents.items()):
            hb, pw = rt.heartbeats.get(name), rt.budgets.paused_wait(name)
            state = "paused" if (pw > 0 and rt.agent_states.get(name) in ("waiting", "working")) else rt.agent_states.get(name, "waiting")
            agents_out.append({
                "name": name, "team": info.get("team", "default"), "model": info.get("model", ""),
                "harness": info.get("harness", ""), "state": state, "turn": rt.display_turn(name),
                "usd": rt.budgets.spent_of(f"agent/{name}", "usd"), "tokens": int(rt.budgets.spent_of(f"agent/{name}", "tokens")),
                "heartbeat_age_s": round(now_wall - hb, 1) if hb else None, "paused_wait_s": round(pw, 1) if pw > 0 else 0.0,
            })
        git_snap = sections.get("git") or {}
        t_snaps = list((git_snap.get("teams") or {}).values()) if "teams" in git_snap else ([git_snap] if git_snap else [])
        tips = {t["branch"]: t["tip"] for t in t_snaps if t.get("branch") and t.get("tip")}
        teams = sorted(rt.teams) if getattr(rt, "teams", None) else sorted({a["team"] for a in agents_out} or {"default"})
        spent = {
            "usd": float(st["spent"].get("usd", 0.0)),
            "tokens": int(st["spent"].get("tokens", 0)),
            "unpriced": int(st.get("unpriced", 0)),
        }
        return {
            "mode": "live", "run_id": st["run_id"], "config_hash": rt.config.get("config_hash", ""), "tick": st["tick"],
            "ended": st["ended"], "last_seq": st["last_seq"], "spent": spent,
            "subscription_usage": st["subscription_usage"], "unsettled_calls": st["unsettled_calls"], "incomplete": st["incomplete"],
            "end_reason": st["end_reason"], "worker_exits": st["worker_exits"], "failed": st["failed"], "finalized": st["finalized"],
            "budget_usd": rt.budgets.limits.get("run", {}).get("usd"),
            "teams": teams,
            "has_git": self._store_path().is_dir(),
            "git_summary": {
                "tips": tips,
                "lands": sum(int(t.get("total_lands", 0)) for t in t_snaps),
                "pushes": sum(int(t.get("total_pushes", 0)) for t in t_snaps),
                "conflicts": sum(int(t.get("conflicts", 0)) for t in t_snaps),
            },
            "agents": agents_out, "sections": sections,
        }

    def _build_offline_summary(self) -> dict[str, Any]:
        if not has_event_source(self.run_dir):
            return {"mode": "offline", "run_id": self.run_dir.name, "config_hash": "", "tick": 0, "ended": False, "last_seq": 0,
                    "spent": {"usd": 0.0, "tokens": 0, "unpriced": 0}, "budget_usd": None, "teams": ["default"],
                    "has_git": (self.run_dir / "store.git").is_dir(),
                    "git_summary": {"tips": {}, "lands": 0, "pushes": 0, "conflicts": 0}, "agents": [], "sections": {}}
        f, now = fold_run_state(self.run_dir, trust_extensions=self.trust_extensions), time.time()
        agents_out = []
        for name, i in sorted(f["agents"].items()):
            state, wait_s = effective_agent_state(i, now)
            agents_out.append({
                "name": name, "team": i["team"], "model": i["model"], "harness": i["harness"],
                "state": state, "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"],
                "heartbeat_age_s": None, "paused_wait_s": wait_s,
            })
        teams = sorted({a["team"] for a in agents_out} or {"default"})
        return {
            "mode": "offline", "run_id": f["run_id"], "config_hash": f["config_hash"], "tick": f["tick"], "ended": f["ended"],
            "end_reason": f["end_reason"], "worker_exits": f["worker_exits"], "failed": f["failed"], "finalized": f["finalized"],
            "last_seq": f["last_seq"], "spent": f["spent"], "budget_usd": f["budget_usd"],
            "subscription_usage": f["subscription_usage"], "unsettled_calls": f["unsettled_calls"], "incomplete": f["incomplete"],
            "teams": teams, "has_git": f["has_git"],
            "git_summary": f["git_summary"], "agents": agents_out, "sections": f["sections"],
        }

    def meta(self, request: Request | None = None) -> dict[str, Any]:
        s = self.summary()
        tok = _bearer(request) if request is not None else ""
        can_steer = bool(self.runtime is not None and self.op_token and tok and hmac.compare_digest(tok, self.op_token))
        return {
            "mode": s["mode"], "run_id": s["run_id"], "config_hash": s.get("config_hash", ""), "can_steer": can_steer,
            "ended": s["ended"], "tick": s["tick"], "agents": len(s["agents"]),
            "teams": s.get("teams", ["default"]),
            "has_git": bool(s.get("has_git", False)), "budget_usd": s.get("budget_usd"),
            "brief_title": _brief_title(self.brief_text()),
        }

    def status_dict(self) -> dict[str, Any]:
        if self.runtime is not None:
            return self.runtime.status()
        s = self.summary()
        return {"run_id": s["run_id"], "tick": s["tick"], "ended": s["ended"], "last_seq": s["last_seq"], "spent": s["spent"],
                "end_reason": s.get("end_reason"), "failed": s.get("failed", False),
                "worker_exits": s.get("worker_exits", {}), "finalized": s.get("finalized", False),
                "agents": {x["name"]: {"team": x["team"], "state": x["state"], "turn": x["turn"], "heartbeat": None} for x in s["agents"]}}

    def state_ext(self, name: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if self.runtime is not None:
            ext = self.runtime.state_target(name)
            return None if ext is None else (ext.read_state(params, self.runtime.view()) if hasattr(ext, "read_state") else {})
        if not params:
            return self.summary()["sections"].get(name)
        with replay(self.run_dir, trust_extensions=self.trust_extensions) as (rt, _, _):
            ext = rt.state_target(name)
            if ext is None:
                return None
            view = rt.view(now=rt.last_event_ts)
            return ext.read_state(params, view) if hasattr(ext, "read_state") else {}

    async def async_state_ext(self, name: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if self.runtime is not None:
            ext = self.runtime.state_target(name)
            if ext is None:
                return None
            view = self.runtime.view()
            if fn := getattr(ext, "async_read_state", None):
                return await fn(params, view)
            return await asyncio.to_thread(ext.read_state, params, view) if hasattr(ext, "read_state") else {}
        return await asyncio.to_thread(self.state_ext, name, params)

    def _topics_for_range(self, min_seq: int, max_seq: int) -> dict[int, list[str]]:
        bounds = (int(min_seq), int(max_seq))
        if self.runtime is not None:
            with self.runtime.log.lock:
                rows = self.runtime.log.conn.execute(_TOPICS_SQL, bounds).fetchall()
        elif (db := self.run_dir / "events.sqlite").is_file():
            conn = connect_sqlite_ro(db)
            try:
                rows = conn.execute(_TOPICS_SQL, bounds).fetchall()
            finally:
                conn.close()
        else:
            return {}
        out: dict[int, list[str]] = {}
        for eseq, topic in rows:
            out.setdefault(int(eseq), []).append(str(topic))
        return out

    def events_page(self, after: int = 0, limit: int = 100) -> dict[str, Any]:
        lim = min(2000, max(1, int(limit)))
        if self.runtime is not None:
            evs = self.runtime.log.iter_events(after=after, limit=lim)
            last_seq = self.runtime.log.last_seq()
        else:
            if not has_event_source(self.run_dir):
                return {"events": [], "last_seq": 0, "cursor": after, "has_more": False}
            evs, last_seq = iter_sqlite_events(self.run_dir, after=after, limit=lim)
        topics_map = self._topics_for_range(evs[0].seq, evs[-1].seq) if evs else {}
        items = []
        for e in evs:
            d = e.to_dict(include_meta=True)
            if tlist := topics_map.get(e.seq):
                d["topics"] = tlist
            items.append(d)
        cursor = evs[-1].seq if evs else after
        return {"events": items, "last_seq": last_seq, "cursor": cursor, "has_more": cursor < last_seq}

    def commits(self, *, branch: str | None = None, limit: int = 500) -> dict[str, Any]:
        store = self._store_path()
        if not store.is_dir():
            return {"commits": [], "branches": {}, "agent_heads": {}, "seed": None}
        refs_raw = _git(store, "for-each-ref", "--format=%(refname) %(objectname)") or ""
        branches: dict[str, str] = {}
        agent_heads: dict[str, str] = {}
        seed: str | None = None
        for ln in refs_raw.splitlines():
            parts = ln.split(" ", 1)
            if len(parts) != 2:
                continue
            ref, sha = parts
            if ref.startswith("refs/heads/"):
                branches[ref[len("refs/heads/"):]] = sha
            elif ref.startswith("refs/agents/") and ref.endswith("/head"):
                agent_heads[ref[len("refs/agents/"):-len("/head")]] = sha
            elif ref == "refs/seed":
                seed = sha

        lim = min(1000, max(1, int(limit)))
        target_branches = [branch] if (branch and branch in branches) else sorted(branches)
        cache_key = f"{branch or '*'}:{lim}"
        tip_sig = "|".join(f"{b}={branches.get(b, '')}" for b in target_branches) + f"|seed={seed or ''}"
        cached = self._commits_cache.get(cache_key)
        if cached and cached[0] == tip_sig:
            return {**cached[1], "branches": branches, "agent_heads": agent_heads, "seed": seed}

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
                sha = hdr[0]
                if sha in seen:
                    if br not in seen[sha]["branches"]:
                        seen[sha]["branches"].append(br)
                    continue
                stats = _parse_numstat(lines[1:])
                seen[sha] = {
                    **_parse_commit_hdr(hdr),
                    "branch": br, "branches": [br], "files": len(stats),
                    "add": sum(x["add"] for x in stats), "del": sum(x["del"] for x in stats),
                }
        ordered = sorted(seen.values(), key=lambda c: c["ts"], reverse=True)[:lim]
        res = {"commits": ordered, "branches": branches, "agent_heads": agent_heads, "seed": seed}
        self._commits_cache[cache_key] = (tip_sig, res)
        return res

    def commit_detail(self, sha: str) -> dict[str, Any] | None:
        if not SHA_QUERY_RE.match(sha or ""):
            raise ValueError("commit sha must be 7-40 lowercase hex chars")
        store = self._store_path()
        if not store.is_dir():
            return None
        meta_out = _git(store, "show", "-s", "--format=%H%x1f%P%x1f%an%x1f%ct%x1f%s%x1f%b", sha)
        if not meta_out:
            return None
        parts = meta_out.rstrip("\n").split("\x1f", 5)
        if len(parts) < 5:
            return None
        info = _parse_commit_hdr(parts)
        full_sha = info["sha"]
        ns_out = _git(store, "show", "--format=", "--numstat", "-m", "--first-parent", full_sha) or ""
        patch = _git(store, "show", "--format=", "--patch", "--no-color", "-m", "--first-parent", full_sha) or ""
        patch_bytes = patch.encode("utf-8", errors="replace")
        truncated = len(patch_bytes) > MAX_PATCH_BYTES
        if truncated:
            patch = patch_bytes[:MAX_PATCH_BYTES].decode("utf-8", errors="ignore") + "\n... [diff truncated at 256 KB] ..."
        return {
            **info,
            "body": parts[5].strip() if len(parts) > 5 else "",
            "files": _parse_numstat(ns_out.splitlines()),
            "patch": patch,
            "truncated": truncated,
        }

    def read_file_blob(self, path: str, commit: str | None = None) -> tuple[dict[str, Any] | None, Refusal | None]:
        try:
            check_path(path)
        except Refusal as ref:
            return None, ref
        rel = norm_rel_path(path)
        if not rel:
            return None, Refusal("bad_path", "file path required", 400)
        store = self._store_path()
        if not store.is_dir():
            return None, Refusal("not_found", "no git store in this run", 404)
        ref = (commit or "").strip()
        if ref:
            if not (SHA_QUERY_RE.match(ref) or (REF_QUERY_RE.match(ref) and ".." not in ref and not ref.startswith("-"))):
                return None, Refusal("bad_schema", f"invalid commit or branch ref {ref!r}", 400)
            if not SHA_QUERY_RE.match(ref) and not ref.startswith("refs/"):
                ref = f"refs/heads/{ref}"
        else:
            tips = (self.summary().get("git_summary") or {}).get("tips") or {}
            ref = tips.get("main") or next(iter(tips.values()), None) or "refs/heads/main"
        text, err = read_git_blob_checked(store, ref, rel, MAX_PATCH_BYTES)
        if err is not None or text is None:
            return None, err or Refusal("not_found", f"file {rel!r} not found", 404)
        return {"path": rel, "commit": ref, "size": len(text), "content": text}, None

    def close(self) -> None:
        if self._owns_traces:
            self.traces.close()


def viewer_routes(state: ViewerState) -> list[Route]:
    def _get(fn: Callable[[Request], Any]):
        async def _h(request: Request) -> Response:
            state.check_auth(request)
            return JSONResponse(await asyncio.to_thread(fn, request))
        return _h

    async def handle_index(_request: Request) -> Response:
        return HTMLResponse(await asyncio.to_thread(state.ui_path.read_text, encoding="utf-8"))

    async def handle_commit(request: Request) -> Response:
        state.check_auth(request)
        sha = (request.query_params.get("sha") or "").strip().lower()
        detail = await asyncio.to_thread(state.commit_detail, sha)
        if detail is None:
            return JSONResponse({"error": "not_found", "detail": f"commit {sha!r} not found"}, status_code=404)
        return JSONResponse(detail)

    async def handle_state_ext(request: Request) -> Response:
        state.check_auth(request)
        name = request.path_params["ext"]
        snap = await state.async_state_ext(name, dict(request.query_params))
        if snap is None:
            return JSONResponse({"error": "not_found", "detail": f"unknown extension {name!r}"}, status_code=404)
        return JSONResponse(snap)

    async def handle_file(request: Request) -> Response:
        state.check_auth(request)
        path = (request.query_params.get("path") or "").strip()
        commit = (request.query_params.get("commit") or "").strip() or None
        data, err = await asyncio.to_thread(state.read_file_blob, path, commit)
        if err is not None or data is None:
            return JSONResponse({"error": err.kind if err else "not_found", "detail": err.text if err else "not found"}, status_code=err.status if err else 404)
        return JSONResponse(data)

    async def handle_write_forbidden(request: Request) -> Response:
        state.check_auth(request)
        return JSONResponse({"error": "read_only", "detail": "viewer API is read-only"}, status_code=403)

    def _state_overview(_r: Request) -> dict[str, Any]:
        s = state.summary()
        return {"tick": s["tick"], "last_seq": s["last_seq"], "ended": s["ended"], "agents": [x["name"] for x in s["agents"]], "teams": s.get("teams", ["default"]), "sections": s["sections"]}

    return [
        Route("/", handle_index, methods=["GET"]),
        Route("/api/meta", _get(lambda r: state.meta(r)), methods=["GET"]),
        Route("/api/brief", _get(lambda _r: {"text": state.brief_text()}), methods=["GET"]),
        Route("/api/summary", _get(lambda _r: state.summary()), methods=["GET"]),
        Route("/api/status", _get(lambda _r: state.status_dict()), methods=["GET"]),
        Route("/api/events", _get(lambda r: state.events_page(after=max(0, int(r.query_params.get("after", "0"))), limit=min(2000, max(1, int(r.query_params.get("limit", "100")))))), methods=["GET"]),
        Route("/api/commits", _get(lambda r: state.commits(branch=r.query_params.get("branch") or None, limit=min(1000, max(1, int(r.query_params.get("limit", "500")))))), methods=["GET"]),
        Route("/api/commit", handle_commit, methods=["GET"]),
        Route("/api/file", handle_file, methods=["GET"]),
        Route("/api/traces", _get(lambda r: state.traces.search(q=r.query_params.get("q") or None, agent=r.query_params.get("agent") or None, kind=r.query_params.get("kind") or None, after=max(0, int(r.query_params.get("after", "0"))), limit=min(500, max(1, int(r.query_params.get("limit", "50")))))), methods=["GET"]),
        Route("/api/agent/{agent}/trace", _get(lambda r: state.traces.agent_trace(r.path_params["agent"], after=max(0, int(r.query_params.get("after", "0"))), limit=min(2000, max(1, int(r.query_params.get("limit", "1000")))))), methods=["GET"]),
        Route("/api/state/overview", _get(_state_overview), methods=["GET"]),
        Route("/api/state/{ext}", handle_state_ext, methods=["GET"]),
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

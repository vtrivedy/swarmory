"""Live normalized JSONL traces + lightweight stdlib SQLite full-text search index + RL trajectory export."""
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from swarmory.core.auth import Refusal, valid_agent_name
from swarmory.reader import connect_sqlite_ro, iter_sqlite_events

MAX_TRACE_BYTES_PER_AGENT = 8 * 1024 * 1024
MAX_TRACE_ENTRIES_PER_AGENT = 20000
FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]+")
ERR_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\.err\Z")


def _validate_err_file(file: str | None) -> str | None:
    if file is None or file == "":
        return None
    if type(file) is not str or not ERR_FILE_RE.match(file) or ".." in file or "/" in file or "\\" in file:
        raise Refusal("bad_schema", f"invalid trace file {file!r}")
    return file


def _safe_fts_query(q: str) -> str:
    tokens = FTS_TOKEN_RE.findall(q or "")
    return " ".join(f'"{t}"*' for t in tokens[:16])


def _coerce_turn(raw: Any, fallback: int) -> int:
    if raw is None or isinstance(raw, bool):
        return fallback
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


def _coerce_ts(raw: Any, fallback: float) -> float:
    if raw is None or isinstance(raw, bool):
        return fallback
    try:
        val = float(raw)
        return val if math.isfinite(val) else fallback
    except (TypeError, ValueError):
        return fallback


def _extract_text(rec: dict[str, Any]) -> str:
    parts: list[str] = []
    for k in ("text", "content", "message", "summary", "error", "tool", "name", "cmd", "path", "output"):
        v = rec.get(k)
        if isinstance(v, str) and v:
            parts.append(v)
        elif isinstance(v, (dict, list)) and v:
            parts.append(json.dumps(v, separators=(",", ":"))[:2048])
    return "\n".join(parts) if parts else json.dumps(rec, separators=(",", ":"))[:2048]


class TraceStore:
    """Local JSONL + SQLite full-text trace store with O(1) in-memory per-agent (count, bytes) quota cache."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes_per_agent: int = MAX_TRACE_BYTES_PER_AGENT,
        max_entries_per_agent: int = MAX_TRACE_ENTRIES_PER_AGENT,
        read_only: bool = False,
    ):
        self.root = Path(root)
        self.read_only = bool(read_only)
        self.max_bytes_per_agent = int(max_bytes_per_agent)
        self.max_entries_per_agent = int(max_entries_per_agent)
        self._lock = threading.RLock()
        self._closed = False
        self._quotas: dict[str, list[int]] = {}
        self.db_path = self.root / "traces.sqlite"
        self.conn: sqlite3.Connection | None = None
        if self.read_only:
            self._ensure_ro()
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        for p in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000", "temp_store=MEMORY"):
            self.conn.execute(f"PRAGMA {p}")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS trace_entries ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, turn INTEGER NOT NULL, "
            "ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, raw_json TEXT NOT NULL)"
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_agent_id ON trace_entries(agent, id)")
        self.conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS trace_fts USING fts5("
            "text, agent UNINDEXED, kind UNINDEXED, content='trace_entries', content_rowid='id')"
        )
        self.conn.commit()
        self._load_quotas()

    def _ensure_ro(self) -> sqlite3.Connection | None:
        if self.read_only and self.conn is None and not self._closed and self.db_path.is_file():
            try:
                self.conn = connect_sqlite_ro(self.db_path, check_same_thread=False)
            except sqlite3.OperationalError:
                self.conn = None
        return self.conn

    def _load_quotas(self) -> None:
        if self.conn is None:
            return
        rows = self.conn.execute(
            "SELECT agent, COUNT(*), COALESCE(SUM(LENGTH(CAST(raw_json AS BLOB))), 0) FROM trace_entries GROUP BY agent"
        ).fetchall()
        for agent, cnt, nbytes in rows:
            self._quotas[str(agent)] = [int(cnt), int(nbytes)]

    @staticmethod
    def _row_to_item(r: tuple[Any, ...]) -> dict[str, Any]:
        return {"id": r[0], "agent": r[1], "turn": r[2], "ts": r[3], "kind": r[4], "text": r[5], "data": json.loads(r[6])}

    def append_jsonl(self, agent: str, raw: bytes | str, *, turn: int | None = None, file: str | None = None) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("trace store is read-only")
        if not valid_agent_name(agent):
            raise Refusal("bad_schema", f"invalid agent name {agent!r}")
        safe_file = _validate_err_file(file)
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return {"ok": True, "entries": 0, "bytes": 0}
        now = round(time.time(), 3)
        default_turn = _coerce_turn(turn, 0)
        parsed_rows: list[tuple[str, int, float, str, str, str]] = []
        total_bytes = 0
        for ln in lines:
            try:
                obj = json.loads(ln)
                if not isinstance(obj, dict):
                    obj = {"kind": "raw", "text": str(obj)}
            except ValueError:
                obj = {"kind": "stderr" if safe_file else "raw", "text": ln}
            t_val = _coerce_turn(obj.get("turn"), default_turn)
            ts_val = _coerce_ts(obj.get("ts"), now)
            kind_val = str(obj.get("kind") or ("stderr" if safe_file else "msg"))
            idx_text = _extract_text(obj)
            canon = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
            total_bytes += len(canon.encode("utf-8")) + 1
            parsed_rows.append((agent, t_val, ts_val, kind_val, idx_text, canon))

        payload = ("".join(r[5] + "\n" for r in parsed_rows)).encode("utf-8")
        with self._lock:
            if self._closed or self.conn is None:
                raise RuntimeError("trace store is closed")
            q = self._quotas.setdefault(agent, [0, 0])
            if q[0] + len(parsed_rows) > self.max_entries_per_agent or q[1] + total_bytes > self.max_bytes_per_agent:
                raise Refusal("too_large", f"agent {agent} trace quota exceeded", 413)
            dest = (self.root / (f"{agent}.{safe_file}" if safe_file else f"{agent}.jsonl")).resolve()
            if not dest.is_relative_to(self.root.resolve()):
                raise Refusal("bad_schema", "trace path escapes root")
            # Insert into SQLite inside transaction, then append JSONL before commit so failures stay consistent.
            with self.conn:
                cur = self.conn.cursor()
                for row in parsed_rows:
                    cur.execute(
                        "INSERT INTO trace_entries(agent, turn, ts, kind, text, raw_json) VALUES (?, ?, ?, ?, ?, ?)",
                        row,
                    )
                    rid = cur.lastrowid
                    cur.execute(
                        "INSERT INTO trace_fts(rowid, text, agent, kind) VALUES (?, ?, ?, ?)",
                        (rid, row[4], row[0], row[3]),
                    )
                with dest.open("ab") as f:
                    f.write(payload)
            q[0] += len(parsed_rows)
            q[1] += total_bytes
        return {"ok": True, "entries": len(parsed_rows), "bytes": total_bytes}

    def list_agents(self) -> list[str]:
        with self._lock:
            if not self.read_only:
                return sorted(self._quotas)
            conn = self._ensure_ro()
            if conn is None:
                return []
            try:
                rows = conn.execute("SELECT DISTINCT agent FROM trace_entries ORDER BY agent ASC").fetchall()
                return [str(r[0]) for r in rows]
            except sqlite3.OperationalError:
                return []

    def search(
        self,
        *,
        q: str | None = None,
        agent: str | None = None,
        kind: str | None = None,
        after: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        lim = min(500, max(1, int(limit)))
        base_where: list[str] = ["e.id > ?"]
        base_params: list[Any] = [int(after)]
        if agent:
            base_where.append("e.agent = ?")
            base_params.append(agent)
        if kind:
            base_where.append("e.kind = ?")
            base_params.append(kind)
        fts_q = _safe_fts_query(q or "")
        where = list(base_where)
        params = list(base_params)
        if fts_q:
            where.append("trace_fts MATCH ?")
            params.append(fts_q)
            src = "trace_fts JOIN trace_entries e ON e.id = trace_fts.rowid"
        else:
            src = "trace_entries e"
        sql = f"SELECT e.id, e.agent, e.turn, e.ts, e.kind, e.text, e.raw_json FROM {src} WHERE {' AND '.join(where)} ORDER BY e.id DESC LIMIT ?"
        params.append(lim + 1)
        with self._lock:
            conn = self._ensure_ro()
            if conn is None:
                return {"items": [], "has_more": False, "agents": [], "total": 0}
            try:
                total = int(conn.execute("SELECT COUNT(*) FROM trace_entries").fetchone()[0])
                rows = conn.execute(sql, params).fetchall()
                if not rows and (q or "").strip():
                    sub_terms = [t.lower() for t in (q or "").strip().split() if t][:8]
                    if sub_terms:
                        sub_where = list(base_where) + ["INSTR(LOWER(e.text), ?) > 0" for _ in sub_terms]
                        sub_params = list(base_params) + sub_terms + [lim + 1]
                        sub_sql = f"SELECT e.id, e.agent, e.turn, e.ts, e.kind, e.text, e.raw_json FROM trace_entries e WHERE {' AND '.join(sub_where)} ORDER BY e.id DESC LIMIT ?"
                        rows = conn.execute(sub_sql, sub_params).fetchall()
            except sqlite3.OperationalError:
                return {"items": [], "has_more": False, "agents": self.list_agents(), "total": 0}
        return {"items": [self._row_to_item(r) for r in rows[:lim]], "has_more": len(rows) > lim, "agents": self.list_agents(), "total": total}

    def agent_trace(self, agent: str, *, after: int = 0, limit: int = 1000) -> dict[str, Any]:
        lim = min(2000, max(1, int(limit)))
        with self._lock:
            conn = self._ensure_ro()
            if conn is None:
                return {"agent": agent, "items": [], "has_more": False, "total": 0}
            try:
                total = int(conn.execute("SELECT COUNT(*) FROM trace_entries WHERE agent = ?", (agent,)).fetchone()[0])
                rows = conn.execute(
                    "SELECT id, agent, turn, ts, kind, text, raw_json FROM trace_entries WHERE agent = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (agent, int(after), lim + 1),
                ).fetchall()
            except sqlite3.OperationalError:
                return {"agent": agent, "items": [], "has_more": False, "total": 0}
        return {"agent": agent, "items": [self._row_to_item(r) for r in rows[:lim]], "has_more": len(rows) > lim, "total": total}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self.conn is not None:
                self.conn.close()
                self.conn = None


def _read_jsonl(path: Path, *, keep_raw: bool = False) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except ValueError:
            if keep_raw:
                out.append({"kind": "raw", "text": ln})
    return out


def export_trajectories(run_dir: Path, dest_path: Path) -> int:
    """Export per-agent RL trajectories combining events.sqlite, traces/, and optional llm_calls/."""
    run = Path(run_dir)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    events_by_agent: dict[str, list[dict[str, Any]]] = {}
    scores_by_agent: dict[str, list[dict[str, Any]]] = {}
    if (run / "events.sqlite").is_file():
        events, _ = iter_sqlite_events(run)
        for ev in events:
            rec: dict[str, Any] = {
                "seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "kind": ev.kind,
                "on": ev.on, "to": ev.to, "team": ev.team, "body": ev.body,
            }
            if ev.meta:
                rec["meta"] = ev.meta
            if ev.kind.startswith("a."):
                events_by_agent.setdefault(ev.by, []).append(rec)
            elif ev.kind == "sys.turn.end" and ev.body.get("agent"):
                events_by_agent.setdefault(ev.body["agent"], []).append(rec)
            elif ev.kind.endswith(".score"):
                owner = ev.body.get("agent") or ev.body.get("by") or ev.by
                scores_by_agent.setdefault(owner, []).append(rec)

    traces_dir, llm_dir = run / "traces", run / "llm_calls"
    agents = set(events_by_agent) | set(scores_by_agent)
    for d in (traces_dir, llm_dir):
        if d.is_dir():
            agents |= {p.stem for p in d.glob("*.jsonl")}

    count = 0
    with dest.open("w", encoding="utf-8") as out:
        for agent in sorted(agents):
            traj = {
                "run_id": run.name,
                "agent": agent,
                "events": events_by_agent.get(agent, []),
                "scores": scores_by_agent.get(agent, []),
                "traces": _read_jsonl(traces_dir / f"{agent}.jsonl", keep_raw=True),
                "llm_calls": _read_jsonl(llm_dir / f"{agent}.jsonl", keep_raw=False),
            }
            out.write(json.dumps(traj, separators=(",", ":"), ensure_ascii=False) + "\n")
            count += 1
    return count

"""Live normalized JSONL traces + lightweight stdlib SQLite FTS5 index + RL trajectory export."""
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from swarmory.core.auth import Refusal, valid_seat_name

MAX_TRACE_BYTES_PER_SEAT = 8 * 1024 * 1024
MAX_TRACE_ENTRIES_PER_SEAT = 20000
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
    return " ".join(f'"{t}"' for t in tokens[:16])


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
    """Local NVMe JSONL + SQLite FTS5 trace store with O(1) in-memory per-seat (count, bytes) quota cache."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes_per_seat: int = MAX_TRACE_BYTES_PER_SEAT,
        max_entries_per_seat: int = MAX_TRACE_ENTRIES_PER_SEAT,
        read_only: bool = False,
    ):
        self.root = Path(root)
        self.read_only = bool(read_only)
        self.max_bytes_per_seat = int(max_bytes_per_seat)
        self.max_entries_per_seat = int(max_entries_per_seat)
        self._lock = threading.RLock()
        self._closed = False
        self._quotas: dict[str, list[int]] = {}  # seat -> [entry_count, total_bytes]
        self.db_path = self.root / "traces.sqlite"
        self.conn: sqlite3.Connection | None = None
        if self.read_only:
            self._try_open_ro()
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        for p in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000", "temp_store=MEMORY"):
            self.conn.execute(f"PRAGMA {p}")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS trace_entries ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, seat TEXT NOT NULL, turn INTEGER NOT NULL, "
            "ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, raw_json TEXT NOT NULL)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trace_seat_id ON trace_entries(seat, id)"
        )
        self.conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS trace_fts USING fts5("
            "text, seat UNINDEXED, kind UNINDEXED, content='trace_entries', content_rowid='id')"
        )
        self.conn.commit()
        self._load_quotas()

    def _try_open_ro(self) -> None:
        if self.conn is not None or self._closed or not self.db_path.is_file():
            return
        for uri in (f"file:{self.db_path}?mode=ro", f"file:{self.db_path}?mode=ro&immutable=1"):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
                self.conn = conn
                self._load_quotas()
                return
            except sqlite3.OperationalError:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self.conn = None
                self._quotas = {}

    def _load_quotas(self) -> None:
        if self.conn is None:
            return
        rows = self.conn.execute(
            "SELECT seat, COUNT(*), COALESCE(SUM(LENGTH(CAST(raw_json AS BLOB))), 0) FROM trace_entries GROUP BY seat"
        ).fetchall()
        for seat, cnt, nbytes in rows:
            self._quotas[str(seat)] = [int(cnt), int(nbytes)]

    def seat_usage(self, seat: str) -> tuple[int, int]:
        with self._lock:
            q = self._quotas.get(seat)
            return (q[0], q[1]) if q else (0, 0)

    def append_jsonl(self, seat: str, raw: bytes | str, *, turn: int | None = None, file: str | None = None) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("trace store is read-only")
        if not valid_seat_name(seat):
            raise Refusal("bad_schema", f"invalid seat name {seat!r}")
        safe_file = _validate_err_file(file)
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return {"ok": True, "entries": 0, "bytes": 0}
        now = round(time.time(), 3)
        parsed_rows: list[tuple[str, int, float, str, str, str]] = []
        total_bytes = 0
        for ln in lines:
            try:
                obj = json.loads(ln)
                if not isinstance(obj, dict):
                    obj = {"kind": "raw", "text": str(obj)}
            except ValueError:
                obj = {"kind": "stderr" if safe_file else "raw", "text": ln}
            t_val = int(obj.get("turn", turn or 0))
            ts_val = float(obj.get("ts", now))
            kind_val = str(obj.get("kind") or ("stderr" if safe_file else "msg"))
            idx_text = _extract_text(obj)
            canon = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
            total_bytes += len(canon.encode("utf-8")) + 1
            parsed_rows.append((seat, t_val, ts_val, kind_val, idx_text, canon))

        with self._lock:
            if self._closed:
                raise RuntimeError("trace store is closed")
            q = self._quotas.setdefault(seat, [0, 0])
            if q[0] + len(parsed_rows) > self.max_entries_per_seat or q[1] + total_bytes > self.max_bytes_per_seat:
                raise Refusal("too_large", f"seat {seat} trace quota exceeded", 413)
            dest = (self.root / (f"{seat}.{safe_file}" if safe_file else f"{seat}.jsonl")).resolve()
            if not dest.is_relative_to(self.root.resolve()):
                raise Refusal("bad_schema", "trace path escapes root")
            with dest.open("ab") as f:
                f.write(("".join(r[5] + "\n" for r in parsed_rows)).encode("utf-8"))
            with self.conn:
                cur = self.conn.cursor()
                for row in parsed_rows:
                    cur.execute(
                        "INSERT INTO trace_entries(seat, turn, ts, kind, text, raw_json) VALUES (?, ?, ?, ?, ?, ?)",
                        row,
                    )
                    rid = cur.lastrowid
                    cur.execute(
                        "INSERT INTO trace_fts(rowid, text, seat, kind) VALUES (?, ?, ?, ?)",
                        (rid, row[4], row[0], row[3]),
                    )
            q[0] += len(parsed_rows)
            q[1] += total_bytes
        return {"ok": True, "entries": len(parsed_rows), "bytes": total_bytes}

    def list_seats(self) -> list[str]:
        with self._lock:
            if self.read_only and self.conn is None:
                self._try_open_ro()
            return sorted(self._quotas)

    def search(
        self,
        *,
        q: str | None = None,
        seat: str | None = None,
        kind: str | None = None,
        after: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        lim = min(500, max(1, int(limit)))
        where: list[str] = ["e.id > ?"]
        params: list[Any] = [int(after)]
        if seat:
            where.append("e.seat = ?")
            params.append(seat)
        if kind:
            where.append("e.kind = ?")
            params.append(kind)
        fts_q = _safe_fts_query(q or "")
        if fts_q:
            where.append("trace_fts MATCH ?")
            params.append(fts_q)
            sql = (
                "SELECT e.id, e.seat, e.turn, e.ts, e.kind, e.text, e.raw_json "
                "FROM trace_fts JOIN trace_entries e ON e.id = trace_fts.rowid "
                f"WHERE {' AND '.join(where)} ORDER BY e.id DESC LIMIT ?"
            )
        else:
            sql = (
                "SELECT e.id, e.seat, e.turn, e.ts, e.kind, e.text, e.raw_json "
                f"FROM trace_entries e WHERE {' AND '.join(where)} ORDER BY e.id DESC LIMIT ?"
            )
        params.append(lim + 1)
        with self._lock:
            if self.read_only and self.conn is None:
                self._try_open_ro()
            if self.conn is None:
                return {"items": [], "has_more": False, "seats": []}
            try:
                rows = self.conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return {"items": [], "has_more": False, "seats": self.list_seats()}
        has_more = len(rows) > lim
        items = [
            {
                "id": r[0],
                "seat": r[1],
                "turn": r[2],
                "ts": r[3],
                "kind": r[4],
                "text": r[5],
                "data": json.loads(r[6]),
            }
            for r in rows[:lim]
        ]
        return {"items": items, "has_more": has_more, "seats": self.list_seats()}

    def seat_trace(self, seat: str, *, after: int = 0, limit: int = 1000) -> dict[str, Any]:
        lim = min(2000, max(1, int(limit)))
        with self._lock:
            if self.read_only and self.conn is None:
                self._try_open_ro()
            if self.conn is None:
                return {"seat": seat, "items": [], "has_more": False, "total": 0}
            try:
                total = int(self.conn.execute("SELECT COUNT(*) FROM trace_entries WHERE seat = ?", (seat,)).fetchone()[0])
                rows = self.conn.execute(
                    "SELECT id, seat, turn, ts, kind, text, raw_json FROM trace_entries WHERE seat = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (seat, int(after), lim + 1),
                ).fetchall()
            except sqlite3.OperationalError:
                return {"seat": seat, "items": [], "has_more": False, "total": 0}
        has_more = len(rows) > lim
        items = [
            {"id": r[0], "seat": r[1], "turn": r[2], "ts": r[3], "kind": r[4], "text": r[5], "data": json.loads(r[6])}
            for r in rows[:lim]
        ]
        return {"seat": seat, "items": items, "has_more": has_more, "total": total}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self.conn is not None:
                self.conn.close()
                self.conn = None


def export_trajectories(run_dir: Path, dest_path: Path) -> int:
    """Export per-seat RL trajectories combining events.sqlite, traces/, and optional llm_calls/."""
    run = Path(run_dir)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    events_by_seat: dict[str, list[dict[str, Any]]] = {}
    scores_by_seat: dict[str, list[dict[str, Any]]] = {}
    db = run / "events.sqlite"
    if db.is_file():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for seq, ts, tick, by, kind, on_seq, to_seat, grp, bjson, mjson in conn.execute(
                "SELECT seq,ts,tick,by,kind,on_seq,to_seat,group_name,body_json,meta_json FROM events ORDER BY seq ASC"
            ):
                body = json.loads(bjson)
                meta = json.loads(mjson)
                rec = {"seq": seq, "ts": ts, "tick": tick, "by": by, "kind": kind, "on": on_seq, "to": to_seat, "group": grp, "body": body}
                if meta:
                    rec["meta"] = meta
                if kind.startswith("a."):
                    events_by_seat.setdefault(by, []).append(rec)
                elif kind == "sys.turn.end" and body.get("seat"):
                    events_by_seat.setdefault(body["seat"], []).append(rec)
                elif kind.endswith(".score") or kind == "sys.score":
                    owner = body.get("seat") or body.get("by") or by
                    scores_by_seat.setdefault(owner, []).append(rec)
        finally:
            conn.close()

    traces_dir = run / "traces"
    llm_dir = run / "llm_calls"
    seats = set(events_by_seat) | set(scores_by_seat)
    if traces_dir.is_dir():
        seats |= {p.stem for p in traces_dir.glob("*.jsonl")}
    if llm_dir.is_dir():
        seats |= {p.stem for p in llm_dir.glob("*.jsonl")}

    count = 0
    with dest.open("w", encoding="utf-8") as out:
        for seat in sorted(seats):
            trace_items: list[dict[str, Any]] = []
            tf = traces_dir / f"{seat}.jsonl"
            if tf.is_file():
                for ln in tf.read_text(encoding="utf-8", errors="replace").splitlines():
                    if ln.strip():
                        try:
                            trace_items.append(json.loads(ln))
                        except ValueError:
                            trace_items.append({"kind": "raw", "text": ln})
            llm_items: list[dict[str, Any]] = []
            lf = llm_dir / f"{seat}.jsonl"
            if lf.is_file():
                for ln in lf.read_text(encoding="utf-8", errors="replace").splitlines():
                    if ln.strip():
                        try:
                            llm_items.append(json.loads(ln))
                        except ValueError:
                            pass
            traj = {
                "run_id": run.name,
                "seat": seat,
                "events": events_by_seat.get(seat, []),
                "scores": scores_by_seat.get(seat, []),
                "traces": trace_items,
                "llm_calls": llm_items,
            }
            out.write(json.dumps(traj, separators=(",", ":"), ensure_ascii=False) + "\n")
            count += 1
    return count

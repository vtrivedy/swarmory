"""Pluggable observational TraceSink seam (outside log.jsonl, ignored by replay and cid).

Built-in providers:
- `IndexedJsonlSink` (default): turn/offset-indexed JSONL under `traces/<seat>/` with strict per-seat file/byte caps.
- `SqliteFtsSink`: SQLite FTS5 searchable store under `traces/traces.db` with strict per-seat byte cap.
"""
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Protocol, runtime_checkable

from swarmory.kernel.door import Refusal

TRACE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
MAX_TRACE_FILES = 64
MAX_TRACE_BYTES_PER_SEAT = 4 * 1024 * 1024
MAX_TRACE_ENTRIES_PER_SEAT = 8192


def safe_trace_name(name: str) -> str:
    if type(name) is not str or not TRACE_NAME_RE.match(name) or ".." in name or name.startswith("."):
        raise Refusal("bad_schema", f"invalid trace name {name!r}")
    return name


@runtime_checkable
class TraceSink(Protocol):
    def append(self, seat: str, turn: int, chunk: str, file: str = "session.jsonl") -> int: ...
    def list_seats(self) -> list[str]: ...
    def query(self, seat: str, turn: int | None = None, q: str | None = None, after: int = 0) -> dict: ...


class IndexedJsonlSink:
    """Default turn/offset-indexed JSONL trace sink under `<root>/<seat>/`."""

    def __init__(self, root: Path, max_files: int = MAX_TRACE_FILES,
                 max_bytes_per_seat: int = MAX_TRACE_BYTES_PER_SEAT,
                 max_entries_per_seat: int = MAX_TRACE_ENTRIES_PER_SEAT):
        self.root = Path(root)
        self.max_files = max_files
        self.max_bytes_per_seat = max_bytes_per_seat
        self.max_entries_per_seat = max_entries_per_seat
        self._lock = threading.Lock()

    def append(self, seat: str, turn: int, chunk: str, file: str = "session.jsonl") -> int:
        seat = safe_trace_name(seat)
        fname = safe_trace_name(file)
        if type(chunk) is not str:
            raise Refusal("bad_schema", "trace data must be string")
        raw = chunk.encode("utf-8")
        with self._lock:
            sdir = self.root / seat
            sdir.mkdir(parents=True, exist_ok=True)
            all_files = [f for f in sdir.iterdir() if f.is_file()]
            data_files = [f for f in all_files if f.name != ".index.jsonl"]
            target = sdir / fname
            idx_path = sdir / ".index.jsonl"
            n_entries = sum(1 for _ in idx_path.open("rb")) if idx_path.exists() else 0
            rec_preview = {"seq": n_entries + 1, "turn": int(turn), "file": fname,
                           "offset": target.stat().st_size if target.exists() else 0,
                           "length": len(raw), "at": round(time.time(), 3)}
            rec_line = (json.dumps(rec_preview, separators=(",", ":")) + "\n").encode("utf-8")
            used = sum(f.stat().st_size for f in all_files)
            if ((not target.exists() and len(data_files) >= self.max_files)
                    or n_entries >= self.max_entries_per_seat
                    or (used + len(raw) + len(rec_line) > self.max_bytes_per_seat)):
                raise Refusal("too_large", "seat trace storage cap exceeded", 413)
            with target.open("ab") as tf:
                tf.write(raw)
            with idx_path.open("ab") as ix:
                ix.write(rec_line)
            return len(raw)

    def list_seats(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir())

    def query(self, seat: str, turn: int | None = None, q: str | None = None, after: int = 0) -> dict:
        seat = safe_trace_name(seat)
        sdir = self.root / seat
        if not sdir.is_dir():
            return {"seat": seat, "files": {}, "entries": []}
        files = {f.name: f.read_text(errors="replace")[-65536:]
                 for f in sorted(sdir.iterdir()) if f.is_file() and f.name != ".index.jsonl"}
        idx_path = sdir / ".index.jsonl"
        entries = []
        needle = q.lower() if q else None
        if idx_path.is_file():
            for ln in idx_path.read_text(errors="replace").splitlines():
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                if rec["seq"] <= after:
                    continue
                if turn is not None and rec["turn"] != turn:
                    continue
                fp = sdir / rec["file"]
                if not fp.is_file():
                    continue
                with fp.open("rb") as f:
                    f.seek(rec["offset"])
                    txt = f.read(rec["length"]).decode("utf-8", errors="replace")
                if needle and needle not in txt.lower():
                    continue
                entries.append({"seq": rec["seq"], "turn": rec["turn"], "file": rec["file"], "text": txt})
        elif files:
            for i, (fn, txt) in enumerate(files.items(), 1):
                if i <= after or (needle and needle not in txt.lower()):
                    continue
                entries.append({"seq": i, "turn": 0, "file": fn, "text": txt})
        return {"seat": seat, "files": files, "entries": entries}


class SqliteFtsSink:
    """Searchable SQLite FTS5 trace sink under `<root>/traces.db` with per-seat byte cap."""

    def __init__(self, root: Path, max_bytes_per_seat: int = MAX_TRACE_BYTES_PER_SEAT,
                 max_entries_per_seat: int = MAX_TRACE_ENTRIES_PER_SEAT):
        self.root = Path(root)
        self.db_path = self.root / "traces.db"
        self.max_bytes_per_seat = max_bytes_per_seat
        self.max_entries_per_seat = max_entries_per_seat
        self._lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS traces_meta ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, seat TEXT NOT NULL, turn INTEGER NOT NULL, "
            "file TEXT NOT NULL, text TEXT NOT NULL, nbytes INTEGER NOT NULL, at REAL NOT NULL)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_traces_seat ON traces_meta(seat, turn, id)")
        self._conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS traces_fts USING fts5(text, content='traces_meta', content_rowid='id')")
        self._conn.commit()

    def append(self, seat: str, turn: int, chunk: str, file: str = "session.jsonl") -> int:
        seat = safe_trace_name(seat)
        fname = safe_trace_name(file)
        if type(chunk) is not str:
            raise Refusal("bad_schema", "trace data must be string")
        nbytes = len(chunk.encode("utf-8"))
        with self._lock:
            cnt, used = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(nbytes), 0) FROM traces_meta WHERE seat = ?", (seat,)
            ).fetchone()
            if cnt >= self.max_entries_per_seat or used + nbytes > self.max_bytes_per_seat:
                raise Refusal("too_large", "seat trace storage cap exceeded", 413)
            cur = self._conn.execute(
                "INSERT INTO traces_meta(seat, turn, file, text, nbytes, at) VALUES (?, ?, ?, ?, ?, ?)",
                (seat, int(turn), fname, chunk, nbytes, round(time.time(), 3)),
            )
            self._conn.execute("INSERT INTO traces_fts(rowid, text) VALUES (?, ?)", (cur.lastrowid, chunk))
            self._conn.commit()
            return nbytes

    def list_seats(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT seat FROM traces_meta ORDER BY seat").fetchall()
            return [r[0] for r in rows]

    def query(self, seat: str, turn: int | None = None, q: str | None = None, after: int = 0) -> dict:
        seat = safe_trace_name(seat)
        with self._lock:
            params: list = [seat, int(after)]
            if q:
                sql = (
                    "SELECT m.id, m.turn, m.file, m.text FROM traces_meta m "
                    "JOIN traces_fts f ON m.id = f.rowid WHERE m.seat = ? AND m.id > ? "
                )
                if turn is not None:
                    sql += "AND m.turn = ? "
                    params.append(int(turn))
                sql += "AND traces_fts MATCH ? ORDER BY m.id"
                try:
                    rows = self._conn.execute(sql, [*params, q]).fetchall()
                except sqlite3.OperationalError:
                    # Fallback to literal substring if query contains FTS punctuation
                    sql2 = "SELECT id, turn, file, text FROM traces_meta WHERE seat = ? AND id > ? "
                    p2: list = [seat, int(after)]
                    if turn is not None:
                        sql2 += "AND turn = ? "
                        p2.append(int(turn))
                    sql2 += "AND lower(text) LIKE ? ORDER BY id"
                    rows = self._conn.execute(sql2, [*p2, f"%{q.lower()}%"]).fetchall()
            else:
                sql = "SELECT id, turn, file, text FROM traces_meta WHERE seat = ? AND id > ? "
                if turn is not None:
                    sql += "AND turn = ? "
                    params.append(int(turn))
                sql += "ORDER BY id"
                rows = self._conn.execute(sql, params).fetchall()
        entries = [{"seq": r[0], "turn": r[1], "file": r[2], "text": r[3]} for r in rows]
        files: dict[str, str] = {}
        for e in entries:
            files[e["file"]] = (files.get(e["file"], "") + e["text"])[-65536:]
        return {"seat": seat, "files": files, "entries": entries}

    def close(self):
        with self._lock:
            self._conn.close()


def make_trace_sink(run_folder: Path, kind: str = None) -> TraceSink:
    root = Path(run_folder) / "traces"
    chosen = (kind or os.environ.get("SWARMORY_TRACE_SINK") or "").strip().lower()
    if not chosen and (root / "traces.db").is_file():
        chosen = "sqlite"
    if chosen in ("sqlite", "sqlite_fts", "fts"):
        return SqliteFtsSink(root)
    return IndexedJsonlSink(root)

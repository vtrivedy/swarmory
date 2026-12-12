"""Local SQLite WAL event log with topic cursor index, read-only replay, and JSONL export/import."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterator


class AlreadyLocked(Exception):
    """Raised when another Runtime instance already holds the run folder lock."""


class KeyMismatch(Exception):
    """Raised when an idempotency key is reused with a different payload."""


_COLS = "seq,ts,tick,by,kind,key,on_seq,to_agent,team,body_json,meta_json"


def payload_hash(to: str | None, on: int | None, body: dict[str, Any]) -> str:
    """Stable SHA-256 hash of an event's idempotency-checked payload."""
    encoded = json.dumps({"to": to, "on": on, "body": body}, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class Event:
    """One immutable record in the append-only run log."""

    seq: int
    ts: float
    tick: int
    by: str
    kind: str
    key: str
    on: int | None
    to: str | None
    team: str | None
    body: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def result(self) -> dict[str, Any]:
        """Decisions made by the coordinator when accepting an action."""
        return self.meta.get("result", {})

    def to_dict(self, *, include_meta: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "seq": self.seq,
            "ts": self.ts,
            "tick": self.tick,
            "by": self.by,
            "kind": self.kind,
            "key": self.key,
            "on": self.on,
            "to": self.to,
            "team": self.team,
            "body": self.body,
        }
        if include_meta and self.meta:
            out["meta"] = self.meta
        if self.result:
            out["result"] = self.result
        return out


def _row_to_event(row: tuple[Any, ...]) -> Event:
    return Event(*row[:9], json.loads(row[9]), json.loads(row[10]))


def connect_sqlite_ro(path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open SQLite read-only, falling back to `immutable=1` when the parent directory is read-only (WAL -shm)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=check_same_thread)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn.close()
        return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, check_same_thread=check_same_thread)


class EventLog:
    """Append-only SQLite WAL event store with an indexed `(topic, event_seq)` delivery table."""

    def __init__(self, path: Path, lock_path: Path | None = None, *, read_only: bool = False):
        self.path = Path(path)
        self.read_only = bool(read_only)
        self.lock = threading.RLock()
        self._closed = False
        self._lock_file: Any = None
        self._batch_depth = 0

        if self.read_only:
            if not self.path.is_file():
                raise FileNotFoundError(f"missing {self.path}")
            self.conn = connect_sqlite_ro(self.path, check_same_thread=False)
            try:
                self._last_seq = int(self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
            except sqlite3.OperationalError:
                self._last_seq = 0
            return

        lp = Path(lock_path) if lock_path else self.path.parent / "server.lock"
        lp.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = lp.open("a+")
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            self._lock_file = None
            raise AlreadyLocked(f"another runtime owns {self.path.parent}") from None

        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000", "temp_store=MEMORY"):
            self.conn.execute(f"PRAGMA {pragma}")

        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY,
                ts REAL NOT NULL,
                tick INTEGER NOT NULL,
                by TEXT NOT NULL,
                kind TEXT NOT NULL,
                key TEXT NOT NULL,
                on_seq INTEGER,
                to_agent TEXT,
                team TEXT,
                body_json TEXT NOT NULL,
                meta_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                UNIQUE(by, kind, key)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_topics (
                topic TEXT NOT NULL,
                event_seq INTEGER NOT NULL,
                PRIMARY KEY(topic, event_seq)
            ) WITHOUT ROWID
            """
        )
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS event_routes (
                seq INTEGER PRIMARY KEY,
                root INTEGER NOT NULL,
                wakes TEXT NOT NULL
            )"""
        )
        self.conn.commit()
        self._last_seq = int(self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

    @contextlib.contextmanager
    def batch(self) -> Iterator[None]:
        """Group multiple appends and topic writes into a single SQLite transaction."""
        if self.read_only:
            raise PermissionError("event log is read-only")
        with self.lock:
            is_outer = self._batch_depth == 0
            prev_seq = self._last_seq
            self._batch_depth += 1
            try:
                if is_outer:
                    with self.conn:
                        yield
                else:
                    yield
            except BaseException:
                if is_outer:
                    self._last_seq = prev_seq
                raise
            finally:
                self._batch_depth -= 1

    def last_seq(self) -> int:
        return self._last_seq

    def has_topics(self) -> bool:
        with self.lock:
            try:
                return self.conn.execute("SELECT 1 FROM event_topics LIMIT 1").fetchone() is not None
            except sqlite3.OperationalError:
                return False

    def get(self, seq: int) -> Event | None:
        with self.lock:
            row = self.conn.execute(f"SELECT {_COLS} FROM events WHERE seq=?", (seq,)).fetchone()
            return _row_to_event(row) if row else None

    def find_key(self, by: str, kind: str, key: str) -> tuple[Event, str] | None:
        with self.lock:
            row = self.conn.execute(
                f"SELECT {_COLS}, payload_hash FROM events WHERE by=? AND kind=? AND key=?",
                (by, kind, key),
            ).fetchone()
            return (_row_to_event(row[:11]), row[11]) if row else None

    def append(
        self,
        by: str,
        kind: str,
        body: dict[str, Any],
        *,
        key: str | None = None,
        tick: int = 0,
        on: int | None = None,
        to: str | None = None,
        team: str | None = None,
        meta: dict[str, Any] | None = None,
        ts: float | None = None,
    ) -> tuple[Event, bool]:
        """Append an event idempotently. Returns `(event, inserted)`."""
        if self.read_only:
            raise PermissionError("event log is read-only")
        with self.lock:
            if self._closed:
                raise RuntimeError("event log is closed")
            clean_body = dict(body)
            clean_meta = dict(meta) if meta else {}
            digest = payload_hash(to, on, clean_body)
            event_key = f"#auto:{self._last_seq + 1}" if key is None else str(key)

            existing = self.find_key(by, kind, event_key)
            if existing is not None:
                if existing[1] != digest:
                    raise KeyMismatch(f"key mismatch: ({by}, {kind}, {event_key})")
                return existing[0], False

            seq = self._last_seq + 1
            now = round(time.time(), 6) if ts is None else float(ts)
            row = (
                seq,
                now,
                int(tick),
                by,
                kind,
                event_key,
                on,
                to,
                team,
                json.dumps(clean_body, sort_keys=True, separators=(",", ":")),
                json.dumps(clean_meta, sort_keys=True, separators=(",", ":")),
                digest,
            )
            if self._batch_depth:
                self.conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
            else:
                with self.conn:
                    self.conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
            self._last_seq = seq
            return Event(seq, now, int(tick), by, kind, event_key, on, to, team, clean_body, clean_meta), True

    def add_topics(self, rows: list[tuple[str, int]]) -> None:
        """Index `(topic, event_seq)` rows for global cursor-based delivery."""
        if self.read_only:
            raise PermissionError("event log is read-only")
        if not rows:
            return
        with self.lock:
            sql = "INSERT OR IGNORE INTO event_topics(topic, event_seq) VALUES (?,?)"
            if self._batch_depth:
                self.conn.executemany(sql, rows)
            else:
                with self.conn:
                    self.conn.executemany(sql, rows)

    def last_routed(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM event_routes").fetchone()[0]

    def record_route(self, seq: int, root: int, topics: list[str], wakes: set[str]) -> None:
        """Save the original audience and wake decision in the append transaction."""
        with self.batch():
            self.add_topics([(topic, seq) for topic in topics])
            self.conn.execute("INSERT INTO event_routes VALUES (?, ?, ?)", (seq, root, json.dumps(sorted(wakes))))

    def wake_targets(self, seqs: list[int]) -> dict[int, set[str]]:
        if not seqs:
            return {}
        sql = "SELECT seq, wakes FROM event_routes WHERE seq IN (" + ",".join("?" for _ in seqs) + ")"
        with self.lock:
            return {seq: set(json.loads(names)) for seq, names in self.conn.execute(sql, seqs)}

    def topic_head(self, topics: tuple[str, ...]) -> int:
        """Last visible sequence. Use one indexed seek per delivery topic."""
        with self.lock:
            return max((int(self.conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) FROM event_topics WHERE topic=?", (topic,)
            ).fetchone()[0]) for topic in topics), default=0)

    def query_topics(self, topics: tuple[str, ...], after: int = 0, limit: int = 50) -> tuple[list[Event], int, bool]:
        """Return `(events, next_cursor, has_more)` across the given topics strictly after global `after`."""
        if not topics or limit <= 0:
            return [], after, False
        ecols = ",".join(f"e.{col}" for col in _COLS.split(","))
        placeholders = ",".join("?" for _ in topics)
        sql = (
            f"SELECT DISTINCT {ecols} "
            f"FROM event_topics t JOIN events e ON e.seq = t.event_seq "
            f"WHERE t.topic IN ({placeholders}) AND t.event_seq > ? "
            f"ORDER BY e.seq ASC LIMIT ?"
        )
        with self.lock:
            rows = self.conn.execute(sql, (*topics, int(after), int(limit) + 1)).fetchall()
        page = [_row_to_event(r) for r in rows[:limit]]
        next_cursor = max(after, page[-1].seq) if page else after
        return page, next_cursor, len(rows) > limit

    def iter_events(self, after: int = 0, limit: int | None = None) -> list[Event]:
        sql = f"SELECT {_COLS} FROM events WHERE seq > ? ORDER BY seq ASC"
        params: tuple[int, ...] = (int(after),)
        if limit is not None:
            sql += " LIMIT ?"
            params = (int(after), int(limit))
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]

    def export_jsonl(self, dest_path: Path) -> int:
        dest = Path(dest_path)
        events = self.iter_events()
        dest.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(ev.to_dict(include_meta=True), sort_keys=True, separators=(",", ":")) + "\n" for ev in events]
        dest.write_text("".join(lines), encoding="utf-8")
        return len(events)

    def import_jsonl(self, src_path: Path) -> int:
        if self.read_only:
            raise PermissionError("event log is read-only")
        inserted = 0
        for line in Path(src_path).read_text(encoding="utf-8").splitlines():
            raw = line.strip()
            if not raw:
                continue
            d = json.loads(raw)
            _, ok = self.append(
                d["by"],
                d["kind"],
                d["body"],
                key=d["key"],
                tick=d["tick"],
                on=d.get("on"),
                to=d.get("to"),
                team=d.get("team"),
                meta=d.get("meta"),
                ts=d.get("ts"),
            )
            if ok:
                inserted += 1
        return inserted

    def close(self) -> None:
        with self.lock:
            if self._closed:
                return
            self._closed = True
            self.conn.close()
            if self._lock_file is not None:
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
                self._lock_file = None

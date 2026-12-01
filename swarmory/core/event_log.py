"""Local NVMe SQLite WAL event log with topic cursor index, atomic backup, and JSONL export/import."""
from dataclasses import dataclass, field
import contextlib, fcntl, hashlib, json, os, sqlite3, threading, time
from pathlib import Path
from typing import Any

class AlreadyLocked(Exception): pass
class KeyMismatch(Exception): pass
_COLS = "seq,ts,tick,by,kind,key,on_seq,to_seat,group_name,body_json,meta_json"
payload_hash = lambda to, on, body: hashlib.sha256(json.dumps({"to": to, "on": on, "body": body}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

@dataclass(frozen=True, slots=True)
class Event:
    seq: int
    ts: float
    tick: int
    by: str
    kind: str
    key: str
    on: int | None
    to: str | None
    group: str | None
    body: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)
    def to_dict(self, *, include_meta: bool = True) -> dict[str, Any]:
        d = {"seq": self.seq, "ts": self.ts, "tick": self.tick, "by": self.by, "kind": self.kind, "key": self.key, "on": self.on, "to": self.to, "group": self.group, "body": self.body}
        return {**d, "meta": self.meta} if (include_meta and self.meta) else d

_row = lambda r: Event(*r[:9], json.loads(r[9]), json.loads(r[10]))

class EventLog:
    def __init__(self, path: Path, lock_path: Path | None = None):
        self.path, self.lock, self._closed = Path(path), threading.RLock(), False
        lp = Path(lock_path) if lock_path else self.path.parent / "server.lock"
        lp.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = lp.open("a+")
        try: fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise AlreadyLocked(f"another runtime owns {self.path.parent}") from None
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        for p in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000", "temp_store=MEMORY"): self.conn.execute(f"PRAGMA {p}")
        self.conn.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, ts REAL NOT NULL, tick INTEGER NOT NULL, by TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, on_seq INTEGER, to_seat TEXT, group_name TEXT, body_json TEXT NOT NULL, meta_json TEXT NOT NULL, payload_hash TEXT NOT NULL, UNIQUE(by, kind, key))")
        self.conn.execute("CREATE TABLE IF NOT EXISTS event_topics (topic TEXT NOT NULL, visible_seq INTEGER NOT NULL, event_seq INTEGER NOT NULL, PRIMARY KEY(topic, visible_seq, event_seq)) WITHOUT ROWID")
        self.conn.commit()
        self._last_seq, self._batch_depth = int(self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]), 0
    @contextlib.contextmanager
    def batch(self):
        with self.lock:
            outer, prev_seq = self._batch_depth == 0, self._last_seq
            self._batch_depth += 1
            try:
                if outer:
                    with self.conn: yield
                else: yield
            except BaseException:
                if outer: self._last_seq = prev_seq
                raise
            finally: self._batch_depth -= 1
    def last_seq(self) -> int: return self._last_seq
    def has_topics(self) -> bool:
        with self.lock: return self.conn.execute("SELECT 1 FROM event_topics LIMIT 1").fetchone() is not None
    def get(self, seq: int) -> Event | None:
        with self.lock: return _row(r) if (r := self.conn.execute(f"SELECT {_COLS} FROM events WHERE seq=?", (seq,)).fetchone()) else None
    def find_key(self, by: str, kind: str, key: str) -> tuple[Event, str] | None:
        with self.lock: return (_row(r[:11]), r[11]) if (r := self.conn.execute(f"SELECT {_COLS},payload_hash FROM events WHERE by=? AND kind=? AND key=?", (by, kind, key)).fetchone()) else None
    def append(self, by: str, kind: str, body: dict[str, Any], *, key: str | None = None, tick: int = 0, on: int | None = None,
               to: str | None = None, group: str | None = None, meta: dict[str, Any] | None = None, ts: float | None = None) -> tuple[Event, bool]:
        with self.lock:
            if self._closed: raise RuntimeError("event log is closed")
            cbody, cmeta = dict(body), (dict(meta) if meta else {})
            h, k = payload_hash(to, on, cbody), (f"#auto:{self._last_seq + 1}" if key is None else str(key))
            if ex := self.find_key(by, kind, k):
                if ex[1] != h: raise KeyMismatch(f"key mismatch: ({by}, {kind}, {k})")
                return ex[0], False
            seq, now = self._last_seq + 1, (round(time.time(), 6) if ts is None else float(ts))
            row = (seq, now, int(tick), by, kind, k, on, to, group, json.dumps(cbody, sort_keys=True, separators=(",", ":")), json.dumps(cmeta, sort_keys=True, separators=(",", ":")), h)
            if self._batch_depth: self.conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
            else:
                with self.conn: self.conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
            self._last_seq = seq
            return Event(seq, now, int(tick), by, kind, k, on, to, group, cbody, cmeta), True
    def add_topics(self, rows: list[tuple[str, int, int]]) -> None:
        if rows:
            with self.lock:
                if self._batch_depth: self.conn.executemany("INSERT OR IGNORE INTO event_topics(topic,visible_seq,event_seq) VALUES (?,?,?)", rows)
                else:
                    with self.conn: self.conn.executemany("INSERT OR IGNORE INTO event_topics(topic,visible_seq,event_seq) VALUES (?,?,?)", rows)
    def query_topics(self, topics: tuple[str, ...], after: int = 0, limit: int = 50) -> tuple[list[Event], int, bool]:
        if not topics or limit <= 0: return [], after, False
        ecols = ",".join("e." + c for c in _COLS.split(","))
        sql = f"SELECT MIN(t.visible_seq) AS vseq, {ecols} FROM event_topics t JOIN events e ON e.seq=t.event_seq WHERE t.topic IN ({','.join('?' for _ in topics)}) AND t.visible_seq>? GROUP BY e.seq ORDER BY vseq ASC, e.seq ASC LIMIT ?"
        with self.lock: rows = self.conn.execute(sql, (*topics, int(after), int(limit) + 1)).fetchall()
        page = rows[:limit]
        return [_row(r[1:]) for r in page], (max(after, int(page[-1][0])) if page else after), len(rows) > limit
    def iter_events(self, after: int = 0, limit: int | None = None) -> list[Event]:
        sql = f"SELECT {_COLS} FROM events WHERE seq>? ORDER BY seq ASC" + ("" if limit is None else " LIMIT ?")
        with self.lock: return [_row(r) for r in self.conn.execute(sql, (int(after),) if limit is None else (int(after), int(limit))).fetchall()]
    def backup_to(self, dest_path: Path) -> Path:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        dst = sqlite3.connect(str(tmp))
        try:
            with self.lock: self.conn.backup(dst)
        finally: dst.close()
        os.replace(tmp, dest)
        return dest
    def export_jsonl(self, dest_path: Path) -> int:
        dest, evs = Path(dest_path), self.iter_events()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("".join(json.dumps(ev.to_dict(include_meta=True), sort_keys=True, separators=(",", ":")) + "\n" for ev in evs), encoding="utf-8")
        return len(evs)
    def import_jsonl(self, src_path: Path) -> int:
        return sum(int(self.append(d["by"], d["kind"], d["body"], key=d["key"], tick=d["tick"], on=d.get("on"), to=d.get("to"), group=d.get("group"), meta=d.get("meta"), ts=d.get("ts"))[1])
                   for line in Path(src_path).read_text(encoding="utf-8").splitlines() if (raw := line.strip()) and (d := json.loads(raw)))
    def close(self) -> None:
        with self.lock:
            if self._closed: return
            self._closed = True
            self.conn.close()
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()

"""Append-only Fact log with flock exclusion, torn-tail truncate, payload-hashed keys, and group-commit F_FULLFSYNC."""
import fcntl
import hashlib
import json
import os
import queue
import threading
import time
from pathlib import Path

F_FULLFSYNC = getattr(fcntl, "F_FULLFSYNC", None)


class AlreadyLocked(Exception):
    pass


class KeyMismatch(Exception):
    pass


def payload_hash(to, on, body) -> str:
    return hashlib.sha256(json.dumps({"to": to, "on": on, "body": body}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def full_fsync(fd: int):
    if F_FULLFSYNC is not None:
        try:
            fcntl.fcntl(fd, F_FULLFSYNC); return
        except OSError:
            pass
    os.fsync(fd)


class Log:
    def __init__(self, path: Path, lock_path: Path = None):
        self.path, self.events, self.keys, self.cond = path, [], {}, threading.Condition()
        lp = lock_path or path.parent / "server.lock"
        lp.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = lp.open("a+")
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise AlreadyLocked(f"another kernel owns {path.parent}") from None
        if path.exists():
            good = 0
            with path.open("rb") as f:
                while (raw := f.readline()) and raw.endswith(b"\n"):
                    try:
                        ev = json.loads(raw)
                        if type(ev) is not dict or ev.get("seq") != len(self.events) + 1:
                            break
                        self._index(ev)
                    except (json.JSONDecodeError, UnicodeDecodeError, KeyError):
                        break
                    good = f.tell()
            if path.stat().st_size != good:
                os.truncate(path, good)
                with path.open("r+b") as f:
                    full_fsync(f.fileno())
        self.file, self._q, self._closed = path.open("a"), queue.Queue(), False
        self._writer = threading.Thread(target=self._loop, daemon=True)
        self._writer.start()

    def _index(self, ev: dict):
        self.events.append(ev)
        self.keys[ev["by"], ev["kind"], ev["key"]] = (ev, payload_hash(ev["to"], ev["on"], ev["body"]))

    def _loop(self):
        while (first := self._q.get()) is not None:
            batch, stop = [first], False
            while not self._q.empty():
                if (nxt := self._q.get_nowait()) is None:
                    stop = True; break
                batch.append(nxt)
            try:
                pending, lines, next_seq, seen = [], [], len(self.events) + 1, dict(self.keys)
                for items, _, box in batch:
                    evs, new, ls, rseen, seq = [], [], [], dict(seen), next_seq
                    try:
                        for by, kind, body, key, tick, on, to, group in items:
                            k, h = (f"#auto:{seq}" if key is None else str(key)), payload_hash(to, on, body)
                            if (prev := rseen.get((by, kind, k))) is not None:
                                if prev[1] != h:
                                    raise KeyMismatch(f"key mismatch: ({by}, {kind}, {k})")
                                evs.append(prev[0]); continue
                            ev = {"seq": seq, "tick": int(tick), "by": by, "kind": kind, "key": k,
                                  "on": on, "to": to, "group": group, "body": dict(body)}
                            rseen[by, kind, k] = (ev, h); evs.append(ev); new.append(ev)
                            ls.append(json.dumps(ev, separators=(",", ":")) + "\n"); seq += 1
                    except Exception as err:
                        box[1] = err; continue
                    seen, next_seq, box[0] = rseen, seq, evs
                    pending.extend(new); lines.extend(ls)
                if lines:
                    try:
                        self.file.write("".join(lines)); self.file.flush(); full_fsync(self.file.fileno())
                    except Exception as err:
                        for _, _, box in batch:
                            if box[1] is None:
                                box[0], box[1] = None, err
                    else:
                        with self.cond:
                            for ev in pending:
                                self._index(ev)
                            self.cond.notify_all()
            finally:
                for _, done, _ in batch:
                    done.set()
            if stop:
                return

    def append_batch(self, items: list) -> list:
        if self._closed:
            raise RuntimeError("log is closed")
        done, box = threading.Event(), [None, None]
        self._q.put((items, done, box)); done.wait()
        if box[1] is not None:
            raise box[1]
        return box[0]

    def append(self, by: str, kind: str, body: dict, key: str = None, tick: int = 0,
               on: int = None, to: str = None, group: str = None) -> dict:
        return self.append_batch([(by, kind, body, key, tick, on, to, group)])[0]

    def read(self, after: int, visible, wait: float = 0, most: int = 2000) -> list:
        end = time.monotonic() + wait
        with self.cond:
            while True:
                out = [e for e in self.events[after:] if visible(e)][:most]
                if out or (left := end - time.monotonic()) <= 0:
                    return out
                self.cond.wait(left)

    def close(self):
        if not self._closed:
            self._closed = True; self._q.put(None); self._writer.join(timeout=5)
            self.file.close(); fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN); self._lock_file.close()

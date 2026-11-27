"""Append-only JSON-lines log with keyed idempotency and in-place torn-tail truncation."""
import json
import os
import threading
import time
from pathlib import Path

STAMPS = ("seq", "at", "by", "topic", "key")


class Log:
    def __init__(self, path: Path):
        self.path, self.events, self.keys, self.cond = path, [], {}, threading.Condition()
        if path.exists():
            good = 0
            with path.open("rb") as f:
                while (raw := f.readline()) and raw.endswith(b"\n"):
                    try:
                        self._index(json.loads(raw))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        break
                    good = f.tell()
            if path.stat().st_size != good:
                os.truncate(path, good)
        self.file = path.open("a")

    def _index(self, ev: dict):
        self.events.append(ev)
        if "key" in ev:
            self.keys[ev["by"], ev["key"]] = ev

    def append(self, by: str, topic: str, body: dict, key: str = None) -> dict:
        with self.cond:
            if key is not None and (by, key) in self.keys:
                return self.keys[by, key]
            ev = {"seq": len(self.events) + 1, "at": round(time.time(), 3), "by": by, "topic": topic,
                  **({"key": key} if key is not None else {}),
                  **{k: v for k, v in body.items() if k not in STAMPS}}
            self.file.write(json.dumps(ev) + "\n")
            self.file.flush()
            self._index(ev)
            self.cond.notify_all()
            return ev

    def read(self, after: int, visible, prefixes=(), wait: float = 0, most: int = 2000) -> list:
        prefixes, end = tuple(prefixes), time.monotonic() + wait
        with self.cond:
            while True:
                out = [e for e in self.events[after:] if visible(e["topic"])
                       and (not prefixes or e["topic"].startswith(prefixes))][:most]
                if out or (left := end - time.monotonic()) <= 0:
                    return out
                self.cond.wait(left)

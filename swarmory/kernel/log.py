"""The log: one append-only JSON-lines file, the only truth of a run. The kernel stamps seq, at, by and topic. An
append with `expect` succeeds only if the topic's last seq is still that value (compare-and-set). An append with a
`key` its author used before returns the first event instead of writing a second, so a retried step has one effect."""
import json
import threading
import time
from pathlib import Path

STAMPS = ("seq", "at", "by", "topic", "key")


class Conflict(Exception):
    pass


class Log:
    def __init__(self, path: Path):
        self.path, self.events, self.last, self.keys = path, [], {}, {}
        self.cond = threading.Condition()
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    self._index(json.loads(line))
                except json.JSONDecodeError:
                    break
            path.write_text("".join(json.dumps(e) + "\n" for e in self.events))
        self.file = path.open("a")

    def _index(self, ev: dict):
        self.events.append(ev)
        self.last[ev["topic"]] = ev["seq"]
        if "key" in ev:
            self.keys[ev["by"], ev["key"]] = ev

    def append(self, by: str, topic: str, body: dict, expect: int = None, key: str = None) -> dict:
        with self.cond:
            if key is not None and (by, key) in self.keys:
                return self.keys[by, key]
            if expect is not None and self.last.get(topic, 0) != expect:
                raise Conflict(f"{topic} is at {self.last.get(topic, 0)}, not {expect}")
            ev = {"seq": len(self.events) + 1, "at": round(time.time(), 3), "by": by, "topic": topic,
                  **({"key": key} if key is not None else {}),
                  **{k: v for k, v in body.items() if k not in STAMPS}}
            self.file.write(json.dumps(ev) + "\n")
            self.file.flush()
            self._index(ev)
            self.cond.notify_all()
            return ev

    def read(self, after: int, visible, prefixes=(), wait: float = 0, most: int = 2000) -> list:
        prefixes = tuple(prefixes)
        end = time.monotonic() + wait
        with self.cond:
            while True:
                out = [e for e in self.events[after:] if visible(e["topic"])
                       and (not prefixes or e["topic"].startswith(prefixes))][:most]
                left = end - time.monotonic()
                if out or left <= 0:
                    return out
                self.cond.wait(left)

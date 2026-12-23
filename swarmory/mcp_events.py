"""MCP Events (2026-07-28). Cursors point into the existing run log, never a second queue."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import time
from typing import Any

EXTENSION = "io.modelcontextprotocol/events"
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
FILTERS = {
    "kinds": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 64,
              "description": "Exact event kinds, for example git.merged and git.merge_failed."},
    "on": {"type": "integer", "minimum": 1, "description": "Only replies to this action sequence."},
}
QUIET = frozenset({"sys.tick", "sys.deliver", "sys.heartbeat", "sys.turn.end", "budget.charge"})
Read = Callable[[int, int], tuple[list[dict[str, Any]], int]]


def descriptor(name: str, *, operator: bool) -> dict[str, Any]:
    props = {"run": {"type": "string", "description": "Run directory."}} if operator else {}
    return {
        "name": name,
        "description": ("Committed run events" if operator else "Events visible to this worker")
                       + ". Omits ticks, deliveries, heartbeats, turn ends and charges unless requested in kinds.",
        "delivery": ["poll", "push"],
        "inputSchema": {"type": "object", "properties": {**props, **FILTERS},
                        "required": list(props), "additionalProperties": False},
        "payloadSchema": {"type": "object", "required": ["seq", "kind", "by", "body"],
                          "properties": {"seq": {"type": "integer"}, "kind": {"type": "string"},
                                         "by": {"type": "string"}, "body": {"type": "object"}}},
    }


def integer(value: Any, field: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


@dataclass
class Page:
    events: list[dict[str, Any]]
    start: int
    cursor: int
    head: int
    truncated: bool = False
    floor: float | None = None

    @property
    def more(self) -> bool:
        return self.cursor < self.head


class Feed:
    """One bounded scan. A partial page acknowledges only rows it actually consumed."""

    def __init__(self, name: str, run_id: str, read: Read, *, kinds: list[str] | None = None,
                 on: int | None = None, scope: str = ""):
        if kinds is not None and (not isinstance(kinds, list) or not 1 <= len(kinds) <= 64
                                  or any(not isinstance(k, str) or not k for k in kinds)):
            raise ValueError("kinds must be a nonempty list of up to 64 strings")
        self.kinds = set(kinds or ())
        self.on = integer(on, "on", 1) if on is not None else None
        self.name, self.run_id, self.read = name, run_id, read
        key = json.dumps([name, run_id, scope, sorted(self.kinds), self.on])
        self.prefix = hashlib.blake2s(key.encode(), digest_size=12).hexdigest() + "."

    def cursor(self, seq: int) -> str:
        return self.prefix + str(seq)

    def resume(self, params: dict[str, Any]) -> Page:
        value, age = params.get("cursor"), params.get("maxAgeMs")
        if age is not None:
            integer(age, "maxAgeMs")
        limit = integer(params.get("maxEvents", 100), "maxEvents", 1)
        if value is None:
            _, head = self.read(0, 1)
            return Page([], head, head, head)
        if not isinstance(value, str) or not value.startswith(self.prefix) or not value[len(self.prefix):].isdigit():
            raise ValueError("cursor does not belong to this subscription")
        floor = time.time() - age / 1000 if age is not None else None
        return self.page(integer(int(value[len(self.prefix):]), "cursor"), limit, floor=floor)

    def page(self, after: int, limit: int, *, floor: float | None = None, quiet: bool = True) -> Page:
        rows, head = self.read(after, 512)
        if after > head:
            return Page([], head, head, head, truncated=True)
        page = Page([], after, after, head, floor=floor)
        for row in rows:
            if floor is not None and row["ts"] < floor:
                page.truncated = True
                if not page.events:
                    page.start = row["seq"]
            elif ((row["kind"] in self.kinds if self.kinds else not quiet or row["kind"] not in QUIET)
                  and (self.on is None or row.get("on") == self.on)):
                if len(page.events) >= limit:
                    break
                page.events.append(self._data(row))
            page.cursor = row["seq"]
        return page

    def _data(self, row: dict[str, Any]) -> dict[str, Any]:
        data = {k: v for k, v in row.items() if k != "meta"}
        if row["kind"] == "sys.boot":
            data["body"] = {"run_id": self.run_id}
        elif row["kind"] == "op.add":
            agent = row["body"]["agent"]
            public = ("name", "team", "teams", "model", "harness", "role", "actions", "git_access")
            data["body"] = {"agent": {k: agent[k] for k in public if k in agent}}
        return data

    def occurrence(self, data: dict[str, Any]) -> dict[str, Any]:
        ts = datetime.fromtimestamp(data["ts"], timezone.utc).isoformat().replace("+00:00", "Z")
        return {"name": self.name, "eventId": f"{self.run_id}:{data['seq']}", "timestamp": ts, "data": data}

    def poll(self, params: dict[str, Any]) -> dict[str, Any]:
        page = self.resume(params)
        return {
            "resultType": "complete", "events": [self.occurrence(e) for e in page.events],
            "cursor": self.cursor(page.cursor), "truncated": page.truncated,
            "hasMore": page.more, "nextPollMs": 1000,
        }

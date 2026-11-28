"""Harness protocol and shared stream-parsing helpers (stdlib only)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, Sequence

MAX_TEXT_CHARS = 6000
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
POST_TOOL_HOOK = {
    "PostToolUse": [
        {
            "matcher": "*",
            "hooks": [
                {
                    "type": "command",
                    "command": "swarmory inbox --hook",
                    "timeout": 15,
                }
            ],
        }
    ]
}


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Proxy endpoint and per-seat proxy token for model calls."""

    url: str
    token: str


class Harness(Protocol):
    name: str
    cli: str
    providers: tuple[str, ...]
    home: str
    conversations: str | None
    can_resume: bool
    hooks: bool
    sandboxed: dict[str, str]

    def setup(
        self,
        work: Path | str,
        llm: Endpoint,
        *,
        model: str | None = None,
        meta: dict[str, Any] | None = None,
        hooks_midturn: bool = False,
    ) -> None: ...

    def env(self, llm: Endpoint) -> dict[str, str]: ...

    def cmd(
        self,
        prompt: str,
        *,
        resume: bool = False,
        model: str | None = None,
        args: list[str] | None = None,
    ) -> list[str]: ...

    def parse(self, lines: Iterable[str]) -> list[dict[str, Any]]: ...

    def make_parser(self) -> Callable[[str], list[dict[str, Any]]]: ...

    def terminal_error(self, events: Sequence[dict[str, Any]]) -> str | None: ...

    def used_tokens(self, events: Sequence[dict[str, Any]]) -> int: ...

    def inbox(self, text: str) -> dict[str, Any]: ...


def hook_context(text: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": text,
        }
    }


def decode_json_line(line: str) -> dict[str, Any] | None:
    s = line.strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def cut(val: Any, limit: int = MAX_TEXT_CHARS) -> str:
    s = ANSI_RE.sub("", val if isinstance(val, str) else json.dumps(val, ensure_ascii=False))
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n… {len(s) - limit:,} more characters"


def short(val: Any) -> Any:
    if isinstance(val, str):
        return cut(val)
    if isinstance(val, dict):
        return {k: short(v) for k, v in val.items()}
    if isinstance(val, list):
        return [short(v) for v in val]
    return val


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict):
            if block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
            else:
                parts.append(f"[{block.get('type', 'block')}]")
    return "\n".join(p for p in parts if p)


def other_event(raw: dict[str, Any]) -> dict[str, Any]:
    sub = raw.get("subtype")
    kind_label = f"{raw.get('type')}/{sub}" if sub else str(raw.get("type"))
    return {"kind": "other", "type": kind_label, "text": cut(json.dumps(raw, ensure_ascii=False), 600)}


def sum_usage_tokens(events: Sequence[dict[str, Any]]) -> int:
    total = 0
    for ev in events:
        if ev.get("kind") != "usage":
            continue
        for key in ("input", "cached", "written", "written_1h", "output"):
            val = ev.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                total += val
    return total


def first_terminal_error(events: Sequence[dict[str, Any]]) -> str | None:
    """Return the last terminal error text if any error event or errored usage summary occurred."""
    err: str | None = None
    for ev in events:
        if ev.get("kind") == "error":
            err = str(ev.get("text") or "harness error")
        elif ev.get("kind") == "usage" and ev.get("error"):
            err = err or "provider reported error result"
    return err

"""Harness protocol, BaseHarness defaults, and shared stream-parsing helpers (stdlib only)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

MAX_TEXT_CHARS = 6000
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
NODE22_INSTALL = (
    "(command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1) || ("
    "if command -v apt-get >/dev/null 2>&1; then curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y --no-install-recommends nodejs; "
    "elif command -v dnf >/dev/null 2>&1; then curl -fsSL https://rpm.nodesource.com/setup_22.x | bash - && dnf install -y nodejs; "
    "elif command -v apk >/dev/null 2>&1; then apk add --no-cache nodejs npm; "
    "else echo 'Cannot install nodejs: unsupported package manager' >&2; exit 1; fi)"
)
# Use only the worker identity. Never persist token contents in harness configuration.
MCP_WORKER = {"command": "swarmory", "args": ["mcp", "--agent"]}
MCP_ENV = ("SWARMORY_SERVER_URL", "SWARMORY_TOKEN_FILE", "SWARMORY_AGENT",
           "SWARMORY_TEAM", "SWARMORY_DIR", "SWARMORY_TURN")

POST_TOOL_HOOK = {
    "PostToolUse": [
        {
            "matcher": "*",
            "hooks": [{"type": "command", "command": "swarmory inbox --hook", "timeout": 15}],
        }
    ]
}


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Proxy endpoint and per-agent proxy token for model calls."""

    url: str
    token: str


class Harness(Protocol):
    name: str
    cli: str
    providers: tuple[str, ...]
    home: str
    conversations: str | None
    install_snippet: str
    sandbox_env: dict[str, str]

    def setup(
        self,
        work: Path | str,
        llm: Endpoint,
        *,
        model: str | None = None,
        midturn_inbox: bool = False,
        config: dict[str, Any] | None = None,
        home: Path | str | None = None,
        env: Mapping[str, str] | None = None,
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


class BaseHarness:
    """Shared defaults for built-in CLI harnesses."""

    name: str = ""
    cli: str = ""
    providers: tuple[str, ...] = ()
    home: str = ""
    conversations: str | None = None
    install_snippet: str = ""
    sandbox_env: dict[str, str] = {}

    def setup(
        self,
        work: Path | str,
        llm: Endpoint,
        *,
        model: str | None = None,
        midturn_inbox: bool = False,
        config: dict[str, Any] | None = None,
        home: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        return None

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {}

    def inbox(self, text: str) -> dict[str, Any]:
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}

    def _parser_state(self) -> Any:
        return None

    def _parse_event(self, raw: dict[str, Any], out: list[dict[str, Any]], state: Any) -> None:
        out.append(other_event(raw))

    def make_parser(self) -> Callable[[str], list[dict[str, Any]]]:
        state = self._parser_state()

        def parse_line(line: str) -> list[dict[str, Any]]:
            raw = decode_json_line(line)
            if raw is None:
                return []
            out: list[dict[str, Any]] = []
            self._parse_event(raw, out, state)
            return out

        return parse_line

    def parse(self, lines: Iterable[str]) -> list[dict[str, Any]]:
        parser = self.make_parser()
        return [ev for line in lines for ev in parser(line)]

    def terminal_error(self, events: Sequence[dict[str, Any]]) -> str | None:
        """Return the last terminal error text if any error event or errored usage summary occurred."""
        err: str | None = None
        for ev in events:
            if ev.get("kind") == "error":
                err = str(ev.get("text") or "harness error")
            elif ev.get("kind") == "usage" and ev.get("error"):
                err = err or "provider reported error result"
        return err

    def used_tokens(self, events: Sequence[dict[str, Any]]) -> int:
        return sum(
            val
            for ev in events
            if ev.get("kind") == "usage"
            for key in ("input", "cached", "written", "written_1h", "output")
            if isinstance(val := ev.get(key), int) and not isinstance(val, bool) and val > 0
        )


def resolve_home(home: Path | str | None = None, env: Mapping[str, str] | None = None) -> Path:
    """Resolve the worker's HOME directory without clobbering the host user's Path.home()."""
    if home is not None:
        return Path(home)
    if env is not None and (raw := (env.get("HOME") or "").strip()):
        return Path(raw)
    if raw := (os.environ.get("HOME") or "").strip():
        return Path(raw)
    return Path.home()


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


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
    return s if len(s) <= limit else f"{s[:limit]}\n… {len(s) - limit:,} more characters"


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
    parts = [
        str(b.get("text") or "") if b.get("type") == "text" else f"[{b.get('type', 'block')}]"
        for b in (content if isinstance(content, list) else ())
        if isinstance(b, dict)
    ]
    return "\n".join(p for p in parts if p)


def other_event(raw: dict[str, Any]) -> dict[str, Any]:
    sub = raw.get("subtype")
    kind_label = f"{raw.get('type')}/{sub}" if sub else str(raw.get("type"))
    return {"kind": "other", "type": kind_label, "text": cut(json.dumps(raw, ensure_ascii=False), 600)}

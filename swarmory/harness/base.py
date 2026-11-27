"""Harness protocol and shared stream-parsing helpers (stdlib only; runs inside seat boxes)."""
import json
import re
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator, Protocol

LONG = 6000
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
INBOX = {"PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "swarmory inbox --hook",
                                                      "timeout": 15}]}]}


@dataclass(frozen=True)
class Endpoint:
    """Where a seat's model calls go: gateway URL and seat's domain-separated GwToken."""
    url: str
    token: str


@dataclass(frozen=True)
class Login:
    """A person's subscription login, read by Harness.signin, used strictly inside gateway.py."""
    sign: Callable[[dict, str], tuple[dict, str]]
    expires: float | None = None
    upstream: str | None = None


class Harness(Protocol):
    name: str
    cli: str
    install: tuple[str, ...]
    providers: tuple[str, ...]
    login: str | None
    login_from: str
    home: str
    conversations: str | None
    can_resume: bool
    hooks: bool
    takes_args: bool
    sandboxed: dict[str, str]

    def env(self, llm: Endpoint) -> dict[str, str]: ...
    def prepare(self, work: str, llm: Endpoint, model: str | None = None,
                meta: dict | None = None, hooks_midturn: bool = False) -> None: ...
    def inbox(self, text: str) -> dict: ...
    def command(self, prompt: str, resume: bool, model: str | None, args: list[str]) -> list[str]: ...
    def signin(self, login: str) -> Login | None: ...
    def parse(self, lines: Iterable[str]) -> Iterator[dict]: ...


def gateway_env(llm: Endpoint) -> dict[str, str]:
    base = llm.url.rstrip("/")
    return {
        "ANTHROPIC_BASE_URL": f"{base}/anthropic", "ANTHROPIC_API_KEY": llm.token,
        "OPENAI_BASE_URL": f"{base}/openai/v1", "OPENAI_API_KEY": llm.token,
        "GOOGLE_GEMINI_BASE_URL": f"{base}/gemini", "GEMINI_API_KEY": llm.token,
    }


def context(text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def records(lines: Iterable[str]) -> Iterator[dict]:
    for line in lines:
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(e, dict):
            yield e


def cut(s, n: int = LONG) -> str:
    s = ANSI.sub("", s if isinstance(s, str) else json.dumps(s, ensure_ascii=False))
    return s if len(s) <= n else s[:n] + f"\n… {len(s) - n:,} more characters"


def short(x):
    if isinstance(x, str):
        return cut(x)
    if isinstance(x, dict):
        return {k: short(v) for k, v in x.items()}
    return [short(v) for v in x] if isinstance(x, list) else x


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    out = []
    for b in content if isinstance(content, list) else ():
        if isinstance(b, dict):
            out.append(b.get("text") if b.get("type") == "text" else f"[{b.get('type', 'block')}]")
    return "\n".join(x for x in out if x)


def other(e: dict) -> dict:
    return {"kind": "other", "type": str(e.get("type")) + (f"/{e['subtype']}" if e.get("subtype") else ""),
            "text": cut(json.dumps(e, ensure_ascii=False), 600)}

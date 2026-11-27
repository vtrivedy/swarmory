"""Claude Code driver (`claude -p`): Anthropic native + OAuth subscription, PostToolUse inbox hook."""
import json
from pathlib import Path

from .base import INBOX, Endpoint, Login, context, cut, other, records, short, text_of

DISALLOWED = "ScheduleWakeup,CronCreate,CronDelete,CronList,AskUserQuestion"


class ClaudeCode:
    name = "claude-code"
    cli = "claude"
    install = ("npm install -g @anthropic-ai/claude-code@2.1.312",)
    providers = ("anthropic",)
    login = "CLAUDE_CODE_OAUTH_TOKEN"
    login_from = "the token `claude setup-token` prints"
    home = ".claude"
    conversations = "projects"
    can_resume = True
    hooks = True
    takes_args = True
    sandboxed = {
        "IS_SANDBOX": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {"ANTHROPIC_BASE_URL": f"{llm.url.rstrip('/')}/anthropic", "ANTHROPIC_API_KEY": llm.token}

    def prepare(self, work: str, llm: Endpoint, model: str | None = None,
                meta: dict | None = None, hooks_midturn: bool = False) -> None:
        """Installs or cleanly removes the PostToolUse inbox hook in user settings."""
        settings = Path.home() / self.home / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        payload = {"hooks": INBOX} if hooks_midturn else {}
        settings.write_text(json.dumps(payload) + "\n")

    def inbox(self, text: str) -> dict:
        return context(text)

    def command(self, prompt: str, resume: bool, model: str | None, args: list[str]) -> list[str]:
        return [
            self.cli, "-p", *(["--continue"] if resume else []), prompt,
            "--output-format", "stream-json", "--verbose", "--dangerously-skip-permissions",
            "--setting-sources", "user",
            "--disallowedTools", DISALLOWED,
            *(["--model", model] if model else []), *args,
        ]

    def signin(self, login: str) -> Login | None:
        if not login or not login.strip():
            return None
        tok = login.strip()

        def sign(headers: dict, path: str) -> tuple[dict, str]:
            beta = headers.get("anthropic-beta")
            return {
                **headers,
                "authorization": f"Bearer {tok}",
                "anthropic-beta": f"{beta},oauth-2025-04-20" if beta else "oauth-2025-04-20",
            }, path

        return Login(sign)

    def parse(self, lines):
        last = {}
        for e in records(lines):
            out = []
            _event(e, out, last)
            yield from out


def _event(e: dict, out: list, last: dict):
    t, sub, parent = e.get("type"), e.get("subtype"), e.get("parent_tool_use_id")
    if t == "system" and sub == "init":
        out.append({"kind": "init", "model": e.get("model"), "tools": e.get("tools") or [],
                    "mcp": [s.get("name") for s in e.get("mcp_servers") or [] if isinstance(s, dict)]})
    elif t == "system" and sub == "thinking_tokens":
        last["tokens"] = e.get("estimated_tokens")
    elif t == "system" and sub == "compact_boundary":
        meta = e.get("compact_metadata") or {}
        out.append({"kind": "compact", "tokens": meta.get("pre_tokens"), "trigger": meta.get("trigger")})
    elif t == "system" and sub == "api_retry":
        out.append({"kind": "warn", "text": f"model call retried ({e.get('attempt')}/{e.get('max_retries')}): {e.get('error_status') or e.get('error')}"})
    elif t == "system" and sub in ("background_tasks_changed", "status", "hook_started", "hook_response"):
        pass
    elif t == "assistant":
        for b in (e.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip():
                out.append({"kind": "say", "text": cut(b["text"]), "parent": parent})
            elif b.get("type") in ("thinking", "redacted_thinking"):
                out.append({"kind": "think", "text": cut(b.get("thinking") or ""),
                            "tokens": last.pop("tokens", None), "parent": parent})
            elif b.get("type") in ("tool_use", "server_tool_use"):
                out.append({"kind": "tool", "id": b.get("id"), "name": b.get("name"),
                            "input": short(b.get("input") or {}), "parent": parent})
    elif t == "user":
        content = (e.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else [{"type": "text", "text": content}]:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                out.append({"kind": "result", "id": b.get("tool_use_id"), "text": cut(text_of(b.get("content"))),
                            "error": bool(b.get("is_error")), "parent": parent})
            elif isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip():
                out.append({"kind": "user", "text": cut(b["text"]), "parent": parent})
    elif t == "result":
        u = e.get("usage") or {}
        out.append({"kind": "usage", "input": u.get("input_tokens") or 0,
                    "cached": u.get("cache_read_input_tokens") or 0,
                    "written": u.get("cache_creation_input_tokens") or 0,
                    "output": u.get("output_tokens") or 0,
                    "duration_ms": e.get("duration_ms"), "turns": e.get("num_turns"),
                    "error": bool(e.get("is_error")) or sub not in (None, "success")})
        if e.get("is_error") and e.get("result"):
            out.append({"kind": "error", "text": cut(str(e["result"]))})
    elif t in ("tool_progress", "stream_event"):
        pass
    else:
        out.append(other(e))

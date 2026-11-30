"""Claude Code harness (`claude -p`): Anthropic native + PostToolUse inbox hook."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from swarmory.harnesses.base import (
    POST_TOOL_HOOK,
    Endpoint,
    cut,
    decode_json_line,
    first_terminal_error,
    hook_context,
    other_event,
    short,
    sum_usage_tokens,
    text_of,
)

DISALLOWED_TOOLS = "ScheduleWakeup,CronCreate,CronDelete,CronList,AskUserQuestion"


class ClaudeCodeHarness:
    name = "claude-code"
    cli = "claude"
    install = ("npm install -g @anthropic-ai/claude-code@2.1.312",)
    providers = ("anthropic",)
    home = ".claude"
    conversations = "projects"
    can_resume = True
    hooks = True
    sandboxed = {
        "IS_SANDBOX": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {
            "ANTHROPIC_BASE_URL": f"{llm.url.rstrip('/')}/anthropic",
            "ANTHROPIC_API_KEY": llm.token,
        }

    def setup(
        self,
        work: Path | str,
        llm: Endpoint,
        *,
        model: str | None = None,
        hooks_midturn: bool = False,
        config: dict[str, Any] | None = None,
    ) -> None:
        settings = Path.home() / self.home / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
        if hooks_midturn:
            merged_hooks = dict(payload.get("hooks") or {})
            merged_hooks.update(POST_TOOL_HOOK)
            payload["hooks"] = merged_hooks
        settings.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    def cmd(
        self,
        prompt: str,
        *,
        resume: bool = False,
        model: str | None = None,
        args: list[str] | None = None,
    ) -> list[str]:
        return [
            self.cli,
            "-p",
            *(["--continue"] if resume else []),
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--setting-sources",
            "user",
            "--disallowedTools",
            DISALLOWED_TOOLS,
            *(["--model", model] if model else []),
            *(args or ()),
        ]

    def inbox(self, text: str) -> dict[str, Any]:
        return hook_context(text)

    def make_parser(self) -> Callable[[str], list[dict[str, Any]]]:
        last: dict[str, Any] = {}

        def parse_line(line: str) -> list[dict[str, Any]]:
            raw = decode_json_line(line)
            if raw is None:
                return []
            out: list[dict[str, Any]] = []
            _parse_event(raw, out, last)
            return out

        return parse_line

    def parse(self, lines: Iterable[str]) -> list[dict[str, Any]]:
        parser = self.make_parser()
        out: list[dict[str, Any]] = []
        for line in lines:
            out.extend(parser(line))
        return out

    def terminal_error(self, events: Sequence[dict[str, Any]]) -> str | None:
        return first_terminal_error(events)

    def used_tokens(self, events: Sequence[dict[str, Any]]) -> int:
        return sum_usage_tokens(events)


def _parse_event(e: dict[str, Any], out: list[dict[str, Any]], last: dict[str, Any]) -> None:
    t, sub, parent = e.get("type"), e.get("subtype"), e.get("parent_tool_use_id")
    if t == "system" and sub == "init":
        out.append({
            "kind": "init",
            "model": e.get("model"),
            "tools": e.get("tools") or [],
            "mcp": [s.get("name") for s in e.get("mcp_servers") or [] if isinstance(s, dict)],
        })
    elif t == "system" and sub == "thinking_tokens":
        last["tokens"] = e.get("estimated_tokens")
    elif t == "system" and sub == "compact_boundary":
        meta = e.get("compact_metadata") or {}
        out.append({"kind": "compact", "tokens": meta.get("pre_tokens"), "trigger": meta.get("trigger")})
    elif t == "system" and sub == "api_retry":
        out.append({
            "kind": "warn",
            "text": f"model call retried ({e.get('attempt')}/{e.get('max_retries')}): {e.get('error_status') or e.get('error')}",
        })
    elif t == "system" and sub in ("background_tasks_changed", "status", "hook_started", "hook_response"):
        return
    elif t == "assistant":
        for b in (e.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "text" and str(b.get("text") or "").strip():
                out.append({"kind": "say", "text": cut(b["text"]), "parent": parent})
            elif btype in ("thinking", "redacted_thinking"):
                out.append({
                    "kind": "think",
                    "text": cut(b.get("thinking") or ""),
                    "tokens": last.pop("tokens", None),
                    "parent": parent,
                })
            elif btype in ("tool_use", "server_tool_use"):
                out.append({
                    "kind": "tool",
                    "id": b.get("id"),
                    "name": b.get("name"),
                    "input": short(b.get("input") or {}),
                    "parent": parent,
                })
    elif t == "user":
        content = (e.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                out.append({
                    "kind": "result",
                    "id": b.get("tool_use_id"),
                    "text": cut(text_of(b.get("content"))),
                    "error": bool(b.get("is_error")),
                    "parent": parent,
                })
            elif b.get("type") == "text" and str(b.get("text") or "").strip():
                out.append({"kind": "user", "text": cut(b["text"]), "parent": parent})
    elif t == "result":
        u = e.get("usage") or {}
        is_err = bool(e.get("is_error")) or sub not in (None, "success")
        out.append({
            "kind": "usage",
            "input": int(u.get("input_tokens") or 0),
            "cached": int(u.get("cache_read_input_tokens") or 0),
            "written": int(u.get("cache_creation_input_tokens") or 0),
            "output": int(u.get("output_tokens") or 0),
            "duration_ms": e.get("duration_ms"),
            "turns": e.get("num_turns"),
            "error": is_err,
        })
        if is_err:
            msg = e.get("result") or e.get("error") or sub or "claude-code result error"
            out.append({"kind": "error", "text": cut(str(msg))})
    elif t == "error":
        err_obj = e.get("error")
        msg = err_obj.get("message") if isinstance(err_obj, dict) else (err_obj or json.dumps(e))
        out.append({"kind": "error", "text": cut(str(msg))})
    elif t in ("tool_progress", "stream_event"):
        return
    else:
        out.append(other_event(e))

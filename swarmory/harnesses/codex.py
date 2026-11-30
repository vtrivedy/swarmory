"""Codex harness (`codex exec`): OpenAI Responses API + PostToolUse inbox hook."""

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


class CodexHarness:
    name = "codex"
    cli = "codex"
    install = ("npm install -g @openai/codex@0.166.0",)
    providers = ("openai",)
    home = ".codex"
    conversations = "sessions"
    can_resume = True
    hooks = True
    sandboxed: dict[str, str] = {}

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {"SWARMORY_PROXY_TOKEN": llm.token}

    def setup(
        self,
        work: Path | str,
        llm: Endpoint,
        *,
        model: str | None = None,
        hooks_midturn: bool = False,
        config: dict[str, Any] | None = None,
    ) -> None:
        config_path = Path.home() / self.home / "config.toml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        cfg = dict(config) if isinstance(config, dict) else {}
        cfg.setdefault("shell_environment_policy", {"ignore_default_excludes": True})
        extra_top, extra_tables = _format_codex_toml(cfg)
        config_path.write_text(
            'model_provider = "swarmory"\n'
            "project_doc_max_bytes = 0\n"
            f"{extra_top}"
            "[model_providers.swarmory]\n"
            'name = "swarmory"\n'
            f'base_url = "{llm.url.rstrip("/")}/openai/v1"\n'
            'env_key = "SWARMORY_PROXY_TOKEN"\n'
            'wire_api = "responses"\n'
            "supports_websockets = false\n"
            f"{extra_tables}",
            encoding="utf-8",
        )
        hooks_payload = {"hooks": POST_TOOL_HOOK} if hooks_midturn else {}
        (config_path.parent / "hooks.json").write_text(json.dumps(hooks_payload) + "\n", encoding="utf-8")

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
            "exec",
            *(["resume", "--last"] if resume else []),
            "--json",
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            *(["-m", model] if model else []),
            *(args or ()),
            prompt,
        ]

    def inbox(self, text: str) -> dict[str, Any]:
        return hook_context(text)

    def make_parser(self) -> Callable[[str], list[dict[str, Any]]]:
        seen: set[str] = set()

        def parse_line(line: str) -> list[dict[str, Any]]:
            raw = decode_json_line(line)
            if raw is None:
                return []
            out: list[dict[str, Any]] = []
            _parse_event(raw, out, seen)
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


def _parse_event(e: dict[str, Any], out: list[dict[str, Any]], seen: set[str]) -> None:
    t = e.get("type")
    item = e.get("item") if isinstance(e.get("item"), dict) else None
    if t == "thread.started":
        out.append({"kind": "init", "model": None, "tools": [], "mcp": []})
    elif t == "turn.started":
        return
    elif t == "turn.completed":
        u = e.get("usage") or {}
        cached = int(u.get("cached_input_tokens") or 0)
        inp = int(u.get("input_tokens") or 0)
        out.append({
            "kind": "usage",
            "input": max(0, inp - cached),
            "cached": cached,
            "written": 0,
            "output": int(u.get("output_tokens") or 0),
        })
    elif t == "turn.failed":
        err = e.get("error")
        msg = err.get("message") if isinstance(err, dict) else (err or json.dumps(e))
        out.append({"kind": "error", "text": cut(str(msg))})
    elif t == "error":
        out.append({"kind": "warn", "text": cut(e.get("message") or json.dumps(e))})
    elif item and t in ("item.started", "item.updated", "item.completed"):
        kind, iid = item.get("type"), str(item.get("id") or "")
        if kind == "command_execution":
            if iid not in seen:
                seen.add(iid)
                out.append({
                    "kind": "tool",
                    "id": iid,
                    "name": "shell",
                    "input": {"command": cut(item.get("command") or "")},
                })
            if t == "item.completed":
                code = item.get("exit_code")
                out.append({
                    "kind": "result",
                    "id": iid,
                    "text": cut(item.get("aggregated_output") or ""),
                    "error": code not in (0, None) or item.get("status") == "failed",
                    "exit": code,
                })
        elif t != "item.completed":
            return
        elif kind == "agent_message":
            out.append({"kind": "say", "text": cut(item.get("text") or "")})
        elif kind == "reasoning":
            out.append({"kind": "think", "text": cut(item.get("text") or ""), "tokens": None})
        elif kind == "file_change":
            changes = [
                {"path": c.get("path"), "kind": c.get("kind")}
                for c in item.get("changes") or []
                if isinstance(c, dict)
            ]
            out.append({"kind": "tool", "id": iid, "name": "edit", "input": {"changes": changes}})
            out.append({
                "kind": "result",
                "id": iid,
                "text": item.get("status") or "",
                "error": item.get("status") == "failed",
            })
        elif kind == "mcp_tool_call":
            name = f"{item.get('server')}.{item.get('tool')}"
            out.append({"kind": "tool", "id": iid, "name": name, "input": short(item.get("arguments") or {})})
            err = item.get("error")
            txt = (
                text_of(err.get("message") if isinstance(err, dict) else err)
                if err
                else text_of((item.get("result") or {}).get("content"))
            )
            out.append({
                "kind": "result",
                "id": iid,
                "error": bool(err) or item.get("status") == "failed",
                "text": cut(txt),
            })
        elif kind == "error":
            out.append({"kind": "warn", "text": cut(item.get("message") or "")})
        else:
            out.append(other_event(item))
    else:
        out.append(other_event(e))


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(x) for x in val) + "]"
    return json.dumps(str(val))


def _format_codex_toml(config: dict[str, Any]) -> tuple[str, str]:
    top_lines: list[str] = []
    table_lines: list[str] = []
    for k, v in config.items():
        if isinstance(v, dict):
            table_lines.append(f"\n[{k}]\n")
            for tk, tv in v.items():
                table_lines.append(f"{tk} = {_toml_val(tv)}\n")
        else:
            top_lines.append(f"{k} = {_toml_val(v)}\n")
    return "".join(top_lines), "".join(table_lines)

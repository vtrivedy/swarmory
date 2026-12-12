"""Codex harness (`codex exec`): OpenAI Responses API + PostToolUse inbox hook."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any

from swarmory.harnesses.base import (
    MCP_ENV,
    MCP_WORKER,
    NODE22_INSTALL,
    POST_TOOL_HOOK,
    BaseHarness,
    Endpoint,
    cut,
    other_event,
    resolve_home,
    short,
    text_of,
    write_json,
)

_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")


class CodexHarness(BaseHarness):
    name = "codex"
    cli = "codex"
    providers = ("openai",)
    home = ".codex"
    conversations = "sessions"
    install_snippet = (
        f"{NODE22_INSTALL}\n"
        "command -v codex >/dev/null 2>&1 || npm install -g @openai/codex@0.166.0"
    )

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {"SWARMORY_PROXY_TOKEN": llm.token}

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
        codex_home = resolve_home(home=home, env=env) / self.home
        codex_home.mkdir(parents=True, exist_ok=True)
        cfg = dict(config) if isinstance(config, dict) else {}
        cfg.setdefault("shell_environment_policy", {"ignore_default_excludes": True})
        cfg["mcp_servers"] = {
            **(cfg.get("mcp_servers") or {}),
            "swarmory": {**MCP_WORKER, "env_vars": list(MCP_ENV)},
        }
        extra_top, extra_tables = _format_codex_toml(cfg)
        (codex_home / "config.toml").write_text(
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
        write_json(codex_home / "hooks.json", {"hooks": POST_TOOL_HOOK} if midturn_inbox else {})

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

    def _parser_state(self) -> set[str]:
        return set()

    def _parse_event(self, e: dict[str, Any], out: list[dict[str, Any]], seen: set[str]) -> None:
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
                    out.append({"kind": "tool", "id": iid, "name": "shell", "input": {"command": cut(item.get("command") or "")}})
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
                changes = [{"path": c.get("path"), "kind": c.get("kind")} for c in item.get("changes") or [] if isinstance(c, dict)]
                out.append({"kind": "tool", "id": iid, "name": "edit", "input": {"changes": changes}})
                out.append({"kind": "result", "id": iid, "text": item.get("status") or "", "error": item.get("status") == "failed"})
            elif kind == "mcp_tool_call":
                if iid not in seen:
                    seen.add(iid)
                    out.append({"kind": "tool", "id": iid, "name": f"{item.get('server')}.{item.get('tool')}",
                                "input": short(item.get("arguments") or {})})
                if t == "item.completed":
                    err, result = item.get("error"), item.get("result") or {}
                    txt = text_of(err.get("message") if isinstance(err, dict) else err) if err else text_of(result.get("content"))
                    failed = bool(err) or item.get("status") == "failed" or bool(result.get("isError"))
                    out.append({"kind": "result", "id": iid, "error": failed, "text": cut(txt)})
            elif kind == "error":
                out.append({"kind": "warn", "text": cut(item.get("message") or "")})
            else:
                out.append(other_event(item))
        else:
            out.append(other_event(e))


def _toml_key(key: str) -> str:
    return key if _TOML_BARE_KEY_RE.match(key) else json.dumps(key)


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, dict):
        items = ", ".join(f"{_toml_key(str(k))} = {_toml_val(v)}" for k, v in val.items() if v is not None)
        return "{ " + items + " }" if items else "{}"
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(x) for x in val if x is not None) + "]"
    return json.dumps(str(val))


def _emit_toml_table(prefix: list[str], tbl: dict[str, Any], out: list[str]) -> None:
    scalars = [(str(k), v) for k, v in tbl.items() if not isinstance(v, dict) and v is not None]
    subtables = [(str(k), v) for k, v in tbl.items() if isinstance(v, dict)]
    if scalars or not subtables:
        header = ".".join(_toml_key(p) for p in prefix)
        out.append(f"\n[{header}]\n" + "".join(f"{_toml_key(k)} = {_toml_val(v)}\n" for k, v in scalars))
    for k, sub in subtables:
        _emit_toml_table([*prefix, k], sub, out)


def _format_codex_toml(config: dict[str, Any]) -> tuple[str, str]:
    top_lines: list[str] = []
    table_lines: list[str] = []
    for k, v in config.items():
        if v is None:
            continue
        if isinstance(v, dict):
            _emit_toml_table([str(k)], v, table_lines)
        else:
            top_lines.append(f"{_toml_key(str(k))} = {_toml_val(v)}\n")
    return "".join(top_lines), "".join(table_lines)

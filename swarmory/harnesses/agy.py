"""Antigravity CLI harness (`agy -p`): Gemini API with PreInvocation mid-turn hook."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from swarmory.harnesses.base import (
    Endpoint,
    cut,
    decode_json_line,
    first_terminal_error,
    other_event,
    short,
    sum_usage_tokens,
)


class AgyHarness:
    name = "agy"
    cli = "agy"
    install = ("curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin",)
    providers = ("google",)
    home = ".gemini"
    conversations = "antigravity-cli/conversations"
    can_resume = True
    hooks = True
    sandboxed: dict[str, str] = {}

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {
            "GOOGLE_GEMINI_BASE_URL": f"{llm.url.rstrip('/')}/gemini",
            "GEMINI_API_KEY": llm.token,
            "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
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
        home = Path.home() / self.home
        hooks = (
            {
                "swarmory": {
                    "PreInvocation": [
                        {
                            "type": "command",
                            "command": "swarmory inbox --hook",
                            "timeout": 15,
                        }
                    ]
                }
            }
            if hooks_midturn
            else {}
        )
        # S1: Suppress auto-loading of target repo GEMINI.md / AGENTS.md / workspace rules.
        exclude = ["GEMINI.md", "AGENTS.md", "GEMINI", "AGENTS"]
        work_path = Path(work)
        for rules_dir in (work_path / ".agents" / "rules", work_path / ".agent" / "rules"):
            if rules_dir.is_dir():
                for md in sorted(rules_dir.glob("*.md")):
                    if md.name not in exclude:
                        exclude.append(md.name)
        settings_payload: dict[str, Any] = {"modelProvider": "gemini"}
        if isinstance(config, dict):
            settings_payload.update(config)
        for rel, val in (
            ("antigravity-cli/settings.json", settings_payload),
            ("config/hooks.json", hooks),
            ("config/rules.json", {"exclude": exclude}),
        ):
            dest = home / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(val) + "\n", encoding="utf-8")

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
            prompt,
            *(["--continue"] if resume else []),
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            *(["--model", model] if model else []),
            *(args or ()),
        ]

    def inbox(self, text: str) -> dict[str, Any]:
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}

    def make_parser(self) -> Callable[[str], list[dict[str, Any]]]:
        said: dict[Any, str] = {}

        def parse_line(line: str) -> list[dict[str, Any]]:
            raw = decode_json_line(line)
            if raw is None:
                return []
            out: list[dict[str, Any]] = []
            _parse_event(raw, out, said)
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


def _parse_event(e: dict[str, Any], out: list[dict[str, Any]], said: dict[Any, str]) -> None:
    t = e.get("event")
    s = e.get("step_update") if isinstance(e.get("step_update"), dict) else {}
    if t == "init":
        init = e.get("init") or {}
        out.append({"kind": "init", "model": init.get("model"), "tools": init.get("tools") or [], "mcp": []})
    elif t == "result":
        r = e.get("result") or {}
        u = r.get("usage") or {}
        cached = int(u.get("cache_read_tokens") or 0)
        inp = int(u.get("input_tokens") or 0)
        err = r.get("error")
        out.append({
            "kind": "usage",
            "input": max(0, inp - cached),
            "cached": cached,
            "written": 0,
            "output": int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0),
            "error": bool(err),
        })
        if err:
            out.append({"kind": "error", "text": cut(str(err))})
    elif t == "step_update":
        kind, idx, done = s.get("step_type"), s.get("step_index"), s.get("state") == "DONE"
        if kind == "agent_response":
            said[idx] = said.get(idx, "") + str(s.get("text_delta") or "")
            if done and said.get(idx):
                out.append({"kind": "say", "text": cut(said.pop(idx))})
        elif kind == "tool":
            tool = s.get("tool_info") or {}
            if not done:
                out.append({
                    "kind": "tool",
                    "id": str(idx),
                    "name": tool.get("name") or s.get("tool_name"),
                    "input": short(tool.get("parameters") or {}),
                })
            else:
                err = tool.get("error")
                txt = (err.get("message") if isinstance(err, dict) else str(err)) if err else str(tool.get("output") or "")
                out.append({"kind": "result", "id": str(idx), "error": bool(err), "text": cut(txt)})
        elif kind in ("user_input", "checkpoint"):
            return
        elif kind == "system_message":
            out.append({"kind": "note", "text": "mid-turn inbox message injected"})
        elif kind == "error_message":
            out.append({"kind": "error", "text": cut(json.dumps(s, ensure_ascii=False))})
        else:
            out.append(other_event({"type": f"step/{kind}", **s}))
    else:
        out.append(other_event(e))

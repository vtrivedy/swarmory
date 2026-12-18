"""Antigravity CLI harness (`agy -p`): Gemini API with PreInvocation mid-turn hook."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from swarmory.harnesses.base import MCP_WORKER, BaseHarness, Endpoint, cut, other_event, resolve_home, short, write_json


class AgyHarness(BaseHarness):
    name = "agy"
    cli = "agy"
    providers = ("google",)
    home = ".gemini"
    conversations = "antigravity-cli/conversations"
    install_snippet = (
        "command -v agy >/dev/null 2>&1 || "
        "curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin"
    )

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
        midturn_inbox: bool = False,
        config: dict[str, Any] | None = None,
        home: Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        agy_home, work_path = resolve_home(home=home, env=env) / self.home, Path(work)
        hooks = (
            {"swarmory": {"PreInvocation": [{"type": "command", "command": "swarmory inbox --hook", "timeout": 15}]}}
            if midturn_inbox
            else {}
        )
        # Suppress auto-loading of target repo GEMINI.md / AGENTS.md / workspace rules.
        exclude = ["GEMINI.md", "AGENTS.md", "GEMINI", "AGENTS"]
        for rules_dir in (work_path / ".agents" / "rules", work_path / ".agent" / "rules"):
            if rules_dir.is_dir():
                for md in sorted(rules_dir.glob("*.md")):
                    if md.name not in exclude:
                        exclude.append(md.name)
        settings = {"modelProvider": "gemini", **(config if isinstance(config, dict) else {})}
        extra_mcp = settings.pop("mcp_servers", None)
        mcp_servers = {
            **(extra_mcp if isinstance(extra_mcp, dict) else {}),
            "swarmory": MCP_WORKER,
        }
        for rel, val in (
            ("antigravity-cli/settings.json", settings),
            ("config/hooks.json", hooks),
            ("config/mcp_config.json", {"mcpServers": mcp_servers}),
            ("config/rules.json", {"exclude": exclude}),
        ):
            write_json(agy_home / rel, val)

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

    def _parser_state(self) -> dict[Any, str]:
        return {}

    def _parse_event(self, e: dict[str, Any], out: list[dict[str, Any]], said: dict[Any, str]) -> None:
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

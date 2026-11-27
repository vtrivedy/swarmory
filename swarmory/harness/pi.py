"""pi driver (`pi --print --mode json`): multi-provider (anthropic/openai/google) with tool_result hook."""
import json
from pathlib import Path

from swarmory.pricing import model_provider
from .base import Endpoint, Login, cut, gateway_env, other, records, short, text_of

API = {
    "anthropic": ("anthropic-messages", "anthropic", "ANTHROPIC_API_KEY"),
    "openai": ("openai-responses", "openai/v1", "OPENAI_API_KEY"),
    "google": ("google-generative-ai", "gemini/v1beta", "GEMINI_API_KEY"),
    "gemini": ("google-generative-ai", "gemini/v1beta", "GEMINI_API_KEY"),
}

EXTENSION = """import { execFileSync } from "node:child_process";
export default function (pi: any) {
  pi.on("tool_result", (event: any) => {
    let out = "";
    try { out = execFileSync("swarmory", ["inbox", "--hook"], { encoding: "utf8", timeout: 15000 }); } catch { return; }
    if (!out.trim()) return;
    return { content: [...event.content, { type: "text", text: JSON.parse(out).text }] };
  });
}
"""
QUIET = {"agent_start", "agent_end", "turn_start", "turn_end", "message_start", "message_update",
         "tool_execution_start", "tool_execution_update", "auto_retry_end", "compaction_end"}


class Pi:
    name = "pi"
    cli = "pi"
    install = ("npm install -g @mariozechner/pi-coding-agent@0.73.1",)
    providers = ("anthropic", "openai", "google")
    login = None
    login_from = ""
    home = ".pi"
    conversations = "agent/sessions"
    can_resume = True
    hooks = True
    takes_args = True
    sandboxed = {}

    def env(self, llm: Endpoint) -> dict[str, str]:
        return gateway_env(llm)

    def prepare(self, work: str, llm: Endpoint, model: str | None = None,
                meta: dict | None = None, hooks_midturn: bool = False) -> None:
        provider, slash, name = (model or "").partition("/")
        if not slash:
            provider, name = (model_provider(model) or "anthropic"), (model or "")
        api, route, key_var = API[provider]
        spec = {"id": name}
        meta = meta or {}
        if ctx := meta.get("max_input_tokens") or meta.get("max_tokens"):
            spec["contextWindow"] = int(ctx)
        if out := meta.get("max_output_tokens") or meta.get("max_tokens"):
            spec["maxTokens"] = int(out)
        if "supports_reasoning" in meta and provider != "anthropic":
            spec["reasoning"] = bool(meta["supports_reasoning"])
        agent = Path.home() / self.home / "agent"
        ext_dir = agent / "extensions"
        ext_dir.mkdir(parents=True, exist_ok=True)
        (agent / "models.json").write_text(json.dumps({"providers": {provider: {
            "baseUrl": f"{llm.url.rstrip('/')}/{route}", "api": api, "apiKey": key_var, "models": [spec],
        }}}) + "\n")
        ext_file = ext_dir / "swarmory.ts"
        if hooks_midturn:
            ext_file.write_text(EXTENSION)
        else:
            ext_file.unlink(missing_ok=True)

    def inbox(self, text: str) -> dict:
        return {"text": text}

    def command(self, prompt: str, resume: bool, model: str | None, args: list[str]) -> list[str]:
        if model and "/" not in model:
            model = f"{model_provider(model) or 'anthropic'}/{model}"
        return [
            self.cli, "--print", "--mode", "json", "--no-context-files",
            *(["--continue"] if resume else []),
            *(["--model", model] if model else []), *args, prompt,
        ]

    def signin(self, login: str) -> Login | None:
        return None

    def parse(self, lines):
        for e in records(lines):
            yield from _event(e)


def _event(e: dict) -> list:
    t = e.get("type")
    if t == "session":
        return [{"kind": "init", "model": None, "tools": [], "mcp": []}]
    if t == "message_end":
        m = e.get("message") or {}
        if m.get("role") != "assistant":
            return []
        out = []
        for b in m.get("content") or []:
            kind = b.get("type") if isinstance(b, dict) else None
            if kind == "text" and b.get("text"):
                out.append({"kind": "say", "text": cut(b["text"])})
            elif kind == "thinking" and b.get("thinking"):
                out.append({"kind": "think", "text": cut(b.get("thinking") or ""), "tokens": None})
            elif kind == "toolCall":
                out.append({"kind": "tool", "id": b.get("id"), "name": b.get("name"),
                            "input": short(b.get("arguments") or {})})
        u = m.get("usage") or {}
        out.append({"kind": "usage", "input": u.get("input") or 0, "cached": u.get("cacheRead") or 0,
                    "written": u.get("cacheWrite") or 0, "output": u.get("output") or 0})
        if m.get("stopReason") in ("error", "aborted"):
            out.append({"kind": "error", "text": cut(m.get("errorMessage") or m["stopReason"])})
        return out
    if t == "tool_execution_end":
        return [{"kind": "result", "id": e.get("toolCallId"), "error": bool(e.get("isError")),
                 "text": cut(text_of((e.get("result") or {}).get("content")))}]
    if t == "auto_retry_start":
        return [{"kind": "warn", "text": cut(f"retry {e.get('attempt')}/{e.get('maxAttempts')}: {e.get('errorMessage')}")}]
    if t == "compaction_start":
        return [{"kind": "compact", "tokens": None, "trigger": e.get("reason")}]
    return [] if t in QUIET else [other(e)]

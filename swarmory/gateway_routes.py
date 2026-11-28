"""Modular native Route seam (definition / provider / consumer) for Anthropic, OpenAI, and Gemini."""
import json
import re
from typing import Callable, Protocol
from urllib.parse import parse_qsl, urlencode

from swarmory.harness.claude_code import ClaudeCode
from swarmory.harness.codex import Codex

SAFE_SEALED_BETAS = frozenset({
    "prompt-caching-2024-07-31", "extended-cache-ttl-2025-04-11", "interleaved-thinking-2025-05-14",
    "context-1m-2025-08-07", "fine-grained-tool-streaming-2025-05-14", "output-128k-2025-02-19",
})
ANTHROPIC_FIELDS = frozenset({
    "model", "messages", "system", "max_tokens", "stream", "temperature", "top_p", "top_k",
    "stop_sequences", "tools", "tool_choice", "thinking", "output_config", "metadata",
})
OPENAI_FIELDS = {
    "v1/responses": frozenset({
        "model", "input", "instructions", "tools", "tool_choice", "stream", "temperature", "top_p",
        "max_output_tokens", "reasoning", "text", "parallel_tool_calls", "store", "include",
        "previous_response_id", "prompt_cache_key", "truncation",
    }),
    "v1/chat/completions": frozenset({
        "model", "messages", "tools", "tool_choice", "stream", "stream_options", "temperature",
        "top_p", "max_tokens", "max_completion_tokens", "stop", "response_format",
        "reasoning_effort", "parallel_tool_calls", "seed",
    }),
}
GEMINI_FIELDS = frozenset({
    "contents", "systemInstruction", "system_instruction", "generationConfig", "generation_config",
    "safetySettings", "safety_settings", "tools", "toolConfig", "tool_config", "cachedContent", "cached_content",
})
GEMINI_MODEL_RE = re.compile(r"^(v1beta/models/)([^/:]+)(:(?:generateContent|streamGenerateContent|countTokens))\Z")
SEALED_TOOL_PREFIXES = (
    "web_search", "web_fetch", "mcp",
    "code_execution", "code_interpreter", "file_search", "computer_use", "image_generation",
)
GEMINI_SEALED_KEYS = frozenset({
    "google_search", "googleSearch", "google_search_retrieval", "googleSearchRetrieval",
    "url_context", "urlContext", "code_execution", "codeExecution",
})


class Route(Protocol):
    name: str
    prefixes: tuple[str, ...]
    env_key: str
    login_var: str | None
    upstream_env: str
    default_upstream: str

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None: ...
    def signin(self, env: dict, subscription: bool) -> tuple[Callable, str, float | None] | None: ...
    def forward(self, route_key: str, req: dict, headers: dict, path: str, query: str,
                sealed: bool, sign_fn: Callable) -> tuple[bytes, dict, str]: ...
    def usage(self, body: bytes) -> tuple[str, dict]: ...
    def error_body(self, status: int, message: str) -> dict: ...
    def static_models(self, models: list[str]) -> dict: ...


def _parse_events(body: bytes) -> list[dict]:
    try:
        parsed = json.loads(body)
        return parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    except (ValueError, RecursionError):
        out = []
        for line in (x[5:] for x in body.splitlines() if x.startswith(b"data:")):
            try:
                ev = json.loads(line)
                if isinstance(ev, dict):
                    out.append(ev)
            except (ValueError, RecursionError):
                pass
        return out


def _strip_tools(tools, prefixes: tuple[str, ...]) -> list:
    kept = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        ttype, tname = str(t.get("type") or "").lower(), str(t.get("name") or "").lower()
        if ttype.startswith(prefixes) or tname.startswith(prefixes):
            continue
        kept.append(t)
    return kept


class AnthropicRoute:
    name = "anthropic"
    prefixes = ("anthropic/", "")
    env_key = "ANTHROPIC_API_KEY"
    login_var = "CLAUDE_CODE_OAUTH_TOKEN"
    upstream_env = "SWARMORY_PROXY_ANTHROPIC"
    default_upstream = "https://api.anthropic.com"
    _routes = {("POST", "v1/messages"): True, ("POST", "v1/messages/count_tokens"): False, ("GET", "v1/models"): False}

    def match(self, method: str, subpath: str):
        if (method, subpath) in self._routes:
            return self._routes[method, subpath], subpath, None
        return None

    def signin(self, env: dict, subscription: bool):
        base = (env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        if subscription:
            login = ClaudeCode().signin(env.get(self.login_var) or "")
            if not login:
                return None
            return login.sign, (env.get(self.upstream_env) or login.upstream or base).rstrip("/"), login.expires
        key = env.get(self.env_key) or ""
        if not key:
            return None
        return (lambda hdrs, p: ({**hdrs, "x-api-key": key}, p)), base, None

    def forward(self, route_key: str, req: dict, headers: dict, path: str, query: str, sealed: bool, sign_fn: Callable):
        clean = {k: v for k, v in req.items() if k in ANTHROPIC_FIELDS}
        if sealed and isinstance(clean.get("tools"), list):
            clean["tools"] = _strip_tools(clean["tools"], SEALED_TOOL_PREFIXES)
        hdrs = {k.lower(): v for k, v in headers.items() if k.lower() in ("content-type", "anthropic-version", "anthropic-beta")}
        if sealed and "anthropic-beta" in hdrs:
            safe = [b.strip() for b in hdrs["anthropic-beta"].split(",") if b.strip() in SAFE_SEALED_BETAS]
            if safe:
                hdrs["anthropic-beta"] = ",".join(safe)
            else:
                hdrs.pop("anthropic-beta", None)
        hdrs["content-type"] = "application/json"
        hdrs["accept-encoding"] = "identity"
        hdrs, up_path = sign_fn(hdrs, path)
        return json.dumps(clean).encode(), hdrs, up_path

    def usage(self, body: bytes) -> tuple[str, dict]:
        model = ""
        raw_in = raw_cached = raw_cc = raw_1h = raw_out = 0
        for e in _parse_events(body):
            r = e.get("message") if isinstance(e.get("message"), dict) else e
            model = r.get("model") or model
            u = r.get("usage") or e.get("usage") or {}
            if not isinstance(u, dict):
                continue
            split = u.get("cache_creation")
            if isinstance(split, dict) and split.get("ephemeral_1h_input_tokens"):
                raw_1h = max(raw_1h, int(split["ephemeral_1h_input_tokens"]))
            raw_in = max(raw_in, int(u.get("input_tokens") or 0))
            raw_cached = max(raw_cached, int(u.get("cache_read_input_tokens") or 0))
            raw_cc = max(raw_cc, int(u.get("cache_creation_input_tokens") or 0))
            raw_out = max(raw_out, int(u.get("output_tokens") or 0))
        return model, {"input": raw_in, "cached": raw_cached, "written": max(0, raw_cc - raw_1h) if raw_cc else 0,
                       "written_1h": raw_1h, "output": raw_out}

    def error_body(self, status: int, message: str) -> dict:
        return {"type": "error", "error": {"type": "proxy_error", "message": message}}

    def static_models(self, models: list[str]) -> dict:
        return {"data": [{"id": m, "type": "model"} for m in models]}


class OpenAIRoute:
    name = "openai"
    prefixes = ("openai/",)
    env_key = "OPENAI_API_KEY"
    login_var = "CODEX_AUTH_JSON"
    upstream_env = "SWARMORY_PROXY_OPENAI"
    default_upstream = "https://api.openai.com"
    _routes = {("POST", "v1/responses"): True, ("POST", "v1/chat/completions"): True, ("GET", "v1/models"): False}

    def match(self, method: str, subpath: str):
        if (method, subpath) in self._routes:
            return self._routes[method, subpath], subpath, None
        return None

    def signin(self, env: dict, subscription: bool):
        base = (env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        if subscription:
            login = Codex().signin(env.get(self.login_var) or "")
            if not login:
                return None
            return login.sign, (env.get(self.upstream_env) or login.upstream or base).rstrip("/"), login.expires
        key = env.get(self.env_key) or ""
        if not key:
            return None
        return (lambda hdrs, p: ({**hdrs, "authorization": f"Bearer {key}"}, p)), base, None

    def forward(self, route_key: str, req: dict, headers: dict, path: str, query: str, sealed: bool, sign_fn: Callable):
        clean = {k: v for k, v in req.items() if k in OPENAI_FIELDS.get(route_key, ())}
        if route_key == "v1/chat/completions" and clean.get("stream"):
            opts = clean.get("stream_options") if isinstance(clean.get("stream_options"), dict) else {}
            clean["stream_options"] = {**opts, "include_usage": True}
        if sealed:
            if route_key == "v1/responses":
                clean["store"] = False
            else:
                clean.pop("store", None)
            clean.pop("previous_response_id", None)
            if isinstance(clean.get("tools"), list):
                clean["tools"] = _strip_tools(clean["tools"], SEALED_TOOL_PREFIXES)
        allow_h = ("content-type", "originator", "session_id", "session-id", "user-agent") + (() if sealed else ("openai-beta",))
        hdrs = {k.lower(): v for k, v in headers.items() if k.lower() in allow_h}
        hdrs["content-type"] = "application/json"
        hdrs["accept-encoding"] = "identity"
        hdrs, up_path = sign_fn(hdrs, path)
        return json.dumps(clean).encode(), hdrs, up_path

    def usage(self, body: bytes) -> tuple[str, dict]:
        model = ""
        used = {"input": 0, "cached": 0, "written": 0, "written_1h": 0, "output": 0}
        for e in _parse_events(body):
            r = e.get("response") if isinstance(e.get("response"), dict) else e
            model = r.get("model") or e.get("model") or model
            u = r.get("usage") or e.get("usage") or {}
            if not isinstance(u, dict) or not u:
                continue
            details = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
            cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
            tot_in = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
            out = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
            used.update(input=max(0, tot_in - cached), cached=cached, output=out)
        return model, used

    def error_body(self, status: int, message: str) -> dict:
        return {"error": {"message": message, "type": "proxy_error", "code": "proxy_error"}}

    def static_models(self, models: list[str]) -> dict:
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in models]}


class GeminiRoute:
    name = "google"
    prefixes = ("gemini/", "google/")
    env_key = "GEMINI_API_KEY"
    login_var = None
    upstream_env = "SWARMORY_PROXY_GEMINI"
    default_upstream = "https://generativelanguage.googleapis.com"

    def match(self, method: str, subpath: str):
        if method == "GET" and subpath == "v1beta/models":
            return False, "v1beta/models", None
        if method == "POST" and (m := GEMINI_MODEL_RE.match(subpath)):
            is_call = m[3] != ":countTokens"
            return is_call, f"{m[1]}*{m[3]}", m[2]
        return None

    def signin(self, env: dict, subscription: bool):
        if subscription:
            return None
        key = env.get(self.env_key) or ""
        if not key:
            return None
        base = (env.get(self.upstream_env) or self.default_upstream).rstrip("/").removesuffix("/v1beta")
        return (lambda hdrs, p: ({**hdrs, "x-goog-api-key": key}, p)), base, None

    def forward(self, route_key: str, req: dict, headers: dict, path: str, query: str, sealed: bool, sign_fn: Callable):
        clean = {k: v for k, v in req.items() if k in GEMINI_FIELDS}
        if sealed:
            clean.pop("cachedContent", None)
            clean.pop("cached_content", None)
            if isinstance(clean.get("tools"), list):
                kept = []
                for t in clean["tools"]:
                    if isinstance(t, dict):
                        nt = {k: v for k, v in t.items() if k not in GEMINI_SEALED_KEYS}
                        if nt:
                            kept.append(nt)
                clean["tools"] = kept
        hdrs = {"content-type": "application/json", "accept-encoding": "identity"}
        safe_q = urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k == "alt"])
        up_path = path + (f"?{safe_q}" if safe_q else "")
        hdrs, up_path = sign_fn(hdrs, up_path)
        return json.dumps(clean).encode(), hdrs, up_path

    def usage(self, body: bytes) -> tuple[str, dict]:
        model = ""
        used = {"input": 0, "cached": 0, "written": 0, "written_1h": 0, "output": 0}
        for e in _parse_events(body):
            model = e.get("modelVersion") or model
            u = e.get("usageMetadata")
            if isinstance(u, dict):
                cached = int(u.get("cachedContentTokenCount") or 0)
                prompt = int(u.get("promptTokenCount") or 0)
                out = int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)
                used.update(input=max(0, prompt - cached), cached=cached, output=out)
        return model, used

    def error_body(self, status: int, message: str) -> dict:
        return {"error": {"code": status, "message": message, "status": "PROXY_ERROR"}}

    def static_models(self, models: list[str]) -> dict:
        return {"models": [{"name": f"models/{m}"} for m in models]}


ROUTES_LIST = (OpenAIRoute(), GeminiRoute(), AnthropicRoute())


def resolve_route(method: str, raw_path: str):
    """Returns (route, is_model_call, route_key, subpath, path_model) or None."""
    p = raw_path.strip("/")
    if p.startswith("model/"):
        p = p[len("model/"):]
    for route in ROUTES_LIST:
        for pref in route.prefixes:
            if pref and not p.startswith(pref):
                continue
            sub = p[len(pref):] if pref else p
            if matched := route.match(method, sub):
                is_call, rkey, pmodel = matched
                return route, is_call, rkey, sub, pmodel
    return None

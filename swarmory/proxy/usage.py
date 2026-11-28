"""Incremental streaming usage extraction, safe provider splitting, and offline pricing."""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KNOWN_PROVIDERS: frozenset[str] = frozenset({
    "anthropic",
    "openai",
    "google",
    "gemini",
    "deepseek",
    "openrouter",
    "hf",
    "vllm",
    "compat",
})

SELF_HOSTED_PROVIDERS: frozenset[str] = frozenset({"vllm", "compat"})

TOKEN_BUCKETS: tuple[str, ...] = ("input", "cached", "written", "written_1h", "output")
TIER_RE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")
SNAPSHOT_RE = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2}|\d{3})\Z")
CATALOG_PATH = Path(__file__).with_name("pricing_catalog.json")

# Per-event safety cap so adversarial/huge non-streaming lines never blow up RAM.
MAX_EVENT_BYTES = 4 << 20
MAX_RECORD_TEXT_CHARS = 256_000


def split_model(model: str | None) -> tuple[str | None, str]:
    """Split `<provider>/<model>` ONLY when `<provider>` is in KNOWN_PROVIDERS.

    Preserves org-namespaced model IDs like `Qwen/Qwen3-Coder-30B` intact.
    """
    raw = (model or "").strip()
    if not raw:
        return None, ""
    if "/" in raw:
        head, tail = raw.split("/", 1)
        head_low = head.lower()
        if head_low in KNOWN_PROVIDERS:
            return head_low, tail
    return _infer_provider(raw), raw


def _infer_provider(model: str) -> str | None:
    low = model.lower()
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "codex")):
        return "openai"
    if low.startswith("gemini"):
        return "google"
    if low.startswith("deepseek"):
        return "deepseek"
    return None


def model_provider(model: str | None) -> str | None:
    """Return canonical provider name for a model string, or None if unknown."""
    prov, _ = split_model(model)
    if prov == "gemini":
        return "google"
    return prov


def strip_provider(model: str | None) -> str:
    """Strip a known provider prefix while keeping org/model names intact."""
    _, bare = split_model(model)
    return bare


def is_model_snapshot(observed: str, configured: str) -> bool:
    """True if observed equals configured or appends a strict dated/versioned snapshot suffix."""
    ob, cb = strip_provider(observed), strip_provider(configured)
    return bool(cb) and (
        ob == cb or (ob.startswith(cb + "-") and bool(SNAPSHOT_RE.fullmatch(ob[len(cb):])))
    )


@functools.lru_cache(maxsize=1)
def _raw_catalog() -> dict[str, Any]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def load_pricing_catalog(overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Return bundled offline pricing table merged with optional per-run overrides."""
    base: dict[str, dict[str, Any]] = {
        k: dict(v) for k, v in _raw_catalog().get("models", {}).items() if isinstance(v, dict)
    }
    if overrides:
        for k, v in overrides.items():
            if isinstance(v, dict):
                base[k] = {**base.get(k, {}), **v}
    return base


def lookup_price(
    prices: dict[str, dict[str, Any]],
    model: str,
    asked_model: str = "",
) -> dict[str, Any] | None:
    """Look up a pricing row by exact model, provider-stripped model, or dated snapshot."""
    if not model and not asked_model:
        return None
    bare = strip_provider(model)
    for key in (model, bare):
        if key and isinstance(prices.get(key), dict):
            return prices[key]
    if asked_model and is_model_snapshot(bare, asked_model):
        ab = strip_provider(asked_model)
        for key in (asked_model, ab):
            if key and isinstance(prices.get(key), dict):
                return prices[key]
    # Also allow stripping snapshot suffix directly against catalog keys (e.g. claude-sonnet-4-6-20260101)
    if bare:
        unsnap = SNAPSHOT_RE.sub("", bare)
        if unsnap != bare and isinstance(prices.get(unsnap), dict):
            return prices[unsnap]
    return None


def price_usage(
    prices: dict[str, dict[str, Any]],
    model: str,
    used: dict[str, Any],
    asked_model: str = "",
    *,
    self_hosted: bool = False,
) -> float | None:
    """Compute exact USD cost for usage buckets.

    - Respects OpenRouter `provider_cost` (`usage.cost`) directly when present.
    - Supports 5m & 1h cache creation, cache reads, long-context tiers, and Anthropic `web_searches`.
    - Never double-bills `reasoning` tokens (observability-only).
    - Defaults self-hosted (`vllm`, `compat`, `--upstream-proxy`) models to $0.00.
    """
    provider_cost = used.get("provider_cost")
    if isinstance(provider_cost, (int, float)) and not isinstance(provider_cost, bool) and provider_cost >= 0:
        return round(float(provider_cost), 8)

    prov, _ = split_model(asked_model or model)
    is_self = self_hosted or prov in SELF_HOSTED_PROVIDERS

    if is_self:
        # Self-hosted routes default to $0.00 unless caller explicitly pinned a custom price row for the self-hosted key.
        if asked_model and asked_model in prices and split_model(asked_model)[0] in SELF_HOSTED_PROVIDERS:
            entry = prices[asked_model]
        else:
            return 0.0
    else:
        entry = lookup_price(prices, model, asked_model)
        if entry is None:
            return None

    if "input_cost_per_token" in entry:
        prompt = sum(int(used.get(k, 0) or 0) for k in ("input", "cached", "written", "written_1h"))
        tier = max(
            (int(m[1]) for k in entry if (m := TIER_RE.match(k)) and prompt > int(m[1]) * 1000),
            default=None,
        )

        def rate(name: str, fallback: float = 0.0) -> float:
            keys = ([f"{name}_above_{tier}k_tokens"] if tier else []) + [name]
            for key in keys:
                if entry.get(key) is not None:
                    return float(entry[key])
            return fallback

        fresh = rate("input_cost_per_token")
        write_5m = rate("cache_creation_input_token_cost", fresh)
        write_1h = rate("cache_creation_input_token_cost_above_1hr", write_5m)
        cached_rate = rate("cache_read_input_token_cost", fresh)
        out_rate = rate("output_cost_per_token")
        web_search_rate = float(entry.get("web_search_cost_per_request") or 0.0)

        usd = (
            int(used.get("input", 0) or 0) * fresh
            + int(used.get("cached", 0) or 0) * cached_rate
            + int(used.get("written", 0) or 0) * write_5m
            + int(used.get("written_1h", 0) or 0) * write_1h
            + int(used.get("output", 0) or 0) * out_rate
            + int(used.get("web_searches", 0) or 0) * web_search_rate
        )
        return round(usd, 8)

    if "in" in entry and "out" in entry:
        usd = (
            int(used.get("input", 0) or 0) * float(entry["in"])
            + int(used.get("output", 0) or 0) * float(entry["out"])
        )
        return round(usd, 8)

    return 0.0 if is_self else None


def estimate_usd(
    prices: dict[str, dict[str, Any]],
    model: str,
    body_len: int,
    avg_usd: float = 0.0,
    *,
    self_hosted: bool = False,
) -> float:
    """Estimate USD hold for an outbound model call without charging a fake tax on self-hosted routes."""
    prov, _ = split_model(model)
    if self_hosted or prov in SELF_HOSTED_PROVIDERS:
        return 0.0
    entry = lookup_price(prices, model)
    if entry is None:
        default_est = float(_raw_catalog().get("defaults", {}).get("unknown_cloud_estimate_usd", 0.01))
        return round(max(avg_usd, default_est), 8)
    rate = float(entry.get("input_cost_per_token") or entry.get("in") or 0.0)
    est = max(avg_usd, (body_len / 4.0) * rate)
    return round(max(est, 1e-4) if rate > 0 else est, 8)


@dataclass
class UsageSummary:
    model: str = ""
    input: int = 0
    cached: int = 0
    written: int = 0
    written_1h: int = 0
    output: int = 0
    reasoning: int = 0
    web_searches: int = 0
    provider_cost: float | None = None
    finish_reason: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.input + self.cached + self.written + self.written_1h + self.output

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "input": self.input,
            "cached": self.cached,
            "written": self.written,
            "written_1h": self.written_1h,
            "output": self.output,
            "reasoning": self.reasoning,
            "web_searches": self.web_searches,
        }
        if self.provider_cost is not None:
            out["provider_cost"] = self.provider_cost
        return out


@dataclass
class _ResponseRecorder:
    """Opt-in compact response accumulator for `--record-llm` (never allocated unless recording)."""

    text_parts: list[str] = field(default_factory=list)
    text_len: int = 0
    reasoning_parts: list[str] = field(default_factory=list)
    reasoning_len: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    token_ids: list[int] = field(default_factory=list)
    logprobs: list[Any] = field(default_factory=list)
    raw_non_stream: dict[str, Any] | None = None

    def append_text(self, s: str) -> None:
        if s and self.text_len < MAX_RECORD_TEXT_CHARS:
            piece = s[: MAX_RECORD_TEXT_CHARS - self.text_len]
            self.text_parts.append(piece)
            self.text_len += len(piece)

    def append_reasoning(self, s: str) -> None:
        if s and self.reasoning_len < MAX_RECORD_TEXT_CHARS:
            piece = s[: MAX_RECORD_TEXT_CHARS - self.reasoning_len]
            self.reasoning_parts.append(piece)
            self.reasoning_len += len(piece)

    def build(self) -> dict[str, Any]:
        if self.raw_non_stream is not None:
            return self.raw_non_stream
        out: dict[str, Any] = {}
        if self.text_parts:
            out["text"] = "".join(self.text_parts)
        if self.reasoning_parts:
            out["reasoning"] = "".join(self.reasoning_parts)
        if self.tool_calls:
            out["tool_calls"] = self.tool_calls
        if self.token_ids:
            out["token_ids"] = self.token_ids
        if self.logprobs:
            out["logprobs"] = self.logprobs
        return out


class UsageExtractor:
    """Incremental, streaming-safe usage extractor with O(single event) memory.

    Supports:
    - SSE (`data: {...}\\n\\n`) across arbitrary chunk boundaries
    - Non-streaming JSON objects (`{...}`)
    - Gemini streaming JSON arrays (`[{...}, {...}]`) across arbitrary chunk boundaries
    """

    def __init__(self, protocol: str, content_type: str = "", *, record: bool = False):
        self.protocol = protocol
        self._is_sse = "text/event-stream" in content_type.lower()
        self._mode_decided = self._is_sse
        self._sse_buf = bytearray()
        self._sse_discard = False

        # Incremental JSON object scanner state (handles `{...}` and `[{...}, {...}]`)
        self._json_buf = bytearray()
        self._json_depth = 0
        self._json_in_str = False
        self._json_escape = False
        self._json_discard = False

        # Anthropic cumulative fields across message_start + message_delta
        self._ant_in = 0
        self._ant_cached = 0
        self._ant_cc = 0
        self._ant_5m = 0
        self._ant_1h = 0
        self._ant_out = 0
        self._ant_web_searches = 0

        self.summary = UsageSummary()
        self._recorder = _ResponseRecorder() if record else None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if not self._mode_decided:
            stripped = chunk.lstrip()
            if not stripped:
                return
            if stripped.startswith((b"data:", b"event:", b":")):
                self._is_sse = True
            self._mode_decided = True

        if self._is_sse:
            self._feed_sse(chunk)
        else:
            self._feed_json_stream(chunk)

    def finish(self) -> UsageSummary:
        if self._is_sse and self._sse_buf and not self._sse_discard:
            self._process_sse_line(bytes(self._sse_buf))
            self._sse_buf.clear()
        elif not self._is_sse and self._json_buf and not self._json_discard:
            self._try_parse_json(bytes(self._json_buf))
            self._json_buf.clear()

        if self.protocol == "anthropic":
            self.summary.input = self._ant_in
            self.summary.cached = self._ant_cached
            self.summary.written_1h = self._ant_1h
            self.summary.written = self._ant_5m if self._ant_5m else max(0, self._ant_cc - self._ant_1h)
            self.summary.output = self._ant_out
            self.summary.web_searches = self._ant_web_searches
        return self.summary

    def recorded_response(self) -> dict[str, Any]:
        return self._recorder.build() if self._recorder is not None else {}

    def _feed_sse(self, chunk: bytes) -> None:
        start = 0
        while True:
            nl = chunk.find(b"\n", start)
            if nl == -1:
                rem = chunk[start:]
                if not self._sse_discard:
                    if len(self._sse_buf) + len(rem) > MAX_EVENT_BYTES:
                        self._sse_buf.clear()
                        self._sse_discard = True
                    else:
                        self._sse_buf.extend(rem)
                break
            part = chunk[start:nl]
            if self._sse_discard:
                self._sse_discard = False
            else:
                if self._sse_buf:
                    if len(self._sse_buf) + len(part) <= MAX_EVENT_BYTES:
                        self._sse_buf.extend(part)
                        self._process_sse_line(bytes(self._sse_buf))
                    self._sse_buf.clear()
                else:
                    self._process_sse_line(part)
            start = nl + 1

    def _process_sse_line(self, line: bytes) -> None:
        line = line.strip()
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            return
        self._try_parse_json(payload)

    def _feed_json_stream(self, chunk: bytes) -> None:
        """Scan arbitrary byte chunks for top-level `{...}` JSON objects (single object or JSON array)."""
        for b in chunk:
            if self._json_depth == 0:
                if b == 0x7B:  # '{'
                    self._json_depth = 1
                    self._json_in_str = False
                    self._json_escape = False
                    self._json_discard = False
                    self._json_buf.clear()
                    self._json_buf.append(b)
                continue

            if not self._json_discard:
                if len(self._json_buf) < MAX_EVENT_BYTES:
                    self._json_buf.append(b)
                else:
                    self._json_buf.clear()
                    self._json_discard = True

            if self._json_in_str:
                if self._json_escape:
                    self._json_escape = False
                elif b == 0x5C:  # '\\'
                    self._json_escape = True
                elif b == 0x22:  # '"'
                    self._json_in_str = False
            else:
                if b == 0x22:  # '"'
                    self._json_in_str = True
                elif b == 0x7B:  # '{'
                    self._json_depth += 1
                elif b == 0x7D:  # '}'
                    self._json_depth -= 1
                    if self._json_depth == 0:
                        if not self._json_discard:
                            self._try_parse_json(bytes(self._json_buf), non_stream=True)
                        self._json_buf.clear()
                        self._json_discard = False

    def _try_parse_json(self, raw: bytes, *, non_stream: bool = False) -> None:
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        if non_stream and self._recorder is not None and self.protocol != "gemini":
            self._recorder.raw_non_stream = obj
        if self.protocol == "anthropic":
            self._consume_anthropic(obj)
        elif self.protocol == "openai":
            self._consume_openai(obj)
        elif self.protocol == "gemini":
            self._consume_gemini(obj)

    def _consume_anthropic(self, ev: dict[str, Any]) -> None:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        if isinstance(msg.get("model"), str) and msg["model"]:
            self.summary.model = msg["model"]

        delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else None
        stop_reason = (delta.get("stop_reason") if delta else None) or msg.get("stop_reason")
        if isinstance(stop_reason, str) and stop_reason:
            self.summary.finish_reason = stop_reason

        for container in (msg.get("usage"), ev.get("usage")):
            if not isinstance(container, dict):
                continue
            self._ant_in = max(self._ant_in, _as_int(container.get("input_tokens")))
            self._ant_cached = max(self._ant_cached, _as_int(container.get("cache_read_input_tokens")))
            self._ant_cc = max(self._ant_cc, _as_int(container.get("cache_creation_input_tokens")))
            self._ant_out = max(self._ant_out, _as_int(container.get("output_tokens")))

            cc = container.get("cache_creation")
            if isinstance(cc, dict):
                self._ant_5m = max(self._ant_5m, _as_int(cc.get("ephemeral_5m_input_tokens")))
                self._ant_1h = max(self._ant_1h, _as_int(cc.get("ephemeral_1h_input_tokens")))

            stu = container.get("server_tool_use")
            if isinstance(stu, dict):
                self._ant_web_searches = max(
                    self._ant_web_searches,
                    _as_int(stu.get("web_search_requests")),
                )

        if self._recorder is not None and self._recorder.raw_non_stream is None:
            if delta:
                dtype = delta.get("type")
                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                    self._recorder.append_text(delta["text"])
                elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    self._recorder.append_reasoning(delta["thinking"])
            cb = ev.get("content_block")
            if isinstance(cb, dict) and cb.get("type") in ("tool_use", "server_tool_use"):
                self._recorder.tool_calls.append({"id": cb.get("id"), "name": cb.get("name")})

    def _consume_openai(self, ev: dict[str, Any]) -> None:
        resp = ev.get("response") if isinstance(ev.get("response"), dict) else ev
        model = resp.get("model") or ev.get("model")
        if isinstance(model, str) and model:
            self.summary.model = model

        choices = ev.get("choices") if isinstance(ev.get("choices"), list) else []
        first_choice = choices[0] if choices and isinstance(choices[0], dict) else None

        if first_choice:
            fr = first_choice.get("finish_reason")
            if isinstance(fr, str) and fr:
                self.summary.finish_reason = fr
        elif isinstance(resp.get("status"), str) and resp["status"] in ("completed", "incomplete", "failed"):
            self.summary.finish_reason = resp["status"]

        usage = (
            resp.get("usage")
            or ev.get("usage")
            or (first_choice.get("usage") if first_choice else None)
        )
        if isinstance(usage, dict) and usage:
            prompt_details = (
                usage.get("input_tokens_details")
                or usage.get("prompt_tokens_details")
                or {}
            )
            if not isinstance(prompt_details, dict):
                prompt_details = {}

            # Fallback chain: prompt_tokens_details.cached_tokens -> prompt_cache_hit_tokens -> cached_tokens
            cached = _first_int(
                prompt_details.get("cached_tokens"),
                usage.get("prompt_cache_hit_tokens"),
                usage.get("cached_tokens"),
            )

            written = _first_int(
                usage.get("cache_write_tokens"),
                prompt_details.get("cache_write_tokens"),
                usage.get("cache_creation_input_tokens"),
            )

            if usage.get("prompt_cache_miss_tokens") is not None:
                fresh_in = _as_int(usage.get("prompt_cache_miss_tokens"))
            else:
                total_in = _first_int(usage.get("input_tokens"), usage.get("prompt_tokens"))
                fresh_in = max(0, total_in - cached)

            out_tokens = _first_int(usage.get("output_tokens"), usage.get("completion_tokens"))

            out_details = (
                usage.get("output_tokens_details")
                or usage.get("completion_tokens_details")
                or {}
            )
            if not isinstance(out_details, dict):
                out_details = {}
            reasoning = _first_int(
                out_details.get("reasoning_tokens"),
                usage.get("reasoning_tokens"),
            )

            self.summary.input = fresh_in
            self.summary.cached = cached
            self.summary.written = written
            self.summary.output = out_tokens
            self.summary.reasoning = reasoning

            cost = usage.get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                self.summary.provider_cost = float(cost)

        if self._recorder is not None and self._recorder.raw_non_stream is None:
            if first_choice:
                delta = first_choice.get("delta") if isinstance(first_choice.get("delta"), dict) else None
                if delta:
                    if isinstance(delta.get("content"), str):
                        self._recorder.append_text(delta["content"])
                    rc = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(rc, str):
                        self._recorder.append_reasoning(rc)
                    if isinstance(delta.get("tool_calls"), list):
                        self._recorder.tool_calls.extend(
                            tc for tc in delta["tool_calls"] if isinstance(tc, dict)
                        )
                if isinstance(first_choice.get("token_ids"), list):
                    self._recorder.token_ids.extend(
                        int(t) for t in first_choice["token_ids"] if isinstance(t, int)
                    )
                if first_choice.get("logprobs") is not None:
                    self._recorder.logprobs.append(first_choice["logprobs"])
            if isinstance(ev.get("token_ids"), list):
                self._recorder.token_ids.extend(
                    int(t) for t in ev["token_ids"] if isinstance(t, int)
                )
            if ev.get("type") == "response.output_text.delta" and isinstance(ev.get("delta"), str):
                self._recorder.append_text(ev["delta"])

    def _consume_gemini(self, ev: dict[str, Any]) -> None:
        if isinstance(ev.get("modelVersion"), str) and ev["modelVersion"]:
            self.summary.model = ev["modelVersion"]

        candidates = ev.get("candidates") if isinstance(ev.get("candidates"), list) else []
        first_cand = candidates[0] if candidates and isinstance(candidates[0], dict) else None
        if first_cand:
            fr = first_cand.get("finishReason")
            if isinstance(fr, str) and fr:
                self.summary.finish_reason = fr
            if self._recorder is not None:
                parts = (first_cand.get("content") or {}).get("parts") or []
                for p in parts if isinstance(parts, list) else ():
                    if isinstance(p, dict):
                        if isinstance(p.get("text"), str):
                            if p.get("thought"):
                                self._recorder.append_reasoning(p["text"])
                            else:
                                self._recorder.append_text(p["text"])
                        elif isinstance(p.get("functionCall"), dict):
                            self._recorder.tool_calls.append(p["functionCall"])

        u = ev.get("usageMetadata")
        if isinstance(u, dict):
            cached = _as_int(u.get("cachedContentTokenCount"))
            prompt = _as_int(u.get("promptTokenCount")) + _as_int(u.get("toolUsePromptTokenCount"))
            thoughts = _as_int(u.get("thoughtsTokenCount"))
            candidates_toks = _as_int(u.get("candidatesTokenCount"))
            self.summary.input = max(0, prompt - cached)
            self.summary.cached = cached
            self.summary.reasoning = thoughts
            self.summary.output = candidates_toks + thoughts


def _as_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _first_int(*vals: Any) -> int:
    for v in vals:
        if v is not None and not isinstance(v, bool):
            return _as_int(v)
    return 0

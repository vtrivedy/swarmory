"""Incremental streaming usage extraction, safe provider splitting, and async LiteLLM pricing."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

KNOWN_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai", "google", "gemini"})
SELF_HOSTED_PROVIDERS: frozenset[str] = frozenset()
PRIMARY_LITELLM_PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "gemini")
ALLOWED_LITELLM_PROVIDERS: frozenset[str] = frozenset((*PRIMARY_LITELLM_PROVIDERS, "vertex_ai-language-models"))

TIER_RE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens\Z")
PRICE_KEY_RE = re.compile(
    r"^(?:input_cost_per_token|output_cost_per_token|cache_read_input_token_cost"
    r"|cache_creation_input_token_cost|cache_creation_input_token_cost_above_1hr)"
    r"(?:_above_\d+k_tokens)?\Z"
)
SNAPSHOT_RE = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2}|\d{3})\Z")
_JSON_STRUCT_RE = re.compile(rb'["{}\[\]]')
_JSON_STR_RE = re.compile(rb'["\\]')

LITELLM_PRICES_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
DEFAULT_CACHE_TTL_S = 86400.0
MAX_EVENT_BYTES = 4 << 20
MAX_RECORD_TEXT_CHARS = 256_000


def _price_entry(
    inp: float,
    out: float,
    cache_read: float | None = None,
    *,
    anthropic: bool = False,
    over_200k: tuple[float, ...] | None = None,
) -> dict[str, float]:
    e: dict[str, float] = {
        "input_cost_per_token": inp / 1e6,
        "output_cost_per_token": out / 1e6,
        "cache_read_input_token_cost": ((inp * 0.1) if anthropic else float(cache_read or 0.0)) / 1e6,
    }
    if anthropic:
        e["cache_creation_input_token_cost"] = (inp * 1.25) / 1e6
        e["cache_creation_input_token_cost_above_1hr"] = (inp * 2.0) / 1e6
        e["web_search_cost_per_request"] = 0.01
    if over_200k is not None:
        oi, oo = over_200k[0], over_200k[1]
        ocr = (oi * 0.1) if anthropic else over_200k[2]
        e["input_cost_per_token_above_200k_tokens"] = oi / 1e6
        e["output_cost_per_token_above_200k_tokens"] = oo / 1e6
        e["cache_read_input_token_cost_above_200k_tokens"] = ocr / 1e6
        if anthropic:
            e["cache_creation_input_token_cost_above_200k_tokens"] = (oi * 1.25) / 1e6
            e["cache_creation_input_token_cost_above_1hr_above_200k_tokens"] = (oi * 2.0) / 1e6
    return e


# Compact embedded offline fallback (~19 active models across Anthropic, OpenAI, Gemini).
# Live pricing is refreshed asynchronously from LiteLLM's model_prices_and_context_window.json.
FALLBACK_PRICES: dict[str, dict[str, float]] = {
    "claude-opus-4-6": _price_entry(5.0, 25.0, anthropic=True),
    "claude-opus-4-5": _price_entry(5.0, 25.0, anthropic=True),
    "claude-opus-5-5": _price_entry(4.0, 20.0, anthropic=True),
    "claude-sonnet-4-6": _price_entry(3.0, 15.0, anthropic=True, over_200k=(6.0, 22.5)),
    "claude-sonnet-4-5": _price_entry(3.0, 15.0, anthropic=True, over_200k=(6.0, 22.5)),
    "claude-haiku-4-5": _price_entry(1.0, 5.0, anthropic=True),
    "claude-3-5-sonnet": _price_entry(3.0, 15.0, anthropic=True),
    "gpt-5.4": _price_entry(2.5, 15.0, 0.25),
    "gpt-5.4-mini": _price_entry(0.75, 4.5, 0.075),
    "gpt-6-astra": _price_entry(2.5, 15.0, 0.25),
    "gpt-6.1-sol": _price_entry(2.0, 10.0, 0.2),
    "gpt-6.2-astra": _price_entry(2.5, 15.0, 0.25),
    "gpt-4.1": _price_entry(2.0, 8.0, 0.5),
    "o3": _price_entry(2.0, 8.0, 0.5),
    "o4-mini": _price_entry(1.1, 4.4, 0.275),
    "gemini-2.5-pro": _price_entry(1.25, 10.0, 0.125, over_200k=(2.5, 15.0, 0.25)),
    "gemini-2.5-flash": _price_entry(0.3, 2.5, 0.03),
    "gemini-3-pro": _price_entry(2.0, 12.0, 0.2, over_200k=(4.0, 18.0, 0.4)),
    "gemini-4-neon": _price_entry(2.0, 12.0, 0.2, over_200k=(4.0, 18.0, 0.4)),
}


def split_model(model: str | None) -> tuple[str | None, str]:
    """Split `<provider>/<model>` ONLY when `<provider>` is in KNOWN_PROVIDERS."""
    raw = (model or "").strip()
    if not raw:
        return None, ""
    if "/" in raw:
        head, tail = raw.split("/", 1)
        if head.lower() in KNOWN_PROVIDERS:
            return head.lower(), tail
    low = raw.lower()
    if low.startswith("claude"):
        return "anthropic", raw
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "codex")):
        return "openai", raw
    if low.startswith("gemini"):
        return "google", raw
    return None, raw


def model_provider(model: str | None) -> str | None:
    prov, _ = split_model(model)
    return "google" if prov == "gemini" else prov


def strip_provider(model: str | None) -> str:
    return split_model(model)[1]


def is_model_snapshot(observed: str, configured: str) -> bool:
    ob, cb = strip_provider(observed), strip_provider(configured)
    return bool(cb) and (ob == cb or (ob.startswith(cb + "-") and bool(SNAPSHOT_RE.fullmatch(ob[len(cb):]))))


def _default_pricing_cache_path() -> Path:
    if p := os.environ.get("SWARMORY_PRICING_CACHE"):
        return Path(p).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg).expanduser() if xdg else (Path.home() / ".cache")) / "swarmory" / "pricing_cache.json"


def _num(val: Any) -> float | None:
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def parse_litellm(data: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Filter & normalize LiteLLM model_prices_and_context_window.json to native providers only."""
    out: dict[str, dict[str, float]] = {}
    if not isinstance(data, dict):
        return out
    primary: list[tuple[int, str, str, dict[str, float]]] = []
    vertex: list[tuple[str, dict[str, float]]] = []
    for mid, mobj in data.items():
        if mid == "sample_spec" or not isinstance(mobj, dict):
            continue
        prov = mobj.get("litellm_provider")
        if prov not in ALLOWED_LITELLM_PROVIDERS:
            continue
        if mid.startswith(f"{prov}/"):
            bare = mid[len(prov) + 1 :]
        elif prov == "vertex_ai-language-models" and mid.startswith("vertex_ai/"):
            bare = mid[len("vertex_ai/") :]
        else:
            bare = strip_provider(mid)
        if not bare or "/" in bare or bare.startswith("ft:") or ":" in bare:
            continue
        entry = {
            k: num
            for k, v in mobj.items()
            if (k == "web_search_cost_per_request" or PRICE_KEY_RE.match(k)) and (num := _num(v)) is not None
        }
        if "input_cost_per_token" not in entry or "output_cost_per_token" not in entry:
            continue
        if prov in PRIMARY_LITELLM_PROVIDERS:
            rank = 0 if mid == bare else (1 if mid == f"{prov}/{bare}" else 2)
            primary.append((rank, bare, mid, entry))
        else:
            vertex.append((bare, entry))
    for _rank, bare, _mid, entry in sorted(primary, key=lambda item: (item[0], item[2])):
        out.setdefault(bare, entry)
    for bare, entry in vertex:
        out.setdefault(bare, entry)
    return out


def load_cached_pricing(cache_path: Path | None = None) -> tuple[dict[str, dict[str, float]], float]:
    """Read local pricing cache from disk without any network I/O."""
    cpath = cache_path or _default_pricing_cache_path()
    if not cpath.is_file():
        return {}, 0.0
    try:
        cached = json.loads(cpath.read_text(encoding="utf-8"))
        if isinstance(cached, dict) and isinstance(cached.get("models"), dict):
            return {k: dict(v) for k, v in cached["models"].items() if isinstance(v, dict)}, float(cached.get("fetched_at", 0.0))
    except Exception:
        pass
    return {}, 0.0


def merge_pricing_tables(
    base: dict[str, dict[str, Any]],
    updates: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Replace per-model pricing entries atomically (never partial-merging stale token/cache rates)."""
    out = {k: dict(v) for k, v in base.items() if isinstance(v, dict)}
    for k, v in (updates or {}).items():
        if not isinstance(v, dict):
            continue
        entry = dict(v)
        if "web_search_cost_per_request" not in entry and isinstance(prev := out.get(k), dict):
            if (ws := _num(prev.get("web_search_cost_per_request"))) is not None:
                entry["web_search_cost_per_request"] = ws
        out[k] = entry
    return out


async def refresh_pricing_cache(
    *,
    client: httpx.AsyncClient | None = None,
    cache_path: Path | None = None,
    url: str | None = None,
    ttl_seconds: float = DEFAULT_CACHE_TTL_S,
    timeout: float = 10.0,
    force: bool = False,
) -> dict[str, dict[str, float]]:
    """Asynchronously fetch LiteLLM pricing via httpx (or local file via SWARMORY_PROXY_PRICES) & cache on disk."""
    cpath = cache_path or _default_pricing_cache_path()
    env_override = (os.environ.get("SWARMORY_PROXY_PRICES") or "").strip()
    src = (url or env_override or LITELLM_PRICES_URL).strip()
    stale, fetched_at = load_cached_pricing(cpath)
    if not force and not url and not env_override and stale and (time.time() - fetched_at) < ttl_seconds:
        return stale

    raw_data: dict[str, Any] | None = None
    try:
        if src.startswith(("http://", "https://")):
            own = client is None
            http = client or httpx.AsyncClient(http2=False, timeout=timeout, follow_redirects=True)
            try:
                resp = await http.get(src, headers={"User-Agent": "swarmory/0.5"})
                obj = resp.json() if resp.status_code == 200 else None
            finally:
                if own:
                    await http.aclose()
        else:
            path = Path(src.removeprefix("file://")).expanduser()
            obj = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        if isinstance(obj, dict):
            raw_data = obj
    except Exception:
        raw_data = None

    if raw_data is not None and (parsed := parse_litellm(raw_data)):
        payload = json.dumps({"fetched_at": time.time(), "source": src, "models": parsed}, separators=(",", ":"))

        def _write_cache() -> None:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            tmp = cpath.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(cpath)

        try:
            await asyncio.to_thread(_write_cache)
        except OSError:
            pass
        return parsed
    return stale


def load_pricing_catalog(
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
    cache_path: Path | None = None,
    include_disk_cache: bool | None = None,
) -> dict[str, dict[str, Any]]:
    """Load embedded fallback prices merged with local disk cache (strictly zero network I/O)."""
    base: dict[str, dict[str, Any]] = {k: dict(v) for k, v in FALLBACK_PRICES.items()}
    use_disk = (
        bool(include_disk_cache)
        if include_disk_cache is not None
        else (os.environ.get("SWARMORY_PRICING_OFFLINE", "").lower() not in ("1", "true") and "PYTEST_CURRENT_TEST" not in os.environ)
    )
    if use_disk:
        cached, _ = load_cached_pricing(cache_path)
        if cached:
            base = merge_pricing_tables(base, cached)
    return merge_pricing_tables(base, overrides) if overrides else base


def lookup_price(prices: dict[str, dict[str, Any]], model: str, asked_model: str = "") -> dict[str, Any] | None:
    if not model and not asked_model:
        return None
    bare = strip_provider(model)
    for key in (model, bare):
        if key and isinstance(prices.get(key), dict):
            return prices[key]
    if asked_model and is_model_snapshot(bare, asked_model):
        for key in (asked_model, strip_provider(asked_model)):
            if key and isinstance(prices.get(key), dict):
                return prices[key]
    if bare and (unsnap := SNAPSHOT_RE.sub("", bare)) != bare and isinstance(prices.get(unsnap), dict):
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
    """Compute exact USD cost (5m/1h cache, long-context tiers, web_search, $0 self-hosted, None if unpriced)."""
    if self_hosted:
        return 0.0
    entry = lookup_price(prices, model, asked_model)
    if entry is None or "input_cost_per_token" not in entry:
        return None

    prompt = sum(_as_int(used.get(k)) for k in ("input", "cached", "written", "written_1h"))
    tier = max((int(m[1]) for k in entry if (m := TIER_RE.match(k)) and prompt > int(m[1]) * 1000), default=None)

    def rate(name: str, fallback: float = 0.0) -> float:
        for key in (([f"{name}_above_{tier}k_tokens"] if tier else []) + [name]):
            if entry.get(key) is not None:
                return float(entry[key])
        return fallback

    fresh = rate("input_cost_per_token")
    w5m = rate("cache_creation_input_token_cost", fresh)
    usd = (
        _as_int(used.get("input")) * fresh
        + _as_int(used.get("cached")) * rate("cache_read_input_token_cost", fresh)
        + _as_int(used.get("written")) * w5m
        + _as_int(used.get("written_1h")) * rate("cache_creation_input_token_cost_above_1hr", w5m)
        + _as_int(used.get("output")) * rate("output_cost_per_token")
        + _as_int(used.get("web_searches")) * float(entry.get("web_search_cost_per_request") or 0.0)
    )
    return round(usd, 8)


def estimate_usd(
    prices: dict[str, dict[str, Any]],
    model: str,
    body_len: int,
    avg_usd: float = 0.0,
    *,
    self_hosted: bool = False,
) -> float:
    """Pre-call hold estimate (returns 0.0 for self-hosted or unpriced models; never fabricates $0.01)."""
    if self_hosted or (entry := lookup_price(prices, model)) is None:
        return 0.0
    rate = float(entry.get("input_cost_per_token") or 0.0)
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
    finish_reason: str | None = None
    completed: bool = False

    @property
    def total_tokens(self) -> int:
        return self.input + self.cached + self.written + self.written_1h + self.output

    def to_dict(self) -> dict[str, Any]:
        return {
            "input": self.input,
            "cached": self.cached,
            "written": self.written,
            "written_1h": self.written_1h,
            "output": self.output,
            "reasoning": self.reasoning,
            "web_searches": self.web_searches,
        }


@dataclass
class _ResponseRecorder:
    """Opt-in compact response accumulator for `--record-llm`."""

    parts: dict[str, list[str]] = field(default_factory=lambda: {"text": [], "reasoning": []})
    lens: dict[str, int] = field(default_factory=lambda: {"text": 0, "reasoning": 0})
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    raw_non_stream: dict[str, Any] | None = None

    def add_text(self, s: str, *, reasoning: bool = False) -> None:
        key = "reasoning" if reasoning else "text"
        if not s or self.lens[key] >= MAX_RECORD_TEXT_CHARS:
            return
        piece = s[: MAX_RECORD_TEXT_CHARS - self.lens[key]]
        self.parts[key].append(piece)
        self.lens[key] += len(piece)

    def build(self) -> dict[str, Any]:
        if self.raw_non_stream is not None:
            return self.raw_non_stream
        out: dict[str, Any] = {k: "".join(v) for k, v in self.parts.items() if v}
        if self.tool_calls:
            out["tool_calls"] = self.tool_calls
        return out


class UsageExtractor:
    """Incremental, streaming-safe usage extractor with O(single event) memory."""

    def __init__(self, protocol: str, content_type: str = "", *, record: bool = False):
        self.protocol = protocol
        self._is_sse = "text/event-stream" in content_type.lower()
        self._mode_decided = self._is_sse
        self._sse_buf, self._sse_discard = bytearray(), False
        self._json_buf, self._json_depth = bytearray(), 0
        self._json_in_str = self._json_escape = self._json_discard = False
        self._json_in_array = self._json_root_seen = False
        self._ant_cc = self._ant_5m = 0
        self.summary = UsageSummary()
        self._rec = _ResponseRecorder() if record else None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if not self._mode_decided:
            if not (stripped := chunk.lstrip()):
                return
            self._is_sse = stripped.startswith((b"data:", b"event:", b":"))
            self._mode_decided = True
        (self._feed_sse if self._is_sse else self._feed_json)(chunk)

    def finish(self) -> UsageSummary:
        if self._is_sse and self._sse_buf and not self._sse_discard:
            self._process_sse_line(bytes(self._sse_buf))
            self._sse_buf.clear()
        elif not self._is_sse and self._json_buf and not self._json_discard:
            self._parse_obj(bytes(self._json_buf), non_stream=not self._json_in_array)
            self._json_buf.clear()
        return self.summary

    def recorded_response(self) -> dict[str, Any]:
        return self._rec.build() if self._rec is not None else {}

    def _feed_sse(self, chunk: bytes) -> None:
        start = 0
        while (nl := chunk.find(b"\n", start)) != -1:
            part = chunk[start:nl]
            if self._sse_discard:
                self._sse_discard = False
            elif self._sse_buf:
                if len(self._sse_buf) + len(part) <= MAX_EVENT_BYTES:
                    self._sse_buf.extend(part)
                    self._process_sse_line(bytes(self._sse_buf))
                self._sse_buf.clear()
            else:
                self._process_sse_line(part)
            start = nl + 1
        rem = chunk[start:]
        if rem and not self._sse_discard:
            if len(self._sse_buf) + len(rem) > MAX_EVENT_BYTES:
                self._sse_buf.clear()
                self._sse_discard = True
            else:
                self._sse_buf.extend(rem)

    def _process_sse_line(self, line: bytes) -> None:
        s = line.strip()
        if not s.startswith(b"data:"):
            return
        payload = s[5:].strip()
        if payload == b"[DONE]":
            self.summary.completed = True
        elif payload:
            self._parse_obj(payload)

    def _append_json(self, seg: bytes) -> None:
        if self._json_discard or not seg:
            return
        if len(self._json_buf) + len(seg) <= MAX_EVENT_BYTES:
            self._json_buf.extend(seg)
        else:
            self._json_buf.clear()
            self._json_discard = True

    def _feed_json(self, chunk: bytes) -> None:
        """C-accelerated incremental JSON object/array scanner (O(single event) memory)."""
        pos, n = 0, len(chunk)
        while pos < n:
            if self._json_depth == 0:
                if (m := _JSON_STRUCT_RE.search(chunk, pos)) is None:
                    return
                b, pos = chunk[m.start()], m.start() + 1
                if b == 0x5B and not self._json_root_seen:  # '['
                    self._json_root_seen = self._json_in_array = True
                elif b == 0x5D and self._json_in_array:  # ']'
                    self._json_in_array, self.summary.completed = False, True
                elif b == 0x7B:  # '{'
                    self._json_root_seen, self._json_depth = True, 1
                    self._json_in_str = self._json_escape = self._json_discard = False
                    self._json_buf = bytearray(b"{")
                continue

            if self._json_in_str and self._json_escape:
                self._json_escape = False
                self._append_json(chunk[pos : pos + 1])
                pos += 1
                continue

            pat = _JSON_STR_RE if self._json_in_str else _JSON_STRUCT_RE
            if (m := pat.search(chunk, pos)) is None:
                self._append_json(chunk[pos:])
                return
            end, b = m.start() + 1, chunk[m.start()]
            self._append_json(chunk[pos:end])
            pos = end
            if self._json_in_str:
                if b == 0x5C:  # '\'
                    self._json_escape = True
                else:  # '"'
                    self._json_in_str = False
            elif b == 0x22:  # '"'
                self._json_in_str = True
            elif b == 0x7B:  # '{'
                self._json_depth += 1
            elif b == 0x7D:  # '}'
                self._json_depth -= 1
                if self._json_depth == 0:
                    if not self._json_discard:
                        self._parse_obj(bytes(self._json_buf), non_stream=not self._json_in_array)
                    self._json_buf.clear()
                    self._json_discard = False

    def _parse_obj(self, raw: bytes, *, non_stream: bool = False) -> None:
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        if non_stream and self._rec is not None and self.protocol != "gemini":
            self._rec.raw_non_stream = obj
        if self.protocol == "anthropic":
            self._consume_anthropic(obj, non_stream=non_stream)
        elif self.protocol == "openai":
            self._consume_openai(obj, non_stream=non_stream)
        elif self.protocol == "gemini":
            self._consume_gemini(obj, non_stream=non_stream)

    def _consume_anthropic(self, ev: dict[str, Any], *, non_stream: bool) -> None:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        if isinstance(msg.get("model"), str) and msg["model"]:
            self.summary.model = msg["model"]
        delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else None
        if isinstance(stop := (delta.get("stop_reason") if delta else None) or msg.get("stop_reason"), str) and stop:
            self.summary.finish_reason, self.summary.completed = stop, True
        if ev.get("type") == "message_stop" or non_stream:
            self.summary.completed = True

        s = self.summary
        for u in (msg.get("usage"), ev.get("usage")):
            if not isinstance(u, dict):
                continue
            s.input = max(s.input, _as_int(u.get("input_tokens")))
            s.cached = max(s.cached, _as_int(u.get("cache_read_input_tokens")))
            self._ant_cc = max(self._ant_cc, _as_int(u.get("cache_creation_input_tokens")))
            s.output = max(s.output, _as_int(u.get("output_tokens")))
            if isinstance(cc := u.get("cache_creation"), dict):
                self._ant_5m = max(self._ant_5m, _as_int(cc.get("ephemeral_5m_input_tokens")))
                s.written_1h = max(s.written_1h, _as_int(cc.get("ephemeral_1h_input_tokens")))
            if isinstance(stu := u.get("server_tool_use"), dict):
                s.web_searches = max(s.web_searches, _as_int(stu.get("web_search_requests")))
            s.written = self._ant_5m or max(0, self._ant_cc - s.written_1h)

        if self._rec is not None and self._rec.raw_non_stream is None:
            if delta:
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    self._rec.add_text(delta["text"])
                elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    self._rec.add_text(delta["thinking"], reasoning=True)
            if isinstance(cb := ev.get("content_block"), dict) and cb.get("type") in ("tool_use", "server_tool_use"):
                self._rec.tool_calls.append({"id": cb.get("id"), "name": cb.get("name")})

    def _consume_openai(self, ev: dict[str, Any], *, non_stream: bool) -> None:
        resp = ev.get("response") if isinstance(ev.get("response"), dict) else ev
        if isinstance(model := resp.get("model") or ev.get("model"), str) and model:
            self.summary.model = model
        choices = ev.get("choices") if isinstance(ev.get("choices"), list) else []
        first = choices[0] if choices and isinstance(choices[0], dict) else None
        if first and isinstance(fr := first.get("finish_reason"), str) and fr:
            self.summary.finish_reason, self.summary.completed = fr, True
        elif isinstance(st := resp.get("status"), str) and st in ("completed", "incomplete", "failed"):
            self.summary.finish_reason = st
            if st == "completed":
                self.summary.completed = True
        if ev.get("type") in ("response.completed", "response.done") or non_stream:
            self.summary.completed = True

        u = resp.get("usage") or ev.get("usage") or (first.get("usage") if first else None)
        if isinstance(u, dict) and u:
            pdet = u.get("input_tokens_details") or u.get("prompt_tokens_details")
            pdet = pdet if isinstance(pdet, dict) else {}
            odet = u.get("output_tokens_details") or u.get("completion_tokens_details")
            odet = odet if isinstance(odet, dict) else {}
            cached = _first_int(pdet.get("cached_tokens"), u.get("cached_tokens"))
            written = _first_int(u.get("cache_write_tokens"), pdet.get("cache_write_tokens"), u.get("cache_creation_input_tokens"))
            total_prompt = _first_int(u.get("input_tokens"), u.get("prompt_tokens"))
            self.summary.input, self.summary.cached, self.summary.written = max(0, total_prompt - cached - written), cached, written
            self.summary.output = _first_int(u.get("output_tokens"), u.get("completion_tokens"))
            self.summary.reasoning = _first_int(odet.get("reasoning_tokens"), u.get("reasoning_tokens"))

        if self._rec is not None and self._rec.raw_non_stream is None:
            if first and isinstance(delta := first.get("delta"), dict):
                if isinstance(delta.get("content"), str):
                    self._rec.add_text(delta["content"])
                if isinstance(rc := delta.get("reasoning_content") or delta.get("reasoning"), str):
                    self._rec.add_text(rc, reasoning=True)
                if isinstance(delta.get("tool_calls"), list):
                    self._rec.tool_calls.extend(tc for tc in delta["tool_calls"] if isinstance(tc, dict))
            if ev.get("type") == "response.output_text.delta" and isinstance(ev.get("delta"), str):
                self._rec.add_text(ev["delta"])

    def _consume_gemini(self, ev: dict[str, Any], *, non_stream: bool = False) -> None:
        if non_stream:
            self.summary.completed = True
        if isinstance(ev.get("modelVersion"), str) and ev["modelVersion"]:
            self.summary.model = ev["modelVersion"]
        cands = ev.get("candidates") if isinstance(ev.get("candidates"), list) else []
        first = cands[0] if cands and isinstance(cands[0], dict) else None
        if first:
            if isinstance(fr := first.get("finishReason"), str) and fr:
                self.summary.finish_reason, self.summary.completed = fr, True
            if self._rec is not None:
                for p in ((first.get("content") or {}).get("parts") or ()):
                    if isinstance(p, dict):
                        if isinstance(p.get("text"), str):
                            self._rec.add_text(p["text"], reasoning=bool(p.get("thought")))
                        elif isinstance(p.get("functionCall"), dict):
                            self._rec.tool_calls.append(p["functionCall"])
        if isinstance(u := ev.get("usageMetadata"), dict):
            cached = _as_int(u.get("cachedContentTokenCount"))
            prompt = _as_int(u.get("promptTokenCount")) + _as_int(u.get("toolUsePromptTokenCount"))
            thoughts = _as_int(u.get("thoughtsTokenCount"))
            self.summary.input, self.summary.cached = max(0, prompt - cached), cached
            self.summary.reasoning = thoughts
            self.summary.output = _as_int(u.get("candidatesTokenCount")) + thoughts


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

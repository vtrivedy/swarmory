"""Incremental streaming usage extraction, safe provider splitting, and offline pricing."""

from __future__ import annotations

import functools
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.request import Request as UrlRequest, urlopen

KNOWN_PROVIDERS: frozenset[str] = frozenset({
    "anthropic", "openai", "google", "gemini", "deepseek", "openrouter", "hf", "vllm", "compat",
})
SELF_HOSTED_PROVIDERS: frozenset[str] = frozenset({"vllm", "compat"})
TIER_RE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")
SNAPSHOT_RE = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2}|\d{3})\Z")
CATALOG_PATH = Path(__file__).with_name("pricing_catalog.json")
MODELS_DEV_URL = "https://models.dev/api.json"
LITELLM_PRICES_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
DEFAULT_CACHE_TTL_S = 86400.0
MAX_EVENT_BYTES = 4 << 20
MAX_RECORD_TEXT_CHARS = 256_000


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
    if low.startswith("deepseek"):
        return "deepseek", raw
    return None, raw


def model_provider(model: str | None) -> str | None:
    prov, _ = split_model(model)
    return "google" if prov == "gemini" else prov


def strip_provider(model: str | None) -> str:
    return split_model(model)[1]


def is_model_snapshot(observed: str, configured: str) -> bool:
    ob, cb = strip_provider(observed), strip_provider(configured)
    return bool(cb) and (ob == cb or (ob.startswith(cb + "-") and bool(SNAPSHOT_RE.fullmatch(ob[len(cb):]))))


@functools.lru_cache(maxsize=1)
def _raw_catalog() -> dict[str, Any]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _default_pricing_cache_path() -> Path:
    if p := os.environ.get("SWARMORY_PRICING_CACHE"):
        return Path(p).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return base / "swarmory" / "pricing_cache.json"


def _num(val: Any) -> float | None:
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def parse_models_dev(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize https://models.dev/api.json ($/1M tokens) into Swarmory per-token pricing entries."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(data, dict):
        return out
    preferred = ("anthropic", "openai", "google", "deepseek", "xai", "mistral", "moonshotai", "zhipuai")
    order = [p for p in preferred if p in data] + [p for p in sorted(data) if p not in preferred]

    def _entry_from_cost(cost: dict[str, Any]) -> dict[str, Any] | None:
        cin, cout = _num(cost.get("input")), _num(cost.get("output"))
        if cin is None or cout is None:
            return None
        e: dict[str, Any] = {"input_cost_per_token": cin / 1e6, "output_cost_per_token": cout / 1e6}
        if (cr := _num(cost.get("cache_read"))) is not None:
            e["cache_read_input_token_cost"] = cr / 1e6
        if (cw := _num(cost.get("cache_write"))) is not None:
            e["cache_creation_input_token_cost"] = cw / 1e6
        over = cost.get("context_over_200k")
        if isinstance(over, dict):
            if (oi := _num(over.get("input"))) is not None:
                e["input_cost_per_token_above_200k_tokens"] = oi / 1e6
            if (oo := _num(over.get("output"))) is not None:
                e["output_cost_per_token_above_200k_tokens"] = oo / 1e6
            if (ocr := _num(over.get("cache_read"))) is not None:
                e["cache_read_input_token_cost_above_200k_tokens"] = ocr / 1e6
            if (ocw := _num(over.get("cache_write"))) is not None:
                e["cache_creation_input_token_cost_above_200k_tokens"] = ocw / 1e6
        return e

    for prov in order:
        pobj = data.get(prov)
        models = pobj.get("models") if isinstance(pobj, dict) else None
        if not isinstance(models, dict):
            continue
        for mid, mobj in models.items():
            if not isinstance(mobj, dict) or not isinstance(mobj.get("cost"), dict):
                continue
            entry = _entry_from_cost(mobj["cost"])
            if entry is None:
                continue
            bare = mid.split("/", 1)[1] if "/" in mid else mid
            out.setdefault(bare, entry)
            if "/" in mid:
                out.setdefault(mid, entry)
            elif prov in KNOWN_PROVIDERS:
                out.setdefault(f"{prov}/{mid}", entry)
    return out


def parse_litellm(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize LiteLLM model_prices_and_context_window.json into Swarmory per-token pricing entries."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(data, dict):
        return out
    keep = (
        "input_cost_per_token", "output_cost_per_token", "cache_read_input_token_cost",
        "cache_creation_input_token_cost", "cache_creation_input_token_cost_above_1hr",
        "input_cost_per_token_above_200k_tokens", "output_cost_per_token_above_200k_tokens",
        "cache_read_input_token_cost_above_200k_tokens", "cache_creation_input_token_cost_above_200k_tokens",
        "cache_creation_input_token_cost_above_1hr_above_200k_tokens", "web_search_cost_per_request",
    )
    for mid, mobj in data.items():
        if not isinstance(mobj, dict) or _num(mobj.get("input_cost_per_token")) is None or _num(mobj.get("output_cost_per_token")) is None:
            continue
        entry = {k: float(mobj[k]) for k in keep if _num(mobj.get(k)) is not None}
        bare = strip_provider(mid)
        if bare and "." not in bare.split("/", 1)[0]:
            out.setdefault(bare, entry)
        out.setdefault(mid, entry)
    return out


def _fetch_json(url: str, timeout: float) -> dict[str, Any] | None:
    try:
        req = UrlRequest(url, headers={"User-Agent": "swarmory/0.4"})
        with urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8"))
            return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def refresh_pricing_cache(
    *,
    cache_path: Path | None = None,
    ttl_seconds: float = DEFAULT_CACHE_TTL_S,
    timeout: float = 5.0,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """Load/refresh merged models.dev + LiteLLM pricing from local disk cache (24h TTL, graceful offline fallback)."""
    cpath = cache_path or _default_pricing_cache_path()
    stale: dict[str, dict[str, Any]] = {}
    if cpath.is_file():
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("models"), dict):
                stale = cached["models"]
                if not force and (time.time() - float(cached.get("fetched_at", 0.0))) < ttl_seconds:
                    return stale
        except Exception:
            pass

    merged: dict[str, dict[str, Any]] = {}
    if md := _fetch_json(MODELS_DEV_URL, timeout=timeout):
        merged.update(parse_models_dev(md))
    if ll := _fetch_json(LITELLM_PRICES_URL, timeout=timeout):
        for k, v in parse_litellm(ll).items():
            merged.setdefault(k, v)
    if merged:
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            tmp = cpath.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched_at": time.time(), "sources": [MODELS_DEV_URL, LITELLM_PRICES_URL], "models": merged}, separators=(",", ":")), encoding="utf-8")
            tmp.replace(cpath)
        except OSError:
            pass
        return merged
    return stale


_remote_cache_mem: dict[str, dict[str, Any]] | None = None


def load_pricing_catalog(
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
    allow_remote: bool | None = None,
) -> dict[str, dict[str, Any]]:
    global _remote_cache_mem
    base = {k: dict(v) for k, v in _raw_catalog().get("models", {}).items() if isinstance(v, dict)}
    use_remote = (
        bool(allow_remote)
        if allow_remote is not None
        else (os.environ.get("SWARMORY_PRICING_OFFLINE", "").lower() not in ("1", "true") and "PYTEST_CURRENT_TEST" not in os.environ)
    )
    if use_remote:
        if _remote_cache_mem is None:
            _remote_cache_mem = refresh_pricing_cache()
        for k, v in _remote_cache_mem.items():
            if isinstance(v, dict):
                base[k] = {**base.get(k, {}), **v}
    if overrides:
        for k, v in overrides.items():
            if isinstance(v, dict):
                base[k] = {**base.get(k, {}), **v}
    return base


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
    """Compute exact USD cost; respects OpenRouter cost, 5m/1h cache, tiers, web_search, $0 self-hosted."""
    pcost = used.get("provider_cost")
    if isinstance(pcost, (int, float)) and not isinstance(pcost, bool) and pcost >= 0:
        return round(float(pcost), 8)

    prov, _ = split_model(asked_model or model)
    is_self = self_hosted or prov in SELF_HOSTED_PROVIDERS
    if is_self:
        entry = prices.get(asked_model) if (asked_model and split_model(asked_model)[0] in SELF_HOSTED_PROVIDERS) else None
        if not isinstance(entry, dict):
            return 0.0
    else:
        entry = lookup_price(prices, model, asked_model)
        if entry is None:
            return None

    if "input_cost_per_token" in entry:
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
    if "in" in entry and "out" in entry:
        return round(_as_int(used.get("input")) * float(entry["in"]) + _as_int(used.get("output")) * float(entry["out"]), 8)
    return 0.0 if is_self else None


def estimate_usd(
    prices: dict[str, dict[str, Any]],
    model: str,
    body_len: int,
    avg_usd: float = 0.0,
    *,
    self_hosted: bool = False,
) -> float:
    if self_hosted or split_model(model)[0] in SELF_HOSTED_PROVIDERS:
        return 0.0
    entry = lookup_price(prices, model)
    if entry is None:
        return round(max(avg_usd, float(_raw_catalog().get("defaults", {}).get("unknown_cloud_estimate_usd", 0.01))), 8)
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
    completed: bool = False

    @property
    def total_tokens(self) -> int:
        return self.input + self.cached + self.written + self.written_1h + self.output

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "input": self.input, "cached": self.cached, "written": self.written,
            "written_1h": self.written_1h, "output": self.output,
            "reasoning": self.reasoning, "web_searches": self.web_searches,
        }
        if self.provider_cost is not None:
            out["provider_cost"] = self.provider_cost
        return out


@dataclass
class _ResponseRecorder:
    """Opt-in compact response accumulator for `--record-llm`."""

    text_parts: list[str] = field(default_factory=list)
    text_len: int = 0
    reasoning_parts: list[str] = field(default_factory=list)
    reasoning_len: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    token_ids: list[int] = field(default_factory=list)
    logprobs: list[Any] = field(default_factory=list)
    raw_non_stream: dict[str, Any] | None = None

    def add_text(self, s: str, *, reasoning: bool = False) -> None:
        if not s:
            return
        cur = self.reasoning_len if reasoning else self.text_len
        if cur >= MAX_RECORD_TEXT_CHARS:
            return
        piece = s[: MAX_RECORD_TEXT_CHARS - cur]
        if reasoning:
            self.reasoning_parts.append(piece)
            self.reasoning_len += len(piece)
        else:
            self.text_parts.append(piece)
            self.text_len += len(piece)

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
    """Incremental, streaming-safe usage extractor with O(single event) memory."""

    def __init__(self, protocol: str, content_type: str = "", *, record: bool = False):
        self.protocol = protocol
        self._is_sse = "text/event-stream" in content_type.lower()
        self._mode_decided = self._is_sse
        self._sse_buf, self._sse_discard = bytearray(), False
        self._json_buf, self._json_depth = bytearray(), 0
        self._json_in_str = self._json_escape = self._json_discard = False
        self._ant = [0, 0, 0, 0, 0, 0, 0]  # in, cached, cc, 5m, 1h, out, web_searches
        self.summary = UsageSummary()
        self._rec = _ResponseRecorder() if record else None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if not self._mode_decided:
            stripped = chunk.lstrip()
            if not stripped:
                return
            self._is_sse = stripped.startswith((b"data:", b"event:", b":"))
            self._mode_decided = True
        if self._is_sse:
            self._feed_sse(chunk)
        else:
            self._feed_json(chunk)

    def finish(self) -> UsageSummary:
        if self._is_sse and self._sse_buf and not self._sse_discard:
            self._process_sse_line(bytes(self._sse_buf))
            self._sse_buf.clear()
        elif not self._is_sse and self._json_buf and not self._json_discard:
            self._parse_obj(bytes(self._json_buf))
            self._json_buf.clear()
        if self.protocol == "anthropic":
            a = self._ant
            self.summary.input, self.summary.cached, self.summary.written_1h = a[0], a[1], a[4]
            self.summary.written = a[3] if a[3] else max(0, a[2] - a[4])
            self.summary.output, self.summary.web_searches = a[5], a[6]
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
            return
        if payload:
            self._parse_obj(payload)

    def _feed_json(self, chunk: bytes) -> None:
        for b in chunk:
            if self._json_depth == 0:
                if b == 0x7B:
                    self._json_depth = 1
                    self._json_in_str = self._json_escape = self._json_discard = False
                    self._json_buf = bytearray(b"{")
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
                elif b == 0x5C:
                    self._json_escape = True
                elif b == 0x22:
                    self._json_in_str = False
            elif b == 0x22:
                self._json_in_str = True
            elif b == 0x7B:
                self._json_depth += 1
            elif b == 0x7D:
                self._json_depth -= 1
                if self._json_depth == 0:
                    if not self._json_discard:
                        self._parse_obj(bytes(self._json_buf), non_stream=True)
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
            self._consume_gemini(obj)

    def _consume_anthropic(self, ev: dict[str, Any], *, non_stream: bool) -> None:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        if isinstance(msg.get("model"), str) and msg["model"]:
            self.summary.model = msg["model"]
        delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else None
        stop = (delta.get("stop_reason") if delta else None) or msg.get("stop_reason")
        if isinstance(stop, str) and stop:
            self.summary.finish_reason = stop
            self.summary.completed = True
        if ev.get("type") == "message_stop" or non_stream:
            self.summary.completed = True

        a = self._ant
        for u in (msg.get("usage"), ev.get("usage")):
            if not isinstance(u, dict):
                continue
            a[0] = max(a[0], _as_int(u.get("input_tokens")))
            a[1] = max(a[1], _as_int(u.get("cache_read_input_tokens")))
            a[2] = max(a[2], _as_int(u.get("cache_creation_input_tokens")))
            a[5] = max(a[5], _as_int(u.get("output_tokens")))
            if isinstance(cc := u.get("cache_creation"), dict):
                a[3] = max(a[3], _as_int(cc.get("ephemeral_5m_input_tokens")))
                a[4] = max(a[4], _as_int(cc.get("ephemeral_1h_input_tokens")))
            if isinstance(stu := u.get("server_tool_use"), dict):
                a[6] = max(a[6], _as_int(stu.get("web_search_requests")))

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
            self.summary.finish_reason = fr
            self.summary.completed = True
        elif isinstance(st := resp.get("status"), str) and st in ("completed", "incomplete", "failed"):
            self.summary.finish_reason = st
            if st == "completed":
                self.summary.completed = True
        if ev.get("type") in ("response.completed", "response.done") or non_stream:
            self.summary.completed = True

        u = resp.get("usage") or ev.get("usage") or (first.get("usage") if first else None)
        if isinstance(u, dict) and u:
            pdet = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
            pdet = pdet if isinstance(pdet, dict) else {}
            cached = _first_int(pdet.get("cached_tokens"), u.get("prompt_cache_hit_tokens"), u.get("cached_tokens"))
            written = _first_int(u.get("cache_write_tokens"), pdet.get("cache_write_tokens"), u.get("cache_creation_input_tokens"))
            fresh = (
                _as_int(u["prompt_cache_miss_tokens"])
                if u.get("prompt_cache_miss_tokens") is not None
                else max(0, _first_int(u.get("input_tokens"), u.get("prompt_tokens")) - cached)
            )
            odet = u.get("output_tokens_details") or u.get("completion_tokens_details") or {}
            odet = odet if isinstance(odet, dict) else {}
            self.summary.input, self.summary.cached, self.summary.written = fresh, cached, written
            self.summary.output = _first_int(u.get("output_tokens"), u.get("completion_tokens"))
            self.summary.reasoning = _first_int(odet.get("reasoning_tokens"), u.get("reasoning_tokens"))
            if isinstance(cost := u.get("cost"), (int, float)) and not isinstance(cost, bool) and cost >= 0:
                self.summary.provider_cost = float(cost)

        if self._rec is not None and self._rec.raw_non_stream is None:
            if first:
                if isinstance(delta := first.get("delta"), dict):
                    if isinstance(delta.get("content"), str):
                        self._rec.add_text(delta["content"])
                    if isinstance(rc := delta.get("reasoning_content") or delta.get("reasoning"), str):
                        self._rec.add_text(rc, reasoning=True)
                    if isinstance(delta.get("tool_calls"), list):
                        self._rec.tool_calls.extend(tc for tc in delta["tool_calls"] if isinstance(tc, dict))
                if isinstance(first.get("token_ids"), list):
                    self._rec.token_ids.extend(int(t) for t in first["token_ids"] if isinstance(t, int))
                if first.get("logprobs") is not None:
                    self._rec.logprobs.append(first["logprobs"])
            if isinstance(ev.get("token_ids"), list):
                self._rec.token_ids.extend(int(t) for t in ev["token_ids"] if isinstance(t, int))
            if ev.get("type") == "response.output_text.delta" and isinstance(ev.get("delta"), str):
                self._rec.add_text(ev["delta"])

    def _consume_gemini(self, ev: dict[str, Any]) -> None:
        if isinstance(ev.get("modelVersion"), str) and ev["modelVersion"]:
            self.summary.model = ev["modelVersion"]
        cands = ev.get("candidates") if isinstance(ev.get("candidates"), list) else []
        first = cands[0] if cands and isinstance(cands[0], dict) else None
        if first:
            if isinstance(fr := first.get("finishReason"), str) and fr:
                self.summary.finish_reason = fr
                self.summary.completed = True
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

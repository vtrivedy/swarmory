"""Static pricing table, model_meta, 5-bucket + long-context pricing, and charge-body helpers."""
import re

BUCKETS = ("input", "cached", "written", "written_1h", "output")
TIER_RE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")
SNAPSHOT_RE = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2}|\d{3})\Z")

# Static pricing rows (USD per token) + context metadata — no runtime network fetches.
STATIC_PRICES: dict[str, dict] = {
    "claude-sonnet-4-6": {
        "input_cost_per_token": 3e-6, "output_cost_per_token": 15e-6,
        "cache_read_input_token_cost": 0.3e-6, "cache_creation_input_token_cost": 3.75e-6,
        "cache_creation_input_token_cost_above_1hr": 6e-6,
        "input_cost_per_token_above_200k_tokens": 6e-6, "output_cost_per_token_above_200k_tokens": 22.5e-6,
        "cache_read_input_token_cost_above_200k_tokens": 0.6e-6,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-6,
        "cache_creation_input_token_cost_above_1hr_above_200k_tokens": 12e-6,
    },
    "claude-opus-4-6": {
        "input_cost_per_token": 15e-6, "output_cost_per_token": 75e-6,
        "cache_read_input_token_cost": 1.5e-6, "cache_creation_input_token_cost": 18.75e-6,
        "cache_creation_input_token_cost_above_1hr": 30e-6,
    },
    "claude-haiku-4-5": {
        "input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
        "cache_read_input_token_cost": 0.1e-6, "cache_creation_input_token_cost": 1.25e-6,
        "cache_creation_input_token_cost_above_1hr": 2e-6,
    },
    "claude-sonnet-4-5": {
        "input_cost_per_token": 3e-6, "output_cost_per_token": 15e-6,
        "cache_read_input_token_cost": 0.3e-6, "cache_creation_input_token_cost": 3.75e-6,
        "cache_creation_input_token_cost_above_1hr": 6e-6,
    },
    "gpt-5.4": {
        "input_cost_per_token": 2.5e-6, "output_cost_per_token": 15e-6,
        "cache_read_input_token_cost": 0.25e-6,
    },
    "gpt-5.4-mini": {
        "input_cost_per_token": 0.75e-6, "output_cost_per_token": 4.5e-6,
        "cache_read_input_token_cost": 0.075e-6,
    },
    "gpt-5.3-codex": {
        "input_cost_per_token": 1.75e-6, "output_cost_per_token": 14e-6,
        "cache_read_input_token_cost": 0.175e-6,
    },
    "gpt-5.2-codex": {
        "input_cost_per_token": 1.75e-6, "output_cost_per_token": 14e-6,
        "cache_read_input_token_cost": 0.175e-6,
    },
    "gpt-5-codex": {
        "input_cost_per_token": 1.25e-6, "output_cost_per_token": 10e-6,
        "cache_read_input_token_cost": 0.125e-6,
    },
    "gpt-5-mini": {
        "input_cost_per_token": 0.25e-6, "output_cost_per_token": 2e-6,
        "cache_read_input_token_cost": 0.025e-6,
    },
    "gpt-4.1-mini": {
        "input_cost_per_token": 0.4e-6, "output_cost_per_token": 1.6e-6,
        "cache_read_input_token_cost": 0.1e-6,
    },
    "gemini-2.5-pro": {
        "input_cost_per_token": 1.25e-6, "output_cost_per_token": 10e-6,
        "cache_read_input_token_cost": 0.3125e-6,
        "input_cost_per_token_above_200k_tokens": 2.5e-6, "output_cost_per_token_above_200k_tokens": 15e-6,
    },
    "gemini-2.5-flash": {
        "input_cost_per_token": 0.3e-6, "output_cost_per_token": 2.5e-6,
        "cache_read_input_token_cost": 0.075e-6,
    },
}

MODEL_META: dict[str, dict] = {
    "claude-sonnet-4-6": {"max_input_tokens": 200000, "max_output_tokens": 64000, "supports_reasoning": True},
    "claude-opus-4-6": {"max_input_tokens": 200000, "max_output_tokens": 32000, "supports_reasoning": True},
    "claude-haiku-4-5": {"max_input_tokens": 200000, "max_output_tokens": 64000, "supports_reasoning": True},
    "claude-sonnet-4-5": {"max_input_tokens": 200000, "max_output_tokens": 64000, "supports_reasoning": True},
    "gpt-5.4": {"max_input_tokens": 400000, "max_output_tokens": 128000, "supports_reasoning": True},
    "gpt-5.4-mini": {"max_input_tokens": 400000, "max_output_tokens": 128000, "supports_reasoning": True},
    "gpt-5.3-codex": {"max_input_tokens": 400000, "max_output_tokens": 128000, "supports_reasoning": True},
    "gpt-5.2-codex": {"max_input_tokens": 400000, "max_output_tokens": 128000, "supports_reasoning": True},
    "gpt-5-codex": {"max_input_tokens": 400000, "max_output_tokens": 128000, "supports_reasoning": True},
    "gpt-5-mini": {"max_input_tokens": 400000, "max_output_tokens": 128000, "supports_reasoning": True},
    "gpt-4.1-mini": {"max_input_tokens": 1000000, "max_output_tokens": 32768, "supports_reasoning": False},
    "gemini-2.5-pro": {"max_input_tokens": 1000000, "max_output_tokens": 65536, "supports_reasoning": True},
    "gemini-2.5-flash": {"max_input_tokens": 1000000, "max_output_tokens": 65536, "supports_reasoning": True},
}


def strip_provider(model: str) -> str:
    return model.split("/", 1)[1] if "/" in (model or "") else (model or "")


def model_provider(model: str | None) -> str | None:
    if not model:
        return None
    if "/" in model:
        pref = model.split("/", 1)[0].lower()
        return "google" if pref in ("gemini", "google") else pref
    low = model.lower()
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "codex")):
        return "openai"
    if low.startswith("gemini"):
        return "google"
    return None


def model_meta_for(models: list[str]) -> dict[str, dict]:
    out = {}
    for m in models:
        if not m:
            continue
        meta = MODEL_META.get(m) or MODEL_META.get(strip_provider(m))
        if meta:
            out[m] = dict(meta)
    return out


def default_prices(models: list[str]) -> dict[str, dict]:
    out = {}
    for m in models:
        if not m:
            continue
        row = STATIC_PRICES.get(m) or STATIC_PRICES.get(strip_provider(m))
        if row:
            out[m] = dict(row)
    return out


def is_model_snapshot(observed: str, configured: str) -> bool:
    """True if observed equals configured or adds a strict dated/versioned snapshot suffix."""
    ob, cb = strip_provider(observed), strip_provider(configured)
    return bool(cb) and (ob == cb or (ob.startswith(cb + "-") and bool(SNAPSHOT_RE.fullmatch(ob[len(cb):]))))


def _lookup_price(prices: dict, model: str, asked_model: str = "") -> dict | None:
    if model in prices and isinstance(prices[model], dict):
        return prices[model]
    bare = strip_provider(model)
    if bare in prices and isinstance(prices[bare], dict):
        return prices[bare]
    # Provider-returned dated/versioned snapshot prices from its pinned requested model row.
    if asked_model and is_model_snapshot(bare, asked_model):
        ab = strip_provider(asked_model)
        if asked_model in prices and isinstance(prices[asked_model], dict):
            return prices[asked_model]
        if ab in prices and isinstance(prices[ab], dict):
            return prices[ab]
    return None


def price_usage(prices: dict, model: str, used: dict, asked_model: str = "") -> float | None:
    entry = _lookup_price(prices, model, asked_model)
    if entry is None:
        return None
    if "input_cost_per_token" in entry:
        prompt = sum(int(used.get(k, 0)) for k in ("input", "cached", "written", "written_1h"))
        tier = max((int(m[1]) for k in entry if (m := TIER_RE.match(k)) and prompt > int(m[1]) * 1000), default=None)

        def rate(name: str, fallback: float = 0.0) -> float:
            for key in ([f"{name}_above_{tier}k_tokens"] if tier else []) + [name]:
                if entry.get(key) is not None:
                    return float(entry[key])
            return fallback

        fresh = rate("input_cost_per_token")
        write = rate("cache_creation_input_token_cost", fresh)
        usd = (
            int(used.get("input", 0)) * fresh
            + int(used.get("cached", 0)) * rate("cache_read_input_token_cost", fresh)
            + int(used.get("written", 0)) * write
            + int(used.get("written_1h", 0)) * rate("cache_creation_input_token_cost_above_1hr", write)
            + int(used.get("output", 0)) * rate("output_cost_per_token")
        )
        return round(usd, 8)
    if "in" in entry and "out" in entry:
        usd = int(used.get("input", 0)) * float(entry["in"]) + int(used.get("output", 0)) * float(entry["out"])
        return round(usd, 8)
    return None


def estimate_usd(prices: dict, model: str, body_len: int, avg_usd: float = 0.0) -> float:
    entry = _lookup_price(prices, model)
    if entry is None:
        return max(avg_usd, 0.01)
    rate = float(entry.get("input_cost_per_token") or entry.get("in") or 0.0)
    est = max(avg_usd, (body_len / 4.0) * rate)
    return round(max(est, 1e-4) if rate > 0 else est, 8)


def build_charge_body(meter, box: dict, req: dict, node_list: list) -> dict:
    seat, call = req["seat"], req["call"]
    hold = meter.holds.get(call, {})
    hold_est = hold.get("est", float(req.get("held_usd") or 0.0))
    asked_model = hold.get("model") or req.get("asked_model") or ""
    if req.get("aborted"):
        return {**dict.fromkeys(BUCKETS, 0), "call": call, "seat": seat, "model": req.get("model", ""),
                "usd": 0.0, "held_usd": None, "ms": int(req.get("ms", 0)), "incomplete": False,
                "aborted": True, "nodes": node_list}
    incomplete = bool(req.get("incomplete"))
    toks = sum(int(req.get(k, 0)) for k in BUCKETS)
    if incomplete or toks == 0:
        usd, held = None, hold_est
    else:
        usd = price_usage(meter.prices, req.get("model", ""), req, asked_model=asked_model)
        held = hold_est if usd is None else None
    return {**{k: int(req.get(k, 0)) for k in BUCKETS}, "call": call, "seat": seat, "model": req.get("model", ""),
            "usd": usd, "held_usd": held, "ms": int(req.get("ms", 0)), "incomplete": incomplete, "nodes": node_list}


def stale_hold_items(meter, boxes: dict, tick: int, gw_pid=None, max_age: float = 900.0) -> list:
    items = []
    for call, h in meter.stale_holds(gw_pid=gw_pid, max_age=max_age):
        body = {**dict.fromkeys(BUCKETS, 0), "call": call, "seat": h["seat"], "model": h.get("model", ""),
                "usd": None, "held_usd": h["est"], "ms": 0, "incomplete": True, "nodes": h["nodes"]}
        items.append(("gateway", "meter.charge", body, f"#charge:{call}", tick, None, None, boxes[h["seat"]]["cell"]))
    return items

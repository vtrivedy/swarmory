"""5-bucket + long-context tiered model pricing, hold estimation, and charge-body helpers."""
import re

BUCKETS = ("input", "cached", "written", "written_1h", "output")
TIER_RE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")


def model_provider(model: str | None) -> str | None:
    if not model:
        return None
    if "/" in model:
        return model.split("/", 1)[0].lower()
    low = model.lower()
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
        return "openai"
    if low.startswith("gemini"):
        return "gemini"
    return None


def price_usage(prices: dict, model: str, used: dict) -> float | None:
    entry = prices.get(model)
    if not isinstance(entry, dict):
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
    entry = prices.get(model)
    if not isinstance(entry, dict):
        return max(avg_usd, 0.01)
    rate = float(entry.get("input_cost_per_token") or entry.get("in") or 0.0)
    est = max(avg_usd, (body_len / 4.0) * rate)
    return round(max(est, 1e-4) if rate > 0 else est, 8)


def build_charge_body(meter, box: dict, req: dict, node_list: list) -> dict:
    seat, call = req["seat"], req["call"]
    hold_est = meter.holds.get(call, {}).get("est", float(req.get("held_usd") or 0.0))
    if req.get("aborted"):
        return {**dict.fromkeys(BUCKETS, 0), "call": call, "seat": seat, "model": req.get("model", ""),
                "usd": 0.0, "held_usd": None, "ms": int(req.get("ms", 0)), "incomplete": False,
                "aborted": True, "nodes": node_list}
    incomplete = bool(req.get("incomplete"))
    toks = sum(int(req.get(k, 0)) for k in BUCKETS)
    if incomplete or toks == 0:
        usd, held = None, hold_est
    else:
        usd = price_usage(meter.prices, req.get("model", ""), req)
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

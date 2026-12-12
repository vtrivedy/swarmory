"""Model names shared by launch, admission and usage accounting."""
import re

KNOWN_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai", "google", "gemini"})

SNAPSHOT_RE = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2}|\d{3})\Z")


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

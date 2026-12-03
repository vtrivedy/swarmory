"""Swarmory execution sandboxes."""
from __future__ import annotations

from typing import Any

from .base import ALLOWED_AGENT_TOKENS, FORBIDDEN_AGENT_ENV, Sandbox, SandboxError, check_agent_env, parse_resources, validate_net
from .local import LocalSandbox, extract_tree

SANDBOXES: dict[str, type] = {
    "local": LocalSandbox,
}


def make_sandbox(kind: str = "local", **kwargs: Any) -> Any:
    """Instantiate a sandbox backend by name."""
    cls = SANDBOXES.get(kind)
    if cls is None:
        raise ValueError(f"unknown sandbox kind {kind!r} (expected one of {sorted(SANDBOXES)})")
    return cls(**kwargs)


__all__ = [
    "SANDBOXES",
    "Sandbox",
    "SandboxError",
    "LocalSandbox",
    "make_sandbox",
    "check_agent_env",
    "parse_resources",
    "validate_net",
    "FORBIDDEN_AGENT_ENV",
    "ALLOWED_AGENT_TOKENS",
    "extract_tree",
]

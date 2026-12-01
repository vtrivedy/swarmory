"""Swarmory v4 harness registry (`claude-code`, `codex`, `agy`, `mock`)."""

from __future__ import annotations

from swarmory.harnesses.agy import AgyHarness
from swarmory.harnesses.base import BaseHarness, Endpoint, Harness
from swarmory.harnesses.claude_code import ClaudeCodeHarness
from swarmory.harnesses.codex import CodexHarness
from swarmory.harnesses.mock import MockHarness

BUILTIN_HARNESSES: dict[str, type] = {
    "claude-code": ClaudeCodeHarness,
    "codex": CodexHarness,
    "agy": AgyHarness,
    "antigravity": AgyHarness,
    "mock": MockHarness,
}


def get_harness(name: str) -> Harness:
    cls = BUILTIN_HARNESSES.get(name)
    if cls is None:
        known = ", ".join(sorted(BUILTIN_HARNESSES))
        raise KeyError(f"unknown harness {name!r} (known: {known})")
    return cls()


__all__ = [
    "AgyHarness",
    "BUILTIN_HARNESSES",
    "BaseHarness",
    "ClaudeCodeHarness",
    "CodexHarness",
    "Endpoint",
    "Harness",
    "MockHarness",
    "get_harness",
]

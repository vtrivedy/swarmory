"""Swarmory harness registry (`claude-code`, `codex`, `agy`, `mock`)."""

from __future__ import annotations

from collections.abc import Iterable

from swarmory.harnesses.agy import AgyHarness
from swarmory.harnesses.base import BaseHarness, Endpoint, Harness, resolve_home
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


def harness_install_commands(names: Iterable[str]) -> list[str]:
    """Return deduplicated container install commands for the given harness names or aliases."""
    cmds: list[str] = []
    for name in names:
        cls = BUILTIN_HARNESSES.get(str(name))
        if cls is None:
            continue
        snippet = getattr(cls, "install_snippet", "") or ""
        for line in snippet.splitlines():
            s = line.strip()
            if s and s not in cmds:
                cmds.append(s)
    return cmds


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
    "harness_install_commands",
    "resolve_home",
]

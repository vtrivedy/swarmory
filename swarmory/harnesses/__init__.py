"""Swarmory harness registry: built-ins (`claude-code`, `codex`, `agy`, `mock`), entry points, and `path.py:Class`."""

from __future__ import annotations

from collections.abc import Iterable
import importlib.metadata
from pathlib import Path
from typing import Any

from swarmory.harnesses.agy import AgyHarness
from swarmory.harnesses.base import BaseHarness, Endpoint, Harness, resolve_home
from swarmory.harnesses.claude_code import ClaudeCodeHarness
from swarmory.harnesses.codex import CodexHarness
from swarmory.harnesses.mock import MockHarness

BUILTIN_HARNESSES: dict[str, type] = {
    "claude-code": ClaudeCodeHarness,
    "codex": CodexHarness,
    "agy": AgyHarness,
    "mock": MockHarness,
}


def get_harnesses_registry() -> dict[str, Any]:
    """Return built-in harnesses merged with installed `swarmory.harnesses` entry points."""
    reg: dict[str, Any] = dict(BUILTIN_HARNESSES)
    for ep in importlib.metadata.entry_points(group="swarmory.harnesses"):
        reg.setdefault(ep.name, ep)
    return reg


def get_harness(name: str, *, base_dir: Path | None = None) -> Harness:
    """Resolve a built-in name, installed entry point, or `path/to/file.py:Class` / `pkg.mod:Class` harness."""
    reg = get_harnesses_registry()
    if name in reg:
        target = reg[name]
        if isinstance(target, importlib.metadata.EntryPoint):
            target = target.load()
        return target() if callable(target) else target
    if ":" in name:
        from swarmory.registry import load_object
        target, _ = load_object(name, base_dir=base_dir)
        return target() if callable(target) else target
    known = ", ".join(sorted(reg))
    raise KeyError(f"unknown harness {name!r} (known: {known}, or pass path.py:Class)")


def harness_install_commands(names: Iterable[str]) -> list[str]:
    """Return deduplicated container install commands for the given harness names."""
    cmds: list[str] = []
    for name in names:
        try:
            inst = get_harness(str(name))
        except Exception:
            continue
        snippet = getattr(inst, "install_snippet", "") or ""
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
    "get_harnesses_registry",
    "harness_install_commands",
    "resolve_home",
]

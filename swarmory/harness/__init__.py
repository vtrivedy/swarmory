"""Harness registry: 5 built-in coding-agent drivers plus generic Command harness."""
from .antigravity import Antigravity
from .claude_code import ClaudeCode
from .codex import Codex
from .command import Command
from .deepagents import DeepAgents
from .pi import Pi

HARNESSES = (ClaudeCode(), Codex(), Pi(), DeepAgents(), Antigravity(), Command())
BY_NAME = {h.name: h for h in HARNESSES}
ALIASES = {"claude_code": "claude-code", "deep_agents": "deepagents"}


def get_harness(name: str, spec: dict = None):
    canon = ALIASES.get(name, name)
    if canon == "command" or (spec and spec.get("run")):
        s = spec or {}
        return Command(name=canon, run=s.get("run") or "", resume=s.get("resume") or "", setup=s.get("setup") or "")
    if canon not in BY_NAME:
        raise ValueError(f"unknown harness {name!r}; available: {', '.join(sorted(BY_NAME))}")
    return BY_NAME[canon]

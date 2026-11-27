"""Harness registry."""
from .claude_code import ClaudeCode

HARNESSES = (ClaudeCode(),)
BY_NAME = {h.name: h for h in HARNESSES}
ALIASES = {"claude_code": "claude-code"}


def get_harness(name: str):
    canon = ALIASES.get(name, name)
    if canon not in BY_NAME:
        raise ValueError(f"unknown harness {name!r}; available: {', '.join(sorted(BY_NAME))}")
    return BY_NAME[canon]

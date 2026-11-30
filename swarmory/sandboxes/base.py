"""Sandbox execution protocol and fail-closed network/environment guards."""
from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable


class SandboxError(RuntimeError):
    """Raised when starting or staging a sandbox fails."""


FORBIDDEN_SEAT_ENV: frozenset[str] = frozenset({
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "HF_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CODEX_AUTH_JSON",
    "SWARMORY_SECRET",
    "SWARMORY_OP_TOKEN",
    "SWARMORY_VIEW_TOKEN",
    "SWARMORY_GW_AUTH",
    "SWARMORY_OPERATOR_TOKEN",
    "UV_CACHE_DIR",
})

ALLOWED_SEAT_TOKENS: frozenset[str] = frozenset({
    "SWARMORY_TOKEN",
    "SWARMORY_SEAT_TOKEN",
    "SWARMORY_PROXY_TOKEN",
})


def validate_net(net: Any) -> str | list[str]:
    """Fail-closed network policy validator: 'none' or a non-empty allowlist of clean hostnames."""
    if net == "none":
        return "none"
    if isinstance(net, (list, tuple)) and net:
        out: list[str] = []
        for host in net:
            if (
                not isinstance(host, str)
                or not host
                or "*" in host
                or "/" in host
                or any(ch.isspace() for ch in host)
            ):
                raise ValueError(f"fail-closed net policy rejected host: {host!r}")
            if host not in out:
                out.append(host)
        return out
    raise ValueError(f"fail-closed net policy rejected: {net!r}")


def check_seat_env(env: dict[str, str]) -> None:
    """Refuse LLM keys, OAuth secrets, server master secrets, Modal tokens, or shared UV_CACHE_DIR in seat env."""
    for key in env:
        ku = key.upper()
        if ku in ALLOWED_SEAT_TOKENS:
            continue
        if (
            ku in FORBIDDEN_SEAT_ENV
            or ku.endswith(("_API_KEY", "_OAUTH_TOKEN", "_SECRET_KEY"))
            or ku.startswith(("MODAL_TOKEN_", "MODAL_SECRET_"))
        ):
            raise ValueError(f"forbidden credential/variable {key!r} in seat sandbox environment")


@runtime_checkable
class Sandbox(Protocol):
    """Unified async sandbox protocol implemented by LocalSandbox and ModalSandbox."""

    kind: str
    sealed: bool

    async def start(self, spec: dict[str, Any]) -> str: ...

    async def stop(self, sandbox_id: str) -> None: ...

    async def run_candidate(
        self,
        spec: dict[str, Any],
        io_handler: Callable[[Any, Any], Any],
        timeout: float,
        max_bytes: int = 65536,
    ) -> tuple[int | None, Any]: ...

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]: ...

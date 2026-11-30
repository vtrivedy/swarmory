"""Sandbox execution protocol and fail-closed network/environment guards."""
from __future__ import annotations

from collections.abc import Iterable
import math
import re
from typing import Any, Callable, Protocol, runtime_checkable


GPU_RE = re.compile(r"^[A-Za-z0-9_.:+-]{1,32}\Z")
RESOURCE_KEYS: frozenset[str] = frozenset({"cpu", "memory", "gpu"})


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


def _parse_cpu_num(val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"invalid cpu value: {val!r}")
    out = float(val)
    if not (0.25 <= out <= 64.0):
        raise ValueError(f"cpu {out} out of range [0.25, 64.0]")
    return out


def _parse_mem_num(val: Any) -> int:
    if type(val) is not int or not (256 <= val <= 262144):
        raise ValueError(f"memory {val!r} must be an int MiB in [256, 262144]")
    return val


def parse_resources(raw: Any) -> dict[str, Any]:
    """Validate direct hardware resource specs (`cpu`, `memory`, `gpu`) at system boundaries."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"resources must be a dict, got {type(raw).__name__}")
    unknown = set(raw) - RESOURCE_KEYS
    if unknown:
        raise ValueError(f"unknown resource keys: {sorted(unknown)}")
    out: dict[str, Any] = {}
    if "cpu" in raw:
        v = raw["cpu"]
        if isinstance(v, (list, tuple)):
            if len(v) != 2:
                raise ValueError(f"cpu range must have 2 items, got {v!r}")
            req, lim = _parse_cpu_num(v[0]), _parse_cpu_num(v[1])
            if req > lim:
                raise ValueError(f"cpu request {req} exceeds limit {lim}")
            out["cpu"] = (req, lim)
        else:
            out["cpu"] = _parse_cpu_num(v)
    if "memory" in raw:
        v = raw["memory"]
        if isinstance(v, (list, tuple)):
            if len(v) != 2:
                raise ValueError(f"memory range must have 2 items, got {v!r}")
            req_m, lim_m = _parse_mem_num(v[0]), _parse_mem_num(v[1])
            if req_m > lim_m:
                raise ValueError(f"memory request {req_m} exceeds limit {lim_m}")
            out["memory"] = (req_m, lim_m)
        else:
            out["memory"] = _parse_mem_num(v)
    if "gpu" in raw:
        v = raw["gpu"]
        if v is None or (isinstance(v, str) and v.lower() in ("", "none")):
            out["gpu"] = None
        elif isinstance(v, str) and GPU_RE.match(v):
            out["gpu"] = v
        else:
            raise ValueError(f"invalid gpu spec: {v!r}")
    return out


def check_seat_env(env: dict[str, str], *, extra_forbidden: Iterable[str] = ()) -> None:
    """Refuse LLM keys, OAuth secrets, server master secrets, Modal tokens, shared UV_CACHE_DIR, or extra forbidden keys in seat env."""
    extra = {k.upper() for k in extra_forbidden}
    for key in env:
        ku = key.upper()
        if ku in ALLOWED_SEAT_TOKENS:
            continue
        if (
            ku in FORBIDDEN_SEAT_ENV
            or ku in extra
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

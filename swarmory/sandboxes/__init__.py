"""Swarmory v4 execution sandboxes (local subprocess + 1-App/2-Function Modal)."""
from __future__ import annotations

from typing import Any

from .base import ALLOWED_SEAT_TOKENS, FORBIDDEN_SEAT_ENV, Sandbox, SandboxError, check_seat_env, validate_net
from .local import LocalSandbox, build_runner_spec, extract_tree, grade_tree, json_eq, run_sandbox_cases, verify_tree_cmd
from .modal import (
    DEFAULT_APP_NAME,
    DEFAULT_VOLUME_NAME,
    ModalSandbox,
    agent_image,
    build_modal_app_spec,
    create_modal_app,
    export_run,
    proxy_image,
    server_image,
    split_disjoint_env,
)

SANDBOXES: dict[str, type] = {
    "local": LocalSandbox,
    "modal": ModalSandbox,
}


def make_sandbox(kind: str = "local", **kwargs: Any) -> Any:
    """Instantiate a sandbox backend by canonical name ('local' or 'modal')."""
    norm = "local" if kind == "process" else kind
    cls = SANDBOXES.get(norm)
    if cls is None:
        raise ValueError(f"unknown sandbox kind {kind!r} (expected one of {sorted(SANDBOXES)})")
    return cls(**kwargs)


__all__ = [
    "SANDBOXES",
    "Sandbox",
    "SandboxError",
    "LocalSandbox",
    "ModalSandbox",
    "make_sandbox",
    "check_seat_env",
    "validate_net",
    "FORBIDDEN_SEAT_ENV",
    "ALLOWED_SEAT_TOKENS",
    "extract_tree",
    "build_runner_spec",
    "run_sandbox_cases",
    "json_eq",
    "grade_tree",
    "verify_tree_cmd",
    "DEFAULT_APP_NAME",
    "DEFAULT_VOLUME_NAME",
    "agent_image",
    "server_image",
    "proxy_image",
    "split_disjoint_env",
    "build_modal_app_spec",
    "create_modal_app",
    "export_run",
]

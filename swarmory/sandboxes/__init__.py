"""Swarmory execution sandboxes: LocalSandbox and HarborSandbox across all Harbor backends."""
from __future__ import annotations

from typing import Any

from .base import (
    ALLOWED_AGENT_TOKENS,
    FORBIDDEN_AGENT_ENV,
    Sandbox,
    SandboxError,
    check_agent_env,
    filter_sandbox_env,
    parse_resources,
    validate_net,
)
from .harbor import (
    HarborSandbox,
    bootstrap_task_seed,
    extra_hosts_compose,
    harbor_env_names,
    network_policy_for,
    prepare_agent_env_dir,
    resource_overrides,
    rewrite_agent_env_urls,
    rewrite_loopback_url,
)
from .local import LocalSandbox, extract_tree
from .modal_cloud import (
    DEFAULT_APP_NAME,
    DEFAULT_VOLUME_NAME,
    create_modal_app,
    export_run,
    proxy_asgi_app,
    proxy_image,
    run_modal_swarm,
    server_asgi_app,
    server_image,
    split_disjoint_env,
)

SANDBOXES: dict[str, type] = {
    "local": LocalSandbox,
    "harbor": HarborSandbox,
}


def make_sandbox(kind: str = "local", **kwargs: Any) -> Any:
    """Instantiate a sandbox backend ('local' or any Harbor EnvironmentFactory backend name)."""
    if kind == "local":
        return LocalSandbox()
    valid = harbor_env_names()
    if kind not in valid:
        raise ValueError(f"unknown sandbox kind {kind!r} (expected 'local' or one of {list(valid)})")
    return HarborSandbox(kind=kind, **kwargs)


__all__ = [
    "SANDBOXES",
    "Sandbox",
    "SandboxError",
    "LocalSandbox",
    "HarborSandbox",
    "make_sandbox",
    "harbor_env_names",
    "bootstrap_task_seed",
    "extra_hosts_compose",
    "network_policy_for",
    "prepare_agent_env_dir",
    "resource_overrides",
    "rewrite_agent_env_urls",
    "rewrite_loopback_url",
    "check_agent_env",
    "filter_sandbox_env",
    "parse_resources",
    "validate_net",
    "FORBIDDEN_AGENT_ENV",
    "ALLOWED_AGENT_TOKENS",
    "extract_tree",
    "DEFAULT_APP_NAME",
    "DEFAULT_VOLUME_NAME",
    "server_image",
    "proxy_image",
    "proxy_asgi_app",
    "server_asgi_app",
    "split_disjoint_env",
    "create_modal_app",
    "export_run",
    "run_modal_swarm",
]

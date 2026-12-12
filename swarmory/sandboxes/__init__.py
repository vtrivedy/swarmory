"""Swarmory execution sandboxes: LocalSandbox and HarborSandbox across all Harbor backends."""
from __future__ import annotations

from typing import Any

from .base import (
    ALLOWED_AGENT_TOKENS, FORBIDDEN_AGENT_ENV, Sandbox, SandboxError,
    check_agent_env, filter_sandbox_env, parse_resources, validate_net,
)
from .harbor import (
    HarborSandbox, bootstrap_task_seed, extra_hosts_compose, harbor_env_names,
    network_policy_for, prepare_agent_env_dir, resource_overrides,
    rewrite_agent_env_urls, rewrite_loopback_url, stage_container_package,
)
from .local import LocalSandbox
from .modal_cloud import (
    DEFAULT_APP_NAME, proxy_image, run_coordinator_main, run_modal_swarm,
    run_proxy_main, server_image, split_disjoint_env,
)


__all__ = [
    "Sandbox", "SandboxError", "LocalSandbox", "HarborSandbox", "make_sandbox",
    "ALLOWED_AGENT_TOKENS", "FORBIDDEN_AGENT_ENV", "check_agent_env", "filter_sandbox_env",
    "parse_resources", "validate_net", "bootstrap_task_seed", "extra_hosts_compose", "harbor_env_names",
    "network_policy_for", "prepare_agent_env_dir", "resource_overrides", "rewrite_agent_env_urls",
    "rewrite_loopback_url", "stage_container_package", "DEFAULT_APP_NAME", "proxy_image",
    "run_coordinator_main", "run_modal_swarm", "run_proxy_main", "server_image", "split_disjoint_env",
]


def make_sandbox(kind: str = "local", **kwargs: Any) -> Sandbox:
    """Instantiate a sandbox backend ('local' or any Harbor EnvironmentFactory backend name)."""
    if kind == "local":
        return LocalSandbox()
    valid = harbor_env_names()
    if kind not in valid:
        raise ValueError(f"unknown sandbox kind {kind!r} (expected 'local' or one of {list(valid)})")
    return HarborSandbox(kind=kind, **kwargs)

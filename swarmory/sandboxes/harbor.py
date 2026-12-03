"""Harbor execution backend wrapping EnvironmentFactory across all 38 Harbor runtimes."""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sys
import tarfile
import tempfile
from typing import Any
from urllib.parse import urlsplit

from .base import SandboxError, check_agent_env, filter_sandbox_env, parse_resources, validate_net

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parents[1]
AGENT_WORKDIR = "/var/lib/swarmory-agent"
CODE_DIR = "/opt/swarmory"
DEFAULT_BASE_IMAGE = "python:3.12-slim"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DOCKER_LIKE_BACKENDS = frozenset({"docker", "podman"})
EGRESS_SIDECAR_SERVICE = "harbor-docker-egress-control-sidecar"
_USER_RE = re.compile(r"^\s*USER\s+(\S+)", re.IGNORECASE)
_WORKDIR_RE = re.compile(r"^\s*WORKDIR\s+(.+?)\s*$", re.IGNORECASE)
_SEED_EXCLUDES = (".git", ".venv", "venv", "node_modules", "__pycache__", ".cache")
_SEED_MAX_FILE_BYTES = 10 * 1024 * 1024

_CLI_INSTALL_SNIPPETS: dict[str, tuple[str, ...]] = {
    "claude-code": (
        "command -v node >/dev/null 2>&1 || (curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y --no-install-recommends nodejs)",
        "command -v claude >/dev/null 2>&1 || npm install -g @anthropic-ai/claude-code@2.1.312",
    ),
    "codex": (
        "command -v node >/dev/null 2>&1 || (curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y --no-install-recommends nodejs)",
        "command -v codex >/dev/null 2>&1 || npm install -g @openai/codex@0.166.0",
    ),
    "agy": (
        "command -v agy >/dev/null 2>&1 || curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin",
    ),
}


def harbor_env_names() -> tuple[str, ...]:
    """Return sorted backend names registered in Harbor EnvironmentFactory (lazy import)."""
    from harbor.environments.factory import EnvironmentFactory

    return tuple(sorted(EnvironmentFactory.registered_names()))


def rewrite_loopback_url(url: str, *, sandbox_kind: str) -> str:
    """Rewrite localhost URLs to host.docker.internal for container backends on the local host."""
    raw = (url or "").strip()
    if not raw or sandbox_kind not in DOCKER_LIKE_BACKENDS:
        return raw
    parsed = urlsplit(raw)
    if parsed.hostname not in LOOPBACK_HOSTS:
        return raw
    netloc = f"host.docker.internal:{parsed.port}" if parsed.port else "host.docker.internal"
    return parsed._replace(netloc=netloc).geturl()


def rewrite_agent_env_urls(env: dict[str, str], net: str | list[str], *, sandbox_kind: str) -> tuple[dict[str, str], str | list[str]]:
    """Rewrite loopback server/proxy/guide URLs for Docker-like backends and update the net allowlist."""
    if sandbox_kind not in DOCKER_LIKE_BACKENDS:
        return dict(env), net
    out_env = dict(env)
    rewritten_any = False
    for key in ("SWARMORY_SERVER_URL", "SWARMORY_PROXY_URL", "SWARMORY_GUIDE"):
        if val := out_env.get(key):
            new_val = rewrite_loopback_url(val, sandbox_kind=sandbox_kind)
            if new_val != val:
                out_env[key] = new_val
                rewritten_any = True
    if not rewritten_any or not isinstance(net, list):
        return out_env, net
    hosts: list[str] = []
    for h in net:
        mapped = "host.docker.internal" if h in LOOPBACK_HOSTS else h
        if mapped not in hosts:
            hosts.append(mapped)
    return out_env, hosts


def extra_hosts_compose(dir_path: Path, *, sandbox_kind: str, egress_control: bool) -> list[Path] | None:
    """Create a compose overlay adding host.docker.internal on Linux Docker/Podman."""
    if sys.platform != "linux" or sandbox_kind not in DOCKER_LIKE_BACKENDS:
        return None
    svc = EGRESS_SIDECAR_SERVICE if egress_control else "main"
    overlay = {"services": {svc: {"extra_hosts": ["host.docker.internal:host-gateway"]}}}
    path = Path(dir_path) / "swarmory-host-gateway.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(overlay, indent=2), encoding="utf-8")
    return [path]


def network_policy_for(net: Any) -> Any:
    """Convert a validated Swarmory net spec into a Harbor NetworkPolicy."""
    from harbor.environments.base import NetworkMode, NetworkPolicy

    clean = validate_net(net)
    if clean == "none":
        return NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
    return NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=list(clean))


def resource_overrides(resources: dict[str, Any] | None) -> tuple[dict[str, Any], list[str] | None]:
    """Map Swarmory resource specs to Harbor BaseEnvironment override kwargs and optional gpu_types."""
    if not resources:
        return {}, None
    parsed = parse_resources(resources)
    kw: dict[str, Any] = {}
    gpu_types: list[str] | None = None
    if "cpu" in parsed:
        cpu = parsed["cpu"]
        kw["override_cpus"] = float(cpu[1] if isinstance(cpu, tuple) else cpu)
    if "memory" in parsed:
        mem = parsed["memory"]
        kw["override_memory_mb"] = int(mem[1] if isinstance(mem, tuple) else mem)
    if "gpu" in parsed:
        gpu = parsed["gpu"]
        if gpu is None:
            kw["override_gpus"] = 0
        else:
            gtype, _, cnt_s = str(gpu).partition(":")
            kw["override_gpus"] = int(cnt_s) if cnt_s.isdigit() and int(cnt_s) > 0 else 1
            if gtype:
                gpu_types = [gtype]
    return kw, gpu_types


def _dockerfile_last_user_workdir(text: str) -> tuple[str | None, str | None]:
    last_user: str | None = None
    last_wd: str | None = None
    for line in text.splitlines():
        if m := _USER_RE.match(line):
            last_user = m.group(1)
        elif m := _WORKDIR_RE.match(line):
            last_wd = m.group(1).strip().strip("\"'")
    return last_user, last_wd


def _hash_tree(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file() and not p.is_symlink():
            h.update(rel.encode("utf-8") + b"\x00")
            h.update(p.read_bytes() + b"\x00")
        elif p.is_symlink():
            h.update(rel.encode("utf-8") + b"->" + os.readlink(p).encode("utf-8") + b"\x00")
    return h.hexdigest()


def _overlay_dockerfile_snippet(
    *,
    harnesses: tuple[str, ...],
    sandbox_cfg: dict[str, Any] | None,
    orig_user: str | None,
    orig_workdir: str | None,
    ensure_workdir: str | None,
) -> str:
    sb = sandbox_cfg or {}
    lines = ["", "# Swarmory agent layer", "USER root"]
    base_pkgs = ["git", "ca-certificates", "curl", "procps"]
    extra_apt = [str(p) for p in (sb.get("apt") or ()) if str(p).strip()]
    all_apt = " ".join(shlex.quote(p) for p in dict.fromkeys([*base_pkgs, *extra_apt]))
    install_base = (
        f"if command -v apt-get >/dev/null 2>&1; then "
        f"export DEBIAN_FRONTEND=noninteractive && apt-get update && "
        f"apt-get install -y --no-install-recommends {all_apt} && "
        f"(command -v python3 >/dev/null 2>&1 || apt-get install -y --no-install-recommends python3) && "
        f"rm -rf /var/lib/apt/lists/*; "
        f"elif command -v apk >/dev/null 2>&1; then "
        f"apk add --no-cache git ca-certificates curl procps python3; "
        f"elif command -v dnf >/dev/null 2>&1; then "
        f"dnf install -y git ca-certificates curl procps-ng python3 && dnf clean all; "
        f"fi"
    )
    lines.append(f"RUN {install_base}")

    cli_cmds: list[str] = []
    for hname in harnesses:
        for cmd in _CLI_INSTALL_SNIPPETS.get(hname, ()):
            if cmd not in cli_cmds:
                cli_cmds.append(cmd)
    if cli_cmds:
        lines.append("RUN " + " && ".join(cli_cmds))

    if pip_pkgs := [str(p) for p in (sb.get("pip") or ()) if str(p).strip()]:
        pip_q = " ".join(shlex.quote(p) for p in pip_pkgs)
        lines.append(f"RUN python3 -m pip install --no-cache-dir --break-system-packages {pip_q} || python3 -m pip install --no-cache-dir {pip_q}")

    for run_cmd in (sb.get("run") or ()):
        if str(run_cmd).strip():
            lines.append(f"RUN {run_cmd}")

    if sb_env := filter_sandbox_env(sb.get("env")):
        for ek, ev in sorted(sb_env.items()):
            lines.append(f"ENV {ek}={json.dumps(ev)}")

    mk_dirs = [AGENT_WORKDIR, CODE_DIR]
    if ensure_workdir:
        mk_dirs.append(ensure_workdir)
    mk_q = " ".join(shlex.quote(d) for d in dict.fromkeys(mk_dirs))
    lines.append(f"RUN mkdir -p {mk_q} && chmod 1777 {shlex.quote(AGENT_WORKDIR)}")
    if orig_workdir:
        lines.append(f"WORKDIR {orig_workdir}")
    if orig_user:
        lines.append(f"USER {orig_user}")
    return "\n".join(lines) + "\n"


def prepare_agent_env_dir(
    cache_root: Path,
    *,
    task_dir: Path | None = None,
    sandbox_cfg: dict[str, Any] | None = None,
    harnesses: Iterable[str] = (),
) -> tuple[Path, str, Any, str | None]:
    """Build a content-addressed Harbor environment directory and EnvironmentConfig for agents.

    Returns `(env_dir, env_name, env_config, task_workdir)`.
    """
    from harbor.models.task.config import EnvironmentConfig

    sb = dict(sandbox_cfg or {})
    needed_harnesses = tuple(sorted({str(h) for h in harnesses if h and h in _CLI_INSTALL_SNIPPETS}))
    task_env_dir: Path | None = None
    base_cfg = EnvironmentConfig()
    task_workdir: str | None = None

    if task_dir is not None and (Path(task_dir) / "task.toml").is_file():
        from harbor.models.task.task import Task

        task = Task(Path(task_dir), disable_verification=True)
        base_cfg = task.config.environment.model_copy(deep=True)
        task_env_dir = task.paths.environment_dir
        task_workdir = base_cfg.workdir

        if (task_env_dir / "docker-compose.yaml").is_file():
            env_name = f"swarmory-{hashlib.sha256(str(task_env_dir.resolve()).encode()).hexdigest()[:12]}"
            return task_env_dir, env_name, base_cfg, task_workdir

    base_df_text = ""
    source_hash = ""
    if task_env_dir is not None and (task_env_dir / "Dockerfile").is_file():
        base_df_text = (task_env_dir / "Dockerfile").read_text(encoding="utf-8")
        source_hash = _hash_tree(task_env_dir)
    else:
        base_image = str(sb.get("image") or base_cfg.docker_image or DEFAULT_BASE_IMAGE)
        base_df_text = f"FROM {base_image}\n"
        source_hash = hashlib.sha256(base_image.encode("utf-8")).hexdigest()

    orig_user, df_workdir = _dockerfile_last_user_workdir(base_df_text)
    if task_workdir is None and task_dir is not None:
        task_workdir = df_workdir or "/app"

    overlay = _overlay_dockerfile_snippet(
        harnesses=needed_harnesses,
        sandbox_cfg=sb,
        orig_user=orig_user,
        orig_workdir=df_workdir,
        ensure_workdir=task_workdir,
    )
    full_df = base_df_text.rstrip("\n") + "\n" + overlay
    spec_key = json.dumps(
        {
            "source_hash": source_hash,
            "harnesses": list(needed_harnesses),
            "sandbox": {k: sb.get(k) for k in ("image", "apt", "pip", "run", "env") if sb.get(k)},
            "task_workdir": task_workdir,
        },
        sort_keys=True,
    )
    env_hash = hashlib.sha256(spec_key.encode("utf-8")).hexdigest()[:16]
    env_dir = Path(cache_root) / f"env-{env_hash}"
    marker = env_dir / ".swarmory-ready"

    if not marker.is_file():
        tmp_dir = Path(cache_root) / f".tmp-{env_hash}-{secrets.token_hex(4)}"
        tmp_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            if task_env_dir is not None and task_env_dir.is_dir():
                shutil.copytree(task_env_dir, tmp_dir)
            else:
                tmp_dir.mkdir(parents=True, exist_ok=True)
            (tmp_dir / "Dockerfile").write_text(full_df, encoding="utf-8")
            (tmp_dir / ".swarmory-ready").write_text(env_hash, encoding="utf-8")
            try:
                tmp_dir.replace(env_dir)
            except OSError:
                if not marker.is_file():
                    shutil.rmtree(env_dir, ignore_errors=True)
                    tmp_dir.rename(env_dir)
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    # Clear docker_image so Harbor builds from our cached overlay Dockerfile;
    # keep workdir=None unless the task declared one so ensure_dirs() never fails on missing paths.
    eff_cfg = base_cfg.model_copy(update={"docker_image": None, "workdir": task_workdir})
    return env_dir, f"swarmory-{env_hash[:12]}", eff_cfg, task_workdir


def _stage_swarmory_package(dest_root: Path) -> Path:
    """Copy the stdlib-compatible swarmory package tree excluding bytecode caches."""
    pkg_dst = dest_root / "swarmory"
    if not pkg_dst.is_dir():
        shutil.copytree(
            PACKAGE_DIR,
            pkg_dst,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    return pkg_dst


async def _upload_swarmory_runtime(env: Any, staged_pkg: Path) -> None:
    """Upload the swarmory package to /opt/swarmory and install the /usr/local/bin/swarmory shim."""
    await env.upload_dir(staged_pkg, f"{CODE_DIR}/swarmory")
    shim_cmd = (
        f"printf '#!/bin/sh\\nPYTHONPATH={CODE_DIR} exec python3 -m swarmory.cli \"$@\"\\n' "
        f"> /usr/local/bin/swarmory && chmod 755 /usr/local/bin/swarmory "
        f"&& mkdir -p {AGENT_WORKDIR}/home && chmod 1777 {AGENT_WORKDIR} {AGENT_WORKDIR}/home "
        f"&& chmod -R a+rX {CODE_DIR}"
    )
    res = await env.exec(shim_cmd, user="root", timeout_sec=30)
    if res.return_code != 0:
        raise SandboxError(f"failed to install swarmory CLI shim: {res.stderr or res.stdout or res.return_code}")


class HarborSandbox:
    """Sandbox backend driven by Harbor EnvironmentFactory across Docker, Modal, Daytona, E2B, and more."""

    def __init__(
        self,
        kind: str = "docker",
        *,
        task_dir: Path | None = None,
        sandbox_cfg: dict[str, Any] | None = None,
        harnesses: Iterable[str] = (),
        cache_root: Path | None = None,
        work_root: Path | None = None,
        env_factory: Any = None,
    ) -> None:
        self.kind = str(kind)
        self.task_dir = Path(task_dir).resolve() if task_dir else None
        self.sandbox_cfg = dict(sandbox_cfg or {})
        self.harnesses = tuple(sorted({str(h) for h in harnesses if h}))
        self.cache_root = Path(cache_root) if cache_root else (Path(tempfile.gettempdir()) / "swarmory-harbor-envs")
        self.work_root = Path(work_root) if work_root else (Path(tempfile.gettempdir()) / "swarmory-harbor-sessions")
        self._env_factory = env_factory

        self._sessions: dict[str, dict[str, Any]] = {}
        self._exit_codes: dict[str, int | None] = {}
        self._pkg_stage_dir: Path | None = None

    def _get_staged_pkg(self) -> Path:
        if self._pkg_stage_dir is None or not (self._pkg_stage_dir / "swarmory").is_dir():
            self._pkg_stage_dir = Path(tempfile.mkdtemp(prefix="sw-pkg-stage-"))
            _stage_swarmory_package(self._pkg_stage_dir)
        return self._pkg_stage_dir / "swarmory"

    def _create_env(self, **kwargs: Any) -> Any:
        if self._env_factory is not None:
            return self._env_factory(**kwargs)
        from harbor.environments.factory import EnvironmentFactory
        from harbor.models.environment_type import EnvironmentType

        return EnvironmentFactory.create_environment(type=EnvironmentType(self.kind), **kwargs)

    async def start(self, spec: dict[str, Any]) -> str:
        from harbor.models.trial.paths import TrialPaths

        raw_net = validate_net(spec.get("net", "none"))
        raw_env = dict(spec.get("env") or {})
        check_agent_env(raw_env, extra_forbidden=spec.get("forbidden_env") or ())

        sb_cfg = {**self.sandbox_cfg, **dict(spec.get("sandbox") or {})}
        spec_harnesses = set(self.harnesses)
        if h := raw_env.get("SWARMORY_HARNESS"):
            spec_harnesses.add(h)

        env_dir, env_name, env_cfg, task_workdir = await asyncio.to_thread(
            prepare_agent_env_dir,
            self.cache_root,
            task_dir=self.task_dir,
            sandbox_cfg=sb_cfg,
            harnesses=spec_harnesses,
        )

        agent_env, eff_net = rewrite_agent_env_urls(raw_env, raw_net, sandbox_kind=self.kind)
        check_agent_env(agent_env, extra_forbidden=spec.get("forbidden_env") or ())
        agent_env.update(
            HOME=f"{AGENT_WORKDIR}/home",
            SWARMORY_DIR=AGENT_WORKDIR,
            PYTHONPATH=CODE_DIR,
        )
        agent_env.pop("SWARMORY_TOKEN_FILE", None)
        if task_workdir:
            agent_env.setdefault("SWARMORY_WORKDIR", task_workdir)

        net_policy = network_policy_for(eff_net)
        res_kw, gpu_types = resource_overrides(spec.get("resources") or {k: sb_cfg[k] for k in ("cpu", "memory", "gpu") if k in sb_cfg})
        if gpu_types:
            env_cfg = env_cfg.model_copy(update={"gpu_types": gpu_types})

        sid = f"hb-{self.kind}-{secrets.token_hex(6)}"
        trial_dir = self.work_root / sid
        trial_dir.mkdir(parents=True, exist_ok=True)
        trial_paths = TrialPaths(trial_dir)
        trial_paths.mkdir()

        extra_compose = extra_hosts_compose(
            trial_dir,
            sandbox_kind=self.kind,
            egress_control=(net_policy.network_mode.value != "public"),
        )
        create_kw: dict[str, Any] = {
            "environment_dir": env_dir,
            "environment_name": env_name,
            "session_id": sid,
            "trial_paths": trial_paths,
            "task_env_config": env_cfg,
            "network_policy": net_policy,
            **res_kw,
        }
        if extra_compose:
            create_kw["extra_docker_compose"] = extra_compose

        try:
            env = self._create_env(**create_kw)
            await env.start(force_build=False)
            await _upload_swarmory_runtime(env, self._get_staged_pkg())
        except Exception as exc:
            with contextlib.suppress(Exception):
                if "env" in locals():
                    await env.stop(delete=True)
            shutil.rmtree(trial_dir, ignore_errors=True)
            raise SandboxError(f"HarborSandbox({self.kind}) failed to start: {exc}") from exc

        cmd_list = list(spec.get("cmd") or ("python3", "-m", "swarmory.worker"))
        cmd_str = shlex.join(cmd_list)
        timeout_sec = int(spec.get("timeout") or 3600)
        log_path = Path(spec["log_path"]) if spec.get("log_path") else None
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)

        async def _run_worker() -> None:
            streamed = False

            async def _on_output(chunk: str, _stream: str) -> None:
                nonlocal streamed
                if log_path is not None and chunk:
                    streamed = True
                    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh:
                        fh.write(chunk)

            rc: int | None = 1
            try:
                with env.scoped_output_callback(_on_output if log_path is not None else None):
                    res = await env.exec(
                        cmd_str,
                        cwd=task_workdir or AGENT_WORKDIR,
                        env=agent_env,
                        timeout_sec=timeout_sec,
                    )
                rc = int(res.return_code)
                if log_path is not None and not streamed:
                    combined = "".join(p for p in (res.stdout, res.stderr) if p)
                    if combined:
                        with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh:
                            fh.write(combined)
            except asyncio.CancelledError:
                rc = None
                raise
            except Exception as exc:
                logger.warning("HarborSandbox(%s) exec failed for %s: %s", self.kind, sid, exc)
                if log_path is not None:
                    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh:
                        fh.write(f"\n[swarmory] container exec error: {exc}\n")
                rc = 1
            finally:
                self._exit_codes[sid] = rc
                await self._cleanup_session(sid, cancel_task=False)

        tags = {str(k): str(v) for k, v in (spec.get("tags") or {}).items()}
        self._exit_codes[sid] = None
        task = asyncio.create_task(_run_worker())
        self._sessions[sid] = {"env": env, "task": task, "tags": tags, "trial_dir": trial_dir, "stopped": False}
        return sid

    async def _cleanup_session(self, sid: str, *, cancel_task: bool) -> None:
        rec = self._sessions.get(sid)
        if rec is None:
            return
        if cancel_task:
            task = rec["task"]
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if not rec["stopped"]:
            rec["stopped"] = True
            with contextlib.suppress(Exception):
                await rec["env"].stop(delete=True)
            shutil.rmtree(rec["trial_dir"], ignore_errors=True)
        self._sessions.pop(sid, None)

    def poll_exit(self, sandbox_id: str) -> int | None:
        return self._exit_codes.get(sandbox_id)

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        want = {str(k): str(v) for k, v in (tags or {}).items()}
        out: list[dict[str, Any]] = []
        for sid, rec in list(self._sessions.items()):
            if not rec["task"].done() and all(rec["tags"].get(k) == v for k, v in want.items()):
                out.append({"id": sid, "tags": dict(rec["tags"])})
        return out

    async def stop(self, sandbox_id: str) -> None:
        await self._cleanup_session(sandbox_id, cancel_task=True)

    async def run_cmd(
        self,
        cwd: Path,
        cmd: list[str],
        timeout: float = 60.0,
        env: dict[str, str] | None = None,
    ) -> tuple[int | None, str]:
        from harbor.models.task.config import EnvironmentConfig
        from harbor.models.trial.paths import TrialPaths

        extra_env = dict(env or {})
        check_agent_env(extra_env)
        sid = f"hb-cmd-{secrets.token_hex(6)}"
        trial_dir = self.work_root / sid
        trial_dir.mkdir(parents=True, exist_ok=True)
        trial_paths = TrialPaths(trial_dir)
        trial_paths.mkdir()

        if self.task_dir is not None and (self.task_dir / "task.toml").is_file():
            from harbor.models.task.task import Task

            task = Task(self.task_dir, disable_verification=True)
            env_dir = task.paths.environment_dir
            env_cfg = task.config.environment.model_copy(deep=True)
            env_name = f"swarmory-cmd-{hashlib.sha256(str(env_dir).encode()).hexdigest()[:12]}"
            workdir = env_cfg.workdir or "/app"
        else:
            env_dir = trial_dir / "env"
            env_dir.mkdir(parents=True, exist_ok=True)
            base_img = str(self.sandbox_cfg.get("image") or DEFAULT_BASE_IMAGE)
            env_cfg = EnvironmentConfig(docker_image=base_img, workdir=None)
            env_name = f"swarmory-cmd-{hashlib.sha256(base_img.encode()).hexdigest()[:12]}"
            workdir = "/work"

        env_inst = self._create_env(
            environment_dir=env_dir,
            environment_name=env_name,
            session_id=sid,
            trial_paths=trial_paths,
            task_env_config=env_cfg,
            network_policy=network_policy_for("none"),
        )
        try:
            await env_inst.start(force_build=False)
            await env_inst.exec(f"mkdir -p {shlex.quote(workdir)}", timeout_sec=15)
            await env_inst.upload_dir(Path(cwd), workdir)
            res = await env_inst.exec(shlex.join(list(cmd)), cwd=workdir, env=extra_env or None, timeout_sec=max(1, int(timeout)))
            combined = "\n".join(p for p in (res.stdout, res.stderr) if p)
            return int(res.return_code), combined
        except asyncio.TimeoutError:
            return None, "timed out"
        except Exception as exc:
            return None, str(exc)
        finally:
            with contextlib.suppress(Exception):
                await env_inst.stop(delete=True)
            shutil.rmtree(trial_dir, ignore_errors=True)


async def bootstrap_task_seed(
    task_dir: Path,
    dest_dir: Path,
    *,
    sandbox_kind: str = "docker",
    env_factory: Any = None,
) -> dict[str, Any]:
    """Resolve starter files and container workdir for a Harbor task before agent waves launch.

    Fast path: if `environment/workspace/` exists on host, returns it directly with zero container startup.
    Container path: starts the task environment once, exports a git bundle when `workdir/.git` exists,
    or tars `workdir` excluding venvs, caches, and files over 10 MiB.
    """
    from harbor.environments.factory import EnvironmentFactory
    from harbor.models.environment_type import EnvironmentType
    from harbor.models.task.task import Task
    from harbor.models.trial.paths import TrialPaths

    tdir = Path(task_dir).resolve()
    task = Task(tdir, disable_verification=True)
    workdir = task.config.environment.workdir
    if workdir is None and (task.paths.environment_dir / "Dockerfile").is_file():
        _, df_wd = _dockerfile_last_user_workdir((task.paths.environment_dir / "Dockerfile").read_text(encoding="utf-8"))
        workdir = df_wd

    host_ws = task.paths.environment_dir / "workspace"
    if host_ws.is_dir():
        return {"seed_path": host_ws, "bundle_path": None, "workdir": workdir or "/app"}

    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    trial_dir = dest / f"bootstrap-{secrets.token_hex(4)}"
    trial_paths = TrialPaths(trial_dir)
    trial_paths.mkdir()

    env_kind = "docker" if sandbox_kind == "local" else sandbox_kind
    env_cfg = task.config.environment.model_copy(deep=True)
    create_kw: dict[str, Any] = {
        "environment_dir": task.paths.environment_dir,
        "environment_name": f"swarmory-boot-{hashlib.sha256(str(tdir).encode()).hexdigest()[:12]}",
        "session_id": f"boot-{secrets.token_hex(6)}",
        "trial_paths": trial_paths,
        "task_env_config": env_cfg,
        "network_policy": network_policy_for("none"),
    }
    env = env_factory(**create_kw) if env_factory is not None else EnvironmentFactory.create_environment(
        type=EnvironmentType(env_kind), **create_kw
    )
    try:
        await env.start(force_build=False)
        if not workdir:
            pwd_res = await env.exec("pwd", timeout_sec=15)
            workdir = (pwd_res.stdout or "").strip().splitlines()[-1].strip() if pwd_res.stdout else "/app"

        git_check = await env.exec(
            f"test -d {shlex.quote(workdir)}/.git && command -v git >/dev/null 2>&1 && echo YES || echo NO",
            timeout_sec=15,
        )
        if "YES" in (git_check.stdout or ""):
            bundle_res = await env.exec(
                f"git -C {shlex.quote(workdir)} bundle create /tmp/sw-seed.bundle HEAD",
                timeout_sec=120,
            )
            if bundle_res.return_code == 0:
                bundle_host = dest / "container-seed.bundle"
                await env.download_file("/tmp/sw-seed.bundle", bundle_host)
                return {"seed_path": None, "bundle_path": bundle_host, "workdir": workdir}

        # Fallback: tar workdir excluding venvs, caches, and large binary files (> 10 MiB).
        excludes_json = json.dumps(list(_SEED_EXCLUDES))
        py_pack = (
            "import json, os, tarfile\n"
            f"root = {workdir!r}\n"
            f"excl = set({excludes_json})\n"
            f"cap = {_SEED_MAX_FILE_BYTES}\n"
            "with tarfile.open('/tmp/sw-seed.tar', 'w') as tf:\n"
            "  for cur, dirs, files in os.walk(root, followlinks=False):\n"
            "    dirs[:] = [d for d in dirs if d not in excl]\n"
            "    for f in files:\n"
            "      fp = os.path.join(cur, f)\n"
            "      try:\n"
            "        if os.path.islink(fp) or os.path.getsize(fp) <= cap:\n"
            "          tf.add(fp, arcname=os.path.relpath(fp, root), recursive=False)\n"
            "      except OSError:\n"
            "        pass\n"
        )
        pack_res = await env.exec(f"python3 -c {shlex.quote(py_pack)}", timeout_sec=120)
        if pack_res.return_code != 0:
            ex_flags = " ".join(f"--exclude={shlex.quote(x)}" for x in _SEED_EXCLUDES)
            pack_res = await env.exec(f"tar -cf /tmp/sw-seed.tar {ex_flags} -C {shlex.quote(workdir)} .", timeout_sec=120)
        if pack_res.return_code != 0:
            raise SandboxError(f"failed to snapshot container workdir {workdir!r}: {pack_res.stderr or pack_res.stdout}")
        tar_host = dest / "container-seed.tar"
        seed_tree = dest / "seed_tree"
        seed_tree.mkdir(parents=True, exist_ok=True)
        await env.download_file("/tmp/sw-seed.tar", tar_host)
        with tarfile.open(tar_host, "r") as tf:
            tf.extractall(seed_tree, filter="data")
        return {"seed_path": seed_tree, "bundle_path": None, "workdir": workdir}
    finally:
        with contextlib.suppress(Exception):
            await env.stop(delete=True)
        shutil.rmtree(trial_dir, ignore_errors=True)

"""Harbor execution backend wrapping EnvironmentFactory across all 38 Harbor runtimes."""
from __future__ import annotations

import asyncio, contextlib, fcntl, hashlib, importlib.metadata, json, logging, os, re, secrets, shlex, shutil, sys, tarfile, tempfile, tomllib
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from swarmory.harnesses import get_harness, harness_install_commands
from .base import SandboxError, check_agent_env, filter_sandbox_env, parse_resources, validate_net

logger = logging.getLogger(__name__)
PACKAGE_DIR = Path(__file__).resolve().parents[1]
AGENT_WORKDIR, CODE_DIR, DEFAULT_BASE_IMAGE = "/var/lib/swarmory-agent", "/opt/swarmory", "python:3.12-slim"
CLI_SHIM_CMD = f"printf '#!/bin/sh\\nPYTHONPATH={CODE_DIR} exec python3 -m swarmory.cli \"$@\"\\n' > /usr/local/bin/swarmory && chmod 755 /usr/local/bin/swarmory"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DOCKER_LIKE_BACKENDS = frozenset({"docker", "podman"})
EGRESS_SIDECAR_SERVICE = "harbor-docker-egress-control-sidecar"
_USER_RE = re.compile(r"^\s*USER\s+(\S+)", re.IGNORECASE)
_WORKDIR_RE = re.compile(r"^\s*WORKDIR\s+(.+?)\s*$", re.IGNORECASE)
_SAFE_AGENT_DIR_RE = re.compile(r"[^A-Za-z0-9_.-]+")
CONTAINER_MODES = ("separate-container", "shared-container")
_SEED_EXCLUDES = (".git", ".venv", "venv", "node_modules", "__pycache__", ".cache")
_SEED_MAX_FILE_BYTES = 10 * 1024 * 1024
_CONTAINER_PKG_FILES = ("__init__.py", "worker.py", "git_client.py", "client.py", "cli.py", "guide.py",
                        "agent_mcp.py", "mcp_stdio.py", "mcp_events.py", "registry.py")
_CONTAINER_PKG_DIRS = ("harnesses",)
_STAGE_SKIP = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".git"})
_SERVER_DIST_ROOTS = ("starlette", "uvicorn", "httpx")


def _stage_pure_python_server_deps(dest_root: Path) -> None:
    """Copy pure-Python server dependencies (`starlette`, `uvicorn`, `httpx`, transitive) from the host env."""
    seen: set[str] = set()

    def _walk(pkg: str) -> None:
        key = pkg.lower().replace("_", "-")
        if not key or key in seen:
            return
        seen.add(key)
        try:
            dist = importlib.metadata.distribution(pkg)
        except importlib.metadata.PackageNotFoundError:
            return
        for rel in dist.files or ():
            parts = rel.parts
            if not parts or parts[0].endswith((".dist-info", ".data")) or ".." in parts or "__pycache__" in parts:
                continue
            if rel.suffix in (".so", ".pyd", ".dylib", ".pyc", ".pyo"):
                continue
            src = Path(dist.locate_file(rel))
            if not src.is_file():
                continue
            dst = dest_root / Path(*parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        for req in dist.requires or ():
            if "extra ==" in req or "extra==" in req:
                continue
            name = req.split(";")[0].split()[0].split(">")[0].split("<")[0].split("=")[0].split("!")[0].split("[")[0]
            if name:
                _walk(name)

    for root in _SERVER_DIST_ROOTS:
        _walk(root)


def stage_swarmory_package(dest_root: Path, *, include_server_deps: bool = False) -> Path:
    """Stage the full `swarmory` package (and optional pure-Python server deps) for in-container execution."""
    dst = dest_root / "swarmory"
    shutil.copytree(
        PACKAGE_DIR,
        dst,
        ignore=lambda _src, names: [n for n in names if n in _STAGE_SKIP],
    )
    if include_server_deps:
        _stage_pure_python_server_deps(dest_root)
    return dest_root if include_server_deps else dst


def stage_container_package(src_pkg: Path, dst_pkg: Path) -> Path:
    """Copy only the stdlib-only worker + agent CLI modules into a clean staging dir for container upload."""
    dst_pkg.mkdir(parents=True, exist_ok=True)
    for fname in _CONTAINER_PKG_FILES:
        src = src_pkg / fname
        if src.is_file():
            shutil.copy2(src, dst_pkg / fname)
    for dname in _CONTAINER_PKG_DIRS:
        src = src_pkg / dname
        if src.is_dir():
            shutil.copytree(src, dst_pkg / dname, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "node_modules"))
    return dst_pkg


def container_bootstrap_cmd(
    harness: str | tuple[str, ...],
    *,
    server_deps: bool = False,
    need_git: bool = True,
) -> str:
    """Build a shell command that installs missing system packages, agent CLIs, optional server deps, and the swarmory CLI shim."""
    harnesses = [harness] if isinstance(harness, str) else list(harness)
    cli_cmds = harness_install_commands(harnesses)
    need_tools = ["bash", "python3", *(["git"] if need_git else ()), *(["curl"] if cli_cmds else ())]
    have_tools = " && ".join(f"command -v {t} >/dev/null 2>&1" for t in need_tools)
    if server_deps:
        have_tools += " && python3 -c 'import starlette, uvicorn, httpx' >/dev/null 2>&1"
    apt_pip = " && (python3 -m pip --version >/dev/null 2>&1 || apt-get install -y --no-install-recommends python3-pip)" if server_deps else ""
    dnf_pip = " python3-pip" if server_deps else ""
    apk_pip = " py3-pip" if server_deps else ""
    pkg_install = (
        f"({have_tools}) || ("
        "if command -v apt-get >/dev/null 2>&1; then "
        "export DEBIAN_FRONTEND=noninteractive && apt-get update && "
        "apt-get install -y --no-install-recommends bash git ca-certificates curl procps && "
        f"(command -v python3 >/dev/null 2>&1 || apt-get install -y --no-install-recommends python3){apt_pip} && "
        "rm -rf /var/lib/apt/lists/*; "
        f"elif command -v dnf >/dev/null 2>&1; then dnf install -y bash git ca-certificates curl procps-ng python3{dnf_pip} && dnf clean all; "
        f"elif command -v apk >/dev/null 2>&1; then apk add --no-cache bash git ca-certificates curl procps python3{apk_pip}; fi)"
    )
    parts = [pkg_install, *cli_cmds]
    if server_deps:
        parts.append(
            "python3 -c 'import starlette, uvicorn, httpx' >/dev/null 2>&1 || "
            "((python3 -m pip --version >/dev/null 2>&1 || python3 -m ensurepip --upgrade >/dev/null 2>&1) && "
            "(python3 -m pip install --no-cache-dir --break-system-packages 'starlette>=0.40' 'uvicorn>=0.30' 'httpx>=0.27' || "
            "python3 -m pip install --no-cache-dir 'starlette>=0.40' 'uvicorn>=0.30' 'httpx>=0.27'))"
        )
    parts.append(CLI_SHIM_CMD)
    return " && ".join(p for p in parts if p)


def harbor_env_names() -> tuple[str, ...]:
    """Return sorted backend names registered in Harbor EnvironmentFactory (lazy import)."""
    from harbor.environments.factory import EnvironmentFactory
    return tuple(sorted(EnvironmentFactory.registered_names()))


def rewrite_loopback_url(url: str, *, sandbox_kind: str) -> str:
    """Rewrite localhost URLs to host.docker.internal for local container backends."""
    raw = (url or "").strip()
    if not raw or sandbox_kind not in DOCKER_LIKE_BACKENDS: return raw
    parsed = urlsplit(raw)
    if parsed.hostname not in LOOPBACK_HOSTS: return raw
    return parsed._replace(netloc=f"host.docker.internal:{parsed.port}" if parsed.port else "host.docker.internal").geturl()


def rewrite_agent_env_urls(env: dict[str, str], net: str | list[str], *, sandbox_kind: str) -> tuple[dict[str, str], str | list[str]]:
    """Rewrite loopback server/proxy/guide URLs for Docker-like backends and update the allowlist."""
    if sandbox_kind not in DOCKER_LIKE_BACKENDS: return dict(env), net
    out_env, changed = dict(env), False
    for key in ("SWARMORY_SERVER_URL", "SWARMORY_PROXY_URL", "SWARMORY_GUIDE"):
        if (val := out_env.get(key)) and (new_val := rewrite_loopback_url(val, sandbox_kind=sandbox_kind)) != val:
            out_env[key], changed = new_val, True
    if not changed or not isinstance(net, list): return out_env, net
    return out_env, list(dict.fromkeys("host.docker.internal" if h in LOOPBACK_HOSTS else h for h in net))


def extra_hosts_compose(dir_path: Path, *, sandbox_kind: str, egress_control: bool) -> list[Path] | None:
    """Create a compose overlay adding host.docker.internal on Linux Docker/Podman."""
    if sys.platform != "linux" or sandbox_kind not in DOCKER_LIKE_BACKENDS: return None
    svc = EGRESS_SIDECAR_SERVICE if egress_control else "main"
    path = Path(dir_path) / "swarmory-host-gateway.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"services": {svc: {"extra_hosts": ["host.docker.internal:host-gateway"]}}}, indent=2), encoding="utf-8")
    return [path]


def network_policy_for(net: Any) -> Any:
    """Convert a validated Swarmory net spec into a Harbor NetworkPolicy."""
    from harbor.environments.base import NetworkMode, NetworkPolicy
    clean = validate_net(net)
    return NetworkPolicy(network_mode=NetworkMode.NO_NETWORK) if clean == "none" else NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=list(clean))


def resource_overrides(resources: dict[str, Any] | None) -> tuple[dict[str, Any], list[str] | None]:
    """Map Swarmory resource specs to Harbor BaseEnvironment override kwargs and optional gpu_types."""
    if not resources: return {}, None
    parsed, kw, gpu_types = parse_resources(resources), {}, None
    if "cpu" in parsed:
        cpu = parsed["cpu"]
        kw["override_cpus"] = float(cpu[1] if isinstance(cpu, tuple) else cpu)
    if "memory" in parsed:
        mem = parsed["memory"]
        kw["override_memory_mb"] = int(mem[1] if isinstance(mem, tuple) else mem)
    if "gpu" in parsed:
        gpu = parsed["gpu"]
        if gpu is None: kw["override_gpus"] = 0
        else:
            gtype, _, cnt_s = str(gpu).partition(":")
            kw["override_gpus"] = int(cnt_s) if cnt_s.isdigit() and int(cnt_s) > 0 else 1
            if gtype: gpu_types = [gtype]
    return kw, gpu_types


def _dockerfile_last_user_workdir(text: str) -> tuple[str | None, str | None]:
    last_user = last_wd = None
    for line in text.splitlines():
        if m := _USER_RE.match(line): last_user = m.group(1)
        elif m := _WORKDIR_RE.match(line): last_wd = m.group(1).strip().strip("\"'")
    return last_user, last_wd


def _hash_tree(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix().encode("utf-8")
        if p.is_symlink(): h.update(rel + b"->" + os.readlink(p).encode("utf-8") + b"\x00")
        elif p.is_file(): h.update(rel + b"\x00" + p.read_bytes() + b"\x00")
    return h.hexdigest()


def read_task_toml(path: Path | str | None) -> dict[str, Any]:
    """Parse task.toml with stdlib tomllib, or return {} if absent."""
    if path is None or not (tf := Path(path) / "task.toml").is_file():
        return {}
    return tomllib.loads(tf.read_text(encoding="utf-8"))


def _read_task_agent_user(task_dir: Path | None) -> str | None:
    data = read_task_toml(task_dir)
    u = (data.get("agent") or {}).get("user") if isinstance(data.get("agent"), dict) else None
    return str(u) if u else None


def _load_env_source(task_dir: Path | None) -> tuple[Path | None, Any, str | None, str | None]:
    """Resolve (env_dir, EnvironmentConfig, workdir, agent_user) for a task.toml or plain environment/ folder."""
    from harbor.models.task.config import EnvironmentConfig

    if task_dir is None:
        return None, EnvironmentConfig(), None, None
    tdir = Path(task_dir).resolve()
    if (tdir / "task.toml").is_file():
        from harbor.models.task.task import Task

        task = Task(tdir, disable_verification=True)
        return task.paths.environment_dir, task.config.environment.model_copy(deep=True), task.config.environment.workdir, task.config.agent.user
    env_dir = tdir / "environment"
    if (env_dir / "Dockerfile").is_file() or (env_dir / "docker-compose.yaml").is_file():
        return env_dir, EnvironmentConfig(), None, None
    return None, EnvironmentConfig(), None, None


async def _resolve_container_workdir(env: Any, env_dir: Path | None, workdir: str | None) -> str:
    """Resolve container workdir from explicit config, Dockerfile WORKDIR, or pwd (never bare '/')."""
    if not workdir and env_dir is not None and (env_dir / "Dockerfile").is_file():
        _, workdir = _dockerfile_last_user_workdir((env_dir / "Dockerfile").read_text(encoding="utf-8", errors="replace"))
    if not workdir:
        pwd_res = await env.exec("pwd", timeout_sec=15)
        workdir = (pwd_res.stdout or "").strip().splitlines()[-1].strip() if pwd_res.stdout else ""
    return "/app" if workdir in ("", "/") else workdir


def _create_trial_env(
    kind: str, *, env_dir: Path, env_name: str, session_id: str, trial_dir: Path, env_cfg: Any,
    net_policy: Any, extra_compose: list[Path] | None = None, res_kw: dict[str, Any] | None = None, env_factory: Any = None,
) -> tuple[Any, Any]:
    """Create TrialPaths and instantiate a Harbor BaseEnvironment (or injected factory)."""
    from harbor.models.trial.paths import TrialPaths

    trial_dir.mkdir(parents=True, exist_ok=True)
    trial_paths = TrialPaths(trial_dir)
    trial_paths.mkdir()
    kw: dict[str, Any] = {
        "environment_dir": env_dir, "environment_name": env_name, "session_id": session_id,
        "trial_paths": trial_paths, "task_env_config": env_cfg, "network_policy": net_policy, **(res_kw or {}),
    }
    if extra_compose: kw["extra_docker_compose"] = extra_compose
    if env_factory is not None: return env_factory(**kw), trial_paths
    from harbor.environments.factory import EnvironmentFactory
    from harbor.models.environment_type import EnvironmentType
    return EnvironmentFactory.create_environment(type=EnvironmentType(kind), **kw), trial_paths


def _overlay_dockerfile_snippet(
    *, harnesses: tuple[str, ...], sandbox_cfg: dict[str, Any] | None, orig_user: str | None,
    agent_user: str | None, orig_workdir: str | None, ensure_workdir: str | None,
) -> str:
    sb = sandbox_cfg or {}
    lines = ["", "# Swarmory agent layer", "USER root"]
    all_apt = " ".join(shlex.quote(p) for p in dict.fromkeys(("git", "ca-certificates", "curl", "procps", *(str(p) for p in (sb.get("apt") or ()) if str(p).strip()))))
    lines.append(
        "RUN if command -v apt-get >/dev/null 2>&1; then "
        f"export DEBIAN_FRONTEND=noninteractive && apt-get update && apt-get install -y --no-install-recommends {all_apt} && "
        "(command -v python3 >/dev/null 2>&1 || apt-get install -y --no-install-recommends python3) && rm -rf /var/lib/apt/lists/*; "
        "elif command -v apk >/dev/null 2>&1; then apk add --no-cache git ca-certificates curl procps python3; "
        "elif command -v dnf >/dev/null 2>&1; then dnf install -y git ca-certificates curl procps-ng python3 && dnf clean all; fi"
    )
    if cli_cmds := harness_install_commands(harnesses):
        lines.append("RUN " + " && ".join(cli_cmds))
    if pip_pkgs := [str(p) for p in (sb.get("pip") or ()) if str(p).strip()]:
        pq = " ".join(shlex.quote(p) for p in pip_pkgs)
        lines.append(f"RUN python3 -m pip install --no-cache-dir --break-system-packages {pq} || python3 -m pip install --no-cache-dir {pq}")
    for run_cmd in (sb.get("run") or ()):
        if str(run_cmd).strip(): lines.append(f"RUN {run_cmd}")
    for ek, ev in sorted(filter_sandbox_env(sb.get("env")).items()):
        lines.append(f"ENV {ek}={json.dumps(ev)}")
    setup_dirs = f"mkdir -p {shlex.quote(AGENT_WORKDIR)} {shlex.quote(CODE_DIR)} && chmod 1777 {shlex.quote(AGENT_WORKDIR)}"
    if ensure_workdir:
        wq, eff_user = shlex.quote(ensure_workdir), orig_user or agent_user
        chown_part = f" && chown {shlex.quote(eff_user)} {wq}" if eff_user not in (None, "", "root", "0") else ""
        setup_dirs += f" && (test -d {wq} || (mkdir -p {wq}{chown_part}))"
    lines.append(f"RUN {setup_dirs}")
    if orig_workdir: lines.append(f"WORKDIR {orig_workdir}")
    if orig_user: lines.append(f"USER {orig_user}")
    return "\n".join(lines) + "\n"


def prepare_agent_env_dir(
    cache_root: Path, *, task_dir: Path | None = None, sandbox_cfg: dict[str, Any] | None = None, harnesses: Iterable[str] = (),
) -> tuple[Path, str, Any, str | None]:
    """Build a content-addressed Harbor environment dir and EnvironmentConfig. Returns (env_dir, env_name, env_cfg, task_workdir)."""
    sb = dict(sandbox_cfg or {})
    needed_set: set[str] = set()
    for h in harnesses:
        if not h:
            continue
        try:
            if (getattr(get_harness(str(h)), "install_snippet", "") or "").strip():
                needed_set.add(str(h))
        except Exception:
            continue
    needed = tuple(sorted(needed_set))
    task_env_dir, base_cfg, task_workdir, agent_user = _load_env_source(task_dir)
    if task_env_dir is not None and (task_env_dir / "docker-compose.yaml").is_file():
        if task_workdir is None and (task_env_dir / "Dockerfile").is_file():
            _, task_workdir = _dockerfile_last_user_workdir((task_env_dir / "Dockerfile").read_text(encoding="utf-8", errors="replace"))
        return task_env_dir, f"swarmory-{hashlib.sha256(str(task_env_dir.resolve()).encode()).hexdigest()[:12]}", base_cfg, task_workdir

    if task_env_dir is not None and (task_env_dir / "Dockerfile").is_file():
        base_df_text, source_hash = (task_env_dir / "Dockerfile").read_text(encoding="utf-8"), _hash_tree(task_env_dir)
    else:
        base_image = str(sb.get("image") or base_cfg.docker_image or DEFAULT_BASE_IMAGE)
        base_df_text, source_hash = f"FROM {base_image}\n", hashlib.sha256(base_image.encode("utf-8")).hexdigest()

    orig_user, df_workdir = _dockerfile_last_user_workdir(base_df_text)
    if task_workdir is None and task_dir is not None: task_workdir = df_workdir or "/app"
    full_df = base_df_text.rstrip("\n") + "\n" + _overlay_dockerfile_snippet(
        harnesses=needed, sandbox_cfg=sb, orig_user=orig_user, agent_user=agent_user, orig_workdir=df_workdir, ensure_workdir=task_workdir,
    )
    env_hash = hashlib.sha256(json.dumps({
        "source_hash": source_hash, "harnesses": list(needed), "agent_user": agent_user,
        "sandbox": {k: sb.get(k) for k in ("image", "apt", "pip", "run", "env") if sb.get(k)}, "task_workdir": task_workdir,
    }, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    env_dir, marker = Path(cache_root) / f"env-{env_hash}", Path(cache_root) / f"env-{env_hash}" / ".swarmory-ready"

    if not marker.is_file():
        cache_p = Path(cache_root)
        cache_p.mkdir(parents=True, exist_ok=True)
        lock_path = cache_p / f".lock-{env_hash}"
        with lock_path.open("a+", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                if not marker.is_file():
                    tmp_dir = Path(tempfile.mkdtemp(prefix=f".tmp-{env_hash}-", dir=cache_p))
                    try:
                        if task_env_dir is not None and task_env_dir.is_dir():
                            shutil.copytree(task_env_dir, tmp_dir, dirs_exist_ok=True)
                        (tmp_dir / "Dockerfile").write_text(full_df, encoding="utf-8")
                        (tmp_dir / ".swarmory-ready").write_text(env_hash, encoding="utf-8")
                        if env_dir.exists():
                            shutil.rmtree(env_dir)
                        os.replace(tmp_dir, env_dir)
                    finally:
                        if tmp_dir.exists():
                            shutil.rmtree(tmp_dir, ignore_errors=True)
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
    return env_dir, f"swarmory-{env_hash[:12]}", base_cfg.model_copy(update={"docker_image": None, "workdir": task_workdir}), task_workdir


async def _upload_swarmory_runtime(env: Any, staged_pkg: Path, *, task_workdir: str | None = None, agent_user: str | None = None) -> None:
    prep = await env.exec(f"mkdir -p {CODE_DIR} {AGENT_WORKDIR}/home {AGENT_WORKDIR}/agents", user="root", timeout_sec=15)
    if prep.return_code != 0: raise SandboxError(f"failed to prepare {CODE_DIR}: {prep.stderr or prep.stdout or prep.return_code}")
    await env.upload_dir(staged_pkg, f"{CODE_DIR}/swarmory")
    chown_wd = ""
    if task_workdir and agent_user and agent_user not in ("root", "0"):
        wq, uq = shlex.quote(task_workdir), shlex.quote(agent_user)
        chown_wd = f" && if [ -d {wq} ]; then chown -R {uq} {wq}; fi"
    shim = f"{CLI_SHIM_CMD} && chmod 1777 {AGENT_WORKDIR} {AGENT_WORKDIR}/home {AGENT_WORKDIR}/agents && chmod -R a+rX {CODE_DIR}{chown_wd}"
    res = await env.exec(shim, user="root", timeout_sec=30)
    if res.return_code != 0: raise SandboxError(f"failed to install swarmory CLI shim: {res.stderr or res.stdout or res.return_code}")


async def _delete_environment(env: Any, trial_dir: Path | None) -> None:
    try:
        if env is not None:
            await env.stop(delete=True)
    except Exception as exc:
        name = trial_dir.name if trial_dir is not None else "shared"
        raise SandboxError(f"failed to delete Harbor environment {name}: {type(exc).__name__}") from exc
    finally:
        if trial_dir is not None:
            shutil.rmtree(trial_dir, ignore_errors=True)


class _Session(NamedTuple):
    worker: asyncio.Task[int]
    cleanup: asyncio.Task[None]
    tags: dict[str, str]
    shared: bool = False
    pid_file: str | None = None
    agent_user: str | None = None


class HarborSandbox:
    """Sandbox backend driven by Harbor EnvironmentFactory across Docker, Modal, Daytona, E2B, and more."""

    def __init__(
        self, kind: str = "docker", *, task_dir: Path | None = None, sandbox_cfg: dict[str, Any] | None = None,
        harnesses: Iterable[str] = (), container_mode: str | None = None,
        existing_env: Any = None, existing_workdir: str | None = None, existing_agent_user: str | None = None,
        cache_root: Path | None = None, work_root: Path | None = None, env_factory: Any = None,
    ) -> None:
        self.kind, self.task_dir = str(kind), Path(task_dir).resolve() if task_dir else None
        self.sandbox_cfg, self.harnesses = dict(sandbox_cfg or {}), tuple(sorted({str(h) for h in harnesses if h}))
        eff_mode = "shared-container" if existing_env is not None else str(container_mode or self.sandbox_cfg.get("container_mode") or "separate-container")
        if eff_mode not in CONTAINER_MODES:
            raise ValueError(f"invalid container_mode {eff_mode!r} (expected one of {CONTAINER_MODES})")
        self.container_mode = eff_mode
        self.cache_root = Path(cache_root) if cache_root else (Path(tempfile.gettempdir()) / "swarmory-harbor-envs")
        self.work_root = Path(work_root) if work_root else (Path(tempfile.gettempdir()) / "swarmory-harbor-sessions")
        self._env_factory = env_factory
        self._sessions: dict[str, _Session] = {}
        self._pkg_stage_dir: Path | None = None
        self._shared_lock = asyncio.Lock()
        self._shared_env: Any = None
        self._shared_trial_dir: Path | None = None
        self._shared_task_workdir: str | None = existing_workdir
        self._shared_agent_user: str | None = existing_agent_user
        self._attached_env: Any = existing_env
        self._owns_shared_env: bool = existing_env is None

    def _get_staged_pkg(self) -> Path:
        if self._pkg_stage_dir is None or not (self._pkg_stage_dir / "swarmory").is_dir():
            self._pkg_stage_dir = Path(tempfile.mkdtemp(prefix="sw-pkg-stage-"))
            stage_container_package(PACKAGE_DIR, self._pkg_stage_dir / "swarmory")
        return self._pkg_stage_dir / "swarmory"

    def close(self) -> None:
        """Remove temporary staged package files created for container uploads."""
        if self._pkg_stage_dir is not None:
            shutil.rmtree(self._pkg_stage_dir, ignore_errors=True)
            self._pkg_stage_dir = None

    async def aclose(self) -> None:
        """Stop any remaining sessions, delete the shared container if booted, and clean staged files."""
        errors: list[BaseException] = []
        for sid in list(self._sessions):
            try:
                await self.stop(sid)
            except BaseException as exc:
                errors.append(exc)
        async with self._shared_lock:
            env, trial_dir, owns = self._shared_env, self._shared_trial_dir, self._owns_shared_env
            self._shared_env = self._shared_trial_dir = self._shared_task_workdir = self._shared_agent_user = None
            if owns and (env is not None or trial_dir is not None):
                try:
                    await _delete_environment(env, trial_dir)
                except BaseException as exc:
                    errors.append(exc)
        self.close()
        if errors:
            raise errors[0]

    async def _boot_env(
        self, *, sid: str, sb_cfg: dict[str, Any], harnesses: set[str], eff_net: Any, no_web: bool, resources: dict[str, Any],
    ) -> tuple[Any, Path, str | None, str | None]:
        from harbor.environments.base import NetworkMode, NetworkPolicy

        env_dir, env_name, env_cfg, task_workdir = await asyncio.to_thread(
            prepare_agent_env_dir, self.cache_root, task_dir=self.task_dir, sandbox_cfg=sb_cfg, harnesses=harnesses,
        )
        agent_user = _read_task_agent_user(self.task_dir)
        net_policy = network_policy_for(eff_net)
        res_kw, gpu_types = resource_overrides(resources)
        if gpu_types:
            env_cfg = env_cfg.model_copy(update={"gpu_types": gpu_types})
        trial_dir = self.work_root / sid
        extra_compose = extra_hosts_compose(trial_dir, sandbox_kind=self.kind, egress_control=(net_policy.network_mode != NetworkMode.PUBLIC))
        env = None
        try:
            env, _ = _create_trial_env(
                self.kind, env_dir=env_dir, env_name=env_name, session_id=sid, trial_dir=trial_dir,
                env_cfg=env_cfg, net_policy=net_policy, extra_compose=extra_compose, res_kw=res_kw, env_factory=self._env_factory,
            )
            if net_policy.network_mode == NetworkMode.ALLOWLIST and not no_web and hasattr(env, "capabilities") and not getattr(env.capabilities, "network_allowlist", True):
                logger.warning("Harbor backend %r lacks network_allowlist; falling back to PUBLIC (no_web=False)", self.kind)
                extra_compose = extra_hosts_compose(trial_dir, sandbox_kind=self.kind, egress_control=False)
                env, _ = _create_trial_env(
                    self.kind, env_dir=env_dir, env_name=env_name, session_id=sid, trial_dir=trial_dir,
                    env_cfg=env_cfg, net_policy=NetworkPolicy(network_mode=NetworkMode.PUBLIC),
                    extra_compose=extra_compose, res_kw=res_kw, env_factory=self._env_factory,
                )
            await env.start(force_build=False)
            await _upload_swarmory_runtime(env, self._get_staged_pkg(), task_workdir=task_workdir, agent_user=agent_user)
        except BaseException as exc:
            await _delete_environment(env, trial_dir)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise SandboxError(f"HarborSandbox({self.kind}) failed to start: {exc}") from exc
        return env, trial_dir, task_workdir, agent_user

    async def _ensure_shared_env(
        self, *, sb_cfg: dict[str, Any], harnesses: set[str], eff_net: Any, no_web: bool,
    ) -> tuple[Any, str | None, str | None]:
        async with self._shared_lock:
            if self._shared_env is not None:
                return self._shared_env, self._shared_task_workdir, self._shared_agent_user
            if self._attached_env is not None:
                await _upload_swarmory_runtime(
                    self._attached_env,
                    self._get_staged_pkg(),
                    task_workdir=self._shared_task_workdir,
                    agent_user=self._shared_agent_user,
                )
                self._shared_env = self._attached_env
                return self._shared_env, self._shared_task_workdir, self._shared_agent_user
            shared_sid = f"hb-{self.kind}-shared-{secrets.token_hex(6)}"
            shared_res = {k: sb_cfg[k] for k in ("cpu", "memory", "gpu") if k in sb_cfg}
            env, trial_dir, task_workdir, agent_user = await self._boot_env(
                sid=shared_sid, sb_cfg=sb_cfg, harnesses=harnesses, eff_net=eff_net, no_web=no_web, resources=shared_res,
            )
            self._shared_env = env
            self._shared_trial_dir = trial_dir
            self._shared_task_workdir = task_workdir
            self._shared_agent_user = agent_user
            return env, task_workdir, agent_user

    async def start(self, spec: dict[str, Any]) -> str:
        raw_net, raw_env = validate_net(spec.get("net", "none")), dict(spec.get("env") or {})
        check_agent_env(raw_env, extra_forbidden=spec.get("forbidden_env") or ())
        sb_cfg = {**self.sandbox_cfg, **dict(spec.get("sandbox") or {})}
        spec_harnesses = set(self.harnesses) | ({raw_env["SWARMORY_HARNESS"]} if raw_env.get("SWARMORY_HARNESS") else set())

        agent_env, eff_net = rewrite_agent_env_urls(raw_env, raw_net, sandbox_kind=self.kind)
        check_agent_env(agent_env, extra_forbidden=spec.get("forbidden_env") or ())
        agent_env.pop("SWARMORY_TOKEN_FILE", None)

        cmd_str, timeout_sec = shlex.join(list(spec.get("cmd") or ("python3", "-m", "swarmory.worker"))), int(spec.get("timeout") or 3600)
        log_path = Path(spec["log_path"]) if spec.get("log_path") else None
        if log_path is not None: log_path.parent.mkdir(parents=True, exist_ok=True)
        tags = {str(k): str(v) for k, v in (spec.get("tags") or {}).items()}
        sid = f"hb-{self.kind}-{secrets.token_hex(6)}"

        if self.container_mode == "shared-container":
            env, task_workdir, agent_user = await self._ensure_shared_env(
                sb_cfg=sb_cfg, harnesses=spec_harnesses, eff_net=eff_net, no_web=bool(spec.get("no_web")),
            )
            raw_agent = str(agent_env.get("SWARMORY_AGENT") or tags.get("agent") or sid)
            safe_agent = _SAFE_AGENT_DIR_RE.sub("_", raw_agent).strip(".") or sid
            agent_dir = f"{AGENT_WORKDIR}/agents/{safe_agent}"
            agent_home = f"{agent_dir}/home"
            pid_file = f"{agent_dir}/worker-{secrets.token_hex(4)}.pid"
            prep_kw: dict[str, Any] = {"timeout_sec": 15, **({"user": agent_user} if agent_user else {})}
            prep = await env.exec(f"mkdir -p {shlex.quote(agent_dir)} {shlex.quote(agent_home)}", **prep_kw)
            if prep.return_code != 0:
                raise SandboxError(f"HarborSandbox({self.kind}) failed to create shared-container dir {agent_dir}: {prep.stderr or prep.stdout or prep.return_code}")
            agent_env.update(HOME=agent_home, SWARMORY_DIR=agent_dir, PYTHONPATH=CODE_DIR)
            if sb_cfg.get("shared_workdir"):
                agent_env["SWARMORY_WORKDIR"] = task_workdir or "/app"
                exec_cwd = agent_env["SWARMORY_WORKDIR"]
            else:
                agent_env.pop("SWARMORY_WORKDIR", None)
                exec_cwd = agent_dir
            wrapped_cmd = f"printf '%s\\n' \"$$\" > {shlex.quote(pid_file)} && exec {cmd_str}"

            async def _run_shared_worker() -> int:
                try:
                    exec_kw: dict[str, Any] = {"cwd": exec_cwd, "env": agent_env, "timeout_sec": timeout_sec, **({"user": agent_user} if agent_user else {})}
                    res = await env.exec(wrapped_cmd, **exec_kw)
                    rc = int(res.return_code)
                    if log_path is not None and (combined := "".join(p for p in (res.stdout, res.stderr) if p)):
                        with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh: fh.write(combined)
                except Exception as exc:
                    logger.warning("HarborSandbox(%s) shared exec failed for %s: %s", self.kind, sid, exc)
                    if log_path is not None:
                        with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh: fh.write(f"\n[swarmory] container exec error: {exc}\n")
                    return 1
                return rc

            worker = asyncio.create_task(_run_shared_worker())

            async def finish_shared() -> None:
                with contextlib.suppress(asyncio.CancelledError):
                    await worker

            self._sessions[sid] = _Session(worker, asyncio.create_task(finish_shared()), tags, shared=True, pid_file=pid_file, agent_user=agent_user)
            return sid

        merged_res = {**{k: sb_cfg[k] for k in ("cpu", "memory", "gpu") if k in sb_cfg}, **(spec.get("resources") or {})}
        env, trial_dir, task_workdir, agent_user = await self._boot_env(
            sid=sid, sb_cfg=sb_cfg, harnesses=spec_harnesses, eff_net=eff_net, no_web=bool(spec.get("no_web")), resources=merged_res,
        )
        agent_env.update(HOME=f"{AGENT_WORKDIR}/home", SWARMORY_DIR=AGENT_WORKDIR, PYTHONPATH=CODE_DIR)
        if task_workdir:
            agent_env.setdefault("SWARMORY_WORKDIR", task_workdir)

        async def _run_worker() -> int:
            streamed = False
            async def _on_output(chunk: str, _stream: str) -> None:
                nonlocal streamed
                if log_path is not None and chunk:
                    streamed = True
                    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh: fh.write(chunk)
            try:
                exec_kw: dict[str, Any] = {"cwd": task_workdir or AGENT_WORKDIR, "env": agent_env, "timeout_sec": timeout_sec, **({"user": agent_user} if agent_user else {})}
                with env.scoped_output_callback(_on_output if log_path is not None else None):
                    res = await env.exec(cmd_str, **exec_kw)
                rc = int(res.return_code)
                if log_path is not None and not streamed and (combined := "".join(p for p in (res.stdout, res.stderr) if p)):
                    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh: fh.write(combined)
            except Exception as exc:
                logger.warning("HarborSandbox(%s) exec failed for %s: %s", self.kind, sid, exc)
                if log_path is not None:
                    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh: fh.write(f"\n[swarmory] container exec error: {exc}\n")
                return 1
            return rc

        worker = asyncio.create_task(_run_worker())

        async def finish() -> None:
            # Teardown belongs to the session. Even a worker cancelled before
            # its first instruction must release the allocated environment.
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
            finally:
                await _delete_environment(env, trial_dir)

        self._sessions[sid] = _Session(worker, asyncio.create_task(finish()), tags)
        return sid

    def poll_exit(self, sandbox_id: str) -> int | None:
        session = self._sessions.get(sandbox_id)
        if session and session.worker.done() and not session.worker.cancelled():
            return session.worker.result()
        return None

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        want = {str(k): str(v) for k, v in (tags or {}).items()}
        return [
            {"id": sid, "tags": dict(session.tags)}
            for sid, session in self._sessions.items()
            if not session.worker.done() and all(session.tags.get(k) == v for k, v in want.items())
        ]

    async def stop(self, sandbox_id: str) -> None:
        if session := self._sessions.get(sandbox_id):
            if session.shared and session.pid_file and self._shared_env is not None and not session.worker.done():
                pq = shlex.quote(session.pid_file)
                kill_cmd = (
                    f"if [ -f {pq} ]; then "
                    f"p=$(cat {pq} 2>/dev/null); "
                    f"if [ -n \"$p\" ]; then kill -TERM -- \"-$p\" \"$p\" 2>/dev/null || true; sleep 0.2; kill -KILL -- \"-$p\" \"$p\" 2>/dev/null || true; fi; "
                    f"rm -f {pq}; fi"
                )
                with contextlib.suppress(Exception):
                    await self._shared_env.exec(kill_cmd, timeout_sec=10, **({"user": session.agent_user} if session.agent_user else {}))
            session.worker.cancel()
            try:
                await asyncio.shield(session.cleanup)
            finally:
                if session.cleanup.done():
                    self._sessions.pop(sandbox_id, None)

    async def run_cmd(self, cwd: Path, cmd: list[str], timeout: float = 60.0, env: dict[str, str] | None = None) -> tuple[int | None, str]:
        from harbor.models.task.config import EnvironmentConfig
        extra_env = dict(env or {}); check_agent_env(extra_env)
        sid = f"hb-cmd-{secrets.token_hex(6)}"
        trial_dir = self.work_root / sid
        env_dir, env_cfg, workdir, _ = _load_env_source(self.task_dir)
        if env_dir is not None:
            env_name, workdir = f"swarmory-cmd-{hashlib.sha256(str(env_dir).encode()).hexdigest()[:12]}", workdir or "/app"
        else:
            env_dir = trial_dir / "env"; env_dir.mkdir(parents=True, exist_ok=True)
            base_img = str(self.sandbox_cfg.get("image") or DEFAULT_BASE_IMAGE)
            env_cfg, env_name, workdir = EnvironmentConfig(docker_image=base_img, workdir=None), f"swarmory-cmd-{hashlib.sha256(base_img.encode()).hexdigest()[:12]}", "/work"
        env_inst, _ = _create_trial_env(self.kind, env_dir=env_dir, env_name=env_name, session_id=sid, trial_dir=trial_dir, env_cfg=env_cfg, net_policy=network_policy_for("none"), env_factory=self._env_factory)
        try:
            await env_inst.start(force_build=False)
            await env_inst.exec(f"mkdir -p {shlex.quote(workdir)}", user="root", timeout_sec=15)
            await env_inst.upload_dir(Path(cwd), workdir)
            res = await env_inst.exec(shlex.join(list(cmd)), cwd=workdir, env=extra_env or None, timeout_sec=max(1, int(timeout)))
            return int(res.return_code), "\n".join(p for p in (res.stdout, res.stderr) if p)
        except asyncio.TimeoutError: return None, "timed out"
        except Exception as exc: return None, str(exc)
        finally:
            await _delete_environment(env_inst, trial_dir)


async def snapshot_env_workdir(env_inst: Any, workdir: str, dest_dir: Path) -> dict[str, Any]:
    """Snapshot an already-running container's `workdir` into a host git bundle or extracted seed tree."""
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    await env_inst.exec(f"mkdir -p -- {shlex.quote(workdir)}", user="root", timeout_sec=15)
    if "YES" in ((await env_inst.exec(f"test -d {shlex.quote(workdir)}/.git && command -v git >/dev/null 2>&1 && echo YES || echo NO", timeout_sec=15)).stdout or ""):
        if (await env_inst.exec(f"git -C {shlex.quote(workdir)} bundle create /tmp/sw-seed.bundle HEAD", timeout_sec=120)).return_code == 0:
            bundle_host = dest / "container-seed.bundle"
            await env_inst.download_file("/tmp/sw-seed.bundle", bundle_host)
            return {"seed_path": None, "bundle_path": bundle_host, "workdir": workdir}
    py_pack = (
        f"import os,tarfile; root={workdir!r}; excl={set(_SEED_EXCLUDES)!r}; cap={_SEED_MAX_FILE_BYTES}\n"
        "with tarfile.open('/tmp/sw-seed.tar','w') as tf:\n"
        " for c,ds,fs in os.walk(root,followlinks=False):\n"
        "  ds[:]=[d for d in ds if d not in excl]\n"
        "  for f in fs:\n"
        "   fp=os.path.join(c,f)\n"
        "   try:\n"
        "    if os.path.islink(fp) or os.path.getsize(fp)<=cap: tf.add(fp,arcname=os.path.relpath(fp,root),recursive=False)\n"
        "   except OSError: pass\n"
    )
    pack_res = await env_inst.exec(f"python3 -c {shlex.quote(py_pack)}", timeout_sec=120)
    if pack_res.return_code != 0:
        pack_res = await env_inst.exec(f"tar -cf /tmp/sw-seed.tar {' '.join(f'--exclude={shlex.quote(x)}' for x in _SEED_EXCLUDES)} -C {shlex.quote(workdir)} .", timeout_sec=120)
    if pack_res.return_code != 0:
        raise SandboxError(f"failed to snapshot container workdir {workdir!r}: {pack_res.stderr or pack_res.stdout}")
    tar_host, seed_tree = dest / "container-seed.tar", dest / "seed_tree"
    seed_tree.mkdir(parents=True, exist_ok=True)
    await env_inst.download_file("/tmp/sw-seed.tar", tar_host)
    with tarfile.open(tar_host, "r") as tf:
        tf.extractall(seed_tree, filter="data")
    return {"seed_path": seed_tree, "bundle_path": None, "workdir": workdir}


async def bootstrap_task_seed(task_dir: Path, dest_dir: Path, *, sandbox_kind: str = "docker", env_factory: Any = None) -> dict[str, Any]:
    """Resolve starter files and container workdir for a task or environment/ folder before agent waves launch."""
    tdir = Path(task_dir).resolve()
    env_dir, env_cfg, workdir, _ = _load_env_source(tdir)
    if env_dir is None:
        raise SandboxError(f"no Harbor environment found in {tdir}")
    if workdir is None and (env_dir / "Dockerfile").is_file():
        _, workdir = _dockerfile_last_user_workdir((env_dir / "Dockerfile").read_text(encoding="utf-8", errors="replace"))
    if (host_ws := env_dir / "workspace").is_dir():
        return {"seed_path": host_ws, "bundle_path": None, "workdir": workdir or "/app"}

    dest = Path(dest_dir).resolve()
    trial_dir = dest / f"bootstrap-{secrets.token_hex(4)}"
    env_inst, _ = _create_trial_env(
        "docker" if sandbox_kind == "local" else sandbox_kind, env_dir=env_dir,
        env_name=f"swarmory-boot-{hashlib.sha256(str(tdir).encode()).hexdigest()[:12]}", session_id=f"boot-{secrets.token_hex(6)}",
        trial_dir=trial_dir, env_cfg=env_cfg, net_policy=network_policy_for("none"), env_factory=env_factory,
    )
    try:
        await env_inst.start(force_build=False)
        workdir = await _resolve_container_workdir(env_inst, env_dir, workdir)
        return await snapshot_env_workdir(env_inst, workdir, dest)
    finally:
        await _delete_environment(env_inst, trial_dir)


def _exportable_design_dict(cfg: dict[str, Any], *, rewritten_exts: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert a normalized runtime config into a strict `load_design`-compatible dict for in-container launch."""
    out: dict[str, Any] = {
        "team": [
            {k: v for k, v in t.items() if k in ("name", "branch", "budget")}
            for t in (cfg.get("teams") or [{"name": "default"}])
        ],
        "agent": [
            {
                k: v for k, v in a.items()
                if k in (
                    "name", "team", "harness", "model", "provider", "role", "actions",
                    "budget", "args", "cmd", "resume", "setup", "private_prompt", "resources", "git_access", "mcp_servers",
                ) and v is not None
            }
            for a in (cfg.get("agents") or ())
        ],
        "extension": rewritten_exts,
    }
    for k in (
        "tick", "budget", "limits", "no_web", "record_deliveries", "rng_seed",
        "delivery", "stop_when_idle", "idle_grace_seconds", "prices",
    ):
        if k in cfg and cfg[k] is not None:
            out[k] = cfg[k]
    if "delivery" not in out and "midturn_inbox" in cfg:
        out["midturn_inbox"] = bool(cfg["midturn_inbox"])
    sb_out: dict[str, Any] = {}
    raw_sb = cfg.get("sandbox") or {}
    if raw_sb.get("shared_workdir"):
        sb_out["shared_workdir"] = True
    if raw_sb.get("env"):
        sb_out["env"] = dict(raw_sb["env"])
    if sb_out:
        out["sandbox"] = sb_out
    return out


def _collect_container_credentials(
    harnesses: Iterable[str],
    *,
    subscription: bool,
    upstream_proxy: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Collect only the credentials required by the selected harnesses for single-container execution."""
    from swarmory.proxy.credentials import OAUTH_HARNESSES, ROUTES, resolve_codex_auth

    src = os.environ if env is None else env
    out: dict[str, str] = {}
    if lim := (src.get("SWARMORY_MAX_OAUTH_AGENTS") or "").strip():
        out["SWARMORY_MAX_OAUTH_AGENTS"] = lim

    seen_providers: set[str] = set()
    uses_openai = False
    for hname in harnesses:
        if not hname or hname == "mock":
            continue
        h_provs = get_harness(hname).providers
        if not h_provs or "mock" in h_provs:
            continue
        prov = h_provs[0]
        if prov in seen_providers:
            continue
        seen_providers.add(prov)
        route = next((r for r in ROUTES if r.name == prov), None)
        if route is None:
            continue
        if route.name == "openai":
            uses_openai = True
            if upstream_proxy:
                continue
        if route.upstream_env and (u_url := (src.get(route.upstream_env) or "").strip()):
            out[route.upstream_env] = u_url
        if subscription and route.login_var and hname in OAUTH_HARNESSES:
            if route.login_var == "CODEX_AUTH_JSON":
                codex_json, _ = resolve_codex_auth(src, allow_default_home=(env is None), require_tokens=True)
                if codex_json:
                    out["CODEX_AUTH_JSON"] = codex_json
            elif val := (src.get(route.login_var) or "").strip():
                out[route.login_var] = val
        else:
            for k in route.env_keys:
                if val := (src.get(k) or "").strip():
                    out[k] = val
                    break
    if upstream_proxy and uses_openai and (ukey := (src.get("SWARMORY_UPSTREAM_PROXY_KEY") or "").strip()):
        out["SWARMORY_UPSTREAM_PROXY_KEY"] = ukey
    return out


_EXPORT_ALLOWLIST = ("events.sqlite", "events.sqlite-wal", "events.sqlite-shm", "config.json", "instruction.md", "traces", "llm_calls", "store.git", "ext", "task")


async def run_single_container_swarm(
    cfg: dict[str, Any],
    *,
    run_dir: Path,
    sandbox_kind: str = "modal",
    seed_path: Path | None = None,
    task_dir: Path | None = None,
    brief_text: str | None = None,
    ext_base_dir: Path | None = None,
    subscription: bool = False,
    upstream_proxy: str | None = None,
    record_llm: bool = True,
    seconds: int = 300,
    env_factory: Any = None,
) -> dict[str, Any]:
    """Run Coordinator + Proxy + all agent workers inside ONE Harbor/Modal container and export artifacts back."""
    from harbor.environments.base import NetworkMode, NetworkPolicy
    from swarmory.config import has_git
    from swarmory.run import RunOptions, _bundle_local_extensions, _copy_seed_tree
    from swarmory.verifier import has_harbor_verifier

    run_id = str(cfg.get("run_id") or run_dir.name)
    run_dir = Path(run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    sb_cfg = dict(cfg.get("sandbox") or {})
    harnesses = sorted({str(a.get("harness") or "") for a in (cfg.get("agents") or ()) if a.get("harness")})
    cred_env = _collect_container_credentials(harnesses, subscription=subscription, upstream_proxy=upstream_proxy)

    cache_root = Path(tempfile.gettempdir()) / "swarmory-harbor-cache"
    work_root = Path(tempfile.mkdtemp(prefix=f"sw-single-{sandbox_kind}-"))
    trial_dir = work_root / run_id
    env = None
    try:
        env_dir, env_name, env_cfg, task_workdir = await asyncio.to_thread(
            prepare_agent_env_dir, cache_root, task_dir=task_dir, sandbox_cfg=sb_cfg, harnesses=set(harnesses),
        )
        res_kw, gpu_types = resource_overrides({k: sb_cfg[k] for k in ("cpu", "memory", "gpu") if k in sb_cfg})
        if gpu_types:
            env_cfg = env_cfg.model_copy(update={"gpu_types": gpu_types})
        env, _ = _create_trial_env(
            sandbox_kind, env_dir=env_dir, env_name=env_name, session_id=f"sc-{run_id}",
            trial_dir=trial_dir, env_cfg=env_cfg,
            net_policy=NetworkPolicy(network_mode=NetworkMode.PUBLIC),
            res_kw=res_kw, env_factory=env_factory,
        )
        await env.start(force_build=False)
        remote_task = f"/tmp/swarmory-task/{run_id}"
        remote_out = "/tmp/swarmory-out"
        await env.exec(
            f"mkdir -p {shlex.quote(CODE_DIR)} {shlex.quote(remote_task)} {shlex.quote(remote_out)} && "
            f"chmod 1777 {shlex.quote(remote_task)} {shlex.quote(remote_out)}",
            user="root", timeout_sec=30,
        )
        with tempfile.TemporaryDirectory(prefix="sw-single-pkg-") as pkg_td:
            staged = await asyncio.to_thread(stage_swarmory_package, Path(pkg_td), include_server_deps=True)
            await env.upload_dir(staged, CODE_DIR)
        await env.exec(f"chmod -R a+rX {shlex.quote(CODE_DIR)}", user="root", timeout_sec=30)

        workdir = await _resolve_container_workdir(env, env_dir, task_workdir)
        git_on = has_git(cfg)
        shared_wd = bool(sb_cfg.get("shared_workdir"))
        with tempfile.TemporaryDirectory(prefix="sw-single-in-") as in_td:
            tdir = Path(in_td)
            tdir.chmod(0o755)
            rewritten = _bundle_local_extensions(tdir, list(cfg.get("extension") or ()), ext_base_dir, strict=True)
            has_verify_ext = any(isinstance(e, dict) and e.get("use") == "verify" for e in rewritten)
            if has_verify_ext and task_dir is not None and has_harbor_verifier(task_dir):
                vt_dst = tdir / "verify_task"
                vt_dst.mkdir(parents=True, exist_ok=True)
                shutil.copy2(task_dir / "task.toml", vt_dst / "task.toml")
                if (task_dir / "tests").is_dir():
                    shutil.copytree(task_dir / "tests", vt_dst / "tests")
                rewritten = [
                    ({**e, "task_dir": f"{remote_task}/verify_task"} if isinstance(e, dict) and e.get("use") == "verify" else e)
                    for e in rewritten
                ]
            if shared_wd and task_dir is not None:
                launch_path: str | None = workdir
            elif seed_path is not None and Path(seed_path).is_dir() and (git_on or shared_wd):
                await asyncio.to_thread(_copy_seed_tree, Path(seed_path), tdir / "seed")
                launch_path = f"{remote_task}/seed"
            elif task_dir is not None and git_on:
                launch_path = workdir
            else:
                launch_path = None
            design_dict = _exportable_design_dict(cfg, rewritten_exts=rewritten)
            (tdir / "design.json").write_text(json.dumps(design_dict, indent=2, allow_nan=False), encoding="utf-8")
            goal_path: str | None = None
            if brief_text is not None:
                (tdir / "instruction.md").write_text(brief_text.rstrip() + "\n", encoding="utf-8")
                goal_path = f"{remote_task}/instruction.md"
            opts = RunOptions(
                path=launch_path,
                config=f"{remote_task}/design.json",
                goal=goal_path,
                seconds=int(seconds),
                budget=(None if "usd" in (cfg.get("budget") or {}) else "none"),
                subscription=subscription,
                upstream_proxy=upstream_proxy,
                no_web=bool(cfg.get("no_web", False)),
                record_llm=bool(record_llm),
                stop_when_idle=bool(cfg.get("stop_when_idle", False)),
                out=remote_out,
            )
            (tdir / "launch.json").write_text(json.dumps(asdict(opts), allow_nan=False), encoding="utf-8")
            await env.upload_dir(tdir, remote_task)
            await env.exec(f"chmod -R a+rX {shlex.quote(remote_task)}", user="root", timeout_sec=30)

        log_remote = f"{remote_out}/{run_id}.log"
        cmd = (
            f"rc=0; python3 -m swarmory.run {shlex.quote(run_id)} < {shlex.quote(remote_task + '/launch.json')} "
            f"> {shlex.quote(log_remote)} 2>&1 || rc=$?; cat {shlex.quote(log_remote)}; exit \"$rc\""
        )
        timed_out = False
        exec_rc = 0
        combined_log = ""
        try:
            res = await env.exec(
                cmd,
                env={
                    **cred_env,
                    "PYTHONPATH": CODE_DIR,
                    "PYTHONUNBUFFERED": "1",
                    "SWARMORY_IN_CONTAINER": "1",
                },
                timeout_sec=int(seconds) + 180,
            )
            exec_rc = int(res.return_code)
            combined_log = "".join(p for p in (res.stdout, res.stderr) if p)
        except asyncio.TimeoutError:
            timed_out = True
            exec_rc = 124
            with contextlib.suppress(Exception):
                lr = await env.exec(f"cat {shlex.quote(log_remote)} 2>/dev/null || true", timeout_sec=30)
                combined_log = "".join(p for p in (lr.stdout, lr.stderr) if p)
        if combined_log:
            (run_dir / "container.log").write_text(combined_log, encoding="utf-8")

        remote_run = f"{remote_out}/{run_id}"
        remote_tar = f"/tmp/swarmory-export-{run_id}.tar.gz"
        allow_list_sh = " ".join(shlex.quote(name) for name in _EXPORT_ALLOWLIST)
        tar_cmd = (
            f"cd {shlex.quote(remote_run)} && items=''; "
            f"for p in {allow_list_sh}; do [ -e \"$p\" ] && items=\"$items $p\"; done; "
            f"[ -n \"$items\" ] && tar -czf {shlex.quote(remote_tar)} $items"
        )
        tar_res = await env.exec(tar_cmd, timeout_sec=120)
        exported_ok = False
        if tar_res.return_code == 0:
            with tempfile.TemporaryDirectory(prefix="sw-single-exp-") as exp_td:
                local_tar = Path(exp_td) / "out.tar.gz"
                await env.download_file(remote_tar, local_tar)
                with tarfile.open(local_tar, "r:*") as tf:
                    members = [
                        m for m in tf.getmembers()
                        if (rel := m.name.lstrip("./")) and rel != "."
                        and not Path(rel).is_absolute() and ".." not in Path(rel).parts
                    ]
                    tf.extractall(run_dir, members=members, filter="data")
            exported_ok = (run_dir / "events.sqlite").is_file() or bool(env_factory is not None)
        if not exported_ok and exec_rc == 0:
            exec_rc = 1
        return {
            "run_id": run_id,
            "exit_code": exec_rc,
            "timed_out": timed_out,
            "exported": exported_ok,
            "containers": 1,
            "sandbox_kind": sandbox_kind,
        }
    finally:
        await _delete_environment(env, trial_dir)
        shutil.rmtree(work_root, ignore_errors=True)

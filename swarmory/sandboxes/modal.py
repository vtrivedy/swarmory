"""Modal sandbox: 1-App/2-Function disjoint ASGI stack, ephemeral agents, setpriv candidates, and run_modal_swarm()."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterable
import contextlib
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, TypeVar

from .base import SandboxError, check_agent_env, filter_sandbox_env, parse_resources, validate_net

logger = logging.getLogger(__name__)
_T = TypeVar("_T")
_R = TypeVar("_R")

DEFAULT_APP_NAME = "swarmory"
DEFAULT_VOLUME_NAME = "swarmory-data"
PROXY_SECRET_NAME = "swarmory-proxy-secrets"
SERVER_SECRET_NAME = "swarmory-server-secrets"
BACKUP_DIR = "/data"
WORK_DIR = "/tmp/swarmory-work"
AGENT_WORKDIR = "/var/lib/swarmory-agent"
CODE_DIR = "/opt/swarmory"
CACHE_DIR = "/tmp/cache"
MAX_SANDBOX_TIMEOUT = 24 * 3600 - 60

AGENT_SIZE = {"cpu": (0.25, 2.0), "memory": (1024, 4096)}
CANDIDATE_SIZE = {"cpu": (0.25, 1.0), "memory": (256, 512)}
SERVER_SIZE = {"cpu": (1.0, 2.0), "memory": (2048, 4096)}
PROXY_SIZE = {"cpu": (0.5, 2.0), "memory": (512, 1024)}

AGENT_CACHES = {
    "XDG_CACHE_HOME": CACHE_DIR, "PIP_CACHE_DIR": f"{CACHE_DIR}/pip",
    "UV_CACHE_DIR": f"{CACHE_DIR}/uv", "UV_TOOL_DIR": f"{CACHE_DIR}/uv-tools",
    "UV_TOOL_BIN_DIR": f"{CACHE_DIR}/bin", "UV_PYTHON_INSTALL_DIR": f"{CACHE_DIR}/uv-python",
    "npm_config_cache": f"{CACHE_DIR}/npm",
}

# Non-suffix proxy keys (*_API_KEY, *_OAUTH_TOKEN, SWARMORY_PROXY_* are matched by pattern in split_disjoint_env).
PROXY_EXACT_KEYS: frozenset[str] = frozenset({
    "HF_TOKEN", "CODEX_AUTH_JSON", "SWARMORY_PROXY_AUTH", "SWARMORY_UPSTREAM_PROXY_KEY",
    "SWARMORY_ANTHROPIC_URL", "SWARMORY_OPENAI_URL", "SWARMORY_GEMINI_URL", "SWARMORY_PRICING_URL",
})

SERVER_EXACT_KEYS: frozenset[str] = frozenset({
    "SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_PROXY_AUTH",
    "MODAL_ENVIRONMENT", "SWARMORY_MODAL_APP", "SWARMORY_AGENT_IMAGE", "SWARMORY_CANDIDATE_IMAGE",
})

PACKAGE_DIR = Path(__file__).resolve().parents[1]
AGENT_APT = ("git", "ca-certificates", "curl", "build-essential", "procps", "jq", "ripgrep", "less")
AGENT_INSTALL_CMDS = (
    "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
    "apt-get install -y nodejs",
    "npm install -g @anthropic-ai/claude-code@2.1.312",
    "npm install -g @openai/codex@0.166.0",
    "curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin",
)
_SANDBOX_LAYER_KEYS = ("apt", "pip", "run", "env")
_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)")
_SERVER_BASE_PIP = ("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27", "modal>=1.0")


def _modal(mod: Any = None) -> Any:
    if mod is not None:
        return mod
    import modal
    return modal


def split_disjoint_env(env: dict[str, str], *, extra_proxy_keys: Iterable[str] = ()) -> dict[str, dict[str, str]]:
    """Partition environment into disjoint `proxy` (LLM + service keys + proxy_auth) and `server` (master/Modal + proxy_auth)."""
    extra = {k.upper() for k in extra_proxy_keys}
    proxy_env: dict[str, str] = {}
    server_env: dict[str, str] = {}
    for k, v in env.items():
        ku = k.upper()
        if ku == "SWARMORY_PROXY_AUTH":
            proxy_env[k] = server_env[k] = v
        elif ku in SERVER_EXACT_KEYS or ku.startswith(("MODAL_TOKEN_", "MODAL_SECRET_")):
            server_env[k] = v
        elif ku in PROXY_EXACT_KEYS or ku in extra or ku.endswith(("_API_KEY", "_OAUTH_TOKEN")) or ku.startswith("SWARMORY_PROXY_"):
            proxy_env[k] = v
    return {"proxy": proxy_env, "server": server_env}


def _bake_swarmory(image: Any, package_dir: Path | None = None) -> Any:
    pkg = Path(package_dir) if package_dir else PACKAGE_DIR
    image = image.add_local_dir(str(pkg), f"{CODE_DIR}/swarmory", copy=True, ignore=["**/__pycache__"])
    kits = next((p for p in (pkg.parent / "kits", pkg / "kits") if p.is_dir()), None)
    if kits is not None:
        image = image.add_local_dir(str(kits), f"{CODE_DIR}/kits", copy=True)
    return image.run_commands(
        f"printf '#!/bin/sh\\nPYTHONPATH={CODE_DIR} exec python3 -m swarmory.cli \"$@\"\\n' "
        f"> /usr/local/bin/swarmory && chmod 755 /usr/local/bin/swarmory "
        f"&& mkdir -p {AGENT_WORKDIR} && chmod 1777 {AGENT_WORKDIR}"
    ).env({"PYTHONPATH": CODE_DIR})


def _sandbox_base_image(m: Any, sandbox: dict[str, Any] | None = None) -> Any:
    img = (sandbox or {}).get("image")
    if not img:
        return m.Image.debian_slim(python_version="3.12")
    if isinstance(img, str) and img.startswith("im-"):
        return m.Image.from_id(img)
    return m.Image.from_registry(str(img), add_python="3.12")


def _apply_sandbox_layers(image: Any, sandbox: dict[str, Any] | None = None) -> Any:
    sb = sandbox or {}
    if apt := sb.get("apt"):
        image = image.apt_install(*apt)
    if pip := sb.get("pip"):
        image = image.pip_install(*pip)
    if run := sb.get("run"):
        image = image.run_commands(*run)
    if env := sb.get("env"):
        image = image.env(dict(env))
    return image


def agent_image(package_dir: Path | None = None, modal_mod: Any = None, *, sandbox: dict[str, Any] | None = None) -> Any:
    m = _modal(modal_mod)
    sb = sandbox or {}
    img_spec = sb.get("image")
    base = _sandbox_base_image(m, sb)
    if not (isinstance(img_spec, str) and img_spec.startswith("im-")):
        base = base.apt_install(*AGENT_APT).run_commands(*AGENT_INSTALL_CMDS)
    return _bake_swarmory(_apply_sandbox_layers(base, sb), package_dir)


def candidate_image(modal_mod: Any = None, *, sandbox: dict[str, Any] | None = None) -> Any:
    m = _modal(modal_mod)
    return _apply_sandbox_layers(_sandbox_base_image(m, sandbox), sandbox)


def _resolve_sandbox_image(
    m: Any,
    *,
    explicit: Any = None,
    env_img: str = "",
    sandbox: dict[str, Any] | None = None,
    for_candidate: bool = False,
) -> Any:
    """Single Modal image resolver: prebuilt `im-*` without layers stays fast; registry images still get CLIs + swarmory."""
    if explicit is not None and not isinstance(explicit, str):
        return explicit
    sb = dict(sandbox or {})
    img_spec = explicit if isinstance(explicit, str) else (env_img.strip() if env_img and not sb.get("image") else None)
    has_layers = any(sb.get(k) for k in _SANDBOX_LAYER_KEYS)
    if isinstance(img_spec, str) and img_spec.startswith("im-") and not has_layers:
        return m.Image.from_id(img_spec)
    eff_sb = {**sb, "image": img_spec} if img_spec else (sb or None)
    return candidate_image(modal_mod=m, sandbox=eff_sb) if for_candidate else agent_image(modal_mod=m, sandbox=eff_sb)


def _pkg_norm(spec: str) -> str:
    m = _PKG_NAME_RE.match(spec)
    return re.sub(r"[-_.]+", "-", m.group(1).lower()) if m else ""


def server_image(
    package_dir: Path | None = None,
    modal_mod: Any = None,
    *,
    sandbox: dict[str, Any] | None = None,
    include_harbor: bool = False,
) -> Any:
    m = _modal(modal_mod)
    extra_pip = [str(p) for p in ((sandbox or {}).get("pip") or ()) if str(p).strip()]
    extra_names = {_pkg_norm(p) for p in extra_pip}
    base_specs = _SERVER_BASE_PIP
    if include_harbor:
        from swarmory.extensions.jobs import HARBOR_VERSION
        base_specs = (*_SERVER_BASE_PIP, HARBOR_VERSION)
    base_pip = [spec for spec in base_specs if _pkg_norm(spec) not in extra_names]
    base = (
        m.Image.debian_slim(python_version="3.12")
        .apt_install("git", "ca-certificates", "procps")
        .pip_install(*base_pip, *extra_pip)
    )
    return _bake_swarmory(base, package_dir)


def proxy_image(package_dir: Path | None = None, modal_mod: Any = None) -> Any:
    m = _modal(modal_mod)
    base = (
        m.Image.debian_slim(python_version="3.12")
        .apt_install("ca-certificates")
        .pip_install("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27")
    )
    return _bake_swarmory(base, package_dir)


def proxy_asgi_app() -> Any:
    """Module-level Modal `@app.asgi_app` entrypoint for the Volume-free LLM proxy."""
    from swarmory.proxy.server import ProxyServer, create_app as create_proxy_asgi

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    proxy = ProxyServer(
        runs={run_id: (os.environ["SWARMORY_SERVER_URL"], os.environ["SWARMORY_PROXY_AUTH"])},
        default_run=run_id,
        subscription=os.environ.get("SWARMORY_SUBSCRIPTION", "0") in ("1", "true", "True"),
        upstream_proxy=os.environ.get("SWARMORY_UPSTREAM_PROXY") or None,
    )
    return create_proxy_asgi(proxy)


def server_asgi_app() -> Any:
    """Module-level Modal `@app.asgi_app` entrypoint for the max_containers=1 server."""
    from swarmory.config import load_design, load_mission
    from swarmory.core import Runtime
    from swarmory.registry import load_extensions
    from swarmory.server import create_app

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    work_run = Path(os.environ.get("SWARMORY_WORK_DIR", WORK_DIR)) / "runs" / run_id
    backup_run = Path(os.environ.get("SWARMORY_BACKUP_DIR", BACKUP_DIR)) / "runs" / run_id
    work_run.mkdir(parents=True, exist_ok=True)

    vol_obj = None
    if vol_name := os.environ.get("SWARMORY_VOLUME_NAME", "").strip():
        try:
            import modal as _m

            vol_obj = _m.Volume.from_name(vol_name, create_if_missing=False)
            vol_obj.reload()
        except Exception as exc:
            logger.warning("Modal Volume reload failed for %s: %s", vol_name, exc)

    for rel, is_dir in (("events.sqlite", False), ("BRIEF.md", False), ("store.git", True), ("traces", True), ("ext", True)):
        src, dst = backup_run / rel, work_run / rel
        if not dst.exists():
            if is_dir and src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif not is_dir and src.is_file():
                shutil.copy2(src, dst)

    kits_dir = next((p for p in (Path(CODE_DIR) / "kits", Path(CODE_DIR) / "swarmory" / "kits") if p.is_dir()), None)
    config: dict[str, Any] = {"run_id": run_id}
    base_dir: Path | None = None
    for cand_dir in (work_run, backup_run):
        if (cand_dir / "config.json").is_file():
            config = json.loads((cand_dir / "config.json").read_text(encoding="utf-8"))
            config.setdefault("run_id", run_id)
            base_dir = cand_dir
            break
        if (cand_dir / "design.toml").is_file():
            config = load_design(cand_dir / "design.toml", kits_dir=kits_dir)
            config["run_id"] = run_id
            base_dir = cand_dir
            break

    if (backup_run / "seed").is_dir():
        config["seed_path"] = str(backup_run / "seed")
    if (backup_run / "mission").is_dir():
        config["mission_dir"] = str(backup_run / "mission")
        if not config.get("mission") and (backup_run / "mission" / "mission.toml").is_file():
            config["mission"] = load_mission(backup_run / "mission")
    if modal_app := os.environ.get("SWARMORY_MODAL_APP"):
        config["modal_app"] = modal_app
    if proxy_url := os.environ.get("SWARMORY_PROXY_URL"):
        config["proxy_url"] = proxy_url
    config.setdefault("sandbox_kind", "modal")

    exts, _ = load_extensions(config.get("extension") or [], base_dir=base_dir)
    rt = Runtime(
        work_run,
        config,
        {
            "secret": os.environ["SWARMORY_SECRET"],
            "op": os.environ["SWARMORY_OP_TOKEN"],
            "view": os.environ["SWARMORY_VIEW_TOKEN"],
            "proxy": os.environ["SWARMORY_PROXY_AUTH"],
        },
        extensions=exts,
    )
    app_inst = create_app(rt, backup_dir=backup_run, backup_interval=30.0)
    if vol_obj is not None:
        orig_backup = app_inst.state.server_runtime.backup_now

        def _backup_and_commit() -> Path | None:
            res = orig_backup()
            try:
                vol_obj.commit()
            except Exception as exc:
                logger.warning("Modal Volume commit failed: %s", exc)
            return res

        app_inst.state.server_runtime.backup_now = _backup_and_commit
    return app_inst


def create_modal_app(
    *,
    app_name: str = DEFAULT_APP_NAME,
    volume_name: str = DEFAULT_VOLUME_NAME,
    proxy_secret: Any = PROXY_SECRET_NAME,
    server_secret: Any = SERVER_SECRET_NAME,
    subscription: bool = False,
    proxy_max_inputs: int = 100,
    package_dir: Path | None = None,
    sandbox: dict[str, Any] | None = None,
    include_harbor: bool = False,
    modal_mod: Any = None,
) -> dict[str, Any]:
    """Build 1 Modal App registering the 2 disjoint @app.asgi_app functions (`proxy` and `server`)."""
    m = _modal(modal_mod)
    app = m.App(app_name)
    vol = m.Volume.from_name(volume_name, create_if_missing=True, version=2)
    p_secret = m.Secret.from_name(proxy_secret) if isinstance(proxy_secret, str) else proxy_secret
    s_secret = m.Secret.from_name(server_secret) if isinstance(server_secret, str) else server_secret

    def _register(fn: Callable[[], Any], max_inputs: int, **kw: Any) -> Any:
        wrapped = m.asgi_app()(fn)
        if hasattr(m, "concurrent"):
            wrapped = m.concurrent(max_inputs=max_inputs)(wrapped)
        return app.function(**kw)(wrapped)

    proxy_kw: dict[str, Any] = {
        "image": proxy_image(package_dir=package_dir, modal_mod=m),
        "secrets": [p_secret],
        "volumes": {},  # Strictly Volume-FREE!
        "name": "proxy",
        "timeout": 900,
        **({"max_containers": 1, "min_containers": 1} if subscription else {}),
        **PROXY_SIZE,
    }
    server_kw: dict[str, Any] = {
        "image": server_image(package_dir=package_dir, modal_mod=m, sandbox=sandbox, include_harbor=include_harbor),
        "secrets": [s_secret],
        "volumes": {BACKUP_DIR: vol},
        "max_containers": 1,
        "min_containers": 1,
        "timeout": 900,
        "name": "server",
        **SERVER_SIZE,
    }
    return {
        "app": app,
        "volume": vol,
        "proxy": _register(proxy_asgi_app, proxy_max_inputs, **proxy_kw),
        "server": _register(server_asgi_app, 1000, **server_kw),
    }


class _ModalStdin:
    def __init__(self, writer: Any) -> None:
        self._w, self._closed = writer, False

    def write(self, data: bytes) -> None:
        self._w.write(data)

    def flush(self) -> None:
        self._w.drain()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._w.write_eof()
            self._w.drain()


class _ModalStream(io.RawIOBase):
    def __init__(self, reader: Any) -> None:
        self._it, self._rem = iter(reader), b""

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        while not self._rem:
            try:
                chunk = next(self._it)
            except StopIteration:
                return 0
            self._rem = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
        n = min(len(b), len(self._rem))
        b[:n], self._rem = self._rem[:n], self._rem[n:]
        return n


def _modal_stdout(reader: Any) -> io.BufferedReader:
    return io.BufferedReader(_ModalStream(reader))


def _ro_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mode = (ti.mode & ~0o222) | (0o555 if ti.isdir() else 0o444)
    return ti


def _pack_candidate_tar(cwd: str | Path, ro_mounts: list[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        def _add_dir(src: Path, arc_prefix: str) -> None:
            for p in sorted(src.rglob("*")):
                tf.add(p, arcname=f"{arc_prefix}/{p.relative_to(src)}", recursive=False, filter=_ro_tarinfo)

        _add_dir(Path(cwd), "work")
        for host_p, cont_p in ro_mounts:
            hp, arc = Path(host_p), cont_p.lstrip("/")
            if hp.is_dir():
                _add_dir(hp, arc)
            elif hp.is_file():
                tf.add(hp, arcname=arc, recursive=False, filter=_ro_tarinfo)
    return buf.getvalue()


async def _bounded_gather(items: Iterable[_T], fn: Callable[[_T], Awaitable[_R]], limit: int) -> list[_R]:
    sem = asyncio.Semaphore(max(1, int(limit)))

    async def _one(item: _T) -> _R:
        async with sem:
            return await fn(item)

    return list(await asyncio.gather(*(_one(item) for item in items)))


class ModalSandbox:
    """Isolated Modal Sandbox: ephemeral agents (zero Volume/Secrets) + setpriv 65534 candidates."""

    kind = "modal"

    def __init__(
        self,
        app_name: str | None = None,
        *,
        image: Any = None,
        candidate_image: Any = None,
        sandbox: dict[str, Any] | None = None,
        max_concurrency: int = 16,
        modal_mod: Any = None,
    ) -> None:
        self.app_name = app_name or os.environ.get("SWARMORY_MODAL_APP") or DEFAULT_APP_NAME
        self._image = image
        self._candidate_image = candidate_image
        self._sandbox = dict(sandbox) if sandbox else {}
        self.max_concurrency = max(1, int(max_concurrency))
        self._mod = modal_mod
        self._app_obj: Any = None
        self._handles: dict[str, Any] = {}

    def _app(self) -> Any:
        if self._app_obj is None:
            self._app_obj = _modal(self._mod).App.lookup(self.app_name, create_if_missing=True)
        return self._app_obj

    def _resolve_image(self, img: Any, env_var: str = "", *, for_candidate: bool = False, sandbox: dict[str, Any] | None = None) -> Any:
        sb_cfg = sandbox if sandbox is not None else self._sandbox
        return _resolve_sandbox_image(
            _modal(self._mod),
            explicit=img,
            env_img=os.environ.get(env_var, "") if env_var else "",
            sandbox=sb_cfg,
            for_candidate=for_candidate,
        )

    def poll_exit(self, sandbox_id: str) -> int | None:
        """Return integer exit code if the Modal sandbox has exited, or None if still running."""
        sb = self._handles.get(sandbox_id)
        if sb is None:
            with contextlib.suppress(Exception):
                sb = _modal(self._mod).Sandbox.from_id(sandbox_id)
        if sb is None:
            return None
        rc = sb.poll()
        if rc is None:
            rc = getattr(sb, "returncode", None)
        return int(rc) if rc is not None else None

    def _list_live_sync(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        m = _modal(self._mod)
        str_tags = {str(k): str(v) for k, v in (tags or {}).items()}
        kw = {"tags": str_tags} if str_tags else {}
        out: list[dict[str, Any]] = []
        for sb in m.Sandbox.list(app_id=self._app().app_id, **kw):
            if sb.poll() is None:
                sb_tags = dict(sb.get_tags() or {})
                if all(sb_tags.get(k) == v for k, v in str_tags.items()):
                    self._handles[sb.object_id] = sb
                    out.append({"id": sb.object_id, "tags": sb_tags})
        return out

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_live_sync, tags)

    def _start_sync(self, spec: dict[str, Any]) -> str:
        if spec.get("secrets") or spec.get("grants"):
            raise ValueError("agent sandbox forbids Modal Secrets")
        if spec.get("volumes"):
            raise ValueError("agent sandbox forbids shared Modal Volume mounts (must use ephemeral storage)")
        net = validate_net(spec.get("net"))
        env = dict(spec.get("env") or {})
        extra_forbidden = spec.get("forbidden_env") or ()
        check_agent_env(env, extra_forbidden=extra_forbidden)
        res = parse_resources(spec.get("resources"))

        tags = {str(k): str(v) for k, v in (spec.get("tags") or {}).items()}
        req_gen = int(tags["gen"]) if tags.get("gen", "").isdigit() else 0
        match_tags = {k: tags[k] for k in ("run", "role", "agent") if k in tags}
        if match_tags:
            for existing in self._list_live_sync(match_tags):
                eg = existing["tags"].get("gen", "")
                if not req_gen or (eg.isdigit() and int(eg) >= req_gen):
                    return existing["id"]

        m = _modal(self._mod)
        sb_cfg = {**self._sandbox, **(spec.get("sandbox") or {})}
        safe_sb_env = filter_sandbox_env(sb_cfg.get("env"), extra_forbidden=extra_forbidden)
        sb_res = parse_resources({k: sb_cfg[k] for k in ("cpu", "memory", "gpu") if k in sb_cfg})
        merged_res = {**sb_res, **res}
        cmd = list(spec.get("cmd") or ("python3", "-m", "swarmory.worker"))
        agent_env = {**AGENT_CACHES, **safe_sb_env, "SWARMORY_DIR": AGENT_WORKDIR, "HOME": f"{AGENT_WORKDIR}/home", "PYTHONPATH": CODE_DIR, **env}
        size = {**AGENT_SIZE, **{k: merged_res[k] for k in ("cpu", "memory") if k in merged_res}}
        kw: dict[str, Any] = {
            "app": self._app(),
            "image": self._resolve_image(spec.get("image", self._image), "SWARMORY_AGENT_IMAGE", sandbox=sb_cfg),
            "env": agent_env, "secrets": [], "tags": tags,
            "timeout": min(MAX_SANDBOX_TIMEOUT, max(60, int(spec.get("timeout", 3600)))),
            **size,
        }
        if merged_res.get("gpu") is not None:
            kw["gpu"] = merged_res["gpu"]
        if net == "none":
            kw["block_network"] = True
        else:
            kw["outbound_domain_allowlist"] = list(net)
        try:
            sb = m.Sandbox.create(*cmd, **kw)
        except Exception as exc:
            raise SandboxError(str(exc)) from exc
        self._handles[sb.object_id] = sb
        return str(sb.object_id)

    async def start(self, spec: dict[str, Any]) -> str:
        return await asyncio.to_thread(self._start_sync, spec)

    def _stop_sync(self, sandbox_id: str) -> None:
        sb = self._handles.pop(sandbox_id, None) or _modal(self._mod).Sandbox.from_id(sandbox_id)
        sb.terminate(wait=True)

    async def stop(self, sandbox_id: str) -> None:
        await asyncio.to_thread(self._stop_sync, sandbox_id)

    async def start_many(self, specs: list[dict[str, Any]], *, concurrency: int | None = None) -> list[str]:
        return await _bounded_gather(specs, self.start, concurrency or self.max_concurrency)

    async def stop_many(self, sandbox_ids: list[str], *, concurrency: int | None = None) -> None:
        async def _safe_stop(sid: str) -> None:
            with contextlib.suppress(Exception):
                await self.stop(sid)

        await _bounded_gather(sandbox_ids, _safe_stop, concurrency or self.max_concurrency)

    async def stop_all_for_run(self, run_id: str, *, concurrency: int | None = None) -> int:
        ids = [item["id"] for item in await self.list_live({"run": run_id})]
        if ids:
            await self.stop_many(ids, concurrency=concurrency)
        return len(ids)

    def run(
        self,
        spec: dict[str, Any],
        io_handler: Callable[[Any, Any], Any],
        timeout: float,
        max_bytes: int = 65536,
    ) -> tuple[int | None, Any]:
        if spec.get("secrets") or spec.get("grants"):
            raise ValueError("candidate sandbox forbids Modal Secrets")
        if validate_net(spec.get("net", "none")) != "none":
            raise ValueError("candidate run requires net='none'")
        extra_env = dict(spec.get("env") or {})
        check_agent_env(extra_env)

        m = _modal(self._mod)
        eff_timeout = max(float(timeout), 30.0)
        sb_timeout = max(60, int(eff_timeout) + 60)
        try:
            sb = m.Sandbox.create(
                "sleep", str(sb_timeout), app=self._app(),
                image=self._resolve_image(spec.get("image", self._candidate_image), "SWARMORY_CANDIDATE_IMAGE", for_candidate=True),
                env={"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"},
                secrets=[], block_network=True, timeout=sb_timeout, **CANDIDATE_SIZE,
            )
        except Exception as exc:
            raise SandboxError(str(exc)) from exc

        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            with contextlib.suppress(Exception):
                sb.terminate(wait=False)

        timer: threading.Timer | None = None
        try:
            payload = _pack_candidate_tar(spec["cwd"], list(spec.get("ro_mounts") or ()))
            stage = sb.exec("sh", "-c", "mkdir -p /work /judge && tar -x -C / && chmod -R a-w /work /judge", text=False, timeout=30)
            stage.stdin.write(payload)
            stage.stdin.write_eof()
            stage.stdin.drain()
            if stage.wait() != 0:
                raise SandboxError("failed to stage candidate tree into modal sandbox")

            timer = threading.Timer(eff_timeout, _kill)
            timer.start()
            run_env = {"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", **extra_env}
            unpriv_cmd = ("setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--no-new-privs", "--", *spec["cmd"])
            proc = sb.exec(*unpriv_cmd, workdir="/work", env=run_env, text=False, timeout=int(eff_timeout))
            stdin, stdout = _ModalStdin(proc.stdin), _modal_stdout(proc.stdout)
            result = io_handler(stdin, stdout)
            with contextlib.suppress(Exception):
                stdin.close()
            code = proc.wait()
            if spec.get("merge_stderr") and getattr(proc, "stderr", None) is not None:
                with contextlib.suppress(Exception):
                    if err_bytes := _modal_stdout(proc.stderr).read(max_bytes):
                        if isinstance(result, str):
                            result = (result + "\n" + err_bytes.decode("utf-8", errors="replace")).strip()
                        elif isinstance(result, (bytes, bytearray)):
                            result = bytes(result) + err_bytes
                        elif result is None:
                            result = err_bytes.decode("utf-8", errors="replace")
            return (None if timed_out.is_set() else code), result
        except SandboxError:
            raise
        except Exception as exc:
            logger.warning("ModalSandbox.run failed: %s", exc)
            _kill()
            return None, None
        finally:
            if timer is not None:
                timer.cancel()
            with contextlib.suppress(Exception):
                sb.terminate(wait=True)

    async def run_candidate(
        self,
        spec: dict[str, Any],
        io_handler: Callable[[Any, Any], Any],
        timeout: float,
        max_bytes: int = 65536,
    ) -> tuple[int | None, Any]:
        return await asyncio.to_thread(self.run, spec, io_handler, timeout, max_bytes)


def export_run(run_id: str, out_dir: Path, *, volume_name: str = DEFAULT_VOLUME_NAME, modal_mod: Any = None) -> dict[str, Any]:
    """Pull a Modal Volume backup folder (`runs/<run_id>`) safely to a local directory."""
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")
    vol = _modal(modal_mod).Volume.from_name(volume_name, create_if_missing=False)
    prefix = f"runs/{run_id}"
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    files, total_bytes = 0, 0
    for ent in list(vol.listdir(prefix, recursive=True)):
        epath = str(getattr(ent, "path", ent)).lstrip("/")
        etype = getattr(ent, "type", None)
        is_file = etype is None or etype == 1 or getattr(etype, "name", "") == "FILE" or str(etype).endswith("FILE")
        if not is_file or epath.endswith("/") or not epath.startswith(prefix + "/"):
            continue
        rel = epath[len(prefix) + 1 :]
        rel_p = Path(rel)
        if not rel or rel_p.is_absolute() or ".." in rel_p.parts:
            raise ValueError(f"unsafe volume entry path: {epath!r}")
        if rel_p.parts[0] == "seed":
            continue
        dest = (out / rel_p).resolve()
        if out not in dest.parents and dest != out:
            raise ValueError(f"volume entry escapes out_dir: {epath!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = b"".join(vol.read_file(epath))
        dest.write_bytes(data)
        files += 1
        total_bytes += len(data)
    return {"run_id": run_id, "out": str(out), "files": files, "bytes": total_bytes}


def _upload_volume_inputs(
    vol: Any,
    run_id: str,
    cfg: dict[str, Any],
    seed_path: Path | None,
    mission_dir: Path | None,
    brief_text: str | None,
    ext_base_dir: Path | None = None,
) -> None:
    prefix = f"runs/{run_id}"
    ext_uploads: list[tuple[Path, str]] = []
    rewritten_exts: list[dict[str, Any]] = []
    for idx, entry in enumerate(cfg.get("extension") or ()):
        if isinstance(entry, dict) and ":" in str(entry.get("use", "")):
            raw_path, cls_name = str(entry["use"]).rsplit(":", 1)
            src = Path(raw_path).expanduser()
            src = (ext_base_dir / src).resolve() if (not src.is_absolute() and ext_base_dir is not None) else src.resolve()
            if not src.is_file():
                raise FileNotFoundError(f"external extension file not found: {src}")
            rel_dst = f"ext/{idx}_{src.name}"
            ext_uploads.append((src, rel_dst))
            rewritten_exts.append({**entry, "use": f"./{rel_dst}:{cls_name}"})
        else:
            rewritten_exts.append(entry)
    upload_cfg = {**cfg, "extension": rewritten_exts} if ext_uploads else cfg

    def _put_tree(batch: Any, root: Path, dst_sub: str, *, skip_top: str | None = None) -> None:
        for p in sorted(root.rglob("*")):
            if p.is_file() and ".git" not in p.parts:
                rel = p.relative_to(root)
                if skip_top and rel.parts and rel.parts[0] == skip_top:
                    continue
                batch.put_file(str(p), f"{prefix}/{dst_sub}/{rel.as_posix()}")

    with tempfile.TemporaryDirectory(prefix="sw-vol-up-") as td:
        tmp = Path(td)
        cfg_file = tmp / "config.json"
        cfg_file.write_text(json.dumps(upload_cfg, indent=2), encoding="utf-8")
        brief_file = None
        if brief_text is not None:
            brief_file = tmp / "BRIEF.md"
            brief_file.write_text(brief_text, encoding="utf-8")
        with vol.batch_upload(force=True) as batch:
            batch.put_file(str(cfg_file), f"{prefix}/config.json")
            if brief_file is not None:
                batch.put_file(str(brief_file), f"{prefix}/BRIEF.md")
            for src, rel_dst in ext_uploads:
                batch.put_file(str(src), f"{prefix}/{rel_dst}")
            has_seed = bool(seed_path and Path(seed_path).is_dir())
            if has_seed:
                _put_tree(batch, Path(seed_path), "seed")
            if mission_dir and Path(mission_dir).is_dir():
                _put_tree(batch, Path(mission_dir), "mission", skip_top="seed" if has_seed else None)


async def _wait_healthz(client: Any, url: str, label: str, timeout: float = 120.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        try:
            r = await client.get(f"{url}/healthz", timeout=15.0)
            if r.status_code == 200:
                return r.json()
            last_err = f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as exc:
            last_err = str(exc)
        await asyncio.sleep(2.0)
    raise RuntimeError(f"{label} failed /healthz within {timeout}s: {last_err}")


async def _supervise_modal_agents(
    client: Any,
    modal_sb: ModalSandbox,
    run_cfg: dict[str, Any],
    *,
    run_id: str,
    server_url: str,
    proxy_url: str,
    secret_bytes: bytes,
    view_hdr: dict[str, str],
    seconds: float,
    poll_interval: float,
    on_status: Callable[[dict[str, Any]], None] | None,
) -> str:
    """Launch initial Modal agents, reconcile live ops/resizes/exits, and return stop reason."""
    from swarmory.core.auth import make_token
    from swarmory.launcher import build_modal_agent_spec, reconcile_exits

    wall_deadline = time.time() + float(seconds)
    deadline = time.monotonic() + float(seconds)
    agent_map: dict[str, dict[str, Any]] = {a["name"]: dict(a) for a in (run_cfg.get("agents") or ())}
    agent_gens: dict[str, int] = {n: 1 for n in agent_map}
    compute_res: dict[str, dict[str, Any]] = {}
    sb_ids: dict[str, str] = {}
    restarts: dict[str, int] = {}
    exited_clean: set[str] = set()
    seen_op_seq = 0
    max_restarts = 5

    def _spec(agent: dict[str, Any], gen: int = 1, *, fresh: bool = False, reset_to: str | None = None) -> dict[str, Any]:
        aname = agent["name"]
        return build_modal_agent_spec(
            agent, run_cfg, run_id=run_id, gen=gen, server_url=server_url, proxy_url=proxy_url,
            agent_token=make_token(secret_bytes, aname, gen, "agent"),
            proxy_token=make_token(secret_bytes, aname, gen, "proxy"),
            deadline=wall_deadline, compute_overrides=compute_res.get(aname),
            reset_to=reset_to, fresh_session=fresh,
        )

    async def _start(aname: str, *, fresh: bool = False, reset_to: str | None = None) -> None:
        if (agent := agent_map.get(aname)) and (agent.get("harness") or agent.get("cmd")):
            sb_ids[aname] = await modal_sb.start(_spec(agent, agent_gens.get(aname, 1), fresh=fresh, reset_to=reset_to))

    runnable = [a for a in agent_map.values() if a.get("harness") or a.get("cmd")]
    if runnable:
        for a, sid in zip(runnable, await modal_sb.start_many([_spec(a, 1) for a in runnable])):
            sb_ids[a["name"]] = sid

    while time.monotonic() < deadline:
        await asyncio.sleep(poll_interval)
        try:
            st_r = await client.get(f"{server_url}/api/status", headers=view_hdr)
        except Exception as exc:
            logger.warning("Modal status poll transient error: %s: %s", type(exc).__name__, exc)
            continue
        if st_r.status_code != 200:
            continue
        st = st_r.json()
        if on_status is not None:
            on_status(st)
        if st.get("ended"):
            return "completed"

        ev_r = None
        try:
            ev_r = await client.get(f"{server_url}/api/events?after={seen_op_seq}&limit=200", headers=view_hdr)
        except Exception as exc:
            logger.warning("Modal events poll transient error: %s: %s", type(exc).__name__, exc)
        if ev_r is not None and ev_r.status_code == 200:
            for ev in ev_r.json().get("events") or ():
                seen_op_seq = max(seen_op_seq, int(ev["seq"]))
                ek, eb = ev["kind"], ev["body"]
                if ek == "a.compute.resize":
                    aname = str(ev.get("by") or "")
                    req = {k: eb[k] for k in ("cpu", "memory", "gpu") if eb.get(k) is not None}
                    if aname and req:
                        with contextlib.suppress(ValueError):
                            compute_res.setdefault(aname, {}).update(parse_resources(req))
                elif ek == "op.add":
                    a_info = dict(eb["agent"])
                    aname = a_info["name"]
                    agent_map[aname], agent_gens[aname] = a_info, 1
                    restarts.pop(aname, None)
                    exited_clean.discard(aname)
                    await _start(aname)
                elif ek == "op.remove":
                    aname = eb["agent"]
                    agent_map.pop(aname, None)
                    exited_clean.discard(aname)
                    if old := sb_ids.pop(aname, None):
                        await modal_sb.stop(old)
                elif ek == "op.restart":
                    aname = eb["agent"]
                    if old := sb_ids.pop(aname, None):
                        await modal_sb.stop(old)
                    agent_gens[aname] = agent_gens.get(aname, 1) + 1
                    restarts[aname] = 0
                    exited_clean.discard(aname)
                    await _start(aname, fresh=bool(eb.get("fresh_session")), reset_to=eb.get("reset_to"))

        try:
            live_ids = {item["id"] for item in await modal_sb.list_live({"run": run_id, "role": "agent"})}
        except Exception as exc:
            logger.warning("Modal list_live transient error: %s: %s", type(exc).__name__, exc)
            continue
        await reconcile_exits(
            modal_sb, sb_ids, live_ids,
            max_restarts=max_restarts, restart_counts=restarts, exited_clean=exited_clean,
            restart_fn=_start, can_restart=lambda n: n in agent_map,
        )
        active = [n for n, a in agent_map.items() if a.get("harness") or a.get("cmd")]
        if not sb_ids and all(n in exited_clean or restarts.get(n, 0) > max_restarts for n in active):
            return "completed"
    return "timeout"


async def run_modal_swarm(
    cfg: dict[str, Any],
    *,
    run_dir: Path,
    seed_path: Path | None = None,
    mission_dir: Path | None = None,
    brief_text: str | None = None,
    ext_base_dir: Path | None = None,
    env: dict[str, str] | None = None,
    subscription: bool = False,
    upstream_proxy: str | None = None,
    seconds: float = 600.0,
    app_name: str | None = None,
    volume_name: str | None = None,
    keep_remote: bool = False,
    poll_interval: float = 5.0,
    on_status: Callable[[dict[str, Any]], None] | None = None,
    modal_mod: Any = None,
    http_client: Any = None,
) -> dict[str, Any]:
    """End-to-end 1-App/2-Function Modal runner wired directly into `swarmory run --sandbox modal`."""
    import httpx
    from swarmory.launcher import forbidden_proxy_env
    from swarmory.proxy.credentials import resolve_codex_auth

    m = _modal(modal_mod)
    host_env = dict(os.environ if env is None else env)
    tag = secrets.token_hex(4)
    app_nm = app_name or f"swarmory-run-{tag}"
    vol_nm = volume_name or f"swarmory-vol-{tag}"
    run_dir = Path(run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    run_id = str(cfg.get("run_id") or run_dir.name)
    run_cfg = {**cfg, "run_id": run_id, "modal_app": app_nm}
    sandbox_cfg = dict(run_cfg.get("sandbox") or {})

    run_secrets = {
        "secret": secrets.token_hex(32),
        "op": secrets.token_hex(24),
        "view": secrets.token_hex(24),
        "proxy": secrets.token_hex(24),
    }
    split = split_disjoint_env(
        {**host_env, "SWARMORY_PROXY_AUTH": run_secrets["proxy"]},
        extra_proxy_keys=forbidden_proxy_env(cfg),
    )
    server_env = {
        **split["server"],
        "SWARMORY_SECRET": run_secrets["secret"],
        "SWARMORY_OP_TOKEN": run_secrets["op"],
        "SWARMORY_VIEW_TOKEN": run_secrets["view"],
        "SWARMORY_PROXY_AUTH": run_secrets["proxy"],
        "SWARMORY_RUN_ID": run_id,
        "SWARMORY_VOLUME_NAME": vol_nm,
        "SWARMORY_MODAL_APP": app_nm,
    }
    if modal_mod is None and "MODAL_TOKEN_ID" not in server_env:
        with contextlib.suppress(Exception):
            tid, tsec = m.config.config.get("token_id"), m.config.config.get("token_secret")
            if tid and tsec:
                server_env["MODAL_TOKEN_ID"] = str(tid)
                server_env["MODAL_TOKEN_SECRET"] = str(tsec)
    base_proxy_env = {
        **split["proxy"],
        "SWARMORY_PROXY_AUTH": run_secrets["proxy"],
        "SWARMORY_RUN_ID": run_id,
        "SWARMORY_SUBSCRIPTION": "1" if subscription else "0",
        **({"SWARMORY_UPSTREAM_PROXY": upstream_proxy} if upstream_proxy else {}),
    }
    if subscription:
        codex_json, _ = resolve_codex_auth(host_env, allow_default_home=(env is None))
        if codex_json:
            base_proxy_env["CODEX_AUTH_JSON"] = codex_json

    has_jobs = any(isinstance(e, dict) and e.get("use") == "jobs" for e in (run_cfg.get("extension") or ()))

    async def _deploy_stack(p_env: dict[str, str], s_env: dict[str, str]) -> tuple[str, str]:
        built = create_modal_app(
            app_name=app_nm, volume_name=vol_nm,
            proxy_secret=m.Secret.from_dict(p_env), server_secret=m.Secret.from_dict(s_env),
            subscription=subscription, sandbox=sandbox_cfg or None, include_harbor=has_jobs, modal_mod=m,
        )
        await built["app"].deploy.aio()
        return (await built["server"].get_web_url.aio()).rstrip("/"), (await built["proxy"].get_web_url.aio()).rstrip("/")

    vol = m.Volume.from_name(vol_nm, create_if_missing=True, version=2)
    deployed = False
    export_ok = False
    modal_sb: ModalSandbox | None = None
    try:
        await asyncio.to_thread(_upload_volume_inputs, vol, run_id, run_cfg, seed_path, mission_dir, brief_text, ext_base_dir)

        # Pass 1 discovers Modal regional URLs; Pass 2 injects live URLs into disjoint proxy/server secrets
        # (proxy is intentionally denied Modal credentials so it cannot look up server_url at runtime).
        server_url, proxy_url = await _deploy_stack({**base_proxy_env, "SWARMORY_SERVER_URL": f"https://pending--{app_nm}-server.modal.run"}, server_env)
        deployed = True
        server_url, proxy_url = await _deploy_stack({**base_proxy_env, "SWARMORY_SERVER_URL": server_url}, {**server_env, "SWARMORY_PROXY_URL": proxy_url})

        (run_dir / "live.json").write_text(json.dumps({
            "run_id": run_id, "app_name": app_nm, "volume_name": vol_nm,
            "server_url": server_url, "proxy_url": proxy_url,
            "op_token": run_secrets["op"], "view_token": run_secrets["view"],
        }, indent=2), encoding="utf-8")

        a_img = _resolve_sandbox_image(m, env_img=host_env.get("SWARMORY_AGENT_IMAGE", ""), sandbox=sandbox_cfg)
        modal_sb = ModalSandbox(app_name=app_nm, image=a_img, sandbox=sandbox_cfg, max_concurrency=16, modal_mod=m)

        async with contextlib.AsyncExitStack() as stack:
            client = http_client if http_client is not None else await stack.enter_async_context(httpx.AsyncClient(timeout=30.0))
            await _wait_healthz(client, server_url, "server")
            await _wait_healthz(client, proxy_url, "proxy")
            print(f"{run_id} live app={app_nm} server={server_url}", file=sys.stderr, flush=True)

            stop_reason = await _supervise_modal_agents(
                client, modal_sb, run_cfg, run_id=run_id, server_url=server_url, proxy_url=proxy_url,
                secret_bytes=run_secrets["secret"].encode(),
                view_hdr={"Authorization": f"Bearer {run_secrets['view']}"},
                seconds=seconds, poll_interval=poll_interval, on_status=on_status,
            )

            try:
                op_hdr = {"Authorization": f"Bearer {run_secrets['op']}"}
                await client.post(f"{server_url}/op", headers=op_hdr, json={"action": "stop", "key": f"modal-stop-{tag}", "reason": stop_reason})
                end_wait = time.monotonic() + (180.0 if modal_mod is None else 2.0)
                step = 2.0 if modal_mod is None else max(0.01, poll_interval)
                while time.monotonic() < end_wait:
                    hr = await client.get(f"{server_url}/healthz", timeout=15.0)
                    if hr.status_code == 200 and hr.json().get("stop_done") is True:
                        break
                    await asyncio.sleep(step)
            except Exception as exc:
                logger.warning("Modal graceful stop/healthz wait failed: %s", exc)

        await modal_sb.stop_all_for_run(run_id)
        exp = await asyncio.to_thread(export_run, run_id, run_dir, volume_name=vol_nm, modal_mod=m)
        export_ok = True
        return {"run_id": run_id, "app_name": app_nm, "volume_name": vol_nm, "server_url": server_url, "proxy_url": proxy_url, "export": exp}
    finally:
        with contextlib.suppress(OSError):
            (run_dir / "live.json").unlink(missing_ok=True)
        if modal_sb is not None:
            with contextlib.suppress(Exception):
                await modal_sb.stop_all_for_run(run_id)
        if not keep_remote and modal_mod is None:
            if deployed:
                subprocess.run([sys.executable, "-m", "modal", "app", "stop", "-y", app_nm], stdin=subprocess.DEVNULL, capture_output=True)
            if export_ok:
                subprocess.run([sys.executable, "-m", "modal", "volume", "delete", "--allow-missing", "-y", vol_nm], stdin=subprocess.DEVNULL, capture_output=True)
            else:
                logger.warning("Preserving Modal Volume %r because export did not complete; recover with `swarmory export` or `modal volume get`.", vol_nm)

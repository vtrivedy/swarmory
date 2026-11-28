"""Modal v4 cloud sandbox: 1 App with 2 disjoint @app.asgi_app functions (Volume-free proxy + max_containers=1 server) & ephemeral NVMe seat sandboxes."""
from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
import tarfile
import threading
from typing import Any, Callable

from .base import SandboxError, check_seat_env, validate_net

DEFAULT_APP_NAME = "swarmory-v4"
DEFAULT_VOLUME_NAME = "swarmory-v4-data"
PROXY_SECRET_NAME = "swarmory-proxy-secrets"
SERVER_SECRET_NAME = "swarmory-server-secrets"
DATA_DIR = "/data"
NVME_DIR = "/tmp/swarmory-nvme"
SEAT_WORKDIR = "/tmp/swarmory-seat"
CODE_DIR = "/opt/swarmory"
CACHE_DIR = "/tmp/cache"
MAX_SANDBOX_TIMEOUT = 24 * 3600 - 60

AGENT_SIZE = {"cpu": (0.25, 2.0), "memory": (1024, 4096)}
CANDIDATE_SIZE = {"cpu": (0.25, 1.0), "memory": (256, 512)}
SERVER_SIZE = {"cpu": (1.0, 2.0), "memory": (1024, 2048)}
PROXY_SIZE = {"cpu": (0.5, 2.0), "memory": (512, 1024)}

SEAT_CACHES = {
    "XDG_CACHE_HOME": CACHE_DIR,
    "PIP_CACHE_DIR": f"{CACHE_DIR}/pip",
    "UV_CACHE_DIR": f"{CACHE_DIR}/uv",
    "UV_TOOL_DIR": f"{CACHE_DIR}/uv-tools",
    "UV_TOOL_BIN_DIR": f"{CACHE_DIR}/bin",
    "UV_PYTHON_INSTALL_DIR": f"{CACHE_DIR}/uv-python",
    "npm_config_cache": f"{CACHE_DIR}/npm",
}

PROXY_EXACT_KEYS: frozenset[str] = frozenset({
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "HF_TOKEN",
    "VLLM_API_KEY",
    "OPENAI_COMPAT_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CODEX_AUTH_JSON",
    "SWARMORY_GW_AUTH",
    "SWARMORY_UPSTREAM_PROXY_KEY",
})

SERVER_EXACT_KEYS: frozenset[str] = frozenset({
    "SWARMORY_SECRET",
    "SWARMORY_OP_TOKEN",
    "SWARMORY_VIEW_TOKEN",
    "SWARMORY_GW_AUTH",
    "MODAL_ENVIRONMENT",
    "SWARMORY_AGENT_IMAGE",
    "SWARMORY_CANDIDATE_IMAGE",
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


def _modal(mod: Any = None) -> Any:
    if mod is not None:
        return mod
    import modal
    return modal


def is_proxy_secret(key: str) -> bool:
    """True iff `key` belongs to the Volume-free `proxy` ASGI function (LLM keys + gw_auth)."""
    ku = key.upper()
    return (
        ku in PROXY_EXACT_KEYS
        or ku.endswith(("_API_KEY", "_OAUTH_TOKEN"))
        or ku.startswith("SWARMORY_PROXY_")
    )


def is_server_secret(key: str) -> bool:
    """True iff `key` belongs to the `max_containers=1` `server` ASGI function (never LLM keys)."""
    ku = key.upper()
    return ku in SERVER_EXACT_KEYS or ku.startswith(("MODAL_TOKEN_", "MODAL_SECRET_"))


def split_disjoint_env(env: dict[str, str]) -> dict[str, dict[str, str]]:
    """Partition environment into disjoint `proxy` (LLM keys + gw_auth) and `server` (master/Modal + gw_auth) dicts."""
    proxy_env: dict[str, str] = {}
    server_env: dict[str, str] = {}
    for k, v in env.items():
        if k.upper() == "SWARMORY_GW_AUTH":
            proxy_env[k] = v
            server_env[k] = v
        elif is_proxy_secret(k):
            proxy_env[k] = v
        elif is_server_secret(k):
            server_env[k] = v
    return {"proxy": proxy_env, "server": server_env}


def _bake_swarmory(image: Any, package_dir: Path | None = None) -> Any:
    pkg = Path(package_dir) if package_dir else PACKAGE_DIR
    image = image.add_local_dir(str(pkg), f"{CODE_DIR}/swarmory", copy=True, ignore=["**/__pycache__"])
    kits = pkg.parent / "kits"
    if kits.is_dir():
        image = image.add_local_dir(str(kits), f"{CODE_DIR}/kits", copy=True)
    return image.run_commands(
        f"printf '#!/bin/sh\\nPYTHONPATH={CODE_DIR} exec python3 -m swarmory.cli \"$@\"\\n' "
        "> /usr/local/bin/swarmory && chmod 755 /usr/local/bin/swarmory"
    ).env({"PYTHONPATH": CODE_DIR})


def agent_image(package_dir: Path | None = None, modal_mod: Any = None) -> Any:
    """Modal seat image: Python 3.12, git, Node 22, claude-code, codex, agy, and baked swarmory CLI."""
    m = _modal(modal_mod)
    base = m.Image.debian_slim(python_version="3.12").apt_install(*AGENT_APT).run_commands(*AGENT_INSTALL_CMDS)
    return _bake_swarmory(base, package_dir)


def server_image(package_dir: Path | None = None, modal_mod: Any = None) -> Any:
    """Modal server ASGI image: Python 3.12, git, starlette/uvicorn/httpx, modal, and baked swarmory."""
    m = _modal(modal_mod)
    base = (
        m.Image.debian_slim(python_version="3.12")
        .apt_install("git", "ca-certificates", "procps")
        .pip_install("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27", "modal>=1.0")
    )
    return _bake_swarmory(base, package_dir)


def proxy_image(package_dir: Path | None = None, modal_mod: Any = None) -> Any:
    """Modal Volume-free proxy ASGI image: Python 3.12, starlette/uvicorn/httpx, and baked swarmory."""
    m = _modal(modal_mod)
    base = (
        m.Image.debian_slim(python_version="3.12")
        .apt_install("ca-certificates")
        .pip_install("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27")
    )
    return _bake_swarmory(base, package_dir)


def build_modal_app_spec(
    *,
    app_name: str = DEFAULT_APP_NAME,
    volume_name: str = DEFAULT_VOLUME_NAME,
    proxy_secret: str = PROXY_SECRET_NAME,
    server_secret: str = SERVER_SECRET_NAME,
    oauth_mode: bool = False,
    proxy_max_inputs: int = 100,
) -> dict[str, Any]:
    """Declarative specification for 1 Modal App with 2 disjoint @app.asgi_app functions."""
    return {
        "app_name": app_name,
        "volume_name": volume_name,
        "functions": {
            "proxy": {
                "asgi": True,
                "volumes": {},  # Volume-FREE! Never mounts Modal Volume.
                "secrets": [proxy_secret],  # LLM API keys + gw_auth ONLY.
                "forbidden_secrets": [server_secret],
                "max_containers": 1 if oauth_mode else None,
                "concurrent_max_inputs": proxy_max_inputs,
                "size": dict(PROXY_SIZE),
            },
            "server": {
                "asgi": True,
                "volumes": {DATA_DIR: volume_name},  # Used ONLY for periodic sqlite3.backup() + sys.end backup.
                "nvme_dir": NVME_DIR,  # Live SQLite WAL + traces FTS5 on local ephemeral NVMe.
                "secrets": [server_secret],  # SWARMORY_SECRET + MODAL_TOKEN_* + gw_auth ONLY (ZERO LLM keys!).
                "forbidden_secrets": [proxy_secret],
                "max_containers": 1,
                "size": dict(SERVER_SIZE),
            },
        },
        "seat_sandboxes": {
            "ephemeral_nvme": True,
            "volumes": {},  # NO shared RW Volume mount on seat sandboxes!
            "secrets": [],  # ZERO Modal Secrets on seat sandboxes!
            "fetch_via_http": ("seed.bundle", "guide.md"),
        },
    }


def proxy_asgi_app() -> Any:
    """Module-level Modal `@app.asgi_app` entrypoint for the Volume-free LLM proxy."""
    from swarmory.proxy.server import ProxyServer, create_app as create_proxy_asgi

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    server_url = os.environ["SWARMORY_SERVER_URL"]
    gw_auth = os.environ["SWARMORY_GW_AUTH"]
    oauth_mode = os.environ.get("SWARMORY_OAUTH_MODE", "0") in ("1", "true", "True")
    proxy = ProxyServer(
        runs={run_id: (server_url, gw_auth)},
        default_run=run_id,
        subscription=oauth_mode,
        upstream_proxy=os.environ.get("SWARMORY_UPSTREAM_PROXY") or None,
    )
    return create_proxy_asgi(proxy)


def server_asgi_app() -> Any:
    """Module-level Modal `@app.asgi_app` entrypoint for the max_containers=1 NVMe WAL server."""
    import json
    import shutil
    from swarmory.config import load_design
    from swarmory.core import Runtime
    from swarmory.registry import load_extensions
    from swarmory.server import create_app

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    nvme_base = Path(os.environ.get("SWARMORY_NVME_DIR", NVME_DIR))
    data_base = Path(os.environ.get("SWARMORY_DATA_DIR", DATA_DIR))
    nvme_run = nvme_base / "runs" / run_id
    backup_run = data_base / "runs" / run_id
    nvme_run.mkdir(parents=True, exist_ok=True)

    vol_obj = None
    vol_name = os.environ.get("SWARMORY_VOL_NAME", "").strip()
    if vol_name:
        try:
            import modal as _m

            vol_obj = _m.Volume.from_name(vol_name, create_if_missing=False)
            vol_obj.reload()
        except Exception:
            vol_obj = None

    if not (nvme_run / "events.sqlite").exists() and (backup_run / "events.sqlite").is_file():
        shutil.copy2(backup_run / "events.sqlite", nvme_run / "events.sqlite")

    kits_dir = Path(CODE_DIR) / "kits" if (Path(CODE_DIR) / "kits").is_dir() else None
    config: dict[str, Any] = {"run_id": run_id}
    base_dir: Path | None = None
    for cand_dir in (nvme_run, backup_run):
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

    if not config.get("seed_path") and (backup_run / "seed").is_dir():
        config["seed_path"] = str(backup_run / "seed")

    exts, _hashes = load_extensions(config.get("extension") or [], base_dir=base_dir)
    rt = Runtime(
        nvme_run,
        config,
        {
            "secret": os.environ["SWARMORY_SECRET"],
            "op": os.environ["SWARMORY_OP_TOKEN"],
            "view": os.environ["SWARMORY_VIEW_TOKEN"],
            "gateway": os.environ["SWARMORY_GW_AUTH"],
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
            except Exception:
                pass
            return res

        app_inst.state.server_runtime.backup_now = _backup_and_commit
    return app_inst


def create_modal_app(
    *,
    app_name: str = DEFAULT_APP_NAME,
    volume_name: str = DEFAULT_VOLUME_NAME,
    proxy_secret: Any = PROXY_SECRET_NAME,
    server_secret: Any = SERVER_SECRET_NAME,
    oauth_mode: bool = False,
    proxy_max_inputs: int = 100,
    proxy_asgi_factory: Callable[[], Any] | None = None,
    server_asgi_factory: Callable[[], Any] | None = None,
    package_dir: Path | None = None,
    modal_mod: Any = None,
) -> dict[str, Any]:
    """Build 1 Modal App registering the 2 disjoint @app.asgi_app functions (`proxy` and `server`)."""
    m = _modal(modal_mod)
    app = m.App(app_name)
    vol = m.Volume.from_name(volume_name, create_if_missing=True, version=2)
    p_secret = m.Secret.from_name(proxy_secret) if isinstance(proxy_secret, str) else proxy_secret
    s_secret = m.Secret.from_name(server_secret) if isinstance(server_secret, str) else server_secret

    proxy_target = proxy_asgi_factory or proxy_asgi_app
    server_target = server_asgi_factory or server_asgi_app

    proxy_fn_kw: dict[str, Any] = {
        "image": proxy_image(package_dir=package_dir, modal_mod=m),
        "secrets": [p_secret],
        "volumes": {},  # Strictly Volume-FREE!
        "name": "proxy",
        **({"serialized": True} if proxy_asgi_factory is not None else {}),
        **PROXY_SIZE,
    }
    if oauth_mode:
        proxy_fn_kw["max_containers"] = 1

    proxy_asgi = m.asgi_app()(proxy_target)
    if hasattr(m, "concurrent"):
        proxy_asgi = m.concurrent(max_inputs=proxy_max_inputs)(proxy_asgi)
    proxy_fn = app.function(**proxy_fn_kw)(proxy_asgi)

    server_fn_kw: dict[str, Any] = {
        "image": server_image(package_dir=package_dir, modal_mod=m),
        "secrets": [s_secret],
        "volumes": {DATA_DIR: vol},
        "max_containers": 1,
        "name": "server",
        **({"serialized": True} if server_asgi_factory is not None else {}),
        **SERVER_SIZE,
    }
    server_asgi = m.asgi_app()(server_target)
    if hasattr(m, "concurrent"):
        server_asgi = m.concurrent(max_inputs=1000)(server_asgi)
    server_fn = app.function(**server_fn_kw)(server_asgi)

    return {
        "app": app,
        "volume": vol,
        "proxy": proxy_fn,
        "server": server_fn,
        "spec": build_modal_app_spec(
            app_name=app_name,
            volume_name=volume_name,
            proxy_secret=proxy_secret if isinstance(proxy_secret, str) else PROXY_SECRET_NAME,
            server_secret=server_secret if isinstance(server_secret, str) else SERVER_SECRET_NAME,
            oauth_mode=oauth_mode,
            proxy_max_inputs=proxy_max_inputs,
        ),
    }


class _ModalStdin:
    def __init__(self, writer: Any) -> None:
        self._w = writer
        self._closed = False

    def write(self, data: bytes) -> None:
        self._w.write(data)

    def flush(self) -> None:
        self._w.drain()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._w.write_eof()
            self._w.drain()


class _ModalStdout:
    def __init__(self, reader: Any) -> None:
        self._it = iter(reader)
        self._buf = bytearray()

    def _pull(self) -> bool:
        try:
            chunk = next(self._it)
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            self._buf.extend(chunk)
            return True
        except StopIteration:
            return False

    def readline(self, limit: int = -1) -> bytes:
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1 and (limit < 0 or nl + 1 <= limit):
                out = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                return out
            if limit >= 0 and len(self._buf) >= limit:
                out = bytes(self._buf[:limit])
                del self._buf[:limit]
                return out
            if not self._pull():
                out = bytes(self._buf)
                self._buf.clear()
                return out

    def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        while n < 0 or len(self._buf) < n:
            if not self._pull():
                break
        if n < 0 or len(self._buf) <= n:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def _ro_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mode = (ti.mode & ~0o222) | (0o555 if ti.isdir() else 0o444)
    return ti


def _pack_candidate_tar(cwd: str | Path, ro_mounts: list[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        root = Path(cwd)
        for p in sorted(root.rglob("*")):
            tf.add(p, arcname="work/" + str(p.relative_to(root)), recursive=False, filter=_ro_tarinfo)
        for host_p, cont_p in ro_mounts:
            hp = Path(host_p)
            arc = cont_p.lstrip("/")
            if hp.is_dir():
                for p in sorted(hp.rglob("*")):
                    tf.add(p, arcname=arc + "/" + str(p.relative_to(hp)), recursive=False, filter=_ro_tarinfo)
            elif hp.is_file():
                tf.add(hp, arcname=arc, recursive=False, filter=_ro_tarinfo)
    return buf.getvalue()


class ModalSandbox:
    """Sealed Modal Sandbox backend: ephemeral NVMe seat sandboxes (zero Volume, zero Secrets) + setpriv 65534 candidates."""

    kind = "modal"
    sealed = True

    def __init__(
        self,
        app_name: str = DEFAULT_APP_NAME,
        *,
        image: Any = None,
        candidate_image: Any = None,
        max_concurrency: int = 16,
        modal_mod: Any = None,
    ) -> None:
        self.app_name = app_name
        self._image = image
        self._candidate_image = candidate_image
        self.max_concurrency = max(1, int(max_concurrency))
        self._mod = modal_mod
        self._app_obj: Any = None
        self._handles: dict[str, Any] = {}

    def _app(self) -> Any:
        if self._app_obj is None:
            self._app_obj = _modal(self._mod).App.lookup(self.app_name, create_if_missing=True)
        return self._app_obj

    def _resolve_image(self, img: Any, env_var: str = "") -> Any:
        m = _modal(self._mod)
        if img is not None:
            return m.Image.from_id(img) if isinstance(img, str) else img
        if env_var and os.environ.get(env_var):
            return m.Image.from_id(os.environ[env_var])
        return m.Image.debian_slim(python_version="3.12")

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
        """Start an ephemeral NVMe seat sandbox: ZERO Modal Secrets, ZERO shared Volume, strict domain allowlist."""
        if spec.get("secrets") or spec.get("grants"):
            raise ValueError("seat sandbox forbids Modal Secrets")
        if spec.get("volumes"):
            raise ValueError("seat sandbox forbids shared Modal Volume mounts (must use ephemeral NVMe)")
        net = validate_net(spec.get("net"))
        env = dict(spec.get("env") or {})
        check_seat_env(env)

        tags = {str(k): str(v) for k, v in (spec.get("tags") or {}).items()}
        req_gen = int(tags["gen"]) if tags.get("gen", "").isdigit() else 0
        match_tags = {k: tags[k] for k in ("run", "role", "seat") if k in tags}
        if match_tags:
            for existing in self._list_live_sync(match_tags):
                eg = existing["tags"].get("gen", "")
                if not req_gen or (eg.isdigit() and int(eg) >= req_gen):
                    return existing["id"]

        m = _modal(self._mod)
        cmd = list(spec.get("cmd") or ("python3", "-m", "swarmory.worker"))
        seat_env = {
            **SEAT_CACHES,
            "SWARMORY_DIR": SEAT_WORKDIR,
            "HOME": f"{SEAT_WORKDIR}/home",
            "PYTHONPATH": CODE_DIR,
            **env,
        }
        kw: dict[str, Any] = {
            "app": self._app(),
            "image": self._resolve_image(spec.get("image", self._image), "SWARMORY_AGENT_IMAGE"),
            "env": seat_env,
            "secrets": [],
            "tags": tags,
            "timeout": min(MAX_SANDBOX_TIMEOUT, max(60, int(spec.get("timeout", 3600)))),
            **AGENT_SIZE,
        }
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
        m = _modal(self._mod)
        sb = self._handles.pop(sandbox_id, None) or m.Sandbox.from_id(sandbox_id)
        sb.terminate(wait=True)

    async def stop(self, sandbox_id: str) -> None:
        await asyncio.to_thread(self._stop_sync, sandbox_id)

    async def start_many(self, specs: list[dict[str, Any]], *, concurrency: int | None = None) -> list[str]:
        """Launch multiple seat sandboxes with bounded concurrency."""
        sem = asyncio.Semaphore(max(1, int(concurrency or self.max_concurrency)))

        async def _one(sp: dict[str, Any]) -> str:
            async with sem:
                return await self.start(sp)

        return list(await asyncio.gather(*(_one(sp) for sp in specs)))

    async def stop_many(self, sandbox_ids: list[str], *, concurrency: int | None = None) -> None:
        """Terminate multiple sandboxes with bounded concurrency, ignoring already-stopped ones."""
        sem = asyncio.Semaphore(max(1, int(concurrency or self.max_concurrency)))

        async def _one(sid: str) -> None:
            async with sem:
                try:
                    await self.stop(sid)
                except Exception:
                    pass

        await asyncio.gather(*(_one(sid) for sid in sandbox_ids))

    async def stop_all_for_run(self, run_id: str, *, concurrency: int | None = None) -> int:
        """Find and terminate every live sandbox tagged with `run=run_id` (0-leak guarantee)."""
        live = await self.list_live({"run": run_id})
        ids = [item["id"] for item in live]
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
        """One-shot sealed candidate sandbox: block_network=True, setpriv UID/GID 65534, zero Secrets/Volumes."""
        if spec.get("secrets") or spec.get("grants"):
            raise ValueError("candidate sandbox forbids Modal Secrets")
        if validate_net(spec.get("net", "none")) != "none":
            raise ValueError("candidate run requires net='none'")
        extra_env = dict(spec.get("env") or {})
        check_seat_env(extra_env)

        m = _modal(self._mod)
        eff_timeout = max(float(timeout), 30.0)
        sb_timeout = max(60, int(eff_timeout) + 60)
        try:
            sb = m.Sandbox.create(
                "sleep",
                str(sb_timeout),
                app=self._app(),
                image=self._resolve_image(spec.get("image", self._candidate_image), "SWARMORY_CANDIDATE_IMAGE"),
                env={"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"},
                secrets=[],
                block_network=True,
                timeout=sb_timeout,
                **CANDIDATE_SIZE,
            )
        except Exception as exc:
            raise SandboxError(str(exc)) from exc

        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            try:
                sb.terminate(wait=False)
            except Exception:
                pass

        timer: threading.Timer | None = None
        try:
            payload = _pack_candidate_tar(spec["cwd"], list(spec.get("ro_mounts") or ()))
            stage = sb.exec(
                "sh",
                "-c",
                "mkdir -p /work /judge && tar -x -C / && chmod -R a-w /work /judge",
                text=False,
                timeout=30,
            )
            stage.stdin.write(payload)
            stage.stdin.write_eof()
            stage.stdin.drain()
            if stage.wait() != 0:
                raise SandboxError("failed to stage candidate tree into modal sandbox")

            timer = threading.Timer(eff_timeout, _kill)
            timer.start()
            run_env = {"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", **extra_env}
            unpriv_cmd = (
                "setpriv",
                "--reuid=65534",
                "--regid=65534",
                "--clear-groups",
                "--no-new-privs",
                "--",
                *spec["cmd"],
            )
            proc = sb.exec(*unpriv_cmd, workdir="/work", env=run_env, text=False, timeout=int(eff_timeout))
            stdin, stdout = _ModalStdin(proc.stdin), _ModalStdout(proc.stdout)
            result = io_handler(stdin, stdout)
            try:
                stdin.close()
            except Exception:
                pass
            code = proc.wait()
            return (None if timed_out.is_set() else code), result
        except SandboxError:
            raise
        except Exception:
            _kill()
            return None, None
        finally:
            if timer is not None:
                timer.cancel()
            try:
                sb.terminate(wait=True)
            except Exception:
                pass

    async def run_candidate(
        self,
        spec: dict[str, Any],
        io_handler: Callable[[Any, Any], Any],
        timeout: float,
        max_bytes: int = 65536,
    ) -> tuple[int | None, Any]:
        return await asyncio.to_thread(self.run, spec, io_handler, timeout, max_bytes)


def export_run(
    run_id: str,
    out_dir: Path,
    *,
    volume_name: str = DEFAULT_VOLUME_NAME,
    modal_mod: Any = None,
) -> dict[str, Any]:
    """Pull a Modal Volume backup folder (`runs/<run_id>`) safely to a local directory."""
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")
    vol = _modal(modal_mod).Volume.from_name(volume_name, create_if_missing=False)
    prefix = f"runs/{run_id}"
    entries = list(vol.listdir(prefix, recursive=True))
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    files, total_bytes = 0, 0
    for ent in entries:
        epath = str(getattr(ent, "path", ent)).lstrip("/")
        etype = getattr(ent, "type", None)
        is_file = etype is None or etype == 1 or getattr(etype, "name", "") == "FILE" or str(etype).endswith("FILE")
        if not is_file or epath.endswith("/") or not epath.startswith(prefix + "/"):
            continue
        rel = epath[len(prefix) + 1 :]
        rel_p = Path(rel)
        if not rel or rel_p.is_absolute() or ".." in rel_p.parts:
            raise ValueError(f"unsafe volume entry path: {epath!r}")
        dest = (out / rel_p).resolve()
        if out not in dest.parents and dest != out:
            raise ValueError(f"volume entry escapes out_dir: {epath!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = b"".join(vol.read_file(epath))
        dest.write_bytes(data)
        files += 1
        total_bytes += len(data)
    return {"run_id": run_id, "out": str(out), "files": files, "bytes": total_bytes}

"""Thin Modal cloud control plane: deploys disjoint server and proxy ASGI functions with Harbor agents."""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_APP_NAME = "swarmory"
DEFAULT_VOLUME_NAME = "swarmory-data"
BACKUP_DIR = "/data"
WORK_DIR = "/tmp/swarmory-work"
CODE_DIR = "/opt/swarmory"
PACKAGE_DIR = Path(__file__).resolve().parents[1]

SERVER_SIZE = {"cpu": (1.0, 2.0), "memory": (2048, 4096)}
PROXY_SIZE = {"cpu": (0.5, 2.0), "memory": (512, 1024)}

PROXY_EXACT_KEYS: frozenset[str] = frozenset({
    "HF_TOKEN", "CODEX_AUTH_JSON", "SWARMORY_PROXY_AUTH", "SWARMORY_UPSTREAM_PROXY_KEY",
    "SWARMORY_ANTHROPIC_URL", "SWARMORY_OPENAI_URL", "SWARMORY_GEMINI_URL", "SWARMORY_PRICING_URL",
})

SERVER_EXACT_KEYS: frozenset[str] = frozenset({
    "SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_PROXY_AUTH",
    "MODAL_ENVIRONMENT", "SWARMORY_MODAL_APP",
})

_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)")
_SERVER_BASE_PIP = ("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27", "harbor[modal]>=0.27.0")


def _modal(mod: Any = None) -> Any:
    if mod is not None:
        return mod
    import modal

    return modal


def split_disjoint_env(env: dict[str, str], *, extra_proxy_keys: Iterable[str] = ()) -> dict[str, dict[str, str]]:
    """Partition environment into disjoint proxy (LLM and service keys) and server (master and Modal) dicts."""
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


def _pkg_norm(spec: str) -> str:
    m = _PKG_NAME_RE.match(spec)
    return re.sub(r"[-_.]+", "-", m.group(1).lower()) if m else ""


def _bake_swarmory(image: Any, package_dir: Path | None = None) -> Any:
    pkg = Path(package_dir) if package_dir else PACKAGE_DIR
    image = image.add_local_dir(str(pkg), f"{CODE_DIR}/swarmory", copy=True, ignore=["**/__pycache__"])
    kits = next((p for p in (pkg.parent / "kits", pkg / "kits") if p.is_dir()), None)
    if kits is not None:
        image = image.add_local_dir(str(kits), f"{CODE_DIR}/kits", copy=True)
    return image.run_commands(
        f"printf '#!/bin/sh\\nPYTHONPATH={CODE_DIR} exec python3 -m swarmory.cli \"$@\"\\n' "
        f"> /usr/local/bin/swarmory && chmod 755 /usr/local/bin/swarmory"
    ).env({"PYTHONPATH": CODE_DIR})


def server_image(package_dir: Path | None = None, modal_mod: Any = None, *, sandbox: dict[str, Any] | None = None) -> Any:
    m = _modal(modal_mod)
    extra_pip = [str(p) for p in ((sandbox or {}).get("pip") or ()) if str(p).strip()]
    extra_names = {_pkg_norm(p) for p in extra_pip}
    base_pip = [spec for spec in _SERVER_BASE_PIP if _pkg_norm(spec) not in extra_names]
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
    """Modal @app.asgi_app entrypoint for the Volume-free LLM proxy."""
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
    """Modal @app.asgi_app entrypoint for the max_containers=1 server and in-process AsyncLauncher."""
    from contextlib import asynccontextmanager
    from swarmory.config import load_design
    from swarmory.core import Runtime
    from swarmory.launcher import AsyncLauncher
    from swarmory.registry import load_extensions
    from swarmory.sandboxes.harbor import HarborSandbox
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
    if (backup_run / "task").is_dir():
        config["task_dir"] = str(backup_run / "task")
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

    # Run AsyncLauncher directly inside server lifespan only on Pass 2 when live URLs are configured.
    if os.environ.get("SWARMORY_AUTO_LAUNCH") == "1" and os.environ.get("SWARMORY_SERVER_URL") and os.environ.get("SWARMORY_PROXY_URL"):
        orig_lifespan = app_inst.router.lifespan_context
        srv_url = os.environ["SWARMORY_SERVER_URL"].rstrip("/")
        px_url = os.environ["SWARMORY_PROXY_URL"].rstrip("/")
        harnesses = [str(a.get("harness") or "") for a in (config.get("agents") or ()) if isinstance(a, dict)]
        sb = HarborSandbox(
            "modal",
            task_dir=Path(config["task_dir"]) if config.get("task_dir") else None,
            sandbox_cfg=dict(config.get("sandbox") or {}),
            harnesses=harnesses,
        )
        launcher = AsyncLauncher(
            rt,
            sb,
            server_url=srv_url,
            proxy_url=px_url,
            run_timeout_seconds=float(config.get("seconds") or 600),
        )
        app_inst.state.server_runtime.op_callback = launcher.reconcile_op

        @asynccontextmanager
        async def _launch_lifespan(app: Any):
            async with orig_lifespan(app):
                ltask = asyncio.create_task(launcher.run(timeout_seconds=float(config.get("seconds") or 600)))
                try:
                    yield
                finally:
                    launcher._stop_event.set()
                    if not ltask.done():
                        ltask.cancel()
                    await asyncio.gather(ltask, return_exceptions=True)

        app_inst.router.lifespan_context = _launch_lifespan

    return app_inst


def create_modal_app(
    *,
    app_name: str = DEFAULT_APP_NAME,
    volume_name: str = DEFAULT_VOLUME_NAME,
    proxy_secret: Any = None,
    server_secret: Any = None,
    subscription: bool = False,
    sandbox: dict[str, Any] | None = None,
    package_dir: Path | None = None,
    modal_mod: Any = None,
) -> dict[str, Any]:
    """Build the 2-function Modal app (server with Volume + Volume-free proxy)."""
    m = _modal(modal_mod)
    app = m.App(app_name)
    vol = m.Volume.from_name(volume_name, create_if_missing=True, version=2)
    p_sec = proxy_secret if proxy_secret is not None else m.Secret.from_name("swarmory-proxy-secrets")
    s_sec = server_secret if server_secret is not None else m.Secret.from_name("swarmory-server-secrets")

    @app.function(
        image=proxy_image(package_dir, modal_mod=m),
        secrets=[p_sec],
        cpu=PROXY_SIZE["cpu"],
        memory=PROXY_SIZE["memory"],
        max_containers=1 if subscription else 4,
    )
    @m.asgi_app()
    def proxy() -> Any:
        return proxy_asgi_app()

    @app.function(
        image=server_image(package_dir, modal_mod=m, sandbox=sandbox),
        secrets=[s_sec],
        volumes={BACKUP_DIR: vol},
        cpu=SERVER_SIZE["cpu"],
        memory=SERVER_SIZE["memory"],
        max_containers=1,
        scaledown_window=300,
    )
    @m.asgi_app()
    def server() -> Any:
        return server_asgi_app()

    return {"app": app, "volume": vol, "proxy": proxy, "server": server}


def export_run(run_id: str, out_dir: Path, *, volume_name: str = DEFAULT_VOLUME_NAME, modal_mod: Any = None) -> dict[str, Any]:
    """Download a Modal Volume backup folder (`runs/<run_id>`) safely to a local directory."""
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
        if rel_p.parts[0] in ("seed", "task"):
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
    task_dir: Path | None,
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

    def _put_tree(batch: Any, root: Path, dst_sub: str) -> None:
        for p in sorted(root.rglob("*")):
            if p.is_file() and ".git" not in p.parts:
                rel = p.relative_to(root)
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
            if seed_path and Path(seed_path).is_dir():
                _put_tree(batch, Path(seed_path), "seed")
            if task_dir and Path(task_dir).is_dir():
                _put_tree(batch, Path(task_dir), "task")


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


async def run_modal_swarm(
    cfg: dict[str, Any],
    *,
    run_dir: Path,
    seed_path: Path | None = None,
    task_dir: Path | None = None,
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
    """Deploy disjoint Modal server and proxy functions, run Harbor agents inside server lifespan, and export results."""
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
    run_cfg = {**cfg, "run_id": run_id, "modal_app": app_nm, "seconds": int(seconds)}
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
        "SWARMORY_AUTO_LAUNCH": "0",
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

    async def _deploy_stack(p_env: dict[str, str], s_env: dict[str, str]) -> tuple[str, str]:
        built = create_modal_app(
            app_name=app_nm,
            volume_name=vol_nm,
            proxy_secret=m.Secret.from_dict(p_env),
            server_secret=m.Secret.from_dict(s_env),
            subscription=subscription,
            sandbox=sandbox_cfg or None,
            modal_mod=m,
        )
        await built["app"].deploy.aio()
        return (await built["server"].get_web_url.aio()).rstrip("/"), (await built["proxy"].get_web_url.aio()).rstrip("/")

    vol = m.Volume.from_name(vol_nm, create_if_missing=True, version=2)
    deployed = False
    export_ok = False
    try:
        await asyncio.to_thread(_upload_volume_inputs, vol, run_id, run_cfg, seed_path, task_dir, brief_text, ext_base_dir)
        # Pass 1 discovers Modal regional URLs with SWARMORY_AUTO_LAUNCH=0.
        server_url, proxy_url = await _deploy_stack(
            {**base_proxy_env, "SWARMORY_SERVER_URL": f"https://pending--{app_nm}-server.modal.run"},
            server_env,
        )
        deployed = True
        # Pass 2 injects live URLs and enables in-server AsyncLauncher.
        server_url, proxy_url = await _deploy_stack(
            {**base_proxy_env, "SWARMORY_SERVER_URL": server_url},
            {**server_env, "SWARMORY_SERVER_URL": server_url, "SWARMORY_PROXY_URL": proxy_url, "SWARMORY_AUTO_LAUNCH": "1"},
        )

        (run_dir / "live.json").write_text(json.dumps({
            "run_id": run_id, "app_name": app_nm, "volume_name": vol_nm,
            "server_url": server_url, "proxy_url": proxy_url,
            "op_token": run_secrets["op"], "view_token": run_secrets["view"],
        }, indent=2), encoding="utf-8")

        view_hdr = {"Authorization": f"Bearer {run_secrets['view']}"}
        op_hdr = {"Authorization": f"Bearer {run_secrets['op']}"}
        async with contextlib.AsyncExitStack() as stack:
            client = http_client if http_client is not None else await stack.enter_async_context(httpx.AsyncClient(timeout=30.0))
            await _wait_healthz(client, server_url, "server")
            await _wait_healthz(client, proxy_url, "proxy")
            print(f"{run_id} live app={app_nm} server={server_url}", file=sys.stderr, flush=True)

            deadline = time.monotonic() + float(seconds) + 30.0
            stop_reason = "timeout"
            while time.monotonic() < deadline:
                await asyncio.sleep(poll_interval)
                try:
                    st_r = await client.get(f"{server_url}/api/status", headers=view_hdr)
                except Exception as exc:
                    logger.warning("Modal status poll error: %s", exc)
                    continue
                if st_r.status_code != 200:
                    continue
                st = st_r.json()
                if on_status is not None:
                    on_status(st)
                if st.get("ended"):
                    stop_reason = "completed"
                    break

            try:
                await client.post(f"{server_url}/op", headers=op_hdr, json={"action": "stop", "key": f"modal-stop-{tag}", "reason": stop_reason})
                end_wait = time.monotonic() + (180.0 if modal_mod is None else 2.0)
                step = 2.0 if modal_mod is None else max(0.01, poll_interval)
                while time.monotonic() < end_wait:
                    hr = await client.get(f"{server_url}/healthz", timeout=15.0)
                    if hr.status_code == 200 and hr.json().get("stop_done") is True:
                        break
                    await asyncio.sleep(step)
            except Exception as exc:
                logger.warning("Modal graceful stop wait failed: %s", exc)

        exp = await asyncio.to_thread(export_run, run_id, run_dir, volume_name=vol_nm, modal_mod=m)
        export_ok = True
        return {"run_id": run_id, "app_name": app_nm, "volume_name": vol_nm, "server_url": server_url, "proxy_url": proxy_url, "export": exp}
    finally:
        with contextlib.suppress(OSError):
            (run_dir / "live.json").unlink(missing_ok=True)
        if not keep_remote and modal_mod is None:
            if deployed:
                subprocess.run([sys.executable, "-m", "modal", "app", "stop", "-y", app_nm], stdin=subprocess.DEVNULL, capture_output=True)
            if export_ok:
                subprocess.run([sys.executable, "-m", "modal", "volume", "delete", "--allow-missing", "-y", vol_nm], stdin=subprocess.DEVNULL, capture_output=True)
            else:
                logger.warning("Preserving Modal Volume %r because export did not complete.", vol_nm)

"""Ephemeral Modal Sandbox control plane with disjoint coordinator and proxy secrets."""
from __future__ import annotations

import asyncio, contextlib, inspect, json, logging, os, re, secrets, shlex, shutil, sys, tarfile, tempfile, time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable

from .harbor import CLI_SHIM_CMD, CODE_DIR, PACKAGE_DIR

logger = logging.getLogger(__name__)
DEFAULT_APP_NAME, WORK_DIR = "swarmory", "/tmp/swarmory-work"
SERVER_PORT, PROXY_PORT = 8000, 8001
SERVER_SIZE, PROXY_SIZE = {"cpu": (1.0, 2.0), "memory": (2048, 4096)}, {"cpu": (0.5, 2.0), "memory": (512, 1024)}
PROXY_EXACT_KEYS = frozenset({
    "HF_TOKEN", "CODEX_AUTH_JSON", "SWARMORY_PROXY_AUTH", "SWARMORY_UPSTREAM_PROXY_KEY",
    "SWARMORY_ANTHROPIC_URL", "SWARMORY_OPENAI_URL", "SWARMORY_GEMINI_URL", "SWARMORY_PRICING_URL", "SWARMORY_MAX_OAUTH_AGENTS",
})
SERVER_EXACT_KEYS = frozenset({"SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_PROXY_AUTH", "MODAL_ENVIRONMENT", "SWARMORY_MODAL_APP"})
_SKIP_DIRS = frozenset({".git", "__pycache__", "runs", ".venv", "venv", "node_modules"})
_PKG_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)")
_SERVER_PIP = ("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27", "harbor[modal]>=0.27.0")


def _modal(mod: Any = None) -> Any:
    if mod is not None:
        return mod
    import modal
    return modal


def split_disjoint_env(env: dict[str, str], *, extra_proxy_keys: Iterable[str] = ()) -> dict[str, dict[str, str]]:
    """Partition environment into disjoint proxy (LLM/OAuth) and server (master/Modal) dicts."""
    extra, proxy_env, server_env = {k.upper() for k in extra_proxy_keys}, {}, {}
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
    image = image.add_local_dir(str(pkg), f"{CODE_DIR}/swarmory", copy=True, ignore=["**/__pycache__", "**/*.pyc", "**/*.pyo"])
    if kits := next((p for p in (pkg.parent / "kits", pkg / "kits") if p.is_dir()), None):
        image = image.add_local_dir(str(kits), f"{CODE_DIR}/kits", copy=True)
    return image.run_commands(CLI_SHIM_CMD).env({"PYTHONPATH": CODE_DIR})


def server_image(package_dir: Path | None = None, modal_mod: Any = None, *, sandbox: dict[str, Any] | None = None) -> Any:
    m = _modal(modal_mod)
    extra_pip = [str(p) for p in ((sandbox or {}).get("pip") or ()) if str(p).strip()]
    norm = lambda s: re.sub(r"[-_.]+", "-", m_.group(1).lower()) if (m_ := _PKG_RE.match(s)) else ""
    base_pip = [s for s in _SERVER_PIP if norm(s) not in {norm(p) for p in extra_pip}]
    return _bake_swarmory(m.Image.debian_slim(python_version="3.12").apt_install("git", "ca-certificates", "procps").pip_install(*base_pip, *extra_pip), package_dir)


def proxy_image(package_dir: Path | None = None, modal_mod: Any = None) -> Any:
    return _bake_swarmory(_modal(modal_mod).Image.debian_slim(python_version="3.12").apt_install("ca-certificates").pip_install("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27"), package_dir)


async def _aio(fn: Any, *args: Any, **kwargs: Any) -> Any:
    res = (fn.aio if hasattr(fn, "aio") else fn)(*args, **kwargs)
    return await res if inspect.isawaitable(res) else res


async def _tunnel_url(sb: Any, port: int = SERVER_PORT) -> str:
    tunnels = await _aio(sb.tunnels) if (hasattr(sb.tunnels, "aio") or callable(sb.tunnels)) else sb.tunnels
    return str(tunnels[port].url).rstrip("/")


async def _sb_xfer(sb: Any, local: Path, remote: str, *, upload: bool) -> None:
    fs = getattr(sb, "filesystem", None)
    meth = getattr(fs, "copy_from_local" if upload else "copy_to_local", None)
    if meth is not None:
        await _aio(meth, *( (local, remote) if upload else (remote, local) ))
        return
    fh = await _aio(sb.open, remote, "wb" if upload else "rb")
    try:
        if upload:
            await _aio(fh.write, local.read_bytes())
        else:
            data = await _aio(fh.read)
            local.write_bytes(data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8"))
    finally:
        if hasattr(fh, "close"):
            await _aio(fh.close)


async def _sb_exec(sb: Any, *cmd: str, wait: bool = True) -> Any:
    proc = await _aio(sb.exec, *cmd)
    if wait and hasattr(proc, "wait"):
        rc = await _aio(proc.wait)
        if rc not in (0, None):
            err = await _aio(proc.stderr.read) if hasattr(proc, "stderr") else ""
            raise RuntimeError(f"sandbox exec {' '.join(cmd)} failed (rc={rc}): {err.decode('utf-8', 'replace') if isinstance(err, bytes) else err}")
    return proc


def _pack_inputs(dest_tar: Path, cfg: dict[str, Any], seed_path: Path | None, task_dir: Path | None, brief_text: str | None, ext_base_dir: Path | None = None) -> None:
    uploads, rewritten = [], []
    for idx, entry in enumerate(cfg.get("extension") or ()):
        if isinstance(entry, dict) and ":" in str(entry.get("use", "")):
            mod_part, cls_name = str(entry["use"]).rsplit(":", 1)
            if mod_part.endswith(".py") or "/" in mod_part or mod_part.startswith("."):
                src = Path(mod_part).expanduser()
                src = (ext_base_dir / src).resolve() if (not src.is_absolute() and ext_base_dir is not None) else src.resolve()
                if not src.is_file():
                    raise FileNotFoundError(f"external extension file not found: {src}")
                rel_dst = f"ext/{idx}_{src.name}"
                uploads.append((src, rel_dst))
                rewritten.append({**entry, "use": f"./{rel_dst}:{cls_name}"})
                continue
        rewritten.append(entry)
    upload_cfg = {**cfg, "extension": rewritten} if uploads else cfg

    def _add_tree(tf: tarfile.TarFile, root: Path, prefix: str) -> None:
        base = root.resolve()
        for cur, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for fname in sorted(files):
                p = Path(cur) / fname
                if p.is_symlink() and (not p.resolve(strict=False).is_relative_to(base) or not p.resolve(strict=False).is_file()):
                    continue
                if p.is_file():
                    tf.add(p, arcname=f"{prefix}/{p.relative_to(base).as_posix()}", recursive=False)

    with tempfile.TemporaryDirectory(prefix="sw-modal-in-") as td, tarfile.open(dest_tar, "w:gz") as tf:
        tmp = Path(td)
        (tmp / "config.json").write_text(json.dumps(upload_cfg, indent=2), encoding="utf-8")
        tf.add(tmp / "config.json", arcname="config.json")
        if brief_text is not None:
            (tmp / "instruction.md").write_text(brief_text, encoding="utf-8")
            tf.add(tmp / "instruction.md", arcname="instruction.md")
        for src, rel_dst in uploads:
            tf.add(src, arcname=rel_dst)
        if seed_path and Path(seed_path).is_dir():
            _add_tree(tf, Path(seed_path), "seed")
        if task_dir and Path(task_dir).is_dir():
            _add_tree(tf, Path(task_dir), "task")


def _extract_export(tar_path: Path, out_dir: Path, run_id: str) -> dict[str, Any]:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    files = total_bytes = 0
    with tarfile.open(tar_path, "r:*") as tf:
        members = [
            m for m in tf.getmembers()
            if (rel := m.name.lstrip("./")) and rel != "." and not Path(rel).is_absolute() and ".." not in Path(rel).parts and Path(rel).parts[0] not in ("seed", "task", ".seed-boot")
        ]
        for m in members:
            if m.isfile():
                files += 1
                total_bytes += m.size
        tf.extractall(out, members=members, filter="data")
    return {"run_id": run_id, "out": str(out), "files": files, "bytes": total_bytes}


async def _wait_healthz(client: Any, url: str, label: str, timeout: float = 120.0) -> dict[str, Any]:
    deadline, last_err = time.monotonic() + timeout, ""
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


def _build_proxy_asgi() -> Any:
    from swarmory.proxy.server import ProxyServer, create_app as create_proxy_asgi

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    return create_proxy_asgi(ProxyServer(
        runs={run_id: (os.environ["SWARMORY_SERVER_URL"], os.environ["SWARMORY_PROXY_AUTH"])}, default_run=run_id,
        subscription=os.environ.get("SWARMORY_SUBSCRIPTION", "0") in ("1", "true", "True"),
        upstream_proxy=os.environ.get("SWARMORY_UPSTREAM_PROXY") or None,
    ))


def run_proxy_main() -> None:
    """In-sandbox entrypoint for the disjoint Modal LLM proxy."""
    import uvicorn

    uvicorn.run(_build_proxy_asgi(), host="0.0.0.0", port=SERVER_PORT, log_level="warning")


async def run_coordinator_main() -> None:
    """In-sandbox entrypoint for the ephemeral Modal coordinator + AsyncLauncher."""
    import uvicorn
    from swarmory.core import Runtime
    from swarmory.launcher import AsyncLauncher
    from swarmory.registry import load_extensions
    from swarmory.sandboxes.harbor import HarborSandbox, bootstrap_task_seed
    from swarmory.server import create_app

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    work_run = Path(os.environ.get("SWARMORY_WORK_DIR", WORK_DIR)) / "runs" / run_id
    config: dict[str, Any] = {**json.loads((work_run / "config.json").read_text(encoding="utf-8")), "run_id": run_id}
    if (work_run / "seed").is_dir():
        config["seed_path"] = str(work_run / "seed")
    if (work_run / "task").is_dir():
        config["task_dir"] = str(work_run / "task")
        if isinstance(config.get("extension"), list):
            config["extension"] = [({**e, "task_dir": config["task_dir"]} if isinstance(e, dict) and e.get("use") == "verify" else e) for e in config["extension"]]
    config.setdefault("sandbox_kind", "modal")

    seed_boot_dir: Path | None = None
    if config.get("task_dir") and not config.get("seed_path") and not config.get("seed_bundle_path") and not (work_run / "store.git").exists() and any(isinstance(e, dict) and e.get("use") == "git" for e in (config.get("extension") or ())):
        seed_boot_dir = work_run / ".seed-boot"
        boot = await bootstrap_task_seed(Path(config["task_dir"]), seed_boot_dir, sandbox_kind="modal")
        if boot.get("bundle_path"):
            config["seed_bundle_path"] = str(boot["bundle_path"])
        elif boot.get("seed_path"):
            config["seed_path"] = str(boot["seed_path"])

    exts, _ = load_extensions(config.get("extension") or [], base_dir=work_run)
    rt = Runtime(work_run, config, {k: os.environ[ev] for k, ev in (("secret", "SWARMORY_SECRET"), ("op", "SWARMORY_OP_TOKEN"), ("view", "SWARMORY_VIEW_TOKEN"), ("proxy", "SWARMORY_PROXY_AUTH"))}, extensions=exts)
    if seed_boot_dir is not None:
        shutil.rmtree(seed_boot_dir, ignore_errors=True)

    app_inst = create_app(rt)
    srv_url = str(config.get("server_url") or os.environ.get("SWARMORY_SERVER_URL") or f"http://127.0.0.1:{SERVER_PORT}").rstrip("/")
    px_url = str(config.get("proxy_url") or os.environ.get("SWARMORY_PROXY_URL") or srv_url).rstrip("/")
    sb = HarborSandbox("modal", task_dir=Path(config["task_dir"]) if config.get("task_dir") else None, sandbox_cfg=dict(config.get("sandbox") or {}), harnesses=[str(a.get("harness") or "") for a in (config.get("agents") or ()) if isinstance(a, dict)])
    timeout_s = float(config.get("seconds") or 600)
    launcher = AsyncLauncher(rt, sb, server_url=srv_url, proxy_url=px_url, run_timeout_seconds=timeout_s)
    app_inst.state.server_runtime.op_callback = launcher.reconcile_op

    srv = uvicorn.Server(uvicorn.Config(app_inst, host="0.0.0.0", port=SERVER_PORT, log_level="warning"))
    tasks = [asyncio.create_task(srv.serve())]
    if os.environ.get("SWARMORY_EMBED_PROXY") == "1":
        os.environ["SWARMORY_SERVER_URL"] = f"http://127.0.0.1:{SERVER_PORT}"
        tasks.append(asyncio.create_task(uvicorn.Server(uvicorn.Config(_build_proxy_asgi(), host="0.0.0.0", port=PROXY_PORT, log_level="warning")).serve()))
    while not srv.started and not tasks[0].done():
        await asyncio.sleep(0.05)
    if tasks[0].done():
        await tasks[0]
    try:
        await launcher.run(timeout_seconds=timeout_s)
    finally:
        await app_inst.state.server_runtime.stop_extensions("completed" if rt.ended else "shutdown")
        with contextlib.suppress(Exception):
            if not rt.log._closed:
                rt.log.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    await asyncio.gather(*tasks)


async def run_modal_swarm(
    cfg: dict[str, Any], *, run_dir: Path, seed_path: Path | None = None, task_dir: Path | None = None,
    brief_text: str | None = None, ext_base_dir: Path | None = None, env: dict[str, str] | None = None,
    subscription: bool = False, upstream_proxy: str | None = None, seconds: float = 600.0,
    app_name: str | None = None, split_proxy: bool = True, keep_remote: bool = False,
    poll_interval: float = 5.0, on_status: Callable[[dict[str, Any]], None] | None = None,
    modal_mod: Any = None, http_client: Any = None,
) -> dict[str, Any]:
    """Run Swarmory inside ephemeral Modal Sandboxes with disjoint secrets and tarball export on exit."""
    import httpx
    from swarmory.proxy.credentials import resolve_codex_auth

    m, host_env, tag = _modal(modal_mod), dict(os.environ if env is None else env), secrets.token_hex(4)
    app_nm, run_dir = app_name or f"swarmory-run-{tag}", Path(run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    run_id = str(cfg.get("run_id") or run_dir.name)
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")

    run_secrets = {k: secrets.token_hex(32 if k == "secret" else 24) for k in ("secret", "op", "view", "proxy")}
    extra_px = [str(s["secret_env"]) for s in (cfg.get("proxy_service") or ()) if isinstance(s, dict) and s.get("secret_env")]
    split = split_disjoint_env({**host_env, "SWARMORY_PROXY_AUTH": run_secrets["proxy"]}, extra_proxy_keys=extra_px)
    server_env = {**split["server"], "SWARMORY_SECRET": run_secrets["secret"], "SWARMORY_OP_TOKEN": run_secrets["op"], "SWARMORY_VIEW_TOKEN": run_secrets["view"], "SWARMORY_PROXY_AUTH": run_secrets["proxy"], "SWARMORY_RUN_ID": run_id, "SWARMORY_MODAL_APP": app_nm}
    if modal_mod is None and "MODAL_TOKEN_ID" not in server_env:
        with contextlib.suppress(Exception):
            if (tid := m.config.config.get("token_id")) and (tsec := m.config.config.get("token_secret")):
                server_env.update(MODAL_TOKEN_ID=str(tid), MODAL_TOKEN_SECRET=str(tsec))

    proxy_env = {**split["proxy"], "SWARMORY_PROXY_AUTH": run_secrets["proxy"], "SWARMORY_RUN_ID": run_id, "SWARMORY_SUBSCRIPTION": "1" if subscription else "0", **({"SWARMORY_UPSTREAM_PROXY": upstream_proxy} if upstream_proxy else {})}
    if subscription and (codex_json := resolve_codex_auth(host_env, allow_default_home=(env is None))[0]):
        proxy_env["CODEX_AUTH_JSON"] = codex_json

    sb_timeout = max(300, int(seconds) + 300)
    app = await _aio(m.App.lookup, app_nm, create_if_missing=True)
    coord_sb = proxy_sb = None
    try:
        coord_env = server_env if split_proxy else {**server_env, **proxy_env, "SWARMORY_EMBED_PROXY": "1"}
        coord_sb = await _aio(
            m.Sandbox.create, "sleep", str(sb_timeout), app=app,
            image=server_image(modal_mod=m, sandbox=dict(cfg.get("sandbox") or {}) or None),
            secrets=[m.Secret.from_dict(coord_env)], encrypted_ports=[SERVER_PORT] if split_proxy else [SERVER_PORT, PROXY_PORT],
            cpu=SERVER_SIZE["cpu"], memory=SERVER_SIZE["memory"], timeout=sb_timeout,
        )
        server_url = await _tunnel_url(coord_sb, SERVER_PORT)
        if split_proxy:
            proxy_sb = await _aio(
                m.Sandbox.create, "python3", "-m", "swarmory.sandboxes.modal_cloud", "proxy", app=app,
                image=proxy_image(modal_mod=m), secrets=[m.Secret.from_dict({**proxy_env, "SWARMORY_SERVER_URL": server_url})],
                encrypted_ports=[SERVER_PORT], cpu=PROXY_SIZE["cpu"], memory=PROXY_SIZE["memory"], timeout=sb_timeout,
            )
            proxy_url = await _tunnel_url(proxy_sb, SERVER_PORT)
        else:
            proxy_url = await _tunnel_url(coord_sb, PROXY_PORT)

        run_cfg = {**cfg, "run_id": run_id, "modal_app": app_nm, "seconds": int(seconds), "server_url": server_url, "proxy_url": proxy_url}
        remote_run = f"{WORK_DIR}/runs/{run_id}"
        with tempfile.TemporaryDirectory(prefix="sw-modal-xfer-") as xfer_d:
            in_tar = Path(xfer_d) / "inputs.tar.gz"
            await asyncio.to_thread(_pack_inputs, in_tar, run_cfg, seed_path, task_dir, brief_text, ext_base_dir)
            await _sb_xfer(coord_sb, in_tar, "/tmp/swarmory-inputs.tar.gz", upload=True)
        await _sb_exec(coord_sb, "sh", "-c", f"mkdir -p {shlex.quote(remote_run)} && tar -xzf /tmp/swarmory-inputs.tar.gz -C {shlex.quote(remote_run)} && rm -f /tmp/swarmory-inputs.tar.gz")
        await _sb_exec(coord_sb, "python3", "-m", "swarmory.sandboxes.modal_cloud", "server", wait=False)

        (run_dir / "live.json").write_text(json.dumps({"run_id": run_id, "app_name": app_nm, "server_url": server_url, "proxy_url": proxy_url, "op_token": run_secrets["op"], "view_token": run_secrets["view"]}, indent=2), encoding="utf-8")
        view_hdr, op_hdr = {"Authorization": f"Bearer {run_secrets['view']}"}, {"Authorization": f"Bearer {run_secrets['op']}"}
        async with contextlib.AsyncExitStack() as stack:
            client = http_client if http_client is not None else await stack.enter_async_context(httpx.AsyncClient(timeout=30.0))
            await _wait_healthz(client, server_url, "server")
            await _wait_healthz(client, proxy_url, "proxy")
            print(f"{run_id} live app={app_nm} server={server_url}", file=sys.stderr, flush=True)
            deadline, stop_reason = time.monotonic() + float(seconds) + 30.0, "timeout"
            while time.monotonic() < deadline:
                await asyncio.sleep(poll_interval)
                try:
                    st_r = await client.get(f"{server_url}/api/status", headers=view_hdr)
                except Exception as exc:
                    logger.warning("Modal status poll error: %s", exc)
                    continue
                if st_r.status_code == 200:
                    st = st_r.json()
                    if on_status is not None:
                        on_status(st)
                    if st.get("ended"):
                        stop_reason = "completed"
                        break
            try:
                await client.post(f"{server_url}/op", headers=op_hdr, json={"action": "stop", "key": f"modal-stop-{tag}", "reason": stop_reason})
                end_wait, step = time.monotonic() + (180.0 if modal_mod is None else 2.0), (2.0 if modal_mod is None else max(0.01, poll_interval))
                while time.monotonic() < end_wait:
                    hr = await client.get(f"{server_url}/healthz", timeout=15.0)
                    if hr.status_code == 200 and hr.json().get("stop_done") is True:
                        break
                    await asyncio.sleep(step)
            except Exception as exc:
                logger.warning("Modal graceful stop wait failed: %s", exc)

        await _sb_exec(coord_sb, "tar", "-czf", "/tmp/swarmory-export.tar.gz", "--exclude=./seed", "--exclude=./task", "--exclude=./.seed-boot", "-C", remote_run, ".")
        with tempfile.TemporaryDirectory(prefix="sw-modal-exp-") as exp_d:
            out_tar = Path(exp_d) / "export.tar.gz"
            await _sb_xfer(coord_sb, out_tar, "/tmp/swarmory-export.tar.gz", upload=False)
            exp = await asyncio.to_thread(_extract_export, out_tar, run_dir, run_id)
        return {"run_id": run_id, "app_name": app_nm, "server_url": server_url, "proxy_url": proxy_url, "export": exp}
    finally:
        with contextlib.suppress(OSError):
            (run_dir / "live.json").unlink(missing_ok=True)
        if not keep_remote:
            for sb in (proxy_sb, coord_sb):
                if sb is not None:
                    with contextlib.suppress(Exception):
                        await _aio(sb.terminate)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "proxy":
        run_proxy_main()
    elif mode == "server":
        asyncio.run(run_coordinator_main())
    else:
        raise SystemExit("usage: python3 -m swarmory.sandboxes.modal_cloud <proxy|server>")

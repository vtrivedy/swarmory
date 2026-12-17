"""Ephemeral Modal Sandbox control plane with disjoint coordinator and proxy secrets."""
from __future__ import annotations

import asyncio, contextlib, inspect, json, logging, os, re, secrets, shlex, shutil, sys, tarfile, tempfile, time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable

from swarmory.client import write_live_meta
from swarmory.proxy.credentials import ROUTES, resolve_codex_auth

from .harbor import CLI_SHIM_CMD, CODE_DIR, PACKAGE_DIR

logger = logging.getLogger(__name__)
DEFAULT_APP_NAME, WORK_DIR, SERVER_PORT = "swarmory", "/tmp/swarmory-work", 8000
SERVER_SIZE, PROXY_SIZE = {"cpu": (1.0, 2.0), "memory": (2048, 4096)}, {"cpu": (0.5, 2.0), "memory": (512, 1024)}
PROXY_EXACT_KEYS = frozenset({"SWARMORY_PROXY_AUTH", "SWARMORY_UPSTREAM_PROXY_KEY", "SWARMORY_MAX_OAUTH_AGENTS",
                             *(k for r in ROUTES for k in (*r.env_keys, r.login_var, r.upstream_env) if k)})
SERVER_EXACT_KEYS = frozenset({"SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_PROXY_AUTH", "MODAL_ENVIRONMENT", "MODAL_IMAGE_BUILDER_VERSION", "SWARMORY_MODAL_APP"})
_SKIP_DIRS, _PKG_RE = frozenset({".git", "__pycache__", "runs", ".venv", "venv", "node_modules"}), re.compile(r"^\s*([A-Za-z0-9._-]+)")
_BASE_PIP = ("starlette>=0.40", "uvicorn>=0.30", "httpx>=0.27")


def split_disjoint_env(env: dict[str, str], *, extra_proxy_keys: Iterable[str] = ()) -> dict[str, dict[str, str]]:
    """Partition environment into disjoint proxy (LLM/OAuth) and server (master/Modal) dicts."""
    extra, proxy_env, server_env = {k.upper() for k in extra_proxy_keys}, {}, {}
    for k, v in env.items():
        ku = k.upper()
        if ku == "SWARMORY_PROXY_AUTH": proxy_env[k] = server_env[k] = v
        elif ku in SERVER_EXACT_KEYS or ku.startswith(("MODAL_TOKEN_", "MODAL_SECRET_")): server_env[k] = v
        elif ku in PROXY_EXACT_KEYS or ku in extra: proxy_env[k] = v
    return {"proxy": proxy_env, "server": server_env}


def _bake_image(modal_mod: Any, apt: tuple[str, ...], pip: Iterable[str], package_dir: Path | None = None) -> Any:
    m, pkg = (modal_mod if modal_mod is not None else __import__("modal")), (Path(package_dir) if package_dir else PACKAGE_DIR)
    img = m.Image.debian_slim(python_version="3.12").apt_install(*apt).pip_install(*pip).add_local_dir(str(pkg), f"{CODE_DIR}/swarmory", copy=True, ignore=["**/__pycache__", "**/*.pyc", "**/*.pyo"])
    return img.run_commands(CLI_SHIM_CMD).env({"PYTHONPATH": CODE_DIR})


def server_image(package_dir: Path | None = None, modal_mod: Any = None, *, sandbox: dict[str, Any] | None = None) -> Any:
    extra_pip = [str(p) for p in ((sandbox or {}).get("pip") or ()) if str(p).strip()]
    norm = lambda s: re.sub(r"[-_.]+", "-", m_.group(1).lower()) if (m_ := _PKG_RE.match(s)) else ""
    base = [s for s in (*_BASE_PIP, "harbor[modal]>=0.27.0") if norm(s) not in {norm(p) for p in extra_pip}]
    return _bake_image(modal_mod, ("git", "ca-certificates", "procps"), (*base, *extra_pip), package_dir)


def proxy_image(package_dir: Path | None = None, modal_mod: Any = None) -> Any:
    return _bake_image(modal_mod, ("ca-certificates",), _BASE_PIP, package_dir)


async def _aio(fn: Any, *args: Any, **kwargs: Any) -> Any:
    res = (fn.aio if hasattr(fn, "aio") else fn)(*args, **kwargs)
    return await res if inspect.isawaitable(res) else res


async def _tunnel_url(sb: Any) -> str:
    return str((await _aio(sb.tunnels) if (hasattr(sb.tunnels, "aio") or callable(sb.tunnels)) else sb.tunnels)[SERVER_PORT].url).rstrip("/")


async def _sb_xfer(sb: Any, local: Path, remote: str, *, upload: bool) -> None:
    if (meth := getattr(getattr(sb, "filesystem", None), "copy_from_local" if upload else "copy_to_local", None)) is not None:
        await _aio(meth, *((local, remote) if upload else (remote, local)))
        return
    fh = await _aio(sb.open, remote, "wb" if upload else "rb")
    try:
        if upload: await _aio(fh.write, local.read_bytes())
        else: local.write_bytes(d if isinstance(d := await _aio(fh.read), (bytes, bytearray)) else str(d).encode("utf-8"))
    finally:
        if hasattr(fh, "close"): await _aio(fh.close)


async def _sb_exec(sb: Any, *cmd: str, wait: bool = True) -> Any:
    proc = await _aio(sb.exec, *cmd)
    if wait and hasattr(proc, "wait") and (rc := await _aio(proc.wait)) not in (0, None):
        err = await _aio(proc.stderr.read) if hasattr(proc, "stderr") else ""
        raise RuntimeError(f"sandbox exec {' '.join(cmd)} failed (rc={rc}): {err.decode('utf-8', 'replace') if isinstance(err, bytes) else err}")
    return proc


def _pack_inputs(dest_tar: Path, cfg: dict[str, Any], seed_path: Path | None, task_dir: Path | None, brief_text: str | None, ext_base_dir: Path | None = None) -> None:
    from swarmory.run import _bundle_local_extensions
    with tempfile.TemporaryDirectory(prefix="sw-modal-in-") as td, tarfile.open(dest_tar, "w:gz") as tf:
        tmp = Path(td)
        rewritten = _bundle_local_extensions(tmp, list(cfg.get("extension") or ()), ext_base_dir, strict=True)
        for name, text in (("config.json", json.dumps({**cfg, "extension": rewritten}, indent=2)), *((("instruction.md", brief_text),) if brief_text is not None else ())):
            (tmp / name).write_text(text, encoding="utf-8")
            tf.add(tmp / name, arcname=name)
        for src, prefix in ((tmp / "ext", "ext"), (seed_path and Path(seed_path), "seed"), (task_dir and Path(task_dir), "task")):
            if not (src and src.is_dir()): continue
            base = src.resolve()
            for cur, dirs, files in os.walk(base, followlinks=False):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
                for p in (Path(cur) / f for f in sorted(files)):
                    if p.is_file() and (not p.is_symlink() or (p.resolve(strict=False).is_relative_to(base) and p.resolve(strict=False).is_file())):
                        tf.add(p, arcname=f"{prefix}/{p.relative_to(base).as_posix()}", recursive=False)


def _extract_export(tar_path: Path, out_dir: Path, run_id: str) -> dict[str, Any]:
    (out := Path(out_dir).resolve()).mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "r:*") as tf:
        members = [m for m in tf.getmembers() if (rel := m.name.lstrip("./")) and rel != "." and not Path(rel).is_absolute() and ".." not in Path(rel).parts and Path(rel).parts[0] not in ("seed", "task", ".seed-boot")]
        tf.extractall(out, members=members, filter="data")
    return {"run_id": run_id, "out": str(out), "files": sum(m.isfile() for m in members), "bytes": sum(m.size for m in members if m.isfile())}


async def _wait_healthz(client: Any, url: str, label: str, timeout: float = 120.0) -> dict[str, Any]:
    deadline, last_err = time.monotonic() + timeout, ""
    while time.monotonic() < deadline:
        try:
            r = await client.get(f"{url}/healthz", timeout=15.0)
            if r.status_code == 200: return r.json()
            last_err = f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as exc: last_err = str(exc)
        await asyncio.sleep(2.0)
    raise RuntimeError(f"{label} failed /healthz within {timeout}s: {last_err}")


def run_proxy_main() -> None:
    """In-sandbox entrypoint for the disjoint Modal LLM proxy."""
    import uvicorn
    from swarmory.proxy.server import ProxyServer, create_app
    rid = os.environ.get("SWARMORY_RUN_ID", "default")
    uvicorn.run(create_app(ProxyServer(
        runs={rid: (os.environ["SWARMORY_SERVER_URL"], os.environ["SWARMORY_PROXY_AUTH"])}, default_run=rid,
        subscription=os.environ.get("SWARMORY_SUBSCRIPTION", "0") in ("1", "true", "True"),
        upstream_proxy=os.environ.get("SWARMORY_UPSTREAM_PROXY") or None,
    )), host="0.0.0.0", port=SERVER_PORT, log_level="warning")


async def _pull_tar(sb: Any, remote_tar: str, out_dir: Path, run_id: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="sw-modal-exp-") as exp_d:
        await _sb_xfer(sb, local_tar := Path(exp_d) / "out.tar.gz", remote_tar, upload=False)
        return await asyncio.to_thread(_extract_export, local_tar, out_dir, run_id)


async def run_coordinator_main() -> None:
    """In-sandbox entrypoint for the ephemeral Modal coordinator + AsyncLauncher."""
    import uvicorn
    from swarmory.core import Runtime
    from swarmory.launcher import AsyncLauncher, bind_roster_validation
    from swarmory.config import has_git
    from swarmory.registry import load_extensions
    from swarmory.sandboxes.harbor import HarborSandbox, bootstrap_task_seed
    from swarmory.server import create_app

    run_id = os.environ.get("SWARMORY_RUN_ID", "default")
    work_run = Path(os.environ.get("SWARMORY_WORK_DIR", WORK_DIR)) / "runs" / run_id
    config: dict[str, Any] = {**json.loads((work_run / "config.json").read_text(encoding="utf-8")), "run_id": run_id}
    if (work_run / "seed").is_dir(): config["seed_path"] = str(work_run / "seed")
    if (work_run / "task").is_dir():
        config["task_dir"] = str(work_run / "task")
        if isinstance(config.get("extension"), list): config["extension"] = [({**e, "task_dir": config["task_dir"]} if isinstance(e, dict) and e.get("use") == "verify" else e) for e in config["extension"]]
    config.setdefault("sandbox_kind", "modal")
    seed_boot_dir: Path | None = None
    try:
        if config.get("task_dir") and not config.get("seed_path") and not config.get("seed_bundle_path") and not (work_run / "store.git").exists() and has_git(config):
            boot = await bootstrap_task_seed(Path(config["task_dir"]), seed_boot_dir := work_run / ".seed-boot", sandbox_kind="modal")
            for k in ("bundle_path", "seed_path"):
                if boot.get(k): config["seed_bundle_path" if k == "bundle_path" else "seed_path"] = str(boot[k]); break
        exts, _ = load_extensions(config.get("extension", []), base_dir=work_run)
        rt = Runtime(work_run, config, {k: os.environ[ev] for k, ev in (("secret", "SWARMORY_SECRET"), ("op", "SWARMORY_OP_TOKEN"), ("view", "SWARMORY_VIEW_TOKEN"), ("proxy", "SWARMORY_PROXY_AUTH"))}, extensions=exts)
        bind_roster_validation(rt, sandbox_kind="modal", env=os.environ,
                               proxy_routes=json.loads(os.environ.get("SWARMORY_PROXY_ROUTES", "{}")))
        proxy = None
        if os.environ.get("SWARMORY_EMBED_PROXY") == "1":
            from swarmory.proxy.server import InProcessMeter, ProxyServer
            proxy = ProxyServer(meter=InProcessMeter(rt), default_run=run_id, subscription=os.environ.get("SWARMORY_SUBSCRIPTION", "0") in ("1", "true", "True"),
                                upstream_proxy=os.environ.get("SWARMORY_UPSTREAM_PROXY") or None, record_llm_dir=(work_run / "llm_calls") if os.environ.get("SWARMORY_RECORD_LLM") == "1" else None)
        app_inst, timeout_s = create_app(rt, proxy=proxy), float(config.get("seconds") or 600)
        srv_url = str(config.get("server_url") or os.environ.get("SWARMORY_SERVER_URL") or f"http://127.0.0.1:{SERVER_PORT}").rstrip("/")
        px_url = str(config.get("proxy_url") or os.environ.get("SWARMORY_PROXY_URL") or srv_url).rstrip("/")
        sb = HarborSandbox("modal", task_dir=Path(config["task_dir"]) if config.get("task_dir") else None, sandbox_cfg=dict(config.get("sandbox") or {}), harnesses=[str(a.get("harness") or "") for a in (config.get("agents") or ()) if isinstance(a, dict)])
        launcher = AsyncLauncher(rt, sb, server_url=srv_url, proxy_url=px_url, run_timeout_seconds=timeout_s)
        app_inst.state.server_runtime.op_callback = launcher.reconcile_op
        srv = uvicorn.Server(uvicorn.Config(app_inst, host="0.0.0.0", port=SERVER_PORT, log_level="warning"))
        srv_task = asyncio.create_task(srv.serve())
        while not srv.started and not srv_task.done(): await asyncio.sleep(0.05)
        try:
            if srv_task.done():
                await srv_task
                raise RuntimeError("coordinator exited during startup")
            await launcher.run(timeout_seconds=timeout_s)
        finally:
            srv.should_exit = True  # Stop Uvicorn first so lifespan flushes commits, stops extensions, and closes proxy/traces.
            await asyncio.gather(srv_task, return_exceptions=True)
            with contextlib.suppress(Exception):
                with rt.log.lock:
                    if not rt.log._closed: rt.log.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            with contextlib.suppress(Exception): rt.close()
        if rt.failed:
            raise RuntimeError(f"run failed: {rt.end_reason}")
    finally:
        if seed_boot_dir is not None: shutil.rmtree(seed_boot_dir, ignore_errors=True)


async def run_modal_swarm(
    cfg: dict[str, Any], *, run_dir: Path, seed_path: Path | None = None, task_dir: Path | None = None,
    brief_text: str | None = None, ext_base_dir: Path | None = None, env: dict[str, str] | None = None,
    subscription: bool = False, upstream_proxy: str | None = None, record_llm: bool = False, seconds: float = 600.0,
    app_name: str | None = None, split_proxy: bool = True, keep_remote: bool = False, poll_interval: float = 5.0,
    on_status: Callable[[dict[str, Any]], None] | None = None, modal_mod: Any = None, http_client: Any = None,
) -> dict[str, Any]:
    """Run Swarmory inside ephemeral Modal Sandboxes with disjoint secrets and tarball export on exit."""
    import httpx

    m, host_env, tag = (modal_mod if modal_mod is not None else __import__("modal")), dict(os.environ if env is None else env), secrets.token_hex(4)
    app_nm, run_dir = app_name or f"swarmory-run-{tag}", Path(run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    if not (run_id := str(cfg.get("run_id") or run_dir.name)) or "/" in run_id or "\\" in run_id or ".." in run_id: raise ValueError(f"invalid run_id: {run_id!r}")
    sec = {k: secrets.token_hex(32 if k == "secret" else 24) for k in ("secret", "op", "view", "proxy")}
    split = split_disjoint_env({**host_env, "SWARMORY_PROXY_AUTH": sec["proxy"]})
    server_env = {**split["server"], "SWARMORY_SECRET": sec["secret"], "SWARMORY_OP_TOKEN": sec["op"], "SWARMORY_VIEW_TOKEN": sec["view"], "SWARMORY_PROXY_AUTH": sec["proxy"], "SWARMORY_RUN_ID": run_id, "SWARMORY_MODAL_APP": app_nm}
    if modal_mod is None and "MODAL_TOKEN_ID" not in server_env:
        with contextlib.suppress(Exception):
            if (tid := m.config.config.get("token_id")) and (tsec := m.config.config.get("token_secret")): server_env.update(MODAL_TOKEN_ID=str(tid), MODAL_TOKEN_SECRET=str(tsec))
    if "MODAL_IMAGE_BUILDER_VERSION" not in server_env:
        ibv = None
        if modal_mod is None:
            with contextlib.suppress(Exception):
                ibv = m.config.config.get("image_builder_version")
        server_env["MODAL_IMAGE_BUILDER_VERSION"] = str(ibv or "2025.06")
    proxy_env = {**split["proxy"], "SWARMORY_PROXY_AUTH": sec["proxy"], "SWARMORY_RUN_ID": run_id, "SWARMORY_SUBSCRIPTION": "1" if subscription else "0", **({"SWARMORY_UPSTREAM_PROXY": upstream_proxy} if upstream_proxy else {}), **({"SWARMORY_RECORD_LLM_DIR": "/tmp/swarmory-llm-calls"} if (record_llm and split_proxy) else {})}
    if subscription and (codex_json := resolve_codex_auth(host_env, allow_default_home=(env is None), require_tokens=True)[0]): proxy_env["CODEX_AUTH_JSON"] = codex_json
    modes: dict[str, str] = {}
    for route in ROUTES:
        if upstream_proxy and route.name == "openai":
            modes[route.name] = "self_hosted"
        elif subscription and route.login_var:
            if proxy_env.get(route.login_var):
                modes[route.name] = "oauth"
        elif any(proxy_env.get(key) for key in route.env_keys):
            modes[route.name] = "api"
    server_env["SWARMORY_PROXY_ROUTES"] = json.dumps(modes)
    if limit := proxy_env.get("SWARMORY_MAX_OAUTH_AGENTS"):
        server_env["SWARMORY_MAX_OAUTH_AGENTS"] = limit
    sb_timeout, app, coord_sb, proxy_sb = max(300, int(seconds) + 300), await _aio(m.App.lookup, app_nm, create_if_missing=True), None, None
    try:
        coord_env = server_env if split_proxy else {**server_env, **proxy_env, "SWARMORY_EMBED_PROXY": "1", **({"SWARMORY_RECORD_LLM": "1"} if record_llm else {})}
        coord_sb = await _aio(m.Sandbox.create, "sleep", str(sb_timeout), app=app, image=server_image(modal_mod=m, sandbox=dict(cfg.get("sandbox") or {}) or None), secrets=[m.Secret.from_dict(coord_env)], encrypted_ports=[SERVER_PORT], timeout=sb_timeout, **SERVER_SIZE)
        server_url = await _tunnel_url(coord_sb)
        proxy_sb = await _aio(m.Sandbox.create, "python3", "-m", "swarmory.sandboxes.modal_cloud", "proxy", app=app, image=proxy_image(modal_mod=m), secrets=[m.Secret.from_dict({**proxy_env, "SWARMORY_SERVER_URL": server_url})], encrypted_ports=[SERVER_PORT], timeout=sb_timeout, **PROXY_SIZE) if split_proxy else None
        proxy_url = await _tunnel_url(proxy_sb) if proxy_sb is not None else server_url
        run_cfg, remote_run = {**cfg, "run_id": run_id, "modal_app": app_nm, "seconds": int(seconds), "server_url": server_url, "proxy_url": proxy_url}, f"{WORK_DIR}/runs/{run_id}"
        with tempfile.TemporaryDirectory(prefix="sw-modal-xfer-") as td:
            await asyncio.to_thread(_pack_inputs, in_tar := Path(td) / "inputs.tar.gz", run_cfg, seed_path, task_dir, brief_text, ext_base_dir)
            await _sb_xfer(coord_sb, in_tar, "/tmp/swarmory-inputs.tar.gz", upload=True)
        await _sb_exec(coord_sb, "sh", "-c", f"mkdir -p {shlex.quote(remote_run)} && tar -xzf /tmp/swarmory-inputs.tar.gz -C {shlex.quote(remote_run)} && rm -f /tmp/swarmory-inputs.tar.gz")
        coord_proc = await _sb_exec(coord_sb, "python3", "-m", "swarmory.sandboxes.modal_cloud", "server", wait=False)
        write_live_meta(run_dir, run_id=run_id, app_name=app_nm, server_url=server_url,
                        proxy_url=proxy_url, op_token=sec["op"], view_token=sec["view"])
        view_hdr, op_hdr = {"Authorization": f"Bearer {sec['view']}"}, {"Authorization": f"Bearer {sec['op']}"}
        async with contextlib.AsyncExitStack() as stack:
            client = http_client if http_client is not None else await stack.enter_async_context(httpx.AsyncClient(timeout=30.0))
            await _wait_healthz(client, server_url, "server")
            if split_proxy: await _wait_healthz(client, proxy_url, "proxy")
            print(f"{run_id} live app={app_nm} server={server_url}", file=sys.stderr, flush=True)
            deadline = time.monotonic() + float(seconds) + 30.0
            poll_fn = getattr(coord_proc, "poll", None)
            exit_code = None
            stop_reason = "timeout"
            while time.monotonic() < deadline:
                if poll_fn is not None:
                    exit_code = await _aio(poll_fn)
                    if exit_code is not None:
                        break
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
                        stop_reason = st.get("end_reason") or "completed"
                        break
            if exit_code is None:
                with contextlib.suppress(Exception):
                    await client.post(f"{server_url}/op", headers=op_hdr, json={"action": "stop", "key": f"modal-stop-{tag}", "reason": stop_reason})
        if hasattr(coord_proc, "wait"):
            # Do not export an active SQLite writer. A nonzero exit still
            # has a useful log and artifacts, so propagate it after export.
            result = await asyncio.wait_for(_aio(coord_proc.wait), timeout=180.0 if modal_mod is None else 5.0)
            if exit_code is None:
                exit_code = result
            if exit_code and hasattr(coord_proc, "stderr"):
                with contextlib.suppress(Exception):
                    err_txt = await _aio(coord_proc.stderr.read)
                    if isinstance(err_txt, bytes):
                        err_txt = err_txt.decode("utf-8", "replace")
                    if err_txt and err_txt.strip():
                        print(f"modal coordinator stderr:\n{err_txt[-2000:]}", file=sys.stderr, flush=True)
        await _sb_exec(coord_sb, "tar", "-czf", "/tmp/swarmory-export.tar.gz", "--exclude=./seed", "--exclude=./task", "--exclude=./.seed-boot", "-C", remote_run, ".")
        exp = await _pull_tar(coord_sb, "/tmp/swarmory-export.tar.gz", run_dir, run_id)
        if record_llm and proxy_sb is not None:
            with contextlib.suppress(Exception):
                await _sb_exec(proxy_sb, "sh", "-c", "mkdir -p /tmp/swarmory-llm-calls && tar -czf /tmp/swarmory-llm.tar.gz -C /tmp/swarmory-llm-calls .")
                await _pull_tar(proxy_sb, "/tmp/swarmory-llm.tar.gz", run_dir / "llm_calls", run_id)
        return {"run_id": run_id, "app_name": app_nm, "server_url": server_url, "proxy_url": proxy_url, "export": exp, "exit_code": exit_code}
    finally:
        with contextlib.suppress(OSError): (run_dir / "live.json").unlink(missing_ok=True)
        for sb in (filter(None, (proxy_sb, coord_sb)) if not keep_remote else ()):
            with contextlib.suppress(Exception): await _aio(sb.terminate)


if __name__ == "__main__":
    m_arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if m_arg == "proxy": run_proxy_main()
    elif m_arg == "server": asyncio.run(run_coordinator_main())
    else: raise SystemExit("usage: python3 -m swarmory.sandboxes.modal_cloud <proxy|server>")

"""One launch path for the CLI, MCP and embedded Python callers."""
from __future__ import annotations

from dataclasses import dataclass, fields
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any, NamedTuple


@dataclass(kw_only=True)
class RunOptions:
    path: str | None = None
    goal: str | None = None
    config: str | None = None
    agents: str | None = None
    kit: str = "team"
    plugins: str | list[Any] | None = None
    delivery: str | None = None
    no_web: bool = False
    budget: float | str | None = None
    seconds: int | None = None
    sandbox: str = "local"
    container_mode: str | None = None
    server_url: str | None = None
    proxy_url: str | None = None
    subscription: bool = False
    max_oauth_agents: int | str | None = None
    upstream_proxy: str | None = None
    record_llm: bool = True
    stop_when_idle: bool | None = None
    strip_agent_docs: bool = False
    out: str = "runs"

    @classmethod
    def from_cli(cls, args: Any) -> RunOptions:
        return cls(**{f.name: getattr(args, f.name) for f in fields(cls)})

    def __post_init__(self) -> None:
        for option in ("no_web", "record_llm", "subscription", "strip_agent_docs"):
            if type(getattr(self, option)) is not bool:
                raise ValueError(f"{option} must be a boolean")
        if self.stop_when_idle is not None and type(self.stop_when_idle) is not bool:
            raise ValueError("stop_when_idle must be a boolean")
        if not isinstance(self.out, str) or not self.out.strip():
            raise ValueError("out must be a directory path")
        if self.config and self.agents:
            raise ValueError("error: specify only one roster, --config or --agents")
        if not self.config and not self.agents:
            if self.path:
                path = Path(self.path).expanduser()
                candidate = (path if path.is_dir() else path.parent) / "swarmory.toml"
                if candidate.is_file():
                    self.config = str(candidate.resolve())
            if not self.config:
                raise ValueError("specify --config, --agents or a directory containing swarmory.toml")
        if self.seconds is not None and (type(self.seconds) is not int or self.seconds <= 0):
            raise ValueError("error: --seconds must be a positive integer")


class PreparedRun(NamedTuple):
    config: dict[str, Any]
    folder: Path
    seed: Path | None
    task: Path | None
    brief: str | None
    staged_seed: Path | None


def new_run_id() -> str:
    return f"run-{secrets.token_hex(6)}"


_SEED_SKIP_DIRS = frozenset({".git", "__pycache__", "runs", ".venv"})
_HARBOR_TOP_SKIP = frozenset({"environment", "tests", "solution", "steps", "task.toml", "instruction.md", "swarmory.toml"})
_AGENT_DOC_NAMES = frozenset({"AGENTS.MD", "CLAUDE.MD", "GEMINI.MD"})
_ENV_SAFE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
_CONFIG_HASH_EPHEMERAL_KEYS = frozenset({"run_id", "task_dir", "project_dir", "config_hash", "modal_app", "proxy_url", "server_url", "seed_path", "seed_bundle_path"})
_VERIFY_META_KEYS = frozenset({"live_feedback", "metric", "better", "min_improvement", "frozen", "timeout", "verifier_env", "task_name"})


def _canonical_hash_design(cfg: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in cfg.items() if k not in _CONFIG_HASH_EPHEMERAL_KEYS}


def _is_stripped_seed_file(name: str, *, strip_agent_docs: bool = False) -> bool:
    low = name.lower()
    if low in _ENV_SAFE_NAMES:
        return False
    return low == ".env" or low.startswith(".env.") or low.endswith((".pem", ".key")) or (strip_agent_docs and name.upper() in _AGENT_DOC_NAMES)


def _copy_seed_entry(fp: Path, dst_fp: Path, src_resolved: Path, *, strip_agent_docs: bool) -> None:
    import shutil

    if fp.is_symlink():
        tgt = fp.resolve(strict=False)
        if not tgt.is_relative_to(src_resolved) or not tgt.exists() or _is_stripped_seed_file(tgt.name, strip_agent_docs=strip_agent_docs):
            return
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        if dst_fp.exists() or dst_fp.is_symlink():
            dst_fp.unlink()
        os.symlink(os.readlink(fp), dst_fp)
    elif fp.is_file():
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fp, dst_fp)


def _copy_seed_tree(src_root: Path, dst_root: Path, *, strip_agent_docs: bool = False, skip_top: frozenset[str] = frozenset()) -> None:
    """Copy a seed repository while stripping secrets, out-of-tree symlinks, and optional top-level task dirs."""
    import subprocess

    src_resolved = src_root.resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    if (src_resolved / ".git").exists():
        proc = subprocess.run(["git", "-C", str(src_resolved), "ls-files", "-z", "--cached", "--others", "--exclude-standard"], capture_output=True)
        if proc.returncode == 0:
            for raw_rel in proc.stdout.split(b"\x00"):
                if not raw_rel:
                    continue
                rel_p = Path(raw_rel.decode("utf-8", errors="surrogateescape"))
                if (
                    rel_p.is_absolute() or ".." in rel_p.parts or ".git" in rel_p.parts
                    or (rel_p.parts and rel_p.parts[0] in skip_top)
                    or _is_stripped_seed_file(rel_p.name, strip_agent_docs=strip_agent_docs)
                ):
                    continue
                fp = src_resolved / rel_p
                if (fp.exists() or fp.is_symlink()) and not (fp.is_dir() and not fp.is_symlink()):
                    _copy_seed_entry(fp, dst_root / rel_p, src_resolved, strip_agent_docs=strip_agent_docs)
            return
    for cur_dir, dirs, files in os.walk(src_resolved, followlinks=False):
        cur_path = Path(cur_dir)
        at_root = cur_path == src_resolved
        target_dir = dst_root / cur_path.relative_to(src_resolved)
        target_dir.mkdir(parents=True, exist_ok=True)
        keep_dirs: list[str] = []
        for d in dirs:
            if d in _SEED_SKIP_DIRS or (at_root and d in skip_top):
                continue
            dp = cur_path / d
            if dp.is_symlink():
                _copy_seed_entry(dp, target_dir / d, src_resolved, strip_agent_docs=strip_agent_docs)
            else:
                keep_dirs.append(d)
        dirs[:] = keep_dirs
        for fname in files:
            if (at_root and fname in skip_top) or _is_stripped_seed_file(fname, strip_agent_docs=strip_agent_docs):
                continue
            _copy_seed_entry(cur_path / fname, target_dir / fname, src_resolved, strip_agent_docs=strip_agent_docs)


def prepare_run_config(args: RunOptions, *, run_id: str | None = None) -> PreparedRun:
    import re
    import tempfile
    from swarmory.config import CONTAINER_MODES, KITS_DIR, has_git, load_design, parse_agents_spec
    from swarmory.verifier import has_harbor_env, has_harbor_verifier, is_harbor_task, read_harbor_instruction, read_swarmory_metadata

    if args.config:
        cfg_p = Path(args.config).expanduser()
        if cfg_p.is_dir():
            cfg_p = cfg_p / "swarmory.toml"
        if args.delivery is not None:
            import tomllib
            raw_txt = cfg_p.read_text(encoding="utf-8")
            raw_data = json.loads(raw_txt) if cfg_p.suffix.lower() == ".json" else tomllib.loads(raw_txt)
            raw_data["delivery"] = args.delivery
            raw_data.pop("midturn_inbox", None)
            design = load_design(raw_data, kits_dir=KITS_DIR)
        else:
            design = load_design(cfg_p, kits_dir=KITS_DIR)
    else:
        raw_spec = parse_agents_spec(args.agents, kit=args.kit, plugins=args.plugins)
        if args.delivery is not None:
            raw_spec["delivery"] = args.delivery
        design = load_design(raw_spec, kits_dir=KITS_DIR)
    if args.container_mode is not None:
        cm = str(args.container_mode).strip()
        if cm not in CONTAINER_MODES:
            raise ValueError(f"error: invalid --container-mode {args.container_mode!r} (expected 'separate-container' or 'shared-container')")
        design["sandbox"] = {**(design.get("sandbox") or {}), "container_mode": cm}
    if args.no_web:
        design["no_web"] = True
    if args.stop_when_idle is not None:
        design["stop_when_idle"] = args.stop_when_idle
    if args.budget is not None:
        raw_b = str(args.budget).strip().lower()
        if raw_b in ("none", "null", "off", "uncapped", "unlimited"):
            if isinstance(design.get("budget"), dict):
                design["budget"].pop("usd", None)
        else:
            try: design.setdefault("budget", {})["usd"] = float(raw_b)
            except ValueError: raise ValueError(f"error: invalid --budget value {args.budget!r} (expected float or 'none')") from None
    from swarmory.config import validate_budget
    validate_budget(design.get("budget", {}))
    run_id = run_id or new_run_id()
    if not re.fullmatch(r"run-[0-9a-f]{12}", run_id):
        raise ValueError("invalid run ID")
    run_dir = Path(args.out).expanduser().resolve() / run_id

    mission_dir = task_dir = seed_src = None
    skip_top: frozenset[str] = frozenset()
    sw_meta: dict[str, Any] = {}
    if args.path:
        pp = Path(args.path).expanduser().resolve()
        if not pp.exists(): raise ValueError(f"error: path not found: {pp}")
        if pp.is_dir():
            mission_dir = pp
            has_task_toml, has_env = is_harbor_task(pp), has_harbor_env(pp)
            if has_task_toml or has_env:
                task_dir = pp
            if has_task_toml:
                sw_meta = read_swarmory_metadata(pp)
            skip_top = _HARBOR_TOP_SKIP if has_task_toml else (frozenset({"environment", "instruction.md", "swarmory.toml"}) if has_env else frozenset({"instruction.md", "swarmory.toml"}))
            host_ws = pp / "environment" / "workspace"
            if host_ws.is_dir():
                seed_src = host_ws
            elif not has_env or (not has_task_toml and any(c.name not in (skip_top | _SEED_SKIP_DIRS | {".DS_Store"}) for c in pp.iterdir())):
                seed_src = pp
            else:
                seed_src = None

    brief_text: str | None = None
    if args.goal:
        gstr = str(args.goal)
        try: is_goal_file = "\n" not in gstr and len(gstr) <= 240 and Path(gstr).is_file()
        except OSError: is_goal_file = False
        brief_text = Path(gstr).read_text(encoding="utf-8") if is_goal_file else (gstr.rstrip() + "\n")
    elif mission_dir is not None and (instr := read_harbor_instruction(mission_dir)).strip():
        brief_text = instr.rstrip() + "\n"
    elif seed_src is not None and seed_src != mission_dir and (instr := read_harbor_instruction(seed_src)).strip():
        brief_text = instr.rstrip() + "\n"
    cli_seconds = args.seconds
    eff_seconds = cli_seconds if cli_seconds is not None else ((design.get("budget") or {}).get("seconds") or 300)
    cfg: dict[str, Any] = {**design, "run_id": run_id, "sandbox_kind": args.sandbox, "seconds": eff_seconds, "record_llm": bool(args.record_llm)}
    if (raw_mo := args.max_oauth_agents) is not None:
        s_mo = str(raw_mo).strip().lower()
        try:
            mo_val = 0 if s_mo in ("none", "unlimited", "off", "inf") else int(s_mo)
        except ValueError:
            raise ValueError("invalid --max-oauth-agents: expected non-negative int or 'none'") from None
        if mo_val < 0:
            raise ValueError("invalid --max-oauth-agents: expected non-negative int or 'none'")
        cfg["limits"] = {**(cfg.get("limits") or {}), "max_oauth_agents": mo_val}
    if cli_seconds is not None and isinstance(cfg.get("budget"), dict) and "seconds" in cfg["budget"]:
        cfg["budget"] = {**cfg["budget"], "seconds": eff_seconds}
    if brief_text is not None:
        cfg["brief"] = brief_text
    if task_dir is not None:
        cfg["task_dir"] = str(task_dir)
    if (cfg.get("sandbox") or {}).get("shared_workdir"):
        cm = (cfg.get("sandbox") or {}).get("container_mode") or "separate-container"
        if args.sandbox == "local":
            if mission_dir is None:
                raise ValueError("sandbox.shared_workdir requires a project directory")
            cfg["project_dir"] = str(mission_dir)
        elif cm != "shared-container":
            raise ValueError("sandbox.shared_workdir requires --sandbox local or --container-mode shared-container")
    elif seed_src is not None:
        cfg["seed_path"] = str(seed_src)

    exts_list = list(cfg.get("extension") or ())
    if has_git(cfg) and task_dir is not None and has_harbor_verifier(task_dir) and "verify" not in set(design.get("disabled_extensions") or ()):
        verify_defaults = {"task_dir": str(task_dir), **{k: v for k, v in sw_meta.items() if k in _VERIFY_META_KEYS}}
        v_idx = next((i for i, e in enumerate(exts_list) if isinstance(e, dict) and e.get("use") == "verify"), None)
        v_entry = {"use": "verify", **verify_defaults, **({k: v for k, v in exts_list.pop(v_idx).items() if k != "use"} if v_idx is not None else {})}
        exts_list.append(v_entry)
    cfg["extension"] = exts_list
    run_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    if brief_text is not None:
        (run_dir / "instruction.md").write_text(brief_text, encoding="utf-8")

    staged_seed, eff_seed = None, seed_src
    if has_git(design) and seed_src is not None and seed_src.is_dir():
        staged_seed = Path(tempfile.mkdtemp(prefix="swarmory-seed-"))
        _copy_seed_tree(seed_src, staged_seed, strip_agent_docs=args.strip_agent_docs, skip_top=(skip_top if seed_src == mission_dir else frozenset()))
        eff_seed = staged_seed

    return PreparedRun(cfg, run_dir, eff_seed, task_dir, brief_text, staged_seed)


def _bundle_local_extensions(run_dir: Path, entries: list[dict[str, Any]], base_dir: Path | None, *, strict: bool = False) -> list[dict[str, Any]]:
    """Copy external .py extension files into `<run_dir>/ext/` so offline replay and Modal uploads are self-contained."""
    import shutil

    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries):
        if isinstance(entry, dict) and ":" in str(entry.get("use", "")):
            mod_part, cls_name = str(entry["use"]).rsplit(":", 1)
            if mod_part.endswith(".py") or "/" in mod_part or mod_part.startswith("."):
                src = Path(mod_part).expanduser()
                src = (base_dir / src).resolve() if (not src.is_absolute() and base_dir is not None) else src.resolve()
                if not src.is_file():
                    if strict:
                        raise FileNotFoundError(f"external extension file not found: {src}")
                else:
                    dst_dir = run_dir / "ext"
                    dst_dir.mkdir(parents=True, exist_ok=True)
                    dst_name = f"{idx}_{src.name}"
                    shutil.copy2(src, dst_dir / dst_name)
                    out.append({**entry, "use": f"./ext/{dst_name}:{cls_name}"})
                    continue
        out.append(entry)
    return out


async def _start_local_uvicorn(app: Any, *, host: str = "127.0.0.1") -> tuple[Any, Any, str]:
    import asyncio, uvicorn

    srv = uvicorn.Server(uvicorn.Config(app, host=host, port=0, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        if task.done():
            await task
            raise RuntimeError("local server exited before starting")
        await asyncio.sleep(0.02)
    return srv, task, f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}"


async def run(args: RunOptions, *, run_id: str | None = None) -> int:
    import importlib.util, shutil
    from swarmory.core import Runtime
    from swarmory.client import write_live_meta
    from swarmory.launcher import AsyncLauncher, PreflightError, bind_roster_validation, preflight
    from swarmory.proxy.server import InProcessMeter, ProxyServer
    from swarmory.reader import fold_run_state, format_usage
    from swarmory.registry import compute_config_hash, load_extensions
    from swarmory.sandboxes import bootstrap_task_seed, make_sandbox
    from swarmory.server import create_app

    cfg, run_dir, seed_path, task_dir, brief_text, staged_seed = prepare_run_config(args, run_id=run_id)
    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    ext_base = (cfg_path if cfg_path.is_dir() else cfg_path.parent) if cfg_path is not None else None
    for agent in cfg.get("agents") or ():
        hspec = str(agent.get("harness") or "")
        if ":" in hspec:
            mp, cn = hspec.rsplit(":", 1)
            if mp.endswith(".py") or "/" in mp or mp.startswith("."):
                hp = Path(mp).expanduser()
                hp = (ext_base / hp).resolve() if (not hp.is_absolute() and ext_base is not None) else hp.resolve()
                agent["harness"] = f"{hp}:{cn}"
    eff_seconds, boot_dir = int(cfg["seconds"]), None
    try:
        try:
            pf = preflight(cfg, sandbox_kind=args.sandbox, subscription=args.subscription, upstream_proxy=args.upstream_proxy,
                           check_cli=(args.sandbox == "local"), verify_keys=not bool(args.upstream_proxy))
        except PreflightError as exc:
            raise ValueError(f"preflight failed: {exc}") from None
        for warn in pf.get("warnings") or ():
            print(f"warning: {warn}", file=sys.stderr)

        explicit_server_url = (args.server_url or "").strip().rstrip("/") or None
        explicit_proxy_url = (args.proxy_url or "").strip().rstrip("/") or None
        use_modal_cloud = args.sandbox == "modal" and not explicit_server_url
        if use_modal_cloud and importlib.util.find_spec("modal") is None:
            raise ValueError("error: Modal sandbox requires the modal extra. Install with:\n  uv sync --extra modal")

        from swarmory.verifier import is_harbor_task
        from swarmory.config import has_git
        if task_dir is not None and seed_path is None and not use_modal_cloud and (args.sandbox != "local" or is_harbor_task(task_dir)) and has_git(cfg):
            boot_dir = run_dir / ".seed-boot"
            boot = await bootstrap_task_seed(task_dir, boot_dir, sandbox_kind=args.sandbox)
            if boot.get("bundle_path"): cfg["seed_bundle_path"] = str(boot["bundle_path"])
            elif boot.get("seed_path"): seed_path = Path(boot["seed_path"])

        exts, hashes = load_extensions(cfg["extension"], base_dir=ext_base)
        cfg["config_hash"] = compute_config_hash(_canonical_hash_design(cfg), hashes)

        if use_modal_cloud:
            (run_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            cm = (cfg.get("sandbox") or {}).get("container_mode") or "separate-container"
            if cm == "shared-container":
                from swarmory.sandboxes.harbor import run_single_container_swarm

                res = await run_single_container_swarm(
                    cfg, run_dir=run_dir, sandbox_kind="modal", seed_path=seed_path, task_dir=task_dir,
                    brief_text=brief_text, ext_base_dir=ext_base, subscription=args.subscription,
                    upstream_proxy=args.upstream_proxy, record_llm=args.record_llm, seconds=eff_seconds,
                )
                st = fold_run_state(run_dir) if (run_dir / "events.sqlite").is_file() else {}
                print(f"{cfg['run_id']} ended={st.get('ended', True)} reason={st.get('end_reason')} tick={st.get('tick', 0)} {format_usage(st)} containers=1")
                return int(bool(res.get("exit_code") or st.get("failed") or not st.get("ended")))

            from swarmory.sandboxes.modal_cloud import run_modal_swarm

            res = await run_modal_swarm(
                cfg, run_dir=run_dir, seed_path=seed_path, task_dir=task_dir, brief_text=brief_text,
                ext_base_dir=ext_base, subscription=args.subscription, upstream_proxy=args.upstream_proxy,
                record_llm=args.record_llm, seconds=eff_seconds,
            )
            st = fold_run_state(run_dir) if (run_dir / "events.sqlite").is_file() else {}
            print(f"{cfg['run_id']} ended={st.get('ended', True)} tick={st.get('tick', 0)} {format_usage(st)} app={res.get('app_name', '')}")
            return int(bool(res.get("exit_code") or st.get("failed") or not st.get("ended")))

        saved_cfg = {**cfg, "extension": _bundle_local_extensions(run_dir, list(cfg["extension"]), ext_base)}
        (run_dir / "config.json").write_text(json.dumps(saved_cfg, indent=2), encoding="utf-8")

        bind_host = "0.0.0.0" if (sys.platform == "linux" and args.sandbox in ("docker", "podman")) else "127.0.0.1"
        sec = {k: secrets.token_hex(32 if k == "secret" else 16) for k in ("secret", "op", "view", "proxy")}
        if seed_path is not None:
            saved_cfg["seed_path"] = str(seed_path)  # The live store consumes the staged, filtered tree.
        rt = Runtime(run_dir, saved_cfg, sec, extensions=exts)
        try:
            bind_roster_validation(rt, sandbox_kind=args.sandbox, subscription=args.subscription,
                                   upstream_proxy=args.upstream_proxy, check_cli=args.sandbox == "local")
            proxy = ProxyServer(
                meter=InProcessMeter(rt), default_run=cfg["run_id"], subscription=args.subscription,
                upstream_proxy=args.upstream_proxy,
                record_llm_dir=(run_dir / "llm_calls") if args.record_llm else False,
            )
            server_app = create_app(rt, proxy=proxy)
            srv, srv_task, url = await _start_local_uvicorn(server_app, host=bind_host)
            live_file = run_dir / "live.json"
            try:
                rt.config["proxy_url"] = explicit_proxy_url or url
                sb = make_sandbox("local") if args.sandbox == "local" else make_sandbox(
                    args.sandbox, task_dir=task_dir, sandbox_cfg=dict(cfg.get("sandbox") or {}),
                    harnesses=[a.get("harness", "") for a in cfg["agents"]],
                )
                launcher = AsyncLauncher(rt, sb, server_url=explicit_server_url or url,
                                         proxy_url=rt.config["proxy_url"], run_timeout_seconds=eff_seconds)
                server_app.state.server_runtime.op_callback = launcher.reconcile_op
                write_live_meta(run_dir, run_id=cfg["run_id"], server_url=url, proxy_url=url,
                                op_token=rt.op_token, view_token=rt.view_token)
                await launcher.run(timeout_seconds=eff_seconds)
            except BaseException:
                rt.end("coordinator_failed")
                raise
            finally:
                srv.should_exit = True
                try:
                    await srv_task
                finally:
                    live_file.unlink(missing_ok=True)
            print(f"{cfg['run_id']} ended={rt.ended} reason={rt.end_reason} tick={rt.tick} {format_usage(rt.status())}")
            return int(rt.failed or not rt.finalized)
        finally:
            rt.close()
    finally:
        for d in (staged_seed, boot_dir):
            if d is not None:
                shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    # MCP starts an isolated coordinator with structured input, never shell arguments.
    import asyncio

    try:
        raise SystemExit(asyncio.run(run(RunOptions(**json.load(sys.stdin)), run_id=sys.argv[1])))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

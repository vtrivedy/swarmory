"""Plain, quiet Swarmory CLI (top-level stdlib-only for sandboxed agent commands)."""
from __future__ import annotations

import argparse, json, os, sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from swarmory.client import AgentClient, Refused, build_op_payload, post_op, read_agent_token, resolve_op_target

_SEED_SKIP_DIRS = frozenset({".git", "__pycache__", "runs", ".venv"})
_HARBOR_TOP_SKIP = frozenset({"environment", "tests", "solution", "steps", "task.toml", "instruction.md", "swarmory.toml"})
_AGENT_DOC_NAMES = frozenset({"AGENTS.MD", "CLAUDE.MD", "GEMINI.MD"})
_ENV_SAFE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
_CONFIG_HASH_EPHEMERAL_KEYS = frozenset({"run_id", "task_dir", "config_hash", "modal_app", "proxy_url", "server_url", "seed_path", "seed_bundle_path"})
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


def build_status_report(run_dir: Path, *, trust_extensions: bool = False) -> dict[str, Any]:
    import time
    from swarmory.reader import effective_agent_state, fold_run_state

    f, now = fold_run_state(run_dir, trust_extensions=trust_extensions), time.time()
    agents, gs = f["agents"], f["git_summary"]
    agent_views = {a: (i, *effective_agent_state(i, now)) for a, i in sorted(agents.items())}
    paused = [a for a, (_i, st, _w) in agent_views.items() if st == "paused"]
    errs = [a for a, (i, st, _w) in agent_views.items() if i["last_error"] and st != "removed"]
    if f["ended"]: status, summary = ("failed" if f["failed"] else "ended"), [f"run ended ({f['end_reason']})"]
    elif paused: status, summary = "paused", [f"{len(paused)} agent(s) paused on upstream backoff"]
    elif errs: status, summary = "degraded", [f"{len(errs)} agent(s) reported refusals/errors"]
    else: status, summary = "healthy", [f"{sum(st != 'removed' for _i, st, _w in agent_views.values())} active agent(s)"]
    for name, ev in f["worker_exits"].items():
        if ev["exit_code"] != 0 and not ev["retry"]:
            summary.append(f"{name} exited {ev['exit_code']} after {ev['attempt']} attempt(s)")
    summary.extend(f["service_errors"])
    if f["unsettled_calls"]: summary.append(f"{f['unsettled_calls']} unsettled call(s)")
    if gs["lands"]: summary.append(f"{gs['lands']} landed commit(s)")
    if gs["conflicts"]: summary.append(f"{gs['conflicts']} merge conflict(s)")
    if f.get("best_score"): summary.append("scores: " + ", ".join(f"{k}={v}" for k, v in sorted(f["best_score"].items())))
    return {
        "run_id": f["run_id"], "status": status, "summary": summary, "tick": f["tick"], "ended": f["ended"],
        "end_reason": f["end_reason"], "last_seq": f["last_seq"], "spent": f["spent"], "budget_usd": f["budget_usd"],
        "worker_exits": f["worker_exits"], "finalized": f["finalized"], "failed": f["failed"],
        "service_errors": f["service_errors"], "unsettled_calls": f["unsettled_calls"],
        "git_summary": gs, "scores": f.get("scores") or [], "best_score": f.get("best_score") or {},
        "agents": {a: {"team": i["team"], "model": i["model"], "state": st, "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"],
                       "unpriced": i.get("unpriced", 0), "paused_wait_s": wait_s, "last_error": i["last_error"]}
                   for a, (i, st, wait_s) in agent_views.items()},
    }


def git_diff_bytes(run_dir: Path, *, branch: str = "main", stat: bool = False) -> bytes:
    import subprocess

    store = Path(run_dir).resolve() / "store.git"
    if not store.is_dir():
        raise FileNotFoundError(f"no git store in {run_dir}")
    flags = ["--stat"] if stat else ["--full-index", "--binary"]
    return subprocess.run(["git", "--git-dir", str(store), "diff", "--no-ext-diff", "--no-textconv",
                           *flags, f"refs/seed..refs/heads/{branch}", "--"], capture_output=True, check=True).stdout


def git_diff_run(run_dir: Path, *, branch: str = "main", stat: bool = False) -> str:
    """Text preview only. Preserve the original bytes for export and apply."""
    return git_diff_bytes(run_dir, branch=branch, stat=stat).decode("utf-8", errors="replace")


def git_apply_run(run_dir: Path, target_repo: Path, *, branch: str = "main", check_only: bool = False) -> bytes:
    import subprocess

    if not (patch := git_diff_bytes(run_dir, branch=branch)):
        return b""
    subprocess.run(["git", "-C", str(Path(target_repo).resolve()), "apply", *(["--check"] if check_only else [])], input=patch, check=True)
    return patch


def export_run_bundle(run_dir: Path, dest: Path, *, fmt: str = "bundle") -> dict[str, Any]:
    import shutil, sqlite3
    from swarmory.reader import connect_sqlite_ro
    from swarmory.traces import export_trajectories

    run, out = Path(run_dir).resolve(), Path(dest).resolve()
    if fmt == "trajectories":
        return {"format": "trajectories", "dest": str(out), "trajectories": export_trajectories(run, out)}
    if fmt != "bundle":
        raise ValueError(f"unsupported export format: {fmt!r}")
    out.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    if (db := run / "events.sqlite").is_file():
        sc = connect_sqlite_ro(db)
        try:
            with sqlite3.connect(str(out / "events.sqlite")) as dc:
                sc.backup(dc)
        finally:
            sc.close()
        copied.append("events.sqlite")
    for sub in ("traces", "llm_calls", "store.git", "task", "ext"):
        if (run / sub).is_dir():
            shutil.copytree(run / sub, out / sub, dirs_exist_ok=True)
            copied.append(sub)
    for fn in ("config.json", "swarmory.toml", "instruction.md"):
        if (run / fn).is_file():
            shutil.copy2(run / fn, out / fn)
            copied.append(fn)
    return {"format": "bundle", "dest": str(out), "files": copied}


def prepare_run_config(args: argparse.Namespace) -> tuple[dict[str, Any], Path, Path | None, Path | None, str | None, Path | None]:
    import secrets, tempfile
    from swarmory.config import KITS_DIR, load_design, parse_agents_spec
    from swarmory.verifier import has_harbor_env, has_harbor_verifier, is_harbor_task, read_harbor_instruction, read_swarmory_metadata

    if args.config and args.agents:
        raise SystemExit("error: specify only one roster, --config or --agents")
    if not args.config and not args.agents and (raw_dir := getattr(args, "path", None)):
        cand = Path(raw_dir).resolve()
        cand_dir = cand if cand.is_dir() else cand.parent
        if (cand_dir / "swarmory.toml").is_file():
            args.config = str(cand_dir / "swarmory.toml")
    if args.config: design = load_design(Path(args.config), kits_dir=KITS_DIR)
    elif args.agents: design = load_design(parse_agents_spec(args.agents, kit=args.kit, no_web=(True if getattr(args, "no_web", False) else None)), kits_dir=KITS_DIR)
    else: raise SystemExit("error: specify --config <path> or --agents harness:model[=count]")
    if getattr(args, "no_web", False) and not design.get("no_web"):
        design["no_web"] = True
    if args.budget is not None:
        raw_b = str(args.budget).strip().lower()
        if raw_b in ("none", "null", "off", "uncapped", "unlimited"):
            if isinstance(design.get("budget"), dict):
                design["budget"].pop("usd", None)
        else:
            try: design.setdefault("budget", {})["usd"] = float(raw_b)
            except ValueError: raise SystemExit(f"error: invalid --budget value {args.budget!r} (expected float or 'none')") from None
    from swarmory.config import validate_budget
    validate_budget(design.get("budget", {}))
    if args.seconds is not None and args.seconds <= 0:
        raise SystemExit("error: --seconds must be positive")
    run_id = f"run-{secrets.token_hex(6)}"
    run_dir = Path(args.out).resolve() / run_id
    run_dir.mkdir(parents=True, exist_ok=False, mode=0o700)

    mission_dir = task_dir = seed_src = None
    skip_top: frozenset[str] = frozenset()
    sw_meta: dict[str, Any] = {}
    if raw_p := getattr(args, "path", None):
        pp = Path(raw_p).resolve()
        if not pp.exists(): raise SystemExit(f"error: path not found: {pp}")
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
    if brief_text is not None:
        (run_dir / "instruction.md").write_text(brief_text, encoding="utf-8")

    staged_seed, eff_seed = None, seed_src
    if (design.get("workspace") or {}).get("mode") == "git" and seed_src is not None and seed_src.is_dir():
        staged_seed = Path(tempfile.mkdtemp(prefix="swarmory-seed-"))
        _copy_seed_tree(seed_src, staged_seed, strip_agent_docs=bool(getattr(args, "strip_agent_docs", False)), skip_top=(skip_top if seed_src == mission_dir else frozenset()))
        eff_seed = staged_seed

    cli_seconds = getattr(args, "seconds", None)
    eff_seconds = cli_seconds if cli_seconds is not None else ((design.get("budget") or {}).get("seconds") or 300)
    cfg: dict[str, Any] = {**design, "run_id": run_id, "sandbox_kind": args.sandbox, "seconds": eff_seconds}
    if (raw_mo := getattr(args, "max_oauth_agents", None)) is not None:
        s_mo = str(raw_mo).strip().lower()
        try:
            mo_val = 0 if s_mo in ("none", "unlimited", "off", "inf") else int(s_mo)
        except ValueError:
            raise SystemExit("invalid --max-oauth-agents: expected non-negative int or 'none'") from None
        if mo_val < 0:
            raise SystemExit("invalid --max-oauth-agents: expected non-negative int or 'none'")
        cfg["limits"] = {**(cfg.get("limits") or {}), "max_oauth_agents": mo_val}
    if cli_seconds is not None and isinstance(cfg.get("budget"), dict) and "seconds" in cfg["budget"]:
        cfg["budget"] = {**cfg["budget"], "seconds": eff_seconds}
    if brief_text is not None:
        cfg["brief"] = brief_text
    if task_dir is not None:
        cfg["task_dir"] = str(task_dir)
    if seed_src is not None and seed_src.is_dir():
        cfg["seed_path"] = str(seed_src)

    exts_list = list(cfg.get("extension") or ())
    if task_dir is not None and has_harbor_verifier(task_dir) and "verify" not in set(design.get("disabled_extensions") or ()):
        verify_defaults = {"task_dir": str(task_dir), **{k: v for k, v in sw_meta.items() if k in _VERIFY_META_KEYS}}
        v_idx = next((i for i, e in enumerate(exts_list) if isinstance(e, dict) and e.get("use") == "verify"), None)
        v_entry = {"use": "verify", **verify_defaults, **({k: v for k, v in exts_list.pop(v_idx).items() if k != "use"} if v_idx is not None else {})}
        exts_list.append(v_entry)
    cfg["extension"] = exts_list
    return cfg, run_dir, eff_seed, task_dir, brief_text, staged_seed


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


async def _run_swarm_async(args: argparse.Namespace) -> int:
    import asyncio, importlib.util, secrets, shutil
    from swarmory.core import Runtime
    from swarmory.launcher import AsyncLauncher, PreflightError, preflight
    from swarmory.proxy.server import InProcessMeter, ProxyServer
    from swarmory.reader import fold_run_state
    from swarmory.registry import compute_config_hash, load_extensions
    from swarmory.sandboxes import bootstrap_task_seed, make_sandbox
    from swarmory.server import create_app

    cfg, run_dir, seed_path, task_dir, brief_text, staged_seed = prepare_run_config(args)
    eff_seconds, boot_dir = int(cfg["seconds"]), None
    try:
        try:
            pf = preflight(cfg, sandbox_kind=args.sandbox, subscription=args.subscription, upstream_proxy=args.upstream_proxy,
                           check_cli=(args.sandbox == "local"), verify_keys=not bool(args.upstream_proxy))
        except PreflightError as exc:
            raise SystemExit(f"preflight failed: {exc}") from None
        for warn in pf.get("warnings") or ():
            print(f"warning: {warn}", file=sys.stderr)

        explicit_server_url = (getattr(args, "server_url", None) or "").strip().rstrip("/") or None
        explicit_proxy_url = (getattr(args, "proxy_url", None) or "").strip().rstrip("/") or None
        use_modal_cloud = args.sandbox == "modal" and not explicit_server_url
        if use_modal_cloud and importlib.util.find_spec("modal") is None:
            raise SystemExit("error: Modal sandbox requires the modal extra. Install with:\n  uv sync --extra modal")

        from swarmory.verifier import is_harbor_task
        from swarmory.workspace import Workspace
        is_git_ws = (cfg.get("workspace") or {}).get("mode") == "git"
        if task_dir is not None and seed_path is None and not use_modal_cloud and (args.sandbox != "local" or is_harbor_task(task_dir)) and is_git_ws:
            boot_dir = run_dir / ".seed-boot"
            boot = await bootstrap_task_seed(task_dir, boot_dir, sandbox_kind=args.sandbox)
            if boot.get("bundle_path"): cfg["seed_bundle_path"] = str(boot["bundle_path"])
            elif boot.get("seed_path"): seed_path = Path(boot["seed_path"])

        ext_base = Path(args.config).resolve().parent if args.config else None
        exts, hashes = load_extensions(cfg["extension"], base_dir=ext_base)
        cfg["config_hash"] = compute_config_hash(_canonical_hash_design(cfg), hashes)

        if use_modal_cloud:
            (run_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            from swarmory.sandboxes.modal_cloud import run_modal_swarm

            res = await run_modal_swarm(
                cfg, run_dir=run_dir, seed_path=seed_path, task_dir=task_dir, brief_text=brief_text,
                ext_base_dir=ext_base, subscription=args.subscription, upstream_proxy=args.upstream_proxy,
                record_llm=bool(getattr(args, "record_llm", False)), seconds=eff_seconds,
            )
            st = fold_run_state(run_dir) if (run_dir / "events.sqlite").is_file() else {}
            print(f"{cfg['run_id']} ended={st.get('ended', True)} tick={st.get('tick', 0)} usd=${st.get('spent', {}).get('usd', 0.0):.4f} app={res.get('app_name', '')}")
            return int(bool(res.get("exit_code") or st.get("failed") or not st.get("ended")))

        saved_cfg = {**cfg, "extension": _bundle_local_extensions(run_dir, list(cfg["extension"]), ext_base)}
        (run_dir / "config.json").write_text(json.dumps(saved_cfg, indent=2), encoding="utf-8")

        bind_host = "0.0.0.0" if (sys.platform == "linux" and args.sandbox in ("docker", "podman")) else "127.0.0.1"
        sec = {k: secrets.token_hex(32 if k == "secret" else 16) for k in ("secret", "op", "view", "proxy")}
        ws = Workspace.from_config(saved_cfg, seed_path=seed_path)
        rt = Runtime(run_dir, saved_cfg, sec, extensions=exts, workspace=ws)
        try:
            def validate_roster(agents: list[dict[str, Any]]) -> None:
                preflight({**saved_cfg, "agents": agents}, sandbox_kind=args.sandbox, subscription=args.subscription,
                          upstream_proxy=args.upstream_proxy, check_cli=args.sandbox == "local")

            rt.validate_roster = validate_roster
            proxy = ProxyServer(
                meter=InProcessMeter(rt), default_run=cfg["run_id"], subscription=args.subscription,
                upstream_proxy=args.upstream_proxy,
                record_llm_dir=(run_dir / "llm_calls") if args.record_llm else None,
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
                live_file.write_text(json.dumps({
                    "run_id": cfg["run_id"], "server_url": url, "proxy_url": url,
                    "op_token": rt.op_token, "view_token": rt.view_token,
                }, indent=2), encoding="utf-8")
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
            print(f"{cfg['run_id']} ended={rt.ended} reason={rt.end_reason} tick={rt.tick} "
                  f"usd=${rt.budgets.spent_of('run', 'usd'):.4f} unsettled={rt.unsettled_calls}")
            return int(rt.failed or not rt.finalized)
        finally:
            rt.close()
    finally:
        for d in (staged_seed, boot_dir):
            if d is not None:
                shutil.rmtree(d, ignore_errors=True)


def _cmd_status(args: argparse.Namespace) -> int:
    r = build_status_report(Path(args.run), trust_extensions=bool(getattr(args, "trust_extensions", False)))
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    gs, unp = r["git_summary"], int(r["spent"].get("unpriced") or 0)
    print(f"{r['run_id']}  status={r['status']}  tick={r['tick']}  usd=${r['spent']['usd']:.4f}  tokens={r['spent']['tokens']}" + (f"  unpriced={unp}" if unp else ""))
    print(f"  summary: {'; '.join(r['summary'])}")
    print(f"  git: {gs['lands']} lands, {gs['pushes']} pushes, {gs['conflicts']} conflicts ({' '.join(f'{b}:{s[:8]}' for b, s in gs['tips'].items()) or 'none'})")
    if r.get("best_score"):
        print(f"  scores: {' '.join(f'{k}={v}' for k, v in sorted(r['best_score'].items()))}")
    teams = {info["team"] for info in r["agents"].values()}
    show_team = len(teams) > 1 or any(t != "default" for t in teams)
    for agent, info in r["agents"].items():
        print(f"  {agent:16s} {(info['team'] + ' ') if show_team else ''}{info['state']:8s} turn={info['turn']:<3d} ${info['usd']:.4f}" + (f"  err={info['last_error']}" if info["last_error"] else ""))
    return 0


def _cmd_view(args: argparse.Namespace) -> int:
    import uvicorn
    from swarmory.viewer import ViewerState, create_viewer_app

    state = ViewerState(
        run_dir=Path(args.run),
        view_token=args.token or "",
        ui_path=(Path(args.ui) if getattr(args, "ui", None) else None),
        trust_extensions=bool(getattr(args, "trust_extensions", False)),
    )
    print(f"viewer listening on http://{args.host}:{args.port}/")
    try: uvicorn.run(create_viewer_app(state), host=args.host, port=args.port, log_level="warning")
    finally: state.close()
    return 0


def _cmd_mcp(_args: argparse.Namespace) -> int:
    from swarmory.mcp import serve_stdio
    return serve_stdio()


def _cmd_op_simple(args: argparse.Namespace) -> int:
    try:
        url, token = resolve_op_target(run=getattr(args, "run", None), url=getattr(args, "url", None), token=getattr(args, "token", None), use_env=True)
        payload = build_op_payload(args.agent_cmd if args.cmd == "agent" else args.cmd, **vars(args))
        ev = post_op(url, token, payload)
    except (ValueError, ConnectionError) as exc: raise SystemExit(f"error: {exc}") from None
    except Refused as exc: raise SystemExit(f"op refused ({exc.status}): {exc.error}" + (f" ({exc.detail})" if exc.detail else "")) from None
    print(json.dumps(ev) if args.json else f"{payload['action']} seq={ev['seq']}")
    return 0


def _cmd_diff_or_apply(args: argparse.Namespace) -> int:
    try:
        if args.cmd == "diff":
            sys.stdout.buffer.write(git_diff_bytes(Path(args.run), branch=args.branch, stat=args.stat))
        else:
            patch = git_apply_run(Path(args.run), Path(args.to), branch=args.branch, check_only=args.check)
            print("nothing to apply" if not patch else ("patch applies cleanly" if args.check else f"applied {len(patch.splitlines())} diff lines to {args.to}"))
    except FileNotFoundError as exc: raise SystemExit(f"error: {exc}") from None
    return 0


def _cmd_explain(args: argparse.Namespace) -> int:
    from swarmory.tools import explain_event

    res = explain_event(Path(args.run), args.agent, seq=args.seq)
    if args.json: print(json.dumps(res, indent=2))
    else:
        teams = res.get("teams") or [res.get("team", "default")]
        team_part = f" team={res['team']}" if (len(teams) > 1 or res.get("team") != "default") else ""
        print(f"explain run={res['run']} agent={res['agent']}{team_part} seen_up_to={res['seen_up_to']}")
        for e in res["events"]: print(f"  #{e['seq']} {e['kind']} -> {e['verdict']} ({e['reason']})")
    return 0


def _cmd_fork(args: argparse.Namespace) -> int:
    from swarmory.tools import fork_run
    print(str(fork_run(Path(args.run), args.at_seq, Path(args.out))))
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    from swarmory.tools import compare_runs

    res = compare_runs(
        [Path(r) for r in args.runs],
        equal_budget=not args.no_equal_budget,
        budget_usd=args.budget_usd,
        trust_extensions=bool(getattr(args, "trust_extensions", False)),
    )
    if args.json: print(json.dumps(res, indent=2)); return 0
    cap_s = f"${res['budget_usd']:.4f}" if res["budget_usd"] is not None else "uncapped"
    print(f"compare (budget={cap_s})")
    for r in res["runs"]:
        print(f"  {r['run']:24s} usd=${r['usd']:.4f} msgs={r['messages']} bcast={r['broadcasts']} silent={r['silent_agent_rate']:.0%} lands={r['lands']} scores={r['best_score']}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    import asyncio
    from swarmory.selftest import run_checks

    res = asyncio.run(run_checks())
    if args.json: print(json.dumps(res, indent=2))
    else:
        for c in res["checks"]: print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']}")
        print(f"{sum(c['ok'] for c in res['checks'])}/{len(res['checks'])} PASS")
    return 0 if res["ok"] else 1


def _parse_extra_flags(extra: list[str], cmd: str) -> dict[str, list[str]]:
    pairs, i = {}, 0
    while i < len(extra):
        if not (tok := extra[i]).startswith("--"): raise SystemExit(f"unexpected argument {tok!r} for swarmory {cmd}")
        kp = tok[2:]
        if "=" in kp: fn, fv, i = *kp.split("=", 1), i + 1
        elif i + 1 < len(extra) and not extra[i + 1].startswith("--"): fn, fv, i = kp, extra[i + 1], i + 2
        else: fn, fv, i = kp, "true", i + 1
        pairs.setdefault(fn.replace("-", "_"), []).append(fv)
    return pairs


def _load_action_schemas(client: AgentClient | None = None, *, action: str | None = None) -> dict[str, dict[str, Any]]:
    sdir = (os.environ.get("SWARMORY_DIR") or "").strip()
    cache_path = Path(sdir) / "schemas.json" if sdir else None
    if cache_path is not None and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and (action is None or action in cached):
                return cached
        except (OSError, ValueError):
            pass
    if client is None:
        return {}
    try:
        fetched = client.schemas()
    except Exception:
        return {}
    if not isinstance(fetched, dict):
        return {}
    if cache_path is not None:
        tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.tmp")
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(fetched, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return fetched


def _try_parse_json_list(raw: str) -> list[Any] | None:
    if not raw.startswith("["):
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, list) else None


def _coerce_cli_val(raw: str, spec: tuple | list | None = None) -> Any:
    if spec is not None:
        tag = spec[0]
        if tag == "opt": return _coerce_cli_val(raw, spec[1])
        if tag in ("str", "enum", "agent"): return raw
        if tag == "int": return int(raw)
        if tag == "float": return float(raw)
        if tag == "bool":
            if (low := raw.strip().lower()) in ("true", "1", "yes"): return True
            if low in ("false", "0", "no"): return False
            raise ValueError(f"expected bool, got {raw!r}")
        if tag == "list":
            parsed_list = _try_parse_json_list(raw)
            items = parsed_list if parsed_list is not None else [x.strip() for x in raw.split(",") if x.strip()]
            return [_coerce_cli_val(str(x), spec[1]) for x in items]
    if (low := raw.strip().lower()) in ("true", "false"): return low == "true"
    if raw.startswith(("[", "{")):
        try: return json.loads(raw)
        except ValueError: return raw
    if len(raw) <= 15 and (raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit())): return int(raw)
    if "." in raw and len(raw) <= 24:
        try: return float(raw)
        except ValueError: pass
    return raw


def _parse_act_body(
    action: str,
    raw_json: str | None,
    raw_body: str | None,
    extra: list[str],
    *,
    schemas: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    schema, body = (schemas or {}).get(action, {}), {}
    if raw_json is not None:
        try: parsed = json.loads(raw_json)
        except ValueError as exc: raise SystemExit(f"error: --json must be a valid JSON object ({exc})") from None
        if not isinstance(parsed, dict): raise SystemExit("error: --json must be a JSON object")
        body.update(parsed)
    pairs = _parse_extra_flags(extra, "act")
    if raw_body is not None: pairs.setdefault("body", []).append(raw_body)
    for fn, vals in pairs.items():
        sp = schema.get(fn)
        is_list = sp is not None and (sp[0] == "list" or (sp[0] == "opt" and sp[1][0] == "list"))
        try:
            if is_list or len(vals) > 1:
                esp = (sp[1] if sp[0] == "list" else sp[1][1]) if is_list else None
                items: list[Any] = []
                for v in vals:
                    parsed_list = _try_parse_json_list(v)
                    if parsed_list is not None:
                        items.extend(_coerce_cli_val(str(x), esp) for x in parsed_list)
                    elif len(vals) == 1 and "," in v and is_list:
                        items.extend(_coerce_cli_val(x.strip(), esp) for x in v.split(",") if x.strip())
                    else:
                        items.append(_coerce_cli_val(v, esp))
                body[fn] = items
            else:
                body[fn] = _coerce_cli_val(vals[0], sp)
        except ValueError as exc:
            raise SystemExit(f"error: invalid value for --{fn.replace('_', '-')}: {exc}") from None
    return body


def _cmd_act(args: argparse.Namespace, extra: list[str]) -> int:
    raw_body = args.body
    if getattr(args, "body_file", None):
        if raw_body is not None: raise SystemExit("error: pass either --body or --body-file, not both")
        raw_body = Path(args.body_file).read_text(encoding="utf-8")
    client = AgentClient.from_env()
    schemas = _load_action_schemas(client, action=args.action)
    body = _parse_act_body(args.action, getattr(args, "json_payload", None), raw_body, extra, schemas=schemas)
    try: print(json.dumps(client.act(args.action, body, key=args.key, to=args.to, on=args.reply_to)))
    except Refused as exc: print(json.dumps({"error": exc.error, "detail": exc.detail, "status": exc.status}), file=sys.stderr); return 1
    return 0


def _cmd_read(args: argparse.Namespace, extra: list[str]) -> int:
    ext = (args.ext or "").strip()
    if not ext or "/" in ext or "\\" in ext or ".." in ext: raise SystemExit(f"error: invalid extension name {ext!r}")
    params = {k: vals[-1] for k, vals in _parse_extra_flags(extra, "read").items()}
    try: print(json.dumps(AgentClient.from_env().state(ext, params or None), indent=2))
    except Refused as exc: print(json.dumps({"error": exc.error, "detail": exc.detail, "status": exc.status}), file=sys.stderr); return 1
    return 0


def _cmd_git_credential(args: argparse.Namespace) -> int:
    if (args.op or "get").strip().lower() != "get": return 0
    attrs = {k.strip(): v.strip() for ln in sys.stdin.read().splitlines() if "=" in ln for k, v in (ln.split("=", 1),)}
    if (surl := os.environ.get("SWARMORY_SERVER_URL", "")) and attrs.get("host"):
        exp = urlsplit(surl)
        if attrs["host"] not in (exp.netloc or exp.hostname or "", exp.hostname or ""): return 0
    agent, token = os.environ.get("SWARMORY_AGENT", ""), read_agent_token()
    if not agent or not token: return 1
    sys.stdout.write(f"username={agent}\npassword={token}\n")
    return 0


def _cmd_inbox(args: argparse.Namespace) -> int:
    client = AgentClient.from_env()
    res = client.deliver(after=args.after, limit=args.limit, wait=0.0 if args.hook else float(args.wait))
    events = res.get("events") or []
    if args.hook:
        events = [e for e in events if e.get("by") != client.agent]
        if not events: return 0
        text = "New swarm updates:\n" + "\n".join(f"[{e.get('seq')}] {e.get('by')} {e.get('kind')}: {json.dumps(e.get('body') or {}, separators=(',', ':'))}" for e in events)
        try:
            from swarmory.harnesses import get_harness
            out = get_harness(os.environ.get("SWARMORY_HARNESS", "claude-code")).inbox(text)
        except Exception: out = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
        print(json.dumps(out))
        return 0
    if args.json: print(json.dumps(res, indent=2))
    else:
        for e in events: print(f"#{e.get('seq')} {e.get('by')} {e.get('kind')} {json.dumps(e.get('body') or {})}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    import asyncio
    return asyncio.run(_run_swarm_async(args))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="swarmory", description="Swarmory CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _op_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", help="Path to active run directory containing live.json")
        p.add_argument("--url", help="Override live server URL (or SWARMORY_SERVER_URL)")
        p.add_argument("--token", help="Override operator bearer token (or SWARMORY_OP_TOKEN)")
        p.add_argument("--json", action="store_true", help="Output raw JSON")

    pr = sub.add_parser("run", help="Launch a swarm run")
    pr.add_argument("path", nargs="?", help="Optional project folder, instruction.md folder, or Harbor task directory")
    for f, kw in (
        ("--goal", {"help": "Inline mission goal text or path to an instruction.md file"}),
        ("--config", {"help": "Path to a swarmory.toml file"}),
        ("--agents", {"help": "Quick agent spec, e.g. 'claude-code:claude-sonnet-4-6=3,codex:gpt-5.4-mini=2'"}),
        ("--kit", {"default": "message-board", "help": "Topology kit preset when using --agents (default: 'message-board')"}),
        ("--no-web", {"action": "store_true", "help": "Strip provider-side web search, fetch, and hosted tools at the proxy"}),
        ("--budget", {"type": str, "default": None, "help": "USD spend cap (float, or 'none' for uncapped)"}),
        ("--seconds", {"type": int, "default": None, "help": "Wall-clock run timeout in seconds (default: budget.seconds or 300)"}),
        ("--sandbox", {"default": "local", "help": "Execution backend: 'local' or any Harbor backend (docker, modal, daytona, e2b, ...)"}),
        ("--server-url", {"default": None, "help": "Optional externally reachable server URL for remote Harbor backends"}),
        ("--proxy-url", {"default": None, "help": "Optional externally reachable proxy URL for remote Harbor backends"}),
        ("--subscription", {"action": "store_true", "help": "Use local OAuth/subscription credentials (default cap 10; override with --max-oauth-agents or SWARMORY_MAX_OAUTH_AGENTS)"}),
        ("--max-oauth-agents", {"default": None, "help": "Max agents allowed under --subscription (int, or 0/'none' for unlimited; default 10)"}),
        ("--upstream-proxy", {"help": "OpenAI-compatible upstream proxy URL (vLLM, LiteLLM, OpenRouter)"}),
        ("--record-llm", {"action": "store_true", "help": "Record raw LLM request/response payloads to llm_calls/"}),
        ("--strip-agent-docs", {"action": "store_true", "help": "Strip target repo AGENTS.md/CLAUDE.md/GEMINI.md from staged seed copy"}),
        ("--out", {"default": "runs", "help": "Parent directory for run output folders (default: runs)"}),
    ): pr.add_argument(f, **kw)
    pr.set_defaults(fn=_cmd_run)

    ps = sub.add_parser("status", help="Show self-explaining run status")
    ps.add_argument("run", help="Path to run directory")
    ps.add_argument("--trust-extensions", action="store_true", help="Import external extensions referenced in config.json during offline replay")
    ps.add_argument("--json", action="store_true", help="Output raw JSON")
    ps.set_defaults(fn=_cmd_status)

    pv = sub.add_parser("view", help="Serve read-only web viewer")
    pv.add_argument("run", help="Path to run directory")
    pv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    pv.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    pv.add_argument("--token", default="", help="Optional bearer token required to access viewer")
    pv.add_argument("--ui", default=None, help="Path to custom HTML viewer file to serve instead of built-in UI")
    pv.add_argument("--trust-extensions", action="store_true", help="Import external extensions referenced in config.json during offline replay")
    pv.set_defaults(fn=_cmd_view)

    sub.add_parser("mcp", help="Run stdlib stdio MCP server for launching, steering, and inspecting runs").set_defaults(fn=_cmd_mcp)

    pst = sub.add_parser("steer", help="Send operator steer")
    pst.add_argument("text", help="Steer message text")
    pst.add_argument("--to", default=None, help="Target agent or team name (default: broadcast)")
    _op_flags(pst)
    pst.set_defaults(fn=_cmd_op_simple)

    psp = sub.add_parser("stop", help="Stop live run")
    psp.add_argument("--reason", default="operator", help="Stop reason")
    _op_flags(psp)
    psp.set_defaults(fn=_cmd_op_simple)

    asub = sub.add_parser("agent", help="Manage live agents").add_subparsers(dest="agent_cmd", required=True)
    for sc, shelp in (("add", "Add an agent to a live run"), ("remove", "Remove an agent from a live run"), ("restart", "Restart an agent in a live run")):
        p = asub.add_parser(sc, help=shelp)
        p.add_argument("name", help="Agent name")
        _op_flags(p)
        if sc == "add":
            p.add_argument("--team", default="default", help="Team name (default: default)")
            p.add_argument("--harness", help="Agent CLI name (claude-code, codex, agy, mock)")
            p.add_argument("--model", help="Model identifier")
        elif sc == "restart":
            p.add_argument("--reset-to", default=None, help="Git ref or SHA to reset workspace to")
            p.add_argument("--fresh-session", action="store_true", help="Start a fresh session")
        p.set_defaults(fn=_cmd_op_simple)

    pb = sub.add_parser("budget", help="Update live budget limits")
    pb.add_argument("scope", help="Budget scope: 'run', 'team/<t>', or 'agent/<a>'")
    pb.add_argument("--usd", type=float, help="New USD budget cap")
    pb.add_argument("--tokens", type=int, help="New token budget cap")
    _op_flags(pb)
    pb.set_defaults(fn=_cmd_op_simple)

    for nm, nhelp in (("diff", "Show landed git diff from seed"), ("apply", "Apply landed git diff onto a target repository")):
        p = sub.add_parser(nm, help=nhelp)
        p.add_argument("run", help="Path to run directory")
        p.add_argument("--branch", default="main", help="Branch to diff/apply (default: main)")
        if nm == "diff": p.add_argument("--stat", action="store_true", help="Show diffstat summary only")
        else:
            p.add_argument("--to", default=".", help="Target git repository path (default: .)")
            p.add_argument("--check", action="store_true", help="Dry-run check whether patch applies cleanly")
        p.set_defaults(fn=_cmd_diff_or_apply)

    pe = sub.add_parser("export", help="Export run bundle or RL trajectories")
    pe.add_argument("run", help="Path to run directory")
    pe.add_argument("--out", required=True, help="Output directory (bundle) or JSONL file (trajectories)")
    pe.add_argument("--format", choices=("bundle", "trajectories"), default="bundle", help="Export format (default: bundle)")
    pe.set_defaults(fn=lambda a: (print(json.dumps(export_run_bundle(Path(a.run), Path(a.out), fmt=a.format), indent=2)), 0)[1])

    px = sub.add_parser("explain", help="Explain event visibility and refusals for an agent")
    px.add_argument("run", help="Path to run directory")
    px.add_argument("agent", help="Agent name to inspect")
    px.add_argument("--seq", type=int, default=None, help="Specific event sequence number to explain")
    px.add_argument("--json", action="store_true", help="Output raw JSON")
    px.set_defaults(fn=_cmd_explain)

    pf = sub.add_parser("fork", help="Fork a run at sequence number")
    pf.add_argument("run", help="Path to source run directory")
    pf.add_argument("at_seq", type=int, help="Event sequence number to truncate at")
    pf.add_argument("--out", required=True, help="Parent directory for forked run folder")
    pf.set_defaults(fn=_cmd_fork)

    pc = sub.add_parser("compare", help="Equal-budget comparison across runs")
    pc.add_argument("runs", nargs="+", help="Paths to run directories to compare")
    pc.add_argument("--budget-usd", type=float, default=None, help="Explicit USD cutoff for comparison")
    pc.add_argument("--no-equal-budget", action="store_true", help="Disable auto-capping to smallest run spend")
    pc.add_argument("--trust-extensions", action="store_true", help="Import external extensions referenced in config.json during offline replay")
    pc.add_argument("--json", action="store_true", help="Output raw JSON")
    pc.set_defaults(fn=_cmd_compare)

    pt = sub.add_parser("check", help="Run zero-credential offline smoke verification")
    pt.add_argument("--json", action="store_true", help="Output raw JSON")
    pt.set_defaults(fn=_cmd_check)

    pa = sub.add_parser("act", help="Agent CLI: submit a coordination action")
    pa.add_argument("action", help="Action name, e.g. channels.send, issues.claim_next, git.land")
    for f, kw in (
        ("--to", {"help": "Optional target agent or team"}),
        ("--reply-to", {"type": int, "dest": "reply_to", "help": "Optional referenced event sequence number"}),
        ("--key", {"help": "Optional idempotency key"}),
        ("--json", {"dest": "json_payload", "help": "Optional raw JSON object payload (merged with extra --field flags)"}),
        ("--body", {"help": "Action body text field (e.g. for issues.open, ui.publish)"}),
        ("--body-file", {"dest": "body_file", "help": "Read action body text from a local UTF-8 file"}),
    ): pa.add_argument(f, **kw)
    pa.set_defaults(fn=_cmd_act, accept_extra=True)

    prd = sub.add_parser("read", help="Agent CLI: read extension state (GET /state/<ext> or /state/overview)")
    prd.add_argument("ext", help="Extension name (issues, channels, review, git, verify, overview, or custom)")
    prd.set_defaults(fn=_cmd_read, accept_extra=True)

    pgc = sub.add_parser("git-credential", help="Agent CLI: git credential helper")
    pgc.add_argument("op", nargs="?", default="get", help="Git credential operation (default: get)")
    pgc.set_defaults(fn=_cmd_git_credential)

    pi = sub.add_parser("inbox", help="Agent CLI: fetch unread events")
    for f, kw in (
        ("--hook", {"action": "store_true", "help": "Emit hook JSON when unread events exist"}),
        ("--after", {"type": int, "help": "Fetch events after this cursor"}),
        ("--limit", {"type": int, "default": 50, "help": "Max events to return (default: 50)"}),
        ("--wait", {"type": float, "default": 0.0, "help": "Long-poll wait seconds (default: 0)"}),
        ("--json", {"action": "store_true", "help": "Output raw JSON"}),
    ): pi.add_argument(f, **kw)
    pi.set_defaults(fn=_cmd_inbox)
    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if getattr(args, "accept_extra", False): return int(args.fn(args, extra) or 0)
    if extra: parser.error(f"unrecognized arguments: {' '.join(extra)}")
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())

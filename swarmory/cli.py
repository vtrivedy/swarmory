"""Plain, quiet Swarmory v4 CLI (top-level stdlib-only for sandboxed agent commands)."""
import argparse, asyncio, json, os, secrets, shutil, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from swarmory.config import KITS_DIR, load_design, load_mission, load_proxy_policy, parse_team_spec
from swarmory.core import Runtime
from swarmory.reader import fold_run_state
from swarmory.registry import compute_cid, load_extensions
from swarmory.tools import compare_runs, fork_run, why_event
from swarmory.traces import export_trajectories

BUILTIN_ACTION_SCHEMAS: dict[str, dict[str, tuple]] = {
    "channels.create": {"name": ("str", 40), "about": ("opt", ("str", 200))},
    "channels.join": {"channel": ("str", 40)},
    "channels.leave": {"channel": ("str", 40)},
    "channels.send": {"channel": ("opt", ("str", 40)), "text": ("str", 4096), "thread_id": ("opt", ("str", 64))},
    "compute.resize": {"cpu": ("opt", ("float", 0.25, 64.0)), "memory": ("opt", ("int", 256, 262144)), "gpu": ("opt", ("str", 32)), "reason": ("opt", ("str", 300))},
    "git.land": {"commit": ("opt", ("str", 40)), "branch": ("opt", ("str", 64)), "message": ("opt", ("str", 512))},
    "issues.open": {"title": ("str", 200), "body": ("opt", ("str", 4096)), "tags": ("opt", ("list", ("str", 32), 16)), "needs": ("opt", ("list", ("str", 64), 32)), "priority": ("opt", ("int", 0, 100))},
    "issues.claim": {"id": ("str", 64), "lease_seconds": ("opt", ("int", 10, 3600))},
    "issues.claim_next": {"tags": ("opt", ("list", ("str", 32), 16)), "lease_seconds": ("opt", ("int", 10, 3600))},
    "issues.release": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
    "issues.comment": {"id": ("str", 64), "text": ("str", 4096)},
    "issues.close": {"id": ("str", 64), "note": ("opt", ("str", 1024)), "resolution": ("opt", ("enum", ("done", "wontfix", "duplicate")))},
    "issues.reopen": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
    "jobs.run": {"path": ("str", 256), "agent": ("opt", ("str", 256)), "model": ("opt", ("str", 128)), "cmd": ("opt", ("list", ("str", 256), 32)), "attempts": ("opt", ("int", 1, 10)), "env": ("opt", ("enum", ("docker", "modal"))), "config": ("opt", ("str", 256)), "commit": ("opt", ("str", 40))},
    "jobs.cancel": {"job_id": ("str", 64)},
    "judge.submit": {"target": ("opt", ("str", 64)), "commit": ("str", 40), "expect": ("opt", ("float", -1e18, 1e18)), "note": ("opt", ("str", 1024))},
    "pages.publish": {"slug": ("str", 64), "title": ("str", 120), "format": ("enum", ("html", "markdown")), "body": ("opt", ("str", 4096)), "path": ("opt", ("str", 256)), "commit": ("opt", ("str", 40)), "summary": ("opt", ("str", 300)), "pin": ("opt", ("bool",))},
    "review.ask": {"commit": ("str", 40), "branch": ("opt", ("str", 64)), "note": ("opt", ("str", 2048))},
    "review.approve": {"commit": ("str", 40), "verdict": ("enum", ("approve", "request_changes", "comment")), "text": ("str", 2048)},
}

_SEED_SKIP_DIRS = frozenset({".git", "__pycache__", "runs", ".venv"})
_AGENT_DOC_NAMES = frozenset({"AGENTS.MD", "CLAUDE.MD", "GEMINI.MD"})
_ENV_SAFE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
_CID_EPHEMERAL_KEYS = frozenset({"run_id", "mission_dir", "cid", "modal_app", "proxy_url", "seed_path"})


def _canonical_cid_design(cfg: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in cfg.items() if k not in _CID_EPHEMERAL_KEYS}


def _is_stripped_seed_file(name: str, *, keep_agent_docs: bool = False) -> bool:
    low = name.lower()
    if low in _ENV_SAFE_NAMES:
        return False
    if low == ".env" or low.startswith(".env.") or low.endswith(".pem") or low.endswith(".key"):
        return True
    return (not keep_agent_docs) and (name.upper() in _AGENT_DOC_NAMES)


def _copy_seed_tree(src_root: Path, dst_root: Path, *, keep_agent_docs: bool = False) -> None:
    """Copy a seed repository while stripping secrets, out-of-tree symlinks, and target agent docs (S10)."""
    src_resolved = src_root.resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    if (src_resolved / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(src_resolved), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
        )
        if proc.returncode == 0:
            for raw_rel in proc.stdout.split(b"\x00"):
                if not raw_rel:
                    continue
                rel_p = Path(raw_rel.decode("utf-8", errors="surrogateescape"))
                if rel_p.is_absolute() or ".." in rel_p.parts or ".git" in rel_p.parts:
                    continue
                if _is_stripped_seed_file(rel_p.name, keep_agent_docs=keep_agent_docs):
                    continue
                fp = src_resolved / rel_p
                if not fp.exists() and not fp.is_symlink():
                    continue
                if fp.is_dir() and not fp.is_symlink():
                    continue
                dst_fp = dst_root / rel_p
                dst_fp.parent.mkdir(parents=True, exist_ok=True)
                if fp.is_symlink():
                    tgt = fp.resolve(strict=False)
                    if not tgt.is_relative_to(src_resolved) or not tgt.exists() or _is_stripped_seed_file(tgt.name, keep_agent_docs=keep_agent_docs):
                        continue
                    if dst_fp.exists() or dst_fp.is_symlink():
                        dst_fp.unlink()
                    os.symlink(os.readlink(fp), dst_fp)
                elif fp.is_file():
                    shutil.copy2(fp, dst_fp)
            return
    for cur_dir, dirs, files in os.walk(src_resolved, followlinks=False):
        cur_path = Path(cur_dir)
        rel = cur_path.relative_to(src_resolved)
        target_dir = dst_root / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        keep_dirs: list[str] = []
        for d in dirs:
            if d in _SEED_SKIP_DIRS:
                continue
            dp = cur_path / d
            if dp.is_symlink():
                tgt = dp.resolve(strict=False)
                if tgt.is_relative_to(src_resolved) and tgt.exists() and not _is_stripped_seed_file(tgt.name, keep_agent_docs=keep_agent_docs):
                    os.symlink(os.readlink(dp), target_dir / d)
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs
        for fname in files:
            if _is_stripped_seed_file(fname, keep_agent_docs=keep_agent_docs):
                continue
            fp = cur_path / fname
            dst_fp = target_dir / fname
            if fp.is_symlink():
                tgt = fp.resolve(strict=False)
                if not tgt.is_relative_to(src_resolved) or not tgt.exists() or _is_stripped_seed_file(tgt.name, keep_agent_docs=keep_agent_docs):
                    continue
                os.symlink(os.readlink(fp), dst_fp)
            else:
                shutil.copy2(fp, dst_fp)


def _resolve_op_target(args: argparse.Namespace) -> tuple[str, str]:
    url, token = getattr(args, "url", None) or os.environ.get("SWARMORY_URL", ""), getattr(args, "token", None) or os.environ.get("SWARMORY_OP_TOKEN", "")
    if getattr(args, "run", None) and (lf := Path(args.run) / "live.json").is_file():
        d = json.loads(lf.read_text(encoding="utf-8"))
        url, token = url or str(d.get("url") or d.get("server_url") or ""), token or str(d.get("op_token") or "")
    if not url or not token:
        raise SystemExit("error: specify --run <dir> with live.json or --url and --token")
    return url.rstrip("/"), token


def _post_op(url: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    import httpx
    with httpx.Client(timeout=30.0) as client:
        r = client.post(f"{url}/op", headers={"Authorization": f"Bearer {token}"}, json=payload)
        if r.status_code >= 400:
            raise SystemExit(f"op refused ({r.status_code}): {r.text}")
        return r.json()


def build_status_report(run_dir: Path) -> dict[str, Any]:
    f, now = fold_run_state(run_dir), time.time()
    seats, mp = f["seats"], f["main_pulse"]
    paused = [s for s, i in seats.items() if i["paused_until"] > now and i["state"] != "removed"]
    errs = [s for s, i in seats.items() if i["last_error"] and i["state"] != "removed"]
    if f["ended"]: health, reasons = "ended", [f"run ended ({f['end_why']})"]
    elif paused: health, reasons = "paused", [f"{len(paused)} seat(s) paused on upstream backoff"]
    elif errs: health, reasons = "degraded", [f"{len(errs)} seat(s) reported refusals/errors"]
    else: health, reasons = "healthy", [f"{sum(i['state'] != 'removed' for i in seats.values())} active seat(s)"]
    if mp["lands"]: reasons.append(f"{mp['lands']} landed commit(s) on main")
    if mp["conflicts"]: reasons.append(f"{mp['conflicts']} merge conflict(s)")
    return {
        "run_id": f["run_id"], "health": health, "reasons": reasons, "tick": f["tick"], "ended": f["ended"],
        "end_why": f["end_why"], "last_seq": f["last_seq"], "spent": f["spent"], "budget_usd": f["budget_usd"], "main_pulse": mp,
        "seats": {s: {"group": i["group"], "model": i["model"], "state": "paused" if (i["paused_until"] > now and i["state"] != "removed") else i["state"],
                      "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"], "unpriced": i.get("unpriced", 0), "paused_wait_s": round(max(0.0, i["paused_until"] - now), 1), "last_error": i["last_error"]}
                  for s, i in sorted(seats.items())},
    }


def git_diff_run(run_dir: Path, *, branch: str = "main", stat: bool = False) -> str:
    store = Path(run_dir).resolve() / "store.git"
    if not store.is_dir():
        raise FileNotFoundError(f"no git store in {run_dir}")
    flags = ["--stat"] if stat else ["--full-index", "--binary"]
    proc = subprocess.run(["git", "--git-dir", str(store), "diff", *flags, f"refs/seed..refs/heads/{branch}"], capture_output=True, check=True)
    return proc.stdout.decode("utf-8", errors="replace")


def git_apply_run(run_dir: Path, target_repo: Path, *, branch: str = "main", check_only: bool = False) -> str:
    if not (patch := git_diff_run(run_dir, branch=branch)).strip():
        return ""
    subprocess.run(["git", "-C", str(Path(target_repo).resolve()), "apply", *(["--check"] if check_only else [])], input=patch, text=True, check=True)
    return patch


def export_run_bundle(run_dir: Path, dest: Path, *, fmt: str = "bundle") -> dict[str, Any]:
    run, out = Path(run_dir).resolve(), Path(dest).resolve()
    if fmt == "trajectories":
        return {"format": "trajectories", "dest": str(out), "trajectories": export_trajectories(run, out)}
    if fmt != "bundle":
        raise ValueError(f"unsupported export format: {fmt!r}")
    out.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    if (db := run / "events.sqlite").is_file():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as sc, sqlite3.connect(str(out / "events.sqlite")) as dc:
            sc.backup(dc)
        copied.append("events.sqlite")
    for sub in ("traces", "llm_calls", "jobs", "store.git", "mission", "ext"):
        if (run / sub).is_dir():
            shutil.copytree(run / sub, out / sub, dirs_exist_ok=True)
            copied.append(sub)
    for fn in ("config.json", "design.toml", "BRIEF.md"):
        if (run / fn).is_file():
            shutil.copy2(run / fn, out / fn)
            copied.append(fn)
    return {"format": "bundle", "dest": str(out), "files": copied}


def prepare_run_config(args: argparse.Namespace) -> tuple[dict[str, Any], Path, Path | None, Path | None, str | None, Path | None]:
    auto_design: Path | None = None
    if not args.design and not args.team:
        for raw_dir in (getattr(args, "mission", None), getattr(args, "path", None)):
            if raw_dir:
                cand = Path(raw_dir).resolve()
                cand_dir = cand if cand.is_dir() else cand.parent
                if (cand_dir / "design.toml").is_file():
                    auto_design = cand_dir / "design.toml"
                    args.design = str(auto_design)
                    break
    if args.design: design = load_design(Path(args.design), kits_dir=KITS_DIR)
    elif args.team: design = load_design(parse_team_spec(args.team, kit=args.kit), kits_dir=KITS_DIR)
    else: raise SystemExit("error: specify --design <path> or --team harness:model[=count]")
    if args.budget is not None:
        raw_b = str(args.budget).strip().lower()
        if raw_b in ("none", "null", "off", "uncapped", "unlimited"):
            if isinstance(design.get("budget"), dict):
                design["budget"].pop("usd", None)
        else:
            try:
                design.setdefault("budget", {})["usd"] = float(raw_b)
            except ValueError:
                raise SystemExit(f"error: invalid --budget value {args.budget!r} (expected float or 'none')") from None
    run_id = f"run-{secrets.token_hex(4)}"
    run_dir = Path(args.out).resolve() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    mission_dir = mission_data = seed_src = None
    if raw_m := getattr(args, "mission", None):
        mp = Path(raw_m).resolve()
        mission_dir, mission_data = (mp if mp.is_dir() else mp.parent), load_mission(mp)
        seed_src = (mission_dir / "seed") if (mission_dir / "seed").is_dir() else mission_dir
    elif raw_p := getattr(args, "path", None):
        pp = Path(raw_p).resolve()
        if not pp.exists(): raise SystemExit(f"error: path not found: {pp}")
        if (pp / "mission.toml").is_file():
            mission_dir, mission_data = pp, load_mission(pp)
            seed_src = (pp / "seed") if (pp / "seed").is_dir() else pp
        elif pp.is_dir():
            seed_src = pp

    brief_text: str | None = None
    if args.goal:
        gstr = str(args.goal)
        try:
            is_goal_file = "\n" not in gstr and len(gstr) <= 240 and Path(gstr).is_file()
        except OSError:
            is_goal_file = False
        brief_text = Path(gstr).read_text(encoding="utf-8") if is_goal_file else (gstr.rstrip() + "\n")
    elif seed_src and (seed_src / "BRIEF.md").is_file():
        brief_text = (seed_src / "BRIEF.md").read_text(encoding="utf-8")
    elif mission_dir and (mission_dir / "BRIEF.md").is_file():
        brief_text = (mission_dir / "BRIEF.md").read_text(encoding="utf-8")
    if brief_text is not None:
        (run_dir / "BRIEF.md").write_text(brief_text, encoding="utf-8")

    staged_seed, eff_seed = None, seed_src
    if any(e.get("use") == "git_repo" for e in design.get("extension") or ()) and (seed_src is not None or brief_text is not None):
        staged_seed = Path(tempfile.mkdtemp(prefix="swarmory-seed-"))
        if seed_src is not None and seed_src.is_dir():
            _copy_seed_tree(seed_src, staged_seed, keep_agent_docs=bool(getattr(args, "keep_agent_docs", False)))
        if brief_text is not None:
            (staged_seed / "BRIEF.md").write_text(brief_text, encoding="utf-8")
        eff_seed = staged_seed

    cli_seconds = getattr(args, "seconds", None)
    eff_seconds = cli_seconds if cli_seconds is not None else ((design.get("budget") or {}).get("seconds") or 300)
    cfg: dict[str, Any] = {**design, "run_id": run_id, "sandbox_kind": args.sandbox, "seconds": eff_seconds}
    if cli_seconds is not None and isinstance(cfg.get("budget"), dict) and "seconds" in cfg["budget"]:
        cfg["budget"] = {**cfg["budget"], "seconds": eff_seconds}
    if brief_text is not None: cfg["brief"] = brief_text
    if mission_data is not None and mission_dir is not None:
        cfg["mission"], cfg["mission_dir"] = mission_data, str(mission_dir)
    return cfg, run_dir, eff_seed, mission_dir, brief_text, staged_seed


async def _run_swarm_async(args: argparse.Namespace) -> int:
    from swarmory.launcher import PreflightError, preflight
    cfg, run_dir, seed_path, mission_dir, brief_text, staged_seed = prepare_run_config(args)
    eff_seconds = cfg.get("seconds") or (cfg.get("budget") or {}).get("seconds") or 300
    cfg["seconds"] = eff_seconds
    try:
        try:
            pf = preflight(cfg, sandbox_kind=args.sandbox, subscription=args.subscription, upstream_proxy=args.upstream_proxy,
                           check_cli=(args.sandbox == "local"), verify_keys=not bool(args.upstream_proxy))
        except PreflightError as exc: raise SystemExit(f"preflight failed: {exc}") from None
        for warn in pf.get("warnings") or ():
            print(f"warning: {warn}", file=sys.stderr)
        if args.sandbox == "modal":
            import importlib.util
            if importlib.util.find_spec("modal") is None:
                raise SystemExit('error: Modal sandbox requires the modal extra. Install with:\n  uv sync --extra modal\n  # or: uv tool install "git+https://github.com/vtrivedy/swarmory[modal]"')

        ext_base = Path(args.design).resolve().parent if args.design else None
        exts, hashes = load_extensions(
            [({**e, "seed_path": str(seed_path)} if e.get("use") == "git_repo" and seed_path and "seed_path" not in e else e) for e in cfg["extension"]],
            base_dir=ext_base,
        )
        cfg["cid"] = compute_cid(_canonical_cid_design(cfg), hashes)
        (run_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        if args.sandbox == "modal":
            from swarmory.sandboxes import run_modal_swarm
            res = await run_modal_swarm(cfg, run_dir=run_dir, seed_path=seed_path, mission_dir=mission_dir, brief_text=brief_text,
                                        ext_base_dir=ext_base, subscription=args.subscription, upstream_proxy=args.upstream_proxy, seconds=eff_seconds)
            st = fold_run_state(run_dir) if (run_dir / "events.sqlite").is_file() else {}
            print(f"{cfg['run_id']} ended={st.get('ended', True)} tick={st.get('tick', 0)} usd=${st.get('spent', {}).get('usd', 0.0):.4f} app={res.get('app_name', '')}")
            return 0

        import uvicorn
        from swarmory.guide import write_guides
        from swarmory.launcher import AsyncLauncher
        from swarmory.proxy.server import ProxyServer, create_app as create_proxy_app
        from swarmory.sandboxes import make_sandbox
        from swarmory.server import create_app

        sec = {k: secrets.token_hex(32 if k == "secret" else 16) for k in ("secret", "op", "view", "gateway")}
        rt = Runtime(run_dir, cfg, sec, extensions=exts)
        write_guides(run_dir, list(rt.seats.values()), extensions=exts, actions=rt.exts.actions, mission=cfg.get("mission"), design=cfg)
        server_app = create_app(rt)
        srv = uvicorn.Server(uvicorn.Config(server_app, host="127.0.0.1", port=0, log_level="warning"))
        srv_task = asyncio.create_task(srv.serve())
        while not srv.started: await asyncio.sleep(0.02)
        server_url = f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}"

        proxy = ProxyServer(runs={cfg["run_id"]: (server_url, rt.gw_auth)}, default_run=cfg["run_id"], subscription=args.subscription,
                            upstream_proxy=args.upstream_proxy, record_llm_dir=(run_dir / "llm_calls") if args.record_llm else None)
        px_srv = uvicorn.Server(uvicorn.Config(create_proxy_app(proxy), host="127.0.0.1", port=0, log_level="warning"))
        px_task = asyncio.create_task(px_srv.serve())
        while not px_srv.started: await asyncio.sleep(0.02)
        proxy_url = f"http://127.0.0.1:{px_srv.servers[0].sockets[0].getsockname()[1]}"
        rt.config["proxy_url"] = proxy_url

        (run_dir / "live.json").write_text(json.dumps({"run_id": cfg["run_id"], "url": server_url, "proxy_url": proxy_url, "op_token": rt.op_token, "view_token": rt.view_token}, indent=2), encoding="utf-8")
        launcher = AsyncLauncher(rt, make_sandbox("local"), server_url=server_url, proxy_url=proxy_url, run_timeout_seconds=eff_seconds)
        server_app.state.server_runtime.op_callback = launcher.reconcile_op
        try:
            res = await launcher.run(timeout_seconds=eff_seconds)
            print(f"{cfg['run_id']} ended={res['ended']} tick={res['tick']} usd=${rt.budgets.spent_of('run', 'usd'):.4f}")
            return 0
        finally:
            try:
                (run_dir / "live.json").unlink(missing_ok=True)
            except OSError:
                pass
            px_srv.should_exit = srv.should_exit = True
            await asyncio.gather(px_task, srv_task, return_exceptions=True)
            await proxy.aclose()
            rt.close()
    finally:
        if staged_seed is not None: shutil.rmtree(staged_seed, ignore_errors=True)


def _cmd_status(args: argparse.Namespace) -> int:
    r = build_status_report(Path(args.run))
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    mp = r["main_pulse"]
    unp = int(r["spent"].get("unpriced") or 0)
    unp_s = f"  unpriced={unp}" if unp else ""
    print(f"{r['run_id']}  health={r['health']}  tick={r['tick']}  usd=${r['spent']['usd']:.4f}  tokens={r['spent']['tokens']}{unp_s}")
    print(f"  why: {'; '.join(r['reasons'])}")
    print(f"  main: {mp['lands']} lands, {mp['pushes']} pushes, {mp['conflicts']} conflicts ({' '.join(f'{b}:{s[:8]}' for b, s in mp['tips'].items()) or 'none'})")
    groups = {info["group"] for info in r["seats"].values()}
    show_group = len(groups) > 1 or any(g != "all" for g in groups)
    for seat, info in r["seats"].items():
        grp_col = f"{info['group']:8s} " if show_group else ""
        print(f"  {seat:16s} {grp_col}{info['state']:8s} turn={info['turn']:<3d} ${info['usd']:.4f}" + (f"  err={info['last_error']}" if info["last_error"] else ""))
    return 0


def _cmd_view(args: argparse.Namespace) -> int:
    import uvicorn
    from swarmory.viewer import ViewerState, create_viewer_app
    ui = Path(args.ui) if getattr(args, "ui", None) else None
    state = ViewerState(run_dir=Path(args.run), view_token=args.token or "", ui_path=ui)
    print(f"viewer listening on http://{args.host}:{args.port}/")
    try: uvicorn.run(create_viewer_app(state), host=args.host, port=args.port, log_level="warning")
    finally: state.close()
    return 0


def _cmd_mcp(_args: argparse.Namespace) -> int:
    from swarmory.mcp import serve_stdio
    return serve_stdio()


def _cmd_op_simple(args: argparse.Namespace) -> int:
    url, token = _resolve_op_target(args)
    if args.cmd == "steer": payload = {"action": "steer", "key": f"steer-{secrets.token_hex(4)}", "text": args.text, "to": args.to}
    elif args.cmd == "stop": payload = {"action": "stop", "key": f"stop-{secrets.token_hex(4)}", "why": args.why}
    elif args.cmd == "budget":
        if not (lims := {k: float(v) for k, v in (("usd", args.usd), ("tokens", args.tokens)) if v is not None}):
            raise SystemExit("error: specify --usd and/or --tokens")
        payload = {"action": "budget", "key": f"budget-{secrets.token_hex(4)}", "node": args.node, "limits": lims}
    elif args.seat_cmd == "add":
        seat = {"name": args.name, "group": args.group, **{k: getattr(args, k) for k in ("harness", "model") if getattr(args, k)}}
        payload = {"action": "add", "key": f"add-{args.name}-{secrets.token_hex(3)}", "seat": seat}
    elif args.seat_cmd == "remove": payload = {"action": "remove", "key": f"rm-{args.name}-{secrets.token_hex(3)}", "seat": args.name}
    else: payload = {"action": "restart", "key": f"rs-{args.name}-{secrets.token_hex(3)}", "seat": args.name, "reset_to": args.reset_to, "fresh_session": bool(args.fresh_session)}
    ev = _post_op(url, token, payload)
    print(json.dumps(ev) if args.json else f"{payload['action']} seq={ev['seq']}")
    return 0


def _cmd_diff_or_apply(args: argparse.Namespace) -> int:
    try:
        if args.cmd == "diff":
            if out := git_diff_run(Path(args.run), branch=args.branch, stat=args.stat): sys.stdout.write(out)
        else:
            patch = git_apply_run(Path(args.run), Path(args.to), branch=args.branch, check_only=args.check)
            print("nothing to apply" if not patch else ("patch applies cleanly" if args.check else f"applied {len(patch.splitlines())} diff lines to {args.to}"))
    except FileNotFoundError as exc: raise SystemExit(f"error: {exc}") from None
    return 0


def _cmd_why(args: argparse.Namespace) -> int:
    res = why_event(Path(args.run), args.seat, seq=args.seq)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        groups = res.get("groups") or [res.get("group", "all")]
        show_group = len(groups) > 1 or res.get("group") != "all"
        grp_part = f" group={res['group']}" if show_group else ""
        print(f"why run={res['run']} seat={res['seat']}{grp_part} max_seen_cursor={res['max_seen_cursor']}")
        for e in res["events"]:
            print(f"  #{e['seq']} {e['kind']} -> {e['verdict']} ({e['reason']})")
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    res = compare_runs([Path(r) for r in args.runs], equal_budget=not args.no_equal_budget, budget_usd=args.budget_usd)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    cap_s = f"${res['budget_usd']:.4f}" if res["budget_usd"] is not None else "uncapped"
    print(f"compare (budget={cap_s})")
    for r in res["runs"]:
        print(f"  {r['run']:24s} usd=${r['usd']:.4f} msgs={r['messages']} bcast={r['broadcasts']} silent={r['silent_seat_frac']:.0%} lands={r['lands']} scores={r['best_score']}")
    return 0


def _run_try_checks() -> Any:
    from swarmory.selftest import run_try_checks
    return run_try_checks()


def _cmd_try(args: argparse.Namespace) -> int:
    res = asyncio.run(_run_try_checks())
    if args.json: print(json.dumps(res, indent=2))
    else:
        for c in res["checks"]: print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']}")
        print(f"{sum(c['ok'] for c in res['checks'])}/{len(res['checks'])} PASS  Digest: {res['digest']}")
    return 0 if res["ok"] else 1


def _coerce_cli_val(raw: str, spec: tuple | None = None) -> Any:
    if spec is not None:
        tag = spec[0]
        if tag == "opt": return _coerce_cli_val(raw, spec[1])
        if tag in ("str", "enum", "seat"): return raw
        if tag == "int": return int(raw)
        if tag == "float": return float(raw)
        if tag == "bool":
            if (low := raw.strip().lower()) in ("true", "1", "yes"): return True
            if low in ("false", "0", "no"): return False
            raise ValueError(f"expected bool, got {raw!r}")
        if tag == "list":
            items = json.loads(raw) if raw.startswith("[") else [x.strip() for x in raw.split(",") if x.strip()]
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


def _parse_act_body(action: str, raw_json_body: str | None, raw_body: str | None, extra: list[str]) -> dict[str, Any]:
    schema = BUILTIN_ACTION_SCHEMAS.get(action, {})
    body: dict[str, Any] = {}
    if raw_json_body is not None:
        try:
            parsed = json.loads(raw_json_body)
        except ValueError as exc:
            raise SystemExit(f"error: --json-body must be a valid JSON object ({exc})") from None
        if not isinstance(parsed, dict):
            raise SystemExit("error: --json-body must be a JSON object")
        body.update(parsed)
    pairs: dict[str, list[str]] = {}
    i = 0
    while i < len(extra):
        if not (tok := extra[i]).startswith("--"): raise SystemExit(f"unexpected argument {tok!r} for swarmory act")
        kp = tok[2:]
        if "=" in kp: fn, fv, i = *kp.split("=", 1), i + 1
        elif i + 1 < len(extra) and not extra[i + 1].startswith("--"): fn, fv, i = kp, extra[i + 1], i + 2
        else: fn, fv, i = kp, "true", i + 1
        pairs.setdefault(fn.replace("-", "_"), []).append(fv)
    if raw_body is not None:
        if raw_json_body is not None:
            if "body" in schema or not schema:
                pairs.setdefault("body", []).append(raw_body)
            else:
                raise SystemExit("error: cannot pass both --json-body and --body for this action")
        else:
            has_body_field = "body" in schema or (not schema and bool(pairs))
            used_as_envelope = False
            if not has_body_field or not pairs:
                try:
                    parsed_b = json.loads(raw_body)
                except ValueError:
                    parsed_b = None
                if isinstance(parsed_b, dict) and (not has_body_field or not schema or any(k in schema for k in parsed_b)):
                    body.update(parsed_b)
                    used_as_envelope = True
            if not used_as_envelope:
                if has_body_field:
                    pairs.setdefault("body", []).append(raw_body)
                else:
                    raise SystemExit("error: --body must be a JSON object for this action (or use --json-body)")
    for fn, vals in pairs.items():
        sp = schema.get(fn)
        is_list = sp is not None and (sp[0] == "list" or (sp[0] == "opt" and sp[1][0] == "list"))
        if is_list or len(vals) > 1:
            esp = (sp[1] if sp[0] == "list" else sp[1][1]) if is_list else None
            items: list[Any] = []
            for v in vals:
                if v.startswith("["): items.extend(_coerce_cli_val(str(x), esp) for x in json.loads(v))
                elif len(vals) == 1 and "," in v and is_list: items.extend(_coerce_cli_val(x.strip(), esp) for x in v.split(",") if x.strip())
                else: items.append(_coerce_cli_val(v, esp))
            body[fn] = items
        else:
            body[fn] = _coerce_cli_val(vals[0], sp)
    return body


def _cmd_act(args: argparse.Namespace, extra: list[str]) -> int:
    from swarmory.client import Refused, SeatClient
    body = _parse_act_body(args.action, getattr(args, "json_body", None), args.body, extra)
    try: print(json.dumps(SeatClient.from_env().act(args.action, body, key=args.key, to=args.to, on=args.on)))
    except Refused as exc:
        print(json.dumps({"error": exc.error, "detail": exc.detail, "status": exc.status}), file=sys.stderr)
        return 1
    return 0


def _cmd_read(args: argparse.Namespace, extra: list[str]) -> int:
    from swarmory.client import Refused, SeatClient
    ext = (args.ext or "").strip()
    if not ext or "/" in ext or "\\" in ext or ".." in ext:
        raise SystemExit(f"error: invalid extension name {ext!r}")
    params: dict[str, str] = {}
    i = 0
    while i < len(extra):
        if not (tok := extra[i]).startswith("--"):
            raise SystemExit(f"unexpected argument {tok!r} for swarmory read")
        kp = tok[2:]
        if "=" in kp:
            fn, fv, i = *kp.split("=", 1), i + 1
        elif i + 1 < len(extra) and not extra[i + 1].startswith("--"):
            fn, fv, i = kp, extra[i + 1], i + 2
        else:
            fn, fv, i = kp, "true", i + 1
        params[fn.replace("-", "_")] = fv
    try:
        client = SeatClient.from_env()
        data = client.view_brief() if ext == "brief" else client.view(ext, params or None)
        print(json.dumps(data, indent=2))
    except Refused as exc:
        print(json.dumps({"error": exc.error, "detail": exc.detail, "status": exc.status}), file=sys.stderr)
        return 1
    return 0


def _cmd_git_credential(args: argparse.Namespace) -> int:
    from swarmory.client import read_seat_token
    if (args.op or "get").strip().lower() != "get": return 0
    attrs = {k.strip(): v.strip() for ln in sys.stdin.read().splitlines() if "=" in ln for k, v in (ln.split("=", 1),)}
    if (surl := os.environ.get("SWARMORY_URL", "")) and attrs.get("host"):
        exp = urlsplit(surl)
        if attrs["host"] not in (exp.netloc or exp.hostname or "", exp.hostname or ""): return 0
    seat, token = os.environ.get("SWARMORY_SEAT", ""), read_seat_token()
    if not seat or not token: return 1
    sys.stdout.write(f"username={seat}\npassword={token}\n")
    return 0


def _cmd_inbox(args: argparse.Namespace) -> int:
    from swarmory.client import SeatClient
    client = SeatClient.from_env()
    res = client.deliver(after=args.after, limit=args.limit, wait=0.0 if args.hook else float(args.wait))
    events = res.get("events") or []
    if args.hook:
        events = [e for e in events if e.get("by") != client.seat]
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


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="swarmory", description="Swarmory v4 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    def _op_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", help="Path to active run directory containing live.json")
        p.add_argument("--url", help="Override live server URL (or SWARMORY_URL)")
        p.add_argument("--token", help="Override operator bearer token (or SWARMORY_OP_TOKEN)")
        p.add_argument("--json", action="store_true", help="Output raw JSON")

    pr = sub.add_parser("run", help="Launch a swarm run")
    pr.add_argument("path", nargs="?", help="Optional project folder or mission directory")
    for f, kw in (
        ("--goal", {"help": "Inline mission goal text or path to a BRIEF.md file"}),
        ("--mission", {"help": "Path to a mission directory or mission.toml"}),
        ("--design", {"help": "Path to a design.toml file"}),
        ("--team", {"help": "Quick team spec, e.g. 'claude-code:claude-sonnet-4-6=3,codex:gpt-5.4-mini=2'"}),
        ("--kit", {"default": "team", "help": "Kit preset(s) when using --team, comma-separated (e.g. team, chat, eval,blind; default: team)"}),
        ("--budget", {"type": str, "default": None, "help": "USD spend cap (float, or 'none' for uncapped; omits clobbering design.toml)"}),
        ("--seconds", {"type": int, "default": None, "help": "Wall-clock run timeout in seconds (default: budget.seconds or 300)"}),
        ("--sandbox", {"choices": ("local", "modal"), "default": "local", "help": "Seat execution backend (default: local)"}),
        ("--subscription", {"action": "store_true", "help": "Use local OAuth/subscription credentials (<= 10 seats)"}),
        ("--upstream-proxy", {"help": "OpenAI-compatible upstream proxy URL (vLLM, LiteLLM, OpenRouter)"}),
        ("--record-llm", {"action": "store_true", "help": "Record raw LLM request/response payloads to llm_calls/"}),
        ("--keep-agent-docs", {"action": "store_true", "help": "Keep target repo AGENTS.md/CLAUDE.md/GEMINI.md in staged seed copy"}),
        ("--out", {"default": "runs", "help": "Parent directory for run output folders (default: runs)"}),
    ):
        pr.add_argument(f, **kw)
    pr.set_defaults(fn=lambda a: asyncio.run(_run_swarm_async(a)))

    ps = sub.add_parser("status", help="Show self-explaining run status")
    ps.add_argument("run", help="Path to run directory")
    ps.add_argument("--json", action="store_true", help="Output raw JSON")
    ps.set_defaults(fn=_cmd_status)

    pv = sub.add_parser("view", help="Serve read-only web viewer")
    pv.add_argument("run", help="Path to run directory")
    pv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    pv.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    pv.add_argument("--token", default="", help="Optional bearer token required to access viewer")
    pv.add_argument("--ui", default=None, help="Path to custom HTML viewer file to serve instead of built-in UI")
    pv.set_defaults(fn=_cmd_view)

    pmcp = sub.add_parser("mcp", help="Run stdlib stdio MCP server for launching, steering, and inspecting runs")
    pmcp.set_defaults(fn=_cmd_mcp)

    pst = sub.add_parser("steer", help="Send operator steer")
    pst.add_argument("text", help="Steer message text")
    pst.add_argument("--to", default=None, help="Target seat or group name (default: broadcast)")
    _op_flags(pst)
    pst.set_defaults(fn=_cmd_op_simple)

    psp = sub.add_parser("stop", help="Stop live run")
    psp.add_argument("--why", default="operator", help="Stop reason recorded in sys.end")
    _op_flags(psp)
    psp.set_defaults(fn=_cmd_op_simple)

    pseat = sub.add_parser("seat", help="Manage live seats")
    ssub = pseat.add_subparsers(dest="seat_cmd", required=True)
    for sc, shelp in (("add", "Add a seat to a live run"), ("remove", "Remove a seat from a live run"), ("restart", "Restart a seat in a live run")):
        p = ssub.add_parser(sc, help=shelp)
        p.add_argument("name", help="Seat name")
        _op_flags(p)
        if sc == "add":
            p.add_argument("--group", default="all", help="Seat group name (default: all)")
            p.add_argument("--harness", help="Harness name (claude-code, codex, agy, mock)")
            p.add_argument("--model", help="Model identifier")
        elif sc == "restart":
            p.add_argument("--reset-to", default=None, help="Git ref or SHA to reset workspace to")
            p.add_argument("--fresh-session", action="store_true", help="Start a fresh harness session")
        p.set_defaults(fn=_cmd_op_simple)

    pb = sub.add_parser("budget", help="Update live budget limits")
    pb.add_argument("node", help="Budget node: 'run', 'group/<g>', or 'seat/<s>'")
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

    pw = sub.add_parser("why", help="Explain event visibility and refusals")
    pw.add_argument("run", help="Path to run directory")
    pw.add_argument("seat", help="Seat name to inspect")
    pw.add_argument("--seq", type=int, default=None, help="Specific event sequence number to explain")
    pw.add_argument("--json", action="store_true", help="Output raw JSON")
    pw.set_defaults(fn=_cmd_why)

    pf = sub.add_parser("fork", help="Fork a run at sequence number")
    pf.add_argument("run", help="Path to source run directory")
    pf.add_argument("at_seq", type=int, help="Event sequence number to truncate at")
    pf.add_argument("--out", required=True, help="Parent directory for forked run folder")
    pf.set_defaults(fn=lambda a: (print(str(fork_run(Path(a.run), a.at_seq, Path(a.out)))), 0)[1])

    pc = sub.add_parser("compare", help="Equal-budget comparison across runs")
    pc.add_argument("runs", nargs="+", help="Paths to run directories to compare")
    pc.add_argument("--budget-usd", type=float, default=None, help="Explicit USD cutoff for comparison")
    pc.add_argument("--no-equal-budget", action="store_true", help="Disable auto-capping to smallest run spend")
    pc.add_argument("--json", action="store_true", help="Output raw JSON")
    pc.set_defaults(fn=_cmd_compare)

    pt = sub.add_parser("try", help="Run zero-credential offline smoke verification")
    pt.add_argument("--json", action="store_true", help="Output raw JSON")
    pt.set_defaults(fn=_cmd_try)

    pa = sub.add_parser("act", help="Agent CLI: submit a coordination act")
    pa.add_argument("action", help="Action name, e.g. channels.send, issues.claim_next, git.land")
    for f, kw in (
        ("--to", {"help": "Optional target seat or group"}),
        ("--on", {"type": int, "help": "Optional referenced event sequence number"}),
        ("--key", {"help": "Optional idempotency key"}),
        ("--json-body", {"help": "Optional raw JSON object body (merged with extra --field flags)"}),
        ("--body", {"help": "Action body field (plain text for issues.open/pages.publish) or JSON object body"}),
        ("--json", {"action": "store_true", "help": "Output raw JSON"}),
    ):
        pa.add_argument(f, **kw)
    pa.set_defaults(fn=_cmd_act, accept_extra=True)

    prd = sub.add_parser("read", help="Agent CLI: read extension snapshot (GET /view/<ext> or /view/brief)")
    prd.add_argument("ext", help="Extension name (issues, channels, jobs, git_repo, brief, or custom)")
    prd.set_defaults(fn=_cmd_read, accept_extra=True)

    pgc = sub.add_parser("git-credential", help="Agent CLI: git credential helper")
    pgc.add_argument("op", nargs="?", default="get", help="Git credential operation (default: get)")
    pgc.set_defaults(fn=_cmd_git_credential)

    pi = sub.add_parser("inbox", help="Agent CLI: fetch unread events")
    for f, kw in (
        ("--hook", {"action": "store_true", "help": "Emit harness hook JSON when unread events exist"}),
        ("--after", {"type": int, "help": "Fetch events after this cursor"}),
        ("--limit", {"type": int, "default": 50, "help": "Max events to return (default: 50)"}),
        ("--wait", {"type": float, "default": 0.0, "help": "Long-poll wait seconds (default: 0)"}),
        ("--json", {"action": "store_true", "help": "Output raw JSON"}),
    ):
        pi.add_argument(f, **kw)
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

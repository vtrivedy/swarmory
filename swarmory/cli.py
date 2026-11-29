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

BUILTIN_VERB_SCHEMAS: dict[str, dict[str, tuple]] = {
    "channels.create": {"name": ("str", 40), "about": ("opt", ("str", 200))},
    "channels.join": {"channel": ("str", 40)},
    "channels.leave": {"channel": ("str", 40)},
    "channels.send": {"channel": ("str", 40), "text": ("str", 4096), "thread_id": ("opt", ("str", 64))},
    "git.land": {"commit": ("opt", ("str", 40)), "branch": ("opt", ("str", 64)), "message": ("opt", ("str", 512))},
    "issues.open": {"title": ("str", 200), "body": ("opt", ("str", 4096)), "tags": ("opt", ("list", ("str", 32), 16)), "needs": ("opt", ("list", ("str", 64), 32)), "priority": ("opt", ("int", 0, 100))},
    "issues.claim": {"id": ("str", 64), "lease_seconds": ("opt", ("int", 10, 3600))},
    "issues.claim_next": {"tags": ("opt", ("list", ("str", 32), 16)), "lease_seconds": ("opt", ("int", 10, 3600))},
    "issues.release": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
    "issues.comment": {"id": ("str", 64), "text": ("str", 4096)},
    "issues.close": {"id": ("str", 64), "resolution": ("opt", ("str", 32)), "note": ("opt", ("str", 1024))},
    "issues.reopen": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
    "jobs.run": {"path": ("str", 256), "agent": ("opt", ("str", 64)), "model": ("opt", ("str", 128)), "cmd": ("opt", ("list", ("str", 256), 32)), "attempts": ("opt", ("int", 1, 10)), "env": ("opt", ("enum", ("docker", "modal"))), "config": ("opt", ("str", 256))},
    "jobs.cancel": {"job_id": ("str", 64)},
    "judge.submit": {"target": ("opt", ("str", 64)), "commit": ("str", 40), "expect": ("opt", ("float", -1e18, 1e18)), "note": ("opt", ("str", 1024))},
    "review.ask": {"commit": ("str", 40), "branch": ("opt", ("str", 64)), "note": ("opt", ("str", 4096))},
    "review.approve": {"commit": ("str", 40), "verdict": ("str", 32), "text": ("str", 4096)},
}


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
                      "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"], "paused_wait_s": round(max(0.0, i["paused_until"] - now), 1), "last_error": i["last_error"]}
                  for s, i in sorted(seats.items())},
    }


def git_diff_run(run_dir: Path, *, branch: str = "main", stat: bool = False) -> str:
    store = Path(run_dir).resolve() / "store.git"
    if not store.is_dir():
        raise FileNotFoundError(f"no git store in {run_dir}")
    flags = ["--stat"] if stat else ["--full-index", "--binary"]
    return subprocess.run(["git", "--git-dir", str(store), "diff", *flags, f"refs/seed..refs/heads/{branch}"], capture_output=True, text=True, check=True).stdout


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
    for sub in ("traces", "llm_calls", "store.git", "mission"):
        if (run / sub).is_dir():
            shutil.copytree(run / sub, out / sub, dirs_exist_ok=True)
            copied.append(sub)
    for fn in ("config.json", "design.toml", "BRIEF.md"):
        if (run / fn).is_file():
            shutil.copy2(run / fn, out / fn)
            copied.append(fn)
    return {"format": "bundle", "dest": str(out), "files": copied}


def prepare_run_config(args: argparse.Namespace) -> tuple[dict[str, Any], Path, Path | None, Path | None, str | None, Path | None]:
    if args.design: design = load_design(Path(args.design), kits_dir=KITS_DIR)
    elif args.team: design = load_design(parse_team_spec(args.team, kit=args.kit), kits_dir=KITS_DIR)
    else: raise SystemExit("error: specify --design <path> or --team harness:model[=count]")
    if args.blind: design["proxy_policy"] = load_proxy_policy({**(design.get("proxy_policy") or {}), "blind": True})
    if args.budget is not None: design.setdefault("budget", {})["usd"] = float(args.budget)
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
            shutil.copytree(seed_src, staged_seed, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "__pycache__", "runs", ".venv"))
        if brief_text is not None:
            (staged_seed / "BRIEF.md").write_text(brief_text, encoding="utf-8")
        eff_seed = staged_seed

    cfg: dict[str, Any] = {**design, "run_id": run_id, "sandbox_kind": args.sandbox}
    if brief_text is not None: cfg["brief"] = brief_text
    if mission_data is not None and mission_dir is not None:
        cfg["mission"], cfg["mission_dir"] = mission_data, str(mission_dir)
    return cfg, run_dir, eff_seed, mission_dir, brief_text, staged_seed


async def _run_swarm_async(args: argparse.Namespace) -> int:
    from swarmory.launcher import PreflightError, preflight
    cfg, run_dir, seed_path, mission_dir, brief_text, staged_seed = prepare_run_config(args)
    try:
        try: preflight(cfg, sandbox_kind=args.sandbox, subscription=args.subscription, upstream_proxy=args.upstream_proxy, verify_keys=not bool(args.upstream_proxy))
        except PreflightError as exc: raise SystemExit(f"preflight failed: {exc}") from None

        exts, hashes = load_extensions([({**e, "seed_path": str(seed_path)} if e.get("use") == "git_repo" and seed_path and "seed_path" not in e else e) for e in cfg["extension"]])
        cfg["cid"] = compute_cid(cfg, hashes)
        (run_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        if args.sandbox == "modal":
            from swarmory.sandboxes import run_modal_swarm
            res = await run_modal_swarm(cfg, run_dir=run_dir, seed_path=seed_path, mission_dir=mission_dir, brief_text=brief_text,
                                        subscription=args.subscription, upstream_proxy=args.upstream_proxy, seconds=args.seconds)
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
        write_guides(run_dir, list(rt.seats.values()), extensions=exts, verbs=rt.exts.verbs, mission=cfg.get("mission"), design=cfg)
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

        (run_dir / "live.json").write_text(json.dumps({"run_id": cfg["run_id"], "url": server_url, "proxy_url": proxy_url, "op_token": rt.op_token, "view_token": rt.view_token}, indent=2), encoding="utf-8")
        launcher = AsyncLauncher(rt, make_sandbox("local"), server_url=server_url, proxy_url=proxy_url, run_timeout_seconds=args.seconds)
        server_app.state.server_runtime.op_callback = launcher.reconcile_op
        try:
            res = await launcher.run(timeout_seconds=args.seconds)
            print(f"{cfg['run_id']} ended={res['ended']} tick={res['tick']} usd=${rt.budgets.spent_of('run', 'usd'):.4f}")
            return 0
        finally:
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
    print(f"{r['run_id']}  health={r['health']}  tick={r['tick']}  usd=${r['spent']['usd']:.4f}  tokens={r['spent']['tokens']}")
    print(f"  why: {'; '.join(r['reasons'])}")
    print(f"  main: {mp['lands']} lands, {mp['pushes']} pushes, {mp['conflicts']} conflicts ({' '.join(f'{b}:{s[:8]}' for b, s in mp['tips'].items()) or 'none'})")
    for seat, info in r["seats"].items():
        print(f"  {seat:16s} {info['group']:8s} {info['state']:8s} turn={info['turn']:<3d} ${info['usd']:.4f}" + (f"  err={info['last_error']}" if info["last_error"] else ""))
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
    if args.cmd == "steer": payload = {"verb": "steer", "key": f"steer-{secrets.token_hex(4)}", "text": args.text, "to": args.to}
    elif args.cmd == "stop": payload = {"verb": "stop", "key": f"stop-{secrets.token_hex(4)}", "why": args.why}
    elif args.cmd == "budget":
        if not (lims := {k: float(v) for k, v in (("usd", args.usd), ("tokens", args.tokens)) if v is not None}):
            raise SystemExit("error: specify --usd and/or --tokens")
        payload = {"verb": "budget", "key": f"budget-{secrets.token_hex(4)}", "node": args.node, "limits": lims}
    elif args.seat_cmd == "add":
        seat = {"name": args.name, "group": args.group, **{k: getattr(args, k) for k in ("harness", "model") if getattr(args, k)}}
        payload = {"verb": "add", "key": f"add-{args.name}-{secrets.token_hex(3)}", "seat": seat}
    elif args.seat_cmd == "remove": payload = {"verb": "remove", "key": f"rm-{args.name}-{secrets.token_hex(3)}", "seat": args.name}
    else: payload = {"verb": "restart", "key": f"rs-{args.name}-{secrets.token_hex(3)}", "seat": args.name, "reset_to": args.reset_to, "fresh_session": bool(args.fresh_session)}
    ev = _post_op(url, token, payload)
    print(json.dumps(ev) if args.json else f"{payload['verb']} seq={ev['seq']}")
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
        print(f"why run={res['run']} seat={res['seat']} group={res['group']} max_seen_cursor={res['max_seen_cursor']}")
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


def _cmd_act(args: argparse.Namespace, extra: list[str]) -> int:
    from swarmory.client import Refused, SeatClient
    schema = BUILTIN_VERB_SCHEMAS.get(args.verb, {})
    body: dict[str, Any] = json.loads(args.body) if args.body else {}
    pairs: dict[str, list[str]] = {}
    i = 0
    while i < len(extra):
        if not (tok := extra[i]).startswith("--"): raise SystemExit(f"unexpected argument {tok!r} for swarmory act")
        kp = tok[2:]
        if "=" in kp: fn, fv, i = *kp.split("=", 1), i + 1
        elif i + 1 < len(extra) and not extra[i + 1].startswith("--"): fn, fv, i = kp, extra[i + 1], i + 2
        else: fn, fv, i = kp, "true", i + 1
        pairs.setdefault(fn.replace("-", "_"), []).append(fv)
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
    try: print(json.dumps(SeatClient.from_env().act(args.verb, body, key=args.key, to=args.to, on=args.on)))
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
    res = SeatClient.from_env().deliver(after=args.after, limit=args.limit, wait=0.0 if args.hook else float(args.wait))
    events = res.get("events") or []
    if args.hook:
        if not events: return 0
        text = "New swarm updates:\n" + "\n".join(f"[{e.get('seq')}] {e.get('by')} {e.get('kind')}: {json.dumps(e.get('body') or {}, separators=(',', ':'))}" for e in events)
        try:
            from swarmory.harnesses import get_harness
            out = get_harness(os.environ.get("SWARMORY_HARNESS", "claude-code")).inbox(text)
        except Exception: out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}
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
        for f in ("--run", "--url", "--token"): p.add_argument(f)
        p.add_argument("--json", action="store_true")

    pr = sub.add_parser("run", help="Launch a swarm run")
    pr.add_argument("path", nargs="?", help="Optional project folder or mission directory")
    for f, kw in (("--goal", {}), ("--mission", {}), ("--design", {}), ("--team", {}), ("--kit", {"default": "team"}),
                  ("--budget", {"type": float, "default": 5.0}), ("--seconds", {"type": int, "default": 300}),
                  ("--sandbox", {"choices": ("local", "modal"), "default": "local"}), ("--subscription", {"action": "store_true"}),
                  ("--upstream-proxy", {}), ("--blind", {"action": "store_true"}), ("--record-llm", {"action": "store_true"}), ("--out", {"default": "runs"})):
        pr.add_argument(f, **kw)
    pr.set_defaults(fn=lambda a: asyncio.run(_run_swarm_async(a)))

    ps = sub.add_parser("status", help="Show self-explaining run status")
    ps.add_argument("run")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(fn=_cmd_status)

    pv = sub.add_parser("view", help="Serve read-only web viewer")
    pv.add_argument("run")
    pv.add_argument("--host", default="127.0.0.1")
    pv.add_argument("--port", type=int, default=8787)
    pv.add_argument("--token", default="")
    pv.add_argument("--ui", default=None, help="Path to custom HTML viewer file to serve instead of built-in UI")
    pv.set_defaults(fn=_cmd_view)

    pmcp = sub.add_parser("mcp", help="Run stdlib stdio MCP server for launching, steering, and inspecting runs")
    pmcp.set_defaults(fn=_cmd_mcp)

    pst = sub.add_parser("steer", help="Send operator steer")
    pst.add_argument("text")
    pst.add_argument("--to", default=None)
    _op_flags(pst)
    pst.set_defaults(fn=_cmd_op_simple)

    psp = sub.add_parser("stop", help="Stop live run")
    psp.add_argument("--why", default="operator")
    _op_flags(psp)
    psp.set_defaults(fn=_cmd_op_simple)

    pseat = sub.add_parser("seat", help="Manage live seats")
    ssub = pseat.add_subparsers(dest="seat_cmd", required=True)
    for sc in ("add", "remove", "restart"):
        p = ssub.add_parser(sc)
        p.add_argument("name")
        _op_flags(p)
        if sc == "add":
            p.add_argument("--group", default="all")
            p.add_argument("--harness")
            p.add_argument("--model")
        elif sc == "restart":
            p.add_argument("--reset-to", default=None)
            p.add_argument("--fresh-session", action="store_true")
        p.set_defaults(fn=_cmd_op_simple)

    pb = sub.add_parser("budget", help="Update live budget limits")
    pb.add_argument("node")
    pb.add_argument("--usd", type=float)
    pb.add_argument("--tokens", type=int)
    _op_flags(pb)
    pb.set_defaults(fn=_cmd_op_simple)

    for nm in ("diff", "apply"):
        p = sub.add_parser(nm)
        p.add_argument("run")
        p.add_argument("--branch", default="main")
        if nm == "diff": p.add_argument("--stat", action="store_true")
        else:
            p.add_argument("--to", default=".")
            p.add_argument("--check", action="store_true")
        p.set_defaults(fn=_cmd_diff_or_apply)

    pe = sub.add_parser("export", help="Export run bundle or RL trajectories")
    pe.add_argument("run")
    pe.add_argument("--out", required=True)
    pe.add_argument("--format", choices=("bundle", "trajectories"), default="bundle")
    pe.set_defaults(fn=lambda a: (print(json.dumps(export_run_bundle(Path(a.run), Path(a.out), fmt=a.format), indent=2)), 0)[1])

    pw = sub.add_parser("why", help="Explain event visibility and refusals")
    pw.add_argument("run")
    pw.add_argument("seat")
    pw.add_argument("--seq", type=int, default=None)
    pw.add_argument("--json", action="store_true")
    pw.set_defaults(fn=_cmd_why)

    pf = sub.add_parser("fork", help="Fork a run at sequence number")
    pf.add_argument("run")
    pf.add_argument("at_seq", type=int)
    pf.add_argument("--out", required=True)
    pf.set_defaults(fn=lambda a: (print(str(fork_run(Path(a.run), a.at_seq, Path(a.out)))), 0)[1])

    pc = sub.add_parser("compare", help="Equal-budget comparison across runs")
    pc.add_argument("runs", nargs="+")
    pc.add_argument("--budget-usd", type=float, default=None)
    pc.add_argument("--no-equal-budget", action="store_true")
    pc.add_argument("--json", action="store_true")
    pc.set_defaults(fn=_cmd_compare)

    pt = sub.add_parser("try", help="Run zero-credential offline smoke verification")
    pt.add_argument("--json", action="store_true")
    pt.set_defaults(fn=_cmd_try)

    pa = sub.add_parser("act", help="Agent CLI: submit a coordination act")
    pa.add_argument("verb")
    for f, kw in (("--to", {}), ("--on", {"type": int}), ("--key", {}), ("--body", {}), ("--json", {"action": "store_true"})): pa.add_argument(f, **kw)
    pa.set_defaults(fn=_cmd_act, accept_extra=True)

    pgc = sub.add_parser("git-credential", help="Agent CLI: git credential helper")
    pgc.add_argument("op", nargs="?", default="get")
    pgc.set_defaults(fn=_cmd_git_credential)

    pi = sub.add_parser("inbox", help="Agent CLI: fetch unread events")
    for f, kw in (("--hook", {"action": "store_true"}), ("--after", {"type": int}), ("--limit", {"type": int, "default": 50}), ("--wait", {"type": float, "default": 0.0}), ("--json", {"action": "store_true"})): pi.add_argument(f, **kw)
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

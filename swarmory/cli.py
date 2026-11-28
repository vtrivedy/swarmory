"""Plain, quiet Swarmory v4 CLI."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

from swarmory.config import KITS_DIR, load_design, parse_team_spec
from swarmory.core import Runtime
from swarmory.registry import compute_cid, load_extension, load_extensions
from swarmory.tools import compare_runs, fork_run, run_metrics, why_event
from swarmory.traces import export_trajectories


def _read_live_info(run_dir: Path) -> tuple[str, str]:
    live_file = run_dir / "live.json"
    if live_file.is_file():
        d = json.loads(live_file.read_text(encoding="utf-8"))
        return str(d.get("url") or d.get("server_url") or ""), str(d.get("op_token") or "")
    return "", ""


def _resolve_op_target(args: argparse.Namespace) -> tuple[str, str]:
    url = getattr(args, "url", None) or os.environ.get("SWARMORY_URL", "")
    token = getattr(args, "token", None) or os.environ.get("SWARMORY_OP_TOKEN", "")
    if getattr(args, "run", None):
        lu, lt = _read_live_info(Path(args.run))
        url = url or lu
        token = token or lt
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
    """Build a self-explaining status summary from a run folder's events.sqlite & traces."""
    run = Path(run_dir).resolve()
    db = run / "events.sqlite"
    if not db.is_file():
        raise FileNotFoundError(f"missing {db}")
    seats: dict[str, dict[str, Any]] = {}
    spent = {"usd": 0.0, "tokens": 0}
    limits: dict[str, dict[str, float]] = {}
    tick, ended, end_why, last_seq, run_id = 0, False, None, 0, run.name
    tips: dict[str, str] = {}
    lands, pushes, conflicts = 0, 0, 0
    now = time.time()

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for seq, ts, tk, by, kind, bjson in conn.execute(
            "SELECT seq, ts, tick, by, kind, body_json FROM events ORDER BY seq ASC"
        ):
            last_seq, tick = seq, max(tick, tk)
            b = json.loads(bjson)
            if kind == "sys.boot":
                run_id = b.get("run_id") or run_id
                for s in b.get("seats") or ():
                    seats[s["name"]] = {
                        "group": s.get("group", "all"), "model": s.get("model", ""), "state": "waiting",
                        "turn": 0, "usd": 0.0, "tokens": 0, "paused_until": 0.0, "last_error": None, "last_act_ts": ts,
                    }
            elif kind == "op.add":
                s = b["seat"]
                seats[s["name"]] = {
                    "group": s.get("group", "all"), "model": s.get("model", ""), "state": "waiting",
                    "turn": 0, "usd": 0.0, "tokens": 0, "paused_until": 0.0, "last_error": None, "last_act_ts": ts,
                }
            elif kind == "op.remove" and b.get("seat") in seats:
                seats[b["seat"]]["state"] = "removed"
            elif kind == "op.budget":
                limits.setdefault(b["node"], {}).update(b.get("limits") or {})
            elif kind == "sys.turn.end" and b.get("seat") in seats:
                seats[b["seat"]]["turn"] = max(seats[b["seat"]]["turn"], int(b.get("turn", 0)))
                seats[b["seat"]]["last_act_ts"] = ts
            elif kind == "sys.refusal" and b.get("seat") in seats:
                seats[b["seat"]]["last_error"] = f"{b.get('kind')}: {b.get('text')}"
            elif kind == "sys.end":
                ended, end_why = True, b.get("why", "completed")
            elif kind == "meter.charge" and not b.get("aborted"):
                usd, toks = float(b.get("usd") or 0.0), int(b.get("tokens") or 0)
                spent["usd"] = round(spent["usd"] + usd, 6)
                spent["tokens"] += toks
                if (sn := b.get("seat")) in seats:
                    seats[sn]["usd"] = round(seats[sn]["usd"] + usd, 6)
                    seats[sn]["tokens"] += toks
                    seats[sn]["last_act_ts"] = ts
            elif kind == "meter.pause":
                until = float(b.get("until_wall") or 0.0)
                target = b.get("seat")
                for sn, info in seats.items():
                    if target is None or sn == target:
                        info["paused_until"] = max(info["paused_until"], until)
                        if until > now:
                            info["last_error"] = f"paused ({b.get('reason', 'upstream')})"
            elif kind == "git.push":
                pushes += 1
            elif kind == "git.landed":
                lands += 1
                if b.get("branch") and b.get("tip"):
                    tips[b["branch"]] = b["tip"]
            elif kind == "git.conflict":
                conflicts += 1
            elif kind.startswith("a.") and by in seats:
                seats[by]["last_act_ts"] = ts
    finally:
        conn.close()

    reasons: list[str] = []
    paused_seats = [s for s, i in seats.items() if i["paused_until"] > now and i["state"] != "removed"]
    err_seats = [s for s, i in seats.items() if i["last_error"] and i["state"] != "removed"]
    if ended:
        health = "ended"
        reasons.append(f"run ended ({end_why})")
    elif paused_seats:
        health = "paused"
        reasons.append(f"{len(paused_seats)} seat(s) paused on upstream backoff")
    elif err_seats:
        health = "degraded"
        reasons.append(f"{len(err_seats)} seat(s) reported refusals/errors")
    else:
        health = "healthy"
        reasons.append(f"{sum(1 for i in seats.values() if i['state'] != 'removed')} active seat(s)")
    if lands:
        reasons.append(f"{lands} landed commit(s) on main")
    if conflicts:
        reasons.append(f"{conflicts} merge conflict(s)")

    return {
        "run_id": run_id,
        "health": health,
        "reasons": reasons,
        "tick": tick,
        "ended": ended,
        "end_why": end_why,
        "last_seq": last_seq,
        "spent": spent,
        "main_pulse": {"tips": tips, "lands": lands, "pushes": pushes, "conflicts": conflicts},
        "seats": {
            s: {
                "group": i["group"], "model": i["model"],
                "state": "paused" if (i["paused_until"] > now and i["state"] != "removed") else i["state"],
                "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"],
                "paused_wait_s": round(max(0.0, i["paused_until"] - now), 1),
                "last_error": i["last_error"],
            }
            for s, i in sorted(seats.items())
        },
    }


def git_diff_run(run_dir: Path, *, branch: str = "main", stat: bool = False) -> str:
    store = Path(run_dir).resolve() / "store.git"
    if not store.is_dir():
        raise FileNotFoundError(f"no git store in {run_dir}")
    cmd = ["git", "--git-dir", str(store), "diff"]
    if stat:
        cmd.append("--stat")
    cmd.append(f"refs/seed..refs/heads/{branch}")
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return res.stdout


def git_apply_run(run_dir: Path, target_repo: Path, *, branch: str = "main", check_only: bool = False) -> str:
    patch = git_diff_run(run_dir, branch=branch)
    if not patch.strip():
        return ""
    cmd = ["git", "-C", str(Path(target_repo).resolve()), "apply"]
    if check_only:
        cmd.append("--check")
    subprocess.run(cmd, input=patch, text=True, check=True)
    return patch


def export_run_bundle(run_dir: Path, dest: Path, *, fmt: str = "bundle") -> dict[str, Any]:
    run = Path(run_dir).resolve()
    out = Path(dest).resolve()
    if fmt == "trajectories":
        count = export_trajectories(run, out)
        return {"format": "trajectories", "dest": str(out), "trajectories": count}
    if fmt != "bundle":
        raise ValueError(f"unsupported export format: {fmt!r}")
    out.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    db = run / "events.sqlite"
    if db.is_file():
        src_conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(out / "events.sqlite"))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        copied.append("events.sqlite")
    for sub in ("traces", "llm_calls", "store.git", "mission"):
        if (run / sub).is_dir():
            shutil.copytree(run / sub, out / sub, dirs_exist_ok=True)
            copied.append(sub)
    for fname in ("config.json", "design.toml", "BRIEF.md"):
        if (run / fname).is_file():
            shutil.copy2(run / fname, out / fname)
            copied.append(fname)
    return {"format": "bundle", "dest": str(out), "files": copied}


async def _run_try_checks() -> dict[str, Any]:
    """Zero-credential end-to-end smoke checks across chat, team (git.land), eval (embargo), and external ext."""
    from swarmory.server import create_app
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="swarmory-try-") as td:
        root = Path(td)
        sec = {
            "secret": secrets.token_hex(32), "op": secrets.token_hex(16),
            "view": secrets.token_hex(16), "gateway": secrets.token_hex(16),
        }

        # 1. Chat kit: NO store.git, NO mission.toml
        chat_design = load_design({
            "kit": "chat",
            "group": [{"name": "all", "branch": "main"}],
            "seat": [{"name": "alice", "group": "all"}, {"name": "bob", "group": "all"}],
        }, kits_dir=KITS_DIR)
        chat_exts, chat_hashes = load_extensions(chat_design["extension"])
        chat_dir = root / "chat_run"
        rt_chat = Runtime(chat_dir, {**chat_design, "run_id": "try-chat", "cid": compute_cid(chat_design, chat_hashes)}, sec, extensions=chat_exts)
        try:
            assert not (chat_dir / "store.git").exists()
            rt_chat.act("alice", json.dumps({"verb": "channels.send", "key": "c1", "body": {"channel": "general", "text": "hello @bob"}}).encode())
            rt_chat.act("alice", json.dumps({"verb": "issues.open", "key": "i1", "body": {"title": "draft outline"}}).encode())
            rt_chat.act("bob", json.dumps({"verb": "issues.claim_next", "key": "i2", "body": {}}).encode())
            issues_snap = rt_chat.exts.by_name["issues"].snapshot({}, rt_chat.view())
            assert issues_snap["counts"]["claimed"] == 1
            results.append({"name": "chat_no_git", "ok": True, "events": rt_chat.log.last_seq()})
        finally:
            rt_chat.close()

        # 2. Team kit: git.land advances main with NO judge
        seed_dir = root / "seed_repo"
        seed_dir.mkdir()
        (seed_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        team_design = load_design({
            "kit": "team",
            "group": [{"name": "all", "branch": "main"}],
            "seat": [{"name": "dev1", "group": "all"}, {"name": "dev2", "group": "all"}],
        }, kits_dir=KITS_DIR)
        team_exts, team_hashes = load_extensions([
            ({**e, "seed_path": str(seed_dir)} if e.get("use") == "git_repo" else e)
            for e in team_design["extension"]
        ])
        team_dir = root / "team_run"
        rt_team = Runtime(
            team_dir,
            {**team_design, "run_id": "try-team", "cid": compute_cid(team_design, team_hashes)},
            sec,
            extensions=team_exts,
        )
        app_team = create_app(rt_team)
        try:
            async with app_team.router.lifespan_context(app_team):
                git_ext = rt_team.exts.by_name["git_repo"]
                seed_tip = git_ext.branch_tip("main")
                work = root / "work_dev1"
                subprocess.run(["git", "clone", str(team_dir / "store.git"), str(work)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(work), "config", "user.email", "dev1@test"], check=True)
                subprocess.run(["git", "-C", str(work), "config", "user.name", "dev1"], check=True)
                (work / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
                subprocess.run(["git", "-C", str(work), "commit", "-m", "update value"], check=True, capture_output=True)
                sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
                subprocess.run(
                    ["git", "-C", str(work), "push", "origin", "HEAD:refs/seats/dev1/head"],
                    check=True, capture_output=True, env={**os.environ, "REMOTE_USER": "dev1", "SWARMORY_SEAT": "dev1"},
                )
                git_ext.record_push(rt_team, "dev1", sha, "refs/seats/dev1/head", 128)
                rt_team.act("dev1", json.dumps({"verb": "git.land", "key": "land-1", "body": {"commit": sha, "branch": "main"}}).encode())
                for _ in range(100):
                    if git_ext.branch_tip("main") != seed_tip:
                        break
                    await asyncio.sleep(0.02)
                new_tip = git_ext.branch_tip("main")
                assert new_tip and new_tip != seed_tip
                diff_txt = git_diff_run(team_dir, branch="main")
                assert "VALUE = 2" in diff_txt
                results.append({"name": "team_git_land_no_judge", "ok": True, "landed": new_tip[:8]})
        finally:
            rt_team.close()

        # 3. Eval embargo SUTVA + external .py non-coding extension
        ext_file = root / "s3_ext.py"
        ext_file.write_text(
            "from swarmory.core import BaseExtension, EmittedEvent\n"
            "class S3Ext(BaseExtension):\n"
            "    name = 's3'\n"
            "    group_scoped = True\n"
            "    verbs = {'s3.submit': {'val': ('float', 0.0, 1.0)}}\n"
            "    def __init__(self, target=0.5):\n"
            "        self.target = float(target)\n"
            "        self.by_group = {}\n"
            "    def on_event(self, ev):\n"
            "        if ev.kind == 's3.score':\n"
            "            self.by_group.setdefault(ev.group or 'all', []).append(ev.body['score'])\n"
            "    def emit(self, ev, view):\n"
            "        if ev.kind == 'a.s3.submit':\n"
            "            sc = round(1.0 - abs(ev.body['val'] - self.target), 4)\n"
            "            return [EmittedEvent(kind='s3.score', body={'seat': ev.by, 'score': sc}, group=ev.group)]\n"
            "        return []\n",
            encoding="utf-8",
        )
        s3_ext, _ = load_extension({"use": "./s3_ext.py:S3Ext", "target": 0.8}, base_dir=root)
        emb_ext, _ = load_extension({"use": "embargo"})
        eval_dir = root / "eval_run"
        rt_eval = Runtime(
            eval_dir,
            {
                "run_id": "try-eval", "embargo": True,
                "groups": [{"name": "red"}, {"name": "blue"}],
                "seats": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
            },
            sec,
            extensions=[emb_ext, s3_ext],
        )
        try:
            rt_eval.act("r1", json.dumps({"verb": "s3.submit", "key": "s1", "body": {"val": 0.8}}).encode())
            rt_eval.act("b1", json.dumps({"verb": "s3.submit", "key": "s2", "body": {"val": 0.3}}).encode())
            assert rt_eval.view(viewer_seat="r1").ext_state("s3") == [1.0]
            assert rt_eval.view(viewer_seat="b1").ext_state("s3") == [0.5]
            results.append({"name": "eval_embargo_external_ext", "ok": True, "scores": {"red": 1.0, "blue": 0.5}})
        finally:
            rt_eval.close()

    digest = hashlib.sha256(json.dumps([r["name"] for r in results]).encode()).hexdigest()[:16]
    return {"ok": all(r["ok"] for r in results), "checks": results, "digest": digest}


async def _run_swarm_async(args: argparse.Namespace) -> int:
    import uvicorn
    from swarmory.guide import write_guides
    from swarmory.launcher import AsyncLauncher, PreflightError, preflight
    from swarmory.proxy.server import ProxyServer, create_app as create_proxy_app
    from swarmory.sandboxes import make_sandbox
    from swarmory.server import create_app

    if args.design:
        design = load_design(Path(args.design), kits_dir=KITS_DIR)
    elif args.team:
        design = load_design(parse_team_spec(args.team, kit=args.kit), kits_dir=KITS_DIR)
    else:
        raise SystemExit("error: specify --design <path> or --team harness:model[=count]")

    if args.blind:
        from swarmory.config import load_proxy_policy
        design["proxy_policy"] = load_proxy_policy({**(design.get("proxy_policy") or {}), "blind": True})
    if args.budget is not None:
        design.setdefault("budget", {})["usd"] = float(args.budget)

    try:
        preflight(design, sandbox_kind=args.sandbox, upstream_proxy=args.upstream_proxy)
    except PreflightError as exc:
        raise SystemExit(f"preflight failed: {exc}") from None

    run_id = f"run-{secrets.token_hex(4)}"
    run_dir = Path(args.out).resolve() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    seed_path: Path | None = None
    if args.mission:
        mp = Path(args.mission).resolve()
        if (mp / "seed").is_dir():
            seed_path = mp / "seed"
    elif args.goal:
        gp = Path(args.goal)
        if gp.is_file():
            shutil.copy2(gp, run_dir / "BRIEF.md")
        else:
            (run_dir / "BRIEF.md").write_text(str(args.goal) + "\n", encoding="utf-8")

    ext_entries = [
        ({**e, "seed_path": str(seed_path)} if e.get("use") == "git_repo" and seed_path and "seed_path" not in e else e)
        for e in design["extension"]
    ]
    exts, ext_hashes = load_extensions(ext_entries)
    sec = {
        "secret": secrets.token_hex(32), "op": secrets.token_hex(16),
        "view": secrets.token_hex(16), "gateway": secrets.token_hex(16),
    }
    cfg = {**design, "run_id": run_id, "cid": compute_cid(design, ext_hashes)}
    rt = Runtime(run_dir, cfg, sec, extensions=exts)
    write_guides(run_dir, list(rt.seats.values()), extensions=exts, verbs=rt.exts.verbs, design=design)
    server_app = create_app(rt)
    srv_cfg = uvicorn.Config(server_app, host="127.0.0.1", port=0, log_level="warning")
    srv = uvicorn.Server(srv_cfg)
    srv_task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    srv_port = srv.servers[0].sockets[0].getsockname()[1]
    server_url = f"http://127.0.0.1:{srv_port}"

    proxy = ProxyServer(
        runs={run_id: (server_url, rt.gw_auth)},
        default_run=run_id,
        upstream_proxy=args.upstream_proxy,
        record_llm_dir=(run_dir / "llm_calls") if args.record_llm else None,
    )
    proxy_app = create_proxy_app(proxy)
    px_cfg = uvicorn.Config(proxy_app, host="127.0.0.1", port=0, log_level="warning")
    px_srv = uvicorn.Server(px_cfg)
    px_task = asyncio.create_task(px_srv.serve())
    while not px_srv.started:
        await asyncio.sleep(0.02)
    px_port = px_srv.servers[0].sockets[0].getsockname()[1]
    proxy_url = f"http://127.0.0.1:{px_port}"

    (run_dir / "live.json").write_text(
        json.dumps({"run_id": run_id, "url": server_url, "proxy_url": proxy_url, "op_token": rt.op_token, "view_token": rt.view_token}, indent=2),
        encoding="utf-8",
    )
    sandbox = make_sandbox(args.sandbox)
    launcher = AsyncLauncher(rt, sandbox, server_url=server_url, proxy_url=proxy_url, run_timeout_seconds=args.seconds)
    try:
        res = await launcher.run(timeout_seconds=args.seconds)
        print(f"{run_id} ended={res['ended']} tick={res['tick']} usd=${rt.budgets.spent_of('run', 'usd'):.4f}")
        return 0
    finally:
        px_srv.should_exit = True
        srv.should_exit = True
        await asyncio.gather(px_task, srv_task, return_exceptions=True)
        await proxy.aclose()
        rt.close()


def _cmd_run(args: argparse.Namespace) -> int:
    return asyncio.run(_run_swarm_async(args))


def _cmd_status(args: argparse.Namespace) -> int:
    report = build_status_report(Path(args.run))
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    mp = report["main_pulse"]
    print(f"{report['run_id']}  health={report['health']}  tick={report['tick']}  usd=${report['spent']['usd']:.4f}  tokens={report['spent']['tokens']}")
    print(f"  why: {'; '.join(report['reasons'])}")
    tips_s = " ".join(f"{b}:{s[:8]}" for b, s in mp["tips"].items()) or "none"
    print(f"  main: {mp['lands']} lands, {mp['pushes']} pushes, {mp['conflicts']} conflicts ({tips_s})")
    for seat, info in report["seats"].items():
        err = f"  err={info['last_error']}" if info["last_error"] else ""
        print(f"  {seat:16s} {info['group']:8s} {info['state']:8s} turn={info['turn']:<3d} ${info['usd']:.4f}{err}")
    return 0


def _cmd_view(args: argparse.Namespace) -> int:
    import uvicorn
    from swarmory.viewer import ViewerState, create_viewer_app
    state = ViewerState(run_dir=Path(args.run), view_token=args.token or "")
    app = create_viewer_app(state)
    print(f"viewer listening on http://{args.host}:{args.port}/")
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        state.close()
    return 0


def _cmd_steer(args: argparse.Namespace) -> int:
    url, token = _resolve_op_target(args)
    ev = _post_op(url, token, {"verb": "steer", "key": f"steer-{secrets.token_hex(4)}", "text": args.text, "to": args.to})
    print(json.dumps(ev) if args.json else f"steered seq={ev['seq']}")
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    url, token = _resolve_op_target(args)
    ev = _post_op(url, token, {"verb": "stop", "key": f"stop-{secrets.token_hex(4)}", "why": args.why})
    print(json.dumps(ev) if args.json else f"stopped seq={ev['seq']}")
    return 0


def _cmd_seat(args: argparse.Namespace) -> int:
    url, token = _resolve_op_target(args)
    action = args.seat_cmd
    if action == "add":
        seat = {"name": args.name, "group": args.group}
        if args.harness:
            seat["harness"] = args.harness
        if args.model:
            seat["model"] = args.model
        payload = {"verb": "add", "key": f"add-{args.name}-{secrets.token_hex(3)}", "seat": seat}
    elif action == "remove":
        payload = {"verb": "remove", "key": f"rm-{args.name}-{secrets.token_hex(3)}", "seat": args.name}
    else:
        payload = {
            "verb": "restart", "key": f"rs-{args.name}-{secrets.token_hex(3)}",
            "seat": args.name, "reset_to": args.reset_to, "fresh_session": bool(args.fresh_session),
        }
    ev = _post_op(url, token, payload)
    print(json.dumps(ev) if args.json else f"seat {action} {args.name} seq={ev['seq']}")
    return 0


def _cmd_budget(args: argparse.Namespace) -> int:
    url, token = _resolve_op_target(args)
    lims = {}
    if args.usd is not None:
        lims["usd"] = float(args.usd)
    if args.tokens is not None:
        lims["tokens"] = float(args.tokens)
    if not lims:
        raise SystemExit("error: specify --usd and/or --tokens")
    ev = _post_op(url, token, {"verb": "budget", "key": f"budget-{secrets.token_hex(4)}", "node": args.node, "limits": lims})
    print(json.dumps(ev) if args.json else f"budget updated {args.node} seq={ev['seq']}")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    out = git_diff_run(Path(args.run), branch=args.branch, stat=args.stat)
    if out:
        sys.stdout.write(out)
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    patch = git_apply_run(Path(args.run), Path(args.to), branch=args.branch, check_only=args.check)
    if not patch:
        print("nothing to apply")
    elif args.check:
        print("patch applies cleanly")
    else:
        print(f"applied {len(patch.splitlines())} diff lines to {args.to}")
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    res = export_run_bundle(Path(args.run), Path(args.out), fmt=args.format)
    print(json.dumps(res, indent=2))
    return 0


def _cmd_why(args: argparse.Namespace) -> int:
    res = why_event(Path(args.run), args.seat, seq=args.seq)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    print(f"why run={res['run']} seat={res['seat']} group={res['group']} max_seen_cursor={res['max_seen_cursor']}")
    for e in res["events"]:
        print(f"  #{e['seq']} {e['kind']} -> {e['verdict']} ({e['reason']})")
    return 0


def _cmd_fork(args: argparse.Namespace) -> int:
    dest = fork_run(Path(args.run), args.at_seq, Path(args.out))
    print(str(dest))
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    res = compare_runs([Path(r) for r in args.runs], equal_budget=not args.no_equal_budget, budget_usd=args.budget_usd)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    cap_s = f"${res['budget_usd']:.4f}" if res["budget_usd"] is not None else "uncapped"
    print(f"compare (budget={cap_s})")
    for r in res["runs"]:
        print(
            f"  {r['run']:24s} usd=${r['usd']:.4f} msgs={r['messages']} bcast={r['broadcasts']} "
            f"silent={r['silent_seat_frac']:.0%} lands={r['lands']} scores={r['best_score']}"
        )
    return 0


def _coerce_cli_val(raw: str, spec: tuple | None = None) -> Any:
    if spec is not None:
        tag = spec[0]
        if tag == "opt":
            return _coerce_cli_val(raw, spec[1])
        if tag == "str" or tag == "enum" or tag == "seat":
            return raw
        if tag == "int":
            return int(raw)
        if tag == "float":
            return float(raw)
        if tag == "bool":
            low = raw.strip().lower()
            if low in ("true", "1", "yes"):
                return True
            if low in ("false", "0", "no"):
                return False
            raise ValueError(f"expected bool, got {raw!r}")
        if tag == "list":
            if raw.startswith("["):
                items = json.loads(raw)
            else:
                items = [x.strip() for x in raw.split(",") if x.strip()]
            return [_coerce_cli_val(str(x), spec[1]) for x in items]
    low = raw.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if raw.startswith("[") or raw.startswith("{"):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    if len(raw) <= 15 and (raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit())):
        return int(raw)
    try:
        if "." in raw and len(raw) <= 24:
            return float(raw)
    except ValueError:
        pass
    return raw


def _lookup_verb_schema(verb: str) -> dict[str, tuple]:
    try:
        from swarmory.extensions import EXTENSIONS as BUILTIN_EXTS
        for ext_cls in BUILTIN_EXTS.values():
            verbs = getattr(ext_cls, "verbs", None) or {}
            if verb in verbs:
                return dict(verbs[verb])
    except Exception:
        pass
    return {}


def _cmd_act(args: argparse.Namespace, extra: list[str]) -> int:
    from swarmory.client import Refused, SeatClient
    verb = args.verb
    schema = _lookup_verb_schema(verb)
    body: dict[str, Any] = json.loads(args.body) if args.body else {}
    raw_pairs: dict[str, list[str]] = {}
    i = 0
    while i < len(extra):
        tok = extra[i]
        if not tok.startswith("--"):
            raise SystemExit(f"unexpected argument {tok!r} for swarmory act")
        key_part = tok[2:]
        if "=" in key_part:
            fname, fval = key_part.split("=", 1)
            i += 1
        elif i + 1 < len(extra) and not extra[i + 1].startswith("--"):
            fname, fval = key_part, extra[i + 1]
            i += 2
        else:
            fname, fval = key_part, "true"
            i += 1
        fname = fname.replace("-", "_")
        raw_pairs.setdefault(fname, []).append(fval)

    for fname, vals in raw_pairs.items():
        sp = schema.get(fname)
        is_list = sp is not None and (sp[0] == "list" or (sp[0] == "opt" and sp[1][0] == "list"))
        if is_list or len(vals) > 1:
            elem_sp = (sp[1] if sp[0] == "list" else sp[1][1]) if is_list else None
            items: list[Any] = []
            for v in vals:
                if v.startswith("["):
                    items.extend(_coerce_cli_val(str(x), elem_sp) for x in json.loads(v))
                elif len(vals) == 1 and "," in v and is_list:
                    items.extend(_coerce_cli_val(x.strip(), elem_sp) for x in v.split(",") if x.strip())
                else:
                    items.append(_coerce_cli_val(v, elem_sp))
            body[fname] = items
        else:
            body[fname] = _coerce_cli_val(vals[0], sp)

    client = SeatClient.from_env()
    try:
        res = client.act(verb, body, key=args.key, to=args.to, on=args.on)
    except Refused as exc:
        print(json.dumps({"error": exc.error, "detail": exc.detail, "status": exc.status}), file=sys.stderr)
        return 1
    print(json.dumps(res))
    return 0


def _cmd_git_credential(args: argparse.Namespace) -> int:
    from swarmory.client import read_seat_token
    op = (args.op or "get").strip().lower()
    if op != "get":
        return 0
    attrs: dict[str, str] = {}
    for line in sys.stdin.read().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            attrs[k.strip()] = v.strip()
    server_url = os.environ.get("SWARMORY_URL", "")
    if server_url and attrs.get("host"):
        expected = urlsplit(server_url)
        exp_host = expected.netloc or expected.hostname or ""
        req_host = attrs["host"]
        if req_host != exp_host and req_host != (expected.hostname or ""):
            return 0
    seat = os.environ.get("SWARMORY_SEAT", "")
    token = read_seat_token()
    if not seat or not token:
        return 1
    sys.stdout.write(f"username={seat}\npassword={token}\n")
    return 0


def _cmd_inbox(args: argparse.Namespace) -> int:
    from swarmory.client import SeatClient
    client = SeatClient.from_env()
    wait = 0.0 if args.hook else float(args.wait)
    res = client.deliver(after=args.after, limit=args.limit, wait=wait)
    events = res.get("events") or []
    if args.hook:
        if not events:
            return 0
        lines = [f"[{e.get('seq')}] {e.get('by')} {e.get('kind')}: {json.dumps(e.get('body') or {}, separators=(',', ':'))}" for e in events]
        text = "New swarm updates:\n" + "\n".join(lines)
        hname = os.environ.get("SWARMORY_HARNESS", "claude-code")
        try:
            from swarmory.harnesses import get_harness
            out = get_harness(hname).inbox(text)
        except Exception:
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}
        print(json.dumps(out))
        return 0
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    for e in events:
        print(f"#{e.get('seq')} {e.get('by')} {e.get('kind')} {json.dumps(e.get('body') or {})}")
    return 0


def _cmd_try(args: argparse.Namespace) -> int:
    res = asyncio.run(_run_try_checks())
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1
    for c in res["checks"]:
        print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']}")
    print(f"{sum(1 for c in res['checks'] if c['ok'])}/{len(res['checks'])} PASS  Digest: {res['digest']}")
    return 0 if res["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="swarmory", description="Swarmory v4 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Launch a swarm run")
    p_run.add_argument("--goal", help="Goal string or path to BRIEF.md")
    p_run.add_argument("--mission", help="Mission directory or mission.toml")
    p_run.add_argument("--design", help="Design directory or design.toml")
    p_run.add_argument("--team", help="Inline team spec: harness:model[=count],...")
    p_run.add_argument("--kit", default="team", help="Kit preset (team|chat|eval)")
    p_run.add_argument("--budget", type=float, default=5.0, help="Run USD budget")
    p_run.add_argument("--seconds", type=int, default=300, help="Wall clock limit in seconds")
    p_run.add_argument("--sandbox", choices=("local", "modal"), default="local")
    p_run.add_argument("--upstream-proxy", help="OpenAI-compatible upstream proxy URL")
    p_run.add_argument("--blind", action="store_true", help="Enable blind proxy_policy")
    p_run.add_argument("--record-llm", action="store_true", help="Record raw LLM calls to llm_calls/<seat>.jsonl")
    p_run.add_argument("--out", default="runs", help="Output runs directory")
    p_run.set_defaults(fn=_cmd_run)

    p_st = sub.add_parser("status", help="Show self-explaining run status")
    p_st.add_argument("run", help="Run directory")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(fn=_cmd_status)

    p_vw = sub.add_parser("view", help="Serve read-only web viewer")
    p_vw.add_argument("run", help="Run directory")
    p_vw.add_argument("--host", default="127.0.0.1")
    p_vw.add_argument("--port", type=int, default=8787)
    p_vw.add_argument("--token", default="")
    p_vw.set_defaults(fn=_cmd_view)

    for name, fn, help_s in (("steer", _cmd_steer, "Send operator steer"), ("stop", _cmd_stop, "Stop live run")):
        p = sub.add_parser(name, help=help_s)
        p.add_argument("--run", help="Run directory containing live.json")
        p.add_argument("--url", help="Live server URL")
        p.add_argument("--token", help="Operator token")
        p.add_argument("--json", action="store_true")
        if name == "steer":
            p.add_argument("text", help="Guidance text")
            p.add_argument("--to", default=None, help="Target seat or group")
        else:
            p.add_argument("--why", default="operator")
        p.set_defaults(fn=fn)

    p_seat = sub.add_parser("seat", help="Manage live seats (add/remove/restart)")
    ssub = p_seat.add_subparsers(dest="seat_cmd", required=True)
    for sc in ("add", "remove", "restart"):
        ps = ssub.add_parser(sc)
        ps.add_argument("name")
        ps.add_argument("--run")
        ps.add_argument("--url")
        ps.add_argument("--token")
        ps.add_argument("--json", action="store_true")
        if sc == "add":
            ps.add_argument("--group", default="all")
            ps.add_argument("--harness")
            ps.add_argument("--model")
        elif sc == "restart":
            ps.add_argument("--reset-to", default=None)
            ps.add_argument("--fresh-session", action="store_true")
        ps.set_defaults(fn=_cmd_seat)

    p_bg = sub.add_parser("budget", help="Update live budget limits")
    p_bg.add_argument("node", help="Budget node: run | group/<g> | seat/<s>")
    p_bg.add_argument("--usd", type=float)
    p_bg.add_argument("--tokens", type=int)
    p_bg.add_argument("--run")
    p_bg.add_argument("--url")
    p_bg.add_argument("--token")
    p_bg.add_argument("--json", action="store_true")
    p_bg.set_defaults(fn=_cmd_budget)

    p_df = sub.add_parser("diff", help="Show git diff from seed to landed branch")
    p_df.add_argument("run")
    p_df.add_argument("--branch", default="main")
    p_df.add_argument("--stat", action="store_true")
    p_df.set_defaults(fn=_cmd_diff)

    p_ap = sub.add_parser("apply", help="Apply landed diff onto a target repository")
    p_ap.add_argument("run")
    p_ap.add_argument("--to", default=".")
    p_ap.add_argument("--branch", default="main")
    p_ap.add_argument("--check", action="store_true")
    p_ap.set_defaults(fn=_cmd_apply)

    p_ex = sub.add_parser("export", help="Export run bundle or RL trajectories")
    p_ex.add_argument("run")
    p_ex.add_argument("--out", required=True)
    p_ex.add_argument("--format", choices=("bundle", "trajectories"), default="bundle")
    p_ex.set_defaults(fn=_cmd_export)

    p_wh = sub.add_parser("why", help="Explain event visibility and refusals for a seat")
    p_wh.add_argument("run")
    p_wh.add_argument("seat")
    p_wh.add_argument("--seq", type=int, default=None)
    p_wh.add_argument("--json", action="store_true")
    p_wh.set_defaults(fn=_cmd_why)

    p_fk = sub.add_parser("fork", help="Fork a run at sequence number")
    p_fk.add_argument("run")
    p_fk.add_argument("at_seq", type=int)
    p_fk.add_argument("--out", required=True)
    p_fk.set_defaults(fn=_cmd_fork)

    p_cp = sub.add_parser("compare", help="Equal-budget comparison across runs")
    p_cp.add_argument("runs", nargs="+")
    p_cp.add_argument("--budget-usd", type=float, default=None)
    p_cp.add_argument("--no-equal-budget", action="store_true")
    p_cp.add_argument("--json", action="store_true")
    p_cp.set_defaults(fn=_cmd_compare)

    p_tr = sub.add_parser("try", help="Run zero-credential offline smoke verification")
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(fn=_cmd_try)

    p_act = sub.add_parser("act", help="Agent CLI: submit a coordination act (stdlib-only)")
    p_act.add_argument("verb", help="Extension verb, e.g. channels.send or git.land")
    p_act.add_argument("--to", default=None, help="Target seat, group, or 'all'")
    p_act.add_argument("--on", type=int, default=None, help="Referenced event sequence")
    p_act.add_argument("--key", default=None, help="Explicit idempotency key")
    p_act.add_argument("--body", default=None, help="Optional JSON body dict")
    p_act.add_argument("--json", action="store_true")
    p_act.set_defaults(fn=_cmd_act, accept_extra=True)

    p_gc = sub.add_parser("git-credential", help="Agent CLI: git credential helper (stdlib-only)")
    p_gc.add_argument("op", nargs="?", default="get")
    p_gc.set_defaults(fn=_cmd_git_credential)

    p_in = sub.add_parser("inbox", help="Agent CLI: fetch unread events (stdlib-only)")
    p_in.add_argument("--hook", action="store_true", help="Emit harness hook JSON if unread events exist")
    p_in.add_argument("--after", type=int, default=None)
    p_in.add_argument("--limit", type=int, default=50)
    p_in.add_argument("--wait", type=float, default=0.0)
    p_in.add_argument("--json", action="store_true")
    p_in.set_defaults(fn=_cmd_inbox)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if getattr(args, "accept_extra", False):
        return int(args.fn(args, extra) or 0)
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())

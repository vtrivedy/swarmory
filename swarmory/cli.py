"""Plain, quiet Swarmory CLI (top-level stdlib-only for sandboxed agent commands)."""
from __future__ import annotations

import argparse, json, os, sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from swarmory.client import AgentClient, Refused, build_op_payload, post_op, read_agent_token, resolve_op_target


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


def _cmd_status(args: argparse.Namespace) -> int:
    from swarmory.reader import build_status_report, format_usage
    r = build_status_report(Path(args.run), trust_extensions=bool(getattr(args, "trust_extensions", False)))
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    gs = r["git_summary"]
    print(f"{r['run_id']}  status={r['status']}  tick={r['tick']}  {format_usage(r)}")
    print(f"  summary: {'; '.join(r['summary'])}")
    print(f"  git: {gs['merges']} merges, {gs['pushes']} pushes, {gs['failed_merges']} failed merges ({' '.join(f'{b}:{s[:8]}' for b, s in gs['tips'].items()) or 'none'})")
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


def _cmd_mcp(args: argparse.Namespace) -> int:
    from swarmory.mcp_stdio import serve_stdio

    if args.agent or any(os.getenv(k) for k in ("SWARMORY_TOKEN_FILE", "SWARMORY_TOKEN", "SWARMORY_AGENT")):
        from swarmory.agent_mcp import AgentMCPServer
        return serve_stdio(AgentMCPServer(AgentClient.from_env()))
    from swarmory.mcp import SwarmoryMCPServer
    return serve_stdio(SwarmoryMCPServer())


def _cmd_op_simple(args: argparse.Namespace) -> int:
    try:
        url, token = resolve_op_target(run=getattr(args, "run", None), url=getattr(args, "url", None), token=getattr(args, "token", None), use_env=True)
        payload = build_op_payload(args.agent_cmd if args.cmd == "agent" else args.cmd, **vars(args))
        ev = post_op(url, token, payload)
    except (ValueError, ConnectionError) as exc: raise SystemExit(f"error: {exc}") from None
    except Refused as exc: raise SystemExit(f"op refused ({exc.status}): {exc.error}" + (f" ({exc.detail})" if exc.detail else "")) from None
    print(json.dumps(ev) if args.json else f"{payload['action']} seq={ev['seq']}")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    from swarmory.reader import format_usage, inspect_run
    r = inspect_run(Path(args.run), trust_extensions=bool(getattr(args, "trust_extensions", False)))
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    msgs, bd, tk, llm, gs = r["messages"], r["board"], r["tasks"], r["llm_calls"], r["git"]
    print(f"{r['run_id']}  status={r['status']}  reason={r['end_reason']}  tick={r['tick']}  {format_usage(r)}")
    print(f"  messages: {msgs['total']} ({msgs['broadcasts']} broadcasts, {len(msgs['active_speakers'])} speakers)  board: {bd['entries']}  tasks: {tk['done']}/{tk['total']} done")
    print(f"  git: {'enabled' if r['has_git'] else 'disabled'} ({gs['merges']} merges, {gs['pushes']} pushes, {gs['failed_merges']} failed)")
    print(f"  llm_calls: {llm['recorded']}/{llm['charged']} recorded ({'complete' if llm['complete'] else 'incomplete'})")
    if r.get("best_score"):
        print(f"  scores: {' '.join(f'{k}={v}' for k, v in sorted(r['best_score'].items()))}")
    for agent, info in r["agents"].items():
        print(
            f"  {agent:16s} {info['state']:8s} turn={info['turn']:<3d} msgs={info['messages_sent']:<3d} "
            f"tools={info['tool_calls']:<3d} llm={info['llm_recorded']}/{info['llm_charged']} ${info['usd']:.4f}"
        )
    return 0


def _cmd_diff_or_apply(args: argparse.Namespace) -> int:
    from swarmory.config import has_git
    from swarmory.gitutil import git_apply_run, git_diff_bytes
    from swarmory.reader import has_event_source, load_run_config
    run_path = Path(args.run).expanduser().resolve()
    if args.cmd == "diff" and not (run_path / "store.git").is_dir():
        if not run_path.is_dir() or not has_event_source(run_path):
            raise SystemExit(f"error: run directory not found or missing event log: {run_path}")
        if has_git(load_run_config(run_path)):
            raise SystemExit(f"error: missing store.git in git-enabled run {run_path}")
        print(f"no git repository in {run_path} (git plugin disabled)", file=sys.stderr)
        return 0
    try:
        if args.cmd == "diff":
            sys.stdout.buffer.write(git_diff_bytes(run_path, branch=args.branch, stat=args.stat))
        else:
            patch = git_apply_run(run_path, Path(args.to), branch=args.branch, check_only=args.check)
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
        print(f"  {r['run']:24s} usd=${r['usd']:.4f} msgs={r['messages']} bcast={r['broadcasts']} silent={r['silent_agent_rate']:.0%} merges={r['merges']} scores={r['best_score']}")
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


def _coerce_cli_val(raw: Any, spec: tuple | list | dict | None = None) -> Any:
    if isinstance(spec, dict):
        t = spec.get("type")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), None)
        if t == "string": return raw if isinstance(raw, str) else str(raw)
        if t == "integer":
            if isinstance(raw, bool): raise ValueError(f"expected integer, got bool {raw!r}")
            return raw if type(raw) is int else int(raw)
        if t == "number":
            if isinstance(raw, bool): raise ValueError(f"expected number, got bool {raw!r}")
            return float(raw)
        if t == "boolean":
            if isinstance(raw, bool): return raw
            if (low := str(raw).strip().lower()) in ("true", "1", "yes"): return True
            if low in ("false", "0", "no"): return False
            raise ValueError(f"expected bool, got {raw!r}")
        if t == "array":
            items = raw if isinstance(raw, list) else (_try_parse_json_list(raw) if isinstance(raw, str) else None)
            if items is None:
                items = [x.strip() for x in str(raw).split(",") if x.strip()]
            item_spec = spec.get("items") if isinstance(spec.get("items"), dict) else None
            return [_coerce_cli_val(x, item_spec) for x in items]
        if t == "object":
            if isinstance(raw, dict): return raw
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"expected JSON object ({exc})") from None
            if not isinstance(parsed, dict):
                raise ValueError("expected JSON object")
            return parsed
    elif spec is not None:
        tag = spec[0]
        if tag == "opt": return _coerce_cli_val(raw, spec[1])
        if tag in ("str", "enum", "agent"): return raw if isinstance(raw, str) else str(raw)
        if tag == "int":
            if isinstance(raw, bool): raise ValueError(f"expected integer, got bool {raw!r}")
            return raw if type(raw) is int else int(raw)
        if tag == "float":
            if isinstance(raw, bool): raise ValueError(f"expected number, got bool {raw!r}")
            return float(raw)
        if tag == "bool":
            if isinstance(raw, bool): return raw
            if (low := str(raw).strip().lower()) in ("true", "1", "yes"): return True
            if low in ("false", "0", "no"): return False
            raise ValueError(f"expected bool, got {raw!r}")
        if tag == "list":
            parsed_list = raw if isinstance(raw, list) else (_try_parse_json_list(str(raw)) if isinstance(raw, str) else None)
            if spec[1][0] == "record":
                if parsed_list is None:
                    raise ValueError("expected a JSON array of objects")
                return parsed_list
            items = parsed_list if parsed_list is not None else [x.strip() for x in str(raw).split(",") if x.strip()]
            return [_coerce_cli_val(x, spec[1]) for x in items]
    if not isinstance(raw, str): return raw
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
    raw_schema = (schemas or {}).get(action, {})
    is_js = isinstance(raw_schema, dict) and raw_schema.get("type") == "object" and isinstance(raw_schema.get("properties"), dict)
    schema = raw_schema["properties"] if is_js else raw_schema
    body: dict[str, Any] = {}
    if raw_json is not None:
        try: parsed = json.loads(raw_json)
        except ValueError as exc: raise SystemExit(f"error: --json must be a valid JSON object ({exc})") from None
        if not isinstance(parsed, dict): raise SystemExit("error: --json must be a JSON object")
        body.update(parsed)
    pairs = _parse_extra_flags(extra, "act")
    if raw_body is not None: pairs.setdefault("body", []).append(raw_body)
    for fn, vals in pairs.items():
        sp = schema.get(fn)
        if isinstance(sp, dict):
            st = sp.get("type")
            is_list = st == "array" or (isinstance(st, list) and "array" in st)
            esp: Any = sp.get("items") if (is_list and isinstance(sp.get("items"), dict)) else None
        else:
            is_list = sp is not None and (sp[0] == "list" or (sp[0] == "opt" and sp[1][0] == "list"))
            esp = (sp[1] if sp[0] == "list" else sp[1][1]) if is_list else None
        try:
            if is_list or len(vals) > 1:
                items: list[Any] = []
                for v in vals:
                    parsed_list = _try_parse_json_list(v)
                    if parsed_list is not None:
                        items.extend(_coerce_cli_val(x, esp) for x in parsed_list)
                    elif len(vals) == 1 and "," in v and is_list and not v.lstrip().startswith("{") and not (isinstance(esp, dict) and esp.get("type") == "object"):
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
    from swarmory.run import RunOptions, run

    try:
        return asyncio.run(run(RunOptions.from_cli(args)))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="swarmory", description="Swarmory CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _op_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--key", help="Reuse this key when retrying the same operator request")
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
        ("--kit", {"default": "team", "help": "Topology kit preset when using --agents (default: 'team')"}),
        ("--plugins", {"default": None, "help": "Comma-separated plugins when using --agents (e.g. 'task-board,git,./my_ext.py:MyExt'); messaging is enabled by default"}),
        ("--delivery", {"choices": ("midturn", "turn_boundary", "pull"), "default": None, "help": "Message delivery mode: midturn, turn_boundary, or pull"}),
        ("--no-web", {"action": "store_true", "help": "Strip provider-side web search, fetch, and hosted tools at the proxy"}),
        ("--budget", {"type": str, "default": None, "help": "USD spend cap (float, or 'none' for uncapped)"}),
        ("--seconds", {"type": int, "default": None, "help": "Wall-clock run timeout in seconds (default: budget.seconds or 300)"}),
        ("--sandbox", {"default": "local", "help": "Execution backend: 'local' or any Harbor backend (docker, modal, daytona, e2b, ...)"}),
        ("--container-mode", {"choices": ("separate-container", "shared-container"), "default": None, "help": "Container layout for Harbor backends: 'separate-container' (1 container per agent, default) or 'shared-container' (all agents share 1 container)"}),
        ("--server-url", {"default": None, "help": "Optional externally reachable server URL for remote Harbor backends"}),
        ("--proxy-url", {"default": None, "help": "Optional externally reachable proxy URL for remote Harbor backends"}),
        ("--subscription", {"action": "store_true", "help": "Use local OAuth/subscription credentials (default cap 10; override with --max-oauth-agents or SWARMORY_MAX_OAUTH_AGENTS)"}),
        ("--max-oauth-agents", {"default": None, "help": "Max agents allowed under --subscription (int, or 0/'none' for unlimited; default 10)"}),
        ("--upstream-proxy", {"help": "OpenAI-compatible upstream proxy URL (vLLM, LiteLLM, OpenRouter)"}),
        ("--record-llm", {"action": argparse.BooleanOptionalAction, "default": True, "help": "Record raw LLM request/response payloads to llm_calls/ (default: enabled; pass --no-record-llm to disable)"}),
        ("--stop-when-idle", {"action": argparse.BooleanOptionalAction, "default": None, "help": "Stop automatically once all active agents finish their turns and have no pending wakes (pass --no-stop-when-idle to override config)"}),
        ("--strip-agent-docs", {"action": "store_true", "help": "Strip target repo AGENTS.md/CLAUDE.md/GEMINI.md from staged seed copy"}),
        ("--out", {"default": "runs", "help": "Parent directory for run output folders (default: runs)"}),
    ): pr.add_argument(f, **kw)
    pr.set_defaults(fn=_cmd_run)

    ps = sub.add_parser("status", help="Show self-explaining run status")
    ps.add_argument("run", help="Path to run directory")
    ps.add_argument("--trust-extensions", action="store_true", help="Import external extensions referenced in config.json during offline replay")
    ps.add_argument("--json", action="store_true", help="Output raw JSON")
    ps.set_defaults(fn=_cmd_status)

    pin = sub.add_parser("inspect", help="Structured research summary of a run (outcomes, messages, board, git, traces, llm_calls)")
    pin.add_argument("run", help="Path to run directory")
    pin.add_argument("--trust-extensions", action="store_true", help="Import external extensions referenced in config.json during offline replay")
    pin.add_argument("--json", action="store_true", help="Output raw JSON")
    pin.set_defaults(fn=_cmd_inspect)

    pv = sub.add_parser("view", help="Serve read-only web viewer")
    pv.add_argument("run", help="Path to run directory")
    pv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    pv.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    pv.add_argument("--token", default="", help="Optional bearer token required to access viewer")
    pv.add_argument("--ui", default=None, help="Path to custom HTML viewer file to serve instead of built-in UI")
    pv.add_argument("--trust-extensions", action="store_true", help="Import external extensions referenced in config.json during offline replay")
    pv.set_defaults(fn=_cmd_view)

    mcp = sub.add_parser("mcp", help="Serve MCP tools and events over stdio")
    mcp.add_argument("--agent", action="store_true", help="Use only this worker's scoped tools and inbox")
    mcp.set_defaults(fn=_cmd_mcp)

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
            p.add_argument("--role", help="Role in the team's instructions")
            p.add_argument("--actions", nargs="*", help="Allowed action names. Supply no names for read-only access")
            p.add_argument("--git-access", choices=("read", "write"), help="Agent Git permissions")
        elif sc == "restart":
            p.add_argument("--reset-to", default=None, help="Git ref or SHA to reset checkout to")
            p.add_argument("--fresh-session", action="store_true", help="Start a fresh session")
        p.set_defaults(fn=_cmd_op_simple)

    pb = sub.add_parser("budget", help="Update live budget limits")
    pb.add_argument("scope", help="Budget scope: 'run', 'team/<t>', or 'agent/<a>'")
    pb.add_argument("--usd", type=float, help="New USD budget cap")
    pb.add_argument("--tokens", type=int, help="New token budget cap")
    _op_flags(pb)
    pb.set_defaults(fn=_cmd_op_simple)

    for nm, nhelp in (("diff", "Show changes merged into the team branch since the run began"), ("apply", "Apply the team branch changes to a target repository")):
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
    pa.add_argument("action", help="Action name, e.g. message-board.send, task-board.claim_next, git.merge")
    for f, kw in (
        ("--to", {"help": "Optional target agent or team"}),
        ("--reply-to", {"type": int, "dest": "reply_to", "help": "Optional referenced event sequence number"}),
        ("--key", {"help": "Optional idempotency key"}),
        ("--json", {"dest": "json_payload", "help": "Optional raw JSON object payload (merged with extra --field flags)"}),
        ("--body", {"help": "Action body text field (e.g. for task-board.open, ui.publish)"}),
        ("--body-file", {"dest": "body_file", "help": "Read action body text from a local UTF-8 file"}),
    ): pa.add_argument(f, **kw)
    pa.set_defaults(fn=_cmd_act, accept_extra=True)

    prd = sub.add_parser("read", help="Agent CLI: read extension state (GET /state/<ext> or /state/overview)")
    prd.add_argument("ext", help="Extension name (task-board, message-board, git, verify, overview, or custom)")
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

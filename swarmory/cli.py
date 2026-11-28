"""Schema-driven CLI: operator commands (try, run, view, plugins, kits, row, replay, ask) and seat commands."""
import argparse
import json
import os
import secrets
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from swarmory import lab, try_run
from swarmory.client import Box, Refused, read_door_token
from swarmory.plugins import KITS_DIR, REGISTRY


def _budget(text: str) -> dict:
    if not text:
        return {}
    if "=" not in text:
        return {"usd": float(text)}
    return {k: float(v) for k, v in (kv.split("=") for kv in text.split(","))}


def _coerce(val: str, spec: tuple):
    tag = spec[0]
    if tag == "opt":
        return _coerce(val, spec[1])
    if tag == "int":
        return int(val)
    if tag == "list":
        return [_coerce(x, spec[1]) for x in (val.split(",") if val else [])]
    return val


def _all_acts(box: Box = None) -> dict:
    if box is not None:
        return box.post("/whoami").get("acts", {})
    out = {}
    for pname, factory in REGISTRY.items():
        for vname, schema in (factory().get("acts") or {}).items():
            out[f"{pname}.{vname}"] = schema
    return out


def render_plugins_table() -> str:
    rows = ["| Plugin | Acts | Hooks | Description |", "|---|---|---|---|"]
    for name, factory in sorted(REGISTRY.items()):
        decl = factory()
        acts = ", ".join(sorted(decl.get("acts") or ())) or "-"
        hooks = ", ".join(h for h in ("sees", "wakes", "refuse", "emit") if h in decl) or "-"
        doc = (factory.__doc__ or "").strip().splitlines()[0] if factory.__doc__ else "-"
        rows.append(f"| {name} | {acts} | {hooks} | {doc} |")
    return "\n".join(rows)


def render_kits_table(kits_dir: Path = None) -> str:
    kdir = KITS_DIR if kits_dir is None else kits_dir
    rows = ["| Kit | Plugins |", "|---|---|"]
    for p in sorted(kdir.glob("*.toml")):
        data = tomllib.loads(p.read_text())
        pls = ", ".join(pl["use"] for pl in data.get("plugin", ()))
        rows.append(f"| {p.stem} | {pls} |")
    return "\n".join(rows)


def _render_help(acts: dict) -> str:
    lines = [
        "swarmory: run and inspect coding-agent swarms.",
        "",
        "Operator:",
        "  swarmory try",
        "  swarmory run MISSION [DESIGN] [--team harness:model=N] [--kit standard|classic] [--budget 5] [--dry-run]",
        "  swarmory view RUN_OR_URL [--steer] [--port 8765]",
        "  swarmory why RUN SEAT [--seq N] [--with PLUGIN ...]",
        "  swarmory fork RUN --at SEQ [--out DIR] [--kit KIT]",
        "  swarmory op RUN_OR_URL steer|stop|hire|fire|budget ...",
        "  swarmory export RUN_ID [--out DIR] [--volume NAME]",
        "  swarmory plugins | kits",
        "  swarmory row RUN | replay RUN | status RUN | ask EXPERIMENT.toml [--go]",
        "  swarmory calibrate RUN [RUN ...] | versus --team RUN... --solo RUN... [--claim effect|soundness]",
        "",
        "Agent (core):",
        "  swarmory whoami | next [--wait S] | inbox [--wait S] | turn-end [--status ok|paused]",
        "  swarmory submit [TARGET] [--expect X] [--note TEXT]",
        "",
        "Agent (plugin verbs):",
    ]
    for verb, schema in sorted(acts.items()):
        p, v = verb.split(".", 1)
        flags = " ".join(f"[--{k} {sp[0]}]" if sp[0] == "opt" else f"--{k} {sp[0]}" for k, sp in schema.items())
        lines.append(f"  swarmory {p} {v} {flags} [--to AUDIENCE] [--on ORDINAL]")
    return "\n".join(lines)


def _run_plugin_verb(box: Box, plugin: str, vname: str, rest: list[str], acts: dict) -> dict:
    full = f"{plugin}.{vname}"
    if full not in acts:
        raise SystemExit(f"swarmory: unknown verb {full}")
    schema = acts[full]
    ap = argparse.ArgumentParser(prog=f"swarmory {plugin} {vname}")
    ap.add_argument("--to", default=None)
    ap.add_argument("--on", type=int, default=None)
    ap.add_argument("--key", default=None)
    for fname, fspec in schema.items():
        ap.add_argument(f"--{fname}", required=(fspec[0] != "opt"), default=None)
    ns = ap.parse_args(rest)
    body = {}
    for fname, fspec in schema.items():
        raw = getattr(ns, fname)
        if raw is not None:
            body[fname] = _coerce(raw, fspec)
    turn_n = os.environ.get("SWARMORY_TURN", "0")
    key = ns.key or f"{box.name}:{turn_n}:{secrets.token_hex(8)}"
    return box.act(full, body, key=key, to=ns.to, on=ns.on)


def _git_credential(op: str):
    if op != "get":
        return
    asked = dict(line.partition("=")[::2] for line in sys.stdin.read().splitlines())
    url = os.environ.get("SWARMORY_URL", "")
    u = urlsplit(url)
    if url and (asked.get("protocol"), asked.get("host")) == (u.scheme, u.netloc):
        print(f"username=swarmory\npassword={read_door_token()}")


def _inbox_hook():
    try:
        from swarmory.harness import get_harness
        from swarmory.worker import format_facts
        box = Box()
        res = box.inbox(wait=0)
        facts = res.get("facts") or []
        if not facts:
            return
        text = format_facts(facts)
        h = get_harness(os.environ.get("SWARMORY_HARNESS", "claude-code"))
        print(json.dumps(h.inbox(text)))
    except Exception:
        return


def _cmd_run(rest: list[str]) -> dict:
    from swarmory.launcher import preflight
    from swarmory.plugins import load_plugins
    from swarmory.spec import expand_seats, load_mission, parse_team_spec, synthesize_brief_mission
    ap = argparse.ArgumentParser(prog="swarmory run")
    ap.add_argument("mission")
    ap.add_argument("design", nargs="?", default=None)
    ap.add_argument("--team", default=None)
    ap.add_argument("--kit", default="standard")
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--budget", default="")
    ap.add_argument("--box", default="process", choices=("process", "container", "modal"))
    ap.add_argument("--dry-run", action="store_true")
    ns = ap.parse_args(rest)
    m = Path(ns.mission).resolve()
    brief_only = not (m / "mission.toml").is_file()
    if ns.design:
        design_src, dname = Path(ns.design).resolve(), Path(ns.design).name
        design_dict = tomllib.loads((design_src / "design.toml").read_text()) if (design_src / "design.toml").is_file() else None
        if design_dict is not None and ns.kit != "standard":
            design_dict["kit"] = ns.kit
            design_dict.pop("kits", None)
    elif ns.team:
        design_src, design_dict, dname = None, parse_team_spec(ns.team, kit=ns.kit), f"team-{ns.kit}"
    else:
        raise SystemExit("swarmory run: pass DESIGN folder or --team harness:model[=count]")
    resolved, _ = load_plugins(design_dict if design_dict is not None else design_src)
    preflight(resolved, os.environ, ns.box)
    if ns.dry_run:
        with tempfile.TemporaryDirectory(prefix="sw-brief-") as td:
            mpath = synthesize_brief_mission(m, Path(td)) if brief_only else m
            mdata = load_mission(mpath)
        gate_custom = any(t.get("runner") == "command" for t in mdata["target"])
        return {
            "dry_run": True, "ok": True, "mode": "brief" if brief_only else "mission",
            "mission": m.name, "design": dname, "box_kind": ns.box, "gate_custom": gate_custom,
            "budget": _budget(ns.budget), "seats": [s["name"] for s in expand_seats(resolved)],
            "plugins": [p["use"] for p in resolved["plugin"]],
        }
    folder = Path("runs") / f"{m.name}-{dname}-{int(time.time())}"
    with tempfile.TemporaryDirectory(prefix="sw-synth-") as td:
        tp = Path(td)
        mpath = synthesize_brief_mission(m, tp / "mission") if brief_only else m
        dpath = design_src if design_src is not None else (tp / "design")
        if design_src is None:
            dpath.mkdir(parents=True, exist_ok=True)
        lab.run(lab.prepare(folder, mpath, dpath, design_dict, _budget(ns.budget), ns.seed, ns.seconds, box_kind=ns.box),
                ns.seconds + 300)
    return lab.row(folder)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_render_help(_all_acts()))
        return
    verb, rest = args[0], args[1:]
    try:
        if verb == "git-credential":
            _git_credential(rest[0] if rest else "")
            return
        if verb == "try":
            ok, summary = try_run.run_try()
            print(summary)
            sys.exit(0 if ok else 1)
        if verb == "plugins":
            print(render_plugins_table())
            return
        if verb == "kits":
            print(render_kits_table())
            return
        if verb == "view":
            from swarmory.view import serve_viewer
            ap = argparse.ArgumentParser(prog="swarmory view")
            ap.add_argument("target")
            ap.add_argument("--steer", action="store_true")
            ap.add_argument("--port", type=int, default=8765)
            ns = ap.parse_args(rest)
            serve_viewer(ns.target, steer=ns.steer, port=ns.port)
            return
        if verb == "run":
            out = _cmd_run(rest)
        elif verb == "why":
            from swarmory.tools.why import counterfactual, why_fact
            ap = argparse.ArgumentParser(prog="swarmory why")
            ap.add_argument("run_dir")
            ap.add_argument("seat")
            ap.add_argument("--seq", type=int, default=None)
            ap.add_argument("--with", dest="alt", nargs="*", default=None)
            ns = ap.parse_args(rest)
            if ns.alt is not None:
                out = counterfactual(Path(ns.run_dir), ns.seat, [{"use": p} for p in ns.alt])
            else:
                out = why_fact(Path(ns.run_dir), ns.seat, seq=ns.seq)
        elif verb == "fork":
            from swarmory.tools.fork import fork_run
            ap = argparse.ArgumentParser(prog="swarmory fork")
            ap.add_argument("run_dir")
            ap.add_argument("--at", type=int, required=True)
            ap.add_argument("--out", default="runs")
            ap.add_argument("--kit", default=None)
            ns = ap.parse_args(rest)
            out = {"forked": str(fork_run(Path(ns.run_dir), ns.at, Path(ns.out), kit=ns.kit))}
        elif verb == "op":
            import urllib.request
            from swarmory.launcher import load_secrets
            ap = argparse.ArgumentParser(prog="swarmory op")
            ap.add_argument("target")
            ap.add_argument("op_verb", choices=("steer", "stop", "hire", "fire", "budget"))
            ap.add_argument("--to", default=None)
            ap.add_argument("--text", default="")
            ap.add_argument("--why", default="operator")
            ap.add_argument("--seat", default=None)
            ap.add_argument("--group", default=None)
            ap.add_argument("--harness", default=None)
            ap.add_argument("--model", default=None)
            ap.add_argument("--node", default="run")
            ap.add_argument("--budget", default="")
            ap.add_argument("--key", default=None)
            ns = ap.parse_args(rest)
            if ns.target.startswith(("http://", "https://")):
                url, op_tok = ns.target.rstrip("/"), os.environ.get("SWARMORY_OP_TOKEN", "")
            else:
                rdir = Path(ns.target).resolve()
                url = (rdir / "url").read_text().strip().rstrip("/")
                boot = json.loads((rdir / "boot.json").read_text())
                sdir = Path(boot["state_dir"]) if boot.get("state_dir") else None
                op_tok = load_secrets(boot.get("run_id") or rdir.name, sdir)["op"]
            payload = {"verb": ns.op_verb, "key": ns.key or f"op:{secrets.token_hex(8)}"}
            if ns.op_verb == "steer":
                payload.update(to=ns.to, text=ns.text)
            elif ns.op_verb == "stop":
                payload["why"] = ns.why
            elif ns.op_verb == "hire":
                payload["seat"] = {k: v for k, v in (("name", ns.seat), ("group", ns.group), ("harness", ns.harness), ("model", ns.model)) if v}
            elif ns.op_verb == "fire":
                payload.update(seat=ns.seat, why=ns.why)
            elif ns.op_verb == "budget":
                payload.update(node=ns.node, budget=_budget(ns.budget))
            req = urllib.request.Request(url + "/op", data=json.dumps(payload).encode(), method="POST",
                                         headers={"Authorization": f"Bearer {op_tok}", "Content-Type": "application/json"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=15) as r:
                out = json.loads(r.read())
        elif verb == "export":
            from swarmory.backends.modal import VOLUME_NAME, export_run
            ap = argparse.ArgumentParser(prog="swarmory export")
            ap.add_argument("run_id")
            ap.add_argument("--out", default=None)
            ap.add_argument("--volume", default=VOLUME_NAME)
            ns = ap.parse_args(rest)
            out = export_run(ns.run_id, Path(ns.out) if ns.out else Path("runs") / ns.run_id, volume_name=ns.volume)
        elif verb in ("row", "replay"):
            out = (lab.row if verb == "row" else lab.replay)(Path(rest[0]))
        elif verb == "status":
            out = lab.status(Path(rest[0]))
            print(json.dumps(out, indent=1))
            sys.exit(1 if out["verdict"] == "failing" else 0)
        elif verb == "calibrate":
            ap = argparse.ArgumentParser(prog="swarmory calibrate")
            ap.add_argument("runs", nargs="+")
            out = lab.calibrate([lab.row(Path(p)) for p in ap.parse_args(rest).runs])
        elif verb == "versus":
            ap = argparse.ArgumentParser(prog="swarmory versus")
            ap.add_argument("--team", nargs="+", required=True)
            ap.add_argument("--solo", nargs="+", required=True)
            ap.add_argument("--solo-depth", nargs="+", default=None)
            ap.add_argument("--claim", default="effect", choices=("effect", "soundness"))
            ap.add_argument("--better", default="lower", choices=("lower", "higher"))
            ap.add_argument("--spend", default="usd", choices=("usd", "tokens"))
            ns = ap.parse_args(rest)
            out = lab.versus(
                [lab.row(Path(p)) for p in ns.team],
                [lab.row(Path(p)) for p in ns.solo],
                better=ns.better, claim=ns.claim, spend=ns.spend,
                solo_depth=[lab.row(Path(p)) for p in ns.solo_depth] if ns.solo_depth else None,
            )
        elif verb == "ask":
            ap = argparse.ArgumentParser(prog="swarmory ask")
            ap.add_argument("file")
            ap.add_argument("--go", action="store_true")
            ns = ap.parse_args(rest)
            res = lab.ask(Path(ns.file), go=ns.go)
            out = {"missing": res["missing"], "resumed": res["resumed"], "diffs": res["diffs"],
                   "arms": {a: [r["outcome"] for r in rs] for a, rs in res["rows"].items()}}
        else:
            box = Box()
            if verb == "whoami":
                out = box.post("/whoami")
            elif verb == "next":
                ap = argparse.ArgumentParser()
                ap.add_argument("--wait", type=float, default=0)
                out = box.next(ap.parse_args(rest).wait)
            elif verb == "inbox":
                ap = argparse.ArgumentParser()
                ap.add_argument("--wait", type=float, default=0)
                ap.add_argument("--hook", action="store_true")
                ns = ap.parse_args(rest)
                if ns.hook:
                    _inbox_hook()
                    return
                out = box.inbox(ns.wait)
            elif verb == "turn-end":
                ap = argparse.ArgumentParser()
                ap.add_argument("--status", default="ok")
                ap.add_argument("--turn", type=int, default=0)
                ns = ap.parse_args(rest)
                out = box.turn_end(ns.turn, ns.status)
            elif verb == "submit":
                ap = argparse.ArgumentParser()
                ap.add_argument("target", nargs="?")
                ap.add_argument("--expect", type=float)
                ap.add_argument("--note")
                ns = ap.parse_args(rest)
                sha = box.git(".", "rev-parse", "HEAD")
                box.git(".", "push", "-q", "-f", "origin", f"HEAD:refs/heads/seat/{box.name}")
                turn_n = os.environ.get("SWARMORY_TURN", "0")
                wait_v = os.environ.get("SWARMORY_TICK_DRIVER") != "lockstep"
                out = box.submit(sha, ns.target, ns.expect, ns.note,
                                 key=f"{box.name}:{turn_n}:{secrets.token_hex(8)}", wait=wait_v)
            elif rest:
                out = _run_plugin_verb(box, verb, rest[0], rest[1:], _all_acts(box))
            else:
                raise SystemExit(f"swarmory: no verb {verb}")
    except Refused as e:
        sys.exit(f"swarmory: {e.error}")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()

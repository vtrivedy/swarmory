"""Schema-driven CLI: operator commands (try, run, row, replay, ask) and dynamic plugin-verb seat commands."""
import argparse
import json
import secrets
import sys
import time
from pathlib import Path

from swarmory import lab, try_run
from swarmory.client import Box, Refused
from swarmory.plugins import REGISTRY


def _budget(text: str) -> dict:
    return {k: float(v) for k, v in (kv.split("=") for kv in text.split(","))} if text else {}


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


def _render_help(acts: dict) -> str:
    lines = [
        "swarmory: run and inspect coding-agent swarms.",
        "",
        "Operator:",
        "  swarmory try",
        "  swarmory run MISSION DESIGN [--seconds S] [--seed N] [--budget usd=5,checks=100]",
        "  swarmory row RUN | replay RUN | ask EXPERIMENT.toml [--go]",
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
    key = ns.key or f"{box.name}:{int(time.time() * 1e6)}:{secrets.token_hex(4)}"
    return box.act(full, body, key=key, to=ns.to, on=ns.on)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_render_help(_all_acts()))
        return
    verb, rest = args[0], args[1:]
    try:
        if verb == "try":
            ok, summary = try_run.run_try()
            print(summary)
            sys.exit(0 if ok else 1)
        if verb == "run":
            ap = argparse.ArgumentParser(prog="swarmory run")
            ap.add_argument("mission")
            ap.add_argument("design")
            ap.add_argument("--seconds", type=float, default=600)
            ap.add_argument("--seed", type=int, default=0)
            ap.add_argument("--budget", default="")
            ns = ap.parse_args(rest)
            m, d = Path(ns.mission).resolve(), Path(ns.design).resolve()
            folder = Path("runs") / f"{m.name}-{d.name}-{int(time.time())}"
            lab.run(lab.prepare(folder, m, d, None, _budget(ns.budget), ns.seed, ns.seconds), ns.seconds + 300)
            out = lab.row(folder)
        elif verb in ("row", "replay"):
            out = (lab.row if verb == "row" else lab.replay)(Path(rest[0]))
        elif verb == "ask":
            ap = argparse.ArgumentParser(prog="swarmory ask")
            ap.add_argument("file")
            ap.add_argument("--go", action="store_true")
            ns = ap.parse_args(rest)
            res = lab.ask(Path(ns.file), go=ns.go)
            out = {"missing": res["missing"], "arms": {a: [r["outcome"] for r in rs] for a, rs in res["rows"].items()}}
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
                out = box.inbox(ap.parse_args(rest).wait)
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
                out = box.submit(sha, ns.target, ns.expect, ns.note, key=f"{box.name}:{secrets.token_hex(6)}")
            elif rest:
                out = _run_plugin_verb(box, verb, rest[0], rest[1:], _all_acts(box))
            else:
                raise SystemExit(f"swarmory: no verb {verb}")
    except Refused as e:
        sys.exit(f"swarmory: {e.error}")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()

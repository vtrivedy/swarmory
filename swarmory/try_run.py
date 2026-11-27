"""Zero-argument, zero-spend self-check (`swarmory try`): verifies firing, replay, permutation invariance,
refusal non-interference, zero B6 embargo leaks, and no seat starvation."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from swarmory import lab
from swarmory.kernel.door import Refusal
from swarmory.kernel.kernel import Kernel
from swarmory.plugins.view import RunView

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
FLAT = ROOT / "designs" / "flat"


def _design(plugins: list) -> dict:
    return {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [
            {"name": "red-1", "group": "red", "cmd": None},
            {"name": "blue-1", "group": "blue", "cmd": None},
        ],
        "plugin": plugins,
    }


def _norm_log(events: list) -> str:
    out = []
    for e in events:
        b = dict(e["body"])
        if e["kind"] == "sys.tick":
            b.pop("wall", None)
        if e["kind"] == "judge.verdict":
            b.pop("seconds", None)
        if e["kind"] == "sys.boot":
            b.pop("seed", None)
        out.append({**e, "body": b})
    return json.dumps(out, sort_keys=True, separators=(",", ":"))


def _run_scenario(base: Path, plugins: list) -> tuple[Path, dict]:
    folder = lab.prepare(base / "run", GOLF, FLAT, _design(plugins), budget={"ticks": 8},
                         seed=7, state_dir=base / "state")
    k = Kernel(folder)
    try:
        while not k.judge.queue.empty():
            k.judge.decide(k.judge.queue.get())
        rbox, bbox = k.boxes["red-1"], k.boxes["blue-1"]
        checks = {"early_leak": False, "delayed_arrived": False, "starved": False, "refusal_mismatch": False}

        # Tick 0: red-1 posts (broadcast), takes lease, hits quota on 3rd act; blue-1 takes lease on its own line.
        k.sight.deliver("red-1", "turn")
        k.sight.deliver("blue-1", "turn")
        k.act(rbox, json.dumps({"verb": "board.post", "key": "r1", "to": "all", "body": {"text": "red-msg-1"}}).encode())
        k.act(rbox, json.dumps({"verb": "lease.take", "key": "r2", "body": {"target": "golf"}}).encode())
        # 3rd act hits quota(max_acts=2)
        try:
            k.act(rbox, json.dumps({"verb": "board.post", "key": "r3", "to": "all", "body": {"text": "over-quota"}}).encode())
        except Refusal:
            pass
        # blue-1 takes lease on blue line (must NOT conflict with red line!)
        k.act(bbox, json.dumps({"verb": "lease.take", "key": "b1", "body": {"target": "golf"}}).encode())
        k.append("kernel", "sys.turn.end", {"seat": "red-1", "turn": 1, "status": "ok"}, group="red")
        k.append("kernel", "sys.turn.end", {"seat": "blue-1", "turn": 1, "status": "ok"}, group="blue")

        # Advance ticks 1..4 via lockstep (embargo every=3 releases at tick 3; stall after=2 emits at tick 2)
        for _ in range(4):
            k.sight.maybe_advance()
            d_r = k.sight.deliver("red-1", "turn")
            d_b = k.sight.deliver("blue-1", "turn")
            if k.tick < 3:
                if any(f["by"] == "red-1" for f in d_b["facts"]):
                    checks["early_leak"] = True
            if k.tick >= 3:
                if any(f["by"] == "red-1" and f["kind"] == "a.board.post" for f in d_b["facts"]):
                    checks["delayed_arrived"] = True
            k.append("kernel", "sys.turn.end", {"seat": "red-1", "turn": d_r.get("turn", 0), "status": "ok"}, group="red")
            k.append("kernel", "sys.turn.end", {"seat": "blue-1", "turn": d_b.get("turn", 0), "status": "ok"}, group="blue")

        # Verify every refusal matches re-evaluation strictly against visible(seat, tick) & no unshown ordinal cited.
        for ev in k.log.events:
            if ev["kind"] == "sys.refusal":
                seat = ev["body"]["seat"]
                rv = k.sight._view(seat, at_tick=ev["tick"])
                # Re-run quota refuse hook on the refused act
                ref_kinds = []
                ak = ev["body"]["act_kind"]
                akind = ak if ak.startswith("a.") else f"a.{ak}"
                for _, decl in k.sight.plugins:
                    if fn := decl.get("refuse"):
                        res = fn({"by": seat, "kind": akind, "body": {"text": "over-quota"}}, rv)
                        if res is not None:
                            ref_kinds.append(res.kind)
                if sorted(set(ref_kinds)) != ev["body"]["kinds"]:
                    checks["refusal_mismatch"] = True

        # Check no seat starvation
        if k.sight.turns["red-1"] < 2 or k.sight.turns["blue-1"] < 2:
            checks["starved"] = True

        k.end("completed")
        state = lab.kernel_state(k)
        events = list(k.log.events)
        return folder, {"checks": checks, "state": state, "events": events, "digest": hashlib.sha256(_norm_log(events).encode()).hexdigest()}
    finally:
        k.close()


def _replay_hashseed(folder: Path, seed: int) -> str:
    code = (
        "import json, sys; from pathlib import Path; from swarmory import lab\n"
        "print(json.dumps(lab.replay(Path(sys.argv[1])), sort_keys=True))"
    )
    env = {**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": str(ROOT)}
    p = subprocess.run([sys.executable, "-c", code, str(folder)], capture_output=True, text=True, env=env, check=True)
    return p.stdout.strip()


def run_try(extra_plugins: list = None) -> tuple[bool, str]:
    base_plugins = [
        {"use": "board"},
        {"use": "lease", "ttl": 5},
        {"use": "embargo", "every": 3},
        {"use": "quota", "max_acts": 2, "kind": "a."},
        {"use": "stall", "after": 2},
        {"use": "wake", "settle": 0},
        *(extra_plugins or ()),
    ]
    with tempfile.TemporaryDirectory(prefix="swarmory-try-") as td:
        tp = Path(td)
        f1, r1 = _run_scenario(tp / "order1", base_plugins)
        f2, r2 = _run_scenario(tp / "order2", list(reversed(base_plugins)))

        evs = r1["events"]
        fired = {
            "board": any(e["kind"] == "a.board.post" for e in evs),
            "lease": any(e["kind"] == "a.lease.take" for e in evs),
            "embargo": (not r1["checks"]["early_leak"]) and r1["checks"]["delayed_arrived"],
            "quota": any(e["kind"] == "sys.refusal" and "budget" in e["body"]["kinds"] for e in evs),
            "stall": any(e["kind"] == "m.stall.notice" for e in evs),
            "wake": not r1["checks"]["starved"],
        }
        live_json = json.dumps(r1["state"], sort_keys=True)
        h0, h42 = _replay_hashseed(f1, 0), _replay_hashseed(f1, 42)
        results = {
            "plugins_fired": all(fired.values()),
            "replay_hashseed": (h0 == live_json and h42 == live_json),
            "permutation_invariant": (r1["digest"] == r2["digest"]),
            "refusal_isolation": (not r1["checks"]["refusal_mismatch"]),
            "zero_embargo_leak": (not r1["checks"]["early_leak"]),
            "no_starvation": (not r1["checks"]["starved"]),
        }
        ok = all(results.values())
        rows = [f"| {k} | {'PASS' if v else 'FAIL'} |" for k, v in results.items()]
        table = "| Check | Result |\n|---|---|\n" + "\n".join(rows) + f"\n\nDigest: {r1['digest'][:16]} | Fired: {fired}"
        return ok, table

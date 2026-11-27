"""A run: folds log.jsonl into store, judge and meter state, enforces Door auth/acts, and supervises seats."""
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

from swarmory.spec import load_limits

from .door import ACT_KEY_RE, SHA_RE, Refusal, load_secrets, make_token, parse_act, verify_seat
from .judge import Judge
from .log import KeyMismatch, Log
from .meter import Meter, nodes
from .store import Store

SAFE_ENV = ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")
DEFAULT_ACTS = {"board.post": {"text": ("str", 4096)}}


def _norm_acts(raw: dict) -> dict:
    fix = lambda s: (s[0], fix(s[1]), *s[2:]) if s[0] in ("opt", "list") else (s[0], tuple(s[1])) if s[0] == "enum" else tuple(s)
    return {v: {f: fix(sp) for f, sp in fields.items()} for v, fields in raw.items()}


class Kernel:
    def __init__(self, folder: Path):
        self.folder, self.boot = folder, json.loads((folder / "boot.json").read_text())
        self.mission = tomllib.loads((folder / "mission" / "mission.toml").read_text())
        self.design, self.limits = self.boot["design"], load_limits(self.boot.get("limits"))
        self.lock, self.tick, self.ended, self.folded = threading.RLock(), 0, False, 0
        self.boxes, self.sessions, self.shown, self.procs, self.exits = {}, {}, {}, {}, {}
        self.acts = _norm_acts(self.boot.get("acts") or self.design.get("acts") or DEFAULT_ACTS)
        self.store = Store(folder / "store.git", self.limits.max_push_bytes, self.limits.max_tree_bytes)
        self.judge = Judge(self, self.mission, folder / "mission")
        self.meter = Meter(self.boot.get("prices", {}), {"run": self.boot.get("budget", {}),
                           **{f"cell/{c['name']}": c.get("budget", {}) for c in self.design.get("cell", [])}})
        sec = load_secrets(self.boot.get("run_id") or folder.name,
                           Path(self.boot["state_dir"]) if self.boot.get("state_dir") else None)
        self.secret, self.op_token, self.view_token, self.gw_auth = (
            sec["secret"].encode(), sec["op"], sec["view"], sec["gateway"])
        self.store.gw_auth = self.gw_auth
        self.log = Log(folder / "log.jsonl"); self._fold_new()
        seed = self.store.init(folder / "mission" / "seed", sorted(self.lines()))
        if not self.log.events:
            seats = [{"name": "judge", "cell": "all", "line": "main", "verbs": None,
                      "cmd": None, "budget": {}, "args": {}}, *self.manifest()]
            boot_body = {"cid": self.boot["cid"], "seed": seed, "seats": seats, "groups": sorted({b["cell"] for b in seats}),
                         "lines": sorted(self.lines()), "assign": self.boot.get("assign", {}),
                         "limits": self.limits.to_dict(), "prices": self.boot.get("prices", {}),
                         "acts": self.acts, "tick": self.design.get("tick", {"driver": "wall", "period": 30})}
            self.append_batch([("kernel", "sys.boot", boot_body, "#boot", 0, None, None, None)] + [
                ("kernel", "sys.session", {"seat": b["name"], "n": 1, "state": "started", "box": b["name"]},
                 f"#session:{b['name']}:1", 0, None, None, b["cell"]) for b in seats])
            for line in sorted(self.lines()):
                for t in self.mission["target"]:
                    if t.get("better"):
                        self.judge.submit({**self.boxes["judge"], "line": line, "cell": self.cell_of(line)},
                                          {"target": t["id"], "commit": seed, "note": "seed", "key": f"#seed:{line}:{t['id']}"})
        tips = {e["body"]["line"]: e["body"]["tip"] for e in self.log.events
                if e["kind"] == "judge.verdict" and e["body"].get("landed") and e["body"].get("tip")}
        for line, tip in tips.items():
            if self.store.tip(line) != tip:
                self.store.move(f"refs/heads/{line}", tip)
        for aid in self.judge.pending():
            self.judge.queue.put(aid)

    def lines(self) -> set:
        return {c.get("line", "main") for c in self.design.get("cell", [{"name": "all"}])} or {"main"}

    def cell_of(self, line: str) -> str:
        return next((c["name"] for c in self.design.get("cell", []) if c.get("line", "main") == line), "all")

    def manifest(self) -> list:
        cells, out = {c["name"]: c for c in self.design.get("cell", [])}, []
        for s in self.design.get("seat", []):
            count = s.get("count", 1)
            for i in range(1, count + 1):
                name, cell = (f"{s['name']}-{i}" if count > 1 else s["name"]), s.get("cell", "all")
                line = cells.get(cell, {}).get("line", "main")
                out.append({"name": name, "cmd": s["cmd"], "cell": cell, "line": line, "verbs": s.get("verbs"),
                            "budget": s.get("budget", {}), "args": s.get("args", {})})
        return out

    def visible_refs(self, box: dict) -> tuple[dict, str]:
        ref = f"refs/heads/{box['line']}"
        tip = self.store.tip(box["line"])
        return ({ref: tip} if tip else {}), ref

    def _fold_new(self):
        with self.lock:
            for ev in self.log.events[self.folded:]:
                self.apply(ev); self.folded = ev["seq"]

    def apply(self, ev: dict):
        kind, b = ev["kind"], ev["body"]
        if kind == "sys.boot":
            self.acts = _norm_acts(b.get("acts") or {})
            for box in b["seats"]:
                self.boxes[box["name"]] = box; self.meter.limits[f"box/{box['name']}"] = box.get("budget", {})
        elif kind == "sys.session":
            self.sessions[b["seat"]] = b["n"]
        elif kind == "sys.tick":
            self.tick = b["n"]
        elif kind == "sys.end":
            self.ended = True
        elif kind == "sys.proc" and b["event"] == "exit":
            self.exits.setdefault(b["box"], []).append(b["code"])
        elif kind in ("a.submit", "judge.verdict", "judge.sealed"):
            self.judge.apply(ev)
        elif kind.startswith("meter."):
            self.meter.apply(ev)

    def append(self, by: str, kind: str, body: dict, key: str = None, on: int = None, to: str = None, group: str = None):
        ev = self.log.append(by, kind, body, key=key, tick=self.tick, on=on, to=to, group=group); self._fold_new(); return ev

    def append_batch(self, items: list) -> list:
        evs = self.log.append_batch(items); self._fold_new(); return evs

    def charge_check(self, box: dict, submit_seq: int):
        with self.lock:
            self.meter.refuse(box, {"checks": 1})
        return self.append("judge", "meter.check", {"seat": box["name"], "submit_seq": submit_seq,
                           "nodes": nodes(box), "checks": 1}, key=f"#check:{submit_seq}", group=box["cell"])

    def door_token(self, name: str) -> str:
        return make_token(self.secret, name, self.sessions[name], "door")

    def who_seat(self, token: str) -> dict:
        return self.boxes[verify_seat(self.secret, token, "door", self.sessions)[0]]

    def act(self, box: dict, raw: bytes) -> dict:
        groups = {n: b["cell"] for n, b in self.boxes.items()}
        ctx = {"seats": set(self.boxes), "targets": set(self.judge.targets), "groups": groups,
               "audiences": set(self.boxes) | set(groups.values()) | {"all"},
               "max_act_bytes": self.limits.max_act_bytes, "max_str_bytes": self.limits.max_str_bytes}
        try:
            p = parse_act(raw, box["name"], box.get("verbs"), self.acts, self.shown.get(box["name"], []), ctx)
        except Refusal as r:
            try:
                req = json.loads(raw or b"{}") if len(raw) <= self.limits.max_act_bytes else {}
            except ValueError:
                req = {}
            if type(req) is dict and type(req.get("key")) is str and ACT_KEY_RE.match(req["key"]):
                try:
                    self.append("kernel", "sys.refusal", {"seat": box["name"], "act_kind": str(req.get("verb", "")),
                                "kinds": [r.kind]}, key=f"#refusal:{box['name']}:{req['key']}",
                                to=box["name"], group=box["cell"])
                except KeyMismatch:
                    pass
            raise
        return self.append(box["name"], p["kind"], p["body"], key=p["key"], on=p["on"], to=p["to"], group=p["group"])

    def read_for(self, box: dict, after: int, kinds=(), wait: float = 0) -> list:
        kinds, name, cell = tuple(kinds), box["name"], box["cell"]
        vis = lambda e: (e["group"] in (None, cell) and (e["to"] in (None, "all", name, cell) or e["by"] == name)
                         and (not kinds or e["kind"].startswith(kinds)))
        evs = self.log.read(after, vis, min(float(wait), 30))
        with self.lock:
            sh = self.shown.setdefault(name, [])
            seen = set(sh)
            sh.extend(e["seq"] for e in evs if e["seq"] not in seen and not seen.add(e["seq"]))
        return evs

    def op(self, req: dict) -> dict:
        verb, key = req.get("verb"), req.get("key")
        if verb not in ("steer", "stop") or type(key) is not str or not ACT_KEY_RE.match(key):
            raise Refusal("bad_schema", "op requires verb steer|stop and valid key")
        body = {"text": str(req.get("text", ""))} if verb == "steer" else {"why": str(req.get("why", "operator"))}
        ev = self.append("op", f"op.{verb}", body, key=key, to=(req.get("to") if verb == "steer" else None))
        if verb == "stop" and not self.ended:
            self.end(why="stopped")
        return ev

    def internal_hold(self, req: dict) -> dict:
        seat, _ = verify_seat(self.secret, str(req.get("gw_token", "")), "gw", self.sessions)
        call, est = req.get("call"), req.get("est", 0)
        if type(call) is not str or not call or type(est) is bool or not isinstance(est, (int, float)) \
                or not math.isfinite(est) or est < 0:
            raise Refusal("bad_schema", "hold requires non-empty call and finite non-negative est")
        box, est = self.boxes[seat], float(est)
        with self.lock:
            self.meter.refuse(box, {"usd": est})
        return self.append("gateway", "meter.hold", {"call": call, "seat": seat, "est": est,
                           "gw_pid": req.get("gw_pid"), "nodes": nodes(box)}, key=f"#hold:{call}", group=box["cell"])

    def internal_push(self, req: dict) -> dict:
        seat, ref, sha = req.get("seat"), req.get("ref"), req.get("sha")
        if seat not in self.boxes or ref != f"refs/heads/seat/{seat}" or type(sha) is not str or not SHA_RE.match(sha):
            raise Refusal("bad_schema", "invalid push report")
        return self.append(seat, "a.push", {"ref": ref, "sha": sha},
                           key=f"#push:{seat}:{sha}", group=self.boxes[seat]["cell"])

    def start(self, box: dict):
        home = self.folder / "boxes" / box["name"]; home.mkdir(parents=True, exist_ok=True)
        env = {**{k: v for k, v in os.environ.items() if k in SAFE_ENV}, "SWARMORY_URL": self.url,
               "SWARMORY_TOKEN": self.door_token(box["name"]), "SWARMORY_NAME": box["name"],
               "SWARMORY_CELL": box["cell"], "SWARMORY_LINE": box["line"], "SWARMORY_SEED": str(self.boot["seed"]),
               "SWARMORY_ARGS": json.dumps(box["args"]), "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
        cmd = [c.format(python=sys.executable, design=self.folder / "design") for c in box["cmd"]]
        with (home / "out.log").open("a") as out:
            p = subprocess.Popen(cmd, cwd=home, env=env, stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        self.procs[box["name"]] = p
        self.append("kernel", "sys.proc", {"box": box["name"], "event": "start", "pid": p.pid}, group=box["cell"])

    def state(self) -> dict:
        j = self.judge
        return {"attempts": {i: [a["by"], a["target"], a["commit"], a["line"], a.get("expect")] for i, a in j.attempts.items()},
                "verdicts": {i: [v["state"], v["score"], v["landed"], v.get("tip"), v.get("why")] for i, v in j.verdicts.items()},
                "standing": {f"{l}/{t}": s for (l, t), s in j.standing.items()}, "spent": self.meter.totals(),
                "sealed": {f"{l}/{t}": [s["ok"], s["scores"]] for (l, t), s in j.sealed.items()},
                "boxes": sorted(self.boxes), "lines": {l: self.store.tip(l) for l in sorted(self.lines())}}

    def finished(self, name: str) -> bool:
        return bool(codes := self.exits.get(name)) and (codes[-1] == 0 or len(codes) > 5)

    def supervise(self):
        deadline = time.time() + self.boot.get("seconds", 600)
        for name, box in list(self.boxes.items()):
            if box["cmd"] and not self.finished(name):
                self.start(box)
        while not self.ended:
            time.sleep(0.1)
            for name, p in list(self.procs.items()):
                if p.poll() is not None:
                    del self.procs[name]
                    self.append("kernel", "sys.proc", {"box": name, "event": "exit", "code": p.returncode}, group=self.boxes[name]["cell"])
                    if not self.finished(name):
                        time.sleep(0.2 * len(self.exits[name])); self.start(self.boxes[name])
            seats = [n for n, b in self.boxes.items() if b["cmd"]]
            if (seats and all(self.finished(n) for n in seats) and not self.judge.pending()) or time.time() > deadline:
                self.end()

    def end(self, why: str = "completed"):
        for p in self.procs.values():
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for p in self.procs.values():
            p.wait()
        self.judge.seal(self.limits.sealed_k)
        self.append("kernel", "sys.end", {"why": why, "spent": self.meter.totals()}, key="#end")

    def close(self):
        self.log.close()

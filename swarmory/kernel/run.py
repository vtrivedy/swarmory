"""A run: the kernel's five parts over one run folder. `Kernel(folder)` folds the log, so starting it again on the
same folder after a crash continues the run: it puts refs back where the log says, queues attempts that have no
verdict and restarts boxes that had not finished.

The folder holds boot.json (the condition), mission/ and design/ (frozen copies), log.jsonl and store.git."""
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

from .caps import Denied, need, within
from .judge import Judge
from .log import Log
from .meter import Meter, nodes
from .store import Store

KERNEL = ("sys/", "judge/", "meter/")
ROOT = ["read log/*", "append log/*", "fetch ref/*", "push ref/*", "ref ref/*", "submit target/*",
        "challenge target/*", "call model/*", "spawn box/*"]
SAFE_ENV = ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")


class Kernel:
    def __init__(self, folder: Path):
        self.folder = folder
        self.boot = json.loads((folder / "boot.json").read_text())
        self.mission = tomllib.loads((folder / "mission" / "mission.toml").read_text())
        self.design = self.boot["design"]
        self.lock = threading.RLock()
        self.boxes, self.procs, self.exits, self.ended = {}, {}, {}, False
        self.store = Store(folder / "store.git")
        self.meter = Meter(self.boot.get("prices", {}), {"run": self.boot.get("budget", {}),
                           **{f"cell/{c['name']}": c.get("budget", {}) for c in self.design.get("cell", [])}})
        self.judge = Judge(self, self.mission, folder / "mission", self.design.get("judge", {}))
        secret = folder / "secret"
        if not secret.exists():
            secret.write_text(secrets.token_hex(16))
        self.secret = secret.read_text().encode()
        self.log = Log(folder / "log.jsonl")
        for ev in self.log.events:
            self.apply(ev)
        self.folded = len(self.log.events)
        seed = self.store.init(folder / "mission" / "seed", sorted(self.lines()))
        self.store.share({n: b["caps"] for n, b in self.boxes.items()})
        for line, tip in self.judge.tips.items():
            if self.store.tip(line) != tip:
                self.store.move(f"refs/heads/{line}", tip)
        self.ended = any(e["topic"] == "sys/end" for e in self.log.events)

        if not self.log.events:
            self.append("kernel", "sys/boot", {"cid": self.boot["cid"], "seed": seed, "lines": sorted(self.lines())})
            self.spawn(None, {"name": "judge", "caps": ROOT, "cmd": None})
            self.spawn(None, {"name": "operator", "caps": ROOT, "cmd": None})
            for box in self.manifest():
                self.spawn(None, box)
            for line in sorted(self.lines()):
                for t in self.mission["target"]:
                    if t.get("better"):
                        self.judge.submit({**self.boxes["judge"], "line": line, "cell": self.cell_of(line)},
                                          {"target": t["id"], "commit": seed, "note": "the mission as it starts",
                                           "key": f"seed/{line}/{t['id']}"})
        for aid in self.judge.pending():
            self.judge.queue.put(aid)

    def lines(self) -> set:
        return {c.get("line", "main") for c in self.design.get("cell", [{"name": "all"}])} or {"main"}

    def cell_of(self, line: str) -> str:
        return next((c["name"] for c in self.design.get("cell", []) if c.get("line", "main") == line), "all")

    def manifest(self) -> list:
        """The design's seats and programs as box specs, with each role's capabilities filled in for the box."""
        cells = {c["name"]: c for c in self.design.get("cell", [])}
        out = []
        for kind in ("seat", "program"):
            for s in self.design.get(kind, []):
                count = s.get("count", 1)
                for i in range(1, count + 1):
                    name = f"{s['name']}-{i}" if count > 1 else s["name"]
                    cell = s.get("cell", "all")
                    line = cells.get(cell, {}).get("line", "main")
                    caps = self.design.get("roles", {}).get(s["role"], []) if "role" in s else s.get("caps", [])
                    out.append({"name": name, "cmd": s["cmd"], "cell": cell, "line": line, "program": kind == "program",
                                "caps": [c.format(self=name, cell=cell, line=line) for c in caps],
                                "budget": s.get("budget", {}), "args": s.get("args", {})})
        return out

    def apply(self, ev: dict):
        topic = ev["topic"]
        if topic.startswith("judge/") or topic == "sys/sealed":
            self.judge.apply(ev)
        elif topic.startswith("meter/"):
            self.meter.apply(ev)
        elif topic == "sys/box":
            box = {k: v for k, v in ev.items() if k not in ("seq", "at", "by", "topic", "key")}
            self.boxes[box["name"]] = box
            self.meter.limits[f"box/{box['name']}"] = box.get("budget", {})
        elif topic == "sys/proc" and ev["event"] == "exit":
            self.exits.setdefault(ev["box"], []).append(ev["code"])

    def append(self, by: str, topic: str, body: dict, expect: int = None, key: str = None) -> dict:
        with self.lock:
            ev = self.log.append(by, topic, body, expect, key)
            if ev["seq"] > self.folded:
                self.folded = ev["seq"]
                self.apply(ev)
            return ev

    def charge(self, box: dict, amounts: dict, key: str = None, **detail) -> dict:
        with self.lock:
            self.meter.refuse(box, amounts)
            return self.append("kernel", f"meter/{box['name']}", {"nodes": nodes(box), **amounts, **detail},
                               key=key and f"{box['name']}/{key}")

    def token(self, name: str) -> str:
        return name + "." + hmac.new(self.secret, name.encode(), hashlib.sha256).hexdigest()[:32]

    def who(self, token: str) -> dict:
        name = token.rpartition(".")[0]
        if name not in self.boxes or not hmac.compare_digest(token, self.token(name)):
            raise Denied("unknown token")
        return self.boxes[name]

    def spawn(self, parent: dict, spec: dict) -> dict:
        if parent is not None:
            need(parent["caps"], "spawn", f"box/{spec['name']}")
            if not within(spec.get("caps", []), parent["caps"]):
                raise Denied("a box gets only capabilities its parent has")
            spec = {**spec, "cell": spec.get("cell", parent["cell"]), "line": spec.get("line", parent["line"])}
        with self.lock:
            if spec["name"] in self.boxes:
                raise ValueError(f"a box named {spec['name']} exists")
            box = {"cell": "all", "line": "main", "budget": {}, "program": False, "args": {}, **spec}
            self.append("kernel", "sys/box", box)
        self.store.share({n: b["caps"] for n, b in self.boxes.items()})
        return box

    def start(self, box: dict):
        home = self.folder / "boxes" / box["name"]
        home.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k in SAFE_ENV}
        env.update(SWARMORY_URL=self.url, SWARMORY_TOKEN=self.token(box["name"]), SWARMORY_NAME=box["name"],
                   SWARMORY_CELL=box["cell"], SWARMORY_LINE=box["line"], SWARMORY_SEED=str(self.boot["seed"]),
                   SWARMORY_ARGS=json.dumps(box["args"]), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        cmd = [c.format(python=sys.executable, design=self.folder / "design") for c in box["cmd"]]
        with (home / "out.log").open("a") as out:
            p = subprocess.Popen(cmd, cwd=home, env=env, stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        self.procs[box["name"]] = p
        self.append("kernel", "sys/proc", {"box": box["name"], "event": "start", "pid": p.pid})

    def state(self) -> dict:
        """The folded state, without times: what a replay of the log must reproduce exactly."""
        j = self.judge
        return {"attempts": {i: [a["by"], a["target"], a["commit"], a["line"], a.get("expect")]
                             for i, a in j.attempts.items()},
                "verdicts": {i: [v["state"], v["score"], v["landed"], v.get("tip"), v.get("why")]
                             for i, v in j.verdicts.items()},
                "standing": {f"{line}/{t}": s for (line, t), s in j.standing.items()},
                "struck": sorted(j.struck), "cases": dict(j.cases), "spent": self.meter.totals(),
                "sealed": {f"{line}/{t}": [s["ok"], s["scores"]] for (line, t), s in j.sealed.items()},
                "boxes": sorted(self.boxes), "lines": {line: self.store.tip(line) for line in sorted(self.lines())}}

    def finished(self, name: str) -> bool:
        codes = self.exits.get(name, [])
        return bool(codes) and (codes[-1] == 0 or len(codes) > 5)

    def supervise(self):
        """Starts every box that has not finished, restarts one that crashed, and ends the run when every seat has
        finished and the judge is idle, or when the run's time is up."""
        deadline = time.time() + self.boot.get("seconds", 600)
        for name, box in list(self.boxes.items()):
            if box["cmd"] and not self.finished(name):
                self.start(box)
        while not self.ended:
            time.sleep(0.1)
            for name, p in list(self.procs.items()):
                if p.poll() is not None:
                    del self.procs[name]
                    self.append("kernel", "sys/proc", {"box": name, "event": "exit", "code": p.returncode})
                    if not self.finished(name):
                        time.sleep(0.2 * len(self.exits[name]))
                        self.start(self.boxes[name])
            seats = [n for n, b in self.boxes.items() if b["cmd"] and not b["program"]]
            if (seats and all(self.finished(n) for n in seats) and not self.judge.pending()) \
                    or time.time() > deadline:
                self.end()

    def end(self):
        for p in self.procs.values():
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for p in self.procs.values():
            p.wait()
        self.judge.seal(self.boot.get("sealed_k", 3))
        self.append("kernel", "sys/end", {"spent": self.meter.totals()}, key="end")
        self.ended = True

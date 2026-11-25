"""The judge: every submitted commit becomes an attempt with a verdict. The judge merges it onto its line on the
server, refuses it if it reaches outside its target's paths, changes a frozen file or comes before its needs, runs
the target's gate check on the merged tree in a clean folder, and moves the line only by the landing rule: `record`
when a target has `better` (the score must beat the line's by `delta`), `pass` otherwise. After the run it grades
each line's standing commit on the sealed holdout tier, which never reaches an agent. A challenge that passes on the
mission's reference and fails on a landed attempt adds the case to the check, strikes every landed attempt that now
fails and moves the line back to the newest one that passes.

Topics: `judge/<cell>` holds attempts, verdicts, challenges, strikes and stands; `sys/sealed` the holdout grades."""
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

from .caps import need
from .meter import Over

SCORE = re.compile(r"^SCORE (-?[0-9.]+)\s*$", re.M)


def beats(score: float, best: float, better: str, delta: float) -> bool:
    need_ = abs(best) * delta
    return score < best - need_ if better == "lower" else score > best + need_


class Judge:
    def __init__(self, kernel, mission: dict, folder: Path, options: dict):
        self.k, self.folder, self.options = kernel, folder, options
        self.targets = {t["id"]: t for t in mission["target"]}
        self.attempts, self.verdicts, self.cases, self.struck = {}, {}, defaultdict(list), set()
        self.standing, self.history, self.tips, self.sealed = {}, defaultdict(list), {}, {}
        self.queue, self.locks, self.cache = queue.Queue(), defaultdict(threading.Lock), {}

    def apply(self, ev: dict):
        kind = ev.get("type")
        if kind == "attempt":
            self.attempts[ev["id"]] = ev
        elif kind == "verdict":
            self.verdicts[ev["attempt"]] = ev
            a = self.attempts[ev["attempt"]]
            if ev["landed"]:
                self.standing[a["line"], a["target"]] = {"attempt": a["id"], "tip": ev["tip"], "score": ev["score"]}
                self.history[a["line"], a["target"]].append(a["id"])
                self.tips[a["line"]] = ev["tip"]
        elif kind == "challenge" and ev["upheld"]:
            self.cases[ev["target"]].append(ev["case"])
        elif kind == "strike":
            self.struck.add(ev["attempt"])
        elif kind == "stand":
            self.standing[ev["line"], ev["target"]] = ev["stand"]
            self.tips[ev["line"]] = ev["stand"]["tip"]
        elif kind == "sealed":
            self.sealed[ev["line"], ev["target"]] = ev

    def pending(self) -> list:
        return [i for i in self.attempts if i not in self.verdicts]

    def version(self, target: str) -> str:
        return f"{target}@{len(self.cases[target])}"

    def submit(self, box: dict, req: dict) -> dict:
        target = req.get("target") or next(iter(self.targets))
        need(box["caps"], "submit", f"target/{target}")
        if target not in self.targets or not isinstance(req.get("commit"), str):
            raise ValueError("give a target this mission has and the commit to check")
        with self.k.lock:
            ev = self.k.append(box["name"], f"judge/{box['cell']}", {
                "type": "attempt", "id": f"a{len(self.attempts)}", "target": target, "commit": req["commit"],
                "line": box["line"], "cell": box["cell"], "expect": req.get("expect"), "note": req.get("note"),
                "spent": self.k.meter.totals()}, key=req.get("key"))
            if ev["id"] not in self.verdicts:
                self.queue.put(ev["id"])
        return ev

    def work(self):
        while True:
            aid = self.queue.get()
            try:
                self.decide(aid)
            except Exception as e:
                a = self.attempts[aid]
                self.k.append("judge", f"judge/{a['cell']}", {
                    "type": "verdict", "attempt": aid, "target": a["target"], "line": a["line"], "ok": False,
                    "score": None, "landed": False, "state": "error", "why": f"the judge failed: {e}"},
                    key=f"verdict/{aid}")

    def decide(self, aid: str):
        """Checks run in parallel; only landing takes the line's lock. An attempt that would land on a line that
        moved while it was checked is merged and checked again on the new tip."""
        a, started = self.attempts[aid], time.monotonic()
        while aid not in self.verdicts:
            tip = self.tips.get(a["line"]) or self.k.store.tip(a["line"])
            body = self.verdict(a, self.targets[a["target"]], tip)
            with self.locks[a["line"]]:
                if aid in self.verdicts or body["landed"] and tip != self.tips.get(a["line"], tip):
                    continue
                body["seconds"] = round(time.monotonic() - started, 3)
                self.k.append("judge", f"judge/{a['cell']}", {
                    "type": "verdict", "attempt": aid, "target": a["target"], "line": a["line"], **body},
                    key=f"verdict/{aid}")
                if body["landed"]:
                    self.k.store.move(f"refs/heads/{a['line']}", body["tip"])

    def verdict(self, a: dict, t: dict, tip: str) -> dict:
        store, box = self.k.store, self.k.boxes[a["by"]]

        def refused(why):
            return {"ok": False, "score": None, "landed": False, "state": "refused", "why": why}
        if not store.reachable(a["commit"], box["caps"]):
            return refused("no commit by that name that you can read: push it to your branch first")
        store.move(f"refs/attempts/{a['cell']}/{a['id']}", a["commit"])
        if self.options.get("expect") == "required" and a.get("expect") is None and a["by"] != "judge":
            return refused("this design asks for a forecast: submit with --expect")
        frozen = store.git("diff-tree", "-r", "--name-only", "refs/seed", a["commit"], "--", *t.get("frozen", []),
                           ":(glob)**/.gitattributes", "private") or ""
        if frozen:
            return refused(f"it changes frozen files: {', '.join(frozen.split()[:5])}")
        base = store.git("merge-base", tip, a["commit"], check=False)
        if base is None:
            return refused(f"it shares no history with {a['line']}")
        changed = (store.git("diff-tree", "-r", "--name-only", base, a["commit"]) or "").split()
        outside = [p for p in changed if t.get("paths") and not p.startswith(tuple(t["paths"]))]
        if outside:
            return refused(f"it changes files outside {t['id']}'s paths: {', '.join(outside[:5])}")
        unmet = [n for n in t.get("needs", []) if (a["line"], n) not in self.standing]
        if unmet:
            return refused(f"{t['id']} needs {', '.join(unmet)} to pass on {a['line']} first")
        stand = self.standing.get((a["line"], t["id"]))
        if stand and not t.get("better"):
            return refused(f"{t['id']} already passed on {a['line']}")
        tree = store.git("rev-parse", f"{a['commit']}^{{tree}}")
        if base != tip:
            merged = store.git("merge-tree", "--write-tree", "--no-messages", tip, a["commit"], check=False)
            if merged is None:
                return refused(f"it conflicts with {a['line']} ({tip[:7]}): rebase on it and submit again")
            tree = merged.split()[0]
        try:
            if a["by"] != "judge":
                self.k.charge(box, {"checks": 1}, key=f"check/{a['id']}")
        except Over as e:
            return refused(f"no checks left: {e}")
        out = self.check(t, tree, "gate")
        landed = out["ok"] and (not t.get("better") or out["score"] is not None and (
            stand is None or stand["score"] is None or beats(out["score"], stand["score"], t["better"],
                                                             t.get("delta", 0))))
        why = None
        if not out["ok"]:
            why = "the gate check failed" + (f": {out['last']}" if t["check"].get("says") == "cases" else "")
        elif not landed and t.get("better"):
            why = f"score {out['score']:g} does not beat {a['line']}'s {stand['score']:g}" if stand else "no SCORE"
        new = (a["commit"] if base == tip else store.commit(tree, [tip, a["commit"]], f"{a['id']} merged")) \
            if landed else None
        return {"ok": out["ok"], "score": out["score"], "landed": landed, "tip": new, "why": why,
                "state": "passed" if landed else "scored", "check": self.version(t["id"]), "cached": out["cached"]}

    def check(self, t: dict, tree: str, tier: str, cases: list = None) -> dict:
        cases = self.cases[t["id"]] if cases is None else cases
        memo = (tree, tier, t["id"], json.dumps(cases))
        if tier == "gate" and memo in self.cache:
            return {**self.cache[memo], "cached": True}
        folder = Path(tempfile.mkdtemp(prefix="check-"))
        try:
            archive = subprocess.Popen(["git", "--git-dir", str(self.k.store.path), "archive", tree],
                                       stdout=subprocess.PIPE)
            subprocess.run(["tar", "-x", "-C", str(folder)], stdin=archive.stdout, check=True)
            archive.wait()
            if (self.folder / "private").exists():
                shutil.copytree(self.folder / "private", folder / "private")
                (folder / "private" / "cases.json").write_text(json.dumps(cases))
            with tempfile.TemporaryFile() as sink:
                p = subprocess.Popen(["sh", "-c", t["check"][tier]], cwd=folder, stdout=sink,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                                     env={"PATH": os.environ["PATH"], "HOME": str(folder), "TARGET": t["id"]})
                try:
                    code = p.wait(timeout=t["check"].get("seconds", 60))
                except subprocess.TimeoutExpired:
                    code = None
                sink.seek(0)
                text = sink.read().decode(errors="replace")
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        scores = SCORE.findall(text)
        lines = text.strip().splitlines()
        out = {"ok": code == 0, "score": float(scores[-1]) if scores else None, "last": lines[-1] if lines else ""}
        if tier == "gate":
            self.cache[memo] = out
        return {**out, "cached": False}

    def challenge(self, box: dict, req: dict) -> dict:
        a = self.attempts.get(req.get("attempt"))
        if a is None or not self.verdicts.get(a["id"], {}).get("landed"):
            raise ValueError("challenge an attempt that landed")
        need(box["caps"], "challenge", f"target/{a['target']}")
        t, case = self.targets[a["target"]], req.get("case")
        with self.locks[a["line"]]:
            cases = self.cases[t["id"]] + [case]
            ref = self.check(t, self.k.store.git("rev-parse", "refs/seed^{tree}"), "gate", cases)
            tip = self.verdicts[a["id"]]["tip"]
            got = self.check(t, self.k.store.git("rev-parse", f"{tip}^{{tree}}"), "gate", cases)
            upheld = ref["ok"] and not got["ok"]
            ev = self.k.append("judge", f"judge/{a['cell']}", {
                "type": "challenge", "attempt": a["id"], "target": t["id"], "case": case, "from": box["name"],
                "upheld": upheld, "reference_ok": ref["ok"], "check": self.version(t["id"])},
                key=f"challenge/{a['id']}/{json.dumps(case)}")
            if upheld:
                self.recheck(a["line"], t, a["cell"])
        return ev

    def recheck(self, line: str, t: dict, cell: str):
        """After a case is added: strike landed attempts that now fail, newest first, and stand on the first that
        passes, or on the mission's seed when none does."""
        stand = {"attempt": None, "tip": self.k.store.git("rev-parse", "refs/seed"), "score": None}
        for aid in reversed([i for i in self.history[line, t["id"]] if i not in self.struck]):
            tip = self.verdicts[aid]["tip"]
            out = self.check(t, self.k.store.git("rev-parse", f"{tip}^{{tree}}"), "gate")
            if out["ok"]:
                stand = {"attempt": aid, "tip": tip, "score": out["score"]}
                break
            self.k.append("judge", f"judge/{cell}", {"type": "strike", "attempt": aid, "check": self.version(t["id"]),
                                                     "why": "fails a case added by a challenge"}, key=f"strike/{aid}")
        self.k.append("judge", f"judge/{cell}", {"type": "stand", "line": line, "target": t["id"], "stand": stand})
        self.k.store.move(f"refs/heads/{line}", stand["tip"])

    def seal(self, k: int):
        for (line, target), stand in list(self.standing.items()):
            t = self.targets[target]
            if not t["check"].get("holdout") or not stand.get("attempt") or (line, target) in self.sealed:
                continue
            tree = self.k.store.git("rev-parse", f"{stand['tip']}^{{tree}}")
            grades = [self.check(t, tree, "holdout") for _ in range(k)]
            self.k.append("judge", "sys/sealed", {
                "type": "sealed", "line": line, "target": target, "attempt": stand["attempt"],
                "gate": stand["score"], "ok": [g["ok"] for g in grades], "scores": [g["score"] for g in grades]},
                key=f"sealed/{line}/{target}")

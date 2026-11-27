"""The judge: merges submitted commits, enforces frozen/path/needs rules, runs gate/holdout without private/ in cwd."""
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

from .door import ACT_KEY_RE, Refusal, in_paths
from .meter import Over
from .store import need

SCORE = re.compile(r"^SCORE (-?[0-9.]+)\s*$", re.M)


def beats(score: float, best: float, better: str, delta: float) -> bool:
    need_ = abs(best) * delta
    return score < best - need_ if better == "lower" else score > best + need_


class Judge:
    def __init__(self, kernel, mission: dict, folder: Path):
        self.k, self.folder = kernel, folder
        self.targets = {t["id"]: t for t in mission["target"]}
        self.attempts, self.verdicts, self.standing, self.sealed = {}, {}, {}, {}
        self.counts, self.seq_to_aid = defaultdict(int), {}
        self.queue, self.locks = queue.Queue(), defaultdict(threading.Lock)

    def apply(self, ev: dict):
        kind, b = ev["kind"], ev["body"]
        if kind == "a.submit":
            self.counts[ev["by"]] += 1
            aid = f"{ev['by']}-{self.counts[ev['by']]}"
            self.seq_to_aid[ev["seq"]] = aid
            self.attempts[aid] = {**b, "id": aid, "by": ev["by"], "seq": ev["seq"], "group": ev["group"]}
        elif kind == "judge.verdict":
            self.verdicts[b["attempt"]] = b
            if b["landed"]:
                self.standing[b["line"], b["target"]] = {"attempt": b["attempt"], "tip": b["tip"], "score": b["score"]}
        elif kind == "judge.sealed":
            self.sealed[b["line"], b["target"]] = b

    def pending(self) -> list:
        return [i for i in self.attempts if i not in self.verdicts]

    def submit(self, box: dict, req: dict) -> dict:
        target = req.get("target") or next(iter(self.targets))
        need(box["caps"], "submit", f"target/{target}")
        if box.get("verbs") is not None and "submit" not in box["verbs"]:
            raise Refusal("unauthorized_verb", f"seat {box['name']} may not submit", 403)
        if target not in self.targets or type(req.get("commit")) is not str:
            raise Refusal("unknown_target" if target not in self.targets else "bad_schema", "bad target or commit")
        key = req.get("key")
        if box["name"] != "judge" and key is not None and (type(key) is not str or not ACT_KEY_RE.match(key)):
            raise Refusal("bad_schema", "invalid submit key")
        body = {"target": target, "commit": req["commit"], "line": box["line"],
                "expect": req.get("expect"), "note": req.get("note")}
        ev = self.k.append(box["name"], "a.submit", body, key=key, group=box["cell"])
        aid = self.seq_to_aid[ev["seq"]]
        if aid not in self.verdicts:
            self.queue.put(aid)
        return ev

    def work(self):
        while True:
            aid = self.queue.get()
            try:
                self.decide(aid)
            except Exception as e:
                a = self.attempts[aid]
                self.k.append("judge", "judge.verdict", {
                    "attempt": aid, "submit_seq": a["seq"], "target": a["target"], "line": a["line"],
                    "ok": False, "score": None, "landed": False, "state": "error", "why": f"the judge failed: {e}"},
                    key=f"#verdict:{aid}", on=a["seq"], group=a["group"])

    def decide(self, aid: str):
        a, started = self.attempts[aid], time.monotonic()
        while aid not in self.verdicts:
            tip = self.k.store.tip(a["line"])
            body = self.verdict(a, self.targets[a["target"]], tip)
            with self.locks[a["line"]]:
                if aid in self.verdicts or body["landed"] and tip != self.k.store.tip(a["line"]):
                    continue
                body["seconds"] = round(time.monotonic() - started, 3)
                body["spent"] = self.k.meter.totals()
                self.k.append("judge", "judge.verdict", {
                    "attempt": aid, "submit_seq": a["seq"], "target": a["target"], "line": a["line"], **body},
                    key=f"#verdict:{aid}", on=a["seq"], group=a["group"])
                if body["landed"]:
                    self.k.store.move(f"refs/heads/{a['line']}", body["tip"])

    def verdict(self, a: dict, t: dict, tip: str) -> dict:
        store, box = self.k.store, self.k.boxes[a["by"]]
        refused = lambda why: {"ok": False, "score": None, "landed": False, "state": "refused", "why": why}
        if not store.reachable(a["commit"], box["caps"]):
            return refused("no commit by that name that you can read: push it to your branch first")
        store.move(f"refs/attempts/{a['group']}/{a['id']}", a["commit"])
        seed_diff = (store.git("diff-tree", "-r", "--name-only", "refs/seed", a["commit"]) or "").splitlines()
        frozen = [p for p in seed_diff if in_paths(p, (*t.get("frozen", []), "private"))
                  or p == ".gitattributes" or p.endswith("/.gitattributes")]
        if frozen:
            return refused(f"it changes frozen files: {', '.join(frozen[:5])}")
        base = store.git("merge-base", tip, a["commit"], check=False)
        if base is None:
            return refused(f"it shares no history with {a['line']}")
        changed = (store.git("diff-tree", "-r", "--name-only", base, a["commit"]) or "").splitlines()
        outside = [p for p in changed if t.get("paths") and not in_paths(p, t["paths"])]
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
                self.k.charge_check(box, a["id"], a["seq"])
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
                "state": "passed" if landed else "scored"}

    def check(self, t: dict, tree: str, tier: str) -> dict:
        folder = Path(tempfile.mkdtemp(prefix="check-"))
        priv = shlex.quote(str(self.folder / "private")) + "/"
        cmd = re.sub(r"(^|\s)private/", lambda m: m.group(1) + priv, t["check"][tier])
        env = {"PATH": os.environ["PATH"], "HOME": str(folder), "TARGET": t["id"],
               "FROZEN": json.dumps(t.get("frozen", []))}
        try:
            archive = subprocess.Popen(["git", "--git-dir", str(self.k.store.path), "archive", tree],
                                       stdout=subprocess.PIPE)
            subprocess.run(["tar", "-x", "-C", str(folder)], stdin=archive.stdout, check=True)
            archive.wait()
            with tempfile.TemporaryFile() as sink:
                p = subprocess.Popen(["sh", "-c", cmd], cwd=folder, stdout=sink, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True, env=env)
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
        scores, lines = SCORE.findall(text), text.strip().splitlines()
        return {"ok": code == 0, "score": float(scores[-1]) if scores else None, "last": lines[-1] if lines else ""}

    def seal(self, k: int):
        for (line, target), stand in list(self.standing.items()):
            t = self.targets[target]
            if not t["check"].get("holdout") or not stand.get("attempt") or (line, target) in self.sealed:
                continue
            tree = self.k.store.git("rev-parse", f"{stand['tip']}^{{tree}}")
            grades = [self.check(t, tree, "holdout") for _ in range(k)]
            self.k.append("judge", "judge.sealed", {
                "line": line, "target": target, "attempt": stand["attempt"], "gate": stand["score"],
                "ok": [g["ok"] for g in grades], "scores": [g["score"] for g in grades]},
                key=f"#sealed:{line}:{target}", group=None)

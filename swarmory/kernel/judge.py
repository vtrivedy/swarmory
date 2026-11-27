"""Epistemic Judge: pre-extraction ls-tree gate, replace/merge fold, 1-by-1 runner streaming, seed canary."""
import math, queue, threading, time
from collections import defaultdict
from pathlib import Path

from swarmory.backends import make_box
from swarmory.backends.local import grade_tree
from .door import ACT_KEY_RE, SHA_RE, Refusal, check_collisions, check_mode, check_path, in_paths
from .meter import Over
from .store import build_tree, ls_tree_entries

RUNNER = Path(__file__).resolve().parents[1] / "runner.py"
SUBMIT_KEYS = frozenset({"target", "commit", "expect", "note", "key"})
beats = lambda s, b, better, d: s < b - abs(b) * d if better == "lower" else s > b + abs(b) * d

class Judge:
    def __init__(self, kernel, mission: dict, folder: Path, box=None):
        self.k, self.folder, self.mission = kernel, folder, mission
        self.box = box or make_box(kernel.boot.get("box_kind", "process"))
        self.targets = {t["id"]: t for t in mission["target"]}
        self.attempts, self.verdicts, self.standing, self.sealed = {}, {}, {}, {}
        self.counts, self.seq_to_aid, self.dedup = defaultdict(int), {}, {}
        self.queue, self.locks, self.buffered = queue.Queue(), defaultdict(threading.Lock), {}
        self._seed_cache = None

    def pending(self) -> list: return [i for i in self.attempts if i not in self.verdicts]
    def has_ungraded(self) -> bool: return any(i not in self.verdicts and (a["by"], a["n"]) not in self.buffered for i, a in self.attempts.items())
    def _ref(self, kind: str, why: str, state: str = "refused") -> dict:
        return {"ok": False, "score": None, "landed": False, "tip": None, "state": state, "why": why, "unlanded_paths": [], **({"kind": kind} if kind else {})}
    def _resp(self, ev: dict) -> dict:
        aid = self.seq_to_aid[ev["seq"]]
        v = self.verdicts.get(aid)
        return {**{k: x for k, x in ev.items() if k not in ("seq", "on")}, "attempt": aid,
                **({"verdict": {k: x for k, x in v.items() if k not in ("submit_seq", "spent", "seconds")}} if v else {})}
    def _frozen(self, t: dict) -> list: return list(dict.fromkeys([*self.mission.get("frozen", ()), *t.get("frozen", ())]))
    def _tree_sig(self, tmap: dict, pred) -> dict: return {p: (m, s) for p, (m, s, _) in tmap.items() if pred(p)}
    def _seed(self, frozen: list) -> tuple[str, dict]:
        if self._seed_cache is None:
            sha = self.k.store.git("rev-parse", "refs/seed")
            self._seed_cache = (sha, self._gate_tree(f"{sha}^{{tree}}", frozen)[0])
        return self._seed_cache
    def apply(self, ev: dict):
        kind, b = ev["kind"], ev["body"]
        if kind == "a.submit":
            self.counts[ev["by"]] += 1
            n, aid = self.counts[ev["by"]], f"{ev['by']}-{self.counts[ev['by']]}"
            self.seq_to_aid[ev["seq"]] = aid
            self.attempts[aid] = {**b, "id": aid, "n": n, "by": ev["by"], "seq": ev["seq"], "group": ev["group"]}
            self.dedup.setdefault((ev["by"], b["target"], b["commit"]), ev)
        elif kind == "judge.verdict":
            self.verdicts[b["attempt"]] = b
            if b["landed"]: self.standing[b["line"], b["target"]] = {"attempt": b["attempt"], "tip": b["tip"], "score": b["score"], "tick": ev["tick"]}
        elif kind == "judge.sealed": self.sealed[b["line"], b["target"]] = b
    def submit(self, box: dict, req: dict) -> dict:
        if type(req) is not dict or set(req) - SUBMIT_KEYS: raise Refusal("bad_schema", "unexpected submit field")
        target, key, expect, note = req.get("target") or next(iter(self.targets)), req.get("key"), req.get("expect"), req.get("note")
        if box.get("verbs") is not None and "submit" not in box["verbs"]: raise Refusal("unauthorized_verb", f"seat {box['name']} may not submit", 403)
        if target not in self.targets or type(req.get("commit")) is not str or not SHA_RE.match(req["commit"]):
            raise Refusal("unknown_target" if target not in self.targets else "bad_schema", "bad target or commit")
        if expect is not None and (type(expect) is bool or not isinstance(expect, (int, float)) or not math.isfinite(expect)): raise Refusal("bad_schema", "expect must be a finite number")
        if note is not None and (type(note) is not str or "\x00" in note or len(note.encode()) > 1024): raise Refusal("bad_schema", "note must be a string <= 1024 bytes without NUL")
        if box["name"] != "judge":
            if key is not None and (type(key) is not str or not ACT_KEY_RE.match(key)): raise Refusal("bad_schema", "invalid submit key")
            if prev := self.dedup.get((box["name"], target, req["commit"])): return self._resp(prev)
        body = {"target": target, "commit": req["commit"], "line": box["line"], "expect": expect, "note": note}
        if box["name"] != "judge": self.k.sight.enforce_refuse({"by": box["name"], "kind": "a.submit", "body": body, "group": box["cell"], "key": key})
        ev = self.k.append(box["name"], "a.submit", body, key=key, group=box["cell"])
        if (aid := self.seq_to_aid[ev["seq"]]) not in self.verdicts: self.queue.put(aid)
        return self._resp(ev)
    def work(self):
        while True:
            aid = self.queue.get()
            try: self.decide(aid)
            except Exception as e: self._emit_verdict(self.attempts[aid], self._ref("", f"judge error: {e}", state="error"))
            finally:
                if not self.k.ended and not self.k.log._closed: self.k.sight.maybe_advance()
    def _record_verdict(self, a: dict, body: dict):
        secs, graded_tip, deferred = body.get("seconds", 0.0), body.pop("_tip", None), body.pop("_charge", False)
        if deferred:
            try: self.k.charge_check(self.k.boxes[a["by"]], a["seq"])
            except Over as e: body = {**self._ref("no_checks_left", str(e)), "seconds": secs}
        if body.get("landed") and graded_tip is not None and graded_tip != self.k.store.tip(a["line"]):
            body = {**self.verdict(a, self.targets[a["target"]], self.k.store.tip(a["line"]), charge=False), "seconds": secs}
        body["spent"] = self.k.meter.totals()
        self.k.append("judge", "judge.verdict", {"attempt": a["id"], "id": [a["by"], a["n"]], "submit_seq": a["seq"],
                      "target": a["target"], "line": a["line"], **body}, key=f"#verdict:{a['seq']}", on=a["seq"], group=a["group"])
        if body.get("landed") and body.get("tip"): self.k.store.move(f"refs/heads/{a['line']}", body["tip"])
    def _emit_verdict(self, a: dict, body: dict):
        if self.k.tick_driver == "lockstep" and a["by"] != "judge":
            with self.k.lock: self.buffered[a["by"], a["n"]] = (a, body)
        else: self._record_verdict(a, body)
    def flush_lockstep(self):
        with self.k.lock: items = [self.buffered.pop(k) for k in sorted(self.buffered)]
        for a, body in items:
            if a["id"] not in self.verdicts: self._record_verdict(a, body)
    def _gate_tree(self, tree_ish: str, frozen: list) -> tuple[dict, int]:
        items = ls_tree_entries(self.k.store.path, tree_ish)
        if len(items) > self.k.limits.max_tree_files: raise Refusal("too_large", "file count exceeds max_tree_files")
        total, by_path, sz_b, ff = 0, {}, 0, [f.casefold() for f in frozen]
        for mode, sha, sz, path in items:
            check_mode(mode)
            check_path(path)
            if (total := total + sz) > self.k.limits.max_tree_bytes: raise Refusal("too_large", "tree exceeds max_tree_bytes")
            by_path[path] = (mode, sha, sz)
            if not in_paths(path.casefold(), ff): sz_b += sz
        check_collisions(by_path)
        return by_path, sz_b
    def _frozen_ok(self, cand: dict, seed: dict, frozen: list) -> bool:
        ff = [f.casefold() for f in (*frozen, "private")]
        return self._tree_sig(cand, lambda p: in_paths(p.casefold(), ff)) == self._tree_sig(seed, lambda p: in_paths(p.casefold(), ff))
    def decide(self, aid: str):
        a, started = self.attempts[aid], time.monotonic()
        while aid not in self.verdicts:
            tip = self.k.store.tip(a["line"])
            body = self.verdict(a, self.targets[a["target"]], tip)
            with self.locks[a["line"]]:
                if aid in self.verdicts or (body["landed"] and tip != self.k.store.tip(a["line"])): continue
                body.update(seconds=round(time.monotonic() - started, 3), spent=self.k.meter.totals(), _tip=tip)
                self._emit_verdict(a, body)
                return
    def verdict(self, a: dict, t: dict, tip: str, charge: bool = True) -> dict:
        store, box, frozen = self.k.store, self.k.boxes[a["by"]], self._frozen(t)
        if a["by"] != "judge" and not store.has_push(a["by"], a["commit"]): return self._ref("not_pushed", "commit was not pushed by this seat")
        try:
            seed_sha, seed_map = self._seed(frozen)
            cand_tree = store.git("rev-parse", f"{a['commit']}^{{tree}}")
            cand_map, cand_b = self._gate_tree(cand_tree, frozen)
            tip_map, _ = self._gate_tree(f"{tip}^{{tree}}", frozen)
        except Refusal as r: return self._ref(r.kind, r.text)
        if not self._frozen_ok(cand_map, seed_map, frozen): return self._ref("frozen", "changes frozen files")
        if unmet := [n for n in t.get("needs", ()) if (a["line"], n) not in self.standing]: return self._ref("needs_unmet", f"needs {', '.join(unmet)}")
        stand = self.standing.get((a["line"], t["id"]))
        if stand and not t.get("better"): return self._ref("bad_schema", f"{t['id']} already passed")
        if (base := store.git("merge-base", tip, a["commit"], check=False)) is None: return self._ref("bad_path", f"no common history with {a['line']}")
        tpaths, landing = t.get("paths") or [], t.get("landing", "replace")
        if tpaths and any(not in_paths(p, tpaths) for p in (store.git("diff-tree", "-r", "--name-only", base, a["commit"]) or "").splitlines()):
            return self._ref("outside_paths", f"changes files outside {t['id']}'s paths")
        etree, ebytes, can_land, unlanded = cand_tree, cand_b, True, []
        if landing == "replace" and tpaths:
            etree = build_tree(store.path, {**{p: v for p, v in tip_map.items() if not in_paths(p, tpaths)}, **{p: v for p, v in cand_map.items() if in_paths(p, tpaths)}})
            _, ebytes = self._gate_tree(etree, frozen)
        elif landing == "merge" and base != tip:
            if (mt := store.git("merge-tree", "--write-tree", "--no-messages", tip, a["commit"], check=False)) is None:
                can_land, unlanded = False, list(tpaths)
            else:
                etree = mt.splitlines()[0].split()[0]
                try: mmap, ebytes = self._gate_tree(etree, frozen)
                except Refusal as r: return self._ref(r.kind, r.text)
                if not self._frozen_ok(mmap, seed_map, frozen): return self._ref("frozen", "merge changes frozen files")
                if tpaths and self._tree_sig(mmap, lambda p: not in_paths(p, tpaths)) != self._tree_sig(tip_map, lambda p: not in_paths(p, tpaths)):
                    return self._ref("outside_paths", "merge alters files outside target paths")
        deferred = charge and a["by"] != "judge" and self.k.tick_driver == "lockstep"
        try:
            if deferred:
                with self.k.lock: self.k.meter.refuse(box, {"checks": 1})
            elif charge and a["by"] != "judge": self.k.charge_check(box, a["seq"])
        except Over as e: return self._ref("no_checks_left", str(e))
        out = self.grade_with_canary(t, etree, "gate", ebytes, f"{seed_sha}^{{tree}}")
        if out.get("unscored"): return self._ref("", out["unscored"], state="unscored")
        score, better = out["score"], t.get("better")
        landed = can_land and out["ok"] and (not better or (score is not None and (stand is None or stand["score"] is None or beats(score, stand["score"], better, t.get("delta", 0)))))
        new = (a["commit"] if base == tip and etree == cand_tree else store.commit(etree, [tip, a["commit"]], f"{a['id']} landed")) if landed else None
        why = None if landed else (out.get("why") or ("conflict" if not can_land else "did not beat standing"))
        return {"ok": out["ok"], "score": score, "landed": landed, "tip": new, "why": why,
                "state": "passed" if landed else "scored", "unlanded_paths": unlanded, "_charge": deferred}
    def grade_with_canary(self, t: dict, tree: str, tier: str, size_bytes: int, seed_tree: str) -> dict:
        return grade_tree(self.box, self.k.store.path, tree, RUNNER, t, self.folder / "private" / f"{t['id']}.{tier}.jsonl",
                          size_bytes, self.k.limits.max_answer_bytes, self.folder / "private" / t["id"], seed_tree)
    def seal(self, k: int):
        seed_sha = self.k.store.git("rev-parse", "refs/seed")
        for (line, target), stand in list(self.standing.items()):
            t = self.targets[target]
            if not (self.folder / "private" / f"{target}.holdout.jsonl").exists() or not stand.get("attempt") or (line, target) in self.sealed: continue
            tree = self.k.store.git("rev-parse", f"{stand['tip']}^{{tree}}")
            _, sz = self._gate_tree(tree, self._frozen(t))
            grades = [self.grade_with_canary(t, tree, "holdout", sz, f"{seed_sha}^{{tree}}") for _ in range(k)]
            self.k.append("judge", "judge.sealed", {"line": line, "target": target, "attempt": stand["attempt"], "gate": stand["score"],
                          "ok": [bool(g.get("ok")) for g in grades], "scores": [g.get("score") for g in grades]}, key=f"#sealed:{line}:{target}", group=None)

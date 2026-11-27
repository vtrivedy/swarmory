"""Epistemic Judge: pre-extraction ls-tree gate, replace/merge scope fold, 1-by-1 runner streaming, seed canary."""
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

from swarmory.backends.local import BoxStartError, ContainerBox, ProcessBox

from .door import ACT_KEY_RE, SHA_RE, Refusal, check_collisions, check_mode, check_path, in_paths
from .meter import Over

RUNNER = Path(__file__).resolve().parents[1] / "runner.py"


def beats(score: float, best: float, better: str, delta: float) -> bool:
    need_ = abs(best) * delta
    return score < best - need_ if better == "lower" else score > best + need_


def json_eq(a, b) -> bool:
    if type(a) is not type(b):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and type(a) is not bool and type(b) is not bool and a == b
    if isinstance(a, list):
        return len(a) == len(b) and all(json_eq(x, y) for x, y in zip(a, b))
    return a.keys() == b.keys() and all(json_eq(a[k], b[k]) for k in a) if isinstance(a, dict) else a == b


class Judge:
    def __init__(self, kernel, mission: dict, folder: Path, box=None):
        self.k, self.folder, self.mission = kernel, folder, mission
        self.box = box or (ContainerBox() if kernel.boot.get("box_kind") == "container" else ProcessBox())
        self.targets = {t["id"]: t for t in mission["target"]}
        self.attempts, self.verdicts, self.standing, self.sealed = {}, {}, {}, {}
        self.counts, self.seq_to_aid, self.dedup = defaultdict(int), {}, {}
        self.queue, self.locks = queue.Queue(), defaultdict(threading.Lock)

    def apply(self, ev: dict):
        kind, b = ev["kind"], ev["body"]
        if kind == "a.submit":
            self.counts[ev["by"]] += 1
            aid = f"{ev['by']}-{self.counts[ev['by']]}"
            self.seq_to_aid[ev["seq"]] = aid
            self.attempts[aid] = {**b, "id": aid, "by": ev["by"], "seq": ev["seq"], "group": ev["group"]}
            self.dedup.setdefault((ev["by"], b["target"], b["commit"]), ev)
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
        if box.get("verbs") is not None and "submit" not in box["verbs"]:
            raise Refusal("unauthorized_verb", f"seat {box['name']} may not submit", 403)
        if target not in self.targets or type(req.get("commit")) is not str or not SHA_RE.match(req["commit"]):
            raise Refusal("unknown_target" if target not in self.targets else "bad_schema", "bad target or commit")
        key = req.get("key")
        if box["name"] != "judge" and key is not None and (type(key) is not str or not ACT_KEY_RE.match(key)):
            raise Refusal("bad_schema", "invalid submit key")
        if box["name"] != "judge" and (prev := self.dedup.get((box["name"], target, req["commit"]))):
            return prev
        ev = self.k.append(box["name"], "a.submit", {"target": target, "commit": req["commit"], "line": box["line"],
                           "expect": req.get("expect"), "note": req.get("note")}, key=key, group=box["cell"])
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
                    "ok": False, "score": None, "landed": False, "state": "error", "why": f"judge error: {e}"},
                    key=f"#verdict:{a['seq']}", on=a["seq"], group=a["group"])

    def _gate_tree(self, tree_ish: str, frozen_list: list) -> tuple[dict, int]:
        raw = self.k.store.git("ls-tree", "-r", "-z", "-l", tree_ish, text=False) or b""
        items = [it for it in raw.split(b"\x00") if it]
        if len(items) > self.k.limits.max_tree_files:
            raise Refusal("too_large", "file count exceeds max_tree_files")
        total, paths, by_path, size_bytes, f_fold = 0, [], {}, 0, [f.casefold() for f in frozen_list]
        for item in items:
            meta, _, pbytes = item.partition(b"\t")
            parts = meta.decode("ascii").split()
            mode, sha, sz = parts[0], parts[2], (int(parts[3]) if parts[3].isdigit() else 0)
            path = pbytes.decode("utf-8", errors="surrogateescape")
            check_mode(mode); check_path(path)
            total += sz
            if total > self.k.limits.max_tree_bytes:
                raise Refusal("too_large", "tree exceeds max_tree_bytes")
            paths.append(path); by_path[path] = (mode, sha, sz)
            if not in_paths(path.casefold(), f_fold):
                size_bytes += sz
        check_collisions(paths)
        return by_path, size_bytes

    def _build_tree(self, entries: dict) -> str:
        idx = self.k.store.path / f"tmp-{threading.get_ident()}-{time.monotonic_ns()}.index"
        lines = "".join(f"{m} {s}\t{p}\n" for p, (m, s, _) in sorted(entries.items()))
        try:
            self.k.store.git("update-index", "--index-info", input=lines, env={"GIT_INDEX_FILE": str(idx)})
            return self.k.store.git("write-tree", env={"GIT_INDEX_FILE": str(idx)})
        finally:
            idx.unlink(missing_ok=True)

    def _frozen_ok(self, cand: dict, seed: dict, frozen_list: list) -> bool:
        ff = [f.casefold() for f in (*frozen_list, "private")]
        return {p: (m, s) for p, (m, s, _) in cand.items() if in_paths(p.casefold(), ff)} == \
               {p: (m, s) for p, (m, s, _) in seed.items() if in_paths(p.casefold(), ff)}

    def decide(self, aid: str):
        a, started = self.attempts[aid], time.monotonic()
        while aid not in self.verdicts:
            tip = self.k.store.tip(a["line"])
            body = self.verdict(a, self.targets[a["target"]], tip)
            with self.locks[a["line"]]:
                if aid in self.verdicts or body["landed"] and tip != self.k.store.tip(a["line"]):
                    continue
                body.update(seconds=round(time.monotonic() - started, 3), spent=self.k.meter.totals())
                self.k.append("judge", "judge.verdict", {
                    "attempt": aid, "submit_seq": a["seq"], "target": a["target"], "line": a["line"], **body},
                    key=f"#verdict:{a['seq']}", on=a["seq"], group=a["group"])
                if body["landed"]:
                    self.k.store.move(f"refs/heads/{a['line']}", body["tip"])

    def verdict(self, a: dict, t: dict, tip: str) -> dict:
        store, box = self.k.store, self.k.boxes[a["by"]]
        refused = lambda kind, why: {"ok": False, "score": None, "landed": False, "state": "refused",
                                     "kind": kind, "why": why, "unlanded_paths": []}
        seed_sha = store.git("rev-parse", "refs/seed")
        if a["by"] != "judge" and not store.has_push(a["by"], a["commit"]):
            return refused("not_pushed", "commit was not pushed by this seat")
        frozen_list = list(dict.fromkeys([*self.mission.get("frozen", ()), *t.get("frozen", ())]))
        try:
            cand_map, cand_bytes = self._gate_tree(f"{a['commit']}^{{tree}}", frozen_list)
            seed_map, _ = self._gate_tree(f"{seed_sha}^{{tree}}", frozen_list)
            tip_map, _ = self._gate_tree(f"{tip}^{{tree}}", frozen_list)
        except Refusal as r:
            return refused(r.kind, r.text)
        if not self._frozen_ok(cand_map, seed_map, frozen_list):
            return refused("frozen", "changes frozen files")
        if unmet := [n for n in t.get("needs", ()) if (a["line"], n) not in self.standing]:
            return refused("needs_unmet", f"needs {', '.join(unmet)}")
        stand = self.standing.get((a["line"], t["id"]))
        if stand and not t.get("better"):
            return refused("bad_schema", f"{t['id']} already passed")
        if (base := store.git("merge-base", tip, a["commit"], check=False)) is None:
            return refused("bad_path", f"no common history with {a['line']}")
        tpaths, landing = t.get("paths") or [], t.get("landing", "replace")
        if tpaths and any(not in_paths(p, tpaths) for p in (store.git("diff-tree", "-r", "--name-only", base, a["commit"]) or "").splitlines()):
            return refused("outside_paths", f"changes files outside {t['id']}'s paths")
        eval_tree, eval_bytes, can_land, unlanded = store.git("rev-parse", f"{a['commit']}^{{tree}}"), cand_bytes, True, []
        if landing == "replace" and tpaths:
            merged_map = {p: v for p, v in tip_map.items() if not in_paths(p, tpaths)}
            merged_map.update({p: v for p, v in cand_map.items() if in_paths(p, tpaths)})
            eval_tree = self._build_tree(merged_map)
            _, eval_bytes = self._gate_tree(eval_tree, frozen_list)
        elif landing == "merge" and base != tip:
            mt = store.git("merge-tree", "--write-tree", "--no-messages", tip, a["commit"], check=False)
            if mt is None:
                can_land, unlanded = False, list(tpaths)
            else:
                eval_tree = mt.splitlines()[0].split()[0]
                try:
                    m_map, eval_bytes = self._gate_tree(eval_tree, frozen_list)
                except Refusal as r:
                    return refused(r.kind, r.text)
                if not self._frozen_ok(m_map, seed_map, frozen_list):
                    return refused("frozen", "merge changes frozen files")
                if tpaths and {p: (m, s) for p, (m, s, _) in m_map.items() if not in_paths(p, tpaths)} != \
                        {p: (m, s) for p, (m, s, _) in tip_map.items() if not in_paths(p, tpaths)}:
                    return refused("outside_paths", "merge alters files outside target paths")
        try:
            if a["by"] != "judge":
                self.k.charge_check(box, a["seq"])
        except Over as e:
            return refused("no_checks_left", str(e))
        out = self.grade_with_canary(t, eval_tree, "gate", eval_bytes, f"{seed_sha}^{{tree}}")
        if out.get("unscored"):
            return {"ok": False, "score": None, "landed": False, "tip": None, "state": "unscored", "why": out["unscored"], "unlanded_paths": []}
        score, better = out["score"], t.get("better")
        landed = can_land and out["ok"] and (not better or score is not None and (
            stand is None or stand["score"] is None or beats(score, stand["score"], better, t.get("delta", 0))))
        new = (a["commit"] if base == tip and eval_tree == store.git("rev-parse", f"{a['commit']}^{{tree}}")
               else store.commit(eval_tree, [tip, a["commit"]], f"{a['id']} landed")) if landed else None
        why = None if landed else (out.get("why") or ("conflict" if not can_land else "did not beat standing"))
        return {"ok": out["ok"], "score": score, "landed": landed, "tip": new, "why": why,
                "state": "passed" if landed else "scored", "unlanded_paths": unlanded}

    def _cases(self, t: dict, tier: str) -> list[dict]:
        p = self.folder / "private" / f"{t['id']}.{tier}.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []

    def _extract(self, tree: str) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="check-")); os.chmod(folder, 0o755)
        ar = subprocess.Popen(["git", "--git-dir", str(self.k.store.path), "archive", tree], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(folder)], stdin=ar.stdout, check=True)
        if ar.wait() != 0:
            shutil.rmtree(folder, ignore_errors=True)
            raise RuntimeError("git archive failed")
        for root, dirs, files in os.walk(folder):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o755)
            for f in files:
                fp = os.path.join(root, f); os.chmod(fp, 0o755 if os.stat(fp).st_mode & 0o111 else 0o644)
        return folder

    def run_cases(self, t: dict, tree: str, cases: list[dict], size_bytes: int) -> dict:
        mode, metric, max_b = t.get("runner", "python-call"), t.get("metric", "pass"), self.k.limits.max_answer_bytes
        folder = self._extract(tree)
        try:
            ro_mounts = [(str(RUNNER), "/judge/runner.py")]
            tests_host = self.folder / "private" / t["id"]
            tests_dir = "/judge/tests" if self.box.kind == "container" else str(tests_host)
            if mode == "command" and tests_host.exists():
                ro_mounts.append((str(tests_host), "/judge/tests"))
            spec = {"cwd": str(folder), "net": "none", "ro_mounts": ro_mounts,
                    "cmd": ["python3", "-I", "/judge/runner.py", mode, str(max_b)]} if self.box.kind == "container" else \
                   {"cwd": str(folder), "net": "none", "cmd": [sys.executable, "-I", str(RUNNER), mode, str(max_b)]}
            def io_handler(stdin, stdout):
                if mode == "command":
                    py = "python3" if self.box.kind == "container" else sys.executable
                    cmd = [s.format(tests_dir=tests_dir, python=py) for s in (t.get("cmd") or [py, "-I", f"{tests_dir}/run_tests.py"])]
                    stdin.write((json.dumps({"cmd": cmd, "tests_dir": tests_dir}) + "\n").encode()); stdin.flush(); stdin.close()
                    raw = stdout.readline(max_b + 1)
                    if not raw or not raw.endswith(b"\n") or len(raw) > max_b or stdout.read(1):
                        return None
                    ans = json.loads(raw.decode("utf-8"))
                    want_ids = [c["id"] for c in cases]
                    got = ans.get("cases") if isinstance(ans, dict) and isinstance(ans.get("cases"), dict) else {}
                    passed = sum(got.get(wid) is True for wid in want_ids)
                    return (passed, ans.get("code") == 0 and bool(want_ids) and passed == len(want_ids))
                passed = 0
                for c in cases:
                    req = {"call": c["call"], "args": c.get("args", [])} if mode == "python-call" else {"argv": c["argv"], "stdin": c.get("stdin", "")}
                    stdin.write((json.dumps(req, separators=(",", ":")) + "\n").encode()); stdin.flush()
                    raw = stdout.readline(max_b + 1)
                    if not raw or not raw.endswith(b"\n") or len(raw) > max_b:
                        return None
                    ans = json.loads(raw.decode("utf-8"))
                    if not isinstance(ans, dict) or "error" in ans:
                        return (passed, False)
                    ok = ("answer" in ans and json_eq(ans["answer"], c["want"])) if mode == "python-call" else \
                         (ans.get("code") == c.get("want_code", 0) and ans.get("stdout") == c.get("want_stdout", ""))
                    if ok:
                        passed += 1
                    elif metric != "fraction":
                        return (passed, False)
                stdin.close()
                return None if stdout.read(1) else (passed, passed == len(cases))
            code, res = self.box.run(spec, io_handler, timeout=float(t.get("seconds", 30)), max_bytes=max_b)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        if code != 0 or res is None:
            return {"ok": False, "score": None, "why": "candidate failed or timed out"}
        passed, all_ok = res
        if metric == "bytes":
            return {"ok": all_ok, "score": float(size_bytes) if all_ok else None, "why": None if all_ok else "case failed"}
        if metric == "fraction":
            return {"ok": passed > 0, "score": round(passed / max(1, len(cases)), 6), "why": None}
        return {"ok": all_ok, "score": 1.0 if all_ok else 0.0, "why": None if all_ok else "case failed"}

    def grade_with_canary(self, t: dict, tree: str, tier: str, size_bytes: int, seed_tree: str) -> dict:
        cases = self._cases(t, tier)
        for attempt in range(2):
            try:
                return self.run_cases(t, tree, cases, size_bytes)
            except BoxStartError:
                if attempt == 1:
                    try:
                        self.run_cases(t, seed_tree, cases[:1], size_bytes)
                        return {"ok": False, "score": None, "why": "candidate box start failed"}
                    except BoxStartError:
                        return {"unscored": "box_failed"}

    def seal(self, k: int):
        seed_tree = self.k.store.git("rev-parse", "refs/seed^{tree}")
        for (line, target), stand in list(self.standing.items()):
            t = self.targets[target]
            if not (self.folder / "private" / f"{target}.holdout.jsonl").exists() or not stand.get("attempt") or (line, target) in self.sealed:
                continue
            tree = self.k.store.git("rev-parse", f"{stand['tip']}^{{tree}}")
            _, sz = self._gate_tree(tree, [*self.mission.get("frozen", ()), *t.get("frozen", ())])
            grades = [self.grade_with_canary(t, tree, "holdout", sz, seed_tree) for _ in range(k)]
            self.k.append("judge", "judge.sealed", {
                "line": line, "target": target, "attempt": stand["attempt"], "gate": stand["score"],
                "ok": [bool(g.get("ok")) for g in grades], "scores": [g.get("score") for g in grades]},
                key=f"#sealed:{line}:{target}", group=None)

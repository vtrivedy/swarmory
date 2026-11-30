"""Judge ServiceExtension: target grading, landing on beat via git_repo, lockstep before_tick, sealed holdout k=3."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import contextlib
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RunView
from swarmory.extensions.git_repo import build_tree, commit_tree, run_git, validate_tree_entries
from swarmory.extensions.view import scope_group
from swarmory.paths import in_paths

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
RUNNER_PATH = Path(__file__).resolve().parents[1] / "runner.py"


def _beats(score: float, best: float, better: str, delta: float = 0.0) -> bool:
    return score < best - abs(best) * delta if better == "lower" else score > best + abs(best) * delta


class _GroupJudgeState:
    def __init__(self) -> None:
        self.counter: int = 0
        self.attempts: dict[str, dict[str, Any]] = {}
        self.seq_to_aid: dict[int, str] = {}
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.standing: dict[tuple[str, str], dict[str, Any]] = {}
        self.sealed: dict[tuple[str, str], dict[str, Any]] = {}


class JudgeExtension(BaseExtension):
    """Opt-in benchmark judge: grades target submissions, lands beats via git_repo, lockstep barrier, sealed holdout k=3."""

    name = "judge"
    needs: tuple[str, ...] = ("git_repo",)
    group_scoped = True

    def __init__(
        self,
        mission: dict[str, Any] | None = None,
        mission_dir: str | Path | None = None,
        holdout_k: int = 3,
        lockstep: bool = False,
        sandbox_kind: str = "process",
        max_answer_bytes: int = 65536,
        max_tree_files: int = 4096,
        max_tree_bytes: int = 64 * 1024 * 1024,
        grader_fn: Callable[[dict[str, Any], Path, str, str, int, str], dict[str, Any]] | None = None,
        sandbox: Any = None,
    ) -> None:
        self.mission = dict(mission) if mission else {}
        self.mission_dir = Path(mission_dir) if mission_dir else None
        self.holdout_k = max(0, int(holdout_k))
        self.lockstep = bool(lockstep)
        self.sandbox_kind = str(sandbox_kind)
        self.max_answer_bytes = int(max_answer_bytes)
        self.max_tree_files = int(max_tree_files)
        self.max_tree_bytes = int(max_tree_bytes)
        self.grader_fn = grader_fn
        self._sandbox = sandbox
        self._modal_app: str | None = None
        self.targets: dict[str, dict[str, Any]] = {t["id"]: dict(t) for t in (self.mission.get("target") or ())}

        self._groups: dict[str, _GroupJudgeState] = {}
        self._group_branches: dict[str, str] = {}
        self._seed_cache: tuple[str, dict[str, tuple[str, str, int]]] | None = None
        self._line_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._buf_lock = threading.Lock()
        self._buffered: dict[tuple[str, str, int], tuple[dict[str, Any], dict[str, Any]]] = {}
        self._sync_rt: Any = None
        self._git_ext: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[tuple[str, str]] | None = None
        self._worker_task: asyncio.Task[Any] | None = None
        self._pending_aids: list[tuple[str, str]] = []
        self.actions = {
            "judge.submit": {
                "target": ("opt", ("str", 64)), "commit": ("str", 40),
                "expect": ("opt", ("float", -1e18, 1e18)), "note": ("opt", ("str", 1024)),
            }
        }

    def _grp(self, group: str | None) -> _GroupJudgeState:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupJudgeState()
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupJudgeState:
        return self._grp(group)

    def _frozen(self, target_cfg: dict[str, Any]) -> list[str]:
        return list(dict.fromkeys([*self.mission.get("frozen", ()), *target_cfg.get("frozen", ())]))

    def _tree_sig(self, tmap: dict[str, tuple[str, str, int]], pred: Callable[[str], bool]) -> dict[str, tuple[str, str]]:
        return {p: (m, s) for p, (m, s, _) in tmap.items() if pred(p)}

    def _frozen_ok(self, cand: dict[str, tuple[str, str, int]], seed: dict[str, tuple[str, str, int]], frozen: list[str]) -> bool:
        ff = [f.casefold() for f in (*frozen, "private")]
        return self._tree_sig(cand, lambda p: in_paths(p.casefold(), ff)) == self._tree_sig(seed, lambda p: in_paths(p.casefold(), ff))

    def _seed_tree(self, store_path: Path, frozen: list[str]) -> tuple[str, dict[str, tuple[str, str, int]]]:
        if self._seed_cache is None:
            sha = str(run_git(store_path, "rev-parse", "refs/seed"))
            self._seed_cache = (sha, validate_tree_entries(store_path, f"{sha}^{{tree}}", self.max_tree_files, self.max_tree_bytes, frozen)[0])
        return self._seed_cache

    def _refused_body(self, kind: str, why: str, state: str = "refused") -> dict[str, Any]:
        return {"ok": False, "score": None, "landed": False, "tip": None, "state": state, "why": why, "unlanded_paths": [], **({"kind": kind} if kind else {})}

    def _get_sandbox(self) -> Any:
        if self._sandbox is None:
            from swarmory.sandboxes import make_sandbox

            kw: dict[str, Any] = {}
            if self.sandbox_kind == "modal" and (app_nm := self._modal_app or os.environ.get("SWARMORY_MODAL_APP")):
                kw["app_name"] = app_nm
            self._sandbox = make_sandbox(self.sandbox_kind, **kw)
        return self._sandbox

    def _grade_tree(self, target_cfg: dict[str, Any], store_path: Path, tree_sha: str, tier: str, size_bytes: int, seed_tree: str) -> dict[str, Any]:
        if self.grader_fn is not None:
            return self.grader_fn(target_cfg, store_path, tree_sha, tier, size_bytes, seed_tree)
        from swarmory.sandboxes.local import grade_tree

        mdir = self.mission_dir or (self._sync_rt.folder if self._sync_rt else Path("."))
        return grade_tree(
            self._get_sandbox(), store_path, tree_sha, RUNNER_PATH, target_cfg,
            mdir / "private" / f"{target_cfg['id']}.{tier}.jsonl",
            size_bytes, self.max_answer_bytes, mdir / "private" / target_cfg["id"], seed_tree,
        )

    def _evaluate_attempt(self, attempt: dict[str, Any], tip: str) -> dict[str, Any]:
        assert self._git_ext is not None
        store_path, st = self._git_ext.store_path, self._grp(attempt["group"])
        tcfg = self.targets[attempt["target"]]
        frozen = self._frozen(tcfg)

        if not self._git_ext.has_push(attempt["by"], attempt["commit"], group=attempt["group"]):
            return self._refused_body("not_pushed", "commit was not pushed by this seat")
        try:
            seed_sha, seed_map = self._seed_tree(store_path, frozen)
            cand_tree = str(run_git(store_path, "rev-parse", f"{attempt['commit']}^{{tree}}"))
            cand_map, cand_bytes = validate_tree_entries(store_path, cand_tree, self.max_tree_files, self.max_tree_bytes, frozen)
            tip_map, _ = validate_tree_entries(store_path, f"{tip}^{{tree}}", self.max_tree_files, self.max_tree_bytes, frozen)
        except Refusal as ref:
            return self._refused_body(ref.kind, ref.text)

        if not self._frozen_ok(cand_map, seed_map, frozen):
            return self._refused_body("frozen", "changes frozen files")
        if unmet := [n for n in tcfg.get("needs", ()) if (attempt["line"], n) not in st.standing]:
            return self._refused_body("needs_unmet", f"needs {', '.join(unmet)}")
        stand = st.standing.get((attempt["line"], tcfg["id"]))
        if stand and not tcfg.get("better"):
            return self._refused_body("bad_schema", f"{tcfg['id']} already passed")
        if (base := run_git(store_path, "merge-base", tip, attempt["commit"], check=False)) is None:
            return self._refused_body("bad_path", f"no common history with {attempt['line']}")

        tpaths, landing = list(tcfg.get("paths") or ()), tcfg.get("landing", "replace")
        if tpaths:
            changed = (run_git(store_path, "diff-tree", "-r", "--name-only", base, attempt["commit"]) or "").splitlines()
            if any(not in_paths(p, tpaths) for p in changed):
                return self._refused_body("outside_paths", f"changes files outside {tcfg['id']}'s paths")

        etree, ebytes, can_land, unlanded = cand_tree, cand_bytes, True, []
        if landing == "replace" and tpaths:
            etree = build_tree(store_path, {**{p: v for p, v in tip_map.items() if not in_paths(p, tpaths)}, **{p: v for p, v in cand_map.items() if in_paths(p, tpaths)}})
            _, ebytes = validate_tree_entries(store_path, etree, self.max_tree_files, self.max_tree_bytes, frozen)
        elif landing == "merge" and base != tip:
            mt = run_git(store_path, "merge-tree", "--write-tree", "--no-messages", tip, attempt["commit"], check=False)
            if mt is None:
                can_land, unlanded = False, list(tpaths)
            else:
                etree = mt.splitlines()[0].split()[0]
                try:
                    mmap, ebytes = validate_tree_entries(store_path, etree, self.max_tree_files, self.max_tree_bytes, frozen)
                except Refusal as ref:
                    return self._refused_body(ref.kind, ref.text)
                if not self._frozen_ok(mmap, seed_map, frozen):
                    return self._refused_body("frozen", "merge changes frozen files")
                if tpaths and self._tree_sig(mmap, lambda p: not in_paths(p, tpaths)) != self._tree_sig(tip_map, lambda p: not in_paths(p, tpaths)):
                    return self._refused_body("outside_paths", "merge alters files outside target paths")

        out = self._grade_tree(tcfg, store_path, etree, "gate", ebytes, f"{seed_sha}^{{tree}}")
        if out.get("unscored"):
            return self._refused_body("", str(out["unscored"]), state="unscored")

        score, better, ok = out.get("score"), tcfg.get("better"), bool(out.get("ok"))
        landed = bool(can_land and ok and (not better or (score is not None and (stand is None or stand.get("score") is None or _beats(float(score), float(stand["score"]), better, float(tcfg.get("delta", 0.0)))))))
        new_tip = (attempt["commit"] if (base == tip and etree == cand_tree) else commit_tree(store_path, etree, [tip, attempt["commit"]], f"{attempt['id']} landed", author="judge")) if landed else None
        why = None if landed else (out.get("why") or ("conflict" if not can_land else "did not beat standing"))
        return {"ok": ok, "score": score, "landed": landed, "tip": new_tip, "why": why, "state": "passed" if landed else "scored", "unlanded_paths": unlanded}

    def _record_score(self, attempt: dict[str, Any], body: dict[str, Any]) -> None:
        assert self._sync_rt is not None and self._git_ext is not None
        graded_tip, line = body.pop("_tip", None), attempt["line"]
        if body.get("landed") and graded_tip is not None and graded_tip != self._git_ext.branch_tip(line):
            if cur_tip := self._git_ext.branch_tip(line):
                body = self._evaluate_attempt(attempt, cur_tip)
        if body.get("landed") and body.get("tip"):
            self._git_ext.advance_branch(line, body["tip"], old_sha=self._git_ext.branch_tip(line), group=attempt["group"])
        self._sync_rt.append(
            "judge", "judge.score",
            {"attempt": attempt["id"], "target": attempt["target"], "line": line, "by": attempt["by"], "commit": attempt["commit"], **body},
            key=f"#score:{attempt['group']}:{attempt['seq']}", on=attempt["seq"], group=attempt["group"],
        )

    def _decide_attempt_sync(self, grp_key: str, aid: str) -> None:
        assert self._sync_rt is not None and self._git_ext is not None
        st = self._groups.get(grp_key)
        if st is None or aid not in st.attempts or aid in st.verdicts:
            return
        attempt, started = st.attempts[aid], time.monotonic()
        line = attempt["line"]
        while aid not in st.verdicts:
            tip = self._git_ext.branch_tip(line)
            if tip is None:
                self._emit_score(attempt, self._refused_body("bad_path", f"unknown branch {line!r}"))
                return
            body = self._evaluate_attempt(attempt, tip)
            with self._line_locks[line]:
                if aid in st.verdicts:
                    return
                if body.get("landed") and tip != self._git_ext.branch_tip(line):
                    continue
                body["seconds"], body["_tip"] = round(time.monotonic() - started, 3), tip
                self._emit_score(attempt, body)
                return

    def _emit_score(self, attempt: dict[str, Any], body: dict[str, Any]) -> None:
        assert self._sync_rt is not None
        if self.lockstep or getattr(self._sync_rt, "tick_driver", "") == "lockstep":
            with self._buf_lock:
                self._buffered[(attempt["group"] or "_global", attempt["by"], attempt["n"])] = (attempt, body)
        else:
            self._record_score(attempt, body)

    def before_tick(self, rt: Any) -> bool:
        if not self.lockstep and getattr(rt, "tick_driver", "") != "lockstep":
            return True
        with self._buf_lock:
            buf_aids = {a["id"] for a, _ in self._buffered.values()}
            if any(aid not in st.verdicts and aid not in buf_aids for st in self._groups.values() for aid in st.attempts):
                return False
            items = [self._buffered.pop(k) for k in sorted(self._buffered)]
        for attempt, body in items:
            if attempt["id"] not in self._grp(attempt["group"]).verdicts:
                self._record_score(attempt, body)
        return True

    def seal_holdout_sync(self, k: int | None = None) -> list[Event]:
        assert self._sync_rt is not None and self._git_ext is not None
        repeats = self.holdout_k if k is None else int(k)
        seed_sha = self._git_ext.seed_sha()
        if repeats <= 0 or not seed_sha:
            return []
        store_path, mdir, emitted = self._git_ext.store_path, (self.mission_dir or self._sync_rt.folder), []
        for grp_key, st in list(self._groups.items()):
            grp = None if grp_key == "_global" else grp_key
            for (line, tid), stand in list(st.standing.items()):
                tcfg = self.targets.get(tid)
                if (line, tid) in st.sealed or not stand.get("tip") or tcfg is None:
                    continue
                if self.grader_fn is None and not (mdir / "private" / f"{tid}.holdout.jsonl").exists():
                    continue
                tree = str(run_git(store_path, "rev-parse", f"{stand['tip']}^{{tree}}"))
                _, sz = validate_tree_entries(store_path, tree, self.max_tree_files, self.max_tree_bytes, self._frozen(tcfg))
                grades = [self._grade_tree(tcfg, store_path, tree, "holdout", sz, f"{seed_sha}^{{tree}}") for _ in range(repeats)]
                scores = [g.get("score") for g in grades]
                numeric = [float(s) for s in scores if isinstance(s, (int, float)) and math.isfinite(s)]
                gate = stand.get("score")
                gap = round((sum(numeric) / len(numeric)) - float(gate), 6) if (numeric and isinstance(gate, (int, float))) else None
                emitted.append(self._sync_rt.append(
                    "judge", "judge.sealed",
                    {"line": line, "target": tid, "attempt": stand["attempt"], "gate": gate, "k": repeats, "ok": [bool(g.get("ok")) for g in grades], "scores": scores, "gap": gap},
                    key=f"#sealed:{grp_key}:{line}:{tid}", group=grp,
                ))
        return emitted

    def _resolve_line(self, group: str | None) -> str:
        if self._git_ext is not None:
            return self._git_ext.group_branch(group)
        if group and group in self._group_branches:
            return self._group_branches[group]
        return "main" if group in (None, "all") else group

    def on_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._grp(ev.group), ev.body
        if kind == "a.judge.submit":
            tid = body.get("target") or next(iter(self.targets), "default")
            line = self._resolve_line(ev.group)
            st.counter += 1
            aid = f"a{st.counter}"
            st.seq_to_aid[ev.seq] = aid
            st.attempts[aid] = {"id": aid, "n": st.counter, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "group": ev.group, "line": line, "target": tid, "commit": body["commit"], "expect": body.get("expect"), "note": body.get("note")}
            item = (ev.group or "_global", aid)
            if self._queue is not None and self._loop is not None and not self._loop.is_closed():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                self._queue.put_nowait(item) if running is self._loop else self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
            else:
                self._pending_aids.append(item)
        elif kind == "judge.score":
            aid = body.get("attempt", "")
            if ev.group and body.get("line"):
                self._group_branches[ev.group] = body["line"]
            st.verdicts[aid] = dict(body)
            if body.get("landed"):
                st.standing[(body["line"], body["target"])] = {"attempt": aid, "tip": body.get("tip"), "score": body.get("score"), "by": body.get("by"), "tick": ev.tick}
        elif kind == "judge.sealed":
            st.sealed[(body["line"], body["target"])] = dict(body)

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.judge.submit":
            return None
        commit = act.body["commit"]
        if not SHA_RE.match(commit):
            return Refusal("bad_schema", "commit must be a 40-char lowercase hex SHA")
        tid = act.body.get("target") or next(iter(self.targets), None)
        if not tid or tid not in self.targets:
            return Refusal("unknown_target", f"unknown target {tid!r}", 404)
        git_ext = view.ext("git_repo") or self._git_ext
        if git_ext is not None and not git_ext.has_push(act.by, commit, group=act.group):
            return Refusal("not_pushed", f"commit {commit[:12]} was not pushed by seat {act.by!r}")
        line = git_ext.group_branch(act.group) if git_ext is not None else (act.group or "main")
        if unmet := [n for n in self.targets[tid].get("needs", ()) if (line, n) not in self._grp(act.group).standing]:
            return Refusal("needs_unmet", f"target {tid!r} needs {', '.join(unmet)}", 409)
        return None

    async def on_start(self, rt: Any) -> None:
        self._sync_rt = getattr(rt, "rt", None) or getattr(rt, "runtime", rt)
        config = getattr(rt, "config", self._sync_rt.config) or {}
        if not self.mission and config.get("mission"):
            self.mission = dict(config["mission"])
            self.targets = {t["id"]: dict(t) for t in (self.mission.get("target") or ())}
        if self.mission_dir is None and config.get("mission_dir"):
            self.mission_dir = Path(config["mission_dir"])
        if config.get("sandbox_kind") and self.sandbox_kind == "process":
            self.sandbox_kind = str(config["sandbox_kind"])
        self._modal_app = config.get("modal_app") or os.environ.get("SWARMORY_MODAL_APP") or self._modal_app
        self._git_ext = self._sync_rt.exts.by_name.get("git_repo")
        if self._git_ext is not None:
            for st in self._groups.values():
                for aid, att in st.attempts.items():
                    if aid not in st.verdicts:
                        att["line"] = self._git_ext.group_branch(att["group"])
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        for grp_key, aid in self._pending_aids:
            st = self._groups.get(grp_key)
            if st is not None and aid in st.attempts and aid not in st.verdicts:
                self._queue.put_nowait((grp_key, aid))
        self._pending_aids.clear()
        self._worker_task = asyncio.create_task(self._grade_worker())

    async def _grade_worker(self) -> None:
        assert self._queue is not None
        while True:
            grp_key, aid = await self._queue.get()
            try:
                await asyncio.to_thread(self._decide_attempt_sync, grp_key, aid)
            except Exception as exc:
                st = self._groups.get(grp_key)
                if st and aid in st.attempts and aid not in st.verdicts:
                    self._emit_score(st.attempts[aid], self._refused_body("", f"judge error: {exc}", state="error"))
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        if self._queue is not None:
            await self._queue.join()

    async def on_stop(self, rt: Any, why: str) -> None:
        if self._queue is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._queue.join(), timeout=30.0)
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        if self._sync_rt is not None and self._git_ext is not None and self.holdout_k > 0:
            await asyncio.to_thread(self.seal_holdout_sync, self.holdout_k)

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]
        if target_group is not None:
            return self._snapshot_group(target_group, compact)
        return {"targets": sorted(self.targets), "groups": {g: self._snapshot_group(g, compact) for g in sorted(set(self._groups) | set(view.groups)) if g != "_global"}}

    def _snapshot_group(self, grp: str, compact: bool) -> dict[str, Any]:
        st = self._grp(grp)
        out: dict[str, Any] = {
            "group": grp, "targets": sorted(self.targets), "attempt_count": len(st.attempts),
            "standing": {f"{l}:{t}": v for (l, t), v in sorted(st.standing.items())},
            "sealed": {f"{l}:{t}": v for (l, t), v in sorted(st.sealed.items())},
        }
        if not compact:
            out["attempts"] = list(st.attempts.values())
            out["verdicts"] = dict(st.verdicts)
        return out

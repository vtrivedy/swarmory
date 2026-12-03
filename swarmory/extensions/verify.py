"""Verify ServiceExtension: deterministic Harbor task verification with private benchmark and live optimization modes."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import contextlib
import inspect
from pathlib import Path
import threading
import time
from typing import Any, Callable

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RouteDirective, RunView
from swarmory.extensions.git import commit_error_refusal, commit_tree, run_git, validate_tree_entries
from swarmory.extensions.view import TeamScopedExtension, schedule_on_loop, unwrap_runtime
from swarmory.paths import in_paths
from swarmory.verifier import VerifyResult, is_harbor_task, read_swarmory_metadata, verify_cmd_commit, verify_commit


def beats(score: float, best: float, better: str, min_improvement: float = 0.0) -> bool:
    """Return True when `score` beats `best` under `better` ('higher' or 'lower') by at least `min_improvement`."""
    return score < best - abs(best) * min_improvement if better == "lower" else score > best + abs(best) * min_improvement


class _TeamVerifyState:
    def __init__(self) -> None:
        self.counter: int = 0
        self.attempts: dict[str, dict[str, Any]] = {}
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.best: dict[str, dict[str, Any]] = {}
        self.verified_shas: dict[tuple[str, str], dict[str, Any]] = {}


class VerifyExtension(TeamScopedExtension[_TeamVerifyState]):
    """Harbor verifier extension supporting private end-of-run scoring and live optimization submissions."""

    name = "verify"
    needs: tuple[str, ...] = ("git",)

    def __init__(
        self,
        task_dir: str | Path | None = None,
        verify_cmd: list[str] | tuple[str, ...] | None = None,
        live_feedback: bool = False,
        metric: str = "reward",
        better: str = "higher",
        min_improvement: float = 0.0,
        frozen: list[str] | tuple[str, ...] = (),
        verifier_env: str | None = None,
        timeout: float | None = None,
        lockstep: bool = False,
        max_tree_files: int = 4096,
        max_tree_bytes: int = 64 * 1024 * 1024,
        verify_fn: Callable[[Path, str], Any] | None = None,
        task_name: str | None = None,
    ) -> None:
        super().__init__(_TeamVerifyState)
        if better not in ("higher", "lower"):
            raise ValueError(f"better must be 'higher' or 'lower', got {better!r}")
        self.task_dir = Path(task_dir).resolve() if task_dir else None
        self.verify_cmd = list(verify_cmd) if verify_cmd else None
        self.live_feedback = bool(live_feedback)
        self.metric = str(metric or "reward")
        self.better = str(better)
        self.min_improvement = float(min_improvement)
        self.frozen = list(frozen or ())
        self.verifier_env = str(verifier_env) if verifier_env else None
        self.timeout = float(timeout) if timeout is not None else None
        self.lockstep = bool(lockstep)
        self.max_tree_files = int(max_tree_files)
        self.max_tree_bytes = int(max_tree_bytes)
        self.verify_fn = verify_fn
        self.task_name = str(task_name) if task_name else None

        self._team_branches: dict[str, str] = {}
        self._seed_cache: tuple[str, dict[str, tuple[str, str, int]]] | None = None
        self._branch_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._buf_lock = threading.Lock()
        self._buffered: dict[tuple[str, str, int], tuple[dict[str, Any], dict[str, Any]]] = {}
        self._sync_rt: Any = None
        self._git_ext: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[tuple[str, str]] | None = None
        self._worker_task: asyncio.Task[Any] | None = None
        self._pending_aids: list[tuple[str, str]] = []
        self._sandbox_kind: str = "local"
        self._sha_results: dict[str, VerifyResult] = {}
        self.actions: dict[str, dict[str, Any]] = (
            {"verify.submit": {"commit": ("opt", ("str", 40)), "note": ("opt", ("str", 1024))}}
            if self.live_feedback
            else {}
        )

    @property
    def has_verifier(self) -> bool:
        if self.verify_fn is not None or self.verify_cmd:
            return True
        return bool(self.task_dir and is_harbor_task(self.task_dir) and (self.task_dir / "tests" / "test.sh").is_file())

    def _target_name(self) -> str:
        if self.task_name:
            return self.task_name
        if self.task_dir is not None:
            meta = read_swarmory_metadata(self.task_dir)
            if meta.get("task_name"):
                self.task_name = str(meta["task_name"])
                return self.task_name
            return self.task_dir.name
        return self.metric or "default"

    def _effective_verifier_env(self) -> str:
        if self.verifier_env:
            return self.verifier_env
        return "docker" if self._sandbox_kind == "local" else self._sandbox_kind

    def _resolve_branch(self, team: str | None) -> str:
        if self._git_ext is not None:
            return self._git_ext.team_branch(team)
        if team and team in self._team_branches:
            return self._team_branches[team]
        return "main" if team in (None, "default") else team

    def _seed_tree(self, store_path: Path) -> tuple[str, dict[str, tuple[str, str, int]]]:
        if self._seed_cache is None:
            sha = str(run_git(store_path, "rev-parse", "refs/seed"))
            self._seed_cache = (
                sha,
                validate_tree_entries(store_path, f"{sha}^{{tree}}", self.max_tree_files, self.max_tree_bytes, self.frozen)[0],
            )
        return self._seed_cache

    def _frozen_ok(self, cand: dict[str, tuple[str, str, int]], seed: dict[str, tuple[str, str, int]]) -> bool:
        if not self.frozen:
            return True
        ff = [f.casefold() for f in self.frozen]
        c_sig = {p: (m, s) for p, (m, s, _) in cand.items() if in_paths(p.casefold(), ff)}
        s_sig = {p: (m, s) for p, (m, s, _) in seed.items() if in_paths(p.casefold(), ff)}
        return c_sig == s_sig

    async def _run_verify(self, store_path: Path, commit_sha: str) -> VerifyResult:
        if cached := self._sha_results.get(commit_sha):
            return cached
        if self.verify_fn is not None:
            res = self.verify_fn(store_path, commit_sha)
            if inspect.isawaitable(res):
                res = await res
        elif self.task_dir is not None and (self.task_dir / "tests" / "test.sh").is_file():
            res = await verify_commit(
                self.task_dir,
                store_path,
                commit_sha,
                env_kind=self._effective_verifier_env(),
                metric=self.metric,
                timeout=self.timeout,
            )
        elif self.verify_cmd:
            tree_sha = str(run_git(store_path, "rev-parse", f"{commit_sha}^{{tree}}"))
            res = await verify_cmd_commit(store_path, tree_sha, self.verify_cmd, timeout=self.timeout or 60.0)
        else:
            return VerifyResult(ok=False, reward=None, rewards={}, error="no verifier configured")
        if res.error is None:
            self._sha_results[commit_sha] = res
        return res

    def _passes_for_landing(self, res: VerifyResult) -> bool:
        if res.error is not None or res.reward is None:
            return False
        if self.metric != "reward" and "reward" in res.rewards:
            return bool(res.ok)
        return bool(res.ok or (self.better == "higher" and res.reward > 0.0))

    async def _check_frozen(self, store_path: Path, commit_sha: str) -> str | None:
        if not self.frozen:
            return None
        try:
            _, seed_map = await asyncio.to_thread(self._seed_tree, store_path)
            cand_tree = str(run_git(store_path, "rev-parse", f"{commit_sha}^{{tree}}"))
            cand_map, _ = await asyncio.to_thread(
                validate_tree_entries, store_path, cand_tree, self.max_tree_files, self.max_tree_bytes, self.frozen
            )
        except Refusal as ref:
            return ref.text
        if not self._frozen_ok(cand_map, seed_map):
            return "changes frozen files"
        return None

    async def verify_commit_now(
        self,
        commit_sha: str,
        *,
        team: str | None = None,
        branch: str | None = None,
        by: str = "verify",
        attempt_id: str | None = None,
        land_on_beat: bool = False,
        private: bool | None = None,
        final: bool = False,
        on_seq: int | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        """Verify `commit_sha`, optionally land on beat, and emit `verify.score` (numeric only)."""
        assert self._sync_rt is not None and self._git_ext is not None
        store_path = self._git_ext.store_path
        st = self._team(team)
        eff_branch = branch or self._resolve_branch(team)
        is_private = (not self.live_feedback) if private is None else bool(private)

        if frozen_err := await self._check_frozen(store_path, commit_sha):
            body = self._score_body(
                attempt_id=attempt_id, branch=eff_branch, by=by, commit=commit_sha,
                ok=False, score=None, rewards={}, landed=False, tip=None,
                state="refused", reason=frozen_err, seconds=0.0, private=is_private, final=final,
            )
            return self._emit_event(body, team=team, on_seq=on_seq, key=key)

        res = await self._run_verify(store_path, commit_sha)
        landed = False
        new_tip: str | None = None
        state = "error" if res.error is not None else "scored"
        reason: str | None = res.error

        if res.error is None:
            passed = self._passes_for_landing(res)
            if land_on_beat:
                with self._branch_locks[eff_branch]:
                    best = st.best.get(eff_branch)
                    is_beat = passed and (
                        best is None
                        or best.get("score") is None
                        or beats(float(res.reward), float(best["score"]), self.better, self.min_improvement)
                    )
                    if is_beat:
                        cur_tip = self._git_ext.branch_tip(eff_branch)
                        if cur_tip == commit_sha:
                            new_tip, landed = cur_tip, True
                        elif cur_tip is not None:
                            base = run_git(store_path, "merge-base", cur_tip, commit_sha, check=False)
                            if base == cur_tip:
                                new_tip = commit_sha
                            else:
                                ctree = str(run_git(store_path, "rev-parse", f"{commit_sha}^{{tree}}"))
                                new_tip = commit_tree(store_path, ctree, [cur_tip, commit_sha], f"verify {attempt_id or commit_sha[:8]} landed", author="verify")
                            self._git_ext.advance_branch(eff_branch, new_tip, old_sha=cur_tip, team=team)
                            landed = True
                        state = "passed" if landed else "scored"
                    else:
                        reason = "did not pass verification" if not passed else "did not beat best score"
            else:
                state = "passed" if res.ok else "failed"
                new_tip = commit_sha if final else None

        body = self._score_body(
            attempt_id=attempt_id, branch=eff_branch, by=by, commit=commit_sha,
            ok=res.ok, score=res.reward, rewards=dict(res.rewards), landed=landed, tip=new_tip,
            state=state, reason=reason, seconds=res.seconds, private=is_private, final=final,
        )
        return self._emit_event(body, team=team, on_seq=on_seq, key=key)

    def _score_body(
        self,
        *,
        attempt_id: str | None,
        branch: str,
        by: str,
        commit: str,
        ok: bool,
        score: float | None,
        rewards: dict[str, float],
        landed: bool,
        tip: str | None,
        state: str,
        reason: str | None,
        seconds: float,
        private: bool,
        final: bool,
    ) -> dict[str, Any]:
        # Never emit test.sh or verifier stdout into verify.score.
        return {
            "attempt": attempt_id,
            "target": self._target_name(),
            "branch": branch,
            "by": by,
            "commit": commit,
            "ok": bool(ok),
            "score": score,
            "rewards": rewards,
            "metric": self.metric,
            "better": self.better,
            "landed": bool(landed),
            "tip": tip,
            "state": state,
            "reason": reason,
            "seconds": round(float(seconds), 3),
            "private": bool(private),
            "final": bool(final),
        }

    def _emit_event(self, body: dict[str, Any], *, team: str | None, on_seq: int | None, key: str | None) -> dict[str, Any]:
        assert self._sync_rt is not None
        ekey = key or f"#verify:{team or '_global'}:{body.get('attempt') or body['commit'][:12]}:{time.monotonic_ns()}"
        self._sync_rt.append("verify", "verify.score", body, key=ekey, on=on_seq, team=team)
        return body

    async def _grade_submission(self, team_key: str, aid: str) -> None:
        st = self._teams.get(team_key)
        if st is None or aid not in st.attempts or aid in st.verdicts:
            return
        att = st.attempts[aid]
        if self.lockstep or getattr(self._sync_rt, "tick_driver", "") == "lockstep":
            # Evaluate off-lock and buffer until before_tick commits in deterministic order.
            store_path = self._git_ext.store_path
            if frozen_err := await self._check_frozen(store_path, att["commit"]):
                body = self._score_body(
                    attempt_id=aid, branch=att["branch"], by=att["by"], commit=att["commit"],
                    ok=False, score=None, rewards={}, landed=False, tip=None,
                    state="refused", reason=frozen_err, seconds=0.0, private=(not self.live_feedback), final=False,
                )
            else:
                res = await self._run_verify(store_path, att["commit"])
                body = self._score_body(
                    attempt_id=aid, branch=att["branch"], by=att["by"], commit=att["commit"],
                    ok=res.ok, score=res.reward, rewards=dict(res.rewards), landed=False, tip=None,
                    state=("error" if res.error else "scored"), reason=res.error,
                    seconds=res.seconds, private=(not self.live_feedback), final=False,
                )
            with self._buf_lock:
                self._buffered[(team_key, att["by"], att["n"])] = (att, body)
            return
        await self.verify_commit_now(
            att["commit"],
            team=att["team"],
            branch=att["branch"],
            by=att["by"],
            attempt_id=aid,
            land_on_beat=True,
            private=(not self.live_feedback),
            on_seq=att["seq"],
            key=f"#verify:{att['team']}:{att['seq']}",
        )

    def before_tick(self, rt: Any) -> bool:
        if not self.lockstep and getattr(rt, "tick_driver", "") != "lockstep":
            return True
        with self._buf_lock:
            buf_aids = {a["id"] for a, _ in self._buffered.values()}
            if any(aid not in st.verdicts and aid not in buf_aids for st in self._teams.values() for aid in st.attempts):
                return False
            items = [self._buffered.pop(k) for k in sorted(self._buffered)]
        for att, body in items:
            st = self._team(att["team"])
            if att["id"] in st.verdicts:
                continue
            if body.get("state") not in ("error", "refused") and body.get("score") is not None:
                best = st.best.get(att["branch"])
                passed = bool(body["ok"]) if (self.metric != "reward" and "reward" in (body.get("rewards") or {})) else bool(body["ok"] or (self.better == "higher" and float(body["score"]) > 0.0))
                if passed and (best is None or best.get("score") is None or beats(float(body["score"]), float(best["score"]), self.better, self.min_improvement)):
                    cur_tip = self._git_ext.branch_tip(att["branch"])
                    if cur_tip == att["commit"]:
                        body = {**body, "landed": True, "tip": cur_tip, "state": "passed"}
                    elif cur_tip is not None:
                        store_path = self._git_ext.store_path
                        base = run_git(store_path, "merge-base", cur_tip, att["commit"], check=False)
                        if base == cur_tip:
                            new_tip = att["commit"]
                        else:
                            ctree = str(run_git(store_path, "rev-parse", f"{att['commit']}^{{tree}}"))
                            new_tip = commit_tree(store_path, ctree, [cur_tip, att["commit"]], f"verify {att['id']} landed", author="verify")
                        self._git_ext.advance_branch(att["branch"], new_tip, old_sha=cur_tip, team=att["team"])
                        body = {**body, "landed": True, "tip": new_tip, "state": "passed"}
            self._emit_event(body, team=att["team"], on_seq=att["seq"], key=f"#verify:{att['team']}:{att['seq']}")
        return True

    def on_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "a.verify.submit":
            branch = self._resolve_branch(ev.team)
            commit = body.get("commit")
            if self._git_ext is not None:
                resolved, _ = self._git_ext.resolve_agent_commit(ev.by, commit, team=ev.team)
                if resolved:
                    commit = resolved
            st.counter += 1
            aid = f"v{st.counter}"
            st.attempts[aid] = {
                "id": aid, "n": st.counter, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
                "by": ev.by, "team": ev.team, "branch": branch, "commit": commit or "", "note": body.get("note"),
            }
            item = (ev.team or "_global", aid)
            if not (self._queue is not None and schedule_on_loop(self._loop, self._queue.put_nowait, item)):
                self._pending_aids.append(item)
        elif kind == "verify.score":
            aid = body.get("attempt") or f"s{ev.seq}"
            br = body.get("branch") or self._resolve_branch(ev.team)
            if ev.team and br:
                self._team_branches[ev.team] = br
            st.verdicts[aid] = dict(body)
            if csha := body.get("commit"):
                st.verified_shas[(br, str(csha))] = dict(body)
            if body.get("landed") or (body.get("ok") and body.get("score") is not None and br not in st.best):
                prev = st.best.get(br)
                sc = body.get("score")
                if prev is None or prev.get("score") is None or (sc is not None and beats(float(sc), float(prev["score"]), self.better, 0.0)):
                    st.best[br] = {
                        "attempt": aid,
                        "tip": body.get("tip") or body.get("commit"),
                        "score": sc,
                        "rewards": dict(body.get("rewards") or {}),
                        "by": body.get("by"),
                        "tick": ev.tick,
                    }

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.verify.submit":
            return None
        if not self.live_feedback:
            return Refusal("unauthorized_action", "verify.submit is disabled in private verification mode", 403)
        git_ext = view.ext("git") or self._git_ext
        if git_ext is not None:
            resolved, err = git_ext.resolve_agent_commit(act.by, act.body.get("commit"), team=act.team)
            if resolved is None:
                return commit_error_refusal(err, act.body.get("commit"), act.by)
        return None

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind == "verify.score" and (not self.live_feedback or ev.body.get("private")):
            return RouteDirective(topics=(), wake_topics=(), suppress_wake=True)
        return None

    async def on_start(self, rt: Any) -> None:
        self._sync_rt = unwrap_runtime(rt)
        config = getattr(rt, "config", self._sync_rt.config) or {}
        if self.task_dir is None and config.get("task_dir"):
            self.task_dir = Path(config["task_dir"]).resolve()
        self._sandbox_kind = str(config.get("sandbox_kind") or "local")
        self._git_ext = self._sync_rt.exts.by_name.get("git")
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        for team_key, aid in self._pending_aids:
            st = self._teams.get(team_key)
            if st is not None and aid in st.attempts and aid not in st.verdicts:
                self._queue.put_nowait((team_key, aid))
        self._pending_aids.clear()
        self._worker_task = asyncio.create_task(self._grade_worker())

    async def _grade_worker(self) -> None:
        assert self._queue is not None
        while True:
            team_key, aid = await self._queue.get()
            try:
                await self._grade_submission(team_key, aid)
            except Exception as exc:
                st = self._teams.get(team_key)
                if st and aid in st.attempts and aid not in st.verdicts:
                    att = st.attempts[aid]
                    body = self._score_body(
                        attempt_id=aid, branch=att["branch"], by=att["by"], commit=att["commit"],
                        ok=False, score=None, rewards={}, landed=False, tip=None,
                        state="error", reason=f"verify error: {exc}", seconds=0.0,
                        private=(not self.live_feedback), final=False,
                    )
                    self._emit_event(body, team=att["team"], on_seq=att["seq"], key=f"#verify:{att['team']}:{att['seq']}")
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        if self._queue is not None:
            await self._queue.join()

    async def on_stop(self, rt: Any, reason: str) -> None:
        if self._queue is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._queue.join(), timeout=60.0)
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        if self._sync_rt is None or self._git_ext is None or not self.has_verifier or self._sync_rt.log._closed:
            return
        seed_sha = self._git_ext.seed_sha()
        teams = sorted(self._sync_rt.teams) if getattr(self._sync_rt, "teams", None) else ["default"]
        seen_branches: set[str] = set()
        for tm in teams:
            br = self._git_ext.team_branch(tm)
            if br in seen_branches:
                continue
            seen_branches.add(br)
            tip = self._git_ext.branch_tip(br)
            cand_sha = tip
            if not cand_sha or cand_sha == seed_sha:
                # Fall back to latest pushed commit in this team when nothing was landed.
                gst = self._git_ext._team(tm)
                if gst.latest_agent_head:
                    cand_sha = list(gst.latest_agent_head.values())[-1]
            if not cand_sha:
                continue
            st = self._team(tm)
            prev = st.verified_shas.get((br, cand_sha))
            if prev is not None and (prev.get("landed") or prev.get("final")):
                continue
            await self.verify_commit_now(
                cand_sha,
                team=tm,
                branch=br,
                by="verify",
                land_on_beat=False,
                private=(not self.live_feedback),
                final=True,
                key=f"#verify:final:{tm}:{br}:{cand_sha[:12]}",
            )
        # Also record final score on fork_flush trunk (typically main) if distinct from team branches.
        ff_ext = self._sync_rt.exts.by_name.get("fork_flush")
        trunk = getattr(ff_ext, "trunk", None) if ff_ext is not None else None
        if trunk and trunk not in seen_branches:
            if trunk_tip := self._git_ext.branch_tip(trunk):
                await self.verify_commit_now(
                    trunk_tip,
                    team=None,
                    branch=trunk,
                    by="verify",
                    land_on_beat=False,
                    private=(not self.live_feedback),
                    final=True,
                    key=f"#verify:final:trunk:{trunk}:{trunk_tip[:12]}",
                )

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        if not self.live_feedback and view.viewer_agent is not None:
            return {"mode": "private"}
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        if target_team is not None:
            return self._snapshot_team(target_team, compact)
        return {
            "mode": "live_feedback" if self.live_feedback else "private",
            "target": self._target_name(),
            "metric": self.metric,
            "better": self.better,
            "teams": {t: self._snapshot_team(t, compact) for t in teams},
        }

    def _snapshot_team(self, team: str, compact: bool) -> dict[str, Any]:
        st = self._team(team)
        out: dict[str, Any] = {
            "team": team,
            "mode": "live_feedback" if self.live_feedback else "private",
            "target": self._target_name(),
            "metric": self.metric,
            "better": self.better,
            "attempt_count": len(st.attempts),
            "best": dict(st.best),
        }
        if not compact:
            out["attempts"] = list(st.attempts.values())
            out["verdicts"] = dict(st.verdicts)
        return out

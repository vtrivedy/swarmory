"""Verify ServiceExtension: deterministic Harbor task verification with private benchmark and live optimization modes."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import contextlib
import inspect
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RouteDirective, RunView
from swarmory.extensions.view import TeamScopedExtension, agents_in_team, unwrap_runtime
from swarmory.gitutil import commit_tree, run_git, validate_tree_entries
from swarmory.paths import in_paths
from swarmory.verifier import VerifyResult, has_harbor_verifier, read_swarmory_metadata, verify_cmd_commit, verify_commit
from swarmory.workspace import commit_error_refusal

_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)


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
    needs: tuple[str, ...] = ()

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
        self.metric, self.better, self.min_improvement = str(metric or "reward"), str(better), float(min_improvement)
        self.frozen = list(frozen or ())
        self.verifier_env = str(verifier_env) if verifier_env else None
        self.timeout = float(timeout) if timeout is not None else None
        self.max_tree_files, self.max_tree_bytes = int(max_tree_files), int(max_tree_bytes)
        self.verify_fn = verify_fn
        self.task_name = str(task_name) if task_name else None

        self._team_branches: dict[str, str] = {}
        self._seed_cache: tuple[str, dict[str, tuple[str, str, int]]] | None = None
        self._branch_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._sync_rt: Any = None
        self._ws: Any = None
        self._queue: asyncio.Queue[tuple[str, str]] | None = None
        self._worker_task: asyncio.Task[Any] | None = None
        self._seq_to_attempt: dict[int, tuple[str, str]] = {}
        self._sandbox_kind: str = "local"
        self._sandbox_cfg: dict[str, Any] | None = None
        self._sha_results: dict[str, VerifyResult] = {}
        self._sha_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.actions: dict[str, dict[str, Any]] = (
            {"verify.submit": {"commit": ("opt", ("str", 40)), "note": ("opt", ("str", 1024))}}
            if self.live_feedback else {}
        )

    @property
    def has_verifier(self) -> bool:
        return bool(self.verify_fn is not None or self.verify_cmd or has_harbor_verifier(self.task_dir))

    def _target_name(self) -> str:
        if self.task_name:
            return self.task_name
        if self.task_dir is not None:
            if name := read_swarmory_metadata(self.task_dir).get("task_name"):
                self.task_name = str(name)
                return self.task_name
            return self.task_dir.name
        return self.metric or "default"

    def _effective_verifier_env(self) -> str:
        return self.verifier_env or ("docker" if self._sandbox_kind == "local" else self._sandbox_kind)

    def _resolve_branch(self, team: str | None) -> str:
        if self._ws is not None and getattr(self._ws, "mode", None) == "git":
            return self._ws.team_branch(team)
        return self._team_branches[team] if (team and team in self._team_branches) else ("main" if team in (None, "default") else team)

    def _seed_tree(self, store_path: Path) -> tuple[str, dict[str, tuple[str, str, int]]]:
        if self._seed_cache is None:
            sha = str(run_git(store_path, "rev-parse", "refs/seed"))
            self._seed_cache = (sha, validate_tree_entries(store_path, f"{sha}^{{tree}}", self.max_tree_files, self.max_tree_bytes, self.frozen)[0])
        return self._seed_cache

    async def _check_frozen(self, store_path: Path, commit_sha: str) -> str | None:
        if not self.frozen:
            return None
        try:
            _, seed_map = await asyncio.to_thread(self._seed_tree, store_path)
            cand_tree = str(await asyncio.to_thread(run_git, store_path, "rev-parse", f"{commit_sha}^{{tree}}"))
            cand_map, _ = await asyncio.to_thread(validate_tree_entries, store_path, cand_tree, self.max_tree_files, self.max_tree_bytes, self.frozen)
        except Refusal as ref:
            return ref.text
        ff = [f.casefold() for f in self.frozen]
        c_sig = {p: (m, s) for p, (m, s, _) in cand_map.items() if in_paths(p.casefold(), ff)}
        s_sig = {p: (m, s) for p, (m, s, _) in seed_map.items() if in_paths(p.casefold(), ff)}
        return None if c_sig == s_sig else "changes frozen files"

    async def _run_verify(self, store_path: Path, commit_sha: str) -> VerifyResult:
        if cached := self._sha_results.get(commit_sha):
            return cached
        async with self._sha_locks[commit_sha]:
            if cached := self._sha_results.get(commit_sha):
                return cached
            if self.verify_fn is not None:
                res = self.verify_fn(store_path, commit_sha)
                if inspect.isawaitable(res):
                    res = await res
            elif has_harbor_verifier(self.task_dir):
                assert self.task_dir is not None
                res = await verify_commit(self.task_dir, store_path, commit_sha, env_kind=self._effective_verifier_env(), metric=self.metric, timeout=self.timeout)
            elif self.verify_cmd:
                tree_sha = str(await asyncio.to_thread(run_git, store_path, "rev-parse", f"{commit_sha}^{{tree}}"))
                res = await verify_cmd_commit(
                    store_path, tree_sha, self.verify_cmd,
                    sandbox_kind=self._sandbox_kind, sandbox_cfg=self._sandbox_cfg, task_dir=self.task_dir, timeout=self.timeout or 60.0,
                )
            else:
                return VerifyResult(ok=False, reward=None, rewards={}, error="no verifier configured")
            if res.error is None:
                self._sha_results[commit_sha] = res
            return res

    def _passes(self, ok: bool, score: float | None, rewards: dict[str, float]) -> bool:
        if score is None:
            return False
        if self.metric != "reward" and "reward" in rewards:
            return bool(ok)
        return bool(ok or (self.better == "higher" and float(score) > 0.0))

    def _try_land(
        self,
        team: str | None,
        branch: str,
        commit_sha: str,
        score: float | None,
        ok: bool,
        rewards: dict[str, float],
        label: str,
        *,
        by: str = "verify",
        on_seq: int | None = None,
    ) -> tuple[bool, str | None, str, str | None]:
        """Atomically advance `branch` and emit `git.landed` when `commit_sha` passes and beats the current team best."""
        passed = self._passes(ok, score, rewards)
        with self._branch_locks[branch]:
            best = self._team(team).best.get(branch)
            is_beat = passed and score is not None and (
                best is None or best.get("score") is None or beats(float(score), float(best["score"]), self.better, self.min_improvement)
            )
            if not is_beat:
                return False, None, "scored", ("did not pass verification" if not passed else "did not beat best score")
            cur_tip = self._ws.branch_tip(branch)
            if cur_tip == commit_sha:
                return True, cur_tip, "passed", None
            if cur_tip is None:
                return False, None, "scored", f"unknown branch {branch!r}"
            store_path = self._ws.store_path
            base = run_git(store_path, "merge-base", cur_tip, commit_sha, check=False)
            if base == cur_tip:
                new_tip = commit_sha
            else:
                ctree = str(run_git(store_path, "rev-parse", f"{commit_sha}^{{tree}}"))
                new_tip = commit_tree(store_path, ctree, [cur_tip, commit_sha], f"verify {label} landed", author="verify")
            self._ws.advance_branch(
                branch,
                new_tip,
                old_sha=cur_tip,
                team=team,
                rt=self._sync_rt,
                by=by,
                commit=commit_sha,
                on_seq=on_seq,
                key=f"#verify-land:{team or '_global'}:{branch}:{label}:{new_tip[:12]}",
            )
            return True, new_tip, "passed", None

    def _score_body(
        self, *, attempt_id: str | None, branch: str, by: str, commit: str, ok: bool, score: float | None,
        rewards: dict[str, float], landed: bool, tip: str | None, state: str, reason: str | None, seconds: float, private: bool, final: bool,
    ) -> dict[str, Any]:
        # Never emit test.sh or verifier stdout into verify.score.
        return {
            "attempt": attempt_id, "target": self._target_name(), "branch": branch, "by": by, "commit": commit,
            "ok": bool(ok), "score": score, "rewards": rewards, "metric": self.metric, "better": self.better,
            "landed": bool(landed), "tip": tip, "state": state, "reason": reason,
            "seconds": round(float(seconds), 3), "private": bool(private), "final": bool(final),
        }

    def _emit_event(self, body: dict[str, Any], *, team: str | None, on_seq: int | None, key: str | None) -> dict[str, Any]:
        assert self._sync_rt is not None
        ekey = key or f"#verify:{team or '_global'}:{body.get('attempt') or body['commit'][:12]}:{time.monotonic_ns()}"
        self._sync_rt.append("verify", "verify.score", body, key=ekey, on=on_seq, team=team)
        return body

    async def _eval_commit(self, store_path: Path, commit_sha: str, *, attempt_id: str | None, branch: str, by: str, private: bool, final: bool) -> tuple[VerifyResult | None, dict[str, Any]]:
        if frozen_err := await self._check_frozen(store_path, commit_sha):
            return None, self._score_body(
                attempt_id=attempt_id, branch=branch, by=by, commit=commit_sha, ok=False, score=None, rewards={},
                landed=False, tip=None, state="refused", reason=frozen_err, seconds=0.0, private=private, final=final,
            )
        res = await self._run_verify(store_path, commit_sha)
        state = "error" if res.error is not None else ("passed" if res.ok else "failed")
        return res, self._score_body(
            attempt_id=attempt_id, branch=branch, by=by, commit=commit_sha, ok=res.ok, score=res.reward,
            rewards=dict(res.rewards), landed=False, tip=(commit_sha if (final and res.error is None) else None),
            state=state, reason=res.error, seconds=res.seconds, private=private, final=final,
        )

    async def verify_commit_now(
        self, commit_sha: str, *, team: str | None = None, branch: str | None = None, by: str = "verify",
        attempt_id: str | None = None, land_on_beat: bool = False, private: bool | None = None,
        final: bool = False, on_seq: int | None = None, key: str | None = None,
    ) -> dict[str, Any]:
        """Verify `commit_sha`, optionally land on beat, and emit numeric-only `verify.score`."""
        assert self._sync_rt is not None and self._ws is not None
        eff_branch = branch or self._resolve_branch(team)
        is_private = (not self.live_feedback) if private is None else bool(private)
        res, body = await self._eval_commit(self._ws.store_path, commit_sha, attempt_id=attempt_id, branch=eff_branch, by=by, private=is_private, final=final)
        if res is not None and res.error is None and land_on_beat:
            landed, tip, state, reason = self._try_land(
                team, eff_branch, commit_sha, res.reward, res.ok, res.rewards, attempt_id or commit_sha[:8], by=by, on_seq=on_seq
            )
            if landed and tip and tip != commit_sha:
                self._sha_results[tip] = res
            body = {**body, "landed": landed, "tip": tip, "state": state, "reason": reason}
        return self._emit_event(body, team=team, on_seq=on_seq, key=key)

    async def _grade_submission(self, team_key: str, aid: str) -> None:
        st = self._teams.get(team_key)
        if st is None or aid not in st.attempts or aid in st.verdicts:
            return
        att = st.attempts[aid]
        await self.verify_commit_now(
            att["commit"], team=att["team"], branch=att["branch"], by=att["by"], attempt_id=aid,
            land_on_beat=True, private=(not self.live_feedback), on_seq=att["seq"], key=f"#verify:{att['team']}:{att['seq']}",
        )

    def apply_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "a.verify.submit":
            commit = body.get("commit")
            if self._ws is not None and getattr(self._ws, "mode", None) == "git" and (resolved := self._ws.resolve_agent_commit(ev.by, commit, team=ev.team)[0]):
                commit = resolved
            st.counter += 1
            aid = f"v{st.counter}"
            st.attempts[aid] = {
                "id": aid, "n": st.counter, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
                "by": ev.by, "team": ev.team, "branch": self._resolve_branch(ev.team), "commit": commit or "", "note": body.get("note"),
            }
            self._seq_to_attempt[ev.seq] = (ev.team or "_global", aid)
        elif kind == "verify.score":
            aid, br = body.get("attempt") or f"s{ev.seq}", body.get("branch") or self._resolve_branch(ev.team)
            if ev.team and br:
                self._team_branches[ev.team] = br
            st.verdicts[aid] = dict(body)
            if csha := body.get("commit"):
                st.verified_shas[(br, str(csha))] = dict(body)
            if body.get("landed") and (tsha := body.get("tip")):
                st.verified_shas[(br, str(tsha))] = dict(body)
            if body.get("landed") or (body.get("ok") and body.get("score") is not None and (body.get("final") or not self.live_feedback)):
                prev, sc = st.best.get(br), body.get("score")
                if prev is None or prev.get("score") is None or (sc is not None and beats(float(sc), float(prev["score"]), self.better, 0.0)):
                    st.best[br] = {"attempt": aid, "tip": body.get("tip") or body.get("commit"), "score": sc, "rewards": dict(body.get("rewards") or {}), "by": body.get("by"), "tick": ev.tick}

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        if self._queue is None:
            return
        for ev in events:
            if ev.kind == "a.verify.submit" and (item := self._seq_to_attempt.get(ev.seq)):
                team_key, aid = item
                st = self._teams.get(team_key)
                if st is not None and aid in st.attempts and aid not in st.verdicts:
                    self._queue.put_nowait(item)

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.verify.submit":
            return None
        if not self.live_feedback:
            return Refusal("unauthorized_action", "verify.submit is disabled in private verification mode", 403)
        ws = view.workspace if getattr(view.workspace, "mode", None) == "git" else self._ws
        if ws is not None and getattr(ws, "mode", None) == "git":
            resolved, err = ws.resolve_agent_commit(act.by, act.body.get("commit"), team=act.team)
            if resolved is None:
                return commit_error_refusal(err, act.body.get("commit"), act.by)
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind == "a.verify.submit":
            return _SILENT
        if ev.kind == "verify.score":
            if not self.live_feedback or ev.body.get("private"):
                return RouteDirective(topics=(), wake_topics=(), suppress_wake=True)
            author = ev.body.get("by")
            team_agents = set(agents_in_team(view, ev.team))
            return RouteDirective(wake_topics=(), wake_agents=(author,)) if (author and author in team_agents) else _SILENT
        return None

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        if not self.live_feedback:
            return ""
        allowed = set(agent["actions"]) if agent.get("actions") is not None else None
        if allowed is not None and "verify.submit" not in allowed:
            return ""
        return "\n".join([
            "## Verification Submission",
            "",
            "- Inspect scores and best commit: `swarmory read verify`.",
            '- Submit a pushed commit for scoring: `swarmory act verify.submit [--commit <sha|HEAD>] [--note "Summary"]`',
            "- Submissions are graded in an isolated verifier. Commits that pass and beat the current best score land on your branch automatically.",
        ])

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        if state.get("mode") == "private":
            return None
        best = state.get("best") or {}
        if not best:
            return None
        parts = [f"{br}={rec.get('score')}" for br, rec in sorted(best.items()) if rec.get("score") is not None]
        return f"verify: {', '.join(parts)}" if parts else None

    async def on_start(self, rt: Any) -> None:
        self._sync_rt = unwrap_runtime(rt)
        config = getattr(rt, "config", self._sync_rt.config) or {}
        if self.task_dir is None and config.get("task_dir"):
            self.task_dir = Path(config["task_dir"]).resolve()
        self._sandbox_kind = str(config.get("sandbox_kind") or ("modal" if os.environ.get("SWARMORY_MODAL_APP") else "local"))
        self._sandbox_cfg = dict(config["sandbox"]) if isinstance(config.get("sandbox"), dict) else None
        self._ws = getattr(self._sync_rt, "workspace", None)
        if self._ws is None or getattr(self._ws, "mode", None) != "git":
            raise RuntimeError("verify extension requires [workspace] mode = 'git'")
        self._sync_rt.bind_service_loop(asyncio.get_running_loop(), rt)
        self._queue = asyncio.Queue()
        for team_key, st in self._teams.items():
            for aid in st.attempts:
                if aid not in st.verdicts:
                    self._queue.put_nowait((team_key, aid))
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
                        attempt_id=aid, branch=att["branch"], by=att["by"], commit=att["commit"], ok=False, score=None,
                        rewards={}, landed=False, tip=None, state="error", reason=f"verify error: {exc}", seconds=0.0,
                        private=(not self.live_feedback), final=False,
                    )
                    self._emit_event(body, team=att["team"], on_seq=att["seq"], key=f"#verify:{att['team']}:{att['seq']}")
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        if self._sync_rt is not None:
            await self._sync_rt.flush_commits()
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
        if self._sync_rt is None or self._ws is None or getattr(self._ws, "mode", None) != "git" or not self.has_verifier or self._sync_rt.log._closed:
            return
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(self._ws.drain(), timeout=30.0)

        seed_sha = self._ws.seed_sha()
        teams = sorted(self._sync_rt.teams) if getattr(self._sync_rt, "teams", None) else ["default"]
        seen_branches: set[str] = set()
        for tm in teams:
            br = self._ws.team_branch(tm)
            if br in seen_branches:
                continue
            seen_branches.add(br)
            cand_sha = self._ws.branch_tip(br)
            if not cand_sha or cand_sha == seed_sha:
                if heads := self._ws._team(tm).latest_agent_head:
                    cand_sha = list(heads.values())[-1]
            if not cand_sha:
                continue
            prev = self._team(tm).verified_shas.get((br, cand_sha))
            if prev is not None and (prev.get("landed") or prev.get("final")):
                continue
            await self.verify_commit_now(
                cand_sha, team=tm, branch=br, by="verify", land_on_beat=False,
                private=(not self.live_feedback), final=True, key=f"#verify:final:{tm}:{br}:{cand_sha[:12]}",
            )

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        if not self.live_feedback and view.viewer_agent is not None:
            return {"mode": "private"}
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        if target_team is not None:
            out = self._snapshot_team(target_team, compact)
            if view.viewer_agent is None and "_global" in self._teams and not params.get("team"):
                out["trunk"] = self._snapshot_team("_global", compact)
            return out
        out = {
            "mode": "live_feedback" if self.live_feedback else "private",
            "target": self._target_name(),
            "metric": self.metric,
            "better": self.better,
            "teams": {t: self._snapshot_team(t, compact) for t in teams},
        }
        if view.viewer_agent is None and "_global" in self._teams and not params.get("team"):
            out["trunk"] = self._snapshot_team("_global", compact)
        return out

    def _snapshot_team(self, team: str, compact: bool) -> dict[str, Any]:
        st = self._team(team)
        out: dict[str, Any] = {
            "team": team, "mode": "live_feedback" if self.live_feedback else "private",
            "target": self._target_name(), "metric": self.metric, "better": self.better,
            "attempt_count": len(st.attempts), "best": dict(st.best),
        }
        if not compact:
            out["attempts"], out["verdicts"] = list(st.attempts.values()), dict(st.verdicts)
        return out

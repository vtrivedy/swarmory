"""Verify ServiceExtension: deterministic Harbor task verification with private benchmark and live optimization modes."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import inspect
import os
from pathlib import Path
import time
from typing import Any, Callable

from swarmory.core import (
    Act, Event, Refusal, RouteDirective, RunView, TeamScopedExtension, agents_in_team, flag, unwrap_runtime,
)
from swarmory.gitutil import run_git, validate_tree_entries
from swarmory.paths import in_paths
from swarmory.verifier import VerifyResult, grading_target, has_harbor_verifier, read_swarmory_metadata, verify_cmd_commit, verify_commit
from swarmory.extensions.git import Git, commit_error_refusal

_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)


def beats(score: float, best: float, better: str, min_improvement: float = 0.0) -> bool:
    """Return True when `score` beats `best` under `better` ('higher' or 'lower') by at least `min_improvement`."""
    return score < best - abs(best) * min_improvement if better == "lower" else score > best + abs(best) * min_improvement


class _TeamVerifyState:
    def __init__(self) -> None:
        self.attempts: dict[str, dict[str, Any]] = {}
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.best: dict[str, dict[str, Any]] = {}
        self.published_scores: dict[tuple[str, str], dict[str, Any] | None] = {}


class VerifyExtension(TeamScopedExtension[_TeamVerifyState]):
    """Harbor verifier extension supporting private end-of-run scoring and live optimization submissions."""

    name = "verify"
    replay_fields = ("live_feedback", "better", "metric")
    needs = ("git",)
    allows_action = staticmethod(Git.allows_action)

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

        self._seed_cache: tuple[str, dict[str, tuple[str, str, int]]] | None = None
        self._grading = asyncio.Lock()
        self._sync_rt: Any = None
        self._git: Any = None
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
        if self.verifier_env:
            return self.verifier_env
        if self._sandbox_kind == "local" and os.environ.get("SWARMORY_IN_CONTAINER") == "1":
            return "local"
        return "docker" if self._sandbox_kind == "local" else self._sandbox_kind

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

    def _decline(self, team: str, branch: str, body: dict[str, Any]) -> str | None:
        score = body.get("score")
        if not self._passes(body["ok"], score, body["rewards"]):
            return "did not pass verification"
        best = self._team(team).best.get(branch, {}).get("score")
        if best is not None and not beats(score, best, self.better, self.min_improvement):
            return "did not beat best score"
        return None

    def _score_body(
        self, *, attempt_id: str | None, branch: str, by: str, commit: str, ok: bool, score: float | None,
        rewards: dict[str, float], merged: bool, tip: str | None, state: str, reason: str | None, seconds: float, private: bool, final: bool,
    ) -> dict[str, Any]:
        # Never emit test.sh or verifier stdout into verify.score.
        return {
            "attempt": attempt_id, "target": self._target_name(), "branch": branch, "by": by, "commit": commit,
            "ok": bool(ok), "score": score, "rewards": rewards, "metric": self.metric, "better": self.better,
            "merged": bool(merged), "tip": tip, "state": state, "reason": reason,
            "seconds": round(float(seconds), 3), "private": bool(private), "final": bool(final),
        }

    def _emit_event(self, body: dict[str, Any], *, team: str | None, on_seq: int | None, key: str | None) -> dict[str, Any]:
        assert self._sync_rt is not None
        ekey = key or f"#verify:{team or '_global'}:{body.get('attempt') or body['commit'][:12]}:{time.monotonic_ns()}"
        self._sync_rt.append("verify", "verify.score", body, key=ekey, on=on_seq, team=team)
        return body

    async def _eval_commit(self, store_path: Path, commit_sha: str, *, attempt_id: str | None, branch: str, by: str, private: bool, final: bool) -> dict[str, Any]:
        if frozen_err := await self._check_frozen(store_path, commit_sha):
            return self._score_body(
                attempt_id=attempt_id, branch=branch, by=by, commit=commit_sha, ok=False, score=None, rewards={},
                merged=False, tip=None, state="refused", reason=frozen_err, seconds=0.0, private=private, final=final,
            )
        res = await self._run_verify(store_path, commit_sha)
        state = "error" if res.error is not None else ("passed" if res.ok else "failed")
        return self._score_body(
            attempt_id=attempt_id, branch=branch, by=by, commit=commit_sha, ok=res.ok, score=res.reward,
            rewards=dict(res.rewards), merged=False, tip=(commit_sha if (final and res.error is None) else None),
            state=state, reason=res.error, seconds=res.seconds, private=private, final=final,
        )

    async def verify_commit_now(
        self, commit_sha: str, *, team: str | None = None, branch: str | None = None, by: str = "verify",
        attempt_id: str | None = None, private: bool | None = None, source: str | None = None,
        final: bool = False, on_seq: int | None = None, key: str | None = None,
    ) -> dict[str, Any]:
        """Record evidence for exactly one commit without publishing it."""
        assert self._sync_rt is not None and self._git is not None
        body = await self._eval_commit(
            self._git.store_path, commit_sha, attempt_id=attempt_id, branch=branch or self._git.team_branch(team),
            by=by, private=not self.live_feedback if private is None else private, final=final,
        )
        if source:
            body["source"] = source
        return self._emit_event(body, team=team, on_seq=on_seq, key=key)

    async def _grade_submission(self, ev: Event) -> None:
        aid, branch, commit = (ev.result[k] for k in ("attempt", "branch", "commit"))
        params = dict(attempt_id=aid, branch=branch, by=ev.by, private=False, final=False)
        async with self._grading:
            if aid in self._team(ev.team).verdicts:
                return
            # The receipt identifies the exact tree that decided the outcome,
            # including after a restart or a retry against a newer branch.
            checked: dict[str, dict[str, Any]] = {}

            async def grade(sha: str) -> dict[str, Any]:
                if sha not in checked:
                    checked[sha] = await self._eval_commit(self._git.store_path, sha, **params)
                return checked[sha]

            async def check_tip(tip: str) -> str | None:
                result = await grade(tip)
                return result["reason"] or self._decline(ev.team, branch, result)

            outcome = self._git.merge_outcome(self._sync_rt, ev.seq)
            tested, published, reason = commit, False, None
            try:
                if outcome is None:
                    reason = await check_tip(commit)
                    if not reason:
                        outcome = await self._git.merge_commit_async(self._sync_rt, ev, check_tip=check_tip)
                if outcome:
                    published = outcome.kind == "git.merged"
                    tested = outcome.body["tip"] if published else outcome.body.get("rejected_tip", commit)
                    reason = outcome.body.get("reason")
                body = await grade(tested)
                if reason and body["state"] not in ("error", "refused"):
                    body.update(state="scored", reason=reason)
            except Exception as exc:
                body = self._score_body(commit=tested, ok=False, score=None, rewards={},
                                        merged=False, tip=None, state="error",
                                        reason=f"verify error: {exc}", seconds=0.0, **params)
            if published:
                body.update(merged=True, tip=tested)
            if tested != commit:
                body["candidate"] = commit
            self._emit_event(body, team=ev.team, on_seq=ev.seq, key=f"#verify:{ev.team}:{ev.seq}")

    def apply_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "a.verify.submit":
            number = len(st.attempts) + 1
            aid = ev.result["attempt"]
            st.attempts[aid] = {
                "id": aid, "n": number, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
                "by": ev.by, "team": ev.team, "branch": ev.result["branch"],
                "commit": ev.result["commit"], "note": body.get("note"),
            }
        elif kind == "git.reset":
            branch = body["branch"]
            for state in self._teams.values():
                state.best.pop(branch, None)
                if prior := state.published_scores.get((branch, body["tip"])):
                    state.best[branch] = prior
        elif kind == "verify.score":
            aid, br = body.get("attempt") or f"s{ev.seq}", body["branch"]
            st.verdicts[aid] = dict(body)
            tip = body.get("tip") or body["commit"]
            score = body.get("score")
            record = None
            if score is not None and (body.get("merged") or (body.get("ok") and (body.get("final") or not self.live_feedback))):
                record = {"attempt": aid, "tip": tip, "score": score, "rewards": dict(body.get("rewards") or {}),
                          "by": body.get("by"), "tick": ev.tick}
                prev = st.best.get(br)
                if prev is None or beats(float(score), float(prev["score"]), self.better, 0.0):
                    st.best[br] = record
            if body.get("merged") or body.get("final"):
                st.published_scores[(br, tip)] = record

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        if self._git is not None:
            for ev in events:
                if ev.kind == "a.verify.submit":
                    await self._grade_submission(ev)

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.verify.submit":
            return None
        git_ext = view.ext("git")
        resolved, err = git_ext.resolve_agent_commit(act.by, act.body.get("commit"), team=act.team)
        if resolved is None:
            return commit_error_refusal(err, act.body.get("commit"), act.by)
        act.result.update(commit=resolved, branch=git_ext.team_branch(act.team), attempt=f"v{len(self._team(act.team).attempts) + 1}")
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
        if not view.can_act(agent["name"], "verify.submit"):
            return ""
        return ("## Verification\n\n- Use `verify_submit` (`verify.submit`) on a pushed commit. A better score proposes a merge. "
                "Review and merge checks still apply. Check `verify.score` and `git.merged`.")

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
        self._git = self._sync_rt.ext("git")
        for st in list(self._teams.values()):
            for aid, attempt in list(st.attempts.items()):
                if aid not in st.verdicts:
                    ev = self._sync_rt.log.get(attempt["seq"])
                    await self._grade_submission(ev)

    async def on_stop(self, rt: Any, reason: str) -> None:
        if self._sync_rt is None or self._git is None or not self.has_verifier or self._sync_rt.log._closed:
            return
        await self._sync_rt.flush_commits()
        teams = sorted(self._sync_rt.teams) if getattr(self._sync_rt, "teams", None) else ["default"]
        seen_branches: set[str] = set()
        for tm in teams:
            br = self._git.team_branch(tm)
            if br in seen_branches:
                continue
            seen_branches.add(br)
            cand_sha, source = grading_target(self._git, tm, fallback=not self.live_feedback)
            if not cand_sha:
                continue
            if (br, cand_sha) in self._team(tm).published_scores:
                continue
            await self.verify_commit_now(
                cand_sha, team=tm, branch=br, by="verify", source=source,
                private=(not self.live_feedback), final=True, key=f"#verify:final:{tm}:{br}:{cand_sha[:12]}",
            )

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        if not self.live_feedback and view.viewer_agent is not None:
            return {"mode": "private"}
        target_team, teams = self._snapshot_teams(params, view)
        compact = flag(params, "compact")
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

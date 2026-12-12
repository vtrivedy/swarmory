"""Core Workspace service: git (bare store.git, seed.bundle, hideRefs, merge-tree git.land), shared dir, or none."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import replace
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RouteDirective, RunView
from swarmory.gitutil import GIT_ENV, commit_tree, run_git, validate_land_tree

WORKSPACE_MODES = frozenset({"git", "shared", "none"})
AGENT_WORKSPACE_MODES = frozenset({"read", "write"})
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
SHORT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\Z")
GIT_PATHS = frozenset({"/info/refs", "/git-upload-pack", "/git-receive-pack"})
GIT_SERVICES = frozenset({"git-upload-pack", "git-receive-pack"})
_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)

GIT_BARE_CONFIG = (
    ("gc.auto", "0"),
    ("gc.pruneExpire", "never"),
    ("receive.unpackLimit", "1"),
    ("http.receivepack", "true"),
    ("http.getanyfile", "false"),
    ("uploadpack.allowAnySHA1InWant", "false"),
    ("uploadpack.allowReachableSHA1InWant", "false"),
    ("transfer.fsckObjects", "true"),
    ("receive.fsckObjects", "true"),
)

HOOK_SCRIPT = r"""
import json, os, subprocess, sys
ZERO = "0" * 40
user, expected = os.environ.get("REMOTE_USER", ""), os.environ.get("SWARMORY_AGENT", "")
if not user or user != expected:
    sys.exit("swarmory: missing or mismatched REMOTE_USER")
lines = [ln.split() for ln in sys.stdin.read().splitlines() if ln.strip()]
allowed_ref = f"refs/agents/{user}/head"
if len(lines) != 1 or lines[0][2] != allowed_ref or lines[0][1] == ZERO:
    sys.exit(f"swarmory: only non-delete pushes to {allowed_ref} are allowed")
old, new, ref = lines[0]
qdir = os.environ.get("GIT_QUARANTINE_PATH", "")
if not qdir:
    sys.exit("swarmory: missing GIT_QUARANTINE_PATH")
cap = int(os.environ.get("SWARMORY_MAX_UNCOMPRESSED", "0"))
git_iso = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
total_bytes = 0
if cap > 0:
    qenv = {k: v for k, v in os.environ.items() if k != "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    qenv.update(git_iso, GIT_OBJECT_DIRECTORY=qdir)
    out = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch-check=%(objectsize)"],
                         capture_output=True, text=True, env=qenv, check=True).stdout
    total_bytes = sum(int(x) for x in out.split() if x.isdigit())
    if total_bytes > cap:
        sys.exit("swarmory: push exceeds uncompressed byte cap")
out_file = os.environ.get("SWARMORY_PUSH_OUT", "")
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump({"agent": user, "ref": ref, "sha": new, "old_sha": old, "bytes": total_bytes}, fh)
"""


def commit_error_refusal(err: str | None, raw_commit: str | None, agent: str) -> Refusal:
    """Translate `resolve_agent_commit` error codes into standard Refusals."""
    if err == "bad_schema":
        return Refusal("bad_schema", "commit must be a 7-40 char hex SHA, HEAD, or omitted")
    if err == "ambiguous":
        return Refusal("bad_schema", f"short commit {raw_commit!r} is ambiguous; pass full 40-char SHA")
    label = str(raw_commit)[:12] if raw_commit else "HEAD"
    return Refusal("not_pushed", f"commit {label} was not pushed by agent {agent!r}")


class _TeamGitState:
    def __init__(self) -> None:
        self.pushed_by_agent: dict[str, set[str]] = defaultdict(set)
        self.commit_author: dict[str, str] = {}
        self.latest_agent_head: dict[str, str] = {}
        self.last_push: str | None = None
        self.branch_tips: dict[str, str] = {}
        self.lands: deque[dict[str, Any]] = deque(maxlen=100)
        self.conflicts: deque[dict[str, Any]] = deque(maxlen=50)
        self.total_pushes: int = 0
        self.total_lands: int = 0


_WS_KWARGS = frozenset({
    "mode", "seed_path", "seed_bundle_path", "default_branch", "max_push_bytes",
    "max_uncompressed_bytes", "max_pushes_per_minute", "max_tree_files",
    "max_tree_bytes", "http_concurrency", "verify_cmd", "verify_timeout",
})


def _unwrap_rt(rt: Any) -> Any:
    return getattr(rt, "rt", rt)


def _scope_team(view: RunView, requested: str | None = None) -> str | None:
    vt = view.viewer_team
    if vt is not None:
        if requested is not None and requested != vt:
            raise PermissionError(f"cross-team read forbidden under team isolation ({vt!r} cannot read {requested!r})")
        return vt
    return requested


class Workspace:
    """Core workspace service: `'git'` (bare store.git + HTTP + git.land), `'shared'`, or `'none'`."""

    name = "git"
    team_scoped = True

    def __init__(
        self,
        mode: str = "git",
        seed_path: str | Path | None = None,
        seed_bundle_path: str | Path | None = None,
        default_branch: str = "main",
        max_push_bytes: int = 16 * 1024 * 1024,
        max_uncompressed_bytes: int = 0,
        max_pushes_per_minute: int = 30,
        max_tree_files: int = 0,
        max_tree_bytes: int = 0,
        http_concurrency: int = 16,
        verify_cmd: list[str] | tuple[str, ...] | None = None,
        verify_timeout: float = 60.0,
    ) -> None:
        if mode not in WORKSPACE_MODES:
            raise ValueError(f"invalid workspace mode {mode!r} (expected one of {sorted(WORKSPACE_MODES)})")
        self._teams: dict[str, _TeamGitState] = {}
        self.mode = mode
        self.seed_path = Path(seed_path) if seed_path else None
        self.seed_bundle_path = Path(seed_bundle_path) if seed_bundle_path else None
        self.default_branch = str(default_branch)
        self.max_push_bytes = int(max_push_bytes)
        self.max_uncompressed_bytes = int(max_uncompressed_bytes)
        self.max_pushes_per_minute = max(1, int(max_pushes_per_minute))
        self.max_tree_files = int(max_tree_files)
        self.max_tree_bytes = int(max_tree_bytes)
        self.http_concurrency = max(1, int(http_concurrency))
        self.verify_cmd = list(verify_cmd) if verify_cmd else None
        self.verify_timeout = float(verify_timeout)
        self.actions: dict[str, dict[str, Any]] = (
            {"git.land": {"commit": ("opt", ("str", 40)), "branch": ("opt", ("str", 64)), "message": ("opt", ("str", 512))}}
            if self.mode == "git" else {}
        )

        self._push_times: dict[str, deque[float]] = defaultdict(deque)
        self._branch_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._folder: Path | None = None
        self._store_path: Path | None = None
        self._seed_bundle: Path | None = None
        self._team_branches: dict[str, str] = {}
        self._http_sem: asyncio.Semaphore | None = None
        self._sync_rt: Any = None
        self._unsettled_lands: dict[int, Event] = {}
        self._publishing: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._pushing: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._sandbox_kind: str = "local"
        self._sandbox_cfg: dict[str, Any] | None = None
        self._task_dir: Path | None = None

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any] | None,
        *,
        seed_path: str | Path | None = None,
        seed_bundle_path: str | Path | None = None,
    ) -> "Workspace":
        """Build a `Workspace` from a loaded run config."""
        cfg = config or {}
        ws_cfg = cfg.get("workspace")
        if isinstance(ws_cfg, dict):
            kw = {k: v for k, v in ws_cfg.items() if k in _WS_KWARGS and v is not None}
            kw.setdefault("mode", "git")
        else:
            kw = {"mode": "none"}
        if seed_path is not None:
            kw["seed_path"] = seed_path
        elif "seed_path" not in kw and cfg.get("seed_path"):
            kw["seed_path"] = cfg["seed_path"]
        if seed_bundle_path is not None:
            kw["seed_bundle_path"] = seed_bundle_path
        elif "seed_bundle_path" not in kw and cfg.get("seed_bundle_path"):
            kw["seed_bundle_path"] = cfg["seed_bundle_path"]
        limits = cfg.get("limits") or {}
        for lk in ("max_tree_files", "max_tree_bytes"):
            if lk not in kw and lk in limits:
                kw[lk] = limits[lk]
        ws = cls(**kw)
        ws._team_branches.update({t["name"]: t["branch"] for t in cfg.get("teams", ()) if t.get("branch")})
        return ws

    @property
    def is_git(self) -> bool:
        return self.mode == "git"

    def _team(self, team: str | None) -> _TeamGitState:
        key = team or "_global"
        if key not in self._teams:
            self._teams[key] = _TeamGitState()
        return self._teams[key]

    def state_for(self, team: str | None) -> _TeamGitState:
        return self._team(team)

    def _team_states(self, team: str | None = None) -> list[_TeamGitState]:
        return [self._team(team)] if team is not None else list(self._teams.values())

    @property
    def store_path(self) -> Path:
        if self._store_path is None:
            raise RuntimeError("git store has not been initialized yet")
        return self._store_path

    @property
    def maybe_store_path(self) -> Path | None:
        return self._store_path

    def team_branch(self, team: str | None) -> str:
        if team and team in self._team_branches:
            return self._team_branches[team]
        if team and team != "default" and len(self._team_branches) > 1:
            return team
        return self.default_branch

    def _rev_parse(self, ref: str) -> str | None:
        if self._store_path is None or not self._store_path.exists():
            return None
        return run_git(self._store_path, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False)

    def branch_tip(self, branch: str) -> str | None:
        return self._rev_parse(f"refs/heads/{branch}")

    def seed_sha(self) -> str | None:
        return self._rev_parse("refs/seed")

    def _agent_head(self, agent: str) -> str | None:
        return self._rev_parse(f"refs/agents/{agent}/head")

    def has_push(self, agent: str, sha: str, team: str | None = None) -> bool:
        return any(sha in st.pushed_by_agent.get(agent, ()) for st in self._team_states(team))

    def resolve_agent_commit(
        self, agent: str, raw_commit: str | None, team: str | None = None, *, fallback_to_branch: bool = False,
    ) -> tuple[str | None, str | None]:
        """Resolve omitted/HEAD/short-SHA commit pushed by agent (or branch/seed if `fallback_to_branch`)."""
        states = self._team_states(team)
        c = (raw_commit or "").strip()
        if not c or c.upper() == "HEAD":
            for st in states:
                if head := st.latest_agent_head.get(agent):
                    return head, None
            if fallback_to_branch and (fb := self.branch_tip(self.team_branch(team)) or self.seed_sha()):
                return fb, None
            return None, "not_pushed"
        cl = c.lower()
        if not SHORT_SHA_RE.match(cl):
            return None, "bad_schema"
        if len(cl) == 40:
            if self.has_push(agent, cl, team=team):
                return cl, None
        else:
            matches = {s for st in states for s in st.pushed_by_agent.get(agent, ()) if s.startswith(cl)}
            if len(matches) == 1:
                return next(iter(matches)), None
            if len(matches) > 1:
                return None, "ambiguous"
        if fallback_to_branch:
            for cand in (self.branch_tip(self.team_branch(team)), self.seed_sha()):
                if cand and (cand == cl or cand.startswith(cl)):
                    return cand, None
        return None, "not_pushed"

    def author_of_commit(self, sha: str, team: str | None = None) -> str | None:
        for st in self._team_states(team):
            if sha in st.commit_author:
                return st.commit_author[sha]
        return None

    def _configure_bare_repo(self, repo: Path) -> None:
        for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))):
            run_git(repo, "config", k, v)
        hook = repo / "hooks" / "pre-receive"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(HOOK_SCRIPT)}\n", encoding="utf-8")
        hook.chmod(0o755)

    def _init_bare_repo(self, repo: Path) -> None:
        repo.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", self.default_branch, str(repo)], env={**os.environ, **GIT_ENV}, check=True)
        self._configure_bare_repo(repo)

    def init_store(
        self, folder: Path, *, seed_path: Path | None = None, bundle_path: Path | None = None,
        teams: list[dict[str, Any]] | tuple[str, ...] = (),
    ) -> str:
        self._folder = Path(folder)
        self._store_path = self._folder / "store.git"
        self._seed_bundle = self._folder / "seed.bundle"

        branches = [self.default_branch]
        multi_team = len(teams) > 1
        for t in teams:
            tname = t["name"] if isinstance(t, dict) else str(t)
            branch = (t.get("branch") if isinstance(t, dict) else None) or (
                tname if (multi_team and tname != "default") else self.default_branch
            )
            self._team_branches[tname] = branch
            if branch not in branches:
                branches.append(branch)

        existing = self._store_path.exists()
        if not existing:
            self._init_bare_repo(self._store_path)
            bpath = Path(bundle_path) if bundle_path else self.seed_bundle_path
            src = seed_path or self.seed_path
            if bpath is not None and bpath.is_file():
                run_git(self._store_path, "fetch", "-q", str(bpath.resolve()), "HEAD:refs/seed")
            elif src is not None and Path(src).exists():
                idx = self._store_path / "seed.index"
                env = {"GIT_INDEX_FILE": str(idx), "GIT_WORK_TREE": str(Path(src).resolve())}
                try:
                    run_git(self._store_path, "add", "-A", ".", env=env)
                    tree = str(run_git(self._store_path, "write-tree", env=env))
                finally:
                    idx.unlink(missing_ok=True)
                run_git(self._store_path, "update-ref", "refs/seed", commit_tree(self._store_path, tree, [], "initial seed"))
            else:
                tree = str(run_git(self._store_path, "hash-object", "-t", "tree", "/dev/null"))
                run_git(self._store_path, "update-ref", "refs/seed", commit_tree(self._store_path, tree, [], "initial seed"))
            run_git(self._store_path, "repack", "-adq")
        else:
            self._configure_bare_repo(self._store_path)

        seed_commit = str(run_git(self._store_path, "rev-parse", "refs/seed"))
        if existing and self._sync_rt is not None:
            self.restore_refs(self._store_path)
        for br in branches:
            if self.branch_tip(br) is None:
                run_git(self._store_path, "update-ref", f"refs/heads/{br}", seed_commit)
        run_git(self._store_path, "symbolic-ref", "HEAD", f"refs/heads/{self.default_branch}")
        if not self._seed_bundle.exists():
            bundle_refs = [f"refs/heads/{self.default_branch}"] if multi_team else [f"refs/heads/{br}" for br in branches]
            run_git(self._store_path, "bundle", "create", str(self._seed_bundle), "HEAD", *bundle_refs)
        for tname, br in self._team_branches.items():
            if tip := self.branch_tip(br):
                self._team(tname).branch_tips[br] = tip
        return seed_commit

    def restore_refs(self, store: Path) -> None:
        """Rebuild the run's private Git refs from the same fold on reopen and fork."""
        seed = run_git(store, "rev-parse", "--verify", "refs/seed")
        actual = dict(line.split(" ", 1) for line in run_git(
            store, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/", "refs/agents/",
        ).splitlines())
        desired = {ref: seed for ref in actual if ref.startswith("refs/heads/")}
        for st in self._teams.values():
            desired.update({f"refs/heads/{b}": tip for b, tip in st.branch_tips.items()})
            desired.update({f"refs/agents/{a}/head": tip for a, tip in st.latest_agent_head.items()})
        self._update_refs(store, actual, desired)

    @staticmethod
    def _update_refs(store: Path, actual: dict[str, str], desired: dict[str, str]) -> None:
        """Compare and swap a group of related refs in one Git transaction."""
        commands = []
        for ref in sorted(actual.keys() | desired.keys()):
            old, new = actual.get(ref, "0" * 40), desired.get(ref)
            if old == new:
                continue
            if "\0" in ref or not SHA_RE.fullmatch(old) or (new is not None and not SHA_RE.fullmatch(new)):
                raise ValueError("invalid recorded ref update")
            commands.append(f"update {ref}\0{new}\0{old}\0" if new else f"delete {ref}\0{old}\0")
        if commands:
            run_git(store, "update-ref", "--no-deref", "--stdin", "-z", input="".join(commands))

    def _emit_landed(self, rt: Any, branch: str, commit: str, tip: str, old_tip: str | None, by: str, *, key: str, on: int | None = None, team: str | None = None) -> Event:
        return rt.append("git", "git.landed", {"branch": branch, "commit": commit, "tip": tip, "old_tip": old_tip, "by": by}, key=key, on=on, team=team)

    def grading_target(self, team: str, *, fallback: bool = False) -> tuple[str | None, str]:
        """Resolve benchmark input by committed push order, independently of publication."""
        tip = self.branch_tip(self.team_branch(team))
        if fallback and (not tip or tip == self.seed_sha()) and (head := self._team(team).last_push):
            return head, "last_push"
        return tip, "branch"

    def reset_experiment(
        self, branch: str, new_sha: str, *, rt: Any, by: str, key: str,
        team: str | None = None, reset_agent_heads: bool = False,
    ) -> str:
        """Explicit whole-tree selection for isolated benchmark rounds."""
        if self.verify_cmd or getattr(rt.exts.by_name.get("review"), "require_review", False):
            raise ValueError("whole-tree selection cannot be combined with collaborative publication gates")
        if not SHA_RE.match(new_sha) or self._rev_parse(new_sha) is None:
            raise ValueError(f"unknown commit {new_sha!r}")
        with self._branch_locks[branch], rt.lock:
            if prior := rt.log.find_key("git", "git.reset", key):
                return prior[0].body["tip"]
            old = self.branch_tip(branch)
            if not old:
                raise ValueError(f"unknown branch {branch!r}")
            agents = sorted(self._team(team).latest_agent_head) if team and reset_agent_heads else []
            target = f"refs/heads/{branch}"
            before = {target: old}
            after = {target: new_sha}
            for agent in agents:
                ref = f"refs/agents/{agent}/head"
                if previous := self._agent_head(agent):
                    before[ref] = previous
                after[ref] = new_sha
            self._update_refs(self.store_path, before, after)
            try:
                rt.append("git", "git.reset", {"branch": branch, "tip": new_sha, "old_tip": old, "by": by,
                                                "reset_agents": agents}, key=key, team=team)
            except BaseException:
                if not rt.log.find_key("git", "git.reset", key):
                    self._update_refs(self.store_path, after, before)
                raise
        return new_sha

    def record_push(self, rt: Any, agent: str, sha: str, ref: str, nbytes: int = 0) -> Event:
        team = rt.agents.get(agent, {}).get("team", "default")
        return rt.append("git", "git.push", {"agent": agent, "sha": sha, "ref": ref, "bytes": int(nbytes)}, team=team)

    def _emit_conflict(self, rt: Any, ev: Event, branch: str, commit: str, tip: str | None, reason: str, conflicts: list[str] = (), **extra: Any) -> Event:
        body = {"branch": branch, "commit": commit, "tip": tip, "by": ev.by, "conflicts": list(conflicts), "reason": reason, **extra}
        return rt.append("git", "git.conflict", body, key=f"#land:{ev.seq}", on=ev.seq, team=ev.team)

    def _merge_tree_with_conflicts(self, old_tip: str, commit: str) -> tuple[str | None, list[str]]:
        p = subprocess.run(
            ["git", "--git-dir", str(self.store_path), "merge-tree", "--write-tree", "--name-only", "--no-messages", old_tip, commit],
            capture_output=True, text=True, env={**os.environ, **GIT_ENV},
        )
        lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        if p.returncode == 0 and lines:
            return lines[0].split()[0], []
        return None, sorted({ln for ln in lines[1:] if not ln.startswith("CONFLICT")})

    def _prepare_land(self, branch: str, commit: str, message: str, author: str) -> tuple[str, Any]:
        with self._branch_locks[branch]:
            old_tip = self.branch_tip(branch)
            if old_tip is None:
                return "conflict", (None, f"unknown branch {branch!r}", [])
            base = run_git(self.store_path, "merge-base", old_tip, commit, check=False)
            if base is None:
                return "conflict", (old_tip, "no common history with branch", [])
            if base == commit:
                return "noop", old_tip
            tree_sha, conflicts = self._merge_tree_with_conflicts(old_tip, commit)
            if tree_sha is None:
                return "conflict", (old_tip, "merge_conflict", conflicts)
            try:
                validate_land_tree(self.store_path, old_tip, tree_sha, self.max_tree_files, self.max_tree_bytes)
            except Refusal as ref:
                return "conflict", (old_tip, f"{ref.kind}: {ref.text}", [])
            fast_forward = base == old_tip and tree_sha == run_git(self.store_path, "rev-parse", f"{commit}^{{tree}}")
            tip = commit if fast_forward else commit_tree(
                self.store_path, tree_sha, [old_tip, commit], message, author=author,
            )
            return "ready", (old_tip, tree_sha, tip)

    def _publish(self, rt: Any, ev: Event, branch: str, commit: str, old: str, tip: str) -> Event | None:
        """Recheck the same land policy after slow checks, then compare-and-swap."""
        with self._branch_locks[branch], rt.lock:
            if self.branch_tip(branch) != old:
                return None
            info = rt.agents[ev.by]
            allowed = info.get("actions")
            if info.get("workspace", "write") != "write" or (allowed is not None and "git.land" not in allowed):
                return self._emit_conflict(rt, ev, branch, commit, old, "unauthorized_action")
            values = {"commit": commit, "branch": branch}
            action = Act(ev.by, "git.land", "a.git.land", ev.key, ev.to, ev.on, ev.team,
                         {**values, "message": ev.body.get("message")}, result=values)
            if refusal := rt.exts.check_action(action, rt.view(viewer_agent=ev.by)):
                return self._emit_conflict(rt, ev, branch, commit, old, refusal.kind)
            ref, key = f"refs/heads/{branch}", f"#land:{ev.seq}"
            if old != tip and run_git(self.store_path, "update-ref", ref, tip, old, check=False) is None:
                return None
            try:
                return self._emit_landed(rt, branch, commit, tip, old, ev.by, key=key, on=ev.seq, team=ev.team)
            except BaseException:
                if old != tip and not rt.log.find_key("git", "git.landed", key):
                    run_git(self.store_path, "update-ref", ref, old, tip)
                raise

    async def land_commit_async(
        self, rt: Any, ev: Event, *, check_tip: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> Event:
        """Publish a pinned direct or scored proposal, checking the actual combined tree."""
        commit, branch = ev.result["commit"], ev.result["branch"]
        message = ev.body.get("message") or f"land {commit[:12]} by {ev.by}"
        async with self._publishing[branch]:
            for kind in ("git.landed", "git.conflict"):
                if prior := rt.log.find_key("git", kind, f"#land:{ev.seq}"):
                    return prior[0]
            for _ in range(5):
                status, data = await asyncio.to_thread(self._prepare_land, branch, commit, message, ev.by)
                if status == "conflict":
                    old, reason, conflicts = data
                    return self._emit_conflict(rt, ev, branch, commit, old, reason, conflicts)
                if status == "noop":
                    old = tip = data
                else:
                    old, tree, tip = data
                    if self.verify_cmd:
                        from swarmory.verifier import verify_cmd_commit
                        result = await verify_cmd_commit(
                            self.store_path, tree, self.verify_cmd, sandbox_kind=self._sandbox_kind,
                            sandbox_cfg=self._sandbox_cfg, task_dir=self._task_dir, timeout=self.verify_timeout,
                        )
                        if not result.ok:
                            return self._emit_conflict(rt, ev, branch, commit, old, "verify_failed",
                                                       verify_output=(result.stdout or result.error or "")[-1000:])
                if check_tip and (reason := await check_tip(tip)):
                    return self._emit_conflict(rt, ev, branch, commit, old, reason)
                if outcome := await asyncio.to_thread(self._publish, rt, ev, branch, commit, old, tip):
                    return outcome
            return self._emit_conflict(rt, ev, branch, commit, self.branch_tip(branch), "cas_contention")

    def apply_event(self, ev: Event) -> None:
        if not self.is_git:
            return
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "git.push":
            agent, sha = body.get("agent") or ev.by, body.get("sha")
            if agent and sha:
                st.pushed_by_agent[agent].add(sha)
                st.commit_author.setdefault(sha, agent)
                st.latest_agent_head[agent] = st.last_push = sha
                st.total_pushes += 1
        elif kind == "git.reset":
            st.branch_tips[body["branch"]] = body["tip"]
            for agent in body["reset_agents"]:
                st.latest_agent_head[agent] = body["tip"]
                st.pushed_by_agent[agent].add(body["tip"])
            st.last_push = None
        elif kind == "git.landed":
            if ev.on is not None:
                self._unsettled_lands.pop(ev.on, None)
            br, tip = body.get("branch", self.default_branch), body.get("tip")
            if tip:
                st.branch_tips[br] = tip
            st.total_lands += 1
            st.lands.append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "branch": br, "commit": body.get("commit"), "tip": tip, "by": body.get("by")})
        elif kind == "git.conflict":
            if ev.on is not None:
                self._unsettled_lands.pop(ev.on, None)
            st.conflicts.append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "branch": body.get("branch"), "commit": body.get("commit"), "by": body.get("by"), "conflicts": list(body.get("conflicts") or ()), "reason": body.get("reason")})
        elif kind == "a.git.land":
            if not ev.result:  # Resolve legacy requests at their original log position.
                commit = self.resolve_agent_commit(ev.by, body.get("commit"), team=ev.team)[0]
                branch = body.get("branch") or self.team_branch(ev.team)
                ev = replace(ev, meta={**ev.meta, "result": {"commit": commit or "", "branch": branch}})
            self._unsettled_lands[ev.seq] = ev

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        for item in events:
            if item.kind == "a.git.land" and (ev := self._unsettled_lands.get(item.seq)):
                try:
                    await self.land_commit_async(_unwrap_rt(srt), ev)
                except Exception as exc:
                    self._emit_conflict(_unwrap_rt(srt), ev, ev.result["branch"], ev.result["commit"], None,
                                        f"merge_error: {exc}")

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if not self.is_git or act.kind != "a.git.land":
            return None
        if view.agent_info(act.by).get("workspace", "write") != "write":
            return Refusal("unauthorized_action", f"agent {act.by!r} has read-only workspace access", 403)
        raw_commit, branch = act.body.get("commit"), act.body.get("branch")
        resolved, err = self.resolve_agent_commit(act.by, raw_commit, team=act.team)
        if err in ("bad_schema", "ambiguous"):
            return commit_error_refusal(err, raw_commit, act.by)
        if branch is not None:
            if not BRANCH_RE.match(branch) or ".." in branch or branch.endswith("/") or branch.endswith(".lock"):
                return Refusal("bad_schema", f"invalid branch name {branch!r}")
            if branch != self.team_branch(act.team):
                return Refusal("cross_team_blocked", f"team {act.team!r} may only land on its own branch", 403)
        if resolved is None:
            return commit_error_refusal(err, raw_commit, act.by)
        act.result.update(commit=resolved, branch=branch or self.team_branch(act.team))
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if not self.is_git:
            return None
        if ev.kind in ("git.push", "a.git.land"):
            return _SILENT
        if ev.kind == "git.reset":
            return RouteDirective(topics=())
        if ev.kind in ("git.landed", "git.conflict"):
            author = ev.body.get("by")
            target = _scope_team(view, ev.team)
            team_agents = set(view.agents) if target is None else {a for a in view.agents if view.team(a) == target}
            return RouteDirective(wake_topics=(), wake_agents=(author,)) if (author and author in team_agents) else _SILENT
        return None

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        if self.mode == "none":
            return ""
        access = str(agent.get("workspace") or "write")
        if self.mode == "shared":
            if access == "read":
                return "## Shared Workspace\n\n- You have read-only access to the shared working directory. Inspect files without modifying them."
            return "## Shared Workspace\n\n- You are working directly in a shared directory with teammates. Coordinate edits in chat before touching the same file."
        name = str(agent["name"])
        team = str(agent.get("team", "default"))
        branch = str(agent.get("branch") or self.team_branch(team))
        allowed = set(agent["actions"]) if agent.get("actions") is not None else None
        lines = [
            "## Git Workflow",
            "",
            "- Inspect branch tips, agent heads, and recent lands: `swarmory read git`.",
            "- The only git remote is `origin`, authenticated automatically by Swarmory's credential helper.",
            f"- Sync latest commits: `git pull --rebase origin {branch}`",
        ]
        if access != "write":
            lines.append("- You have read-only workspace access (clone/fetch/pull only; `git push` and `git.land` are disabled).")
            return "\n".join(lines)
        lines += [
            "- Commit focused changes (stage files by name; never commit build caches, scratch outputs, or secrets).",
            f"- Push your work to your personal ref: `git push origin HEAD:refs/agents/{name}/head`",
        ]
        if allowed is None or "git.land" in allowed:
            lines.append(
                f'- Land onto `{branch}`: `swarmory act git.land [--commit <sha|HEAD>] [--branch {branch}] [--message "Summary"]` '
                "(`--commit` defaults to your latest pushed commit or `HEAD`)."
            )
        lines.append("- If `git pull --rebase` hits a conflict, resolve it, `git add <files>`, `git rebase --continue`, re-run checks, and push again.")
        return "\n".join(lines)

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        if not self.is_git:
            return None
        tip = state.get("tip")
        br = state.get("branch") or self.default_branch
        lands = state.get("total_lands", 0)
        if not tip and not lands:
            return None
        return f"git: {br}@{(tip or '')[:8]} ({lands} lands)"

    async def on_start(self, rt: Any) -> None:
        if not self.is_git:
            return
        sync_rt = _unwrap_rt(rt)
        self._sync_rt = sync_rt
        folder = Path(getattr(rt, "folder", sync_rt.folder))
        config = getattr(rt, "config", sync_rt.config) or {}
        seed = self.seed_path or (Path(config["seed_path"]) if config.get("seed_path") else None)
        bundle = self.seed_bundle_path or (Path(config["seed_bundle_path"]) if config.get("seed_bundle_path") else None)
        teams_cfg = config.get("teams") or [{"name": t} for t in sorted(sync_rt.teams)]
        self._sandbox_kind = str(config.get("sandbox_kind") or ("modal" if os.environ.get("SWARMORY_MODAL_APP") else "local"))
        self._sandbox_cfg = dict(config["sandbox"]) if isinstance(config.get("sandbox"), dict) else None
        self._task_dir = Path(config["task_dir"]).resolve() if config.get("task_dir") else None
        await asyncio.to_thread(self.init_store, folder, seed_path=seed, bundle_path=bundle, teams=teams_cfg)
        sync_rt.bind_service_loop(asyncio.get_running_loop(), rt)
        self._http_sem = asyncio.Semaphore(self.http_concurrency)
        await self.on_commit(list(self._unsettled_lands.values()), rt)

    async def drain(self) -> None:
        if self._sync_rt is not None:
            await self._sync_rt.flush_commits()

    async def on_stop(self, rt: Any, reason: str) -> None:
        await self.drain()

    def _check_push_rate(self, agent: str) -> bool:
        now, dq = time.monotonic(), self._push_times[agent]
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= self.max_pushes_per_minute:
            return False
        dq.append(now)
        return True

    def http_routes(self, rt: Any) -> list[Any]:
        if not self.is_git:
            return []
        from starlette.requests import Request
        from starlette.responses import FileResponse, JSONResponse, Response
        from starlette.routing import Route

        sync_rt = _unwrap_rt(rt)

        def _auth_git_agent(request: Request) -> dict[str, Any]:
            auth = request.headers.get("authorization") or ""
            if not auth:
                raise Refusal("auth_required", "authentication required", 401)
            if auth.lower().startswith("basic "):
                try:
                    user, _, token = base64.b64decode(auth[6:].strip()).decode("utf-8").partition(":")
                except Exception as exc:
                    raise Refusal("stale_token", "invalid basic auth", 403) from exc
                info = sync_rt.verify_agent_token(token)
                if user and user != info["name"]:
                    raise Refusal("stale_token", "mismatched basic auth user", 403)
                return info
            return rt.auth_agent(request)

        def _auth_err(ref: Refusal) -> Response:
            hdrs = {"WWW-Authenticate": 'Basic realm="swarmory"'} if ref.status == 401 else None
            return JSONResponse({"error": ref.kind, "text": ref.text}, status_code=ref.status, headers=hdrs)

        async def handle_seed_bundle(request: Request) -> Response:
            try:
                _auth_git_agent(request)
            except Refusal as ref:
                return _auth_err(ref)
            if self._seed_bundle is None or not self._seed_bundle.exists():
                return JSONResponse({"error": "not_found", "text": "seed.bundle not available"}, status_code=404)
            return FileResponse(str(self._seed_bundle), media_type="application/octet-stream", filename="seed.bundle")

        async def handle_git_http(request: Request) -> Response:
            try:
                agent_info = _auth_git_agent(request)
            except Refusal as ref:
                return _auth_err(ref)
            agent, team = agent_info["name"], agent_info["team"]
            rest = "/" + request.path_params["path"].lstrip("/")
            if rest not in GIT_PATHS:
                return JSONResponse({"error": "not_found", "text": f"disallowed git path {rest}"}, status_code=404)
            query, method = request.url.query, request.method.upper()
            svc = parse_qs(query).get("service")
            if (rest == "/info/refs" and (method != "GET" or not svc or len(svc) != 1 or svc[0] not in GIT_SERVICES)) or (rest != "/info/refs" and method != "POST"):
                return JSONResponse({"error": "unauthorized_action", "text": "disallowed git request"}, status_code=403)
            is_push = rest == "/git-receive-pack"
            is_receive = is_push or (rest == "/info/refs" and bool(svc) and svc[0] == "git-receive-pack")
            if is_receive and sync_rt.ended:
                return JSONResponse({"error": "run_ended", "text": "run is stopping"}, status_code=409)
            if is_receive and agent_info.get("workspace", "write") != "write":
                return JSONResponse({"error": "unauthorized_action", "text": f"agent {agent!r} has read-only workspace access"}, status_code=403)
            if is_push:
                if not self._check_push_rate(agent):
                    return JSONResponse({"error": "rate_limited", "text": "push rate limit exceeded"}, status_code=429)
                cl_hdr = request.headers.get("content-length")
                if self.max_push_bytes > 0 and cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > self.max_push_bytes:
                    return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
            sem = self._http_sem or asyncio.Semaphore(self.http_concurrency)
            async with sem:
                if is_push:
                    async with self._pushing[agent]:
                        try:
                            _auth_git_agent(request)
                        except Refusal as ref:
                            return _auth_err(ref)
                        if sync_rt.ended:
                            return JSONResponse({"error": "run_ended", "text": "run is stopping"}, status_code=409)
                        return await self._serve_git_backend(request, sync_rt, agent, team, rest, query, True)
                return await self._serve_git_backend(request, sync_rt, agent, team, rest, query, False)

        return [
            Route("/seed.bundle", handle_seed_bundle, methods=["GET"]),
            Route("/git/{path:path}", handle_git_http, methods=["GET", "POST"]),
        ]

    def _hide_refs_args(self, sync_rt: Any, agent: str, team: str) -> list[str]:
        """Build `-c uploadpack.hideRefs=...` / `-c receive.hideRefs=...` flags to isolate multi-team refs."""
        team_br = self.team_branch(team)
        multi_team = len(sync_rt.teams) > 1 or len(self._team_branches) > 1
        args: list[str] = []
        if multi_team:
            teammates = sorted(a for a, info in sync_rt.agents.items() if info.get("team") == team)
            if team_br != self.default_branch:
                args += ["-c", "uploadpack.hideRefs=HEAD"]
            args += ["-c", "uploadpack.hideRefs=refs/", "-c", f"uploadpack.hideRefs=!refs/heads/{team_br}"]
            for tm_ag in teammates:
                args += ["-c", f"uploadpack.hideRefs=!refs/agents/{tm_ag}/head"]
            args += ["-c", "receive.hideRefs=refs/", "-c", f"receive.hideRefs=!refs/agents/{agent}/head"]
        else:
            args += ["-c", "uploadpack.hideRefs=refs/seed"]
        return args

    async def _serve_git_backend(
        self, request: Any, sync_rt: Any, agent: str, team: str, rest: str, query: str, is_push: bool,
    ) -> Any:
        from starlette.responses import JSONResponse, Response

        repo_dir = self.store_path
        project_root, path_info = repo_dir.parent, f"/{repo_dir.name}{rest}"

        push_out_path = ""
        if is_push:
            session = sync_rt.sessions[agent]
            fd, push_out_path = tempfile.mkstemp(prefix=f"sw-push-{agent}-", suffix=".json")
            os.close(fd)

        try:
            cl = request.headers.get("content-length")
            buffered_body: bytes | None = None
            if not cl and request.method.upper() == "POST":
                chunks = bytearray()
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    if is_push and self.max_push_bytes > 0 and len(chunks) + len(chunk) > self.max_push_bytes:
                        return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
                    chunks.extend(chunk)
                buffered_body, cl = bytes(chunks), str(len(chunks))

            git_cmd = ["git"]
            for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))):
                git_cmd += ["-c", f"{k}={v}"]
            git_cmd += self._hide_refs_args(sync_rt, agent, team)
            git_cmd.append("http-backend")

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                **GIT_ENV,
                "GIT_PROJECT_ROOT": str(project_root),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": path_info,
                "REQUEST_METHOD": request.method.upper(),
                "QUERY_STRING": query,
                "CONTENT_TYPE": request.headers.get("content-type", ""),
                "REMOTE_USER": agent,
                "REMOTE_ADDR": "127.0.0.1",
                "SWARMORY_AGENT": agent,
                "SWARMORY_MAX_UNCOMPRESSED": str(self.max_uncompressed_bytes),
                "SWARMORY_PUSH_OUT": push_out_path,
            }
            if cl:
                env["CONTENT_LENGTH"] = cl
            if ce := request.headers.get("content-encoding"):
                env["HTTP_CONTENT_ENCODING"] = ce
            if gp := request.headers.get("git-protocol"):
                env["HTTP_GIT_PROTOCOL"] = gp

            proc = await asyncio.create_subprocess_exec(
                *git_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            stderr_task = asyncio.create_task(proc.stderr.read())
            too_large, stream_err, streamed = False, None, 0
            try:
                try:
                    if buffered_body is not None:
                        streamed = len(buffered_body)
                        if buffered_body:
                            proc.stdin.write(buffered_body)
                            await proc.stdin.drain()
                    else:
                        async for chunk in request.stream():
                            if not chunk:
                                continue
                            streamed += len(chunk)
                            if is_push and self.max_push_bytes > 0 and streamed > self.max_push_bytes:
                                too_large = True
                                proc.kill()
                                break
                            proc.stdin.write(chunk)
                            await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as exc:
                    stream_err = exc
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                finally:
                    with contextlib.suppress(Exception):
                        proc.stdin.close()

                if stream_err is not None or too_large:
                    await proc.wait()
                    if too_large:
                        return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
                    return JSONResponse({"error": "stream_error", "text": f"git request stream failed: {stream_err}"}, status_code=400)

                headers: dict[str, str] = {}
                while (raw_line := await proc.stdout.readline()) not in (b"", b"\r\n", b"\n"):
                    if b":" in raw_line:
                        k, v = raw_line.decode("latin-1").split(":", 1)
                        headers[k.strip()] = v.strip()
                status = int(headers.pop("Status", "200").split()[0])
                body = await proc.stdout.read()
                await stderr_task
                rc = await proc.wait()
            finally:
                if not stderr_task.done():
                    stderr_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await stderr_task

            if is_push and push_out_path and rc == 0:
                pfile = Path(push_out_path)
                if pfile.exists() and pfile.stat().st_size > 0:
                    rec = json.loads(pfile.read_text(encoding="utf-8"))
                    # pre-receive can succeed and the ref update still fail.
                    with sync_rt.lock:
                        if self._agent_head(agent) == rec["sha"]:
                            before = {} if rec["old_sha"] == "0" * 40 else {rec["ref"]: rec["old_sha"]}
                            after = {rec["ref"]: rec["sha"]}
                            if session != sync_rt.sessions[agent]:
                                self._update_refs(repo_dir, after, before)
                                return JSONResponse({"error": "stale_token"}, status_code=403)
                            seq = sync_rt.log.last_seq()
                            try:
                                self.record_push(sync_rt, agent, rec["sha"], rec["ref"], rec.get("bytes") or streamed)
                            except BaseException:
                                if sync_rt.log.last_seq() == seq:
                                    self._update_refs(repo_dir, after, before)
                                raise

            return Response(content=body, status_code=(500 if not headers and rc != 0 else status), headers=headers)
        finally:
            if push_out_path:
                Path(push_out_path).unlink(missing_ok=True)

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        if not self.is_git:
            return {} if self.mode == "none" else {"mode": self.mode, "seed_path": str(self.seed_path) if self.seed_path else None}
        target_team = _scope_team(view, params.get("team"))
        teams = [] if target_team is not None else sorted((set(self._teams) | set(view.teams)) - {"_global"})
        if target_team is None and len(teams) == 1:
            target_team = teams[0]
        compact = bool(params.get("compact"))
        if target_team is not None:
            return self._snapshot_team(target_team, compact)
        return {"mode": self.mode, "teams": {t: self._snapshot_team(t, compact) for t in teams}}

    def _snapshot_team(self, team: str, compact: bool) -> dict[str, Any]:
        st, br = self._team(team), self.team_branch(team)
        out: dict[str, Any] = {
            "mode": self.mode,
            "team": team,
            "branch": br,
            "tip": st.branch_tips.get(br) or self.branch_tip(br),
            "total_pushes": st.total_pushes,
            "total_lands": st.total_lands,
            "recent_lands": list(st.lands)[-5 if compact else -20:],
        }
        if not compact:
            out["agent_heads"] = dict(st.latest_agent_head)
            out["recent_conflicts"] = list(st.conflicts)[-20:]
        return out

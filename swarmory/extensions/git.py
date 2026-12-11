"""Git ServiceExtension: shared bare store.git, seed.bundle, 1 ref/agent, isolated team views, bare merge-tree git.land."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict, deque
from collections.abc import Iterable
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable
import unicodedata
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RunView
from swarmory.extensions.view import TeamScopedExtension, schedule_on_loop, unwrap_runtime
from swarmory.paths import check_collisions, check_mode, check_path, in_paths

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
SHORT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\Z")
GIT_PATHS = frozenset({"/info/refs", "/git-upload-pack", "/git-receive-pack"})
GIT_SERVICES = frozenset({"git-upload-pack", "git-receive-pack"})
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
COMMIT_DATE = "1700000000 +0000"

GIT_BARE_CONFIG = (
    ("gc.auto", "0"), ("gc.pruneExpire", "never"), ("receive.unpackLimit", "1"),
    ("http.receivepack", "true"), ("http.getanyfile", "false"),
    ("uploadpack.allowAnySHA1InWant", "false"), ("uploadpack.allowReachableSHA1InWant", "false"),
    ("transfer.fsckObjects", "true"), ("receive.fsckObjects", "true"),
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
store = os.environ.get("SWARMORY_STORE", "")
if os.environ.get("SWARMORY_TEAM_VIEW", "") == "1" and store:
    revs = (f"{new}\n" + (f"^{old}\n" if old != ZERO else "")).encode()
    pk = subprocess.run(["git", "pack-objects", "--revs", "--stdout"], input=revs,
                        env={**os.environ, **git_iso}, capture_output=True, check=True).stdout
    senv = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **git_iso}
    subprocess.run(["git", "--git-dir", store, "unpack-objects", "-q"], input=pk, env=senv, check=True)
    subprocess.run(["git", "--git-dir", store, "update-ref", allowed_ref, new], env=senv, check=True)
out_file = os.environ.get("SWARMORY_PUSH_OUT", "")
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump({"agent": user, "ref": ref, "sha": new, "old_sha": old, "bytes": total_bytes}, fh)
"""


def run_git(
    repo: Path,
    *args: str,
    input: bytes | str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    text: bool = True,
) -> Any:
    p = subprocess.run(
        ["git", "--git-dir", str(repo), *args],
        input=input, capture_output=True, text=text,
        env={**os.environ, **GIT_ENV, **(env or {})},
    )
    if check and p.returncode != 0:
        err = p.stderr if text else p.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)}: {err.strip()}")
    return (p.stdout.strip() if text else p.stdout) if p.returncode == 0 else None


def commit_error_refusal(err: str | None, raw_commit: str | None, agent: str) -> Refusal:
    """Translate `resolve_agent_commit` error codes into standard Refusals."""
    if err == "bad_schema":
        return Refusal("bad_schema", "commit must be a 7-40 char hex SHA, HEAD, or omitted")
    if err == "ambiguous":
        return Refusal("bad_schema", f"short commit {raw_commit!r} is ambiguous; pass full 40-char SHA")
    label = str(raw_commit)[:12] if raw_commit else "HEAD"
    return Refusal("not_pushed", f"commit {label} was not pushed by agent {agent!r}")


def ls_tree_entries(repo: Path, tree_ish: str) -> list[tuple[str, str, int, str]]:
    raw = run_git(repo, "ls-tree", "-r", "-z", "-l", tree_ish, text=False, check=True) or b""
    out: list[tuple[str, str, int, str]] = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        meta, _, pbytes = item.partition(b"\t")
        parts = meta.decode("ascii").split()
        out.append((parts[0], parts[2], int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0, pbytes.decode("utf-8", errors="surrogateescape")))
    return out


def _check_tree_caps(items: list[tuple[str, str, int, str]], max_files: int, max_bytes: int) -> int:
    if max_files > 0 and len(items) > max_files:
        raise Refusal("too_large", f"tree exceeds max_tree_files ({max_files})")
    total = 0
    for _, _, size, _ in items:
        total += size
        if max_bytes > 0 and total > max_bytes:
            raise Refusal("too_large", f"tree exceeds max_tree_bytes ({max_bytes})")
    return total


def validate_tree_entries(
    repo: Path,
    tree_ish: str,
    max_files: int,
    max_bytes: int,
    frozen: list[str] | tuple[str, ...] = (),
) -> tuple[dict[str, tuple[str, str, int]], int]:
    """Shared pre-extraction tree validator (modes, paths, collisions, optional file/byte caps, non-frozen byte size)."""
    items = ls_tree_entries(repo, tree_ish)
    total = _check_tree_caps(items, max_files, max_bytes)
    non_frozen, by_path = 0, {}
    ff = [f.casefold() for f in frozen]
    for mode, sha, size, path in items:
        check_mode(mode)
        check_path(path)
        by_path[path] = (mode, sha, size)
        if not ff or not in_paths(path.casefold(), ff):
            non_frozen += size
    check_collisions(by_path)
    return by_path, (non_frozen if ff else total)


def _validate_land_tree(repo: Path, old_tip: str, tree_sha: str, max_files: int, max_bytes: int) -> None:
    """Validate modes/paths/collisions on entries added or modified relative to old_tip, plus whole-tree caps."""
    raw = run_git(repo, "diff-tree", "-r", "-z", "--no-renames", old_tip, tree_sha, text=False, check=True) or b""
    parts = raw.split(b"\x00")
    changed: list[str] = []
    for i in range(0, len(parts) - 1, 2):
        meta, path_b = parts[i], parts[i + 1]
        if not meta:
            continue
        fields = meta.decode("ascii").lstrip(":").split()
        if len(fields) < 5 or fields[4] == "D" or fields[1] == "000000":
            continue
        path = path_b.decode("utf-8", errors="surrogateescape")
        check_mode(fields[1])
        check_path(path)
        changed.append(path)
    if changed or max_files > 0 or max_bytes > 0:
        items = ls_tree_entries(repo, tree_sha)
        if changed:
            check_collisions(changed)
            changed_norm = {unicodedata.normalize("NFC", p).casefold(): p for p in changed}
            for _, _, _, path in items:
                norm = unicodedata.normalize("NFC", path).casefold()
                if norm in changed_norm and changed_norm[norm] != path:
                    raise Refusal("path_collision", f"colliding paths: {path} and {changed_norm[norm]}")
        _check_tree_caps(items, max_files, max_bytes)


def build_tree(repo: Path, entries: dict[str, tuple[str, str, int]]) -> str:
    idx = repo / f"tmp-{threading.get_ident()}-{time.monotonic_ns()}.index"
    try:
        lines = "".join(f"{m} {s}\t{p}\n" for p, (m, s, _) in sorted(entries.items()))
        run_git(repo, "update-index", "--index-info", input=lines, env={"GIT_INDEX_FILE": str(idx)})
        return str(run_git(repo, "write-tree", env={"GIT_INDEX_FILE": str(idx)}))
    finally:
        idx.unlink(missing_ok=True)


def commit_tree(repo: Path, tree: str, parents: list[str], message: str, author: str = "swarmory") -> str:
    env = {
        "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": f"{author}@swarmory", "GIT_AUTHOR_DATE": COMMIT_DATE,
        "GIT_COMMITTER_NAME": "swarmory", "GIT_COMMITTER_EMAIL": "swarmory@local", "GIT_COMMITTER_DATE": COMMIT_DATE,
    }
    args = ["commit-tree", tree, *[x for p in parents for x in ("-p", p)], "-m", message]
    return str(run_git(repo, *args, env=env))


def extract_tree_to_dir(repo: Path, tree_ish: str, dest: Path, *, paths: Iterable[str] | None = None) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "--git-dir", str(repo), "archive", "--format=tar", tree_ish]
    if paths:
        cmd.extend(["--", *paths])
    with tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE, stderr=err_f, env={**os.environ, **GIT_ENV},
        )
        assert proc.stdout is not None
        tar_exc: Exception | None = None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                tf.extractall(dest, filter="data")
        except Exception as exc:
            tar_exc = exc
        finally:
            proc.stdout.close()
            rc = proc.wait()
        if rc != 0:
            err_f.seek(0)
            raise RuntimeError(f"git archive {tree_ish}: {err_f.read().decode(errors='replace').strip()}")
        if tar_exc is not None:
            raise tar_exc


def _sandbox_verify_tree(
    repo: Path,
    tree_sha: str,
    cmd: list[str],
    timeout: float,
    *,
    sandbox_kind: str = "local",
    sandbox_cfg: dict[str, Any] | None = None,
    task_dir: Path | None = None,
) -> tuple[bool, str]:
    from swarmory.sandboxes import make_sandbox
    from swarmory.verifier import verify_cmd_commit

    sb = make_sandbox(sandbox_kind, sandbox_cfg=sandbox_cfg, **({"task_dir": task_dir} if task_dir is not None else {})) if sandbox_kind != "local" else make_sandbox("local")
    try:
        res = asyncio.run(verify_cmd_commit(repo, tree_sha, cmd, sandbox=sb, timeout=timeout))
        return res.ok, (res.stdout or res.error or "")[-1000:]
    finally:
        if callable(getattr(sb, "close", None)):
            sb.close()


class _TeamGitState:
    def __init__(self) -> None:
        self.pushed_by_agent: dict[str, set[str]] = defaultdict(set)
        self.commit_author: dict[str, str] = {}
        self.latest_agent_head: dict[str, str] = {}
        self.branch_tips: dict[str, str] = {}
        self.lands: deque[dict[str, Any]] = deque(maxlen=100)
        self.conflicts: deque[dict[str, Any]] = deque(maxlen=50)
        self.total_pushes: int = 0
        self.total_lands: int = 0


class GitExtension(TeamScopedExtension[_TeamGitState]):
    """ServiceExtension owning bare store.git, seed.bundle, isolated team views, HTTP routes, and bare merge-tree git.land."""

    name = "git"
    needs: tuple[str, ...] = ()

    def __init__(
        self,
        seed_path: str | Path | None = None,
        default_branch: str = "main",
        max_push_bytes: int = 16 * 1024 * 1024,
        max_uncompressed_bytes: int = 0,
        max_pushes_per_minute: int = 30,
        max_tree_files: int = 0,
        max_tree_bytes: int = 0,
        http_concurrency: int = 16,
        verify_cmd: list[str] | tuple[str, ...] | None = None,
        verify_timeout: float = 60.0,
        verify_fn: Callable[[Path, str, list[str], float], tuple[bool, str]] | None = None,
    ) -> None:
        super().__init__(_TeamGitState)
        self.seed_path = Path(seed_path) if seed_path else None
        self.default_branch = str(default_branch)
        self.max_push_bytes = int(max_push_bytes)
        self.max_uncompressed_bytes = int(max_uncompressed_bytes)
        self.max_pushes_per_minute = max(1, int(max_pushes_per_minute))
        self.max_tree_files = int(max_tree_files)
        self.max_tree_bytes = int(max_tree_bytes)
        self.http_concurrency = max(1, int(http_concurrency))
        self.verify_cmd = list(verify_cmd) if verify_cmd else None
        self.verify_timeout = float(verify_timeout)
        self.verify_fn = verify_fn or _sandbox_verify_tree
        self.actions = {"git.land": {"commit": ("opt", ("str", 40)), "branch": ("opt", ("str", 64)), "message": ("opt", ("str", 512))}}

        self._push_times: dict[str, deque[float]] = defaultdict(deque)
        self._branch_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._view_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._synced_views: dict[str, set[str]] = defaultdict(set)
        self._folder: Path | None = None
        self._store_path: Path | None = None
        self._views_dir: Path | None = None
        self._seed_bundle: Path | None = None
        self._isolated: bool = False
        self._team_branches: dict[str, str] = {}
        self._http_sem: asyncio.Semaphore | None = None
        self._land_queue: asyncio.Queue[Event] | None = None
        self._land_worker_task: asyncio.Task[Any] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_lands: deque[Event] = deque()
        self._settled_land_seqs: set[int] = set()
        self._pinned_land_commits: dict[int, str] = {}
        self._sandbox_kind: str = "local"
        self._sandbox_cfg: dict[str, Any] | None = None
        self._task_dir: Path | None = None

    @property
    def store_path(self) -> Path:
        if self._store_path is None:
            raise RuntimeError("git store has not been initialized yet")
        return self._store_path

    @property
    def maybe_store_path(self) -> Path | None:
        return self._store_path

    @property
    def isolated(self) -> bool:
        return self._isolated

    def team_branch(self, team: str | None) -> str:
        if team and team in self._team_branches:
            return self._team_branches[team]
        return team if (self._isolated and team and team != "default") else self.default_branch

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
        if any(sha in st.pushed_by_agent.get(agent, ()) for st in self._team_states(team)):
            return True
        return self._agent_head(agent) == sha

    def resolve_agent_commit(
        self,
        agent: str,
        raw_commit: str | None,
        team: str | None = None,
        *,
        fallback_to_branch: bool = False,
    ) -> tuple[str | None, str | None]:
        """Resolve omitted/HEAD/short-SHA commit pushed by agent (or branch/seed if `fallback_to_branch`)."""
        states = self._team_states(team)
        c = (raw_commit or "").strip()
        if not c or c.upper() == "HEAD":
            for st in states:
                if head := st.latest_agent_head.get(agent):
                    return head, None
            if head := self._agent_head(agent):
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
            if (head := self._agent_head(agent)) and head.startswith(cl):
                matches.add(head)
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
        self,
        folder: Path,
        *,
        seed_path: Path | None = None,
        bundle_path: Path | None = None,
        teams: list[dict[str, Any]] | tuple[str, ...] = (),
        isolated: bool = False,
    ) -> str:
        self._folder = Path(folder)
        self._store_path = self._folder / "store.git"
        self._views_dir = self._folder / "views"
        self._seed_bundle = self._folder / "seed.bundle"
        self._isolated = bool(isolated)

        branches = [self.default_branch]
        for t in teams:
            tname = t["name"] if isinstance(t, dict) else str(t)
            branch = (t.get("branch") if isinstance(t, dict) else None) or (
                tname if (self._isolated and tname != "default") else self.default_branch
            )
            self._team_branches[tname] = branch
            if branch not in branches:
                branches.append(branch)

        if not self._store_path.exists():
            self._init_bare_repo(self._store_path)
            bpath = Path(bundle_path) if bundle_path else None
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
        for br in branches:
            if self.branch_tip(br) is None:
                run_git(self._store_path, "update-ref", f"refs/heads/{br}", seed_commit)
        run_git(self._store_path, "symbolic-ref", "HEAD", f"refs/heads/{self.default_branch}")
        if not self._seed_bundle.exists():
            bundle_refs = [f"refs/heads/{self.default_branch}"] if self._isolated else [f"refs/heads/{br}" for br in branches]
            run_git(self._store_path, "bundle", "create", str(self._seed_bundle), "HEAD", *bundle_refs)
        for tname, br in self._team_branches.items():
            if tip := self.branch_tip(br):
                self._team(tname).branch_tips[br] = tip
            if self._isolated:
                self.sync_team_view(tname)
        return seed_commit

    def team_view_path(self, team: str) -> Path:
        assert self._views_dir is not None
        return self._views_dir / f"{team}.git"

    def sync_team_view(self, team: str) -> Path:
        assert self._views_dir is not None and self._store_path is not None
        vp, branch = self.team_view_path(team), self.team_branch(team)
        with self._view_locks[team]:
            if not vp.exists():
                self._init_bare_repo(vp)
                self._synced_views[team].clear()
            visible_refs: dict[str, str] = {}
            if tip := self.branch_tip(branch):
                visible_refs[f"refs/heads/{branch}"] = tip
                if branch != self.default_branch:
                    visible_refs[f"refs/heads/{self.default_branch}"] = tip
            for agent, sha in self._team(team).latest_agent_head.items():
                visible_refs[f"refs/agents/{agent}/head"] = sha

            synced = self._synced_views[team]
            if missing := [s for s in dict.fromkeys(visible_refs.values()) if s and s not in synced]:
                revs = ("\n".join(missing + [f"^{h}" for h in synced]) + "\n").encode("utf-8")
                pack = run_git(self._store_path, "pack-objects", "--revs", "--stdout", input=revs, text=False)
                run_git(vp, "unpack-objects", "-q", input=pack, text=False)
                synced.update(missing)

            cur = dict(
                ln.split(" ", 1)
                for ln in (run_git(vp, "for-each-ref", "--format=%(refname) %(objectname)", check=False) or "").splitlines()
                if " " in ln
            )
            cmds = [f"update {r} {s}" for r, s in visible_refs.items() if cur.get(r) != s] + [
                f"delete {r}" for r in cur if r not in visible_refs
            ]
            if cmds:
                run_git(vp, "update-ref", "--stdin", input="\n".join(cmds) + "\n")
            head_ref = f"refs/heads/{branch}" if f"refs/heads/{branch}" in visible_refs else f"refs/heads/{self.default_branch}"
            run_git(vp, "symbolic-ref", "HEAD", head_ref)
        return vp

    def advance_branch(self, branch: str, new_sha: str, old_sha: str | None = None, team: str | None = None) -> str:
        with self._branch_locks[branch]:
            run_git(self.store_path, "update-ref", f"refs/heads/{branch}", new_sha, *([old_sha] if old_sha is not None else ()))
        if team:
            self._team(team).branch_tips[branch] = new_sha
        if self._isolated and team:
            self.sync_team_view(team)
        return new_sha

    def set_branch_tip(self, branch: str, new_sha: str, *, team: str | None = None, reset_agent_heads: bool = False) -> str:
        """Force-point `refs/heads/<branch>` (and optionally team agent heads) to `new_sha` under lock and sync view."""
        if not SHA_RE.match(new_sha) or self._rev_parse(new_sha) is None:
            raise ValueError(f"unknown commit {new_sha!r}")
        with self._branch_locks[branch]:
            run_git(self.store_path, "update-ref", f"refs/heads/{branch}", new_sha)
            if team and reset_agent_heads:
                st = self._team(team)
                for ag in list(st.latest_agent_head):
                    run_git(self.store_path, "update-ref", f"refs/agents/{ag}/head", new_sha)
                    st.latest_agent_head[ag] = new_sha
                    st.pushed_by_agent[ag].add(new_sha)
        if team:
            self._team(team).branch_tips[branch] = new_sha
        if self._isolated and team:
            self.sync_team_view(team)
        return new_sha

    def record_push(self, rt: Any, agent: str, sha: str, ref: str, nbytes: int = 0) -> Event:
        team = rt.agents.get(agent, {}).get("team", "default")
        return rt.append("git", "git.push", {"agent": agent, "sha": sha, "ref": ref, "bytes": int(nbytes)}, key=f"#push:{agent}:{sha}", team=team)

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

    def land_commit_sync(self, rt: Any, ev: Event) -> Event:
        raw_commit = ev.body.get("commit")
        commit = self._pinned_land_commits.pop(ev.seq, None) or self.resolve_agent_commit(ev.by, raw_commit, team=ev.team)[0] or str(raw_commit or "")
        branch = ev.body.get("branch") or self.team_branch(ev.team)
        message = ev.body.get("message") or f"land {commit[:12]} by {ev.by}"
        if not SHA_RE.match(commit):
            return self._emit_conflict(rt, ev, branch, commit, self.branch_tip(branch), f"unresolved commit {raw_commit!r}")

        for _ in range(5):
            with self._branch_locks[branch]:
                old_tip = self.branch_tip(branch)
                if old_tip is None:
                    return self._emit_conflict(rt, ev, branch, commit, None, f"unknown branch {branch!r}")
                if old_tip == commit:
                    return rt.append("git", "git.landed", {"branch": branch, "commit": commit, "tip": old_tip, "old_tip": old_tip, "by": ev.by}, key=f"#land:{ev.seq}", on=ev.seq, team=ev.team)
                base = run_git(self.store_path, "merge-base", old_tip, commit, check=False)
                if base is None:
                    return self._emit_conflict(rt, ev, branch, commit, old_tip, "no common history with branch")
                tree_sha, conflicts = self._merge_tree_with_conflicts(old_tip, commit)
                if tree_sha is None:
                    return self._emit_conflict(rt, ev, branch, commit, old_tip, "merge_conflict", conflicts)
                try:
                    _validate_land_tree(self.store_path, old_tip, tree_sha, self.max_tree_files, self.max_tree_bytes)
                except Refusal as ref:
                    return self._emit_conflict(rt, ev, branch, commit, old_tip, f"{ref.kind}: {ref.text}")

            if self.verify_cmd:
                if self.verify_fn is _sandbox_verify_tree:
                    ok, verify_out = _sandbox_verify_tree(
                        self.store_path, tree_sha, self.verify_cmd, self.verify_timeout,
                        sandbox_kind=self._sandbox_kind, sandbox_cfg=self._sandbox_cfg, task_dir=self._task_dir,
                    )
                else:
                    ok, verify_out = self.verify_fn(self.store_path, tree_sha, self.verify_cmd, self.verify_timeout)
                if not ok:
                    return self._emit_conflict(rt, ev, branch, commit, old_tip, "verify_failed", verify_output=verify_out)

            with self._branch_locks[branch]:
                if self.branch_tip(branch) != old_tip:
                    continue
                cand_tree = run_git(self.store_path, "rev-parse", f"{commit}^{{tree}}")
                new_sha = commit if (base == old_tip and tree_sha == cand_tree) else commit_tree(self.store_path, tree_sha, [old_tip, commit], message, author=ev.by)
                if run_git(self.store_path, "update-ref", f"refs/heads/{branch}", new_sha, old_tip, check=False) is None:
                    continue

            if self._isolated and ev.team:
                self.sync_team_view(ev.team)
            return rt.append("git", "git.landed", {"branch": branch, "commit": commit, "tip": new_sha, "old_tip": old_tip, "by": ev.by}, key=f"#land:{ev.seq}", on=ev.seq, team=ev.team)

        return self._emit_conflict(rt, ev, branch, commit, self.branch_tip(branch), "cas_contention")

    def apply_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "git.push":
            agent, sha = body.get("agent") or ev.by, body.get("sha")
            if agent and sha:
                st.pushed_by_agent[agent].add(sha)
                st.commit_author.setdefault(sha, agent)
                st.latest_agent_head[agent] = sha
                st.total_pushes += 1
        elif kind == "git.landed":
            if ev.on is not None:
                self._settled_land_seqs.add(ev.on)
            br, tip = body.get("branch", self.default_branch), body.get("tip")
            if tip:
                st.branch_tips[br] = tip
            st.total_lands += 1
            st.lands.append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "branch": br, "commit": body.get("commit"), "tip": tip, "by": body.get("by")})
        elif kind == "git.conflict":
            if ev.on is not None:
                self._settled_land_seqs.add(ev.on)
            st.conflicts.append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "branch": body.get("branch"), "commit": body.get("commit"), "by": body.get("by"), "conflicts": list(body.get("conflicts") or ()), "reason": body.get("reason")})
        elif kind == "a.git.land":
            if pinned := self.resolve_agent_commit(ev.by, body.get("commit"), team=ev.team)[0]:
                self._pinned_land_commits[ev.seq] = pinned
            if not (self._land_queue is not None and schedule_on_loop(self._loop, self._land_queue.put_nowait, ev)):
                self._pending_lands.append(ev)

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.git.land":
            return None
        if view.agent_info(act.by).get("read_only"):
            return Refusal("unauthorized_action", "read-only agent cannot land commits", 403)
        raw_commit, branch = act.body.get("commit"), act.body.get("branch")
        resolved, err = self.resolve_agent_commit(act.by, raw_commit, team=act.team)
        if err in ("bad_schema", "ambiguous"):
            return commit_error_refusal(err, raw_commit, act.by)
        if branch is not None:
            if not BRANCH_RE.match(branch) or ".." in branch or branch.endswith("/") or branch.endswith(".lock"):
                return Refusal("bad_schema", f"invalid branch name {branch!r}")
            if self._isolated and branch != self.team_branch(act.team):
                return Refusal("cross_team_blocked", f"team {act.team!r} may only land on its own branch", 403)
        if resolved is None:
            return commit_error_refusal(err, raw_commit, act.by)
        return None

    async def on_start(self, rt: Any) -> None:
        sync_rt = unwrap_runtime(rt)
        folder = Path(getattr(rt, "folder", sync_rt.folder))
        config = getattr(rt, "config", sync_rt.config) or {}
        seed = self.seed_path or (Path(config["seed_path"]) if config.get("seed_path") else None)
        bundle = Path(config["seed_bundle_path"]) if config.get("seed_bundle_path") else None
        isolated = bool(getattr(sync_rt, "isolated", False)) or "isolate" in sync_rt.exts.by_name
        teams_cfg = config.get("teams") or [{"name": t} for t in sorted(sync_rt.teams)]
        self._sandbox_kind = str(config.get("sandbox_kind") or ("modal" if os.environ.get("SWARMORY_MODAL_APP") else "local"))
        self._sandbox_cfg = dict(config["sandbox"]) if isinstance(config.get("sandbox"), dict) else None
        self._task_dir = Path(config["task_dir"]).resolve() if config.get("task_dir") else None
        await asyncio.to_thread(self.init_store, folder, seed_path=seed, bundle_path=bundle, teams=teams_cfg, isolated=isolated)
        self._loop = asyncio.get_running_loop()
        self._http_sem = asyncio.Semaphore(self.http_concurrency)
        self._land_queue = asyncio.Queue()
        while self._pending_lands:
            pev = self._pending_lands.popleft()
            if pev.seq not in self._settled_land_seqs:
                self._land_queue.put_nowait(pev)
        self._land_worker_task = asyncio.create_task(self._merge_worker(sync_rt))

    async def _merge_worker(self, sync_rt: Any) -> None:
        assert self._land_queue is not None
        while True:
            ev = await self._land_queue.get()
            try:
                if ev.seq not in self._settled_land_seqs:
                    await asyncio.to_thread(self.land_commit_sync, sync_rt, ev)
            except Exception as exc:
                self._emit_conflict(sync_rt, ev, ev.body.get("branch") or self.team_branch(ev.team), ev.body.get("commit", ""), None, f"merge_error: {exc}")
            finally:
                self._land_queue.task_done()

    async def drain(self) -> None:
        if self._land_queue is not None:
            await self._land_queue.join()

    async def on_stop(self, rt: Any, reason: str) -> None:
        if self._land_queue is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._land_queue.join(), timeout=10.0)
        if self._land_worker_task is not None:
            self._land_worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._land_worker_task
            self._land_worker_task = None

    def _check_push_rate(self, agent: str) -> bool:
        now, dq = time.monotonic(), self._push_times[agent]
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= self.max_pushes_per_minute:
            return False
        dq.append(now)
        return True

    def http_routes(self, rt: Any) -> list[Route]:
        sync_rt = unwrap_runtime(rt)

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
            if is_push:
                if agent_info.get("read_only"):
                    return JSONResponse({"error": "unauthorized_action", "text": "read-only agent cannot push to git"}, status_code=403)
                if not self._check_push_rate(agent):
                    return JSONResponse({"error": "rate_limited", "text": "push rate limit exceeded"}, status_code=429)
                cl_hdr = request.headers.get("content-length")
                if self.max_push_bytes > 0 and cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > self.max_push_bytes:
                    return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
            sem = self._http_sem or asyncio.Semaphore(self.http_concurrency)
            async with sem:
                return await self._serve_git_backend(request, sync_rt, agent, team, rest, query, is_push)

        return [
            Route("/seed.bundle", handle_seed_bundle, methods=["GET"]),
            Route("/git/{path:path}", handle_git_http, methods=["GET", "POST"]),
        ]

    async def _serve_git_backend(
        self, request: Request, sync_rt: Any, agent: str, team: str, rest: str, query: str, is_push: bool,
    ) -> Response:
        if self._isolated:
            repo_dir = await asyncio.to_thread(self.sync_team_view, team)
            project_root, path_info = repo_dir.parent, f"/{team}.git{rest}"
        else:
            repo_dir = self.store_path
            project_root, path_info = repo_dir.parent, f"/{repo_dir.name}{rest}"

        push_out_path = ""
        if is_push:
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

            cfg_params = " ".join(f"'{k}={v}'" for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))))
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"), **GIT_ENV,
                "GIT_PROJECT_ROOT": str(project_root), "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": path_info, "REQUEST_METHOD": request.method.upper(),
                "QUERY_STRING": query, "CONTENT_TYPE": request.headers.get("content-type", ""),
                "REMOTE_USER": agent, "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_PARAMETERS": cfg_params,
                "SWARMORY_AGENT": agent, "SWARMORY_STORE": str(self.store_path),
                "SWARMORY_TEAM_VIEW": "1" if self._isolated else "0",
                "SWARMORY_MAX_UNCOMPRESSED": str(self.max_uncompressed_bytes), "SWARMORY_PUSH_OUT": push_out_path,
            }
            if cl:
                env["CONTENT_LENGTH"] = cl
            if ce := request.headers.get("content-encoding"):
                env["HTTP_CONTENT_ENCODING"] = ce
            if gp := request.headers.get("git-protocol"):
                env["HTTP_GIT_PROTOCOL"] = gp

            proc = await asyncio.create_subprocess_exec(
                "git", "http-backend", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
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
                    self.record_push(sync_rt, rec["agent"], rec["sha"], rec["ref"], rec.get("bytes") or streamed)

            return Response(content=body, status_code=(500 if not headers and rc != 0 else status), headers=headers)
        finally:
            if push_out_path:
                Path(push_out_path).unlink(missing_ok=True)

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        if target_team is not None:
            return self._snapshot_team(target_team, compact)
        return {"isolated_views": self._isolated, "teams": {t: self._snapshot_team(t, compact) for t in teams}}

    def _snapshot_team(self, team: str, compact: bool) -> dict[str, Any]:
        st, br = self._team(team), self.team_branch(team)
        out: dict[str, Any] = {
            "team": team, "branch": br, "tip": st.branch_tips.get(br) or self.branch_tip(br),
            "total_pushes": st.total_pushes, "total_lands": st.total_lands,
            "recent_lands": list(st.lands)[-5 if compact else -20:],
        }
        if not compact:
            out["agent_heads"] = dict(st.latest_agent_head)
            out["recent_conflicts"] = list(st.conflicts)[-20:]
        return out

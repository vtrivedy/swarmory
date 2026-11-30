"""GitRepo ServiceExtension: shared bare store.git, seed.bundle, 1 ref/seat, embargo views, bare merge-tree git.land."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict, deque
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
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RunView
from swarmory.extensions.view import scope_group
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
user, expected = os.environ.get("REMOTE_USER", ""), os.environ.get("SWARMORY_SEAT", "")
if not user or user != expected:
    sys.exit("swarmory: missing or mismatched REMOTE_USER")
lines = [ln.split() for ln in sys.stdin.read().splitlines() if ln.strip()]
allowed_ref = f"refs/seats/{user}/head"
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
if os.environ.get("SWARMORY_GROUP_VIEW", "") == "1" and store:
    revs = (f"{new}\n" + (f"^{old}\n" if old != ZERO else "")).encode()
    pk = subprocess.run(["git", "pack-objects", "--revs", "--stdout"], input=revs,
                        env={**os.environ, **git_iso}, capture_output=True, check=True).stdout
    senv = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **git_iso}
    subprocess.run(["git", "--git-dir", store, "unpack-objects", "-q"], input=pk, env=senv, check=True)
    subprocess.run(["git", "--git-dir", store, "update-ref", allowed_ref, new], env=senv, check=True)
out_file = os.environ.get("SWARMORY_PUSH_OUT", "")
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump({"seat": user, "ref": ref, "sha": new, "old_sha": old, "bytes": total_bytes}, fh)
"""


def run_git(repo: Path, *args: str, input: bytes | str | None = None, env: dict[str, str] | None = None, check: bool = True, text: bool = True) -> Any:
    p = subprocess.run(["git", "--git-dir", str(repo), *args], input=input, capture_output=True, text=text, env={**os.environ, **GIT_ENV, **(env or {})})
    if check and p.returncode != 0:
        err = p.stderr if text else p.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)}: {err.strip()}")
    return (p.stdout.strip() if text else p.stdout) if p.returncode == 0 else None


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


def validate_tree_entries(
    repo: Path,
    tree_ish: str,
    max_files: int,
    max_bytes: int,
    frozen: list[str] | tuple[str, ...] = (),
) -> tuple[dict[str, tuple[str, str, int]], int]:
    """Shared pre-extraction tree validator (modes, paths, collisions, optional file/byte caps, non-frozen byte size)."""
    items = ls_tree_entries(repo, tree_ish)
    if max_files > 0 and len(items) > max_files:
        raise Refusal("too_large", f"tree exceeds max_tree_files ({max_files})")
    total, non_frozen, by_path = 0, 0, {}
    ff = [f.casefold() for f in frozen]
    for mode, sha, size, path in items:
        check_mode(mode)
        check_path(path)
        total += size
        if max_bytes > 0 and total > max_bytes:
            raise Refusal("too_large", f"tree exceeds max_tree_bytes ({max_bytes})")
        by_path[path] = (mode, sha, size)
        if not ff or not in_paths(path.casefold(), ff):
            non_frozen += size
    check_collisions(by_path)
    return by_path, (non_frozen if ff else total)


def _validate_land_tree(repo: Path, old_tip: str, tree_sha: str, max_files: int, max_bytes: int) -> None:
    """Validate modes/paths on entries added or modified relative to old_tip, plus optional whole-tree caps."""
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
    if changed:
        check_collisions(changed)
    if max_files > 0 or max_bytes > 0:
        items = ls_tree_entries(repo, tree_sha)
        if max_files > 0 and len(items) > max_files:
            raise Refusal("too_large", f"tree exceeds max_tree_files ({max_files})")
        if max_bytes > 0:
            total = 0
            for _, _, size, _ in items:
                total += size
                if total > max_bytes:
                    raise Refusal("too_large", f"tree exceeds max_tree_bytes ({max_bytes})")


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


def extract_tree_to_dir(repo: Path, tree_ish: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        ["git", "--git-dir", str(repo), "archive", "--format=tar", tree_ish],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, **GIT_ENV},
    )
    assert proc.stdout is not None and proc.stderr is not None
    err_chunks: list[bytes] = []
    t_err = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    t_err.start()
    tar_exc: Exception | None = None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            tf.extractall(dest, filter="data")
    except Exception as exc:
        tar_exc = exc
    finally:
        proc.stdout.close()
        rc = proc.wait()
        t_err.join(timeout=2.0)
        proc.stderr.close()
    if rc != 0:
        raise RuntimeError(f"git archive {tree_ish}: {b''.join(err_chunks).decode(errors='replace').strip()}")
    if tar_exc is not None:
        raise tar_exc


def _sandbox_verify_tree(
    repo: Path,
    tree_sha: str,
    cmd: list[str],
    timeout: float,
    *,
    sandbox_kind: str = "local",
    modal_app: str | None = None,
) -> tuple[bool, str]:
    from swarmory.sandboxes import make_sandbox
    from swarmory.sandboxes.local import verify_tree_cmd

    kw: dict[str, Any] = {}
    if sandbox_kind == "modal" and modal_app:
        kw["app_name"] = modal_app
    sb = make_sandbox("modal" if sandbox_kind == "modal" else "local", **kw)
    return verify_tree_cmd(sb, repo, tree_sha, cmd, timeout=timeout)


class _GroupGitState:
    def __init__(self) -> None:
        self.pushed_by_seat: dict[str, set[str]] = defaultdict(set)
        self.commit_author: dict[str, str] = {}
        self.latest_seat_head: dict[str, str] = {}
        self.branch_tips: dict[str, str] = {}
        self.lands: deque[dict[str, Any]] = deque(maxlen=100)
        self.conflicts: deque[dict[str, Any]] = deque(maxlen=50)
        self.total_pushes: int = 0
        self.total_lands: int = 0


class GitRepoExtension(BaseExtension):
    """ServiceExtension owning bare store.git, seed.bundle, embargo group views, HTTP routes, and bare merge-tree git.land."""

    name = "git_repo"
    needs: tuple[str, ...] = ()
    group_scoped = True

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

        self._groups: dict[str, _GroupGitState] = {}
        self._push_times: dict[str, deque[float]] = defaultdict(deque)
        self._branch_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._view_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._synced_views: dict[str, set[str]] = defaultdict(set)
        self._folder: Path | None = None
        self._store_path: Path | None = None
        self._views_dir: Path | None = None
        self._seed_bundle: Path | None = None
        self._embargo_active: bool = False
        self._group_lines: dict[str, str] = {}
        self._http_sem: asyncio.Semaphore | None = None
        self._land_queue: asyncio.Queue[Event] | None = None
        self._land_worker_task: asyncio.Task[Any] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_lands: deque[Event] = deque()
        self._settled_land_seqs: set[int] = set()
        self._pinned_land_commits: dict[int, str] = {}
        self._sandbox_kind: str = "local"
        self._modal_app: str | None = None

    @property
    def store_path(self) -> Path:
        if self._store_path is None:
            raise RuntimeError("git_repo store has not been initialized yet")
        return self._store_path

    @property
    def embargo_active(self) -> bool:
        return self._embargo_active

    def _grp(self, group: str | None) -> _GroupGitState:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupGitState()
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupGitState:
        return self._grp(group)

    def group_branch(self, group: str | None) -> str:
        if group and group in self._group_lines:
            return self._group_lines[group]
        return group if (self._embargo_active and group) else self.default_branch

    def git(self, *args: str, **kw: Any) -> Any:
        return run_git(self.store_path, *args, **kw)

    def branch_tip(self, branch: str) -> str | None:
        if self._store_path is None or not self._store_path.exists():
            return None
        return run_git(self.store_path, "rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}", check=False)

    def seed_sha(self) -> str | None:
        if self._store_path is None or not self._store_path.exists():
            return None
        return run_git(self.store_path, "rev-parse", "-q", "--verify", "refs/seed^{commit}", check=False)

    def has_push(self, seat: str, sha: str, group: str | None = None) -> bool:
        states = [self._grp(group)] if group is not None else list(self._groups.values())
        if any(sha in st.pushed_by_seat.get(seat, ()) for st in states):
            return True
        if self._store_path is not None and self._store_path.exists():
            return run_git(self.store_path, "rev-parse", "-q", "--verify", f"refs/seats/{seat}/head^{{commit}}", check=False) == sha
        return False

    def resolve_seat_commit(self, seat: str, raw_commit: str | None, group: str | None = None) -> tuple[str | None, str | None]:
        """Resolve omitted/HEAD/short-SHA commit to a full 40-char SHA pushed by seat. Returns (sha, error_kind)."""
        states = [self._grp(group)] if group is not None else list(self._groups.values())
        c = (raw_commit or "").strip()
        if not c or c.upper() == "HEAD":
            for st in states:
                if head := st.latest_seat_head.get(seat):
                    return head, None
            if self._store_path is not None and self._store_path.exists():
                if head := run_git(self._store_path, "rev-parse", "-q", "--verify", f"refs/seats/{seat}/head^{{commit}}", check=False):
                    return head, None
            return None, "not_pushed"
        cl = c.lower()
        if not SHORT_SHA_RE.match(cl):
            return None, "bad_schema"
        if len(cl) == 40:
            return (cl, None) if self.has_push(seat, cl, group=group) else (None, "not_pushed")
        matches = {s for st in states for s in st.pushed_by_seat.get(seat, ()) if s.startswith(cl)}
        if self._store_path is not None and self._store_path.exists():
            if head := run_git(self._store_path, "rev-parse", "-q", "--verify", f"refs/seats/{seat}/head^{{commit}}", check=False):
                if head.startswith(cl):
                    matches.add(head)
        if len(matches) == 1:
            return next(iter(matches)), None
        if len(matches) > 1:
            return None, "ambiguous"
        return None, "not_pushed"

    def author_of_commit(self, sha: str, group: str | None = None) -> str | None:
        states = [self._grp(group)] if group is not None else list(self._groups.values())
        for st in states:
            if sha in st.commit_author:
                return st.commit_author[sha]
        return None

    def _init_bare_repo(self, repo: Path) -> None:
        repo.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", self.default_branch, str(repo)], env={**os.environ, **GIT_ENV}, check=True)
        for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))):
            run_git(repo, "config", k, v)
        hook = repo / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(HOOK_SCRIPT)}\n", encoding="utf-8")
        hook.chmod(0o755)

    def init_store(self, folder: Path, *, seed_path: Path | None = None, groups: list[dict[str, Any]] | tuple[str, ...] = (), embargo_active: bool = False) -> str:
        self._folder = Path(folder)
        self._store_path = self._folder / "store.git"
        self._views_dir = self._folder / "views"
        self._seed_bundle = self._folder / "seed.bundle"
        self._embargo_active = bool(embargo_active)

        branches = [self.default_branch]
        for g in groups:
            gname = g["name"] if isinstance(g, dict) else str(g)
            line = (g.get("branch") or g.get("line")) if isinstance(g, dict) else None
            line = line or (gname if self._embargo_active else self.default_branch)
            self._group_lines[gname] = line
            if line not in branches:
                branches.append(line)

        if not self._store_path.exists():
            self._init_bare_repo(self._store_path)
            src = seed_path or self.seed_path
            if src is not None and Path(src).exists():
                idx = self._store_path / "seed.index"
                env = {"GIT_INDEX_FILE": str(idx), "GIT_WORK_TREE": str(Path(src).resolve())}
                try:
                    run_git(self._store_path, "add", "-A", ".", env=env)
                    tree = str(run_git(self._store_path, "write-tree", env=env))
                finally:
                    idx.unlink(missing_ok=True)
            else:
                tree = str(run_git(self._store_path, "hash-object", "-t", "tree", "/dev/null"))
            run_git(self._store_path, "update-ref", "refs/seed", commit_tree(self._store_path, tree, [], "initial seed"))
            run_git(self._store_path, "repack", "-adq")
        else:
            for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))):
                run_git(self._store_path, "config", k, v)
            hook = self._store_path / "hooks" / "pre-receive"
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(HOOK_SCRIPT)}\n", encoding="utf-8")
            hook.chmod(0o755)

        seed_commit = str(run_git(self._store_path, "rev-parse", "refs/seed"))
        for br in branches:
            if self.branch_tip(br) is None:
                run_git(self._store_path, "update-ref", f"refs/heads/{br}", seed_commit)
        run_git(self._store_path, "symbolic-ref", "HEAD", f"refs/heads/{self.default_branch}")
        if not self._seed_bundle.exists():
            run_git(self._store_path, "bundle", "create", str(self._seed_bundle), "HEAD", *(f"refs/heads/{br}" for br in branches))
        for gname, br in self._group_lines.items():
            if tip := self.branch_tip(br):
                self._grp(gname).branch_tips[br] = tip
            if self._embargo_active:
                self.sync_group_view(gname)
        return seed_commit

    def group_view_path(self, group: str) -> Path:
        assert self._views_dir is not None
        return self._views_dir / f"{group}.git"

    def sync_group_view(self, group: str, rt: Any = None) -> Path:
        assert self._views_dir is not None and self._store_path is not None
        vp, line = self.group_view_path(group), self.group_branch(group)
        with self._view_locks[group]:
            if not vp.exists():
                self._init_bare_repo(vp)
                self._synced_views[group].clear()
            visible_refs: dict[str, str] = {}
            if tip := self.branch_tip(line):
                visible_refs[f"refs/heads/{line}"] = tip
                if line != self.default_branch:
                    visible_refs[f"refs/heads/{self.default_branch}"] = tip
            for seat, sha in self._grp(group).latest_seat_head.items():
                visible_refs[f"refs/seats/{seat}/head"] = sha

            synced = self._synced_views[group]
            if missing := [s for s in dict.fromkeys(visible_refs.values()) if s and s not in synced]:
                revs = ("\n".join(missing + [f"^{h}" for h in synced]) + "\n").encode("utf-8")
                pack = run_git(self._store_path, "pack-objects", "--revs", "--stdout", input=revs, text=False)
                run_git(vp, "unpack-objects", "-q", input=pack, text=False)
                synced.update(missing)

            cur = {
                ln.split(" ", 1)[0]: ln.split(" ", 1)[1]
                for ln in (run_git(vp, "for-each-ref", "--format=%(refname) %(objectname)", check=False) or "").splitlines()
                if " " in ln
            }
            cmds = [f"update {r} {s}" for r, s in visible_refs.items() if cur.get(r) != s] + [f"delete {r}" for r in cur if r not in visible_refs]
            if cmds:
                run_git(vp, "update-ref", "--stdin", input="\n".join(cmds) + "\n")
            run_git(vp, "symbolic-ref", "HEAD", f"refs/heads/{line}" if f"refs/heads/{line}" in visible_refs else f"refs/heads/{self.default_branch}")
        return vp

    def advance_branch(self, branch: str, new_sha: str, old_sha: str | None = None, group: str | None = None) -> str:
        with self._branch_locks[branch]:
            run_git(self.store_path, "update-ref", f"refs/heads/{branch}", new_sha, *([old_sha] if old_sha is not None else ()))
        if group:
            self._grp(group).branch_tips[branch] = new_sha
        if self._embargo_active and group:
            self.sync_group_view(group)
        return new_sha

    def record_push(self, rt: Any, seat: str, sha: str, ref: str, nbytes: int = 0) -> Event:
        grp = rt.seats.get(seat, {}).get("group", "all")
        return rt.append("git_repo", "git.push", {"seat": seat, "sha": sha, "ref": ref, "bytes": int(nbytes)}, key=f"#push:{seat}:{sha}", group=grp)

    def _emit_conflict(self, rt: Any, ev: Event, branch: str, commit: str, tip: str | None, reason: str, conflicts: list[str] = (), **extra: Any) -> Event:
        body = {"branch": branch, "commit": commit, "tip": tip, "by": ev.by, "conflicts": list(conflicts), "reason": reason, **extra}
        return rt.append("git_repo", "git.conflict", body, key=f"#land:{ev.seq}", on=ev.seq, group=ev.group)

    def _merge_tree_with_conflicts(self, old_tip: str, commit: str) -> tuple[str | None, list[str]]:
        p = subprocess.run(
            ["git", "--git-dir", str(self.store_path), "merge-tree", "--write-tree", "--name-only", "--no-messages", old_tip, commit],
            capture_output=True, text=True, env={**os.environ, **GIT_ENV},
        )
        lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        if p.returncode == 0 and lines:
            return lines[0].split()[0], []
        conflicts = [ln for ln in lines[1:] if not ln.startswith("CONFLICT")]
        return None, sorted(set(conflicts))

    def land_commit_sync(self, rt: Any, ev: Event) -> Event:
        raw_commit = ev.body.get("commit")
        pinned = self._pinned_land_commits.pop(ev.seq, None)
        if pinned is not None:
            commit = pinned
        else:
            resolved, _err = self.resolve_seat_commit(ev.by, raw_commit, group=ev.group)
            commit = resolved or str(raw_commit or "")
        branch = ev.body.get("branch") or self.group_branch(ev.group)
        message = ev.body.get("message") or f"land {commit[:12]} by {ev.by}"
        if not SHA_RE.match(commit):
            return self._emit_conflict(rt, ev, branch, commit, self.branch_tip(branch), f"unresolved commit {raw_commit!r}")

        for _ in range(5):
            with self._branch_locks[branch]:
                old_tip = self.branch_tip(branch)
                if old_tip is None:
                    return self._emit_conflict(rt, ev, branch, commit, None, f"unknown branch {branch!r}")
                if old_tip == commit:
                    return rt.append("git_repo", "git.landed", {"branch": branch, "commit": commit, "tip": old_tip, "old_tip": old_tip, "by": ev.by}, key=f"#land:{ev.seq}", on=ev.seq, group=ev.group)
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
                        sandbox_kind=self._sandbox_kind, modal_app=self._modal_app,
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
                p = subprocess.run(["git", "--git-dir", str(self.store_path), "update-ref", f"refs/heads/{branch}", new_sha, old_tip], capture_output=True, text=True, env={**os.environ, **GIT_ENV})
                if p.returncode != 0:
                    continue

            if self._embargo_active and ev.group:
                self.sync_group_view(ev.group)
            return rt.append("git_repo", "git.landed", {"branch": branch, "commit": commit, "tip": new_sha, "old_tip": old_tip, "by": ev.by}, key=f"#land:{ev.seq}", on=ev.seq, group=ev.group)

        return self._emit_conflict(rt, ev, branch, commit, self.branch_tip(branch), "cas_contention")

    def on_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._grp(ev.group), ev.body
        if kind == "git.push":
            seat, sha = body.get("seat") or ev.by, body.get("sha")
            if seat and sha:
                st.pushed_by_seat[seat].add(sha)
                st.commit_author.setdefault(sha, seat)
                st.latest_seat_head[seat] = sha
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
            pinned, _err = self.resolve_seat_commit(ev.by, body.get("commit"), group=ev.group)
            if pinned is not None:
                self._pinned_land_commits[ev.seq] = pinned
            if self._land_queue is not None and self._loop is not None and not self._loop.is_closed():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is self._loop:
                    self._land_queue.put_nowait(ev)
                else:
                    self._loop.call_soon_threadsafe(self._land_queue.put_nowait, ev)
            else:
                self._pending_lands.append(ev)

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.git.land":
            return None
        raw_commit, branch = act.body.get("commit"), act.body.get("branch")
        resolved, err = self.resolve_seat_commit(act.by, raw_commit, group=act.group)
        if err == "bad_schema":
            return Refusal("bad_schema", "commit must be a 7-40 char hex SHA, HEAD, or omitted")
        if err == "ambiguous":
            return Refusal("bad_schema", f"short commit {raw_commit!r} is ambiguous; pass full 40-char SHA")
        if branch is not None:
            if not BRANCH_RE.match(branch) or ".." in branch or branch.endswith("/") or branch.endswith(".lock"):
                return Refusal("bad_schema", f"invalid branch name {branch!r}")
            if self._embargo_active and branch != self.group_branch(act.group):
                return Refusal("embargoed", f"group {act.group!r} may only land on its own branch", 403)
        if resolved is None:
            label = str(raw_commit)[:12] if raw_commit else "HEAD"
            return Refusal("not_pushed", f"commit {label} was not pushed by seat {act.by!r}")
        return None

    async def on_start(self, rt: Any) -> None:
        sync_rt = getattr(rt, "rt", None) or getattr(rt, "runtime", rt)
        folder = Path(getattr(rt, "folder", sync_rt.folder))
        config = getattr(rt, "config", sync_rt.config) or {}
        seed = self.seed_path or (Path(config["seed_path"]) if config.get("seed_path") else None)
        embargo = bool(getattr(sync_rt, "embargoed", False)) or "embargo" in sync_rt.exts.by_name
        groups_cfg = config.get("groups") or [{"name": g} for g in sorted(sync_rt.groups)]
        self._sandbox_kind = str(config.get("sandbox_kind") or ("modal" if os.environ.get("SWARMORY_MODAL_APP") else "local"))
        self._modal_app = config.get("modal_app") or os.environ.get("SWARMORY_MODAL_APP") or self._modal_app
        await asyncio.to_thread(self.init_store, folder, seed_path=seed, groups=groups_cfg, embargo_active=embargo)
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
                if ev.seq in self._settled_land_seqs:
                    continue
                await asyncio.to_thread(self.land_commit_sync, sync_rt, ev)
            except Exception as exc:
                self._emit_conflict(sync_rt, ev, ev.body.get("branch") or self.group_branch(ev.group), ev.body.get("commit", ""), None, f"merge_error: {exc}")
            finally:
                self._land_queue.task_done()

    async def drain(self) -> None:
        if self._land_queue is not None:
            await self._land_queue.join()

    async def on_stop(self, rt: Any, why: str) -> None:
        if self._land_queue is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._land_queue.join(), timeout=10.0)
        if self._land_worker_task is not None:
            self._land_worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._land_worker_task
            self._land_worker_task = None

    def _check_push_rate(self, seat: str) -> bool:
        now, dq = time.monotonic(), self._push_times[seat]
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= self.max_pushes_per_minute:
            return False
        dq.append(now)
        return True

    def routes(self, rt: Any) -> list[Route]:
        sync_rt = getattr(rt, "rt", None) or getattr(rt, "runtime", rt)

        def _auth_git_seat(request: Request) -> dict[str, Any]:
            auth = request.headers.get("authorization") or ""
            if not auth:
                raise Refusal("auth_required", "authentication required", 401)
            if auth.lower().startswith("basic "):
                try:
                    user, _, token = base64.b64decode(auth[6:].strip()).decode("utf-8").partition(":")
                except Exception as exc:
                    raise Refusal("stale_token", "invalid basic auth", 403) from exc
                info = sync_rt.verify_seat_token(token)
                if user and user != info["name"]:
                    raise Refusal("stale_token", "mismatched basic auth user", 403)
                return info
            return rt.auth_seat(request)

        def _auth_err(ref: Refusal) -> Response:
            hdrs = {"WWW-Authenticate": 'Basic realm="swarmory"'} if ref.status == 401 else None
            return JSONResponse({"error": ref.kind, "text": ref.text}, status_code=ref.status, headers=hdrs)

        async def handle_seed_bundle(request: Request) -> Response:
            try:
                _auth_git_seat(request)
            except Refusal as ref:
                return _auth_err(ref)
            if self._seed_bundle is None or not self._seed_bundle.exists():
                return JSONResponse({"error": "not_found", "text": "seed.bundle not available"}, status_code=404)
            return FileResponse(str(self._seed_bundle), media_type="application/octet-stream", filename="seed.bundle")

        async def handle_git_http(request: Request) -> Response:
            try:
                seat_info = _auth_git_seat(request)
            except Refusal as ref:
                return _auth_err(ref)
            seat, grp = seat_info["name"], seat_info["group"]
            rest = "/" + request.path_params["path"].lstrip("/")
            if rest not in GIT_PATHS:
                return JSONResponse({"error": "not_found", "text": f"disallowed git path {rest}"}, status_code=404)
            query, method = request.url.query, request.method.upper()
            svc = parse_qs(query).get("service")
            if (rest == "/info/refs" and (method != "GET" or not svc or len(svc) != 1 or svc[0] not in GIT_SERVICES)) or (rest != "/info/refs" and method != "POST"):
                return JSONResponse({"error": "unauthorized_action", "text": "disallowed git request"}, status_code=403)
            is_push = rest == "/git-receive-pack"
            if is_push:
                if not self._check_push_rate(seat):
                    return JSONResponse({"error": "rate_limited", "text": "push rate limit exceeded"}, status_code=429)
                cl_hdr = request.headers.get("content-length")
                if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > self.max_push_bytes:
                    return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
            sem = self._http_sem or asyncio.Semaphore(self.http_concurrency)
            async with sem:
                return await self._serve_git_backend(request, sync_rt, seat, grp, rest, query, is_push)

        return [
            Route("/seed.bundle", handle_seed_bundle, methods=["GET"]),
            Route("/git/{path:path}", handle_git_http, methods=["GET", "POST"]),
        ]

    async def _serve_git_backend(self, request: Request, sync_rt: Any, seat: str, grp: str, rest: str, query: str, is_push: bool) -> Response:
        if self._embargo_active:
            repo_dir = await asyncio.to_thread(self.sync_group_view, grp, sync_rt)
            project_root, path_info = repo_dir.parent, f"/{grp}.git{rest}"
        else:
            repo_dir = self.store_path
            project_root, path_info = repo_dir.parent, f"/{repo_dir.name}{rest}"

        push_out_path = ""
        if is_push:
            fd, push_out_path = tempfile.mkstemp(prefix=f"sw-push-{seat}-", suffix=".json")
            os.close(fd)

        cl = request.headers.get("content-length")
        buffered_body: bytes | None = None
        if not cl and request.method.upper() == "POST":
            chunks = bytearray()
            async for chunk in request.stream():
                if not chunk:
                    continue
                if is_push and len(chunks) + len(chunk) > self.max_push_bytes:
                    if push_out_path:
                        Path(push_out_path).unlink(missing_ok=True)
                    return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
                chunks.extend(chunk)
            buffered_body, cl = bytes(chunks), str(len(chunks))

        cfg_params = " ".join(f"'{k}={v}'" for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))))
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), **GIT_ENV,
            "GIT_PROJECT_ROOT": str(project_root), "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path_info, "REQUEST_METHOD": request.method.upper(),
            "QUERY_STRING": query, "CONTENT_TYPE": request.headers.get("content-type", ""),
            "REMOTE_USER": seat, "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_PARAMETERS": cfg_params,
            "SWARMORY_SEAT": seat, "SWARMORY_STORE": str(self.store_path),
            "SWARMORY_GROUP_VIEW": "1" if self._embargo_active else "0",
            "SWARMORY_MAX_UNCOMPRESSED": str(self.max_uncompressed_bytes), "SWARMORY_PUSH_OUT": push_out_path,
        }
        if cl:
            env["CONTENT_LENGTH"] = cl
        if ce := request.headers.get("content-encoding"):
            env["HTTP_CONTENT_ENCODING"] = ce
        if gp := request.headers.get("git-protocol"):
            env["HTTP_GIT_PROTOCOL"] = gp

        proc = await asyncio.create_subprocess_exec("git", "http-backend", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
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
                        if is_push and streamed > self.max_push_bytes:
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

            if stream_err is not None:
                await proc.wait()
                if push_out_path:
                    Path(push_out_path).unlink(missing_ok=True)
                return JSONResponse({"error": "stream_error", "text": f"git request stream failed: {stream_err}"}, status_code=400)

            if too_large:
                await proc.wait()
                if push_out_path:
                    Path(push_out_path).unlink(missing_ok=True)
                return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)

            headers: dict[str, str] = {}
            while (line := await proc.stdout.readline()) not in (b"", b"\r\n", b"\n"):
                if b":" in line:
                    k, v = line.decode("latin-1").split(":", 1)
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

        if is_push and push_out_path:
            try:
                pfile = Path(push_out_path)
                if rc == 0 and pfile.exists() and pfile.stat().st_size > 0:
                    rec = json.loads(pfile.read_text(encoding="utf-8"))
                    self.record_push(sync_rt, rec["seat"], rec["sha"], rec["ref"], rec.get("bytes") or streamed)
            finally:
                Path(push_out_path).unlink(missing_ok=True)

        return Response(content=body, status_code=(500 if not headers and rc != 0 else status), headers=headers)

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]
        if target_group is not None:
            return self._snapshot_group(target_group, compact)
        return {"embargo_views": self._embargo_active, "groups": {g: self._snapshot_group(g, compact) for g in sorted(set(self._groups) | set(view.groups)) if g != "_global"}}

    def _snapshot_group(self, grp: str, compact: bool) -> dict[str, Any]:
        st, br = self._grp(grp), self.group_branch(grp)
        out: dict[str, Any] = {
            "group": grp, "branch": br, "tip": st.branch_tips.get(br) or self.branch_tip(br),
            "total_pushes": st.total_pushes, "total_lands": st.total_lands,
            "recent_lands": list(st.lands)[-5 if compact else -20:],
        }
        if not compact:
            out["seat_heads"] = dict(st.latest_seat_head)
            out["recent_conflicts"] = list(st.conflicts)[-20:]
        return out

"""GitRepo ServiceExtension: shared bare store.git, seed.bundle, 1 mutable ref/seat, embargo group views, bare merge-tree git.land."""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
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

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\Z")
GIT_PATHS = frozenset({"/info/refs", "/git-upload-pack", "/git-receive-pack"})
GIT_SERVICES = frozenset({"git-upload-pack", "git-receive-pack"})
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
COMMIT_DATE = "1700000000 +0000"

GIT_BARE_CONFIG = (
    ("gc.auto", "0"),
    ("gc.pruneExpire", "never"),
    ("receive.unpackLimit", "1"),
    ("pack.threads", "1"),
    ("http.receivepack", "true"),
    ("http.getanyfile", "false"),
    ("uploadpack.allowAnySHA1InWant", "false"),
    ("uploadpack.allowReachableSHA1InWant", "false"),
    ("transfer.fsckObjects", "true"),
    ("receive.fsckObjects", "true"),
)

PRE_RECEIVE_HOOK = """#!/bin/sh
exec {python} -I -c {code}
"""

HOOK_SCRIPT = r"""
import http.client, json, os, subprocess, sys, urllib.parse

ZERO = "0" * 40
user = os.environ.get("REMOTE_USER", "")
expected = os.environ.get("SWARMORY_SEAT", "")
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

cap = int(os.environ.get("SWARMORY_MAX_UNCOMPRESSED", str(32 * 1024 * 1024)))
git_iso = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
qenv = {k: v for k, v in os.environ.items() if k != "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
qenv.update(git_iso, GIT_OBJECT_DIRECTORY=qdir)
out = subprocess.run(
    ["git", "cat-file", "--batch-all-objects", "--batch-check=%(objectsize)"],
    capture_output=True, text=True, env=qenv, check=True,
).stdout
total_bytes = sum(int(x) for x in out.split() if x.isdigit())
if total_bytes > cap:
    sys.exit("swarmory: push exceeds uncompressed byte cap")

store = os.environ.get("SWARMORY_STORE", "")
is_group_view = os.environ.get("SWARMORY_GROUP_VIEW", "") == "1"
if is_group_view and store:
    revs = (f"{new}\n" + (f"^{old}\n" if old != ZERO else "")).encode()
    pk = subprocess.run(
        ["git", "pack-objects", "--revs", "--stdout"],
        input=revs, env={**os.environ, **git_iso}, capture_output=True, check=True,
    ).stdout
    senv = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **git_iso}
    subprocess.run(["git", "--git-dir", store, "unpack-objects", "-q"], input=pk, env=senv, check=True)
    subprocess.run(["git", "--git-dir", store, "update-ref", allowed_ref, new], env=senv, check=True)

payload = {"seat": user, "ref": ref, "sha": new, "old_sha": old, "bytes": total_bytes}
out_file = os.environ.get("SWARMORY_PUSH_OUT", "")
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)

internal_url = os.environ.get("SWARMORY_INTERNAL_URL", "")
gw_auth = os.environ.get("SWARMORY_GW_AUTH", "")
if internal_url and gw_auth:
    u = urllib.parse.urlparse(internal_url)
    conn = http.client.HTTPConnection(u.hostname or "127.0.0.1", u.port or 80, timeout=10)
    conn.request(
        "POST",
        "/internal/push",
        json.dumps(payload).encode("utf-8"),
        {"Authorization": f"Bearer {gw_auth}", "Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    resp.read()
    conn.close()
    if resp.status != 200:
        sys.exit(f"swarmory: internal push record failed ({resp.status})")
"""


def _path_helpers():
    """Import shared path/mode guards from swarmory.paths (with safe fallback)."""
    try:
        from swarmory.paths import check_collisions, check_mode, check_path, in_paths
        return check_path, check_mode, check_collisions, in_paths
    except ImportError:
        import unicodedata

        allowed = frozenset({"100644", "100755"})

        def check_path(path: str) -> None:
            if (
                not path
                or path.startswith("/")
                or "\\" in path
                or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or any(p.casefold() in ("", ".", "..", ".git", ".gitattributes", ".gitmodules") for p in path.split("/"))
            ):
                raise Refusal("bad_path", f"disallowed path: {path!r}")

        def check_mode(mode: str) -> None:
            if mode not in allowed:
                raise Refusal("disallowed_mode", f"disallowed git mode: {mode}")

        def check_collisions(paths) -> None:
            seen: dict[str, str] = {}
            for p in paths:
                norm = unicodedata.normalize("NFC", p).casefold()
                if norm in seen and seen[norm] != p:
                    raise Refusal("path_collision", f"colliding paths: {seen[norm]} and {p}")
                seen[norm] = p

        def in_paths(path: str, prefixes: list[str]) -> bool:
            p = path.strip("/")
            for pref in prefixes:
                q = pref.strip("/")
                if q in ("", ".") or p == q or p.startswith(q + "/"):
                    return True
            return False

        return check_path, check_mode, check_collisions, in_paths


def run_git(
    repo: Path,
    *args: str,
    input: bytes | str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    text: bool = True,
) -> Any:
    """Run a git command against bare repo `repo` with isolated global/system config."""
    full_env = {**os.environ, **GIT_ENV, **(env or {})}
    p = subprocess.run(
        ["git", "--git-dir", str(repo), *args],
        input=input,
        capture_output=True,
        text=text,
        env=full_env,
    )
    if check and p.returncode != 0:
        err = p.stderr if text else p.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)}: {err.strip()}")
    if p.returncode != 0:
        return None
    return p.stdout.strip() if text else p.stdout


def ls_tree_entries(repo: Path, tree_ish: str) -> list[tuple[str, str, int, str]]:
    """Return [(mode, sha, size_bytes, path), ...] for a tree-ish."""
    raw = run_git(repo, "ls-tree", "-r", "-z", "-l", tree_ish, text=False, check=True) or b""
    out: list[tuple[str, str, int, str]] = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        meta, _, pbytes = item.partition(b"\t")
        parts = meta.decode("ascii").split()
        size = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        out.append((parts[0], parts[2], size, pbytes.decode("utf-8", errors="surrogateescape")))
    return out


def build_tree(repo: Path, entries: dict[str, tuple[str, str, int]]) -> str:
    """Build a git tree object from {path: (mode, sha, size)} using a temporary index."""
    idx = repo / f"tmp-{threading.get_ident()}-{time.monotonic_ns()}.index"
    try:
        lines = "".join(f"{mode} {sha}\t{path}\n" for path, (mode, sha, _) in sorted(entries.items()))
        run_git(repo, "update-index", "--index-info", input=lines, env={"GIT_INDEX_FILE": str(idx)})
        return str(run_git(repo, "write-tree", env={"GIT_INDEX_FILE": str(idx)}))
    finally:
        idx.unlink(missing_ok=True)


def commit_tree(repo: Path, tree: str, parents: list[str], message: str, author: str = "swarmory") -> str:
    """Create a deterministic commit object in bare repo `repo`."""
    env = {
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author}@swarmory",
        "GIT_AUTHOR_DATE": COMMIT_DATE,
        "GIT_COMMITTER_NAME": "swarmory",
        "GIT_COMMITTER_EMAIL": "swarmory@local",
        "GIT_COMMITTER_DATE": COMMIT_DATE,
    }
    args = ["commit-tree", tree]
    for parent in parents:
        args.extend(["-p", parent])
    args.extend(["-m", message])
    return str(run_git(repo, *args, env=env))


def extract_tree_to_dir(repo: Path, tree_ish: str, dest: Path) -> None:
    """Extract a tree safely into `dest` via `git archive`."""
    dest.mkdir(parents=True, exist_ok=True)
    archive = run_git(repo, "archive", "--format=tar", tree_ish, text=False, check=True)
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(dest, filter="data")


def _default_sandbox_verify(
    repo: Path,
    tree_sha: str,
    cmd: list[str],
    timeout: float,
) -> tuple[bool, str]:
    """Run `verify_cmd` off-lock against an extracted tree with network blocked & UID 65534 when available."""
    with tempfile.TemporaryDirectory(prefix="sw-verify-") as td:
        work = Path(td) / "work"
        extract_tree_to_dir(repo, tree_sha, work)
        # Prefer OCI container with --network none --user 65534:65534 if explicitly requested or available via env
        oci_cli = os.environ.get("SWARMORY_VERIFY_OCI")
        if oci_cli and shutil.which(oci_cli):
            argv = [
                oci_cli, "run", "--rm",
                "--network", "none",
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--user", "65534:65534",
                "-w", "/work",
                "-v", f"{work}:/work:ro",
                os.environ.get("SWARMORY_VERIFY_IMAGE", "python:3.12-slim"),
                *cmd,
            ]
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            return p.returncode == 0, (p.stderr or p.stdout)[-1000:]

        # Local sandboxed subprocess with clean env + unprivileged UID 65534 if running as root
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": td,
            "TMPDIR": td,
            "PYTHONDONTWRITEBYTECODE": "1",
            "SWARMORY_BLOCK_NETWORK": "1",
            "NO_PROXY": "*",
            "HTTP_PROXY": "http://127.0.0.1:0",
            "HTTPS_PROXY": "http://127.0.0.1:0",
        }
        kwargs: dict[str, Any] = {
            "cwd": str(work),
            "env": clean_env,
            "capture_output": True,
            "text": True,
            "timeout": timeout,
            "start_new_session": True,
        }
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            kwargs["user"] = 65534
            kwargs["group"] = 65534
        try:
            p = subprocess.run(cmd, **kwargs)
            return p.returncode == 0, (p.stderr or p.stdout)[-1000:]
        except subprocess.TimeoutExpired:
            return False, f"verify_cmd timed out after {timeout}s"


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
    """ServiceExtension owning bare store.git, seed.bundle, embargo per-group views, HTTP routes, and bare merge-tree git.land."""

    name = "git_repo"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(
        self,
        seed_path: str | Path | None = None,
        default_branch: str = "main",
        max_push_bytes: int = 16 * 1024 * 1024,
        max_uncompressed_bytes: int = 32 * 1024 * 1024,
        max_pushes_per_minute: int = 30,
        max_tree_files: int = 4096,
        max_tree_bytes: int = 64 * 1024 * 1024,
        http_concurrency: int = 16,
        verify_cmd: list[str] | tuple[str, ...] | None = None,
        verify_timeout: float = 60.0,
        verify_fn: Callable[[Path, str, list[str], float], tuple[bool, str]] | None = None,
        internal_url: str = "",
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
        self.verify_fn = verify_fn or _default_sandbox_verify
        self.internal_url = internal_url

        self.verbs = {
            "git.land": {
                "commit": ("str", 40),
                "branch": ("opt", ("str", 64)),
                "message": ("opt", ("str", 512)),
            }
        }

        self._groups: dict[str, _GroupGitState] = {}
        self._push_times: dict[str, deque[float]] = defaultdict(deque)
        self._branch_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._view_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._synced_views: dict[str, set[str]] = defaultdict(set)

        # Service runtime handles (populated in on_start / init_store)
        self._server_rt: Any = None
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

    @property
    def store_path(self) -> Path:
        if self._store_path is None:
            raise RuntimeError("git_repo store has not been initialized yet")
        return self._store_path

    @property
    def seed_bundle_path(self) -> Path:
        if self._seed_bundle is None:
            raise RuntimeError("git_repo seed.bundle has not been initialized yet")
        return self._seed_bundle

    @property
    def embargo_active(self) -> bool:
        return self._embargo_active

    def _grp(self, group: str | None) -> _GroupGitState:
        key = group or "_global"
        st = self._groups.get(key)
        if st is None:
            st = _GroupGitState()
            self._groups[key] = st
        return st

    def state_for(self, group: str | None) -> _GroupGitState:
        return self._grp(group)

    def group_branch(self, group: str | None) -> str:
        if group and group in self._group_lines:
            return self._group_lines[group]
        if self._embargo_active and group:
            return group
        return self.default_branch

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
        if group is not None:
            if sha in self._grp(group).pushed_by_seat.get(seat, ()):
                return True
        else:
            for st in self._groups.values():
                if sha in st.pushed_by_seat.get(seat, ()):
                    return True
        # Fallback check against seat's head ref in store.git (single ref per seat)
        if self._store_path is not None and self._store_path.exists():
            head = run_git(
                self.store_path,
                "rev-parse", "-q", "--verify", f"refs/seats/{seat}/head^{{commit}}",
                check=False,
            )
            if head == sha:
                return True
        return False

    def author_of_commit(self, sha: str, group: str | None = None) -> str | None:
        if group is not None:
            return self._grp(group).commit_author.get(sha)
        for st in self._groups.values():
            if sha in st.commit_author:
                return st.commit_author[sha]
        return None

    def _init_bare_repo(self, repo: Path, *, with_hook: bool = True) -> None:
        repo.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", self.default_branch, str(repo)],
            env={**os.environ, **GIT_ENV},
            check=True,
        )
        for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes))):
            run_git(repo, "config", k, v)
        if with_hook:
            hook = repo / "hooks" / "pre-receive"
            hook.write_text(
                PRE_RECEIVE_HOOK.format(
                    python=shlex.quote(sys.executable),
                    code=shlex.quote(HOOK_SCRIPT),
                ),
                encoding="utf-8",
            )
            hook.chmod(0o755)

    def init_store(
        self,
        folder: Path,
        *,
        seed_path: Path | None = None,
        groups: list[dict[str, Any]] | tuple[str, ...] = (),
        embargo_active: bool = False,
    ) -> str:
        """Initialize bare store.git, refs/seed, branch refs, and static seed.bundle."""
        self._folder = Path(folder)
        self._store_path = self._folder / "store.git"
        self._views_dir = self._folder / "views"
        self._seed_bundle = self._folder / "seed.bundle"
        self._embargo_active = bool(embargo_active)

        branches: list[str] = [self.default_branch]
        for g in groups:
            if isinstance(g, dict):
                gname = g["name"]
                line = g.get("branch") or g.get("line") or (gname if self._embargo_active else self.default_branch)
            else:
                gname = str(g)
                line = gname if self._embargo_active else self.default_branch
            self._group_lines[gname] = line
            if line not in branches:
                branches.append(line)

        if not self._store_path.exists():
            self._init_bare_repo(self._store_path, with_hook=True)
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
                # Empty root tree
                tree = str(run_git(self._store_path, "hash-object", "-t", "tree", "/dev/null"))
            seed_commit = commit_tree(self._store_path, tree, [], "initial seed", author="swarmory")
            run_git(self._store_path, "update-ref", "refs/seed", seed_commit)

        seed_commit = str(run_git(self._store_path, "rev-parse", "refs/seed"))
        for br in branches:
            if self.branch_tip(br) is None:
                run_git(self._store_path, "update-ref", f"refs/heads/{br}", seed_commit)
        run_git(self._store_path, "symbolic-ref", "HEAD", f"refs/heads/{self.default_branch}")

        # Build static seed.bundle for fast O(1) client bootstrap
        if not self._seed_bundle.exists():
            run_git(self._store_path, "bundle", "create", str(self._seed_bundle), f"refs/heads/{self.default_branch}")

        for gname, br in self._group_lines.items():
            tip = self.branch_tip(br)
            if tip:
                self._grp(gname).branch_tips[br] = tip

        if self._embargo_active:
            for gname in self._group_lines:
                self.sync_group_view(gname)

        return seed_commit

    def group_view_path(self, group: str) -> Path:
        assert self._views_dir is not None
        return self._views_dir / f"{group}.git"

    def sync_group_view(self, group: str, rt: Any = None) -> Path:
        """Synchronize isolated bare `views/<group>.git` with ONLY `group`'s branch & seat refs."""
        assert self._views_dir is not None and self._store_path is not None
        vp = self.group_view_path(group)
        line = self.group_branch(group)
        with self._view_locks[group]:
            if not vp.exists():
                self._init_bare_repo(vp, with_hook=True)
                self._synced_views[group].clear()

            visible_refs: dict[str, str] = {}
            if tip := self.branch_tip(line):
                visible_refs[f"refs/heads/{line}"] = tip
                if line != self.default_branch:
                    visible_refs[f"refs/heads/{self.default_branch}"] = tip

            st = self._grp(group)
            for seat, sha in st.latest_seat_head.items():
                visible_refs[f"refs/seats/{seat}/head"] = sha

            synced = self._synced_views[group]
            missing = [sha for sha in dict.fromkeys(visible_refs.values()) if sha and sha not in synced]
            if missing:
                revs = ("\n".join(missing + [f"^{h}" for h in synced]) + "\n").encode("utf-8")
                pack = run_git(self._store_path, "pack-objects", "--revs", "--stdout", input=revs, text=False)
                run_git(vp, "unpack-objects", "-q", input=pack, text=False)
                synced.update(missing)

            cur_raw = run_git(vp, "for-each-ref", "--format=%(refname) %(objectname)", check=False) or ""
            cur = {
                ln.split(" ", 1)[0]: ln.split(" ", 1)[1]
                for ln in cur_raw.splitlines()
                if " " in ln
            }
            cmds = [
                f"update {ref} {sha}"
                for ref, sha in visible_refs.items()
                if cur.get(ref) != sha
            ] + [
                f"delete {ref}"
                for ref in cur
                if ref not in visible_refs
            ]
            if cmds:
                run_git(vp, "update-ref", "--stdin", input="\n".join(cmds) + "\n")
            head_target = f"refs/heads/{line}" if f"refs/heads/{line}" in visible_refs else f"refs/heads/{self.default_branch}"
            run_git(vp, "symbolic-ref", "HEAD", head_target)
        return vp

    def advance_branch(
        self,
        branch: str,
        new_sha: str,
        old_sha: str | None = None,
        group: str | None = None,
    ) -> str:
        """Atomically CAS-advance `refs/heads/<branch>` and refresh group view if embargoed."""
        with self._branch_locks[branch]:
            args = ["update-ref", f"refs/heads/{branch}", new_sha]
            if old_sha is not None:
                args.append(old_sha)
            run_git(self.store_path, *args)
        if group:
            self._grp(group).branch_tips[branch] = new_sha
        if self._embargo_active and group:
            self.sync_group_view(group)
        return new_sha

    def record_push(self, rt: Any, seat: str, sha: str, ref: str, nbytes: int = 0) -> Event:
        """Record a validated seat push as an immutable `git.push` event in SQLite."""
        info = rt.seats.get(seat, {})
        grp = info.get("group", "all")
        return rt.append(
            "git_repo",
            "git.push",
            {"seat": seat, "sha": sha, "ref": ref, "bytes": int(nbytes)},
            key=f"#push:{seat}:{sha}",
            group=grp,
        )

    def _validate_tree(self, tree_ish: str) -> tuple[dict[str, tuple[str, str, int]], int]:
        check_path, check_mode, check_collisions, _ = _path_helpers()
        items = ls_tree_entries(self.store_path, tree_ish)
        if len(items) > self.max_tree_files:
            raise Refusal("too_large", f"tree exceeds max_tree_files ({self.max_tree_files})")
        total = 0
        by_path: dict[str, tuple[str, str, int]] = {}
        for mode, sha, size, path in items:
            check_mode(mode)
            check_path(path)
            total += size
            if total > self.max_tree_bytes:
                raise Refusal("too_large", f"tree exceeds max_tree_bytes ({self.max_tree_bytes})")
            by_path[path] = (mode, sha, size)
        check_collisions(by_path)
        return by_path, total

    def _merge_tree_with_conflicts(self, old_tip: str, commit: str) -> tuple[str | None, list[str]]:
        """Run bare `git merge-tree --write-tree --name-only --no-messages <old_tip> <commit>`."""
        p = subprocess.run(
            ["git", "--git-dir", str(self.store_path), "merge-tree", "--write-tree", "--name-only", "--no-messages", old_tip, commit],
            capture_output=True,
            text=True,
            env={**os.environ, **GIT_ENV},
        )
        lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        if p.returncode == 0 and lines:
            return lines[0].split()[0], []
        # Extract conflicting paths (lines after the tree SHA line)
        conflicts = [ln for ln in lines[1:] if not ln.startswith("CONFLICT")]
        if not conflicts and lines:
            # Fallback for older git output without --name-only
            for ln in lines[1:]:
                if " in " in ln:
                    conflicts.append(ln.rsplit(" in ", 1)[-1].strip())
        return None, sorted(set(conflicts))

    def land_commit_sync(self, rt: Any, ev: Event) -> Event:
        """Execute bare merge-tree + path/mode validation + optional off-lock verify + CAS update-ref."""
        commit = ev.body["commit"]
        branch = ev.body.get("branch") or self.group_branch(ev.group)
        message = ev.body.get("message") or f"land {commit[:12]} by {ev.by}"

        for _attempt in range(5):
            with self._branch_locks[branch]:
                old_tip = self.branch_tip(branch)
                if old_tip is None:
                    return rt.append(
                        "git_repo",
                        "git.conflict",
                        {
                            "branch": branch,
                            "commit": commit,
                            "tip": None,
                            "by": ev.by,
                            "conflicts": [],
                            "reason": f"unknown branch {branch!r}",
                        },
                        key=f"#land:{ev.seq}",
                        on=ev.seq,
                        group=ev.group,
                    )

                if old_tip == commit:
                    return rt.append(
                        "git_repo",
                        "git.landed",
                        {"branch": branch, "commit": commit, "tip": old_tip, "old_tip": old_tip, "by": ev.by},
                        key=f"#land:{ev.seq}",
                        on=ev.seq,
                        group=ev.group,
                    )

                base = run_git(self.store_path, "merge-base", old_tip, commit, check=False)
                if base is None:
                    return rt.append(
                        "git_repo",
                        "git.conflict",
                        {
                            "branch": branch,
                            "commit": commit,
                            "tip": old_tip,
                            "by": ev.by,
                            "conflicts": [],
                            "reason": "no common history with branch",
                        },
                        key=f"#land:{ev.seq}",
                        on=ev.seq,
                        group=ev.group,
                    )

                tree_sha, conflicts = self._merge_tree_with_conflicts(old_tip, commit)
                if tree_sha is None:
                    return rt.append(
                        "git_repo",
                        "git.conflict",
                        {
                            "branch": branch,
                            "commit": commit,
                            "tip": old_tip,
                            "by": ev.by,
                            "conflicts": conflicts,
                            "reason": "merge_conflict",
                        },
                        key=f"#land:{ev.seq}",
                        on=ev.seq,
                        group=ev.group,
                    )

                try:
                    self._validate_tree(tree_sha)
                except Refusal as ref:
                    return rt.append(
                        "git_repo",
                        "git.conflict",
                        {
                            "branch": branch,
                            "commit": commit,
                            "tip": old_tip,
                            "by": ev.by,
                            "conflicts": [],
                            "reason": f"{ref.kind}: {ref.text}",
                        },
                        key=f"#land:{ev.seq}",
                        on=ev.seq,
                        group=ev.group,
                    )

            # Optional single-item off-lock sandboxed verification
            if self.verify_cmd:
                ok, verify_out = self.verify_fn(self.store_path, tree_sha, self.verify_cmd, self.verify_timeout)
                if not ok:
                    return rt.append(
                        "git_repo",
                        "git.conflict",
                        {
                            "branch": branch,
                            "commit": commit,
                            "tip": old_tip,
                            "by": ev.by,
                            "conflicts": [],
                            "reason": "verify_failed",
                            "verify_output": verify_out,
                        },
                        key=f"#land:{ev.seq}",
                        on=ev.seq,
                        group=ev.group,
                    )

            # Re-acquire lock and CAS update-ref
            with self._branch_locks[branch]:
                cur_tip = self.branch_tip(branch)
                if cur_tip != old_tip:
                    continue
                cand_tree = run_git(self.store_path, "rev-parse", f"{commit}^{{tree}}")
                if base == old_tip and tree_sha == cand_tree:
                    new_sha = commit
                else:
                    new_sha = commit_tree(self.store_path, tree_sha, [old_tip, commit], message, author=ev.by)
                p = subprocess.run(
                    ["git", "--git-dir", str(self.store_path), "update-ref", f"refs/heads/{branch}", new_sha, old_tip],
                    capture_output=True,
                    text=True,
                    env={**os.environ, **GIT_ENV},
                )
                if p.returncode != 0:
                    continue

            if self._embargo_active and ev.group:
                self.sync_group_view(ev.group)

            return rt.append(
                "git_repo",
                "git.landed",
                {
                    "branch": branch,
                    "commit": commit,
                    "tip": new_sha,
                    "old_tip": old_tip,
                    "by": ev.by,
                },
                key=f"#land:{ev.seq}",
                on=ev.seq,
                group=ev.group,
            )

        return rt.append(
            "git_repo",
            "git.conflict",
            {
                "branch": branch,
                "commit": commit,
                "tip": self.branch_tip(branch),
                "by": ev.by,
                "conflicts": [],
                "reason": "cas_contention",
            },
            key=f"#land:{ev.seq}",
            on=ev.seq,
            group=ev.group,
        )

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        st = self._grp(ev.group)
        body = ev.body

        if kind == "git.push":
            seat = body.get("seat") or ev.by
            sha = body.get("sha")
            if seat and sha:
                st.pushed_by_seat[seat].add(sha)
                st.commit_author.setdefault(sha, seat)
                st.latest_seat_head[seat] = sha
                st.total_pushes += 1
        elif kind == "git.landed":
            if ev.on is not None:
                self._settled_land_seqs.add(ev.on)
            branch = body.get("branch", self.default_branch)
            tip = body.get("tip")
            if tip:
                st.branch_tips[branch] = tip
            st.total_lands += 1
            st.lands.append(
                {
                    "seq": ev.seq,
                    "ts": ev.ts,
                    "tick": ev.tick,
                    "branch": branch,
                    "commit": body.get("commit"),
                    "tip": tip,
                    "by": body.get("by"),
                }
            )
        elif kind == "git.conflict":
            if ev.on is not None:
                self._settled_land_seqs.add(ev.on)
            st.conflicts.append(
                {
                    "seq": ev.seq,
                    "ts": ev.ts,
                    "tick": ev.tick,
                    "branch": body.get("branch"),
                    "commit": body.get("commit"),
                    "by": body.get("by"),
                    "conflicts": list(body.get("conflicts") or ()),
                    "reason": body.get("reason"),
                }
            )
        elif kind == "a.git.land":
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
        commit = act.body["commit"]
        if not SHA_RE.match(commit):
            return Refusal("bad_schema", "commit must be a 40-char lowercase hex SHA")
        branch = act.body.get("branch")
        if branch is not None:
            if not BRANCH_RE.match(branch) or ".." in branch or branch.endswith("/") or branch.endswith(".lock"):
                return Refusal("bad_schema", f"invalid branch name {branch!r}")
            if self._embargo_active and branch != self.group_branch(act.group):
                return Refusal("embargoed", f"group {act.group!r} may only land on its own branch", 403)
        if not self.has_push(act.by, commit, group=act.group):
            return Refusal("not_pushed", f"commit {commit[:12]} was not pushed by seat {act.by!r}")
        return None

    async def on_start(self, rt: Any) -> None:
        self._server_rt = rt
        sync_rt = getattr(rt, "rt", None) or getattr(rt, "runtime", rt)
        folder = Path(getattr(rt, "folder", sync_rt.folder))
        config = getattr(rt, "config", sync_rt.config) or {}
        seed = self.seed_path or (Path(config["seed_path"]) if config.get("seed_path") else None)
        embargo = bool(getattr(sync_rt, "embargoed", False)) or "embargo" in sync_rt.exts.by_name
        groups_cfg = config.get("groups") or [{"name": g} for g in sorted(sync_rt.groups)]
        self.init_store(folder, seed_path=seed, groups=groups_cfg, embargo_active=embargo)

        self._loop = asyncio.get_running_loop()
        self._http_sem = asyncio.Semaphore(self.http_concurrency)
        self._land_queue = asyncio.Queue()
        while self._pending_lands:
            pending_ev = self._pending_lands.popleft()
            if pending_ev.seq not in self._settled_land_seqs:
                self._land_queue.put_nowait(pending_ev)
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
                sync_rt.append(
                    "git_repo",
                    "git.conflict",
                    {
                        "branch": ev.body.get("branch") or self.group_branch(ev.group),
                        "commit": ev.body.get("commit"),
                        "by": ev.by,
                        "conflicts": [],
                        "reason": f"merge_error: {exc}",
                    },
                    key=f"#land:{ev.seq}",
                    on=ev.seq,
                    group=ev.group,
                )
            finally:
                self._land_queue.task_done()

    async def drain(self) -> None:
        """Wait until all queued `git.land` items finish processing."""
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
        now = time.monotonic()
        dq = self._push_times[seat]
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
                import base64

                try:
                    raw = base64.b64decode(auth[6:].strip()).decode("utf-8")
                    user, _, token = raw.partition(":")
                except Exception as exc:
                    raise Refusal("stale_token", "invalid basic auth", 403) from exc
                info = sync_rt.verify_seat_token(token)
                if user and user != info["name"]:
                    raise Refusal("stale_token", "mismatched basic auth user", 403)
                return info
            return rt.auth_seat(request)

        def _auth_error_response(ref: Refusal) -> Response:
            headers = {"WWW-Authenticate": 'Basic realm="swarmory"'} if ref.status == 401 else None
            return JSONResponse({"error": ref.kind, "text": ref.text}, status_code=ref.status, headers=headers)

        async def handle_seed_bundle(request: Request) -> Response:
            try:
                _auth_git_seat(request)
            except Refusal as ref:
                return _auth_error_response(ref)
            if self._seed_bundle is None or not self._seed_bundle.exists():
                return JSONResponse({"error": "not_found", "text": "seed.bundle not available"}, status_code=404)
            return FileResponse(str(self._seed_bundle), media_type="application/octet-stream", filename="seed.bundle")

        async def handle_internal_push(request: Request) -> Response:
            try:
                rt.auth_gw(request)
            except Refusal as ref:
                return JSONResponse({"error": ref.kind, "text": ref.text}, status_code=ref.status)
            data = await request.json()
            seat = str(data.get("seat", ""))
            sha = str(data.get("sha", ""))
            ref = str(data.get("ref", ""))
            nbytes = int(data.get("bytes", 0))
            if seat not in sync_rt.seats or not SHA_RE.match(sha) or ref != f"refs/seats/{seat}/head":
                return JSONResponse({"error": "bad_schema", "text": "invalid push record"}, status_code=400)
            ev = self.record_push(sync_rt, seat, sha, ref, nbytes)
            return JSONResponse({"ok": True, "seq": ev.seq, "seat": seat, "sha": sha})

        async def handle_git_http(request: Request) -> Response:
            try:
                seat_info = _auth_git_seat(request)
            except Refusal as ref:
                return _auth_error_response(ref)
            seat = seat_info["name"]
            grp = seat_info["group"]
            rest = "/" + request.path_params["path"].lstrip("/")
            if rest not in GIT_PATHS:
                return JSONResponse({"error": "not_found", "text": f"disallowed git path {rest}"}, status_code=404)

            query = request.url.query
            svc = parse_qs(query).get("service")
            method = request.method.upper()
            if rest == "/info/refs":
                if method != "GET" or not svc or len(svc) != 1 or svc[0] not in GIT_SERVICES:
                    return JSONResponse({"error": "unauthorized_verb", "text": "disallowed git service"}, status_code=403)
            elif method != "POST":
                return JSONResponse({"error": "unauthorized_verb", "text": "disallowed git method"}, status_code=403)

            is_push = rest == "/git-receive-pack"
            if is_push:
                if not self._check_push_rate(seat):
                    return JSONResponse({"error": "rate_limited", "text": "push rate limit exceeded"}, status_code=429)
                cl_hdr = request.headers.get("content-length")
                if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > self.max_push_bytes:
                    return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)

            sem = self._http_sem or asyncio.Semaphore(self.http_concurrency)
            async with sem:
                return await self._serve_git_backend(request, sync_rt, rt, seat, grp, rest, query, is_push)

        return [
            Route("/seed.bundle", handle_seed_bundle, methods=["GET"]),
            Route("/internal/push", handle_internal_push, methods=["POST"]),
            Route("/git/{path:path}", handle_git_http, methods=["GET", "POST"]),
        ]

    async def _serve_git_backend(
        self,
        request: Request,
        sync_rt: Any,
        server_rt: Any,
        seat: str,
        grp: str,
        rest: str,
        query: str,
        is_push: bool,
    ) -> Response:
        if self._embargo_active:
            repo_dir = await asyncio.to_thread(self.sync_group_view, grp, sync_rt)
            project_root = repo_dir.parent
            path_info = f"/{grp}.git{rest}"
        else:
            repo_dir = self.store_path
            project_root = repo_dir.parent
            path_info = f"/{repo_dir.name}{rest}"

        push_out_path = ""
        if is_push:
            fd, push_out_path = tempfile.mkstemp(prefix=f"sw-push-{seat}-", suffix=".json")
            os.close(fd)

        cl = request.headers.get("content-length")
        buffered_body: bytes | None = None
        if not cl and request.method.upper() == "POST":
            # Modal/HTTP2 reverse proxies often strip Content-Length and use chunked TE;
            # git http-backend CGI requires CONTENT_LENGTH to read stdin reliably.
            chunks = bytearray()
            async for chunk in request.stream():
                if not chunk:
                    continue
                if len(chunks) + len(chunk) > self.max_push_bytes:
                    if push_out_path:
                        Path(push_out_path).unlink(missing_ok=True)
                    return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)
                chunks.extend(chunk)
            buffered_body = bytes(chunks)
            cl = str(len(buffered_body))

        cfg_params = " ".join(
            f"'{k}={v}'" for k, v in (*GIT_BARE_CONFIG, ("receive.maxInputSize", str(self.max_push_bytes)))
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            **GIT_ENV,
            "GIT_PROJECT_ROOT": str(project_root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path_info,
            "REQUEST_METHOD": request.method.upper(),
            "QUERY_STRING": query,
            "CONTENT_TYPE": request.headers.get("content-type", ""),
            "REMOTE_USER": seat,
            "REMOTE_ADDR": "127.0.0.1",
            "GIT_CONFIG_PARAMETERS": cfg_params,
            "SWARMORY_SEAT": seat,
            "SWARMORY_STORE": str(self.store_path),
            "SWARMORY_GROUP_VIEW": "1" if self._embargo_active else "0",
            "SWARMORY_MAX_UNCOMPRESSED": str(self.max_uncompressed_bytes),
            "SWARMORY_PUSH_OUT": push_out_path,
            "SWARMORY_INTERNAL_URL": self.internal_url,
            "SWARMORY_GW_AUTH": getattr(server_rt, "gw_auth", ""),
        }
        if cl:
            env["CONTENT_LENGTH"] = cl
        if ce := request.headers.get("content-encoding"):
            env["HTTP_CONTENT_ENCODING"] = ce
        if gp := request.headers.get("git-protocol"):
            env["HTTP_GIT_PROTOCOL"] = gp

        proc = await asyncio.create_subprocess_exec(
            "git", "http-backend",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        too_large = False
        streamed = 0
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
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                proc.stdin.close()

        if too_large:
            await proc.wait()
            if push_out_path:
                Path(push_out_path).unlink(missing_ok=True)
            return JSONResponse({"error": "too_large", "text": "push exceeds max_push_bytes"}, status_code=413)

        # Read CGI headers
        headers: dict[str, str] = {}
        while True:
            line = await proc.stdout.readline()
            if line in (b"", b"\r\n", b"\n"):
                break
            if b":" in line:
                k, v = line.decode("latin-1").split(":", 1)
                headers[k.strip()] = v.strip()

        status = int(headers.pop("Status", "200").split()[0])
        body = await proc.stdout.read()
        rc = await proc.wait()

        if is_push and push_out_path:
            try:
                pfile = Path(push_out_path)
                if rc == 0 and pfile.exists() and pfile.stat().st_size > 0:
                    rec = json.loads(pfile.read_text(encoding="utf-8"))
                    if not self.internal_url:
                        self.record_push(sync_rt, rec["seat"], rec["sha"], rec["ref"], rec.get("bytes", streamed))
            finally:
                Path(push_out_path).unlink(missing_ok=True)

        if not headers and rc != 0:
            status = 500
        return Response(content=body, status_code=status, headers=headers)

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))

        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]

        if target_group is not None:
            return self._snapshot_group(target_group, compact)

        return {
            "embargo_views": self._embargo_active,
            "groups": {
                grp: self._snapshot_group(grp, compact)
                for grp in sorted(set(self._groups) | set(view.groups))
            },
        }

    def _snapshot_group(self, grp: str, compact: bool) -> dict[str, Any]:
        st = self._grp(grp)
        branch = self.group_branch(grp)
        tip = st.branch_tips.get(branch) or self.branch_tip(branch)
        out: dict[str, Any] = {
            "group": grp,
            "branch": branch,
            "tip": tip,
            "total_pushes": st.total_pushes,
            "total_lands": st.total_lands,
            "recent_lands": list(st.lands)[-5 if compact else -20:],
        }
        if not compact:
            out["seat_heads"] = dict(st.latest_seat_head)
            out["recent_conflicts"] = list(st.conflicts)[-20:]
        return out

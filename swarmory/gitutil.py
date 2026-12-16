"""Shared bare-git subprocess helpers (tree inspection, validation, commit creation, extraction)."""
from __future__ import annotations

from collections.abc import Iterable
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Any
import unicodedata

from swarmory.core.auth import Refusal
from swarmory.paths import check_collisions, check_mode, check_path, in_paths

GIT_ENV: dict[str, str] = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
COMMIT_DATE = "1700000000 +0000"


def run_git(
    repo: Path,
    *args: str,
    input: bytes | str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    text: bool = True,
) -> Any:
    """Run a `git --git-dir <repo>` command with isolated git config."""
    p = subprocess.run(
        ["git", "--git-dir", str(repo), *args],
        input=input,
        capture_output=True,
        text=text,
        env={**os.environ, **GIT_ENV, **(env or {})},
    )
    if check and p.returncode != 0:
        err = p.stderr if text else p.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)}: {err.strip()}")
    return (p.stdout.strip() if text else p.stdout) if p.returncode == 0 else None


def ls_tree_entries(repo: Path, tree_ish: str) -> list[tuple[str, str, int, str]]:
    """Return `(mode, sha, size, path)` entries recursively for `tree_ish`."""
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
    """Validate modes, paths, collisions, optional file/byte caps, and return `(by_path, bytes)`."""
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


def validate_merge_tree(repo: Path, old_tip: str, tree_sha: str, max_files: int, max_bytes: int) -> None:
    """Validate modes/paths/collisions on entries added or modified relative to `old_tip`, plus whole-tree caps."""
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
    """Write a git tree object from `{path: (mode, blob_sha, size)}` using an isolated temp index."""
    idx = repo / f"tmp-{threading.get_ident()}-{time.monotonic_ns()}.index"
    try:
        lines = "".join(f"{m} {s}\t{p}\n" for p, (m, s, _) in sorted(entries.items()))
        run_git(repo, "update-index", "--index-info", input=lines, env={"GIT_INDEX_FILE": str(idx)})
        return str(run_git(repo, "write-tree", env={"GIT_INDEX_FILE": str(idx)}))
    finally:
        idx.unlink(missing_ok=True)


def commit_tree(repo: Path, tree: str, parents: list[str], message: str, author: str = "swarmory") -> str:
    """Create a deterministic commit object in bare `repo` pointing to `tree` and `parents`."""
    env = {
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author}@swarmory",
        "GIT_AUTHOR_DATE": COMMIT_DATE,
        "GIT_COMMITTER_NAME": "swarmory",
        "GIT_COMMITTER_EMAIL": "swarmory@local",
        "GIT_COMMITTER_DATE": COMMIT_DATE,
    }
    args = ["commit-tree", tree, *[x for p in parents for x in ("-p", p)], "-m", message]
    return str(run_git(repo, *args, env=env))


def extract_tree_to_dir(repo: Path, tree_ish: str, dest: Path, *, paths: Iterable[str] | None = None) -> None:
    """Extract `tree_ish` (or selected `paths`) from bare `repo` into `dest` via `git archive` with safe tar data filtering."""
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "--git-dir", str(repo), "archive", "--format=tar", tree_ish]
    if paths:
        cmd.extend(["--", *paths])
    with tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=err_f,
            env={**os.environ, **GIT_ENV},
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


def read_git_blob_checked(
    store_path: Path,
    commit: str,
    path: str,
    max_bytes: int,
) -> tuple[str | None, Refusal | None]:
    """Read a UTF-8 blob at `<commit>:<path>` from bare `store_path`, enforcing `max_bytes`."""
    spec = f"{commit}:{path}"
    meta = run_git(store_path, "cat-file", "--batch-check=%(objecttype) %(objectsize)", input=f"{spec}\n", check=False)
    parts = (meta or "").split()
    if len(parts) != 2 or parts[0] != "blob" or not parts[1].isdigit():
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)
    size = int(parts[1])
    if size > max_bytes:
        return None, Refusal("too_large", f"file {path!r} ({size} bytes) exceeds max_bytes ({max_bytes})", 413)
    raw = run_git(store_path, "cat-file", "blob", spec, check=False, text=False)
    if raw is None:
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)
    if len(raw) > max_bytes:
        return None, Refusal("too_large", f"file {path!r} ({len(raw)} bytes) exceeds max_bytes ({max_bytes})", 413)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, Refusal("bad_schema", f"file {path!r} must be valid UTF-8")


def git_diff_bytes(run_dir: Path, *, branch: str = "main", stat: bool = False) -> bytes:
    from swarmory.reader import ref_events

    store = Path(run_dir).resolve() / "store.git"
    if not store.is_dir():
        raise FileNotFoundError(f"no git store in {run_dir}")
    # A writer could have moved the branch just before crashing or rolling back.
    # Pin this export to the last committed receipt, even while the run is live.
    tip = next((e.body["tip"] for e in reversed(ref_events(run_dir)) if e.body.get("branch") == branch), None)
    if not tip:
        if run_git(store, "show-ref", "--verify", f"refs/heads/{branch}", check=False) is None:
            raise FileNotFoundError(f"unknown branch {branch!r}")
        return b""
    flags = ["--stat"] if stat else ["--full-index", "--binary"]
    return run_git(store, "diff", "--no-ext-diff", "--no-textconv", *flags, f"refs/seed..{tip}", "--", text=False)


def git_diff_run(run_dir: Path, *, branch: str = "main", stat: bool = False) -> str:
    """Text preview only. Preserve the original bytes for export and apply."""
    return git_diff_bytes(run_dir, branch=branch, stat=stat).decode("utf-8", errors="replace")


def git_apply_run(run_dir: Path, target_repo: Path, *, branch: str = "main", check_only: bool = False) -> bytes:
    if not (patch := git_diff_bytes(run_dir, branch=branch)):
        return b""
    subprocess.run(["git", "-C", str(Path(target_repo).resolve()), "apply", *(["--check"] if check_only else [])], input=patch, check=True)
    return patch

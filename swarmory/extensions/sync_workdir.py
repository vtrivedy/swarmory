"""SyncWorkdir ServiceExtension: asynchronously syncs landed trunk commits back into a live directory."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
import shutil
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import BaseExtension, Event, RunView
from swarmory.extensions.view import unwrap_runtime
from swarmory.gitutil import extract_tree_to_dir, run_git
from swarmory.paths import check_path
from swarmory.verifier import compute_commit_delta

logger = logging.getLogger(__name__)


def _safe_unresolved_child(target: Path, rel: str) -> Path | None:
    """Validate `rel` inside `target` without following any symlink component."""
    try:
        check_path(rel)
    except Refusal:
        return None
    dst = target / rel
    cur = dst.parent
    while cur != target:
        if cur.is_symlink() or target not in cur.parents:
            return None
        cur = cur.parent
    resolved_parent = dst.parent.resolve()
    if resolved_parent != target and target not in resolved_parent.parents:
        return None
    return dst


def _prune_empty_parents(path: Path, target: Path) -> None:
    parent = path.parent
    while parent != target and target in parent.parents:
        if parent.is_symlink():
            break
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def sync_commit_to_dir(
    store_path: Path,
    commit_sha: str,
    target_dir: Path,
    *,
    base_ref: str = "refs/seed",
) -> dict[str, int]:
    """Apply the delta between `base_ref` and `commit_sha` from `store_path` into `target_dir`."""
    target = Path(target_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    has_base = bool(run_git(store_path, "rev-parse", "-q", "--verify", base_ref, check=False))
    if not has_base:
        extract_tree_to_dir(store_path, commit_sha, target)
        return {"removed": 0, "uploaded": 1}

    remove_paths, upload_paths = compute_commit_delta(store_path, commit_sha, base_ref=base_ref)
    removed = 0
    for rel in remove_paths:
        dst = _safe_unresolved_child(target, rel)
        if dst is None:
            continue
        if dst.is_symlink() or not dst.is_dir():
            dst.unlink(missing_ok=True)
        else:
            shutil.rmtree(dst, ignore_errors=True)
        _prune_empty_parents(dst, target)
        removed += 1

    for off in range(0, len(upload_paths), 200):
        extract_tree_to_dir(store_path, commit_sha, target, paths=upload_paths[off : off + 200])
    return {"removed": removed, "uploaded": len(upload_paths)}


def _latest_agent_head(store_path: Path) -> str | None:
    out = run_git(
        store_path,
        "for-each-ref",
        "--sort=-committerdate",
        "--format=%(objectname)",
        "refs/agents/*/head",
        check=False,
    )
    if not out:
        return None
    for line in out.splitlines():
        if sha := line.strip():
            return sha
    return None


class SyncWorkdirExtension(BaseExtension):
    """Syncs landed commits from `branch` into `target_dir` via a background worker task."""

    name = "sync_workdir"
    needs: tuple[str, ...] = ()

    def __init__(
        self,
        target_dir: str = "/app",
        branch: str = "main",
        fallback_to_agent_head: bool = True,
    ) -> None:
        self.target_dir = str(target_dir or "/app")
        self.branch = str(branch or "main")
        self.fallback_to_agent_head = bool(fallback_to_agent_head)
        self._store_path: Path | None = None
        self._last_synced: str | None = None
        self._queue: asyncio.Queue[str | None] | None = None
        self._worker_task: asyncio.Task[Any] | None = None

    def _resolve_store(self, rt_or_srv: Any) -> Path | None:
        if self._store_path is not None and self._store_path.is_dir():
            return self._store_path
        rt = unwrap_runtime(rt_or_srv)
        ws = getattr(rt, "workspace", None) if rt is not None else None
        sp = getattr(ws, "maybe_store_path", None)
        if sp is not None and sp.is_dir():
            self._store_path = sp
            return sp
        return None

    def _do_sync(self, store: Path, sha: str) -> None:
        if not sha or sha == self._last_synced:
            return
        sync_commit_to_dir(store, sha, Path(self.target_dir), base_ref=self._last_synced or "refs/seed")
        self._last_synced = sha

    async def _worker(self) -> None:
        assert self._queue is not None
        while True:
            sha = await self._queue.get()
            try:
                if sha is None:
                    return
                if self._store_path is not None and self._store_path.is_dir():
                    await asyncio.to_thread(self._do_sync, self._store_path, sha)
            except Exception:
                logger.exception("sync_workdir failed for %s", sha)
            finally:
                self._queue.task_done()

    async def on_start(self, rt_or_srv: Any) -> None:
        rt = unwrap_runtime(rt_or_srv)
        ws = getattr(rt, "workspace", None) if rt is not None else None
        if ws is None or getattr(ws, "mode", None) != "git":
            raise RuntimeError("sync_workdir extension requires [workspace] mode = 'git'")
        self._resolve_store(rt_or_srv)
        if rt is not None and callable(getattr(rt, "bind_service_loop", None)):
            rt.bind_service_loop(asyncio.get_running_loop(), rt_or_srv)
        self._queue = asyncio.Queue()
        self._worker_task = asyncio.create_task(self._worker())

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        if self._queue is None:
            return
        for ev in events:
            if ev.kind != "git.landed":
                continue
            if str(ev.body.get("branch") or "main") != self.branch:
                continue
            if sha := str(ev.body.get("tip") or ev.body.get("commit") or ""):
                self._queue.put_nowait(sha)

    async def on_stop(self, rt_or_srv: Any, reason: str) -> None:
        rt = unwrap_runtime(rt_or_srv)
        ws = getattr(rt, "workspace", None) if rt is not None else None
        drain_fn = getattr(ws, "drain", None)
        if callable(drain_fn):
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(drain_fn(), timeout=10.0)
        if rt is not None and callable(getattr(rt, "flush_commits", None)):
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(rt.flush_commits(), timeout=5.0)

        if self._queue is not None and self._worker_task is not None:
            self._queue.put_nowait(None)
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
        self._worker_task = None
        self._queue = None

        store = self._resolve_store(rt_or_srv)
        if store is None:
            return
        seed_sha = run_git(store, "rev-parse", "-q", "--verify", "refs/seed", check=False) or ""
        main_sha = run_git(store, "rev-parse", "-q", "--verify", f"refs/heads/{self.branch}", check=False) or ""
        target_sha = main_sha
        if self.fallback_to_agent_head and (not target_sha or target_sha == seed_sha):
            if (cand := _latest_agent_head(store)) and cand != seed_sha:
                target_sha = cand
        if target_sha and target_sha != seed_sha:
            await asyncio.to_thread(self._do_sync, store, target_sha)

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        return "\n".join([
            f"## Task Workspace Sync (`{self.target_dir}`)",
            "",
            f"- Your current working directory is an isolated git clone of `{self.target_dir}`.",
            f"- Create and edit files here using relative paths (never write straight to `{self.target_dir}`) so teammates do not overwrite each other.",
            f"- Commit, push, and run `swarmory act git.land` as soon as you have a working version or improvement. Every land onto `{self.branch}` automatically syncs into `{self.target_dir}` for final grading.",
        ])

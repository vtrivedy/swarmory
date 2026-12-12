"""SyncWorkdir ServiceExtension: asynchronously syncs landed trunk commits back into a live directory."""
from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import BaseExtension, Event, RouteDirective, RunView
from swarmory.extensions.view import unwrap_runtime
from swarmory.gitutil import extract_tree_to_dir, run_git
from swarmory.paths import check_path
from swarmory.verifier import compute_commit_delta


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


class SyncWorkdirExtension(BaseExtension):
    """Syncs landed commits from `branch` into `target_dir` in commit order."""

    name = "sync_workdir"
    needs: tuple[str, ...] = ()

    def __init__(
        self,
        target_dir: str = "/app",
        branch: str = "main",
        fallback_to_agent_head: bool = False,
    ) -> None:
        self.target_dir = str(target_dir or "/app")
        self.branch = str(branch or "main")
        self.fallback_to_agent_head = bool(fallback_to_agent_head)
        self._store_path: Path | None = None
        self._last_synced: str | None = None
        self._lock = asyncio.Lock()

    def _do_sync(self, store: Path, sha: str) -> None:
        if not sha or sha == self._last_synced:
            return
        sync_commit_to_dir(store, sha, Path(self.target_dir), base_ref=self._last_synced or "refs/seed")
        self._last_synced = sha

    async def on_start(self, rt_or_srv: Any) -> None:
        rt = unwrap_runtime(rt_or_srv)
        if not rt.workspace.is_git:
            raise RuntimeError("sync_workdir requires a Git workspace")
        self._store_path = rt.workspace.store_path
        rt.bind_service_loop(asyncio.get_running_loop(), rt_or_srv)

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        for ev in events:
            if ev.kind == "git.landed" and ev.body["branch"] == self.branch and self._store_path:
                async with self._lock:
                    await asyncio.to_thread(self._do_sync, self._store_path, ev.body["tip"])

    async def on_stop(self, rt_or_srv: Any, reason: str) -> None:
        rt = unwrap_runtime(rt_or_srv)
        await rt.flush_commits()
        ws = rt.workspace
        team = next((t for t in rt.teams if ws.team_branch(t) == self.branch), None)
        if team:
            target, source = ws.grading_target(team, fallback=self.fallback_to_agent_head)
        else:
            target, source = ws.branch_tip(self.branch), "branch"
        if target and target != ws.seed_sha():
            await asyncio.to_thread(self._do_sync, ws.store_path, target)
            rt.append("sync_workdir", "sync_workdir.exported",
                      {"branch": self.branch, "commit": target, "source": source}, team=team)

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        return RouteDirective(topics=()) if ev.kind == "sync_workdir.exported" else None

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        return "\n".join([
            f"## Task Workspace Sync (`{self.target_dir}`)",
            "",
            f"- Your current working directory is an isolated git clone of `{self.target_dir}`.",
            f"- Create and edit files here using relative paths (never write straight to `{self.target_dir}`) so teammates do not overwrite each other.",
            f"- Commit, push, and run `swarmory act git.land` as soon as you have a working version or improvement. Every land onto `{self.branch}` automatically syncs into `{self.target_dir}` for final grading.",
        ])

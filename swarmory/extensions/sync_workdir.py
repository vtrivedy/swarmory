"""SyncWorkdir ServiceExtension: asynchronously syncs merged trunk commits back into a live directory."""
from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
from typing import Any

from swarmory.core import BaseExtension, Event, Refusal, RouteDirective, RunView, unwrap_runtime
from swarmory.gitutil import extract_tree_to_dir, run_git
from swarmory.paths import check_path
from swarmory.verifier import compute_commit_delta, grading_target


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
    """Syncs merged commits from `branch` into `target_dir` in commit order."""

    name = "sync_workdir"
    replay_fields = ("branch",)
    needs = ("git",)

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
        self._desired_tip: str | None = None
        self._lock = asyncio.Lock()

    def apply_event(self, ev: Event) -> None:
        if ev.kind in ("git.merged", "git.reset") and ev.body["branch"] == self.branch:
            self._desired_tip = ev.body["tip"]
        elif ev.kind == "sync_workdir.exported" and ev.body["branch"] == self.branch:
            self._last_synced = ev.body["commit"]

    async def _sync(self, rt: Any, *, fallback: str | None = None, source: str = "branch") -> None:
        # A callback can run late. Always export the newest committed state.
        async with self._lock:
            target = fallback or self._desired_tip
            if not self._store_path or not target or target == self._last_synced:
                return
            await asyncio.to_thread(sync_commit_to_dir, self._store_path, target, Path(self.target_dir),
                                    base_ref=self._last_synced or "refs/seed")
            git = rt.ext("git")
            team = next((t for t in sorted(rt.teams) if git.team_branch(t) == self.branch), None)
            rt.append(self.name, "sync_workdir.exported",
                      {"branch": self.branch, "commit": target, "source": source}, team=team)

    async def on_start(self, rt_or_srv: Any) -> None:
        rt = unwrap_runtime(rt_or_srv)
        git = rt.ext("git")
        self._last_synced = self._last_synced or git.seed_sha()
        self._store_path = git.store_path
        await self._sync(rt)

    async def on_commit(self, events: list[Event], srt: Any) -> None:
        if any(ev.kind in ("git.merged", "git.reset") and ev.body["branch"] == self.branch for ev in events):
            await self._sync(unwrap_runtime(srt))

    async def on_stop(self, rt_or_srv: Any, reason: str) -> None:
        rt = unwrap_runtime(rt_or_srv)
        await rt.flush_commits()
        git = rt.ext("git")
        team = next((t for t in sorted(rt.teams) if git.team_branch(t) == self.branch), None)
        if team and self.fallback_to_agent_head:
            target, source = grading_target(git, team, fallback=True)
            await self._sync(rt, fallback=target, source=source)
        else:
            await self._sync(rt)

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        return RouteDirective(topics=()) if ev.kind == "sync_workdir.exported" else None

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        return "\n".join([
            f"## Task directory sync (`{self.target_dir}`)",
            "",
            f"- Your current working directory is an isolated git clone of `{self.target_dir}`.",
            f"- Create and edit files here using relative paths (never write straight to `{self.target_dir}`) so teammates do not overwrite each other.",
            f"- Every accepted change on `{self.branch}` automatically syncs into `{self.target_dir}` for final grading.",
        ])

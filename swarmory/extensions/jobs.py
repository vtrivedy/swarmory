"""Jobs ServiceExtension: opt-in async Harbor/command runner with swarm & per-seat concurrency caps."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Callable

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RunView
from swarmory.extensions.view import scope_group


def _check_path(path: str) -> None:
    try:
        from swarmory.paths import check_path
        check_path(path)
    except ImportError:
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
            or any(p.casefold() in ("", ".", "..", ".git", ".gitattributes", ".gitmodules") for p in path.split("/"))
        ):
            raise Refusal("bad_path", f"disallowed path: {path!r}")


def default_job_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
    """Run Harbor CLI if task.toml + harbor exist, explicit `cmd` if provided, or `check.sh`."""
    target = (workdir / job["path"]).resolve()
    if not target.is_relative_to(workdir.resolve()) or not target.exists():
        return {"ok": False, "passed": 0, "total": job["attempts"], "error": f"path {job['path']!r} not found"}

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(workdir),
        "TMPDIR": str(workdir),
    }
    passed = 0
    trials: list[dict[str, Any]] = []
    harbor_bin = os.environ.get("HARBOR") or shutil.which("harbor")
    is_harbor = (target / "task.toml").is_file()
    attempts = int(job.get("attempts") or 1)

    for idx in range(attempts):
        try:
            if job.get("cmd"):
                p = subprocess.run(job["cmd"], cwd=str(target), env=env, capture_output=True, text=True, timeout=timeout)
                ok = p.returncode == 0
                trials.append({"attempt": idx + 1, "ok": ok, "rc": p.returncode, "out": p.stdout[-1000:]})
            elif is_harbor and harbor_bin and job.get("agent"):
                cmd = [
                    *harbor_bin.split(), "run", "-p", str(target), "-a", job["agent"],
                    *(["-m", job["model"]] if job.get("model") else []),
                    "-k", "1",
                ]
                p = subprocess.run(cmd, cwd=str(workdir), env=env, capture_output=True, text=True, timeout=timeout)
                ok = p.returncode == 0
                trials.append({"attempt": idx + 1, "ok": ok, "rc": p.returncode, "out": p.stdout[-1000:]})
            elif (target / "check.sh").is_file():
                p = subprocess.run(["sh", "check.sh"], cwd=str(target), env=env, capture_output=True, text=True, timeout=timeout)
                ok = p.returncode == 0
                trials.append({"attempt": idx + 1, "ok": ok, "rc": p.returncode, "out": p.stdout[-1000:]})
            else:
                ok = False
                trials.append({"attempt": idx + 1, "ok": False, "error": "no cmd, harbor CLI, or check.sh found"})
        except subprocess.TimeoutExpired:
            ok = False
            trials.append({"attempt": idx + 1, "ok": False, "error": f"timed out after {timeout}s"})
        passed += int(ok)

    return {"ok": bool(trials) and passed == len(trials), "passed": passed, "total": len(trials), "trials": trials}


class _GroupJobs:
    def __init__(self) -> None:
        self.counter: int = 0
        self.jobs: dict[str, dict[str, Any]] = {}
        self.seq_to_jid: dict[int, str] = {}
        self.active_by_seat: dict[str, int] = defaultdict(int)
        self.active_total: int = 0


class JobsExtension(BaseExtension):
    """Opt-in async Harbor/command job runner with swarm & per-seat concurrency caps."""

    name = "jobs"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(
        self,
        max_attempts: int = 10,
        max_concurrent_swarm: int = 8,
        max_concurrent_per_seat: int = 2,
        timeout_seconds: float = 300.0,
        runner_fn: Callable[[dict[str, Any], Path, float], dict[str, Any]] | None = None,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.max_concurrent_swarm = max(1, int(max_concurrent_swarm))
        self.max_concurrent_per_seat = max(1, int(max_concurrent_per_seat))
        self.timeout_seconds = float(timeout_seconds)
        self.runner_fn = runner_fn or default_job_runner
        self._groups: dict[str, _GroupJobs] = {}
        self._active_swarm: int = 0
        self._active_per_seat: dict[str, int] = defaultdict(int)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._sync_rt: Any = None
        self._swarm_sem: asyncio.Semaphore | None = None
        self._seat_sems: dict[str, asyncio.Semaphore] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._pending_jobs: list[tuple[str, str]] = []

        self.verbs = {
            "jobs.run": {
                "path": ("str", 256),
                "agent": ("opt", ("str", 64)),
                "model": ("opt", ("str", 128)),
                "cmd": ("opt", ("list", ("str", 256), 32)),
                "attempts": ("opt", ("int", 1, self.max_attempts)),
            },
            "jobs.cancel": {
                "job_id": ("str", 64),
            },
        }

    def _grp(self, group: str | None) -> _GroupJobs:
        key = group or "_global"
        st = self._groups.get(key)
        if st is None:
            st = _GroupJobs()
            self._groups[key] = st
        return st

    def state_for(self, group: str | None) -> _GroupJobs:
        return self._grp(group)

    def _seat_sem(self, seat: str) -> asyncio.Semaphore:
        sem = self._seat_sems.get(seat)
        if sem is None:
            sem = asyncio.Semaphore(self.max_concurrent_per_seat)
            self._seat_sems[seat] = sem
        return sem

    def _decrement_active(self, grp_st: _GroupJobs, seat: str) -> None:
        grp_st.active_by_seat[seat] = max(0, grp_st.active_by_seat[seat] - 1)
        grp_st.active_total = max(0, grp_st.active_total - 1)
        self._active_per_seat[seat] = max(0, self._active_per_seat[seat] - 1)
        self._active_swarm = max(0, self._active_swarm - 1)

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        st = self._grp(ev.group)
        body = ev.body

        if kind == "a.jobs.run":
            st.counter += 1
            jid = f"j{st.counter}"
            st.seq_to_jid[ev.seq] = jid
            st.jobs[jid] = {
                "id": jid,
                "seq": ev.seq,
                "ts": ev.ts,
                "tick": ev.tick,
                "by": ev.by,
                "group": ev.group,
                "path": body["path"],
                "agent": body.get("agent"),
                "model": body.get("model"),
                "cmd": list(body["cmd"]) if body.get("cmd") else None,
                "attempts": int(body.get("attempts") or 1),
                "status": "queued",
                "result": None,
            }
            st.active_by_seat[ev.by] += 1
            st.active_total += 1
            self._active_per_seat[ev.by] += 1
            self._active_swarm += 1
            if self._loop is not None and not self._loop.is_closed() and self._sync_rt is not None:
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is self._loop:
                    self._schedule_job(ev.group or "_global", jid)
                else:
                    self._loop.call_soon_threadsafe(self._schedule_job, ev.group or "_global", jid)
            else:
                self._pending_jobs.append((ev.group or "_global", jid))

        elif kind == "a.jobs.cancel":
            jid = body["job_id"]
            job = st.jobs.get(jid)
            if job is not None and job["status"] in ("queued", "running"):
                job["status"] = "canceled"
                self._decrement_active(st, job["by"])
                tkey = f"{ev.group or '_global'}:{jid}"
                if self._loop is not None and not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(self._cancel_task, tkey)

        elif kind == "jobs.started":
            jid = body.get("id", "")
            job = st.jobs.get(jid)
            if job is not None and job["status"] == "queued":
                job["status"] = "running"

        elif kind == "jobs.completed":
            jid = body.get("id", "")
            job = st.jobs.get(jid)
            if job is not None and job["status"] in ("queued", "running"):
                job["status"] = body.get("status", "done")
                job["result"] = body.get("result")
                self._decrement_active(st, job["by"])

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        kind = act.kind
        if not kind.startswith("a.jobs."):
            return None
        st = self._grp(act.group)
        body = act.body

        if kind == "a.jobs.run":
            _check_path(body["path"])
            if self._active_per_seat[act.by] >= self.max_concurrent_per_seat:
                return Refusal(
                    "too_many_jobs",
                    f"seat {act.by!r} reached max concurrent jobs ({self.max_concurrent_per_seat})",
                    429,
                )
            active_cap_count = st.active_total if view.is_embargoed else self._active_swarm
            if active_cap_count >= self.max_concurrent_swarm:
                return Refusal(
                    "too_many_jobs",
                    f"swarm reached max concurrent jobs ({self.max_concurrent_swarm})",
                    429,
                )
            return None

        if kind == "a.jobs.cancel":
            jid = body["job_id"]
            job = st.jobs.get(jid)
            if job is None:
                return Refusal("not_found", f"unknown job {jid!r}", 404)
            if job["by"] != act.by and act.by != "operator":
                return Refusal("unauthorized_verb", f"only {job['by']} may cancel {jid}", 403)
            if job["status"] not in ("queued", "running"):
                return Refusal("bad_state", f"job {jid} is already {job['status']}", 409)
        return None

    def _cancel_task(self, tkey: str) -> None:
        task = self._tasks.pop(tkey, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_job(self, grp_key: str, jid: str) -> None:
        tkey = f"{grp_key}:{jid}"
        if tkey in self._tasks:
            return
        task = asyncio.create_task(self._run_job(grp_key, jid))
        self._tasks[tkey] = task
        task.add_done_callback(lambda _t, k=tkey: self._tasks.pop(k, None))

    def _prepare_workdir(self, job: dict[str, Any], dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        if self._sync_rt is None:
            return
        git_ext = self._sync_rt.exts.by_name.get("git_repo")
        if git_ext is not None and getattr(git_ext, "_store_path", None) is not None:
            from swarmory.extensions.git_repo import extract_tree_to_dir
            branch = git_ext.group_branch(job.get("group"))
            tip = git_ext.branch_tip(branch) or git_ext.seed_sha()
            if tip:
                extract_tree_to_dir(git_ext.store_path, tip, dest)

    async def _run_job(self, grp_key: str, jid: str) -> None:
        assert self._sync_rt is not None and self._swarm_sem is not None
        st = self._groups.get(grp_key)
        if st is None or jid not in st.jobs:
            return
        job = st.jobs[jid]
        if job["status"] != "queued":
            return
        seat = job["by"]
        grp = job.get("group")

        async with self._swarm_sem:
            async with self._seat_sem(seat):
                if job["status"] != "queued":
                    return
                self._sync_rt.append(
                    "jobs",
                    "jobs.started",
                    {"id": jid, "by": seat, "path": job["path"]},
                    key=f"#job_start:{grp_key}:{jid}",
                    on=job["seq"],
                    group=grp,
                )
                with tempfile.TemporaryDirectory(prefix=f"sw-job-{jid}-") as td:
                    work = Path(td) / "work"
                    try:
                        await asyncio.to_thread(self._prepare_workdir, job, work)
                        res = await asyncio.to_thread(self.runner_fn, dict(job), work, self.timeout_seconds)
                        status = "done" if res.get("ok") else "failed"
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        res = {"ok": False, "passed": 0, "total": job["attempts"], "error": str(exc)}
                        status = "failed"
                if job["status"] != "canceled":
                    self._sync_rt.append(
                        "jobs",
                        "jobs.completed",
                        {"id": jid, "by": seat, "status": status, "ok": bool(res.get("ok")), "result": res},
                        key=f"#job_done:{grp_key}:{jid}",
                        on=job["seq"],
                        group=grp,
                    )

    async def on_start(self, rt: Any) -> None:
        self._sync_rt = getattr(rt, "rt", None) or getattr(rt, "runtime", rt)
        self._loop = asyncio.get_running_loop()
        self._swarm_sem = asyncio.Semaphore(self.max_concurrent_swarm)
        pending = list(self._pending_jobs)
        self._pending_jobs.clear()
        for grp_key, jid in pending:
            st = self._groups.get(grp_key)
            if st is not None and jid in st.jobs and st.jobs[jid]["status"] == "queued":
                self._schedule_job(grp_key, jid)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    async def on_stop(self, rt: Any, why: str) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)
        self._tasks.clear()

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))

        if target_group is None:
            groups = sorted(set(self._groups) | set(view.groups))
            if len(groups) == 1:
                target_group = groups[0]

        if target_group is not None:
            st = self._grp(target_group)
            items = list(st.jobs.values())
            if compact:
                items = [
                    {"id": j["id"], "by": j["by"], "path": j["path"], "status": j["status"]}
                    for j in items[-20:]
                ]
            return {
                "group": target_group,
                "active_total": st.active_total,
                "max_concurrent_swarm": self.max_concurrent_swarm,
                "max_concurrent_per_seat": self.max_concurrent_per_seat,
                "jobs": items,
            }

        return {
            "active_swarm": self._active_swarm,
            "max_concurrent_swarm": self.max_concurrent_swarm,
            "max_concurrent_per_seat": self.max_concurrent_per_seat,
            "groups": {
                grp: self.snapshot({"group": grp, "compact": compact}, view)
                for grp in sorted(set(self._groups) | set(view.groups))
            },
        }

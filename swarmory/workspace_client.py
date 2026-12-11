"""Stdlib-only agent-side git workspace setup extracted from `worker.py`."""
from __future__ import annotations

import contextlib
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable

from swarmory.client import Refused

REBASE_WARNING = (
    "Your clone is in the middle of a rebase or merge. Run `git status`, then finish it "
    "(resolve, `git add`, `git rebase --continue`) or undo it (`git rebase --abort`)."
)


def _exit_code(rc: int | None) -> int:
    if rc is None:
        return 1
    return rc if rc >= 0 else 128 - rc


def git_in_progress(work: Path) -> bool:
    """Return True when `work` has an unfinished git rebase or merge."""
    return any((work / ".git" / p).exists() for p in ("rebase-merge", "rebase-apply", "MERGE_HEAD"))


def _run_git(work: Path, env: dict[str, str], *args: str, cwd: Path | None = None, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd or work), env=env, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _configure_git_credentials(work: Path, env: dict[str, str]) -> None:
    _run_git(work, env, "config", "--local", "--unset-all", "credential.helper", check=False)
    _run_git(work, env, "config", "--local", "credential.helper", "")
    _run_git(work, env, "config", "--local", "--add", "credential.helper", "!swarmory git-credential")


def _append_git_excludes(work: Path, entries: list[str]) -> None:
    if not entries:
        return
    excl = work / ".git" / "info" / "exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    existing = set(excl.read_text(encoding="utf-8", errors="replace").splitlines()) if excl.is_file() else set()
    add = [e for e in entries if e and e not in existing]
    if add:
        with excl.open("a", encoding="utf-8") as fh:
            if existing:
                fh.write("\n")
            fh.write("\n".join(add) + "\n")


def _setup_inplace_git(work: Path, agent_dir: Path, client: Any, env: dict[str, str], branch: str) -> None:
    """Attach origin and checkout `branch` inside an existing container workdir without rmtree."""
    work.mkdir(parents=True, exist_ok=True)
    if not (work / ".git").is_dir():
        _run_git(work, env, "init", "-q", "-b", branch)

    _configure_git_credentials(work, env)
    remotes = _run_git(work, env, "remote", check=False).splitlines()
    if "origin" in remotes:
        _run_git(work, env, "remote", "set-url", "origin", client.git_remote())
    else:
        _run_git(work, env, "remote", "add", "origin", client.git_remote())

    bundle = agent_dir / "seed.bundle"
    fetched = False
    with contextlib.suppress(Refused, ConnectionError, RuntimeError):
        client.download_seed_bundle(bundle)
        _run_git(work, env, "fetch", "-q", str(bundle), "+refs/heads/*:refs/remotes/origin/*")
        bundle.unlink(missing_ok=True)
        fetched = True
    if not fetched:
        _run_git(work, env, "fetch", "-q", "origin")

    target_ref = next(
        (r for r in (f"origin/{branch}", "origin/main", "FETCH_HEAD") if _run_git(work, env, "rev-parse", "-q", "--verify", r, check=False)),
        None,
    )
    if target_ref is None:
        raise RuntimeError(f"no seed ref found for branch {branch!r}")
    _run_git(work, env, "checkout", "-f", "-q", "-B", branch, target_ref)
    # Record pre-existing untracked files once (before any agent runs) so git clean -fd preserves .venv/datasets.
    marker = work / ".git" / ".swarmory_excluded_init"
    if not marker.exists():
        untracked = [
            ln.strip()
            for ln in _run_git(work, env, "ls-files", "--others", "--exclude-standard", "--directory", check=False).splitlines()
            if ln.strip()
        ]
        _append_git_excludes(work, ["/" + u.lstrip("/") for u in untracked])
        marker.write_text("1\n", encoding="utf-8")


def _clone_seed(work: Path, agent_dir: Path, client: Any, env: dict[str, str], branch: str, in_place: bool) -> None:
    if in_place:
        _setup_inplace_git(work, agent_dir, client, env, branch)
        return
    bundle = agent_dir / "seed.bundle"
    try:
        client.download_seed_bundle(bundle)
        shutil.rmtree(work, ignore_errors=True)
        try:
            _run_git(work, env, "clone", "-q", "-b", branch, str(bundle), str(work), cwd=agent_dir)
        except RuntimeError:
            shutil.rmtree(work, ignore_errors=True)
            _run_git(work, env, "clone", "-q", str(bundle), str(work), cwd=agent_dir)
            for ref in (f"origin/{branch}", "origin/main", "origin/HEAD"):
                if _run_git(work, env, "rev-parse", "-q", "--verify", ref, check=False):
                    _run_git(work, env, "checkout", "-q", "-B", branch, ref)
                    break
        _run_git(work, env, "rev-parse", "-q", "--verify", "HEAD")
        _run_git(work, env, "remote", "set-url", "origin", client.git_remote())
        bundle.unlink(missing_ok=True)
        return
    except (Refused, ConnectionError, RuntimeError):
        pass
    # Configure credential.helper BEFORE fetching so bearer token is never written into .git/config.
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    _run_git(work, env, "init", "-q", "-b", branch)
    _configure_git_credentials(work, env)
    _run_git(work, env, "remote", "add", "origin", client.git_remote())
    _run_git(work, env, "fetch", "-q", "origin")
    try:
        _run_git(work, env, "checkout", "-q", "-B", branch, f"origin/{branch}")
    except RuntimeError:
        _run_git(work, env, "checkout", "-q", "-B", branch, "FETCH_HEAD")


def setup_agent_workspace(
    work: Path,
    agent_dir: Path,
    client: Any,
    *,
    env: dict[str, str],
    clean_env: dict[str, str],
    branch: str = "main",
    in_place: bool = False,
    reset_to: str | None = None,
    timeout: float = 3600.0,
    on_proc: Callable[[subprocess.Popen[Any] | None], None] | None = None,
    terminate_fn: Callable[[subprocess.Popen[Any]], None] | None = None,
) -> str:
    """Clone/attach seed git repo, configure local credential helper, optionally reset, and run `setup.sh`."""
    if not (work / ".git").is_dir() or (in_place and not (work / ".git" / ".swarmory_excluded_init").exists()):
        _clone_seed(work, agent_dir, client, env, branch, in_place)

    (work / ".git" / "index.lock").unlink(missing_ok=True)
    for k, v in (
        ("user.name", client.agent), ("user.email", f"{client.agent}@swarmory.local"),
        ("http.postBuffer", str(512 << 20)), ("pull.rebase", "true"), ("rebase.autoStash", "true"),
    ):
        _run_git(work, env, "config", "--local", k, v)
    agent_refspec = "+refs/agents/*:refs/remotes/origin/agents/*"
    if agent_refspec not in _run_git(work, env, "config", "--local", "--get-all", "remote.origin.fetch", check=False).splitlines():
        _run_git(work, env, "config", "--local", "--add", "remote.origin.fetch", agent_refspec)
    _configure_git_credentials(work, env)

    if reset_to:
        for p in ("rebase-merge", "rebase-apply"):
            shutil.rmtree(work / ".git" / p, ignore_errors=True)
        (work / ".git" / "MERGE_HEAD").unlink(missing_ok=True)
        _run_git(work, env, "fetch", "-q", "origin")
        _run_git(work, env, "checkout", "-f", "-B", branch, reset_to)
        _run_git(work, env, "clean", "-fd")

    if not (work / "setup.sh").is_file():
        return ""
    proc = subprocess.Popen(
        ["bash", "setup.sh"], cwd=str(work), env=clean_env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if on_proc is not None:
        on_proc(proc)
    try:
        out, _ = proc.communicate(timeout=max(1.0, float(timeout)))
    except subprocess.TimeoutExpired:
        if terminate_fn is not None:
            terminate_fn(proc)
        else:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(30.0)
            if proc.poll() is None:
                proc.kill()
        out, _ = proc.communicate()
    finally:
        if on_proc is not None:
            on_proc(None)
    code = _exit_code(proc.returncode)
    return "" if code == 0 else f"setup.sh failed (exit {code}):\n" + "\n".join((out or "").rstrip("\n").splitlines()[-20:])

"""Thin bridge from Swarmory git commits to Harbor's `Verifier` (`harbor.verifier.Verifier`).

Harbor's `Verifier` grades a live single-agent container in place. Because a Swarmory swarm has many
agents pushing commits to `store.git`, `verify_commit()` starts a fresh no-network Harbor container,
syncs the candidate commit's diff onto its workdir, and delegates grading to `Verifier.verify()`.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import secrets
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
from typing import Any

from swarmory.gitutil import GIT_ENV, extract_tree_to_dir, run_git
from swarmory.paths import check_path
from swarmory.sandboxes.harbor import _create_trial_env, _resolve_container_workdir, read_task_toml
from swarmory.sandboxes.local import LocalSandbox

MAX_STDOUT_BYTES = 16384
logger = logging.getLogger(__name__)
_LOCAL_VERIFY_LOCK = asyncio.Lock()
_SAFE_LOCAL_VERIFY_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "USER", "SHELL")


@dataclass(frozen=True)
class VerifyResult:
    """Outcome of verifying a commit. Separates solver failures (error=None) from infra errors."""

    ok: bool
    reward: float | None
    rewards: dict[str, float]
    stdout: str = ""
    error: str | None = None
    seconds: float = 0.0


def is_harbor_task(path: Path | str | None) -> bool:
    return path is not None and Path(path).is_dir() and (Path(path) / "task.toml").is_file()


def grading_target(git: Any, team: str, *, fallback: bool) -> tuple[str | None, str]:
    """Only benchmarks opting in can grade an unmerged push."""
    tip = git.branch_tip(git.team_branch(team))
    if fallback and (not tip or tip == git.seed_sha()) and (head := git.last_push(team)):
        return head, "last_push"
    return tip, "branch"


def has_harbor_env(path: Path | str | None) -> bool:
    """Return True when `path` defines a container environment (`environment/Dockerfile`, `docker-compose.yaml`, or `task.toml` `docker_image`)."""
    if path is None or not (p := Path(path)).is_dir():
        return False
    env_dir = p / "environment"
    if (env_dir / "Dockerfile").is_file() or (env_dir / "docker-compose.yaml").is_file():
        return True
    env_tbl = read_task_toml(p).get("environment")
    return bool(isinstance(env_tbl, dict) and env_tbl.get("docker_image"))


def has_harbor_verifier(path: Path | str | None) -> bool:
    """Return True when `path` has `task.toml` plus a Harbor verifier (`tests/test.sh`, `tests/test.bat`, or `steps/`)."""
    if not is_harbor_task(path):
        return False
    p = Path(path)
    return (p / "tests" / "test.sh").is_file() or (p / "tests" / "test.bat").is_file() or (p / "steps").is_dir()


def load_harbor_task(path: Path | str, *, disable_verification: bool = False) -> Any:
    from harbor.models.task.task import Task

    return Task(Path(path).resolve(), disable_verification=disable_verification)


def read_harbor_instruction(task_dir: Path | str) -> str:
    p = Path(task_dir).resolve() / "instruction.md"
    if not p.is_file():
        return ""
    from harbor.models.task.task import strip_canary

    return strip_canary(p.read_text(encoding="utf-8", errors="replace"))


def read_swarmory_metadata(task_dir: Path | str) -> dict[str, Any]:
    data = read_task_toml(task_dir)
    if not data:
        return {}
    meta = data.get("metadata")
    sw = meta.get("swarmory") if isinstance(meta, dict) else {}
    out = dict(sw) if isinstance(sw, dict) else {}
    if isinstance(task_tbl := data.get("task"), dict) and task_tbl.get("name"):
        out.setdefault("task_name", str(task_tbl["name"]))
    return out


def compute_commit_delta(store_path: Path, commit_sha: str, *, base_ref: str = "refs/seed") -> tuple[list[str], list[str]]:
    """Return `(remove_paths, upload_paths)` from `base_ref` to `commit_sha` (including D, T, and dir-to-file)."""
    raw = run_git(store_path, "diff-tree", "-r", "-z", "--no-renames", base_ref, commit_sha, text=False, check=True) or b""
    parts = raw.split(b"\x00")
    remove_paths: list[str] = []
    upload_paths: list[str] = []
    for i in range(0, len(parts) - 1, 2):
        meta_b, path_b = parts[i], parts[i + 1]
        if not meta_b or not path_b:
            continue
        fields = meta_b.decode("ascii", errors="replace").lstrip(":").split()
        if len(fields) < 5:
            continue
        status = fields[4][:1]
        rel_path = path_b.decode("utf-8", errors="surrogateescape")
        check_path(rel_path)
        if status in ("D", "T"):
            remove_paths.append(rel_path)
        if status in ("A", "M", "T"):
            upload_paths.append(rel_path)
    remove_set = set(remove_paths)
    for u in upload_paths:
        prefix = u + "/"
        if u not in remove_set and any(r.startswith(prefix) for r in remove_paths):
            remove_paths.append(u)
            remove_set.add(u)
    return remove_paths, upload_paths


def _stage_delta_files(store_path: Path, commit_sha: str, upload_paths: list[str], dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for off in range(0, len(upload_paths), 200):
        chunk = upload_paths[off : off + 200]
        with tempfile.TemporaryFile() as err_f:
            proc = subprocess.Popen(
                ["git", "--git-dir", str(store_path), "archive", "--format=tar", commit_sha, "--", *chunk],
                stdout=subprocess.PIPE, stderr=err_f, env={**os.environ, **GIT_ENV},
            )
            assert proc.stdout is not None
            tar_exc: Exception | None = None
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    tf.extractall(dest_dir, filter="data")
            except Exception as exc:
                tar_exc = exc
            finally:
                proc.stdout.close()
                rc = proc.wait()
            if rc != 0:
                err_f.seek(0)
                raise RuntimeError(f"git archive delta failed: {err_f.read().decode(errors='replace').strip()}")
            if tar_exc is not None:
                raise tar_exc


def _verifier_network_policy(task_cfg: Any) -> Any:
    from harbor.environments.base import NetworkMode, NetworkPolicy

    mode = task_cfg.verifier.network_mode
    if mode is None or mode == NetworkMode.NO_NETWORK:
        return NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
    if mode == NetworkMode.ALLOWLIST:
        return NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=list(task_cfg.verifier.allowed_hosts or ()))
    return NetworkPolicy(network_mode=NetworkMode.PUBLIC)


async def _empty_dir(env: Any, target: str) -> None:
    await env.empty_dirs([target], chmod=True)


async def _apply_delta_sync(env: Any, store_path: Path, commit_sha: str, workdir: str, remove_paths: list[str], upload_paths: list[str], tmp_root: Path) -> None:
    await env.exec(f"mkdir -p -- {shlex.quote(workdir)}", user="root", timeout_sec=15)
    for off in range(0, len(remove_paths), 100):
        rm_args = " ".join(shlex.quote(p) for p in remove_paths[off : off + 100])
        res = await env.exec(f"rm -rf -- {rm_args}", cwd=workdir, user="root", timeout_sec=30)
        if res.return_code != 0:
            raise RuntimeError(f"failed to remove deleted paths: {res.stderr or res.stdout}")
    if upload_paths:
        stage_dir = tmp_root / "delta"
        await asyncio.to_thread(_stage_delta_files, store_path, commit_sha, upload_paths, stage_dir)
        await env.upload_dir(stage_dir, workdir)


async def _sync_verifier_workspace(
    env: Any, task: Any, store_path: Path, commit_sha: str, workdir: str, tmp_root: Path,
    *, is_separate: bool, same_base: bool, has_base: bool, remove_paths: list[str], upload_paths: list[str],
) -> None:
    """Sync candidate commit files into a fresh verifier container (delta sync or separate artifact materialization)."""
    wd_clean = "/" + workdir.strip("/")
    full_dir: Path | None = None

    async def _full_tree() -> Path:
        nonlocal full_dir
        if full_dir is None:
            full_dir = tmp_root / "cand_full"
            await asyncio.to_thread(extract_tree_to_dir, store_path, commit_sha, full_dir)
        return full_dir

    artifacts = list(task.config.artifacts or ()) if is_separate else []
    if not is_separate or not artifacts:
        if has_base and (not is_separate or same_base):
            await _apply_delta_sync(env, store_path, commit_sha, wd_clean, remove_paths, upload_paths, tmp_root)
            return
        fdir = await _full_tree()
        await _empty_dir(env, wd_clean)
        await env.upload_dir(fdir, wd_clean)
        return

    for entry in artifacts:
        raw_src = str(entry if isinstance(entry, str) else getattr(entry, "source", "")).strip()
        if not raw_src:
            continue
        src_clean = f"{wd_clean}/{raw_src.lstrip('/')}" if not raw_src.startswith("/") else ("/" + raw_src.strip("/"))
        if src_clean == wd_clean:
            if same_base and has_base:
                await _apply_delta_sync(env, store_path, commit_sha, wd_clean, remove_paths, upload_paths, tmp_root)
            else:
                await _empty_dir(env, src_clean)
                await env.upload_dir(await _full_tree(), src_clean)
        elif src_clean.startswith(wd_clean + "/"):
            fdir = await _full_tree()
            cand_path = (fdir / src_clean[len(wd_clean) + 1 :]).resolve()
            if not cand_path.is_relative_to(fdir.resolve()):
                continue
            if not cand_path.exists():
                await env.exec(f"rm -rf -- {shlex.quote(src_clean)}", user="root", timeout_sec=15)
            elif cand_path.is_dir():
                await _empty_dir(env, src_clean)
                await env.upload_dir(cand_path, src_clean)
            else:
                parent = os.path.dirname(src_clean.rstrip("/"))
                if parent and parent != src_clean:
                    await env.ensure_dirs([parent], chmod=True)
                await env.upload_file(cand_path, src_clean)


def evaluate_rewards(
    raw_rewards: dict[str, Any] | None,
    *,
    metric: str = "reward",
    pass_threshold: float | None = None,
) -> tuple[bool, float | None, dict[str, float]]:
    """Normalize numeric verifier rewards and compute a consistent `(ok, primary, rewards)` verdict."""
    rewards = {
        str(k): float(v)
        for k, v in (raw_rewards or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    }
    primary = rewards.get(metric) if metric in rewards else (next(iter(rewards.values())) if (metric == "reward" and rewards) else None)
    if primary is None:
        ok = False
    elif pass_threshold is not None:
        ok = primary >= pass_threshold
    elif "reward" in rewards:
        ok = rewards["reward"] >= 1.0
    elif metric == "reward":
        ok = primary >= 1.0
    else:
        ok = primary > 0.0
    return ok, primary, rewards


async def _verify_commit_local(
    task_dir: Path,
    store_path: Path,
    commit_sha: str,
    *,
    metric: str = "reward",
    pass_threshold: float | None = None,
    timeout: float | None = None,
    allow_host_local: bool = False,
) -> VerifyResult:
    """Run a Harbor task's tests/test.sh locally inside an authorized container (no Docker-in-Docker)."""
    started = time.monotonic()
    in_container = os.environ.get("SWARMORY_IN_CONTAINER") == "1"
    if not in_container and not allow_host_local:
        return VerifyResult(
            ok=False, reward=None, rewards={},
            error="local verification requires running inside an authorized container (SWARMORY_IN_CONTAINER=1)",
            seconds=round(time.monotonic() - started, 3),
        )
    tdir = Path(task_dir).resolve()
    if (tdir / "steps").is_dir():
        return VerifyResult(ok=False, reward=None, rewards={}, error="step-based Harbor tasks are unsupported in local verifier", seconds=round(time.monotonic() - started, 3))
    test_sh = tdir / "tests" / "test.sh"
    if not test_sh.is_file():
        return VerifyResult(ok=False, reward=None, rewards={}, error=f"missing {test_sh}", seconds=round(time.monotonic() - started, 3))
    task_cfg = read_task_toml(tdir)
    ver_cfg = task_cfg.get("verifier") if isinstance(task_cfg.get("verifier"), dict) else {}
    if isinstance(ver_cfg.get("environment"), dict) and ver_cfg["environment"]:
        return VerifyResult(ok=False, reward=None, rewards={}, error="separate verifier environment is unsupported in local verifier", seconds=round(time.monotonic() - started, 3))
    eff_timeout = float(timeout) if timeout is not None else float(ver_cfg.get("timeout_sec") or 180.0)
    declared_wd = str(((task_cfg.get("environment") or {}) if isinstance(task_cfg.get("environment"), dict) else {}).get("workdir") or "/app")

    async with _LOCAL_VERIFY_LOCK:
        try:
            with tempfile.TemporaryDirectory(prefix="sw-verify-local-") as td:
                td_p = Path(td)
                app_backup: Path | None = None
                tests_backup: Path | None = None
                created_tests_link = False
                if in_container:
                    work = Path(declared_wd)
                    logs_v = Path("/logs/verifier")
                    if work.exists() and not work.is_symlink():
                        app_backup = td_p / "app_backup"
                        await asyncio.to_thread(shutil.copytree, work, app_backup, symlinks=True)
                        for child in list(work.iterdir()):
                            if child.is_symlink() or not child.is_dir():
                                child.unlink(missing_ok=True)
                            else:
                                shutil.rmtree(child, ignore_errors=True)
                    else:
                        work.mkdir(parents=True, exist_ok=True)
                    tests_mount = Path("/tests")
                    if tests_mount.exists() or tests_mount.is_symlink():
                        tests_backup = td_p / "tests_backup"
                        if tests_mount.is_symlink():
                            tests_backup.write_text(os.readlink(tests_mount), encoding="utf-8")
                            tests_mount.unlink()
                        else:
                            await asyncio.to_thread(shutil.move, str(tests_mount), str(tests_backup))
                    os.symlink(str(tdir / "tests"), str(tests_mount))
                    created_tests_link = True
                    run_script = str(tests_mount / "test.sh")
                    test_dir_env = str(tests_mount)
                else:
                    work = td_p / "work"
                    work.mkdir(parents=True, exist_ok=True)
                    logs_v = td_p / "logs_verifier"
                    run_script = str(test_sh)
                    test_dir_env = str(tdir / "tests")

                try:
                    await asyncio.to_thread(extract_tree_to_dir, store_path, commit_sha, work)
                    logs_v.mkdir(parents=True, exist_ok=True)
                    for rf in ("reward.json", "reward.txt"):
                        (logs_v / rf).unlink(missing_ok=True)
                    clean_env = {k: v for k, v in os.environ.items() if k in _SAFE_LOCAL_VERIFY_ENV}
                    clean_env.update({"TEST_DIR": test_dir_env, "VERIFIER_LOG_DIR": str(logs_v)})
                    proc = await asyncio.create_subprocess_exec(
                        "bash", run_script, cwd=str(work), env=clean_env,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,
                    )
                    try:
                        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=eff_timeout)
                    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
                        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        with contextlib.suppress(Exception):
                            await proc.wait()
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        return VerifyResult(ok=False, reward=None, rewards={}, error="local verifier timed out", seconds=round(time.monotonic() - started, 3))
                    stdout = (out_b or b"").decode("utf-8", errors="replace")[-MAX_STDOUT_BYTES:]
                    raw_rewards: dict[str, Any] = {}
                    if (rj := logs_v / "reward.json").is_file():
                        try:
                            parsed = json.loads(rj.read_text(encoding="utf-8"))
                            if isinstance(parsed, dict):
                                raw_rewards = parsed
                        except (OSError, ValueError):
                            pass
                    elif (rt_f := logs_v / "reward.txt").is_file():
                        try:
                            raw_rewards = {"reward": float(rt_f.read_text(encoding="utf-8").strip())}
                        except (OSError, ValueError):
                            pass
                    if not raw_rewards:
                        return VerifyResult(
                            ok=False, reward=None, rewards={}, stdout=stdout,
                            error=f"local verifier produced no valid reward (exit={proc.returncode})",
                            seconds=round(time.monotonic() - started, 3),
                        )
                    ok, primary, rewards = evaluate_rewards(raw_rewards, metric=metric, pass_threshold=pass_threshold)
                    if primary is None:
                        return VerifyResult(
                            ok=False, reward=None, rewards=rewards, stdout=stdout,
                            error=f"local verifier reward missing metric {metric!r}",
                            seconds=round(time.monotonic() - started, 3),
                        )
                    return VerifyResult(ok=ok, reward=primary, rewards=rewards, stdout=stdout, error=None, seconds=round(time.monotonic() - started, 3))
                finally:
                    if in_container:
                        if created_tests_link:
                            with contextlib.suppress(OSError):
                                Path("/tests").unlink(missing_ok=True)
                            if tests_backup is not None:
                                with contextlib.suppress(OSError):
                                    if tests_backup.is_file():
                                        os.symlink(tests_backup.read_text(encoding="utf-8"), "/tests")
                                    elif tests_backup.is_dir():
                                        await asyncio.to_thread(shutil.move, str(tests_backup), "/tests")
                        if app_backup is not None and app_backup.is_dir():
                            with contextlib.suppress(OSError):
                                for child in list(work.iterdir()):
                                    if child.is_symlink() or not child.is_dir():
                                        child.unlink(missing_ok=True)
                                    else:
                                        shutil.rmtree(child, ignore_errors=True)
                                await asyncio.to_thread(shutil.copytree, app_backup, work, symlinks=True, dirs_exist_ok=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return VerifyResult(ok=False, reward=None, rewards={}, error=f"local verifier error: {exc}", seconds=round(time.monotonic() - started, 3))


async def verify_commit(
    task_dir: Path,
    store_path: Path,
    commit_sha: str,
    *,
    env_kind: str = "docker",
    metric: str = "reward",
    pass_threshold: float | None = None,
    timeout: float | None = None,
    base_ref: str = "refs/seed",
    env_factory: Any = None,
    allow_host_local: bool = False,
) -> VerifyResult:
    """Verify a git commit against a Harbor task in a fresh verifier environment."""
    if env_kind == "local":
        return await _verify_commit_local(
            task_dir, store_path, commit_sha, metric=metric, pass_threshold=pass_threshold,
            timeout=timeout, allow_host_local=allow_host_local,
        )
    from harbor.models.task.verifier_mode import resolve_verifier_environment_definition
    from harbor.verifier.verifier import Verifier

    started = time.monotonic()
    tdir = Path(task_dir).resolve()
    try:
        task = load_harbor_task(tdir, disable_verification=False)
    except Exception as exc:
        return VerifyResult(ok=False, reward=None, rewards={}, error=f"invalid harbor task: {exc}", seconds=round(time.monotonic() - started, 3))
    definition = resolve_verifier_environment_definition(task.config, task.paths)
    is_separate = definition is not None
    env_dir = definition.directory if is_separate else task.paths.environment_dir
    env_cfg = (definition.config if is_separate else task.config.environment).model_copy(deep=True)
    skip_tests_upload = bool(definition.bundled_tests) if is_separate else False
    step_name = task.config.steps[-1].name if (task.paths.discovered_test_path is None and task.config.steps) else None
    if not skip_tests_upload and task.paths.discovered_test_path is None and step_name is None:
        return VerifyResult(ok=False, reward=None, rewards={}, error="task has no tests/test.sh", seconds=round(time.monotonic() - started, 3))
    workdir = env_cfg.workdir

    tmp_root = Path(tempfile.mkdtemp(prefix="sw-verify-"))
    eff_timeout = float(timeout if timeout is not None else (task.config.verifier.timeout_sec or 600.0))
    env = None
    trial_paths = None
    try:
        has_base = bool(run_git(Path(store_path), "rev-parse", "-q", "--verify", base_ref, check=False))
        remove_paths, upload_paths = (
            await asyncio.to_thread(compute_commit_delta, Path(store_path), commit_sha, base_ref=base_ref)
            if has_base else ([], [])
        )
        env, trial_paths = _create_trial_env(
            env_kind,
            env_dir=env_dir,
            env_name=f"swarmory-ver-{hashlib.sha256(str(env_dir.resolve()).encode()).hexdigest()[:12]}",
            session_id=f"ver-{secrets.token_hex(6)}",
            trial_dir=tmp_root / "trial",
            env_cfg=env_cfg,
            net_policy=_verifier_network_policy(task.config),
            env_factory=env_factory,
        )
        await env.start(force_build=False)
        from harbor.models.trial.paths import EnvironmentPaths

        ver_dir = str(EnvironmentPaths.for_os(getattr(env, "os", None)).verifier_dir)
        await env.ensure_dirs([ver_dir], chmod=True)
        if task.config.verifier.user is not None:
            env.default_user = task.config.verifier.user
        workdir = await _resolve_container_workdir(env, env_dir, workdir)

        same_base = env_dir.resolve() == task.paths.environment_dir.resolve() and env_cfg.docker_image == task.config.environment.docker_image
        await _sync_verifier_workspace(
            env, task, Path(store_path), commit_sha, workdir, tmp_root,
            is_separate=is_separate, same_base=same_base, has_base=has_base,
            remove_paths=remove_paths, upload_paths=upload_paths,
        )
        ver_res = await asyncio.wait_for(
            Verifier(task=task, trial_paths=trial_paths, environment=env, skip_tests_upload=skip_tests_upload, step_name=step_name).verify(),
            timeout=eff_timeout,
        )
        stdout = trial_paths.test_stdout_path.read_text(encoding="utf-8", errors="replace")[-MAX_STDOUT_BYTES:] if trial_paths.test_stdout_path.is_file() else ""
        ok, primary, rewards = evaluate_rewards(ver_res.rewards, metric=metric, pass_threshold=pass_threshold)
        return VerifyResult(ok=ok, reward=primary, rewards=rewards, stdout=stdout, error=None, seconds=round(time.monotonic() - started, 3))
    except asyncio.TimeoutError:
        return VerifyResult(ok=False, reward=None, rewards={}, error=f"verifier timed out after {eff_timeout}s", seconds=round(time.monotonic() - started, 3))
    except Exception as exc:
        stdout = ""
        if trial_paths is not None and trial_paths.test_stdout_path.is_file():
            with contextlib.suppress(OSError):
                stdout = trial_paths.test_stdout_path.read_text(encoding="utf-8", errors="replace")[-MAX_STDOUT_BYTES:]
        return VerifyResult(ok=False, reward=None, rewards={}, stdout=stdout, error=str(exc), seconds=round(time.monotonic() - started, 3))
    finally:
        if env is not None:
            with contextlib.suppress(Exception):
                await env.stop(delete=True)
        shutil.rmtree(tmp_root, ignore_errors=True)


async def verify_cmd_commit(
    store_path: Path,
    tree_sha: str,
    cmd: list[str],
    *,
    sandbox: Any = None,
    sandbox_kind: str = "local",
    sandbox_cfg: dict[str, Any] | None = None,
    task_dir: Path | None = None,
    timeout: float = 60.0,
) -> VerifyResult:
    """Run command verification against an extracted git tree using a local or Harbor sandbox."""
    from swarmory.sandboxes import make_sandbox

    started = time.monotonic()
    folder: Path | None = None
    owns_sb = sandbox is None
    sb: Any = sandbox
    try:
        folder = Path(tempfile.mkdtemp(prefix="sw-check-"))
        os.chmod(folder, 0o755)
        await asyncio.to_thread(extract_tree_to_dir, Path(store_path), tree_sha, folder)
        if sb is None:
            sb = LocalSandbox() if sandbox_kind == "local" else make_sandbox(
                sandbox_kind, sandbox_cfg=sandbox_cfg, **({"task_dir": task_dir} if task_dir is not None else {}),
            )
        rc, out = await sb.run_cmd(folder, list(cmd), timeout=float(timeout))
        ok = rc == 0
        reward = 1.0 if ok else (0.0 if rc is not None else None)
        detail = (out or "").strip()
        err_msg = (detail[-MAX_STDOUT_BYTES:] if detail and detail.lower() != "timed out" else "command timed out") if rc is None else None
        return VerifyResult(
            ok=ok, reward=reward, rewards=({"reward": float(reward)} if reward is not None else {}),
            stdout=(out or "")[-MAX_STDOUT_BYTES:], error=err_msg,
            seconds=round(time.monotonic() - started, 3),
        )
    except Exception as exc:
        return VerifyResult(ok=False, reward=None, rewards={}, error=str(exc), seconds=round(time.monotonic() - started, 3))
    finally:
        if owns_sb and sb is not None and callable(getattr(sb, "close", None)):
            with contextlib.suppress(Exception):
                sb.close()
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)

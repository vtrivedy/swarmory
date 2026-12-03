"""Deterministic commit verification backed by Harbor Verifier and delta workspace sync."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
import tomllib
from typing import Any

from swarmory.paths import check_path
from swarmory.sandboxes.local import LocalSandbox, extract_tree

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

logger = logging.getLogger(__name__)

MAX_STDOUT_BYTES = 16384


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
    """Return True when `path` is a Harbor task directory containing `task.toml`."""
    if path is None:
        return False
    p = Path(path)
    return p.is_dir() and (p / "task.toml").is_file()


def load_harbor_task(path: Path | str, *, disable_verification: bool = False) -> Any:
    """Load a Harbor Task object lazily."""
    from harbor.models.task.task import Task

    return Task(Path(path).resolve(), disable_verification=disable_verification)


def read_harbor_instruction(task_dir: Path | str) -> str:
    """Read `instruction.md` from a Harbor task directory with canary lines stripped."""
    p = Path(task_dir).resolve() / "instruction.md"
    if not p.is_file():
        return ""
    raw = p.read_text(encoding="utf-8", errors="replace")
    try:
        from harbor.models.task.task import strip_canary

        return strip_canary(raw)
    except ImportError:
        return raw


def read_swarmory_metadata(task_dir: Path | str) -> dict[str, Any]:
    """Read optional `[metadata.swarmory]` verifier settings from `task.toml` using stdlib tomllib."""
    p = Path(task_dir).resolve() / "task.toml"
    if not p.is_file():
        return {}
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    meta = data.get("metadata") or {}
    sw = meta.get("swarmory") if isinstance(meta, dict) else {}
    out = dict(sw) if isinstance(sw, dict) else {}
    task_tbl = data.get("task")
    if isinstance(task_tbl, dict) and task_tbl.get("name"):
        out.setdefault("task_name", str(task_tbl["name"]))
    return out


def _run_git(repo: Path, *args: str, check: bool = True, text: bool = True) -> Any:
    p = subprocess.run(
        ["git", "--git-dir", str(repo), *args],
        capture_output=True,
        text=text,
        env={**os.environ, **GIT_ENV},
    )
    if check and p.returncode != 0:
        err = p.stderr if text else p.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)}: {err.strip()}")
    return (p.stdout.strip() if text else p.stdout) if p.returncode == 0 else None


def compute_commit_delta(
    store_path: Path,
    commit_sha: str,
    *,
    base_ref: str = "refs/seed",
) -> tuple[list[str], list[str]]:
    """Return `(remove_paths, upload_paths)` from `base_ref` to `commit_sha`.

    Deleted (`D`) paths go into `remove_paths`.
    Typechanged (`T`) paths go into both `remove_paths` and `upload_paths`.
    Added/modified (`A`/`M`) paths go into `upload_paths`.
    """
    raw = _run_git(store_path, "diff-tree", "-r", "-z", "--no-renames", base_ref, commit_sha, text=False, check=True) or b""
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
        if status == "D":
            remove_paths.append(rel_path)
        elif status == "T":
            remove_paths.append(rel_path)
            upload_paths.append(rel_path)
        elif status in ("A", "M"):
            upload_paths.append(rel_path)
    # When a directory in base_ref is replaced by a regular file `u`, git emits `D u/child` + `A u`.
    # Remove `u` itself so `rm -rf` clears the old directory before `upload_dir` writes regular file `u`.
    remove_set = set(remove_paths)
    for u in upload_paths:
        prefix = u + "/"
        if u not in remove_set and any(r.startswith(prefix) for r in remove_paths):
            remove_paths.append(u)
            remove_set.add(u)
    return remove_paths, upload_paths


def _stage_delta_files(store_path: Path, commit_sha: str, upload_paths: list[str], dest_dir: Path) -> None:
    """Extract only `upload_paths` from `commit_sha` into `dest_dir` preserving modes."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    batch_size = 200
    for off in range(0, len(upload_paths), batch_size):
        chunk = upload_paths[off : off + batch_size]
        with tempfile.TemporaryFile() as err_f:
            proc = subprocess.Popen(
                ["git", "--git-dir", str(store_path), "archive", "--format=tar", commit_sha, "--", *chunk],
                stdout=subprocess.PIPE,
                stderr=err_f,
                env={**os.environ, **GIT_ENV},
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
    """Resolve Harbor verifier NetworkPolicy (default NO_NETWORK)."""
    from harbor.environments.base import NetworkMode, NetworkPolicy

    vcfg = task_cfg.verifier
    mode = vcfg.network_mode
    if mode is None or mode == NetworkMode.NO_NETWORK:
        return NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
    if mode == NetworkMode.ALLOWLIST:
        return NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=list(vcfg.allowed_hosts or ()))
    return NetworkPolicy(network_mode=NetworkMode.PUBLIC)


async def _empty_target_dir(env: Any, target: str) -> None:
    if hasattr(env, "empty_dirs"):
        await env.empty_dirs([target], chmod=True)
    else:
        q = shlex.quote(target)
        await env.exec(f"rm -rf -- {q} && mkdir -p -- {q}", timeout_sec=30)


async def _ensure_parent_dir(env: Any, target: str) -> None:
    parent = os.path.dirname(target.rstrip("/"))
    if not parent or parent == target:
        return
    if hasattr(env, "ensure_dirs"):
        await env.ensure_dirs([parent], chmod=True)
    else:
        await env.exec(f"mkdir -p -- {shlex.quote(parent)}", timeout_sec=15)


async def _apply_delta_sync(
    env: Any,
    store_path: Path,
    commit_sha: str,
    workdir: str,
    remove_paths: list[str],
    upload_paths: list[str],
    tmp_root: Path,
) -> None:
    await env.exec(f"mkdir -p -- {shlex.quote(workdir)}", timeout_sec=15)
    if remove_paths:
        for off in range(0, len(remove_paths), 100):
            chunk = remove_paths[off : off + 100]
            rm_args = " ".join(shlex.quote(p) for p in chunk)
            res = await env.exec(f"rm -rf -- {rm_args}", cwd=workdir, timeout_sec=30)
            if res.return_code != 0:
                raise RuntimeError(f"failed to remove deleted paths: {res.stderr or res.stdout}")
    if upload_paths:
        stage_dir = tmp_root / "delta"
        await asyncio.to_thread(_stage_delta_files, store_path, commit_sha, upload_paths, stage_dir)
        await env.upload_dir(stage_dir, workdir)


async def _stage_separate_artifacts(
    env: Any,
    task: Any,
    store_path: Path,
    commit_sha: str,
    workdir: str,
    tmp_root: Path,
    *,
    same_base_env: bool = False,
    has_base: bool = False,
    remove_paths: list[str] = (),
    upload_paths: list[str] = (),
) -> None:
    """Re-materialize declared task artifacts at their original container source paths (matching Harbor ArtifactHandler)."""
    from swarmory.extensions.git import extract_tree_to_dir

    wd_clean = "/" + workdir.strip("/")
    artifacts = list(getattr(task.config, "artifacts", None) or ())
    if not artifacts:
        if same_base_env and has_base:
            await _apply_delta_sync(env, store_path, commit_sha, wd_clean, list(remove_paths), list(upload_paths), tmp_root)
            return
        full_dir = tmp_root / "cand_full"
        await asyncio.to_thread(extract_tree_to_dir, store_path, commit_sha, full_dir)
        await _empty_target_dir(env, wd_clean)
        await env.upload_dir(full_dir, wd_clean)
        return

    full_dir: Path | None = None

    async def _get_full_dir() -> Path:
        nonlocal full_dir
        if full_dir is None:
            full_dir = tmp_root / "cand_full"
            await asyncio.to_thread(extract_tree_to_dir, store_path, commit_sha, full_dir)
        return full_dir

    for entry in artifacts:
        raw_src = entry if isinstance(entry, str) else getattr(entry, "source", "")
        if not raw_src:
            continue
        src_str = str(raw_src).strip()
        if not src_str:
            continue
        if not src_str.startswith("/"):
            src_clean = f"{wd_clean}/{src_str.lstrip('/')}"
        else:
            src_clean = "/" + src_str.strip("/")

        if src_clean == wd_clean:
            if same_base_env and has_base:
                await _apply_delta_sync(env, store_path, commit_sha, wd_clean, list(remove_paths), list(upload_paths), tmp_root)
            else:
                fdir = await _get_full_dir()
                await _empty_target_dir(env, src_clean)
                await env.upload_dir(fdir, src_clean)
            continue

        if src_clean.startswith(wd_clean + "/"):
            rel = src_clean[len(wd_clean) + 1 :]
            fdir = await _get_full_dir()
            cand_path = (fdir / rel).resolve()
            if not cand_path.is_relative_to(fdir.resolve()):
                continue
            if not cand_path.exists():
                await env.exec(f"rm -rf -- {shlex.quote(src_clean)}", timeout_sec=15)
            elif cand_path.is_dir():
                await _empty_target_dir(env, src_clean)
                await env.upload_dir(cand_path, src_clean)
            else:
                await _ensure_parent_dir(env, src_clean)
                await env.upload_file(cand_path, src_clean)


async def verify_commit(
    task_dir: Path,
    store_path: Path,
    commit_sha: str,
    *,
    env_kind: str = "docker",
    metric: str = "reward",
    timeout: float | None = None,
    base_ref: str = "refs/seed",
    env_factory: Any = None,
) -> VerifyResult:
    """Verify a git commit against a Harbor task in a fresh verifier environment using delta sync."""
    from harbor.environments.factory import EnvironmentFactory
    from harbor.models.environment_type import EnvironmentType
    from harbor.models.task.verifier_mode import resolve_verifier_environment_definition
    from harbor.models.trial.paths import TrialPaths
    from harbor.verifier.verifier import Verifier

    started = time.monotonic()
    tdir = Path(task_dir).resolve()
    try:
        task = load_harbor_task(tdir, disable_verification=False)
    except Exception as exc:
        return VerifyResult(ok=False, reward=None, rewards={}, error=f"invalid harbor task: {exc}", seconds=round(time.monotonic() - started, 3))

    if not task.paths.test_path.is_file():
        return VerifyResult(ok=False, reward=None, rewards={}, error="task has no tests/test.sh", seconds=round(time.monotonic() - started, 3))

    definition = resolve_verifier_environment_definition(task.config, task.paths)
    if definition is not None:
        env_dir = definition.directory
        env_cfg = definition.config.model_copy(deep=True)
        skip_tests_upload = bool(definition.bundled_tests)
        is_separate = True
    else:
        env_dir = task.paths.environment_dir
        env_cfg = task.config.environment.model_copy(deep=True)
        skip_tests_upload = False
        is_separate = False

    workdir = env_cfg.workdir
    if workdir is None and (env_dir / "Dockerfile").is_file():
        from swarmory.sandboxes.harbor import _dockerfile_last_user_workdir

        _, df_wd = _dockerfile_last_user_workdir((env_dir / "Dockerfile").read_text(encoding="utf-8", errors="replace"))
        workdir = df_wd
    if env_cfg.docker_image and env_cfg.workdir is None:
        # Avoid ensure_dirs() failure on ad-hoc prebuilt images lacking workdir.
        env_cfg = env_cfg.model_copy(update={"workdir": None})

    tmp_root = Path(tempfile.mkdtemp(prefix="sw-verify-"))
    trial_dir = tmp_root / "trial"
    trial_paths = TrialPaths(trial_dir)
    trial_paths.mkdir()
    eff_timeout = float(timeout if timeout is not None else (task.config.verifier.timeout_sec or 600.0))

    env_name = f"swarmory-ver-{hashlib.sha256(str(env_dir.resolve()).encode()).hexdigest()[:12]}"
    create_kw: dict[str, Any] = {
        "environment_dir": env_dir,
        "environment_name": env_name,
        "session_id": f"ver-{secrets.token_hex(6)}",
        "trial_paths": trial_paths,
        "task_env_config": env_cfg,
        "network_policy": _verifier_network_policy(task.config),
    }
    env = None
    try:
        has_base = bool(_run_git(Path(store_path), "rev-parse", "-q", "--verify", base_ref, check=False))
        remove_paths: list[str] = []
        upload_paths: list[str] = []
        if has_base:
            remove_paths, upload_paths = await asyncio.to_thread(
                compute_commit_delta, Path(store_path), commit_sha, base_ref=base_ref
            )
        env = env_factory(**create_kw) if env_factory is not None else EnvironmentFactory.create_environment(
            type=EnvironmentType(env_kind), **create_kw
        )
        await env.start(force_build=False)

        if not workdir:
            pwd_res = await env.exec("pwd", timeout_sec=15)
            workdir = (pwd_res.stdout or "").strip().splitlines()[-1].strip() if pwd_res.stdout else "/app"

        if is_separate:
            same_base = (
                env_dir.resolve() == task.paths.environment_dir.resolve()
                and env_cfg.docker_image == task.config.environment.docker_image
            )
            await _stage_separate_artifacts(
                env,
                task,
                Path(store_path),
                commit_sha,
                workdir,
                tmp_root,
                same_base_env=same_base,
                has_base=has_base,
                remove_paths=remove_paths,
                upload_paths=upload_paths,
            )
        elif not has_base:
            full_dir = tmp_root / "cand_full"
            from swarmory.extensions.git import extract_tree_to_dir

            await asyncio.to_thread(extract_tree_to_dir, Path(store_path), commit_sha, full_dir)
            await env.exec(f"mkdir -p -- {shlex.quote(workdir)}", timeout_sec=15)
            await env.upload_dir(full_dir, workdir)
        else:
            await _apply_delta_sync(env, Path(store_path), commit_sha, workdir, remove_paths, upload_paths, tmp_root)

        verifier = Verifier(
            task=task,
            trial_paths=trial_paths,
            environment=env,
            skip_tests_upload=skip_tests_upload,
        )
        ver_res = await asyncio.wait_for(verifier.verify(), timeout=eff_timeout)
        stdout = ""
        if trial_paths.test_stdout_path.is_file():
            stdout = trial_paths.test_stdout_path.read_text(encoding="utf-8", errors="replace")[-MAX_STDOUT_BYTES:]
        raw_rewards = ver_res.rewards or {}
        rewards: dict[str, float] = {
            str(k): float(v)
            for k, v in raw_rewards.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        if metric in rewards:
            primary: float | None = rewards[metric]
        elif metric == "reward" and rewards:
            primary = next(iter(rewards.values()))
        else:
            primary = None
        ok = (rewards["reward"] >= 1.0) if "reward" in rewards else (primary is not None)
        return VerifyResult(
            ok=ok,
            reward=primary,
            rewards=rewards,
            stdout=stdout,
            error=None,
            seconds=round(time.monotonic() - started, 3),
        )
    except asyncio.TimeoutError:
        return VerifyResult(
            ok=False,
            reward=None,
            rewards={},
            error=f"verifier timed out after {eff_timeout}s",
            seconds=round(time.monotonic() - started, 3),
        )
    except Exception as exc:
        stdout = ""
        if trial_paths.test_stdout_path.is_file():
            with contextlib.suppress(OSError):
                stdout = trial_paths.test_stdout_path.read_text(encoding="utf-8", errors="replace")[-MAX_STDOUT_BYTES:]
        return VerifyResult(
            ok=False,
            reward=None,
            rewards={},
            stdout=stdout,
            error=str(exc),
            seconds=round(time.monotonic() - started, 3),
        )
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
    timeout: float = 60.0,
) -> VerifyResult:
    """Run a lightweight command verification against an extracted git tree using Sandbox.run_cmd."""
    started = time.monotonic()
    folder = await asyncio.to_thread(extract_tree, Path(store_path), tree_sha)
    sb = sandbox if sandbox is not None else LocalSandbox()
    try:
        rc, out = await sb.run_cmd(folder, list(cmd), timeout=float(timeout))
        ok = rc == 0
        reward = 1.0 if ok else (0.0 if rc is not None else None)
        rewards = {"reward": float(reward)} if reward is not None else {}
        return VerifyResult(
            ok=ok,
            reward=reward,
            rewards=rewards,
            stdout=(out or "")[-MAX_STDOUT_BYTES:],
            error=("command timed out" if rc is None else None),
            seconds=round(time.monotonic() - started, 3),
        )
    except Exception as exc:
        return VerifyResult(
            ok=False,
            reward=None,
            rewards={},
            error=str(exc),
            seconds=round(time.monotonic() - started, 3),
        )
    finally:
        shutil.rmtree(folder, ignore_errors=True)

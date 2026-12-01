"""Jobs ServiceExtension: opt-in async Harbor/command runner with swarm, per-seat & model-job caps."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable
from urllib.parse import urlsplit

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RunView
from swarmory.extensions.view import scope_group
from swarmory.paths import check_path

HARBOR_VERSION = "harbor[modal]==0.27.0"
HARBOR_MODAL_APP = "__harbor__"
HARBOR_MODAL_TAG = "swarmory.job"
MODEL_FREE_AGENTS = frozenset({"oracle", "nop"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SECRET_ENV_REF_RE = re.compile(r"\$\{?\s*(?:MODAL_|SWARMORY_)[A-Za-z0-9_]*")
_PASSTHROUGH_ENV = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "LANG", "LC_ALL")
MAX_ARTIFACT_FILE_BYTES = 256 * 1024
MAX_JOB_ARTIFACTS_BYTES = 2 * 1024 * 1024
DEFAULT_READ_LIMIT = 32768
MAX_READ_LIMIT = 65536
_ARTIFACT_TEXT_EXTS = frozenset({".json", ".jsonl", ".txt", ".log", ".md", ".xml", ".csv", ".yaml", ".yml"})
_DATA_URI_B64_RE = re.compile(r"(data:[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+;base64,)([A-Za-z0-9+/=_-]{512,})")
_JSON_B64_RE = re.compile(r'("(?:data|b64_json|image_base64|bytes)"\s*:\s*")([A-Za-z0-9+/=_-]{512,})("?)')
_HEADER_SECRET_RE = re.compile(r"(?i)((?:authorization\s*:\s*bearer|x-api-key\s*:)\s*)([^\s\"',;]+)")
_TOKEN_SCRUB_RE = re.compile(
    r"\b(?:swk_[A-Za-z0-9_-]{8,}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,}|(?:ak|as)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.(?:job-[0-9a-f]+-)?[0-9a-f]{32,})\b"
)
_SAFE_TRIAL_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}\Z")
HARBOR_GATEWAY_ROUTES = (
    ("/anthropic", ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE"), ("ANTHROPIC_API_KEY",)),
    ("/openai/v1", ("OPENAI_BASE_URL", "OPENAI_API_BASE"), ("OPENAI_API_KEY",)),
    ("/gemini", ("GOOGLE_GEMINI_BASE_URL",), ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
)


def _normalize_job_path(raw: str) -> str:
    p = raw
    while p.startswith("./"):
        p = p[2:]
    return "." if p in ("", ".") and raw.startswith(".") else p


def _symlink_into(src: Path, dst: Path) -> None:
    if not dst.exists() and not dst.is_symlink():
        with contextlib.suppress(OSError):
            dst.symlink_to(src)


def _build_clean_env(workdir: Path) -> dict[str, str]:
    """Secret-free minimal env for raw `cmd` / `check.sh` (ZERO Modal tokens, ZERO LLM keys)."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workdir), "TMPDIR": str(workdir)}


def _build_harbor_env(workdir: Path, *, job_key: str = "", harbor_env: str = "modal") -> dict[str, str]:
    """Minimal env strictly for the `harbor` CLI itself (preserves backend creds without leaking LLM keys)."""
    harbor_home = workdir.parent / "harbor_home"
    harbor_home.mkdir(parents=True, exist_ok=True)
    env = _build_clean_env(harbor_home)
    prefixes = ("UV_", "XDG_CACHE_") + (("MODAL_",) if harbor_env == "modal" else ("DOCKER_",) if harbor_env == "docker" else ())
    env.update({k: v for k, v in os.environ.items() if k.startswith(prefixes) or k in _PASSTHROUGH_ENV})
    cache_dir = Path.home() / ".cache"
    env.setdefault("XDG_CACHE_HOME", str(cache_dir))
    env.setdefault("UV_CACHE_DIR", str(cache_dir / "uv"))
    py_entries = [str(workdir)] + ([str(workdir / "src")] if (workdir / "src").is_dir() else [])
    if existing_py := os.environ.get("PYTHONPATH"):
        py_entries.append(existing_py)
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    if harbor_env == "modal":
        env.setdefault("MODAL_IMAGE_BUILDER_VERSION", "2025.06")
        if (real_modal := Path.home() / ".modal.toml").is_file():
            env.setdefault("MODAL_CONFIG_PATH", str(real_modal))
            _symlink_into(real_modal, harbor_home / ".modal.toml")
    elif harbor_env == "docker" and (real_docker := Path.home() / ".docker").exists():
        _symlink_into(real_docker, harbor_home / ".docker")
    if job_key:
        env["SWARMORY_JOB_KEY"] = job_key
        for _, _, key_vars in HARBOR_GATEWAY_ROUTES:
            for key_var in key_vars:
                env[key_var] = job_key
    return env


def _resolve_harbor_cmd() -> list[str] | None:
    if hb := os.environ.get("HARBOR"):
        return shlex.split(hb)
    if found := shutil.which("harbor"):
        return [found]
    if uvx := shutil.which("uvx"):
        return [uvx, "--from", HARBOR_VERSION, "harbor"]
    return None


def _resolve_harbor_env(job: dict[str, Any], default_env: str | None = None) -> str:
    if chosen := job.get("env"):
        return str(chosen)
    if default_env:
        return default_env
    if os.environ.get("SWARMORY_MODAL_APP") or os.environ.get("MODAL_ENVIRONMENT") or (
        not shutil.which("docker") and (os.environ.get("MODAL_TOKEN_ID") or (Path.home() / ".modal.toml").is_file())
    ):
        return "modal"
    return "docker"


def validate_harbor_task_dir(target: Path, config_path: Path | None = None) -> str | None:
    """Validate a Harbor task (or folder of tasks) before running Harbor CLI. Returns error string or None."""
    task_files = sorted(p for p in target.rglob("task.toml") if p.is_file()) if target.is_dir() else []
    if not task_files:
        return "not a Harbor task folder: no task.toml found"
    scan_files: list[tuple[str, Path, bool]] = [(str(tf.relative_to(target)), tf, True) for tf in task_files]
    scan_files += [(str(cf.relative_to(target)), cf, False) for cf in sorted(p for p in target.rglob("docker-compose.y*ml") if p.is_file())]
    if config_path is not None:
        scan_files.append((f"config {config_path.name!r}", config_path, False))
    for label, fpath, parse_toml in scan_files:
        raw = fpath.read_text(encoding="utf-8", errors="replace")
        if parse_toml:
            try:
                tomllib.loads(raw)
            except Exception as exc:
                return f"{label}: invalid TOML ({exc})"
        if m := _SECRET_ENV_REF_RE.search(raw):
            return f"{label}: forbidden host secret reference {m.group(0)!r}"
    return None


def _clean_harbor_lines(text: str) -> list[str]:
    """Strip ANSI escapes and Rich box-drawing borders, returning non-empty lines."""
    if not text:
        return []
    clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
    lines: list[str] = []
    for raw in clean.splitlines():
        s = raw.strip()
        if not s or all(ch in "─━╭╮╰╯│┃═╔╗╚╝║ +-=" for ch in s):
            continue
        s = s.strip("│┃").strip()
        if s:
            lines.append(s)
    return lines


def _summarize_harbor_error(text: str, max_chars: int = 400) -> str:
    """Extract the actionable tail of Harbor stderr/stdout, stripping ANSI and Rich box borders."""
    if not text:
        return ""
    lines = _clean_harbor_lines(text)
    joined = "\n".join(lines[-12:]) if lines else re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).strip()
    return joined[-max_chars:].strip()


def _format_trial_error(err_type: Any, raw_msg: Any, max_chars: int = 520) -> str | None:
    if not err_type:
        return None
    et = str(err_type)
    msg = str(raw_msg or "").strip()
    if not msg:
        return et
    lines = _clean_harbor_lines(msg)
    if not lines:
        return et
    if len(lines) == 1:
        budget = max(80, max_chars - len(et) - 2)
        return f"{et}: {lines[0][:budget]}"
    head = lines[0][:140]
    joined_all = "\n".join(lines)
    if len(et) + 2 + len(joined_all) <= max_chars:
        return f"{et}: {joined_all}"
    prefix = f"{et}: {head} ... "
    tail_budget = max(120, max_chars - len(prefix))
    tail = _summarize_harbor_error(msg, max_chars=tail_budget)
    if not tail:
        return f"{et}: {head}"
    if tail.startswith(head):
        return f"{et}: {tail}"
    return f"{prefix}{tail}"


def parse_harbor_results(out_dir: Path) -> list[dict[str, Any]]:
    """Parse each Harbor trial's `result.json` reward and error under `out_dir`."""
    trials: list[dict[str, Any]] = []
    if not out_dir.is_dir():
        return trials
    for path in sorted(out_dir.rglob("result.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or ("verifier_result" not in data and "exception_info" not in data):
            continue
        raw_rewards = (data.get("verifier_result") or {}).get("rewards")
        rewards = raw_rewards if isinstance(raw_rewards, dict) else {}
        reward = rewards.get("reward")
        if reward is None and rewards:
            reward = next((v for v in rewards.values() if isinstance(v, (int, float)) and not isinstance(v, bool)), None)
        info = data.get("exception_info") or {}
        error = _format_trial_error(info.get("exception_type"), info.get("exception_message"))
        ok = (not error) and isinstance(reward, (int, float)) and not isinstance(reward, bool) and float(reward) >= 1.0
        rec: dict[str, Any] = {"trial": path.parent.name, "reward": reward, "ok": ok, "error": error}
        if rewards:
            rec["rewards"] = rewards
        trials.append(rec)
    return trials


def _read_bounded_raw(path: Path, max_raw: int = 8 * 1024 * 1024) -> str | None:
    """Read a regular UTF-8 text file safely without OOMing on huge logs; returns None for binaries."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(4096)
            if b"\x00" in head:
                return None
            if size <= max_raw:
                rest = fh.read()
                return (head + rest).decode("utf-8", errors="replace")
            head_full = head + fh.read(1024 * 1024 - len(head))
            tail_bytes = 2 * 1024 * 1024
            fh.seek(max(0, size - tail_bytes))
            tail = fh.read(tail_bytes)
            omitted = max(0, size - len(head_full) - len(tail))
            return (
                head_full.decode("utf-8", errors="replace")
                + f"\n... [raw file truncated: {omitted} bytes omitted] ...\n"
                + tail.decode("utf-8", errors="replace")
            )
    except OSError:
        return None


def _scrub_and_bound_text(
    raw: str,
    *,
    job_key: str = "",
    secrets: tuple[str, ...] = (),
    max_bytes: int = MAX_ARTIFACT_FILE_BYTES,
) -> bytes:
    """Scrub base64 image payloads and secrets, then bound UTF-8 byte length preserving head + tail."""
    text = _DATA_URI_B64_RE.sub(lambda m: f"{m.group(1)}<omitted base64: {len(m.group(2))} chars>", raw)
    text = _JSON_B64_RE.sub(lambda m: f"{m.group(1)}<omitted base64: {len(m.group(2))} chars>{m.group(3)}", text)
    for sec in (job_key, *secrets):
        if sec and len(sec) >= 6:
            text = text.replace(sec, "[REDACTED]")
    text = _HEADER_SECRET_RE.sub(r"\1[REDACTED]", text)
    text = _TOKEN_SCRUB_RE.sub("[REDACTED]", text)
    enc = text.encode("utf-8", errors="replace")
    if len(enc) <= max_bytes:
        return enc
    marker = f"\n... [truncated {len(enc) - max_bytes} bytes] ...\n".encode("utf-8")
    if max_bytes <= len(marker):
        return enc[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")
    avail = max_bytes - len(marker)
    head_budget = min(16384, avail // 4)
    head_b = enc[:head_budget].decode("utf-8", errors="ignore").encode("utf-8") if head_budget else b""
    tail_budget = max(0, avail - len(head_b))
    tail_b = enc[-tail_budget:].decode("utf-8", errors="ignore").encode("utf-8") if tail_budget else b""
    return head_b + marker + tail_b


def _atomic_write_artifacts(tmp_dir: Path, artifacts_dir: Path) -> None:
    artifacts_dir.parent.mkdir(parents=True, exist_ok=True)
    if artifacts_dir.exists():
        shutil.rmtree(artifacts_dir, ignore_errors=True)
    tmp_dir.replace(artifacts_dir)


def save_harbor_artifacts(
    job_out_dir: Path,
    artifacts_dir: Path,
    *,
    job_key: str = "",
    secrets: tuple[str, ...] = (),
    max_file_bytes: int = MAX_ARTIFACT_FILE_BYTES,
    max_job_bytes: int = MAX_JOB_ARTIFACTS_BYTES,
) -> bool:
    """Persist bounded, base64- and secret-scrubbed Harbor trial diagnostics under `artifacts_dir`."""
    if not job_out_dir.is_dir():
        return False
    trial_dirs: list[tuple[str, Path]] = []
    seen_names: set[str] = set()
    for rpath in sorted(job_out_dir.rglob("result.json")):
        try:
            data = json.loads(rpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or ("verifier_result" not in data and "exception_info" not in data):
            continue
        tdir = rpath.parent
        tname = tdir.name if _SAFE_TRIAL_RE.match(tdir.name) else re.sub(r"[^A-Za-z0-9._-]", "_", tdir.name).lstrip(".")[:120] or "trial"
        if tname in seen_names:
            continue
        seen_names.add(tname)
        trial_dirs.append((tname, tdir))
    if not trial_dirs:
        return False

    candidates: list[tuple[int, str, str, Path]] = []
    for tname, tdir in trial_dirs:
        troot = tdir.resolve()
        for fpath in sorted(tdir.rglob("*")):
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                rel = fpath.resolve().relative_to(troot)
            except (OSError, ValueError):
                continue
            rel_posix = rel.as_posix()
            top = rel.parts[0] if rel.parts else ""
            suf = fpath.suffix.lower()
            if suf not in _ARTIFACT_TEXT_EXTS and not (suf == "" and top in ("verifier", "agent")):
                continue
            prio = 0 if rel_posix == "result.json" else 1 if top == "verifier" else 2 if top == "agent" else 3
            candidates.append((prio, tname, rel_posix, fpath))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    artifacts_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = artifacts_dir.parent / f".tmp-{artifacts_dir.name}-{os.getpid()}-{time.monotonic_ns()}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    written_files, total_bytes = 0, 0
    try:
        for _prio, tname, rel_posix, src in candidates:
            remaining = max_job_bytes - total_bytes
            if remaining < 512:
                break
            raw = _read_bounded_raw(src)
            if raw is None:
                continue
            data_b = _scrub_and_bound_text(raw, job_key=job_key, secrets=secrets, max_bytes=min(max_file_bytes, remaining))
            dst = tmp_dir / tname / rel_posix
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data_b)
            written_files += 1
            total_bytes += len(data_b)
        if written_files:
            _atomic_write_artifacts(tmp_dir, artifacts_dir)
            return True
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False


def _save_job_log_artifact(artifacts_dir: Path, text: str, *, job_key: str = "", secrets: tuple[str, ...] = ()) -> bool:
    if not text.strip():
        return False
    artifacts_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = artifacts_dir.parent / f".tmp-{artifacts_dir.name}-{os.getpid()}-{time.monotonic_ns()}"
    try:
        dst = tmp_dir / "_job" / "harbor-output.txt"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(_scrub_and_bound_text(text, job_key=job_key, secrets=secrets))
        _atomic_write_artifacts(tmp_dir, artifacts_dir)
        return True
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False


def list_job_artifacts(artifacts_dir: Path | None) -> dict[str, list[dict[str, Any]]]:
    """List saved diagnostic files per trial under `artifacts_dir`."""
    if artifacts_dir is None or not artifacts_dir.is_dir():
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for tdir in sorted(p for p in artifacts_dir.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")):
        files: list[dict[str, Any]] = []
        for fpath in sorted(tdir.rglob("*")):
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                rel = fpath.relative_to(tdir).as_posix()
                files.append({"file": rel, "bytes": fpath.stat().st_size})
            except OSError:
                continue
        if files:
            out[tdir.name] = files
    return out


def read_job_artifact(
    artifacts_dir: Path | None,
    *,
    trial: str | None,
    rel_file: str,
    offset: int = 0,
    limit: int = DEFAULT_READ_LIMIT,
    tail: int | None = None,
) -> dict[str, Any]:
    """Read a bounded slice of a saved Harbor trial diagnostic file."""
    if artifacts_dir is None or not artifacts_dir.is_dir():
        raise Refusal("not_found", "no saved artifacts for this job", 404)
    trials = sorted(p.name for p in artifacts_dir.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith("."))
    if not trials:
        raise Refusal("not_found", "no saved artifacts for this job", 404)
    if trial is None or not str(trial).strip():
        if len(trials) == 1:
            tname = trials[0]
        else:
            raise Refusal("bad_schema", f"multiple trials saved ({', '.join(trials[:6])}); pass --trial <name>")
    else:
        tname = str(trial).strip()
        if not _SAFE_TRIAL_RE.match(tname) or tname in (".", ".."):
            raise Refusal("bad_schema", f"invalid trial name {tname!r}")
    norm_file = _normalize_job_path(rel_file)
    check_path(norm_file)
    trial_dir = (artifacts_dir / tname).resolve()
    if not trial_dir.is_relative_to(artifacts_dir.resolve()) or not trial_dir.is_dir():
        raise Refusal("not_found", f"unknown trial {tname!r}", 404)
    raw_target = trial_dir / norm_file
    if raw_target.is_symlink():
        raise Refusal("not_found", f"artifact file {norm_file!r} not found in trial {tname!r}", 404)
    target = raw_target.resolve()
    if not target.is_relative_to(trial_dir) or not target.is_file():
        raise Refusal("not_found", f"artifact file {norm_file!r} not found in trial {tname!r}", 404)
    text = target.read_text(encoding="utf-8", errors="replace")
    total = len(text)
    if tail is not None:
        if tail <= 0:
            raise Refusal("bad_schema", "tail must be a positive integer")
        n = min(MAX_READ_LIMIT, int(tail))
        start = max(0, total - n)
        chunk = text[start:]
    else:
        if offset < 0:
            raise Refusal("bad_schema", "offset must be >= 0")
        if limit <= 0:
            raise Refusal("bad_schema", "limit must be a positive integer")
        start = min(total, int(offset))
        n = min(MAX_READ_LIMIT, int(limit))
        chunk = text[start : start + n]
    return {
        "trial": tname,
        "file": norm_file,
        "size": total,
        "offset": start,
        "truncated": (start > 0) or (start + len(chunk) < total),
        "content": chunk,
    }


def _sweep_harbor_modal_sandboxes(tag: str) -> None:
    """Best-effort cleanup of Modal sandboxes created by a canceled Harbor job."""
    if not tag:
        return
    with contextlib.suppress(Exception):
        import modal

        app = modal.App.lookup(HARBOR_MODAL_APP)
        for sb in modal.Sandbox.list(app_id=app.app_id, tags={HARBOR_MODAL_TAG: tag}):
            if sb.poll() is None:
                sb.terminate()


def _sigterm_proc_group(proc: subprocess.Popen[Any]) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)


def _kill_proc_group(proc: subprocess.Popen[Any]) -> None:
    _sigterm_proc_group(proc)
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.wait(timeout=3.0)


def _run_interruptible(
    cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
    cancel_event: threading.Event | None = None, register_proc: Callable[[subprocess.Popen[Any] | None], None] | None = None,
) -> tuple[int, str, str, bool, bool]:
    """Run subprocess via Popen so cancellation or timeout terminates the whole process group cleanly."""
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    if register_proc is not None:
        register_proc(proc)
    deadline, timed_out, canceled = time.monotonic() + float(timeout), False, False
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(stream: Any, bucket: list[str]) -> None:
        if stream is not None:
            with contextlib.suppress(Exception):
                bucket.append(stream.read())

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                canceled = True
                _kill_proc_group(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_proc_group(proc)
                break
            time.sleep(0.05)
        rc = proc.wait()
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        return rc, "".join(out_chunks), "".join(err_chunks), timed_out, canceled
    finally:
        if proc.poll() is None:
            _kill_proc_group(proc)
        if register_proc is not None:
            register_proc(None)


def default_job_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
    """Run Harbor CLI (preferred), or explicit `cmd` / `check.sh` with a secret-free clean env."""
    attempts = max(1, int(job.get("attempts") or 1))
    target = (workdir / job["path"]).resolve()
    if not target.is_relative_to(workdir.resolve()) or not target.exists():
        return {"ok": False, "passed": 0, "total": attempts, "error": f"path {job['path']!r} not found"}
    cfg_path: Path | None = None
    if cfg_rel := job.get("config"):
        cfg_path = (workdir / cfg_rel).resolve()
        if not cfg_path.is_relative_to(workdir.resolve()) or not cfg_path.is_file():
            return {"ok": False, "passed": 0, "total": attempts, "error": f"config {cfg_rel!r} not found in repo"}

    cancel_event: threading.Event | None = job.get("_cancel_event")
    register_proc = job.get("_register_proc")
    harbor_cmd = _resolve_harbor_cmd()
    harbor_env = _resolve_harbor_env(job, job.get("_default_env"))
    is_harbor = target.is_dir() and any(p.is_file() for p in target.rglob("task.toml"))

    # 1. Explicit `cmd` or `check.sh`: NEVER receives Modal tokens or LLM secrets, and respects allow_cmd.
    wants_cmd = bool(job.get("cmd"))
    wants_check = not wants_cmd and not (is_harbor and harbor_cmd and (job.get("agent") or cfg_path is not None)) and (target / "check.sh").is_file()
    if wants_cmd or wants_check:
        if not job.get("_allow_cmd", True):
            if wants_cmd or not is_harbor:
                return {"ok": False, "passed": 0, "total": attempts, "error": "raw cmd/check.sh execution is disabled (allow_cmd=False)"}
        else:
            clean_env = _build_clean_env(workdir)
            run_argv = list(job["cmd"]) if wants_cmd else ["sh", "check.sh"]
            passed, trials = 0, []
            for idx in range(attempts):
                rc, out, err, timed_out, canceled = _run_interruptible(
                    run_argv, cwd=target, env=clean_env, timeout=timeout,
                    cancel_event=cancel_event, register_proc=register_proc,
                )
                if canceled:
                    return {"ok": False, "passed": passed, "total": len(trials), "canceled": True, "error": "canceled", "trials": trials}
                if timed_out:
                    trials.append({"attempt": idx + 1, "ok": False, "error": f"timed out after {timeout}s"})
                    continue
                ok = rc == 0
                rec: dict[str, Any] = {"attempt": idx + 1, "ok": ok, "rc": rc, "out": out[-1500:]}
                if err:
                    rec["err"] = err[-2000:]
                if not ok:
                    first_err = next((ln.strip() for ln in (err[-2000:] or out[-1500:]).splitlines() if ln.strip()), f"exit {rc}")
                    rec["error"] = first_err[:300]
                trials.append(rec)
                passed += int(ok)
            res: dict[str, Any] = {"ok": bool(trials) and passed == len(trials), "passed": passed, "total": len(trials), "env": "local", "trials": trials}
            if not res["ok"]:
                if first_fail := next((t.get("error") for t in trials if t.get("error")), None):
                    res["error"] = first_fail
            return res

    # 2. Harbor CLI path (host-secret validation + proxy wiring + result.json reward parsing)
    if not is_harbor:
        return {"ok": False, "passed": 0, "total": attempts, "error": "no task.toml, cmd, or check.sh found"}
    if not harbor_cmd:
        return {"ok": False, "passed": 0, "total": attempts, "error": "harbor CLI not found on PATH"}
    if val_err := validate_harbor_task_dir(target, cfg_path):
        return {"ok": False, "passed": 0, "total": attempts, "error": val_err}

    job_name = str(job.get("id") or f"job-{time.monotonic_ns()}")
    out_dir = workdir.parent / "harbor_out"
    job_out_dir = out_dir / job_name
    out_dir.mkdir(parents=True, exist_ok=True)
    concurrent = min(attempts, 8)
    explicit_attempts = bool(job.get("_explicit_attempts")) if "_explicit_attempts" in job else (job.get("attempts") is not None)
    cmd = [*harbor_cmd, "run", "-p", str(target), "-o", str(out_dir), "--job-name", job_name, "-y"]
    if cfg_path is not None:
        cmd += ["-c", str(cfg_path)]
    if cfg_path is None or job.get("env"):
        cmd += ["--env", harbor_env]
    if cfg_path is None or explicit_attempts:
        cmd += ["-k", str(attempts), "-n", str(concurrent)]
    if job.get("agent"):
        cmd += ["-a", str(job["agent"])]
    if job.get("model"):
        cmd += ["-m", str(job["model"])]

    job_tag = str(job.get("_modal_tag") or "")
    if harbor_env == "modal" and job_tag:
        cmd += ["--ek", "labels=" + json.dumps({HARBOR_MODAL_TAG: job_tag})]

    job_key = ""
    if _is_model_job(job.get("agent"), job.get("model"), job.get("config")):
        proxy_url = str(job.get("_proxy_url") or os.environ.get("SWARMORY_PROXY_URL") or "").strip().rstrip("/")
        cand_key = str(job.get("_proxy_token") or "")
        if proxy_url and cand_key:
            parsed = urlsplit(proxy_url)
            if harbor_env == "modal" and parsed.hostname in LOOPBACK_HOSTS:
                return {
                    "ok": False, "passed": 0, "total": attempts, "env": harbor_env,
                    "error": "Modal Harbor trials cannot reach loopback SWARMORY_PROXY_URL; use --env docker or deployed proxy",
                }
            if harbor_env == "docker" and parsed.hostname in LOOPBACK_HOSTS:
                netloc = "host.docker.internal" + (f":{parsed.port}" if parsed.port else "")
                parsed = parsed._replace(netloc=netloc)
            base_url = parsed.geturl().rstrip("/")
            for route, bases, key_vars in HARBOR_GATEWAY_ROUTES:
                for base_var in bases:
                    cmd += ["--ae", f"{base_var}={base_url}{route}"]
                for key_var in key_vars:
                    cmd += ["--ae", f"{key_var}=${{SWARMORY_JOB_KEY}}"]
            if parsed.hostname:
                cmd += ["--allow-environment-host", parsed.hostname, "--allow-agent-host", parsed.hostname]
            job_key = cand_key

    env = _build_harbor_env(workdir, job_key=job_key, harbor_env=harbor_env)
    rc, out, err, timed_out, canceled = _run_interruptible(
        cmd, cwd=workdir, env=env, timeout=timeout,
        cancel_event=cancel_event, register_proc=register_proc,
    )
    if canceled or timed_out:
        if harbor_env == "modal" and job_tag:
            _sweep_harbor_modal_sandboxes(job_tag)
        if canceled:
            return {"ok": False, "passed": 0, "total": attempts, "env": harbor_env, "canceled": True, "error": "canceled"}
        return {"ok": False, "passed": 0, "total": attempts, "env": harbor_env, "error": f"timed out after {timeout}s"}

    trials = parse_harbor_results(job_out_dir)
    art_raw = job.get("_artifacts_dir")
    art_dir = Path(art_raw) if art_raw else None
    harbor_secrets = tuple(v for k, v in env.items() if v and (k.startswith("MODAL_TOKEN") or k.endswith(("_API_KEY", "_TOKEN", "_SECRET"))))
    if not trials:
        summary = _summarize_harbor_error(err or out, max_chars=400)
        res_empty: dict[str, Any] = {
            "ok": False, "passed": 0, "total": attempts, "env": harbor_env, "rc": rc,
            "trials": [], "error": f"Harbor exited {rc} with no trial results" + (f": {summary}" if summary else ""),
        }
        if art_dir is not None and _save_job_log_artifact(art_dir, (err or "") + ("\n" + out if out else ""), job_key=job_key, secrets=harbor_secrets):
            res_empty["has_artifacts"] = True
        return res_empty
    has_artifacts = bool(art_dir is not None and save_harbor_artifacts(job_out_dir, art_dir, job_key=job_key, secrets=harbor_secrets))
    passed = sum(1 for t in trials if t["ok"])
    errored = sum(1 for t in trials if t.get("error"))
    num_rewards = [float(t["reward"]) for t in trials if isinstance(t.get("reward"), (int, float)) and not isinstance(t.get("reward"), bool)]
    mean_reward = (sum(num_rewards) / len(num_rewards)) if num_rewards else None
    ok = (passed == len(trials)) and (rc == 0)
    res_h: dict[str, Any] = {
        "ok": ok, "passed": passed, "errored": errored, "total": len(trials),
        "mean_reward": mean_reward, "env": harbor_env, "rc": rc, "trials": trials,
    }
    if has_artifacts:
        res_h["has_artifacts"] = True
    if not ok:
        first_fail = next((t["error"] for t in trials if t.get("error")), None)
        res_h["error"] = first_fail or f"{passed}/{len(trials)} trials passed (rc={rc})"
    return res_h


class _GroupJobs:
    def __init__(self) -> None:
        self.counter: int = 0
        self.jobs: dict[str, dict[str, Any]] = {}
        self.seq_to_jid: dict[int, str] = {}
        self.active_by_seat: dict[str, int] = defaultdict(int)
        self.active_total: int = 0
        self.active_model_jobs: int = 0


def _is_model_job(agent: str | None, model: str | None, config: str | None = None) -> bool:
    if model:
        return True
    if agent:
        return str(agent).lower() not in MODEL_FREE_AGENTS
    return bool(config)


class JobsExtension(BaseExtension):
    """Opt-in async Harbor/command job runner with swarm, per-seat, and team-wide model-job caps."""

    name = "jobs"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(
        self,
        max_attempts: int = 10,
        max_concurrent_swarm: int = 8,
        max_concurrent_per_seat: int = 2,
        max_model_jobs: int | None = None,
        default_env: str | None = None,
        timeout_seconds: float = 1800.0,
        allow_cmd: bool = False,
        runner_fn: Callable[[dict[str, Any], Path, float], dict[str, Any]] | None = None,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.max_concurrent_swarm = max(1, int(max_concurrent_swarm))
        self.max_concurrent_per_seat = max(1, int(max_concurrent_per_seat))
        self.max_model_jobs = max(1, int(max_model_jobs)) if max_model_jobs is not None else None
        self.default_env = str(default_env) if default_env else None
        self.timeout_seconds = float(timeout_seconds)
        self.allow_cmd = bool(allow_cmd)
        self.runner_fn = runner_fn or default_job_runner
        self._groups: dict[str, _GroupJobs] = {}
        self._active_swarm: int = 0
        self._active_model_swarm: int = 0
        self._active_per_seat: dict[str, int] = defaultdict(int)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._sync_rt: Any = None
        self._swarm_sem: asyncio.Semaphore | None = None
        self._seat_sems: dict[str, asyncio.Semaphore] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._procs: dict[str, subprocess.Popen[Any]] = {}
        self._explicit_attempts: dict[str, bool] = {}
        self._active_modal_tags: dict[str, str] = {}
        self._pending_jobs: list[tuple[str, str]] = []
        self.actions = {
            "jobs.run": {
                "path": ("str", 256),
                "agent": ("opt", ("str", 256)),
                "model": ("opt", ("str", 128)),
                "cmd": ("opt", ("list", ("str", 256), 32)),
                "attempts": ("opt", ("int", 1, self.max_attempts)),
                "env": ("opt", ("enum", ("docker", "modal"))),
                "config": ("opt", ("str", 256)),
                "commit": ("opt", ("str", 40)),
            },
            "jobs.cancel": {"job_id": ("str", 64)},
        }

    def _grp(self, group: str | None) -> _GroupJobs:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupJobs()
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupJobs:
        return self._grp(group)

    def _decrement_active(self, grp_st: _GroupJobs, job: dict[str, Any]) -> None:
        seat = job["by"]
        grp_st.active_by_seat[seat] = max(0, grp_st.active_by_seat[seat] - 1)
        grp_st.active_total = max(0, grp_st.active_total - 1)
        self._active_per_seat[seat] = max(0, self._active_per_seat[seat] - 1)
        self._active_swarm = max(0, self._active_swarm - 1)
        if job.get("is_model_job"):
            grp_st.active_model_jobs = max(0, grp_st.active_model_jobs - 1)
            self._active_model_swarm = max(0, self._active_model_swarm - 1)

    def _resolve_job_commit(self, seat: str, raw_commit: str | None, group: str | None, git_ext: Any = None) -> tuple[str | None, str | None]:
        """Resolve explicit or default commit (seat head -> group branch tip -> seed) for a job."""
        ge = git_ext or (self._sync_rt.exts.by_name.get("git_repo") if self._sync_rt else None)
        if ge is None:
            return raw_commit, None
        c = (raw_commit or "").strip()
        if c:
            sha, err = ge.resolve_seat_commit(seat, c, group=group)
            if sha is not None:
                return sha, None
            tip = ge.branch_tip(ge.group_branch(group))
            seed = ge.seed_sha()
            cl = c.lower()
            for cand in (tip, seed):
                if cand and (cand == cl or (len(cl) >= 7 and cand.startswith(cl))):
                    return cand, None
            return None, err or "not_pushed"
        # Default when omitted: seat's latest pushed head, falling back to group branch tip or seed
        sha, _ = ge.resolve_seat_commit(seat, None, group=group)
        if sha is not None:
            return sha, None
        return ge.branch_tip(ge.group_branch(group)) or ge.seed_sha(), None

    def on_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._grp(ev.group), ev.body
        if kind == "a.jobs.run":
            st.counter += 1
            jid = f"j{st.counter}"
            st.seq_to_jid[ev.seq] = jid
            is_mj = _is_model_job(body.get("agent"), body.get("model"), body.get("config"))
            pinned_commit, _ = self._resolve_job_commit(ev.by, body.get("commit"), ev.group)
            gkey = ev.group or "_global"
            self._explicit_attempts[f"{gkey}:{jid}"] = body.get("attempts") is not None
            st.jobs[jid] = {
                "id": jid, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "group": ev.group,
                "path": body["path"], "agent": body.get("agent"), "model": body.get("model"),
                "env": body.get("env"), "config": body.get("config"), "commit": pinned_commit,
                "cmd": list(body["cmd"]) if body.get("cmd") else None,
                "attempts": int(body.get("attempts") or 1), "is_model_job": is_mj,
                "status": "queued", "result": None,
            }
            st.active_by_seat[ev.by] += 1
            st.active_total += 1
            self._active_per_seat[ev.by] += 1
            self._active_swarm += 1
            if is_mj:
                st.active_model_jobs += 1
                self._active_model_swarm += 1
            if self._loop is not None and not self._loop.is_closed() and self._sync_rt is not None:
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                self._schedule_job(gkey, jid) if running is self._loop else self._loop.call_soon_threadsafe(self._schedule_job, gkey, jid)
            else:
                self._pending_jobs.append((gkey, jid))
        elif kind == "a.jobs.cancel" and (job := st.jobs.get(body["job_id"])) and job["status"] in ("queued", "running"):
            job["status"] = "canceled"
            self._decrement_active(st, job)
            tkey = f"{ev.group or '_global'}:{body['job_id']}"
            if ce := self._cancel_events.get(tkey):
                ce.set()
            if proc := self._procs.get(tkey):
                _sigterm_proc_group(proc)
            if self._loop is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._cancel_task, tkey)
        elif kind == "jobs.started" and (job := st.jobs.get(body.get("id", ""))) and job["status"] == "queued":
            job["status"] = "running"
        elif kind == "jobs.completed" and (job := st.jobs.get(body.get("id", ""))) and job["status"] in ("queued", "running"):
            job["status"], job["result"] = body.get("status", "done"), body.get("result")
            self._decrement_active(st, job)

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        if not act.kind.startswith("a.jobs."):
            return None
        st, body = self._grp(act.group), act.body
        if act.kind == "a.jobs.run":
            norm_path = _normalize_job_path(body["path"])
            if norm_path != ".":
                check_path(norm_path)
            if body.get("config"):
                check_path(_normalize_job_path(body["config"]))
            if body.get("cmd") and not self.allow_cmd:
                return Refusal("unauthorized_action", "raw cmd execution is disabled on jobs; use Harbor agent/config", 403)
            if body.get("commit") and view.has_ext("git_repo"):
                git_ext = view.ext("git_repo")
                sha, err = self._resolve_job_commit(act.by, body.get("commit"), act.group, git_ext=git_ext)
                if sha is None:
                    if err == "bad_schema":
                        return Refusal("bad_schema", "commit must be a 7-40 char hex SHA or HEAD")
                    if err == "ambiguous":
                        return Refusal("bad_schema", f"short commit {body['commit']!r} is ambiguous; pass full 40-char SHA")
                    return Refusal("not_pushed", f"commit {str(body['commit'])[:12]} was not pushed by seat {act.by!r}")
            if self._active_per_seat[act.by] >= self.max_concurrent_per_seat:
                return Refusal("too_many_jobs", f"seat {act.by!r} reached max concurrent jobs ({self.max_concurrent_per_seat})", 429)
            if (st.active_total if view.is_embargoed else self._active_swarm) >= self.max_concurrent_swarm:
                return Refusal("too_many_jobs", f"swarm reached max concurrent jobs ({self.max_concurrent_swarm})", 429)
            if self.max_model_jobs is not None and _is_model_job(body.get("agent"), body.get("model"), body.get("config")):
                cur_mj = st.active_model_jobs if view.is_embargoed else self._active_model_swarm
                if cur_mj >= self.max_model_jobs:
                    return Refusal("too_many_jobs", f"reached max concurrent model jobs ({self.max_model_jobs})", 429)
            return None
        job = st.jobs.get(body["job_id"])
        if job is None:
            return Refusal("not_found", f"unknown job {body['job_id']!r}", 404)
        if job["by"] != act.by and act.by != "operator":
            return Refusal("unauthorized_action", f"only {job['by']} may cancel {job['id']}", 403)
        if job["status"] not in ("queued", "running"):
            return Refusal("bad_state", f"job {job['id']} is already {job['status']}", 409)
        return None

    def _cancel_task(self, tkey: str) -> None:
        if ce := self._cancel_events.get(tkey):
            ce.set()
        if proc := self._procs.get(tkey):
            _sigterm_proc_group(proc)
        if (task := self._tasks.pop(tkey, None)) is not None and not task.done():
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
        git_ext = self._sync_rt.exts.by_name.get("git_repo") if self._sync_rt else None
        if git_ext is not None and getattr(git_ext, "_store_path", None) is not None:
            from swarmory.extensions.git_repo import extract_tree_to_dir

            ref_sha = job.get("commit")
            if not ref_sha:
                ref_sha, _ = self._resolve_job_commit(job["by"], None, job.get("group"), git_ext=git_ext)
            if ref_sha:
                extract_tree_to_dir(git_ext.store_path, ref_sha, dest)

    def _artifacts_dir_for(self, grp_key: str, jid: str, view: Any = None) -> Path | None:
        folder = getattr(self._sync_rt, "folder", None) if self._sync_rt is not None else None
        if not folder and view is not None:
            folder = getattr(getattr(view, "_rt", None), "folder", None)
        if not folder:
            return None
        safe_grp = re.sub(r"[^A-Za-z0-9._-]", "_", grp_key or "_global").lstrip(".") or "_global"
        safe_jid = re.sub(r"[^A-Za-z0-9._-]", "_", jid).lstrip(".")
        if not safe_jid:
            return None
        return Path(folder) / "jobs" / safe_grp / safe_jid

    async def _run_job(self, grp_key: str, jid: str) -> None:
        assert self._sync_rt is not None and self._swarm_sem is not None
        st = self._groups.get(grp_key)
        if st is None or jid not in st.jobs or st.jobs[jid]["status"] != "queued":
            return
        job = st.jobs[jid]
        seat, grp = job["by"], job.get("group")
        tkey = f"{grp_key}:{jid}"
        cancel_ev = threading.Event()
        self._cancel_events[tkey] = cancel_ev
        seat_sem = self._seat_sems.setdefault(seat, asyncio.Semaphore(self.max_concurrent_per_seat))
        eff_default_env = self.default_env or ("modal" if (self._sync_rt.config.get("sandbox_kind") == "modal") else None)
        run_id = str(self._sync_rt.config.get("run_id") or self._sync_rt.folder.name)
        proxy_url = self._sync_rt.config.get("proxy_url") or os.environ.get("SWARMORY_PROXY_URL") or ""
        if seat in self._sync_rt.sessions:
            proxy_tok = self._sync_rt.job_proxy_token(seat, jid) if hasattr(self._sync_rt, "job_proxy_token") else self._sync_rt.proxy_token(seat)
        else:
            proxy_tok = ""
        modal_tag = f"{run_id}:{jid}"

        def _reg_proc(p: subprocess.Popen[Any] | None) -> None:
            if p is None:
                self._procs.pop(tkey, None)
            else:
                self._procs[tkey] = p

        try:
            async with self._swarm_sem, seat_sem:
                if job["status"] != "queued" or cancel_ev.is_set():
                    return
                if _resolve_harbor_env(job, eff_default_env) == "modal":
                    self._active_modal_tags[tkey] = modal_tag
                self._sync_rt.append(
                    "jobs", "jobs.started",
                    {"id": jid, "by": seat, "path": job["path"], "commit": job.get("commit")},
                    key=f"#job_start:{grp_key}:{jid}", on=job["seq"], to=seat, group=grp,
                )
                with tempfile.TemporaryDirectory(prefix=f"sw-job-{jid}-") as td:
                    work = Path(td) / "work"
                    try:
                        loop = self._loop or asyncio.get_running_loop()
                        await loop.run_in_executor(self._pool, self._prepare_workdir, job, work)
                        art_dir = self._artifacts_dir_for(grp_key, jid)
                        jpayload = {
                            **dict(job), "_allow_cmd": self.allow_cmd, "_explicit_attempts": self._explicit_attempts.get(tkey, False),
                            "_default_env": eff_default_env, "_proxy_url": proxy_url, "_proxy_token": proxy_tok,
                            "_modal_tag": modal_tag, "_cancel_event": cancel_ev, "_register_proc": _reg_proc,
                            **({"_artifacts_dir": str(art_dir)} if art_dir is not None else {}),
                        }
                        res = await loop.run_in_executor(self._pool, self.runner_fn, jpayload, work, self.timeout_seconds)
                        status = "done" if res.get("ok") else "failed"
                    except asyncio.CancelledError:
                        cancel_ev.set()
                        if proc := self._procs.get(tkey):
                            _sigterm_proc_group(proc)
                        raise
                    except Exception as exc:
                        res, status = {"ok": False, "passed": 0, "total": job["attempts"], "error": str(exc)}, "failed"
                if job["status"] != "canceled":
                    self._sync_rt.append(
                        "jobs", "jobs.completed",
                        {"id": jid, "by": seat, "status": status, "ok": bool(res.get("ok")), "commit": job.get("commit"), "result": res},
                        key=f"#job_done:{grp_key}:{jid}", on=job["seq"], to=seat, group=grp,
                    )
        finally:
            self._cancel_events.pop(tkey, None)
            self._procs.pop(tkey, None)
            self._active_modal_tags.pop(tkey, None)
            self._explicit_attempts.pop(tkey, None)

    async def on_start(self, rt: Any) -> None:
        self._sync_rt = getattr(rt, "rt", None) or getattr(rt, "runtime", rt)
        self._loop = asyncio.get_running_loop()
        self._swarm_sem = asyncio.Semaphore(self.max_concurrent_swarm)
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=max(4, self.max_concurrent_swarm), thread_name_prefix="swarmory-jobs")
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
        active_tags = list(self._active_modal_tags.values())
        for ce in list(self._cancel_events.values()):
            ce.set()
        for proc in list(self._procs.values()):
            _sigterm_proc_group(proc)
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)
        if active_tags:
            loop = self._loop or asyncio.get_running_loop()
            await asyncio.gather(*(loop.run_in_executor(self._pool, _sweep_harbor_modal_sandboxes, tag) for tag in active_tags), return_exceptions=True)
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        self._tasks.clear()
        self._cancel_events.clear()
        self._procs.clear()
        self._active_modal_tags.clear()

    def _parse_int_param(self, params: dict[str, Any], name: str, default: int | None) -> int | None:
        raw = params.get(name)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise Refusal("bad_schema", f"{name} must be an integer") from None

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group, compact = scope_group(view, params.get("group")), bool(params.get("compact"))
        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]
        if jid := str(params.get("job_id") or "").strip():
            found_grp: str | None = None
            job: dict[str, Any] | None = None
            if target_group is not None:
                found_grp = target_group
                job = self._grp(target_group).jobs.get(jid)
            else:
                cand_groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
                if "_global" in self._groups:
                    cand_groups.append("_global")
                matches = [(g, self._groups[g].jobs[jid]) for g in cand_groups if g in self._groups and jid in self._groups[g].jobs]
                if len(matches) > 1:
                    raise Refusal("bad_schema", f"job_id {jid!r} exists in multiple groups; pass --group <name>")
                if len(matches) == 1:
                    found_grp, job = matches[0]
            if job is None or found_grp is None:
                raise Refusal("not_found", f"unknown job {jid!r}", 404)
            art_dir = self._artifacts_dir_for(found_grp, jid, view=view)
            if rel_file := str(params.get("file") or "").strip():
                off_val = self._parse_int_param(params, "offset", 0)
                lim_val = self._parse_int_param(params, "limit", DEFAULT_READ_LIMIT)
                tail = self._parse_int_param(params, "tail", None)
                offset = 0 if off_val is None else off_val
                limit = DEFAULT_READ_LIMIT if lim_val is None else lim_val
                return {
                    "group": found_grp,
                    "job_id": jid,
                    **read_job_artifact(art_dir, trial=params.get("trial"), rel_file=rel_file, offset=offset, limit=limit, tail=tail),
                }
            return {"group": found_grp, "job": job, "artifacts": list_job_artifacts(art_dir)}
        if target_group is not None:
            st = self._grp(target_group)
            items = [{"id": j["id"], "by": j["by"], "path": j["path"], "commit": j.get("commit"), "status": j["status"]} for j in list(st.jobs.values())[-20:]] if compact else list(st.jobs.values())
            return {"group": target_group, "active_total": st.active_total, "active_model_jobs": st.active_model_jobs, "max_concurrent_swarm": self.max_concurrent_swarm, "max_concurrent_per_seat": self.max_concurrent_per_seat, "max_model_jobs": self.max_model_jobs, "jobs": items}
        return {"active_swarm": self._active_swarm, "active_model_swarm": self._active_model_swarm, "max_concurrent_swarm": self.max_concurrent_swarm, "max_concurrent_per_seat": self.max_concurrent_per_seat, "max_model_jobs": self.max_model_jobs, "groups": {g: self.snapshot({"group": g, "compact": compact}, view) for g in sorted(set(self._groups) | set(view.groups)) if g != "_global"}}

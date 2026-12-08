"""Jobs ServiceExtension: thin async client to `harbor serve` with swarm, per-agent, and model-job caps."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RunView
from swarmory.extensions.git import commit_error_refusal
from swarmory.extensions.view import TeamScopedExtension, schedule_on_loop, unwrap_runtime
from swarmory.paths import check_path

HARBOR_VERSION = "harbor[modal]==0.27.0"
MODEL_FREE_AGENTS = frozenset({"oracle", "nop"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
TERMINAL_JOB_STATES = frozenset({"finished", "cancelled", "failed"})
DEFAULT_READ_LIMIT = 32768
MAX_READ_LIMIT = 65536
_SECRET_ENV_REF_RE = re.compile(r"\$\{?\s*(?:MODAL_|SWARMORY_)[A-Za-z0-9_]*")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}\Z")
_HARBOR_PASSTHROUGH_EXACT = frozenset({
    "PATH", "HOME", "TMPDIR", "PYTHONPATH", "LANG", "LC_ALL", "HARBOR_API_KEY",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
})
_HARBOR_PASSTHROUGH_PREFIXES = ("MODAL_", "DOCKER_", "UV_", "XDG_CACHE_")
_B64_SCRUB_RE = re.compile(r'((?:data:[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+;base64,|"(?:data|b64_json|image_base64|bytes)"\s*:\s*"))([A-Za-z0-9+/=_-]{512,})')
_HEADER_SECRET_RE = re.compile(r'(?i)((?:authorization|x-api-key|x-goog-api-key)["\']?\s*[:=]\s*["\']?(?:bearer\s+)?)([^\s"\',;{}]+)')
_SECRET_SCRUB_RE = re.compile(
    r"\b(?:swk_[A-Za-z0-9_-]{8,}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,}|(?:ak|as)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.(?:job-[0-9a-f]+-)?[0-9a-f]{32,})\b"
)
HARBOR_PROXY_ROUTES = (
    ("/anthropic", ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE"), ("ANTHROPIC_API_KEY",)),
    ("/openai/v1", ("OPENAI_BASE_URL", "OPENAI_API_BASE"), ("OPENAI_API_KEY",)),
    ("/gemini", ("GOOGLE_GEMINI_BASE_URL",), ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
)


def _normalize_job_path(raw: str) -> str:
    p = raw
    while p.startswith("./"):
        p = p[2:]
    return "." if p in ("", ".") and raw.startswith(".") else p


def _build_clean_env(workdir: Path) -> dict[str, str]:
    """Secret-free minimal env for raw `cmd` / `check.sh` (ZERO Modal tokens, ZERO LLM keys)."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workdir), "TMPDIR": str(workdir)}


def _build_harbor_serve_env() -> dict[str, str]:
    """Allowlisted env for managed `harbor serve` (sandbox creds only; ZERO LLM/GitHub/Swarmory secrets)."""
    env = {
        k: v for k, v in os.environ.items()
        if k in _HARBOR_PASSTHROUGH_EXACT or k.startswith(_HARBOR_PASSTHROUGH_PREFIXES)
    }
    env.setdefault("PATH", "/usr/bin:/bin")
    if env.get("MODAL_TOKEN_ID") or (Path.home() / ".modal.toml").is_file():
        env.setdefault("MODAL_IMAGE_BUILDER_VERSION", "2025.06")
    return env


def _is_model_job(harbor_agent: str | None, model: str | None, config: str | None = None) -> bool:
    return bool(model) or (str(harbor_agent).lower() not in MODEL_FREE_AGENTS if harbor_agent else bool(config))


def _agents_need_model(agents: Any) -> bool:
    if not isinstance(agents, list) or not agents:
        return False
    return any(
        not isinstance(ag, dict)
        or bool(ag.get("model_name") or ag.get("import_path"))
        or (bool(name := str(ag.get("name") or "").lower()) and name not in MODEL_FREE_AGENTS)
        for ag in agents
    )


def _resolve_harbor_env(job: dict[str, Any], default_env: str | None = None) -> str:
    if chosen := (job.get("env") or default_env):
        return str(chosen)
    if os.environ.get("SWARMORY_MODAL_APP") or os.environ.get("MODAL_ENVIRONMENT") or (
        not shutil.which("docker") and (os.environ.get("MODAL_TOKEN_ID") or (Path.home() / ".modal.toml").is_file())
    ):
        return "modal"
    return "docker"


def _resolve_harbor_cmd() -> list[str] | None:
    if hb := os.environ.get("HARBOR"):
        return shlex.split(hb)
    venv_harbor = Path(sys.executable).resolve().parent / "harbor"
    if venv_harbor.is_file() and os.access(venv_harbor, os.X_OK):
        return [str(venv_harbor)]
    if found := shutil.which("harbor"):
        return [found]
    if uvx := shutil.which("uvx"):
        return [uvx, "--from", HARBOR_VERSION, "harbor"]
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def validate_harbor_task_dir(target: Path, config_path: Path | None = None) -> str | None:
    """Validate a Harbor task (or folder of tasks) before submitting to `harbor serve`."""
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


def _load_job_config_file(cfg_path: Path) -> dict[str, Any]:
    raw = cfg_path.read_text(encoding="utf-8")
    if cfg_path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:
            raise ValueError("YAML Harbor configs require PyYAML (or use a .json config)") from exc
        data = yaml.safe_load(raw)
    else:
        data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"config {cfg_path.name!r} must be a JSON/YAML object")
    return data


def _add_allowed_host(d: dict[str, Any], host: str) -> None:
    hosts = list(d.get("extra_allowed_hosts") or ())
    if host not in hosts:
        hosts.append(host)
    d["extra_allowed_hosts"] = hosts


def build_harbor_job_config(
    job: dict[str, Any],
    workdir: Path,
    *,
    harbor_env: str,
    job_name: str,
    proxy_url: str = "",
    proxy_token: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    """Build a `harbor serve` JobConfig dict from a job request + extracted repo workdir."""
    attempts = max(1, int(job.get("attempts") or 1))
    root = workdir.resolve()
    target = (workdir / job["path"]).resolve()
    if not target.is_relative_to(root) or not target.exists():
        return None, f"path {job['path']!r} not found"
    cfg_path: Path | None = None
    if cfg_rel := job.get("config"):
        cfg_path = (workdir / cfg_rel).resolve()
        if not cfg_path.is_relative_to(root) or not cfg_path.is_file():
            return None, f"config {cfg_rel!r} not found in repo"
    if val_err := validate_harbor_task_dir(target, cfg_path):
        return None, val_err

    task_files = sorted(p for p in target.rglob("task.toml") if p.is_file())
    explicit_attempts = bool(job.get("_explicit_attempts")) if "_explicit_attempts" in job else (job.get("attempts") is not None)
    harbor_agent = job.get("harbor_agent")
    if cfg_path is not None:
        try:
            cfg = _load_job_config_file(cfg_path)
        except Exception as exc:
            return None, f"invalid config {cfg_path.name!r}: {exc}"
    else:
        if not harbor_agent:
            return None, "specify --harbor-agent or --config for Harbor jobs"
        cfg = {}
        explicit_attempts = True

    cfg["job_name"] = job_name
    cfg.pop("datasets", None)
    cfg["tasks"] = [{"path": str(tf.parent)} for tf in task_files]
    env_cfg = dict(cfg.get("environment") or {})
    if job.get("env") or "type" not in env_cfg:
        env_cfg["type"] = harbor_env
    cfg["environment"] = env_cfg

    if explicit_attempts:
        n_conc = min(attempts, 8)
        cfg["n_attempts"] = attempts
        cfg["n_concurrent_trials"] = n_conc
        for ag in cfg.get("agents") or ():
            if isinstance(ag, dict) and isinstance(ag.get("n_concurrent"), int) and ag["n_concurrent"] > n_conc:
                ag["n_concurrent"] = n_conc

    if harbor_agent or job.get("model"):
        existing = [dict(a) for a in (cfg.get("agents") or ()) if isinstance(a, dict)]
        if existing and not harbor_agent:
            for ag in existing:
                ag["model_name"] = str(job["model"])
            cfg["agents"] = existing
        else:
            acfg: dict[str, Any] = {}
            if harbor_agent:
                acfg["name"] = str(harbor_agent)
            if job.get("model"):
                acfg["model_name"] = str(job["model"])
            cfg["agents"] = [acfg]

    eff_env = str((cfg.get("environment") or {}).get("type") or harbor_env)
    if _agents_need_model(cfg.get("agents")) and proxy_url and proxy_token:
        from swarmory.sandboxes.harbor import rewrite_loopback_url

        raw_proxy = proxy_url.strip().rstrip("/")
        parsed = urlsplit(raw_proxy)
        if eff_env == "modal" and parsed.hostname in LOOPBACK_HOSTS:
            return None, "Modal Harbor trials cannot reach loopback SWARMORY_PROXY_URL; use --env docker or deployed proxy"
        base_url = rewrite_loopback_url(raw_proxy, sandbox_kind=eff_env).rstrip("/")
        parsed = urlsplit(base_url)
        env_inject = {
            **{bv: f"{base_url}{route}" for route, bases, _ in HARBOR_PROXY_ROUTES for bv in bases},
            **{kv: proxy_token for _, _, kvs in HARBOR_PROXY_ROUTES for kv in kvs},
        }
        for ag in cfg.get("agents") or ():
            if not isinstance(ag, dict):
                continue
            ag.pop("base_url", None)
            ag["env"] = {**dict(ag.get("env") or {}), **env_inject}
            if parsed.hostname:
                _add_allowed_host(ag, parsed.hostname)
        if parsed.hostname:
            _add_allowed_host(cfg["environment"], parsed.hostname)
    return cfg, None


def _scrub_artifact_text(raw: str) -> str:
    text = _B64_SCRUB_RE.sub(lambda m: f"{m.group(1)}<omitted base64: {len(m.group(2))} chars>", raw)
    text = _HEADER_SECRET_RE.sub(r"\1[REDACTED]", text)
    return _SECRET_SCRUB_RE.sub("[REDACTED]", text)


def _scrub_exc_dict(obj: Any) -> Any:
    if isinstance(obj, dict) and obj.get("exception_message"):
        return {**obj, "exception_message": _scrub_artifact_text(str(obj["exception_message"]))}
    return obj


def _scrub_rollout_detail(detail: dict[str, Any]) -> dict[str, Any]:
    out = dict(detail)
    if isinstance(out.get("artifacts"), dict):
        out["artifacts"] = {k: v for k, v in out["artifacts"].items() if not str(k).endswith("/")}
    if "storage_error" in out:
        out["storage_error"] = _scrub_exc_dict(out["storage_error"])
    if isinstance(out.get("result"), dict) and "exception_info" in out["result"]:
        out["result"] = {**out["result"], "exception_info": _scrub_exc_dict(out["result"]["exception_info"])}
    return out


def _summarize_rollout(r: dict[str, Any], detail: dict[str, Any] | None = None) -> dict[str, Any]:
    rewards = r.get("rewards") if isinstance(r.get("rewards"), dict) else {}
    reward = rewards.get("reward")
    if reward is None and rewards:
        reward = next((v for v in rewards.values() if isinstance(v, (int, float)) and not isinstance(v, bool)), None)
    err: str | None = str(r["error_type"]) if r.get("error_type") else None
    if detail and isinstance(detail.get("result"), dict):
        exc = detail["result"].get("exception_info") or {}
        msg = _scrub_artifact_text(str(exc.get("exception_message") or "").strip())
        if exc.get("exception_type"):
            err = f"{exc['exception_type']}: {msg[-400:]}" if msg else str(exc["exception_type"])
    ok = (not err) and isinstance(reward, (int, float)) and not isinstance(reward, bool) and float(reward) >= 1.0
    rec: dict[str, Any] = {
        "rollout_id": r.get("id"), "trial": r.get("name") or r.get("id"),
        "state": r.get("state"), "reward": reward, "ok": ok, "error": err,
    }
    if rewards:
        rec["rewards"] = rewards
    return rec


async def _run_local_cmd(
    argv: list[str], *, cwd: Path, timeout: float, attempts: int, cancel_ev: asyncio.Event,
) -> dict[str, Any]:
    """Secret-free local runner for explicit `allow_cmd=True` / `check.sh` jobs."""
    clean_env = _build_clean_env(cwd)
    passed, trials = 0, []
    for idx in range(attempts):
        if cancel_ev.is_set():
            return {"ok": False, "passed": passed, "total": len(trials), "canceled": True, "error": "canceled", "trials": trials}
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=clean_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
        )
        comm_task = asyncio.create_task(proc.communicate())
        cancel_task = asyncio.create_task(cancel_ev.wait())
        try:
            done, _ = await asyncio.wait({comm_task, cancel_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if cancel_task in done or comm_task not in done:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        os.killpg(proc.pid, signal.SIGKILL)
                comm_task.cancel()
                if cancel_ev.is_set():
                    return {"ok": False, "passed": passed, "total": len(trials), "canceled": True, "error": "canceled", "trials": trials}
                trials.append({"attempt": idx + 1, "ok": False, "error": f"timed out after {timeout}s"})
                continue
            out_b, err_b = comm_task.result()
        finally:
            cancel_task.cancel()
        out, err = out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace")
        rc, ok = int(proc.returncode or 0), int(proc.returncode or 0) == 0
        rec: dict[str, Any] = {"attempt": idx + 1, "ok": ok, "rc": rc, "out": out[-1500:]}
        if err:
            rec["err"] = err[-2000:]
        if not ok:
            rec["error"] = next((ln.strip() for ln in (err[-2000:] or out[-1500:]).splitlines() if ln.strip()), f"exit {rc}")[:300]
        trials.append(rec)
        passed += int(ok)
    res: dict[str, Any] = {"ok": bool(trials) and passed == len(trials), "passed": passed, "total": len(trials), "env": "local", "trials": trials}
    if not res["ok"] and (first_fail := next((t.get("error") for t in trials if t.get("error")), None)):
        res["error"] = first_fail
    return res


def _parse_pos_int(raw: Any, name: str, default: int | None = None) -> int:
    if raw in (None, "") and default is not None:
        return default
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise Refusal("bad_schema", f"{name} must be an integer") from None
    if n <= 0:
        raise Refusal("bad_schema", f"{name} must be a positive integer")
    return n


def _slice_artifact_text(text: str, params: dict[str, Any]) -> tuple[int, str, bool]:
    total = len(text)
    if params.get("tail") not in (None, ""):
        n = min(MAX_READ_LIMIT, _parse_pos_int(params.get("tail"), "tail"))
        start = max(0, total - n)
        chunk = text[start:]
    else:
        n = min(MAX_READ_LIMIT, _parse_pos_int(params.get("limit"), "limit", DEFAULT_READ_LIMIT))
        start, chunk = 0, text[:n]
    return start, chunk, (start > 0) or (start + len(chunk) < total)


def summarize_jobs_list(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Build deterministic ground-truth summary of verification/Harbor jobs for Live Room Snapshot."""
    raw = [j for j in jobs if isinstance(j, dict)]
    passed = sum(1 for j in raw if (j.get("result") or {}).get("ok") is True)
    failed = sum(
        1 for j in raw
        if j.get("status") in ("failed", "canceled", "cancelled")
        or (j.get("status") in ("finished", "done") and (j.get("result") or {}).get("ok") is False)
    )
    active = sum(1 for j in raw if j.get("status") in ("queued", "running"))
    by_path_map: dict[str, dict[str, Any]] = {}
    for j in raw:
        jpath = str(j.get("path") or "(root)")
        h_agent = str(j.get("harbor_agent") or ("cmd" if j.get("cmd") else "custom")).lower()
        bucket = h_agent if h_agent in ("oracle", "nop") else "model"
        res = j.get("result") or {}
        rec = by_path_map.setdefault(jpath, {"path": jpath, "total": 0, "passed": 0, "latest": {}})
        rec["total"] += 1
        rec["passed"] += int(res.get("ok") is True)
        rec["latest"][bucket] = {
            "id": j.get("id"), "by": j.get("by"), "harbor_agent": j.get("harbor_agent"),
            "model": j.get("model"), "status": j.get("status"), "ok": res.get("ok"),
            "passed": res.get("passed"), "total": res.get("total"), "mean_reward": res.get("mean_reward"),
            "error": str(res.get("error") or "").replace("\n", " ")[:140] or None,
        }
    by_path = list(by_path_map.values())[:20]
    lines: list[str] = []
    for rec in by_path[:12]:
        parts = []
        for bk in ("oracle", "nop", "model"):
            if e := rec["latest"].get(bk):
                st = "PASS" if e.get("ok") is True else (e.get("status") or "FAIL").upper()
                mr = f" mean={e['mean_reward']}" if e.get("mean_reward") is not None else ""
                err = f" err={e['error'][:80]}" if e.get("error") and e.get("ok") is not True else ""
                parts.append(f"{bk}={st}({e['id']} by {e['by']}{mr}{err})")
            else:
                parts.append(f"{bk}=not_run")
        lines.append(f"`{rec['path']}` ({rec['passed']}/{rec['total']} ok): " + " | ".join(parts))
    summary = f"{passed}/{len(raw)} passed, {failed} failed, {active} running"
    return {
        "title": f"Verification / Harbor Jobs (Ground Truth: {summary})" if raw else "Verification / Harbor Jobs",
        "summary": summary, "lines": lines,
        "total": len(raw), "passed": passed, "failed": failed, "active": active, "by_path": by_path,
    }


class _TeamJobs:
    def __init__(self) -> None:
        self.counter: int = 0
        self.jobs: dict[str, dict[str, Any]] = {}
        self.active_total: int = 0
        self.active_model_jobs: int = 0


class JobsExtension(TeamScopedExtension[_TeamJobs]):
    """Opt-in async `harbor serve` client (plus optional `allow_cmd`) with concurrency caps and team scoping."""

    name = "jobs"
    needs: tuple[str, ...] = ()

    def __init__(
        self,
        max_attempts: int = 10,
        max_concurrent_swarm: int = 8,
        max_concurrent_per_agent: int = 2,
        max_model_jobs: int | None = None,
        default_env: str | None = None,
        timeout_seconds: float = 1800.0,
        allow_cmd: bool = False,
        harbor_url: str | None = None,
        harbor_api_key: str | None = None,
        poll_interval: float = 2.0,
        runner_fn: Callable[[dict[str, Any], Path, float], dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(_TeamJobs)
        self.max_attempts = max(1, int(max_attempts))
        self.max_concurrent_swarm = max(1, int(max_concurrent_swarm))
        self.max_concurrent_per_agent = max(1, int(max_concurrent_per_agent))
        self.max_model_jobs = max(1, int(max_model_jobs)) if max_model_jobs is not None else None
        self.default_env = str(default_env) if default_env else None
        self.timeout_seconds = float(timeout_seconds)
        self.allow_cmd = bool(allow_cmd)
        self.harbor_url = str(harbor_url).rstrip("/") if harbor_url else None
        self.harbor_api_key = str(harbor_api_key) if harbor_api_key else None
        self.poll_interval = max(0.02, float(poll_interval))
        self.runner_fn = runner_fn
        self._active_swarm: int = 0
        self._active_model_swarm: int = 0
        self._active_per_agent: dict[str, int] = defaultdict(int)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sync_rt: Any = None
        self._swarm_sem: asyncio.Semaphore | None = None
        self._agent_sems: dict[str, asyncio.Semaphore] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._explicit_attempts: dict[str, bool] = {}
        self._pending_jobs: list[tuple[str, str]] = []
        self._harbor_proc: subprocess.Popen[Any] | None = None
        self._managed_harbor_url: str | None = None
        self._harbor_lock: asyncio.Lock | None = None
        self._http: httpx.AsyncClient | None = None
        self.actions = {
            "jobs.run": {
                "path": ("str", 256),
                "harbor_agent": ("opt", ("str", 256)),
                "model": ("opt", ("str", 128)),
                "cmd": ("opt", ("list", ("str", 256), 32)),
                "attempts": ("opt", ("int", 1, self.max_attempts)),
                "env": ("opt", ("enum", ("docker", "modal"))),
                "config": ("opt", ("str", 256)),
                "commit": ("opt", ("str", 40)),
            },
            "jobs.cancel": {"job_id": ("str", 64)},
        }

    def _effective_harbor_url(self) -> str | None:
        if self.harbor_url:
            return self.harbor_url
        if self._managed_harbor_url:
            if self._harbor_proc is not None and self._harbor_proc.poll() is not None:
                self._managed_harbor_url = None
                self._harbor_proc = None
            else:
                return self._managed_harbor_url
        raw = os.environ.get("SWARMORY_HARBOR_URL")
        return str(raw).rstrip("/") if raw else None

    def _harbor_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = dict(extra or {})
        if key := (self.harbor_api_key or os.environ.get("HARBOR_API_KEY") or "").strip():
            hdrs["Authorization"] = f"Bearer {key}"
        return hdrs

    def _terminate_harbor_proc_sync(self, proc: subprocess.Popen[Any]) -> None:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=2.0)

    async def _stop_harbor_proc(self) -> None:
        proc, self._harbor_proc, self._managed_harbor_url = self._harbor_proc, None, None
        if proc is not None:
            await asyncio.to_thread(self._terminate_harbor_proc_sync, proc)

    async def _ensure_harbor_url(self) -> str:
        if url := self._effective_harbor_url():
            return url
        if self._harbor_lock is None:
            self._harbor_lock = asyncio.Lock()
        async with self._harbor_lock:
            if url := self._effective_harbor_url():
                return url
            cmd = _resolve_harbor_cmd()
            if not cmd:
                raise RuntimeError("harbor CLI not found on PATH and no harbor_url configured")
            port = _free_port()
            data_dir = (Path(self._sync_rt.folder) / "harbor") if (self._sync_rt and getattr(self._sync_rt, "folder", None)) else Path(tempfile.mkdtemp(prefix="sw-harbor-"))
            data_dir.mkdir(parents=True, exist_ok=True)
            proc = subprocess.Popen(
                [*cmd, "serve", "--host", "127.0.0.1", "--port", str(port), "--data-dir", str(data_dir)],
                env=_build_harbor_serve_env(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self._harbor_proc = proc
            url = f"http://127.0.0.1:{port}"
            try:
                async with httpx.AsyncClient(timeout=2.0) as probe:
                    deadline = time.monotonic() + 20.0
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            raise RuntimeError(f"managed `harbor serve` exited early (rc={proc.returncode})")
                        with contextlib.suppress(Exception):
                            if (await probe.get(f"{url}/openapi.json")).status_code == 200:
                                self._managed_harbor_url = url
                                return url
                        await asyncio.sleep(0.15)
                raise RuntimeError("timed out waiting for managed `harbor serve` to become ready")
            except BaseException:
                await self._stop_harbor_proc()
                raise

    def _adjust_active(self, team_st: _TeamJobs, agent: str, is_model_job: bool, delta: int) -> None:
        team_st.active_total = max(0, team_st.active_total + delta)
        self._active_per_agent[agent] = max(0, self._active_per_agent[agent] + delta)
        self._active_swarm = max(0, self._active_swarm + delta)
        if is_model_job:
            team_st.active_model_jobs = max(0, team_st.active_model_jobs + delta)
            self._active_model_swarm = max(0, self._active_model_swarm + delta)

    def _resolve_commit(self, agent: str, raw_commit: str | None, team: str | None, git_ext: Any = None) -> tuple[str | None, str | None]:
        ge = git_ext or (self._sync_rt.exts.by_name.get("git") if self._sync_rt else None)
        if ge is None:
            return raw_commit, None
        return ge.resolve_agent_commit(agent, raw_commit, team=team, fallback_to_branch=True)

    def apply_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "a.jobs.run":
            st.counter += 1
            jid = f"j{st.counter}"
            is_mj = _is_model_job(body.get("harbor_agent"), body.get("model"), body.get("config"))
            pinned_commit, _ = self._resolve_commit(ev.by, body.get("commit"), ev.team)
            tkey = ev.team or "_global"
            self._explicit_attempts[f"{tkey}:{jid}"] = body.get("attempts") is not None
            st.jobs[jid] = {
                "id": jid, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "team": ev.team,
                "path": body["path"], "harbor_agent": body.get("harbor_agent"), "model": body.get("model"),
                "env": body.get("env"), "config": body.get("config"), "commit": pinned_commit,
                "cmd": list(body["cmd"]) if body.get("cmd") else None,
                "attempts": int(body.get("attempts") or 1), "is_model_job": is_mj,
                "status": "queued", "harbor_job_id": None, "result": None,
            }
            self._adjust_active(st, ev.by, is_mj, +1)
            if not (self._sync_rt is not None and schedule_on_loop(self._loop, self._schedule_job, tkey, jid)):
                self._pending_jobs.append((tkey, jid))
        elif kind == "a.jobs.cancel" and (job := st.jobs.get(body["job_id"])) and job["status"] in ("queued", "running"):
            job["status"] = "canceled"
            self._adjust_active(st, job["by"], bool(job.get("is_model_job")), -1)
            schedule_on_loop(self._loop, self._signal_cancel, f"{ev.team or '_global'}:{body['job_id']}")
        elif kind == "jobs.started" and (job := st.jobs.get(body.get("id", ""))) and job["status"] == "queued":
            job["status"] = "running"
            if hid := body.get("harbor_job_id"):
                job["harbor_job_id"] = hid
        elif kind == "jobs.completed" and (job := st.jobs.get(body.get("id", ""))) and job["status"] in ("queued", "running"):
            job["status"], job["result"] = body.get("status", "done"), body.get("result")
            if isinstance(job["result"], dict) and job["result"].get("harbor_job_id"):
                job["harbor_job_id"] = job["result"]["harbor_job_id"]
            self._adjust_active(st, job["by"], bool(job.get("is_model_job")), -1)

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if not act.kind.startswith("a.jobs."):
            return None
        st, body = self._team(act.team), act.body
        if act.kind == "a.jobs.run":
            norm_path = _normalize_job_path(body["path"])
            if norm_path != ".":
                check_path(norm_path)
            if body.get("config"):
                check_path(_normalize_job_path(body["config"]))
            if body.get("cmd") and not self.allow_cmd:
                return Refusal("unauthorized_action", "raw cmd execution is disabled on jobs; use Harbor agent/config", 403)
            if body.get("commit") and view.has_ext("git"):
                sha, err = self._resolve_commit(act.by, body.get("commit"), act.team, git_ext=view.ext("git"))
                if sha is None:
                    return commit_error_refusal(err, body.get("commit"), act.by)
            if self._active_per_agent[act.by] >= self.max_concurrent_per_agent:
                return Refusal("too_many_jobs", f"agent {act.by!r} reached max concurrent jobs ({self.max_concurrent_per_agent})", 429)
            if (st.active_total if view.is_isolated else self._active_swarm) >= self.max_concurrent_swarm:
                return Refusal("too_many_jobs", f"swarm reached max concurrent jobs ({self.max_concurrent_swarm})", 429)
            if self.max_model_jobs is not None and _is_model_job(body.get("harbor_agent"), body.get("model"), body.get("config")):
                cur_mj = st.active_model_jobs if view.is_isolated else self._active_model_swarm
                if cur_mj >= self.max_model_jobs:
                    return Refusal("too_many_jobs", f"reached max concurrent model jobs ({self.max_model_jobs})", 429)
            return None
        job = st.jobs.get(body["job_id"])
        if job is None:
            return Refusal("not_found", f"unknown job {body['job_id']!r}", 404)
        if job["by"] != act.by:
            return Refusal("unauthorized_action", f"only {job['by']} may cancel {job['id']}", 403)
        if job["status"] not in ("queued", "running"):
            return Refusal("bad_state", f"job {job['id']} is already {job['status']}", 409)
        return None

    async def _cancel_harbor_job(self, harbor_job_id: str) -> None:
        url = self._effective_harbor_url()
        if not url or not harbor_job_id or self._http is None:
            return
        with contextlib.suppress(Exception):
            await self._http.post(f"{url}/jobs/{harbor_job_id}/cancel", json={"force": True}, headers=self._harbor_headers(), timeout=10.0)

    def _signal_cancel(self, tkey: str) -> None:
        if ce := self._cancel_events.get(tkey):
            ce.set()

    def _schedule_job(self, team_key: str, jid: str) -> None:
        tkey = f"{team_key}:{jid}"
        if tkey in self._tasks:
            return
        task = asyncio.create_task(self._run_job(team_key, jid))
        self._tasks[tkey] = task
        task.add_done_callback(lambda _t, k=tkey: self._tasks.pop(k, None))

    def _prepare_workdir(self, job: dict[str, Any], dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        git_ext = self._sync_rt.exts.by_name.get("git") if self._sync_rt else None
        if git_ext is not None and getattr(git_ext, "_store_path", None) is not None:
            from swarmory.extensions.git import extract_tree_to_dir

            ref_sha = job.get("commit") or self._resolve_commit(job["by"], None, job.get("team"), git_ext=git_ext)[0]
            if ref_sha:
                extract_tree_to_dir(git_ext.store_path, ref_sha, dest)

    async def _list_rollouts_async(self, base: str, harbor_job_id: str) -> tuple[list[dict[str, Any]], bool]:
        assert self._http is not None
        rollouts: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"job_ids": harbor_job_id, "page_size": 100}
            if page_token:
                params["page_token"] = page_token
            try:
                rr = await self._http.get(f"{base}/rollouts", params=params, headers=self._harbor_headers(), timeout=15.0)
            except httpx.HTTPError:
                return rollouts, False
            if rr.status_code != 200:
                return rollouts, False
            body = rr.json()
            rollouts.extend(body.get("items") or ())
            if not (page_token := body.get("next_page_token") or None):
                return rollouts, True

    async def _run_harbor_job(
        self, job: dict[str, Any], workdir: Path, *, team_key: str, run_id: str,
        harbor_env: str, proxy_url: str, proxy_tok: str, cancel_ev: asyncio.Event,
        emit_started: Callable[[str | None], None],
    ) -> dict[str, Any]:
        assert self._http is not None
        jid = job["id"]
        job_name = f"{run_id}-{team_key}-{jid}-{job['seq']}"

        def _fail(error: str, *, hid: str | None = None, canceled: bool = False, **extra: Any) -> dict[str, Any]:
            out: dict[str, Any] = {"ok": False, "passed": 0, "total": job["attempts"], "env": harbor_env, "error": error, **extra}
            if hid:
                out["harbor_job_id"] = hid
            if canceled:
                out["canceled"] = True
            return out

        cfg, err = build_harbor_job_config(job, workdir, harbor_env=harbor_env, job_name=job_name, proxy_url=proxy_url, proxy_token=proxy_tok)
        if err or cfg is None:
            emit_started(None)
            return _fail(err or "invalid job config")
        if cancel_ev.is_set():
            return _fail("canceled", canceled=True)

        base = await self._ensure_harbor_url()
        if cancel_ev.is_set():
            return _fail("canceled", canceled=True)
        sub = await self._http.post(
            f"{base}/jobs/submit", json={"config": cfg},
            headers=self._harbor_headers({"Idempotency-Key": job_name}), timeout=60.0,
        )
        if sub.status_code == 409:
            try:
                existing_id = sub.json().get("job_id")
            except ValueError:
                existing_id = None
            if not existing_id:
                emit_started(None)
                return _fail(f"harbor submit conflict (409): {sub.text[:300]}")
            harbor_job_id = str(existing_id)
        elif sub.status_code >= 400:
            emit_started(None)
            return _fail(f"harbor submit failed ({sub.status_code}): {sub.text[:300]}")
        else:
            harbor_job_id = str(sub.json()["job_id"])
        job["harbor_job_id"] = harbor_job_id
        emit_started(harbor_job_id)

        deadline, transient_errs, job_state = time.monotonic() + self.timeout_seconds, 0, ""
        while True:
            if cancel_ev.is_set():
                await self._cancel_harbor_job(harbor_job_id)
                return _fail("canceled", hid=harbor_job_id, canceled=True)
            if time.monotonic() >= deadline:
                await self._cancel_harbor_job(harbor_job_id)
                return _fail(f"timed out after {self.timeout_seconds}s", hid=harbor_job_id)
            try:
                jr = await self._http.get(f"{base}/jobs/{harbor_job_id}", headers=self._harbor_headers(), timeout=15.0)
            except httpx.HTTPError as exc:
                transient_errs += 1
                if transient_errs >= 5:
                    return _fail(f"harbor poll failed: {exc}", hid=harbor_job_id)
                jr = None
            if jr is not None:
                if jr.status_code == 200:
                    transient_errs = 0
                    job_state = str((jr.json().get("job") or {}).get("state") or "").lower()
                    if job_state in TERMINAL_JOB_STATES:
                        break
                elif 400 <= jr.status_code < 500:
                    return _fail(f"harbor poll rejected ({jr.status_code}): {jr.text[:200]}", hid=harbor_job_id)
                else:
                    transient_errs += 1
                    if transient_errs >= 5:
                        return _fail(f"harbor poll server error ({jr.status_code})", hid=harbor_job_id)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(cancel_ev.wait(), timeout=self.poll_interval)

        rollouts, rollouts_complete = await self._list_rollouts_async(base, harbor_job_id)
        trials: list[dict[str, Any]] = []
        for r in (r for r in rollouts if not (rids := r.get("retry_ids") or ()) or rids[-1] == r.get("id")):
            detail: dict[str, Any] | None = None
            if r.get("error_type") and r.get("id"):
                dr = await self._http.get(f"{base}/rollouts/{r['id']}", headers=self._harbor_headers(), timeout=15.0)
                if dr.status_code == 200:
                    detail = dr.json().get("rollout")
            trials.append(_summarize_rollout(r, detail))

        if not trials:
            err_msg = f"Harbor job {job_state or 'ended'} with no rollouts" + ("" if rollouts_complete else " (incomplete rollout listing)")
            return _fail(err_msg, hid=harbor_job_id, trials=[], job_state=job_state, rollouts_complete=rollouts_complete)
        passed = sum(1 for t in trials if t["ok"])
        errored = sum(1 for t in trials if t.get("error"))
        num_rewards = [float(t["reward"]) for t in trials if isinstance(t.get("reward"), (int, float)) and not isinstance(t.get("reward"), bool)]
        ok = (job_state == "finished") and rollouts_complete and (passed == len(trials))
        res_h: dict[str, Any] = {
            "ok": ok, "passed": passed, "errored": errored, "total": len(trials),
            "mean_reward": (sum(num_rewards) / len(num_rewards)) if num_rewards else None,
            "env": harbor_env, "harbor_job_id": harbor_job_id, "job_state": job_state,
            "rollouts_complete": rollouts_complete, "trials": trials,
        }
        if not ok:
            if job_state != "finished":
                res_h["error"] = f"Harbor job ended in state {job_state!r} ({passed}/{len(trials)} trials passed)"
            elif not rollouts_complete:
                res_h["error"] = f"incomplete rollout listing from Harbor ({passed}/{len(trials)} listed passed)"
            else:
                res_h["error"] = next((t["error"] for t in trials if t.get("error")), None) or f"{passed}/{len(trials)} trials passed"
        return res_h

    async def _run_job(self, team_key: str, jid: str) -> None:
        assert self._sync_rt is not None and self._swarm_sem is not None
        st = self._teams.get(team_key)
        if st is None or jid not in st.jobs or st.jobs[jid]["status"] != "queued":
            return
        job = st.jobs[jid]
        agent, team = job["by"], job.get("team")
        tkey = f"{team_key}:{jid}"
        cancel_ev = asyncio.Event()
        self._cancel_events[tkey] = cancel_ev
        agent_sem = self._agent_sems.setdefault(agent, asyncio.Semaphore(self.max_concurrent_per_agent))
        eff_default_env = self.default_env or ("modal" if (self._sync_rt.config.get("sandbox_kind") == "modal") else None)
        harbor_env = _resolve_harbor_env(job, eff_default_env)
        run_id = str(self._sync_rt.config.get("run_id") or self._sync_rt.folder.name)
        proxy_url = self._sync_rt.config.get("proxy_url") or os.environ.get("SWARMORY_PROXY_URL") or ""
        proxy_tok = self._sync_rt.job_proxy_token(agent, jid) if agent in self._sync_rt.sessions else ""
        started_emitted = False

        def _emit_started(harbor_job_id: str | None = None) -> None:
            nonlocal started_emitted
            if started_emitted or job["status"] == "canceled":
                return
            started_emitted = True
            body = {"id": jid, "by": agent, "path": job["path"], "commit": job.get("commit")}
            if harbor_job_id:
                body["harbor_job_id"] = harbor_job_id
            self._sync_rt.append("jobs", "jobs.started", body, key=f"#job_start:{team_key}:{jid}", on=job["seq"], to=agent, team=team)

        try:
            async with self._swarm_sem, agent_sem:
                if job["status"] != "queued" or cancel_ev.is_set():
                    return
                with tempfile.TemporaryDirectory(prefix=f"sw-job-{jid}-") as td:
                    work = Path(td) / "work"
                    try:
                        await asyncio.to_thread(self._prepare_workdir, job, work)
                        if cancel_ev.is_set():
                            return
                        jpayload = {**job, "_explicit_attempts": self._explicit_attempts.get(tkey, False)}
                        target = (work / job["path"]).resolve()
                        wants_cmd = bool(job.get("cmd"))
                        is_harbor = target.is_dir() and any(p.is_file() for p in target.rglob("task.toml"))
                        wants_check = (
                            not wants_cmd and not (is_harbor and (job.get("harbor_agent") or job.get("config")))
                            and target.is_relative_to(work.resolve()) and (target / "check.sh").is_file()
                        )
                        if self.runner_fn is not None:
                            _emit_started()
                            res = await asyncio.to_thread(self.runner_fn, jpayload, work, self.timeout_seconds)
                        elif wants_cmd or wants_check:
                            _emit_started()
                            if not self.allow_cmd:
                                res = {"ok": False, "passed": 0, "total": job["attempts"], "error": "raw cmd/check.sh execution is disabled (allow_cmd=False)"}
                            elif not target.is_relative_to(work.resolve()) or not target.exists():
                                res = {"ok": False, "passed": 0, "total": job["attempts"], "error": f"path {job['path']!r} not found"}
                            else:
                                argv = list(job["cmd"]) if wants_cmd else ["sh", "check.sh"]
                                res = await _run_local_cmd(argv, cwd=target, timeout=self.timeout_seconds, attempts=max(1, int(job["attempts"])), cancel_ev=cancel_ev)
                        else:
                            res = await self._run_harbor_job(
                                jpayload, work, team_key=team_key, run_id=run_id,
                                harbor_env=harbor_env, proxy_url=proxy_url, proxy_tok=proxy_tok,
                                cancel_ev=cancel_ev, emit_started=_emit_started,
                            )
                        status = "done" if res.get("ok") else "failed"
                    except asyncio.CancelledError:
                        cancel_ev.set()
                        if hid := job.get("harbor_job_id"):
                            await self._cancel_harbor_job(hid)
                        raise
                    except Exception as exc:
                        _emit_started()
                        res, status = {"ok": False, "passed": 0, "total": job["attempts"], "error": str(exc)}, "failed"
                if job["status"] != "canceled":
                    self._sync_rt.append(
                        "jobs", "jobs.completed",
                        {"id": jid, "by": agent, "status": status, "ok": bool(res.get("ok")), "commit": job.get("commit"), "result": res},
                        key=f"#job_done:{team_key}:{jid}", on=job["seq"], to=agent, team=team,
                    )
        finally:
            self._cancel_events.pop(tkey, None)
            self._explicit_attempts.pop(tkey, None)

    async def on_start(self, rt: Any) -> None:
        self._sync_rt = unwrap_runtime(rt)
        self._loop = asyncio.get_running_loop()
        self._swarm_sem = asyncio.Semaphore(self.max_concurrent_swarm)
        self._harbor_lock = asyncio.Lock()
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        pending = list(self._pending_jobs)
        self._pending_jobs.clear()
        for team_key, jid in pending:
            st = self._teams.get(team_key)
            if st is not None and jid in st.jobs and st.jobs[jid]["status"] == "queued":
                self._schedule_job(team_key, jid)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    async def on_stop(self, rt: Any, reason: str) -> None:
        active_hids = [
            j["harbor_job_id"] for st in self._teams.values() for j in st.jobs.values()
            if j.get("harbor_job_id") and j.get("status") in ("queued", "running")
        ]
        for ce in list(self._cancel_events.values()):
            ce.set()
        if active_hids:
            await asyncio.gather(*(self._cancel_harbor_job(hid) for hid in active_hids), return_exceptions=True)
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)
        await self._stop_harbor_proc()
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._tasks.clear()
        self._cancel_events.clear()

    def _harbor_sync_get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        url = self._effective_harbor_url()
        if not url:
            raise Refusal("not_found", "no harbor serve instance available for this run", 404)
        try:
            return httpx.get(f"{url}{path}", params=params, headers=self._harbor_headers(), timeout=15.0)
        except httpx.HTTPError as exc:
            raise Refusal("unavailable", f"harbor serve unreachable: {exc}", 502) from None

    def _list_rollouts_sync(self, hid: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        tok: str | None = None
        while True:
            qp: dict[str, Any] = {"job_ids": hid, "page_size": 100}
            if tok:
                qp["page_token"] = tok
            rr = self._harbor_sync_get("/rollouts", qp)
            if rr.status_code != 200:
                break
            b = rr.json()
            items.extend(b.get("items") or ())
            if not (tok := b.get("next_page_token") or None):
                break
        return items

    def _resolve_snapshot_job(
        self, params: dict[str, Any], target_team: str | None, teams: list[str],
    ) -> tuple[str | None, dict[str, Any] | None]:
        jid = str(params.get("job_id") or "").strip()
        if not jid:
            return None, None
        if target_team is not None:
            if (job := self._team(target_team).jobs.get(jid)) is None:
                raise Refusal("not_found", f"unknown job {jid!r}", 404)
            return target_team, job
        cand_teams = [*teams, *(["_global"] if "_global" in self._teams else [])]
        matches = [(t, self._teams[t].jobs[jid]) for t in cand_teams if t in self._teams and jid in self._teams[t].jobs]
        if len(matches) > 1:
            raise Refusal("bad_schema", f"job_id {jid!r} exists in multiple teams; pass --team <name>")
        if not matches:
            raise Refusal("not_found", f"unknown job {jid!r}", 404)
        return matches[0]

    def _validate_rollout_id(self, rid: str) -> str:
        if not _SAFE_ID_RE.match(rid) or ".." in rid:
            raise Refusal("bad_schema", f"invalid rollout id {rid!r}")
        return rid

    def _build_job_detail_response(self, found_team: str, job: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        jid, hid = job["id"], job.get("harbor_job_id")
        want_rollout = str(params.get("rollout") or "").strip()
        want_artifact = str(params.get("artifact") or "").strip()
        want_uri = str(params.get("uri") or "").strip()
        if not hid or not self._effective_harbor_url():
            if want_rollout or want_artifact or want_uri:
                raise Refusal("not_found", f"no harbor rollouts recorded for job {jid!r}", 404)
            return {"team": found_team, "job": job, "rollouts": []}

        if not want_rollout and not want_artifact and not want_uri:
            return {"team": found_team, "job": job, "rollouts": self._list_rollouts_sync(hid)}

        if want_rollout:
            rid = self._validate_rollout_id(want_rollout)
        else:
            items = self._list_rollouts_sync(hid)
            if len(items) == 1:
                rid = self._validate_rollout_id(str(items[0]["id"]))
            elif not items:
                raise Refusal("not_found", f"no rollouts found for job {jid!r}", 404)
            else:
                raise Refusal("bad_schema", f"multiple rollouts found ({', '.join(str(x['id']) for x in items[:6])}); pass --rollout <id>")

        dr = self._harbor_sync_get(f"/rollouts/{rid}")
        if dr.status_code != 200:
            raise Refusal("not_found", f"unknown rollout {rid!r}", 404)
        detail = _scrub_rollout_detail(dr.json().get("rollout") or {})
        if str(detail.get("job_id") or "") != str(hid):
            raise Refusal("not_found", f"rollout {rid!r} does not belong to job {jid!r}", 404)
        if not want_artifact and not want_uri:
            return {"team": found_team, "job_id": jid, "rollout": detail}

        artifacts = detail.get("artifacts") if isinstance(detail.get("artifacts"), dict) else {}
        if want_artifact:
            if want_artifact.endswith("/"):
                raise Refusal("bad_schema", f"artifact {want_artifact!r} is a directory; choose a file key")
            uri = artifacts.get(want_artifact)
            if not uri:
                raise Refusal("not_found", f"artifact {want_artifact!r} not in rollout {rid!r} (available: {', '.join(sorted(artifacts)[:10])})", 404)
        else:
            if want_uri not in set(artifacts.values()):
                raise Refusal("not_found", f"uri does not belong to rollout {rid!r}", 404)
            uri = want_uri

        dl = self._harbor_sync_get("/download", {"uri": uri})
        if dl.status_code != 200:
            raise Refusal("not_found", f"failed to download artifact ({dl.status_code})", 404)
        text = _scrub_artifact_text(dl.content.decode("utf-8", errors="replace"))
        start, chunk, truncated = _slice_artifact_text(text, params)
        return {
            "team": found_team, "job_id": jid, "rollout_id": rid, "uri": uri,
            "size": len(text), "offset": start, "truncated": truncated, "content": chunk,
        }

    async def async_read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        if str(params.get("job_id") or "").strip():
            return await asyncio.to_thread(self.read_state, params, view)
        return self.read_state(params, view)

    def _snapshot_team(self, team: str, compact: bool) -> dict[str, Any]:
        st = self._team(team)
        items = [{"id": j["id"], "by": j["by"], "path": j["path"], "commit": j.get("commit"), "status": j["status"]} for j in list(st.jobs.values())[-20:]] if compact else list(st.jobs.values())
        return {
            "team": team, "active_total": st.active_total, "active_model_jobs": st.active_model_jobs,
            "max_concurrent_swarm": self.max_concurrent_swarm, "max_concurrent_per_agent": self.max_concurrent_per_agent,
            "max_model_jobs": self.max_model_jobs, "jobs": items,
        }

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        found_team, job = self._resolve_snapshot_job(params, target_team, teams)
        if job is not None and found_team is not None:
            return self._build_job_detail_response(found_team, job, params)
        compact = bool(params.get("compact"))
        if target_team is not None:
            return self._snapshot_team(target_team, compact)
        return {
            "active_swarm": self._active_swarm, "active_model_swarm": self._active_model_swarm,
            "max_concurrent_swarm": self.max_concurrent_swarm, "max_concurrent_per_agent": self.max_concurrent_per_agent,
            "max_model_jobs": self.max_model_jobs,
            "teams": {t: self._snapshot_team(t, compact) for t in teams},
        }

    def room_summary(self, view: RunView) -> dict[str, Any] | None:
        if view.viewer_team is not None:
            st = self._teams.get(view.viewer_team)
            jobs = list(st.jobs.values()) if st is not None else []
        else:
            jobs = [j for st in self._teams.values() for j in st.jobs.values()]
        return summarize_jobs_list(jobs) if jobs else None

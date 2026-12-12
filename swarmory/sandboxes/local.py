"""Local subprocess sandbox for development and offline testing."""
from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
import contextlib
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Any

from .base import SandboxError, check_agent_env, validate_net

logger = logging.getLogger(__name__)

OS_SANDBOX_MODES: frozenset[str] = frozenset({"auto", "seatbelt", "bubblewrap", "none"})
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_OS_PROBE_CACHE: dict[tuple[str, str], bool] = {}


def _norm_paths(paths: Iterable[str | Path]) -> list[str]:
    return list(dict.fromkeys(os.path.realpath(os.path.abspath(str(p))) for p in paths if p))


def _collect_writable(cwd: str | Path, env: dict[str, str], extra: Iterable[str | Path] = ()) -> list[str]:
    return _norm_paths([cwd, *extra, *(env.get(k, "") for k in ("SWARMORY_WORKDIR", "SWARMORY_DIR", "HOME"))])


def _kill_pg(proc: subprocess.Popen[Any]) -> None:
    # Do not poll here. A dead group leader may still have live descendants.
    if proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin returns EPERM for a group containing only its zombie leader.
            if proc.poll() is None:
                raise


def _poll_worker(proc: subprocess.Popen[Any]) -> int | None:
    """Clean the private group before reaping the leader, while its ID cannot be reused."""
    if proc.returncode is not None:
        return proc.returncode
    if hasattr(os, "waitid"):
        if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            return None
    elif sys.platform == "darwin":
        # Some macOS Python builds omit waitid. Darwin stops resolving
        # the group of a zombie leader before its parent reaps it.
        with contextlib.suppress(ProcessLookupError):
            os.getpgid(proc.pid)
            return None
    else:
        return proc.poll()
    _kill_pg(proc)
    return proc.wait()


def build_seatbelt_profile(writable_paths: Iterable[str | Path], *, net: str | list[str] = "none") -> str:
    """Build a macOS Seatbelt (SBPL) profile: allow reads, fence writes to granted paths, block external egress when restricted."""
    lines = [
        "(version 1)", "(allow default)", "(deny file-write*)",
        '(allow file-write* (literal "/dev/null") (literal "/dev/tty") (literal "/dev/zero") (literal "/dev/urandom") (literal "/dev/dtracehelper") (subpath "/tmp") (subpath "/private/tmp"))',
    ]
    for p in _norm_paths(writable_paths):
        esc = p.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'(allow file-write* (subpath "{esc}"))')
    if net == "none" or (isinstance(net, (list, tuple)) and net and all(h in _LOOPBACK_HOSTS for h in net)):
        lines.extend(["(deny network-outbound)", '(allow network-outbound (remote ip "localhost:*"))', "(allow network-outbound (remote unix-socket))"])
    return "\n".join(lines)


def build_bwrap_cmd(
    cmd: Sequence[str], writable_paths: Iterable[str | Path], *,
    cwd: str | Path | None = None, net: str | list[str] = "none", bwrap_bin: str = "bwrap",
) -> list[str]:
    """Build a Linux bubblewrap argv: read-only root, private /tmp, writable binds for granted paths, optional --unshare-net."""
    argv = [bwrap_bin, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--die-with-parent"]
    if net == "none":
        argv.append("--unshare-net")
    for p in _norm_paths(writable_paths):
        if p != "/tmp":
            argv.extend(["--bind", p, p])
    if cwd:
        argv.extend(["--chdir", os.path.realpath(os.path.abspath(str(cwd)))])
    return [*argv, "--", *[str(c) for c in cmd]]


def _probe_os_sandbox(backend: str, binary: str) -> bool:
    if (key := (backend, binary)) in _OS_PROBE_CACHE:
        return _OS_PROBE_CACHE[key]
    probe_bin = shutil.which("true") or sys.executable
    tail = [probe_bin] if probe_bin != sys.executable else [sys.executable, "-c", ""]
    cmd = [binary, "-p", "(version 1)(allow default)", *tail] if backend == "seatbelt" else [binary, "--ro-bind", "/", "/", "--", *tail]
    try:
        ok = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        logger.warning("local OS sandbox %s (%s) unavailable in this environment; running unsandboxed", backend, binary)
    _OS_PROBE_CACHE[key] = ok
    return ok


def wrap_os_sandbox_cmd(
    cmd: Sequence[str], *, cwd: str | Path, writable_paths: Iterable[str | Path] = (),
    net: str | list[str] = "none", mode: str = "auto", platform: str | None = None, probe: bool = True,
) -> tuple[list[str], str]:
    """Wrap cmd with macOS Seatbelt or Linux bubblewrap; returns (argv, active_backend)."""
    if mode not in OS_SANDBOX_MODES:
        raise ValueError(f"unknown os_sandbox mode {mode!r} (expected one of {sorted(OS_SANDBOX_MODES)})")
    raw = [str(c) for c in cmd]
    plat = sys.platform if platform is None else platform
    backend = ("seatbelt" if plat == "darwin" else "bubblewrap" if plat.startswith("linux") else "none") if mode == "auto" else mode
    if backend == "none":
        return raw, "none"
    exe = "sandbox-exec" if backend == "seatbelt" else "bwrap"
    binary = shutil.which(exe)
    if not binary:
        if mode != "auto":
            raise RuntimeError(f"os_sandbox={mode!r} requires {exe!r} on PATH")
        return raw, "none"
    if mode == "auto" and probe and not _probe_os_sandbox(backend, binary):
        return raw, "none"
    grants = [cwd, *writable_paths]
    if backend == "seatbelt":
        return [binary, "-p", build_seatbelt_profile(grants, net=net), *raw], "seatbelt"
    return build_bwrap_cmd(raw, grants, cwd=cwd, net=net, bwrap_bin=binary), "bubblewrap"


class LocalSandbox:
    """Local subprocess sandbox for zero-Docker runs, pytest, and swarmory check."""

    kind = "local"

    def __init__(self, os_sandbox: str = "auto") -> None:
        if os_sandbox not in OS_SANDBOX_MODES:
            raise ValueError(f"unknown os_sandbox mode {os_sandbox!r} (expected one of {sorted(OS_SANDBOX_MODES)})")
        self.os_sandbox = os_sandbox
        self._procs: dict[str, tuple[subprocess.Popen[Any], dict[str, str]]] = {}
        self._lock = threading.Lock()

    async def start(self, spec: dict[str, Any]) -> str:
        net = validate_net(spec.get("net", "none"))
        env = dict(spec.get("env") or {})
        check_agent_env(env, extra_forbidden=spec.get("forbidden_env") or ())
        cwd = str(spec.get("cwd") or ".")
        mode = str(spec.get("os_sandbox") or self.os_sandbox)
        writable = _collect_writable(cwd, env, spec.get("writable_paths") or ())
        cmd, active_sb = wrap_os_sandbox_cmd(spec["cmd"], cwd=cwd, writable_paths=writable, net=net, mode=mode)
        if active_sb != "none" and (td := env.get("TMPDIR")):
            rtd = os.path.realpath(os.path.abspath(td))
            if not any(rtd == r or rtd.startswith(r.rstrip(os.sep) + os.sep) for r in writable):
                env["TMPDIR"] = "/tmp"
        sid = f"proc-{secrets.token_hex(6)}"
        log_handle = None
        stdout_t: Any = subprocess.DEVNULL
        stderr_t: Any = subprocess.DEVNULL
        if log_path := spec.get("log_path"):
            lp = Path(log_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            log_handle = lp.open("ab")
            stdout_t, stderr_t = log_handle, subprocess.STDOUT
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdout=stdout_t,
                stderr=stderr_t,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise SandboxError(str(exc)) from exc
        finally:
            if log_handle is not None:
                log_handle.close()
        tags = {str(k): str(v) for k, v in (spec.get("tags") or {}).items()}
        with self._lock:
            self._procs[sid] = (proc, tags)
        return sid

    def poll_exit(self, sandbox_id: str) -> int | None:
        with self._lock:
            item = self._procs.get(sandbox_id)
            return _poll_worker(item[0]) if item is not None else None

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        want = {str(k): str(v) for k, v in (tags or {}).items()}
        with self._lock:
            return [
                {"id": sid, "pid": proc.pid, "tags": dict(stags)}
                for sid, (proc, stags) in self._procs.items()
                if all(stags.get(k) == v for k, v in want.items()) and _poll_worker(proc) is None
            ]

    async def stop(self, sandbox_id: str) -> None:
        with self._lock:
            item = self._procs.pop(sandbox_id, None)
        if item is None:
            return
        proc, _ = item
        _kill_pg(proc)
        await asyncio.to_thread(proc.wait)

    def _run_cmd_sync(
        self,
        cwd: Path,
        cmd: list[str],
        timeout: float = 60.0,
        env: dict[str, str] | None = None,
    ) -> tuple[int | None, str]:
        extra_env = dict(env or {})
        check_agent_env(extra_env)
        tmp = Path(tempfile.mkdtemp(prefix="sw-cmd-tmp-"))
        os.chmod(tmp, 0o777)
        proc_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp),
            "TMPDIR": str(tmp),
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "no_proxy": "127.0.0.1,localhost,::1",
            "HTTP_PROXY": "http://127.0.0.1:0",
            "http_proxy": "http://127.0.0.1:0",
            "HTTPS_PROXY": "http://127.0.0.1:0",
            "https_proxy": "http://127.0.0.1:0",
            **extra_env,
        }
        kw: dict[str, Any] = {
            "cwd": str(cwd),
            "env": proc_env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "start_new_session": True,
        }
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            kw["user"] = 65534
            kw["group"] = 65534
        try:
            wrapped, _ = wrap_os_sandbox_cmd(cmd, cwd=cwd, writable_paths=_collect_writable(cwd, proc_env, [tmp]), net=["127.0.0.1"], mode=self.os_sandbox)
            proc = subprocess.Popen(wrapped, **kw)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise SandboxError(str(exc)) from exc
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        try:
            out_b, _ = proc.communicate(timeout=float(timeout))
            return proc.returncode, (out_b or b"").decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            _kill_pg(proc)
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
            partial = exc.output.decode("utf-8", errors="replace") if isinstance(exc.output, bytes) else (exc.output or "")
            return None, partial
        finally:
            _kill_pg(proc)
            shutil.rmtree(tmp, ignore_errors=True)

    async def run_cmd(
        self,
        cwd: Path,
        cmd: list[str],
        timeout: float = 60.0,
        env: dict[str, str] | None = None,
    ) -> tuple[int | None, str]:
        return await asyncio.to_thread(self._run_cmd_sync, Path(cwd), list(cmd), float(timeout), env)

    def close(self) -> None:
        """Terminate any tracked subprocesses left running."""
        with self._lock:
            items = list(self._procs.values())
            self._procs.clear()
        for proc, _ in items:
            _kill_pg(proc)
            proc.wait()

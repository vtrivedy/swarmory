"""Local subprocess sandbox, pipelined candidate grading, and verify_cmd helper."""
from __future__ import annotations

import asyncio
import contextlib
import json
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
from typing import Any, Callable

from .base import SandboxError, check_seat_env, validate_net

PIPELINE_CHUNK_BYTES = 16384
logger = logging.getLogger(__name__)


def extract_tree(store_path: Path, tree: str) -> Path:
    """Extract a git tree into a fresh temporary directory with safe permissions."""
    from swarmory.extensions.git_repo import extract_tree_to_dir

    folder = Path(tempfile.mkdtemp(prefix="sw-check-"))
    os.chmod(folder, 0o755)
    try:
        extract_tree_to_dir(store_path, tree, folder)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    for root, dirs, files in os.walk(folder):
        for d in dirs:
            os.chmod(os.path.join(root, d), 0o755)
        for f in files:
            fp = os.path.join(root, f)
            os.chmod(fp, 0o755 if os.stat(fp).st_mode & 0o111 else 0o644)
    return folder


def build_runner_spec(
    sandbox_kind: str,
    cwd: Path,
    runner_path: Path,
    mode: str,
    max_bytes: int,
    tests_host: Path | None = None,
) -> tuple[dict[str, Any], str, str]:
    remote = sandbox_kind == "modal"
    ro_mounts = [(str(runner_path), "/judge/runner.py")]
    tests_dir = "/judge/tests" if remote else str(tests_host or "")
    if mode == "command" and tests_host and tests_host.exists():
        ro_mounts.append((str(tests_host), "/judge/tests"))
    py = "python3" if remote else sys.executable
    runner = "/judge/runner.py" if remote else str(runner_path)
    return {"cwd": str(cwd), "net": "none", "ro_mounts": ro_mounts, "cmd": [py, "-I", runner, mode, str(max_bytes)]}, py, tests_dir


def json_eq(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return (
            isinstance(a, (int, float))
            and isinstance(b, (int, float))
            and type(a) is not bool
            and type(b) is not bool
            and a == b
        )
    if isinstance(a, list):
        return len(a) == len(b) and all(json_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(json_eq(a[k], b[k]) for k in a)
    return a == b


def run_sandbox_cases(
    sandbox: Any,
    store_path: Path,
    tree: str,
    runner_path: Path,
    target_cfg: dict[str, Any],
    cases: list[dict[str, Any]],
    max_b: int,
    tests_host: Path,
    eq_fn: Callable[[Any, Any], bool],
) -> tuple[int | None, Any]:
    """Execute benchmark cases with pipelined chunked stdin writes (avoids N sequential gRPC round-trips)."""
    mode = target_cfg.get("runner", "python-call")
    metric = target_cfg.get("metric", "pass")
    folder = extract_tree(store_path, tree)
    try:
        spec, py, tests_dir = build_runner_spec(sandbox.kind, folder, runner_path, mode, max_b, tests_host)

        def io_handler(stdin: Any, stdout: Any) -> Any:
            if mode == "command":
                cmd = [
                    s.format(tests_dir=tests_dir, python=py)
                    for s in (target_cfg.get("cmd") or [py, "-I", f"{tests_dir}/run_tests.py"])
                ]
                stdin.write((json.dumps({"cmd": cmd, "tests_dir": tests_dir}) + "\n").encode("utf-8"))
                stdin.flush()
                stdin.close()
                raw = stdout.readline(max_b + 1)
                if not raw or not raw.endswith(b"\n") or len(raw) > max_b or stdout.read(1):
                    return None
                ans = json.loads(raw.decode("utf-8"))
                want_ids = [c["id"] for c in cases]
                got = ans.get("cases") if isinstance(ans, dict) and isinstance(ans.get("cases"), dict) else {}
                passed = sum(got.get(w) is True for w in want_ids)
                return passed, (ans.get("code") == 0 and bool(want_ids) and passed == len(want_ids))

            # Pipeline all requests in chunked writes concurrently with reading responses.
            # Turns 224 sequential Modal gRPC drain() round-trips (~33s) into 1-2 pipelined writes (<1s).
            reqs = [
                (
                    {"call": c["call"], "args": c.get("args", [])}
                    if mode == "python-call"
                    else {"argv": c["argv"], "stdin": c.get("stdin", "")}
                )
                for c in cases
            ]
            payload = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in reqs).encode("utf-8")
            stop_write = threading.Event()

            def _writer() -> None:
                try:
                    with contextlib.suppress(Exception):
                        for off in range(0, len(payload), PIPELINE_CHUNK_BYTES):
                            if stop_write.is_set():
                                break
                            stdin.write(payload[off : off + PIPELINE_CHUNK_BYTES])
                        if not stop_write.is_set():
                            stdin.flush()
                finally:
                    with contextlib.suppress(Exception):
                        stdin.close()

            wt = threading.Thread(target=_writer, daemon=True)
            wt.start()
            passed = 0
            try:
                for c in cases:
                    raw = stdout.readline(max_b + 1)
                    if not raw or not raw.endswith(b"\n") or len(raw) > max_b:
                        stop_write.set()
                        return None
                    ans = json.loads(raw.decode("utf-8"))
                    if not isinstance(ans, dict) or "error" in ans:
                        stop_write.set()
                        return passed, False
                    ok = (
                        ("answer" in ans and eq_fn(ans["answer"], c["want"]))
                        if mode == "python-call"
                        else (ans.get("code") == c.get("want_code", 0) and ans.get("stdout") == c.get("want_stdout", ""))
                    )
                    if ok:
                        passed += 1
                    elif metric != "fraction":
                        stop_write.set()
                        return passed, False
                wt.join(timeout=5.0)
                return None if stdout.read(1) else (passed, passed == len(cases))
            finally:
                stop_write.set()
                wt.join(timeout=2.0)

        base_timeout = float(target_cfg.get("seconds", 30))
        timeout = base_timeout + (30.0 if sandbox.kind == "modal" else 0.0)
        return sandbox.run(spec, io_handler, timeout=timeout, max_bytes=max_b)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def grade_tree(
    sandbox: Any,
    store_path: Path,
    tree: str,
    runner_path: Path,
    target_cfg: dict[str, Any],
    cases: list[dict[str, Any]] | Path,
    size_bytes: int,
    max_b: int,
    tests_host: Path,
    seed_tree: str,
    eq_fn: Callable[[Any, Any], bool] = json_eq,
) -> dict[str, Any]:
    """Grade a candidate tree with seed-canary retry on sandbox startup errors."""
    mode = target_cfg.get("runner", "python-call")
    if isinstance(cases, Path):
        if mode != "command" and not cases.exists():
            return {"unscored": f"missing cases file: {cases.name}"}
        cases = (
            [json.loads(ln) for ln in cases.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if cases.exists()
            else []
        )
    if mode != "command" and not cases:
        return {"unscored": "no test cases"}

    def _once(tr: str, cs: list[dict[str, Any]]) -> dict[str, Any]:
        code, res = run_sandbox_cases(sandbox, store_path, tr, runner_path, target_cfg, cs, max_b, tests_host, eq_fn)
        if code != 0 or res is None:
            return {"ok": False, "score": None, "why": "candidate failed or timed out"}
        passed, all_ok = res[0], res[1]
        metric = target_cfg.get("metric", "pass")
        if metric == "bytes":
            return {"ok": all_ok, "score": float(size_bytes) if all_ok else None, "why": None if all_ok else "case failed"}
        if metric == "fraction":
            return {"ok": passed > 0, "score": round(passed / max(1, len(cs)), 6), "why": None}
        return {"ok": all_ok, "score": 1.0 if all_ok else 0.0, "why": None if all_ok else "case failed"}

    try:
        return _once(tree, cases)
    except SandboxError:
        pass
    try:
        return _once(tree, cases)
    except SandboxError:
        try:
            _once(seed_tree, cases[:1])
            return {"ok": False, "score": None, "why": "candidate sandbox start failed"}
        except SandboxError:
            return {"unscored": "sandbox_failed"}


def verify_tree_cmd(
    sandbox: Any,
    store_path: Path,
    tree_sha: str,
    cmd: list[str],
    timeout: float = 60.0,
) -> tuple[bool, str]:
    """Run an off-lock `git_repo` verification command against an extracted tree inside `sandbox`."""
    folder = extract_tree(store_path, tree_sha)
    try:
        spec = {"cwd": str(folder), "net": "none", "cmd": list(cmd), "env": {"SWARMORY_BLOCK_NETWORK": "1"}, "merge_stderr": True}

        def _capture(stdin: Any, stdout: Any) -> str:
            with contextlib.suppress(Exception):
                stdin.close()
            raw = stdout.read(16384)
            return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)

        code, out = sandbox.run(spec, _capture, timeout=timeout, max_bytes=16384)
        return code == 0, (out or "")[-1000:]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class LocalSandbox:
    """Local subprocess sandbox for development & offline testing (unprivileged UID 65534 when root)."""

    kind = "local"
    sealed = False

    def __init__(self) -> None:
        self._procs: dict[str, tuple[subprocess.Popen[Any], dict[str, str]]] = {}
        self._lock = threading.Lock()

    async def start(self, spec: dict[str, Any]) -> str:
        validate_net(spec.get("net", "none"))
        env = dict(spec.get("env") or {})
        check_seat_env(env)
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
                spec["cmd"], cwd=str(spec.get("cwd") or "."), env=env,
                stdout=stdout_t, stderr=stderr_t, stdin=subprocess.DEVNULL, start_new_session=True,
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
        return item[0].poll() if item is not None else None

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        want = {str(k): str(v) for k, v in (tags or {}).items()}
        with self._lock:
            items = list(self._procs.items())
        return [
            {"id": sid, "pid": proc.pid, "tags": dict(stags)}
            for sid, (proc, stags) in items
            if proc.poll() is None and all(stags.get(k) == v for k, v in want.items())
        ]

    async def stop(self, sandbox_id: str) -> None:
        with self._lock:
            item = self._procs.pop(sandbox_id, None)
        if item is None:
            return
        proc, _ = item
        with contextlib.suppress(ProcessLookupError):
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.to_thread(proc.wait)

    def run(
        self,
        spec: dict[str, Any],
        io_handler: Callable[[Any, Any], Any],
        timeout: float,
        max_bytes: int = 65536,
    ) -> tuple[int | None, Any]:
        if validate_net(spec.get("net", "none")) != "none":
            raise ValueError("candidate run requires net='none'")
        extra_env = dict(spec.get("env") or {})
        check_seat_env(extra_env)
        tmp = Path(tempfile.mkdtemp(prefix="sw-cand-tmp-"))
        os.chmod(tmp, 0o777)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp), "TMPDIR": str(tmp),
            "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "*",
            "HTTP_PROXY": "http://127.0.0.1:0", "HTTPS_PROXY": "http://127.0.0.1:0",
            **extra_env,
        }
        kw: dict[str, Any] = {
            "cwd": str(spec["cwd"]), "env": env, "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT if spec.get("merge_stderr") else subprocess.DEVNULL,
            "start_new_session": True,
        }
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            kw["user"] = 65534
            kw["group"] = 65534
        try:
            proc = subprocess.Popen(spec["cmd"], **kw)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise SandboxError(str(exc)) from exc

        timed_out = threading.Event()

        def _kill_all() -> None:
            timed_out.set()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)

        timer = threading.Timer(timeout, _kill_all)
        timer.start()
        try:
            result = io_handler(proc.stdin, proc.stdout)
            with contextlib.suppress(OSError):
                if proc.stdin is not None:
                    proc.stdin.close()
            code = proc.wait(timeout=max(1.0, timeout))
            return (None if timed_out.is_set() else code), result
        except Exception as exc:
            logger.warning("LocalSandbox.run failed: %s", exc)
            _kill_all()
            return None, None
        finally:
            timer.cancel()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
            shutil.rmtree(tmp, ignore_errors=True)

    async def run_candidate(
        self,
        spec: dict[str, Any],
        io_handler: Callable[[Any, Any], Any],
        timeout: float,
        max_bytes: int = 65536,
    ) -> tuple[int | None, Any]:
        return await asyncio.to_thread(self.run, spec, io_handler, timeout, max_bytes)

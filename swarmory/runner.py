"""Outside-core in-sandbox candidate runner (hashed into config_hash).

Duplicates FD 1 to a private non-inheritable handle and redirects FD 1 -> FD 2 BEFORE importing or running any
candidate code, so candidate stdout/print() never corrupts the 1-line-per-case JSON answer stream."""
import importlib
import json
import os
import subprocess
import sys


def _setup_channel():
    fd = os.dup(1)
    os.set_inheritable(fd, False)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(fd, "w", encoding="utf-8", buffering=1)


def _send(out, obj: dict, max_bytes: int):
    line = json.dumps(obj, separators=(",", ":"))
    if len(line.encode("utf-8")) > max_bytes:
        line = json.dumps({"error": "answer_too_large"}, separators=(",", ":"))
    out.write(line + "\n")
    out.flush()


def _run_python_call(out, max_bytes: int):
    sys.path.insert(0, os.getcwd())
    mods = {}
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req = json.loads(raw)
        mod_name, _, fn_name = req["call"].partition(":")
        args = req.get("args", [])
        try:
            if mod_name not in mods:
                mods[mod_name] = importlib.import_module(mod_name)
            res = getattr(mods[mod_name], fn_name)(*args)
            _send(out, {"answer": res}, max_bytes)
        except Exception as e:
            _send(out, {"error": f"{type(e).__name__}: {e}"}, max_bytes)


def _run_stdio(out, max_bytes: int):
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
                 "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    cap = max(256, max_bytes // 3)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req = json.loads(raw)
        try:
            p = subprocess.run(req["argv"], input=req.get("stdin", ""), capture_output=True, text=True,
                               timeout=float(req.get("timeout", 15)), env=clean_env, close_fds=True)
            _send(out, {"code": p.returncode, "stdout": p.stdout[:cap], "stderr": p.stderr[:cap]}, max_bytes)
        except subprocess.TimeoutExpired:
            _send(out, {"error": "timeout"}, max_bytes)
        except Exception as e:
            _send(out, {"error": f"{type(e).__name__}: {e}"}, max_bytes)


def _run_command(out, max_bytes: int):
    raw = sys.stdin.readline().strip()
    req = json.loads(raw or "{}")
    tests_dir = req.get("tests_dir", "/judge/tests")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
           "PYTEST_ADDOPTS": f"--rootdir={tests_dir} --confcutdir={tests_dir} -o addopts='' -p no:cacheprovider"}
    p = subprocess.run(req["cmd"], capture_output=True, text=True, env=env, close_fds=True)
    cases = {}
    for line in p.stdout.splitlines():
        if line.startswith("CASE "):
            parts = line.split(" ", 2)
            if len(parts) >= 3:
                cases[parts[1]] = parts[2] == "PASS"
    _send(out, {"code": p.returncode, "cases": cases}, max_bytes)


def main():
    mode = sys.argv[1]
    max_bytes = int(sys.argv[2]) if len(sys.argv) > 2 else 65536
    out = _setup_channel()
    if mode == "python-call":
        _run_python_call(out, max_bytes)
    elif mode == "stdio":
        _run_stdio(out, max_bytes)
    elif mode == "command":
        _run_command(out, max_bytes)
    else:
        _send(out, {"error": f"unknown mode {mode}"}, max_bytes)
        sys.exit(2)


if __name__ == "__main__":
    main()

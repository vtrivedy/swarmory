"""Local execution backends: unsealed ProcessBox (dev only) and sealed OCI ContainerBox (docker/podman/container)."""
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


class BoxStartError(RuntimeError):
    pass


def validate_net(net):
    if net == "none":
        return "none"
    if isinstance(net, list) and net and all(
            isinstance(h, str) and h and "*" not in h and "/" not in h and " " not in h for h in net):
        return list(net)
    raise ValueError(f"fail-closed net policy rejected: {net!r}")


def detect_oci_cli() -> str | None:
    for cli in ("docker", "podman", "container"):
        if shutil.which(cli):
            p = subprocess.run([cli, "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if p.returncode == 0:
                return cli
    return None


def extract_tree(store_path: Path, tree: str) -> Path:
    folder = Path(tempfile.mkdtemp(prefix="check-"))
    os.chmod(folder, 0o755)
    ar = subprocess.Popen(["git", "--git-dir", str(store_path), "archive", tree], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(folder)], stdin=ar.stdout, check=True)
    if ar.wait() != 0:
        shutil.rmtree(folder, ignore_errors=True)
        raise RuntimeError("git archive failed")
    for root, dirs, files in os.walk(folder):
        for d in dirs:
            os.chmod(os.path.join(root, d), 0o755)
        for f in files:
            fp = os.path.join(root, f)
            os.chmod(fp, 0o755 if os.stat(fp).st_mode & 0o111 else 0o644)
    return folder


def build_runner_spec(box_kind: str, cwd: Path, runner_path: Path, mode: str,
                      max_bytes: int, tests_host: Path = None) -> tuple[dict, str, str]:
    remote = box_kind in ("container", "modal")
    ro_mounts = [(str(runner_path), "/judge/runner.py")]
    tests_dir = "/judge/tests" if remote else str(tests_host or "")
    if mode == "command" and tests_host and tests_host.exists():
        ro_mounts.append((str(tests_host), "/judge/tests"))
    py = "python3" if remote else sys.executable
    runner = "/judge/runner.py" if remote else str(runner_path)
    spec = {"cwd": str(cwd), "net": "none", "ro_mounts": ro_mounts,
            "cmd": [py, "-I", runner, mode, str(max_bytes)]}
    return spec, py, tests_dir


def make_box(box_kind: str):
    if box_kind == "container":
        return ContainerBox()
    if box_kind == "modal":
        from swarmory.backends.modal import ModalBox
        return ModalBox()
    return ProcessBox()


def run_box_cases(box, store_path: Path, tree: str, runner_path: Path, t: dict,
                  cases: list[dict], max_b: int, tests_host: Path, eq_fn) -> tuple:
    mode, metric = t.get("runner", "python-call"), t.get("metric", "pass")
    folder = extract_tree(store_path, tree)
    try:
        spec, py, tests_dir = build_runner_spec(box.kind, folder, runner_path, mode, max_b, tests_host)

        def io_handler(stdin, stdout):
            if mode == "command":
                cmd = [s.format(tests_dir=tests_dir, python=py)
                       for s in (t.get("cmd") or [py, "-I", f"{tests_dir}/run_tests.py"])]
                stdin.write((json.dumps({"cmd": cmd, "tests_dir": tests_dir}) + "\n").encode())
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
            passed = 0
            for c in cases:
                req = ({"call": c["call"], "args": c.get("args", [])} if mode == "python-call"
                       else {"argv": c["argv"], "stdin": c.get("stdin", "")})
                stdin.write((json.dumps(req, separators=(",", ":")) + "\n").encode())
                stdin.flush()
                raw = stdout.readline(max_b + 1)
                if not raw or not raw.endswith(b"\n") or len(raw) > max_b:
                    return None
                ans = json.loads(raw.decode("utf-8"))
                if not isinstance(ans, dict) or "error" in ans:
                    return passed, False
                ok = (("answer" in ans and eq_fn(ans["answer"], c["want"])) if mode == "python-call"
                      else (ans.get("code") == c.get("want_code", 0) and ans.get("stdout") == c.get("want_stdout", "")))
                if ok:
                    passed += 1
                elif metric != "fraction":
                    return passed, False
            stdin.close()
            return None if stdout.read(1) else (passed, passed == len(cases))

        return box.run(spec, io_handler, timeout=float(t.get("seconds", 30)), max_bytes=max_b)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def json_eq(a, b) -> bool:
    if type(a) is not type(b):
        return (isinstance(a, (int, float)) and isinstance(b, (int, float))
                and type(a) is not bool and type(b) is not bool and a == b)
    if isinstance(a, list):
        return len(a) == len(b) and all(json_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(json_eq(a[k], b[k]) for k in a)
    return a == b


def grade_tree(box, store_path: Path, tree: str, runner_path: Path, t: dict, cases: list[dict] | Path,
               size_bytes: int, max_b: int, tests_host: Path, seed_tree: str, eq_fn=json_eq) -> dict:
    if isinstance(cases, Path):
        cases = [json.loads(ln) for ln in cases.read_text().splitlines() if ln.strip()] if cases.exists() else []
    def _once(tr: str, cs: list[dict]) -> dict:
        code, res = run_box_cases(box, store_path, tr, runner_path, t, cs, max_b, tests_host, eq_fn)
        if code != 0 or res is None:
            return {"ok": False, "score": None, "why": "candidate failed or timed out"}
        passed, all_ok, metric = res[0], res[1], t.get("metric", "pass")
        if metric == "bytes":
            return {"ok": all_ok, "score": float(size_bytes) if all_ok else None, "why": None if all_ok else "case failed"}
        if metric == "fraction":
            return {"ok": passed > 0, "score": round(passed / max(1, len(cs)), 6), "why": None}
        return {"ok": all_ok, "score": 1.0 if all_ok else 0.0, "why": None if all_ok else "case failed"}

    for attempt in range(2):
        try:
            return _once(tree, cases)
        except BoxStartError:
            if attempt == 1:
                try:
                    _once(seed_tree, cases[:1])
                    return {"ok": False, "score": None, "why": "candidate box start failed"}
                except BoxStartError:
                    return {"unscored": "box_failed"}


class ProcessBox:
    """Unsealed local subprocess backend (dev/smoke only; never eligible for soundness/isolation claims)."""
    kind = "process"
    sealed = False

    def __init__(self):
        self._procs: dict[str, tuple[subprocess.Popen, dict]] = {}

    def start(self, spec: dict) -> str:
        validate_net(spec.get("net", "none"))
        bid = f"proc-{secrets.token_hex(6)}"
        p = subprocess.Popen(spec["cmd"], cwd=spec["cwd"], env=spec.get("env", {}),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        self._procs[bid] = (p, dict(spec.get("tags", {})))
        return bid

    def live(self, tags: dict = None) -> list:
        tags = tags or {}
        out = []
        for bid, (p, t) in list(self._procs.items()):
            if p.poll() is None and all(t.get(k) == v for k, v in tags.items()):
                out.append({"id": bid, "pid": p.pid, "tags": t})
        return out

    def stop(self, box_id: str):
        item = self._procs.pop(box_id, None)
        if item:
            p, _ = item
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()

    def run(self, spec: dict, io_handler, timeout: float, max_bytes: int = 65536):
        if validate_net(spec.get("net", "none")) != "none":
            raise ValueError("candidate run requires net='none'")
        tmp = Path(tempfile.mkdtemp(prefix="sw-tmp-"))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp), "TMPDIR": str(tmp),
               "PYTHONDONTWRITEBYTECODE": "1", **(spec.get("env") or {})}
        try:
            proc = subprocess.Popen(spec["cmd"], cwd=spec["cwd"], env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            raise BoxStartError(str(e)) from e
        timed_out = threading.Event()

        def kill_all():
            timed_out.set()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        timer = threading.Timer(timeout, kill_all)
        timer.start()
        try:
            result = io_handler(proc.stdin, proc.stdout)
            try:
                proc.stdin.close()
            except OSError:
                pass
            code = proc.wait(timeout=max(1.0, timeout))
            return (None if timed_out.is_set() else code), result
        except Exception:
            kill_all()
            return None, None
        finally:
            timer.cancel()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)


class ContainerBox:
    """Sealed local OCI container backend (docker/podman/container) with namespaces, cgroups, and atomic rm -f."""
    kind = "container"
    sealed = True

    def __init__(self, cli: str = None, image: str = "python:3.12-slim"):
        self.cli = cli or detect_oci_cli() or "docker"
        self.image = image

    def build_run_argv(self, spec: dict, cname: str) -> list[str]:
        net = validate_net(spec.get("net", "none"))
        if net != "none":
            raise ValueError("candidate container run requires net='none'")
        argv = [
            self.cli, "run", "-i", "--rm", "--name", cname,
            "--network", "none",
            "--read-only",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={spec.get('tmpfs_size', '64m')}",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(spec.get("pids_limit", 64)),
            "--memory", str(spec.get("memory", "256m")),
            "--cpus", str(spec.get("cpus", "1")),
            "--user", "65534:65534",
            "-w", "/work",
            "-v", f"{spec['cwd']}:/work:ro",
        ]
        for host_p, cont_p in spec.get("ro_mounts", ()):
            argv += ["-v", f"{host_p}:{cont_p}:ro"]
        for k, v in {"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1",
                     **(spec.get("env") or {})}.items():
            argv += ["-e", f"{k}={v}"]
        argv += [spec.get("image", self.image), *spec["cmd"]]
        return argv

    def start(self, spec: dict) -> str:
        validate_net(spec.get("net", "none"))
        cname = f"sw-seat-{secrets.token_hex(6)}"
        argv = [self.cli, "run", "-d", "--name", cname, "--read-only",
                "--tmpfs", f"/tmp:rw,noexec,nosuid,size={spec.get('tmpfs_size', '128m')}",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", str(spec.get("pids_limit", 128)),
                "--memory", str(spec.get("memory", "1g")), "--cpus", str(spec.get("cpus", "2")),
                "--user", str(spec.get("user", "65534:65534"))]
        for k, v in (spec.get("tags") or {}).items():
            argv += ["--label", f"swarmory.{k}={v}"]
        if spec.get("network"):
            argv += ["--network", spec["network"]]
        elif spec.get("net") == "none":
            argv += ["--network", "none"]
        for host_p, cont_p in spec.get("ro_mounts", ()):
            argv += ["-v", f"{host_p}:{cont_p}:ro"]
        for host_p, cont_p in spec.get("rw_mounts", ()):
            argv += ["-v", f"{host_p}:{cont_p}:rw"]
        if spec.get("workdir"):
            argv += ["-w", spec["workdir"]]
        for k, v in (spec.get("env") or {}).items():
            argv += ["-e", f"{k}={v}"]
        argv += [spec.get("image", self.image), *spec["cmd"]]
        p = subprocess.run(argv, capture_output=True, text=True)
        if p.returncode != 0:
            raise BoxStartError(p.stderr.strip())
        return cname

    def start_seat_bridge(self, run_id: str, public_upstream: str, gateway_upstream: str,
                          sock_mounts: list[tuple[str, str]] = (), port: int = 8080,
                          sock_gid: int | None = None) -> dict:
        """Creates an --internal Docker network and starts a zero-secret front.py bridge container on it."""
        net_name = f"sw-net-{run_id}-{secrets.token_hex(3)}"
        front_name = f"sw-front-{run_id}-{secrets.token_hex(3)}"
        p = subprocess.run([self.cli, "network", "create", "--internal", net_name], capture_output=True, text=True)
        if p.returncode != 0:
            raise BoxStartError(f"docker network create --internal failed: {p.stderr.strip()}")
        pkg_dir = str(Path(__file__).resolve().parents[1])  # swarmory/ package ONLY (never repo root or .git/.env!)
        uses_host_tcp = "host.docker.internal" in public_upstream or "host.docker.internal" in gateway_upstream
        argv = [
            self.cli, "run", "-d", "--name", front_name, "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "256m", "--cpus", "1",
            "--user", "65534:65534",
            "-v", f"{pkg_dir}:/opt/swarmory/swarmory:ro",
            "-e", "PYTHONPATH=/opt/swarmory",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
        ]
        if not uses_host_tcp and sock_mounts:
            gid = os.getgid() if sock_gid is None else sock_gid
            argv += ["--group-add", str(gid)]
        for host_p, cont_p in sock_mounts:
            argv += ["-v", f"{host_p}:{cont_p}:rw"]
        if uses_host_tcp:
            argv += ["--add-host", "host.docker.internal:host-gateway"]
        else:
            argv += ["--network", net_name]
        argv += [
            self.image, "python3", "-m", "swarmory.front",
            "--host", "0.0.0.0", "--port", str(port),
            "--gateway", gateway_upstream,
            "--route", f"{run_id}={public_upstream}",
        ]
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            subprocess.run([self.cli, "network", "rm", net_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            raise BoxStartError(f"front bridge start failed: {r.stderr.strip()}")
        if uses_host_tcp:
            c = subprocess.run([self.cli, "network", "connect", net_name, front_name], capture_output=True, text=True)
            if c.returncode != 0:
                subprocess.run([self.cli, "rm", "-f", front_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run([self.cli, "network", "rm", net_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raise BoxStartError(f"front network connect failed: {c.stderr.strip()}")
        return {"network": net_name, "front": front_name, "url": f"http://{front_name}:{port}/r/{run_id}"}

    def stop_seat_bridge(self, bridge: dict):
        if bridge.get("front"):
            subprocess.run([self.cli, "rm", "-f", bridge["front"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if bridge.get("network"):
            subprocess.run([self.cli, "network", "rm", bridge["network"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def live(self, tags: dict = None) -> list:
        argv = [self.cli, "ps", "--format", "{{.Names}}"]
        for k, v in (tags or {}).items():
            argv += ["--filter", f"label=swarmory.{k}={v}"]
        p = subprocess.run(argv, capture_output=True, text=True)
        return [{"id": n} for n in p.stdout.splitlines() if n.strip()] if p.returncode == 0 else []

    def stop(self, box_id: str):
        subprocess.run([self.cli, "rm", "-f", box_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def run(self, spec: dict, io_handler, timeout: float, max_bytes: int = 65536):
        cname = f"sw-cand-{secrets.token_hex(8)}"
        argv = self.build_run_argv(spec, cname)
        err_f = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_f)
        except OSError as e:
            err_f.close()
            raise BoxStartError(str(e)) from e
        timed_out = threading.Event()

        def kill_container():
            timed_out.set()
            subprocess.run([self.cli, "rm", "-f", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout, kill_container)
        timer.start()
        try:
            result = io_handler(proc.stdin, proc.stdout)
            try:
                proc.stdin.close()
            except OSError:
                pass
            code = proc.wait(timeout=max(2.0, timeout))
            if code in (125, 126, 127) and not timed_out.is_set() and result is None:
                err_f.seek(0)
                raise BoxStartError(err_f.read(200).decode(errors="replace"))
            return (None if timed_out.is_set() else code), result
        except BoxStartError:
            raise
        except Exception:
            kill_container()
            return None, None
        finally:
            timer.cancel()
            subprocess.run([self.cli, "rm", "-f", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            err_f.close()

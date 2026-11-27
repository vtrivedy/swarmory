"""Local execution backends: unsealed ProcessBox (dev only) and sealed OCI ContainerBox (docker/podman/container)."""
import os
import secrets
import shutil
import signal
import subprocess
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
        argv = [self.cli, "run", "-d", "--name", cname, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", str(spec.get("pids_limit", 128)),
                "--memory", str(spec.get("memory", "1g")), "--cpus", str(spec.get("cpus", "2"))]
        for k, v in (spec.get("tags") or {}).items():
            argv += ["--label", f"swarmory.{k}={v}"]
        if spec.get("network"):
            argv += ["--network", spec["network"]]
        elif spec.get("net") == "none":
            argv += ["--network", "none"]
        argv += [spec.get("image", self.image), *spec["cmd"]]
        p = subprocess.run(argv, capture_output=True, text=True)
        if p.returncode != 0:
            raise BoxStartError(p.stderr.strip())
        return cname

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

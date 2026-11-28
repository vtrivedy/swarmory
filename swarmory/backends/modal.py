"""Modal cloud backend: 4-verb ModalBox, 3-UID server secret-splitter, bounded Volume sync, and export."""
import argparse
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from swarmory.backends import BoxStartError, validate_net
from swarmory.launcher import check_seat_env

SERVER_APP = "swarmory"
WORKERS_APP = "swarmory-workers"
VOLUME_NAME = "swarmory-data"
SERVER_SECRET = "swarmory-server"
DATA_DIR = "/data"
SEAT_MOUNT = "/swarmory"
CODE_DIR = "/opt/swarmory"
CACHE_DIR = "/tmp/cache"
LONGEST = 24 * 3600 - 60
AGENT_SIZE = {"cpu": (0.25, 2.0), "memory": (1024, 4096)}
CANDIDATE_SIZE = {"cpu": (0.25, 1.0), "memory": (256, 512)}
SERVER_SIZE = {"cpu": (1.0, 2.0), "memory": (1024, 2048)}
SEAT_CACHES = {
    "XDG_CACHE_HOME": CACHE_DIR, "PIP_CACHE_DIR": f"{CACHE_DIR}/pip", "UV_CACHE_DIR": f"{CACHE_DIR}/uv",
    "UV_TOOL_DIR": f"{CACHE_DIR}/uv-tools", "UV_TOOL_BIN_DIR": f"{CACHE_DIR}/bin",
    "UV_PYTHON_INSTALL_DIR": f"{CACHE_DIR}/uv-python", "npm_config_cache": f"{CACHE_DIR}/npm",
}
FRONT_SAFE_ENV = frozenset({"PATH", "LANG", "LC_ALL", "TZ", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"})
GATEWAY_EXACT = frozenset({
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_AUTH_JSON",
})
KERNEL_EXACT = frozenset({
    "SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_OPERATOR_TOKEN",
    "MODAL_ENVIRONMENT", "SWARMORY_AGENT_IMAGE", "SWARMORY_CANDIDATE_IMAGE",
})


def _modal(mod=None):
    if mod is not None:
        return mod
    import modal
    return modal


def _is_gateway_secret(key: str) -> bool:
    ku = key.upper()
    return (ku in GATEWAY_EXACT or ku.endswith(("_API_KEY", "_OAUTH_TOKEN"))
            or ku.startswith("SWARMORY_PROXY_"))


def _is_kernel_secret(key: str) -> bool:
    ku = key.upper()
    return ku in KERNEL_EXACT or ku.startswith(("MODAL_TOKEN_", "MODAL_SECRET_"))


def split_secrets(env: dict, runtime_dir: Path, *, scrub_parent: bool = False,
                  kernel_uid: int | None = None, gw_gid: int | None = None) -> dict[str, dict[str, str]]:
    """PID-1 3-UID secret split: front=empty, gateway=provider keys+GwAuth, kernel=master/Modal+GwAuth."""
    rdir = Path(runtime_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    os.chmod(rdir, 0o755)
    gw_auth_path = rdir / "gw_auth"
    if not gw_auth_path.exists():
        with os.fdopen(os.open(gw_auth_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640), "w") as f:
            f.write(secrets.token_hex(32))
    os.chmod(gw_auth_path, 0o640)
    if kernel_uid is not None or gw_gid is not None:
        os.chown(gw_auth_path, -1 if kernel_uid is None else kernel_uid, -1 if gw_gid is None else gw_gid)

    base = {k: v for k, v in env.items() if k in FRONT_SAFE_ENV}
    front_env = dict(base)
    gw_env = {**base, "SWARMORY_GW_AUTH_FILE": str(gw_auth_path)}
    kern_env = {**base, "SWARMORY_GW_AUTH_FILE": str(gw_auth_path)}
    for k, v in list(env.items()):
        if _is_gateway_secret(k):
            gw_env[k] = v
        elif _is_kernel_secret(k):
            kern_env[k] = v
    if scrub_parent:
        for k in list(env):
            if k not in FRONT_SAFE_ENV:
                env.pop(k, None)
    return {"front": front_env, "gateway": gw_env, "kernel": kern_env, "gw_auth_file": str(gw_auth_path)}


PACKAGE_DIR = Path(__file__).resolve().parents[1]
AGENT_APT = ("git", "ca-certificates", "curl", "build-essential", "procps", "jq", "ripgrep", "less")
AGENT_RUN = (
    "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
    "apt-get install -y nodejs",
    "npm install -g @anthropic-ai/claude-code@2.1.312",
    "npm install -g @openai/codex@0.166.0",
    "npm install -g @mariozechner/pi-coding-agent@0.73.1",
    "curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin",
)
SERVER_USERS = ("swfront", "swgateway", "swkernel")


def _baked(image, package_dir: Path = None):
    pkg = Path(package_dir) if package_dir else PACKAGE_DIR
    image = image.add_local_dir(str(pkg), f"{CODE_DIR}/swarmory", copy=True, ignore=["**/__pycache__"])
    kits = pkg.parent / "kits"
    if kits.is_dir():
        image = image.add_local_dir(str(kits), f"{CODE_DIR}/kits", copy=True)
    return image.run_commands(
        f"printf '#!/bin/sh\\nPYTHONPATH={CODE_DIR} exec python3 -m swarmory.cli \"$@\"\\n' "
        "> /usr/local/bin/swarmory && chmod 755 /usr/local/bin/swarmory"
    ).env({"PYTHONPATH": CODE_DIR})


def agent_image(package_dir: Path = None, modal_mod=None):
    """Modal agent image: Python 3.12, git, Node 22, claude-code, codex, pi, agy, and baked swarmory CLI."""
    m = _modal(modal_mod)
    base = m.Image.debian_slim(python_version="3.12").apt_install(*AGENT_APT).run_commands(*AGENT_RUN)
    return _baked(base, package_dir)


def server_image(package_dir: Path = None, modal_mod=None):
    """Modal 3-UID server image: Python 3.12, git, procps, modal==1.6.3, 3 unprivileged users, baked swarmory."""
    m = _modal(modal_mod)
    user_cmds = (
        " && ".join(f"(id -u {u} >/dev/null 2>&1 || useradd -r -M -s /usr/sbin/nologin {u})" for u in SERVER_USERS)
        + " && usermod -aG swfront,swgateway swkernel"
    )
    base = (
        m.Image.debian_slim(python_version="3.12")
        .apt_install("git", "ca-certificates", "procps")
        .pip_install("modal==1.6.3")
        .run_commands(user_cmds)
    )
    return _baked(base, package_dir)


def resolve_server_uids() -> dict[str, tuple[int, int]] | None:
    if os.geteuid() != 0:
        return None
    try:
        import pwd
        return {
            "front": (pwd.getpwnam("swfront").pw_uid, pwd.getpwnam("swfront").pw_gid),
            "gateway": (pwd.getpwnam("swgateway").pw_uid, pwd.getpwnam("swgateway").pw_gid),
            "kernel": (pwd.getpwnam("swkernel").pw_uid, pwd.getpwnam("swkernel").pw_gid),
        }
    except (ImportError, KeyError):
        return None


def modal_server_entrypoint(runtime_dir: Path, data_dir: Path = Path(DATA_DIR), port: int = 8080,
                            uids: dict[str, tuple[int, int]] | None = None, spawn=None,
                            env: dict | None = None, subscription: bool = False) -> dict:
    """Splits modal.Secret env for 3 UIDs, scrubs parent env, and spawns gateway + front (+ runs dir)."""
    target_env = os.environ if env is None else env
    uids = resolve_server_uids() if uids is None else uids
    kernel_uid = uids["kernel"][0] if (uids and "kernel" in uids) else None
    gw_gid = uids["gateway"][1] if (uids and "gateway" in uids) else None
    front_gid = uids["front"][1] if (uids and "front" in uids) else None
    split = split_secrets(target_env, runtime_dir, scrub_parent=True, kernel_uid=kernel_uid, gw_gid=gw_gid)
    if (Path(CODE_DIR) / "swarmory").is_dir():
        for role in ("front", "gateway", "kernel"):
            cur = split[role].get("PYTHONPATH", "")
            parts = [p for p in cur.split(os.pathsep) if p]
            if CODE_DIR not in parts:
                split[role]["PYTHONPATH"] = os.pathsep.join([CODE_DIR, *parts])
    runs_dir = Path(runtime_dir) / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("runs", "seats", "state"):
        d = Path(data_dir) / sub
        d.mkdir(parents=True, exist_ok=True)
        if uids and os.geteuid() == 0 and "kernel" in uids:
            os.chown(d, uids["kernel"][0], uids["kernel"][1])
    gw_dir = Path(runtime_dir) / "gw"
    gw_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(gw_dir, 0o750 if (uids and os.geteuid() == 0) else 0o755)
    if uids and os.geteuid() == 0 and "gateway" in uids and front_gid is not None:
        os.chown(gw_dir, uids["gateway"][0], front_gid)
        os.chown(runs_dir, uids["kernel"][0], front_gid)
        os.chmod(runs_dir, 0o755)
    gw_sock = gw_dir / "gateway.sock"
    popen = spawn or subprocess.Popen

    def _ug(role: str) -> dict:
        if not uids or role not in uids or os.geteuid() != 0:
            return {}
        return {"user": uids[role][0], "group": uids[role][1]}

    gw_cmd = [
        sys.executable, "-m", "swarmory.gateway", "--socket", str(gw_sock),
        "--runs-dir", str(runs_dir), "--gw-auth-file", split["gw_auth_file"],
        *(["--subscription"] if subscription else []),
    ]
    front_cmd = [sys.executable, "-m", "swarmory.front", "--host", "0.0.0.0", "--port", str(port),
                 "--gateway", f"unix:{gw_sock}", "--runs-dir", str(runs_dir)]
    procs = {
        "gateway": popen(gw_cmd, env=split["gateway"], **_ug("gateway")),
        "front": popen(front_cmd, env=split["front"], **_ug("front")),
    }
    return {"procs": procs, "envs": split, "gateway_sock": str(gw_sock), "runs_dir": str(runs_dir)}


class VolumeSyncer:
    """Bounded Modal Volume commit helper: periodic 5-10s cadence + forced commit before Sandbox.create & sys.end."""

    def __init__(self, data_dir: str | Path = DATA_DIR, interval_s: float = 5.0, sync_fn=None):
        self.data_dir = Path(data_dir)
        self.interval_s = max(1.0, min(float(interval_s), 10.0))
        self._sync_fn = sync_fn or (lambda: subprocess.run(["sync", str(self.data_dir)], check=True))
        self._lock = threading.Lock()
        self._last = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sync_now(self, *, force: bool = False) -> bool:
        with self._lock:
            now = time.monotonic()
            if not force and (now - self._last) < self.interval_s:
                return False
            self._sync_fn()
            self._last = time.monotonic()
            return True

    def before_sandbox(self) -> bool:
        return self.sync_now(force=True)

    def before_end(self) -> bool:
        return self.sync_now(force=True)

    def start_periodic(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def _loop():
            while not self._stop.wait(self.interval_s):
                try:
                    self.sync_now(force=False)
                except Exception:
                    pass

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def stop_periodic(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class _ModalStdin:
    def __init__(self, writer):
        self._w, self._closed = writer, False

    def write(self, data: bytes):
        self._w.write(data)

    def flush(self):
        self._w.drain()

    def close(self):
        if not self._closed:
            self._closed = True
            self._w.write_eof()
            self._w.drain()


class _ModalStdout:
    def __init__(self, reader):
        self._it = iter(reader)
        self._buf = bytearray()

    def _pull(self) -> bool:
        try:
            chunk = next(self._it)
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            self._buf.extend(chunk)
            return True
        except StopIteration:
            return False

    def readline(self, limit: int = -1) -> bytes:
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1 and (limit < 0 or nl + 1 <= limit):
                out = bytes(self._buf[:nl + 1])
                del self._buf[:nl + 1]
                return out
            if limit >= 0 and len(self._buf) >= limit:
                out = bytes(self._buf[:limit])
                del self._buf[:limit]
                return out
            if not self._pull():
                out = bytes(self._buf)
                self._buf.clear()
                return out

    def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        while n < 0 or len(self._buf) < n:
            if not self._pull():
                break
        if n < 0 or len(self._buf) <= n:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def _ro_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mode = (ti.mode & ~0o222) | (0o555 if ti.isdir() else 0o444)
    return ti


def _pack_candidate_tar(cwd: str | Path, ro_mounts: list[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        root = Path(cwd)
        for p in sorted(root.rglob("*")):
            tf.add(p, arcname="work/" + str(p.relative_to(root)), recursive=False, filter=_ro_tarinfo)
        for host_p, cont_p in ro_mounts:
            hp = Path(host_p)
            arc = cont_p.lstrip("/")
            if hp.is_dir():
                for p in sorted(hp.rglob("*")):
                    tf.add(p, arcname=arc + "/" + str(p.relative_to(hp)), recursive=False, filter=_ro_tarinfo)
            elif hp.is_file():
                tf.add(hp, arcname=arc, recursive=False, filter=_ro_tarinfo)
    return buf.getvalue()


class ModalBox:
    """Sealed cloud Modal Sandbox backend implementing the 4-verb Box protocol (start, live, stop, run)."""
    kind = "modal"
    sealed = True

    def __init__(self, app_name: str = WORKERS_APP, volume_name: str = VOLUME_NAME,
                 image=None, candidate_image=None, data_dir: str | Path = DATA_DIR,
                 syncer: VolumeSyncer | None = None, modal_mod=None):
        self.app_name = app_name
        self.volume_name = volume_name
        self._image = image
        self._candidate_image = candidate_image
        self.data_dir = Path(data_dir)
        self.syncer = syncer or VolumeSyncer(data_dir=self.data_dir)
        self._mod = modal_mod
        self._app_obj = None
        self._vol_obj = None
        self._handles: dict[str, object] = {}

    def _app(self):
        if self._app_obj is None:
            self._app_obj = _modal(self._mod).App.lookup(self.app_name, create_if_missing=True)
        return self._app_obj

    def _volume(self):
        if self._vol_obj is None:
            self._vol_obj = _modal(self._mod).Volume.from_name(self.volume_name, create_if_missing=True, version=2)
        return self._vol_obj

    def _resolve_image(self, img, default_env: str = ""):
        m = _modal(self._mod)
        if img is not None:
            return m.Image.from_id(img) if isinstance(img, str) else img
        if default_env and os.environ.get(default_env):
            return m.Image.from_id(os.environ[default_env])
        return m.Image.debian_slim(python_version="3.12")

    def live(self, tags: dict = None) -> list[dict]:
        m = _modal(self._mod)
        str_tags = {str(k): str(v) for k, v in (tags or {}).items()}
        kw = {"tags": str_tags} if str_tags else {}
        out = []
        for sb in m.Sandbox.list(app_id=self._app().app_id, **kw):
            if sb.poll() is None:
                sb_tags = dict(sb.get_tags() or {})
                if all(sb_tags.get(k) == v for k, v in str_tags.items()):
                    self._handles[sb.object_id] = sb
                    out.append({"id": sb.object_id, "tags": sb_tags})
        return out

    def start(self, spec: dict) -> str:
        """Start a sealed seat Sandbox: fail-closed net, Volume sub_path, ZERO Modal Secrets, tag re-adoption."""
        if spec.get("secrets") or spec.get("grants"):
            raise ValueError("seat sandbox forbids Modal Secrets")
        net = validate_net(spec.get("net"))
        env = dict(spec.get("env") or {})
        check_seat_env({k: v for k, v in env.items() if k != "SWARMORY_GW_TOKEN"})

        raw_tags = dict(spec.get("tags") or {})
        tags = {str(k): str(v) for k, v in raw_tags.items()}
        req_gen = int(tags["gen"]) if tags.get("gen", "").isdigit() else 0
        match_tags = {k: tags[k] for k in ("run", "role", "id") if k in tags}
        if match_tags:
            for existing in self.live(match_tags):
                eg = existing["tags"].get("gen", "")
                if not req_gen or (eg.isdigit() and int(eg) >= req_gen):
                    return existing["id"]

        run_id = tags.get("run", "default")
        seat_id = tags.get("id", "seat")
        sub_path = str(spec.get("sub_path") or f"seats/{run_id}/{seat_id}").strip("/")
        parts = Path(sub_path).parts
        if (not sub_path or "\\" in sub_path or len(parts) < 2 or parts[0] != "seats"
                or any(p in ("", ".", "..") for p in parts)):
            raise ValueError(f"invalid volume sub_path: {sub_path!r}")

        self.syncer.before_sandbox()
        m = _modal(self._mod)
        cmd = list(spec.get("cmd") or ("python3", "-m", "swarmory.worker"))
        seat_env = {**SEAT_CACHES, "SWARMORY_DIR": SEAT_MOUNT, "HOME": f"{SEAT_MOUNT}/home", **env}
        kw = {
            "app": self._app(),
            "image": self._resolve_image(spec.get("image", self._image), "SWARMORY_AGENT_IMAGE"),
            "env": seat_env,
            "secrets": [],
            "tags": tags,
            "timeout": min(LONGEST, max(60, int(spec.get("timeout", 3600)))),
            "volumes": {SEAT_MOUNT: self._volume().with_mount_options(sub_path=sub_path)},
            **AGENT_SIZE,
        }
        if net == "none":
            kw["block_network"] = True
        else:
            kw["outbound_domain_allowlist"] = list(net)
        try:
            sb = m.Sandbox.create(*cmd, **kw)
        except Exception as e:
            raise BoxStartError(str(e)) from e
        self._handles[sb.object_id] = sb
        return sb.object_id

    def stop(self, box_id: str, sync_mount: bool = True):
        m = _modal(self._mod)
        sb = self._handles.pop(box_id, None) or m.Sandbox.from_id(box_id)
        if sync_mount:
            try:
                if (sb.get_tags() or {}).get("role") == "seat":
                    sb.exec("sync", SEAT_MOUNT, timeout=30).wait()
            except Exception:
                pass
        sb.terminate(wait=True)

    def run(self, spec: dict, io_handler, timeout: float, max_bytes: int = 65536):
        """One-shot sealed candidate Sandbox: block_network=True, zero Secrets, ephemeral storage, atomic terminate."""
        if spec.get("secrets") or spec.get("grants"):
            raise ValueError("candidate sandbox forbids Modal Secrets")
        if validate_net(spec.get("net", "none")) != "none":
            raise ValueError("candidate run requires net='none'")
        check_seat_env(spec.get("env") or {})
        m = _modal(self._mod)
        eff_timeout = max(float(timeout), 90.0)
        sb_timeout = max(60, int(eff_timeout) + 60)
        try:
            sb = m.Sandbox.create(
                "sleep", str(sb_timeout),
                app=self._app(),
                image=self._resolve_image(spec.get("image", self._candidate_image), "SWARMORY_CANDIDATE_IMAGE"),
                env={"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"},
                secrets=[],
                block_network=True,
                timeout=sb_timeout,
                **CANDIDATE_SIZE,
            )
        except Exception as e:
            raise BoxStartError(str(e)) from e

        timed_out = threading.Event()

        def _kill():
            timed_out.set()
            try:
                sb.terminate(wait=False)
            except Exception:
                pass

        timer = None
        try:
            payload = _pack_candidate_tar(spec["cwd"], list(spec.get("ro_mounts") or ()))
            stage = sb.exec("sh", "-c", "mkdir -p /work /judge && tar -x -C / && chmod -R a-w /work /judge",
                            text=False, timeout=30)
            stage.stdin.write(payload)
            stage.stdin.write_eof()
            stage.stdin.drain()
            if stage.wait() != 0:
                raise BoxStartError("failed to stage candidate tree into modal sandbox")

            timer = threading.Timer(eff_timeout, _kill)
            timer.start()
            run_env = {"TMPDIR": "/tmp", "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", **(spec.get("env") or {})}
            unpriv_cmd = ("setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--no-new-privs", "--", *spec["cmd"])
            proc = sb.exec(*unpriv_cmd, workdir="/work", env=run_env, text=False, timeout=int(eff_timeout))
            stdin, stdout = _ModalStdin(proc.stdin), _ModalStdout(proc.stdout)
            result = io_handler(stdin, stdout)
            try:
                stdin.close()
            except Exception:
                pass
            code = proc.wait()
            return (None if timed_out.is_set() else code), result
        except BoxStartError:
            raise
        except Exception:
            _kill()
            return None, None
        finally:
            if timer is not None:
                timer.cancel()
            try:
                sb.terminate(wait=True)
            except Exception:
                pass


def export_run(run_id: str, out_dir: Path, volume_name: str = VOLUME_NAME, modal_mod=None) -> dict:
    """Pull a Modal Volume run folder (`runs/<run_id>`) to a local directory."""
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")
    vol = _modal(modal_mod).Volume.from_name(volume_name, create_if_missing=False)
    prefix = f"runs/{run_id}"
    entries = list(vol.listdir(prefix, recursive=True))
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    files, total_bytes = 0, 0
    for ent in entries:
        epath = str(getattr(ent, "path", ent)).lstrip("/")
        etype = getattr(ent, "type", None)
        is_file = (etype is None or etype == 1 or getattr(etype, "name", "") == "FILE" or str(etype).endswith("FILE"))
        if not is_file or epath.endswith("/"):
            continue
        if not epath.startswith(prefix + "/"):
            continue
        rel = epath[len(prefix) + 1:]
        rel_p = Path(rel)
        if not rel or rel_p.is_absolute() or ".." in rel_p.parts:
            raise ValueError(f"unsafe volume entry path: {epath!r}")
        dest = (out / rel_p).resolve()
        if out not in dest.parents and dest != out:
            raise ValueError(f"volume entry escapes out_dir: {epath!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = b"".join(vol.read_file(epath))
        dest.write_bytes(data)
        files += 1
        total_bytes += len(data)
    return {"run_id": run_id, "out": str(out), "files": files, "bytes": total_bytes}


class ModalLauncher:
    """Supervises seat Modal Sandboxes via ModalBox: fail-closed allowlist, sub_path, zero Secrets, tag re-adoption."""

    def __init__(self, kernel, modal_box: ModalBox, public_url: str, data_dir: str | Path = DATA_DIR):
        self.k = kernel
        self.box = modal_box
        self.public_url = public_url.rstrip("/")
        self.server_host = urlsplit(self.public_url).hostname or ""
        if not self.server_host:
            raise ValueError(f"invalid public_url for ModalLauncher: {public_url!r}")
        self.data_dir = Path(data_dir)
        self.run_id = self.k.boot.get("run_id") or self.k.folder.name
        self.box_ids: dict[str, str] = {}

    def finished(self, name: str) -> bool:
        ex = self.k.exits.get(name, [])
        return 0 in ex or len(ex) >= 5

    def start(self, seat_box: dict, reset_to: str = None, fresh_session: bool = False):
        name = seat_box["name"]
        sdir = self.data_dir / "seats" / self.run_id / name
        (sdir / "home").mkdir(parents=True, exist_ok=True)
        tok_file = sdir / ".door_token"
        with os.fdopen(os.open(tok_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400), "w") as f:
            f.write(self.k.door_token(name))
        os.chmod(tok_file, 0o400)
        src_guide = self.k.folder / "guides" / f"{name}.md"
        if src_guide.is_file():
            shutil.copyfile(src_guide, sdir / "guide.md")
        raw_args = seat_box.get("args")
        cli_args = raw_args if isinstance(raw_args, list) else []
        model_name = seat_box.get("model") or ""
        mmeta = (self.k.boot.get("model_meta") or {}).get(model_name)
        hspec = {k: seat_box[k] for k in ("run", "resume", "setup") if k in seat_box}
        env = {
            "SWARMORY_URL": f"{self.public_url}/r/{self.run_id}",
            "SWARMORY_GATEWAY_URL": f"{self.public_url}/r/{self.run_id}/model",
            "SWARMORY_TOKEN_FILE": f"{SEAT_MOUNT}/.door_token",
            "SWARMORY_GW_TOKEN": self.k.gw_token(name),
            "SWARMORY_NAME": name,
            "SWARMORY_CELL": seat_box["cell"],
            "SWARMORY_LINE": seat_box["line"],
            "SWARMORY_SEED": str(self.k.boot["seed"]),
            "SWARMORY_TICK_DRIVER": self.k.tick_driver,
            "SWARMORY_HARNESS": seat_box["harness"],
            **({"SWARMORY_HARNESS_SPEC": json.dumps(hspec)} if hspec else {}),
            "SWARMORY_MODEL": model_name,
            **({"SWARMORY_MODEL_META": json.dumps(mmeta)} if mmeta else {}),
            "SWARMORY_DIR": SEAT_MOUNT,
            "SWARMORY_GUIDE": f"{SEAT_MOUNT}/guide.md",
            "SWARMORY_ARGS": json.dumps(cli_args),
            "SWARMORY_HOOKS_MIDTURN": "1" if self.k.design.get("hooks_midturn") else "0",
            "SWARMORY_DEADLINE": str(round(time.time() + float(self.k.boot.get("seconds", 600)), 1)),
            "PYTHONPATH": CODE_DIR,
        }
        if reset_to:
            env["SWARMORY_RESET_TO"] = reset_to
        if fresh_session:
            env["SWARMORY_FRESH_SESSION"] = "1"
        cmd = [
            "bash", "-c",
            f"mkdir -p {SEAT_MOUNT}/home {CACHE_DIR}/bin && "
            f"PATH={CACHE_DIR}/bin:{SEAT_MOUNT}/home/.local/bin:$PATH "
            f"exec python3 -m swarmory.worker >> {SEAT_MOUNT}/out.log 2>&1",
        ]
        gen = str(self.k.sessions.get(name, 1))
        sb_id = self.box.start({
            "net": [self.server_host],
            "cmd": cmd,
            "env": env,
            "sub_path": f"seats/{self.run_id}/{name}",
            "tags": {"run": self.run_id, "role": "seat", "id": name, "gen": gen},
            "timeout": min(LONGEST, int(self.k.boot.get("seconds", 600)) + 300),
        })
        self.box_ids[name] = sb_id
        self.k.append("kernel", "sys.proc", {"box": name, "event": "start", "box_id": sb_id}, group=seat_box["cell"])

    def stop_seat(self, name: str):
        if sb_id := self.box_ids.pop(name, None):
            try:
                self.box.stop(sb_id)
            except Exception:
                pass
        for rem in self.box.live({"run": self.run_id, "role": "seat", "id": name}):
            try:
                self.box.stop(rem["id"], sync_mount=False)
            except Exception:
                pass

    def restart_seat(self, name: str, reset_to: str = None, fresh_session: bool = False):
        self.stop_seat(name)
        self.k.bump_session(name, state="restarted", reset_to=reset_to, fresh_session=fresh_session)
        seat_box = self.k.boxes[name]
        if seat_box.get("harness") and not self.k.ended:
            self.start(seat_box, reset_to=reset_to, fresh_session=fresh_session)

    def stop_all(self):
        for name, sb_id in list(self.box_ids.items()):
            try:
                self.box.stop(sb_id)
            except Exception:
                pass
        self.box_ids.clear()
        for rem in self.box.live({"run": self.run_id, "role": "seat"}):
            try:
                self.box.stop(rem["id"], sync_mount=False)
            except Exception:
                pass

    def supervise(self):
        deadline = time.time() + float(self.k.boot.get("seconds", 600))
        self.box.syncer.start_periodic()
        try:
            for name, seat_box in list(self.k.boxes.items()):
                if seat_box.get("harness") and not self.finished(name):
                    self.start(seat_box)
            last_poll = 0.0
            while not self.k.ended:
                time.sleep(0.25)
                for req in self.k.sight.pop_restarts():
                    self.restart_seat(req["seat"], req.get("reset_to"), bool(req.get("fresh_session")))
                now = time.monotonic()
                if now - last_poll >= 3.0:
                    last_poll = now
                    live_ids = {item["id"] for item in self.box.live({"run": self.run_id, "role": "seat"})}
                    for name, sb_id in list(self.box_ids.items()):
                        if sb_id not in live_ids:
                            del self.box_ids[name]
                            sb = self.box._handles.pop(sb_id, None)
                            rc = sb.poll() if sb is not None else None
                            self.k.append("kernel", "sys.proc", {"box": name, "event": "exit", "code": 0 if rc is None else int(rc)},
                                          group=self.k.boxes[name]["cell"])
                seats = [n for n, b in self.k.boxes.items() if b.get("harness")]
                if (seats and all(self.finished(n) for n in seats) and not self.k.judge.pending()) or time.time() > deadline:
                    self.stop_all()
                    self.box.syncer.before_end()
                    self.k.end("completed" if time.time() <= deadline else "ticks")
                    return
            self.stop_all()
            self.box.syncer.before_end()
        finally:
            self.box.syncer.stop_periodic()
            self.stop_all()


def serve_modal_run(folder: Path, public_url: str, modal_box: ModalBox, data_dir: Path = Path(DATA_DIR),
                    sock_dir: Path | None = None, front_gid: int | None = None, gw_gid: int | None = None):
    """Serve a Modal run on public.sock + internal.sock and supervise Modal seat sandboxes."""
    from swarmory.kernel.kernel import Kernel
    from swarmory.launcher import Handler, UnixServer, replay_live_ops
    from swarmory.traces import make_trace_sink

    k = Kernel(folder.resolve())
    replay_live_ops(k)
    k.judge.box = modal_box
    run_id = k.boot.get("run_id") or k.folder.name
    k.url = f"{public_url.rstrip('/')}/r/{run_id}"
    launcher = ModalLauncher(k, modal_box, public_url, data_dir=data_dir)
    sroot = Path(sock_dir) if sock_dir is not None else k.folder
    sroot.mkdir(parents=True, exist_ok=True)
    os.chmod(sroot, 0o755)
    pub_sock, int_sock = sroot / "public.sock", sroot / "internal.sock"
    for p in (pub_sock, int_sock):
        if p.exists() or p.is_symlink():
            p.unlink()
    sink = make_trace_sink(k.folder, k.boot.get("trace_sink"))
    old_umask = os.umask(0o117)
    try:
        pub = UnixServer(str(pub_sock), Handler)
        pub.kernel, pub.internal, pub.launcher, pub.trace_sink = k, False, launcher, sink
        os.chmod(pub_sock, 0o660)
        if front_gid is not None:
            try:
                os.chown(pub_sock, -1, front_gid)
            except PermissionError:
                pass
        internal = UnixServer(str(int_sock), Handler)
        internal.kernel, internal.internal = k, True
        os.chmod(int_sock, 0o660)
        if gw_gid is not None:
            try:
                os.chown(int_sock, -1, gw_gid)
            except PermissionError:
                pass
    finally:
        os.umask(old_umask)
    k.store.internal_sock = str(int_sock)
    for srv in (pub, internal):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    for _ in range(k.boot.get("checkers", 4)):
        threading.Thread(target=k.judge.work, daemon=True).start()
    if k.tick_driver == "wall":
        def wall_loop():
            period, last = float(k.tick_cfg.get("period", 30)), time.time()
            while not k.ended:
                time.sleep(min(period, 0.25))
                if not k.ended and k.meter.paused_wait() <= 0 and time.time() - last >= period:
                    last = time.time()
                    k.step_tick()
        threading.Thread(target=wall_loop, daemon=True).start()
    try:
        if not k.ended:
            launcher.supervise()
    finally:
        pub.shutdown(); pub.server_close()
        internal.shutdown(); internal.server_close()
        if hasattr(pub.trace_sink, "close"):
            pub.trace_sink.close()
        for p in (pub_sock, int_sock):
            if p.exists() or p.is_symlink():
                p.unlink()
        modal_box.syncer.before_end()
        k.close()


def server_image_spec() -> dict:
    """Declarative specification for the max_containers=1 3-UID Modal server container."""
    return {
        "app": SERVER_APP, "volume": VOLUME_NAME, "secret": SERVER_SECRET,
        "max_containers": 1, "uids": ("front", "gateway", "kernel"),
        "entrypoint": f"python3 -m swarmory.backends.modal --serve --data {DATA_DIR}",
        "size": SERVER_SIZE,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(prog="swarmory.backends.modal")
    ap.add_argument("--serve", action="store_true", help="Run 3-UID Modal server entrypoint (gateway + front)")
    ap.add_argument("--data", default=DATA_DIR, help="Volume data directory")
    ap.add_argument("--runtime-dir", default="/run/swarmory", help="Runtime socket/auth directory")
    ap.add_argument("--port", type=int, default=8080, help="Front HTTP listen port")
    ap.add_argument("--subscription", action="store_true", help="Use OAuth subscription credentials in gateway")
    ns = ap.parse_args(argv)
    if not ns.serve:
        ap.print_help()
        return
    started = modal_server_entrypoint(Path(ns.runtime_dir), data_dir=Path(ns.data), port=ns.port,
                                      subscription=ns.subscription)
    try:
        while True:
            for p in started["procs"].values():
                if p.poll() is not None:
                    raise SystemExit(p.returncode or 1)
            time.sleep(0.5)
    finally:
        for p in started["procs"].values():
            if p.poll() is None:
                p.terminate()


if __name__ == "__main__":
    main()

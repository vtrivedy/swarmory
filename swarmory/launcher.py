"""Trusted launcher: starts, restarts (with session bump), supervises seats, and manages run server lifecycle."""
import hmac
import json
import os
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

SAFE_ENV = ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")


def state_dir(run_id: str, base: Path = None) -> Path:
    return (base or Path(os.environ.get("SWARMORY_STATE_DIR") or Path.home() / ".swarmory" / "state")) / run_id


def load_secrets(run_id: str, base: Path = None) -> dict:
    d, out = state_dir(run_id, base), {}
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o750)
    for name, mode in (("secret", 0o600), ("op", 0o600), ("view", 0o600), ("gateway", 0o640)):
        p = d / name
        if not p.exists():
            with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as f:
                f.write(secrets.token_hex(32))
        os.chmod(p, mode)
        out[name] = p.read_text().strip()
    return out


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 1024


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, *args):
        return None

    def address_string(self):
        return self.client_address[0] if isinstance(self.client_address, tuple) else "unix"

    def gone(self):
        self.close_connection = True

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.gone()

    def send_json(self, code: int, obj):
        payload = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        from swarmory.kernel.door import Refusal
        from swarmory.kernel.log import KeyMismatch
        from swarmory.kernel.meter import Over, nodes
        k = self.server.kernel
        path, _, query = self.path.partition("?")
        tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        cap = k.limits.max_act_bytes
        try:
            if self.server.internal:
                if not hmac.compare_digest(tok, k.gw_auth):
                    raise Refusal("stale_token", "gateway auth required", 403)
                if path == "/internal/boot" and self.command == "GET":
                    return self.send_json(200, k.log.events[0]["body"] if k.log.events else {})
                if self.command != "POST":
                    raise LookupError(f"no such internal call {path}")
                req = json.loads(read_http_body(self, cap) or b"{}")
                if path == "/internal/hold":
                    return self.send_json(200, k.internal_hold(req))
                if path == "/internal/push":
                    return self.send_json(200, k.internal_push(req))
                if path == "/internal/charge":
                    return self.send_json(200, k.append("gateway", "meter.charge",
                                                        {**req, "nodes": nodes(k.boxes[req["seat"]])},
                                                        key=f"#charge:{req['call']}", group=k.boxes[req["seat"]]["cell"]))
                if path == "/internal/pause":
                    grp = k.boxes[req["seat"]]["cell"] if req.get("seat") in k.boxes else None
                    return self.send_json(200, k.append("gateway", "meter.pause", req,
                                                        key=f"#pause:{req.get('key', time.time())}", group=grp))
                raise LookupError(f"no such internal call {path}")
            if path.startswith("/internal/"):
                raise LookupError("not found")
            if path == "/op":
                if not hmac.compare_digest(tok, k.op_token):
                    raise Refusal("stale_token", "operator token required", 403)
                return self.send_json(200, k.op(json.loads(read_http_body(self, cap) or b"{}")))
            if path in ("/log", "/status"):
                if not (hmac.compare_digest(tok, k.view_token) or hmac.compare_digest(tok, k.op_token)):
                    raise Refusal("stale_token", "view or operator token required", 403)
                if path == "/status":
                    return self.send_json(200, {"ended": k.ended, "tick": k.tick, "events": len(k.log.events)})
                after = int((parse_qs(query).get("after") or ["0"])[0])
                return self.send_json(200, k.log.events[after:])
            box = k.who_seat(tok)
            if path.startswith("/git/"):
                vrefs, href = k.visible_refs(box)
                return stream_chunked(self, *k.store.serve(
                    box["name"], vrefs, href, self.command, path[4:], query,
                    self.headers.get("Content-Type", ""), read_http_body(self, k.limits.max_push_bytes)))
            raw = read_http_body(self, cap)
            if path == "/act":
                return self.send_json(200, k.act(box, raw))
            req = json.loads(raw or b"{}")
            if path == "/next":
                return self.send_json(200, k.sight.deliver(box["name"], "turn", float(req.get("wait", 0))))
            if path == "/inbox":
                return self.send_json(200, k.sight.deliver(box["name"], "hook", float(req.get("wait", 0))))
            if path == "/turn-end":
                return self.send_json(200, k.turn_end(box, req))
            if path == "/submit":
                return self.send_json(200, k.judge.submit(box, req))
            if path == "/whoami":
                return self.send_json(200, {**box, "acts": k.acts})
            raise LookupError(f"no such call {path}")
        except (BrokenPipeError, ConnectionResetError):
            self.gone()
        except Exception as e:
            errs = {ValueError: 400, Over: 402, KeyMismatch: 409}
            if isinstance(e, Refusal):
                code, payload = e.status, {"kind": e.kind, "error": e.text}
            else:
                code = next((c for t, c in errs.items() if isinstance(e, t)), 404 if isinstance(e, LookupError) else 500)
                payload = {"error": str(e)}
            try:
                self.send_json(code, payload)
            except (BrokenPipeError, ConnectionResetError):
                self.gone()


def read_http_body(handler, limit: int) -> bytes:
    from swarmory.kernel.door import Refusal
    if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
        out = bytearray()
        while (n := int(handler.rfile.readline().split(b";", 1)[0], 16)):
            if n < 0 or len(out) + n > limit:
                handler.gone()
                raise Refusal("too_large", "request body exceeds limit")
            out += handler.rfile.read(n)
            handler.rfile.read(2)
        handler.rfile.readline()
        return bytes(out)
    raw_cl = handler.headers.get("Content-Length") or "0"
    if not raw_cl.isdigit():
        raise Refusal("bad_schema", "invalid Content-Length")
    if (cl := int(raw_cl)) > limit:
        handler.gone()
        raise Refusal("too_large", "request body exceeds limit")
    return handler.rfile.read(cl)


def stream_chunked(handler, status: int, headers: dict, proc, release):
    try:
        handler.send_response(status)
        for k, v in headers.items():
            if k.lower() not in ("content-length", "transfer-encoding"):
                handler.send_header(k, v)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        while chunk := proc.stdout.read1(65536):
            handler.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        release()


class Launcher:
    def __init__(self, kernel, max_restarts: int = 5):
        self.k = kernel
        self.max_restarts = max_restarts
        self.procs: dict[str, subprocess.Popen] = {}

    def finished(self, name: str) -> bool:
        codes = self.k.exits.get(name, [])
        return bool(codes) and (codes[-1] == 0 or len(codes) > self.max_restarts)

    def start(self, box: dict):
        name = box["name"]
        home = self.k.folder / "boxes" / name
        home.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k in SAFE_ENV}
        env.update(
            SWARMORY_URL=self.k.url,
            SWARMORY_TOKEN=self.k.door_token(name),
            SWARMORY_NAME=name,
            SWARMORY_CELL=box["cell"],
            SWARMORY_LINE=box["line"],
            SWARMORY_SEED=str(self.k.boot["seed"]),
            SWARMORY_ARGS=json.dumps(box.get("args", {})),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        cmd = [c.format(python=sys.executable, design=self.k.folder / "design") for c in box["cmd"]]
        with (home / "out.log").open("a") as out:
            p = subprocess.Popen(cmd, cwd=home, env=env, stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        self.procs[name] = p
        self.k.append("kernel", "sys.proc", {"box": name, "event": "start", "pid": p.pid}, group=box["cell"])

    def restart_seat(self, name: str, reset_to: str = None, fresh_session: bool = False):
        if p := self.procs.pop(name, None):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
        self.k.bump_session(name, state="restarted", reset_to=reset_to, fresh_session=fresh_session)
        box = self.k.boxes[name]
        if box.get("cmd") and not self.k.ended:
            self.start(box)

    def stop_all(self):
        for p in list(self.procs.values()):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for p in list(self.procs.values()):
            p.wait()
        self.procs.clear()

    def supervise(self):
        deadline = time.time() + self.k.boot.get("seconds", 600)
        for name, box in list(self.k.boxes.items()):
            if box.get("cmd") and not self.finished(name):
                self.start(box)
        while not self.k.ended:
            time.sleep(0.05)
            for req in self.k.sight.pop_restarts():
                self.restart_seat(req["seat"], req.get("reset_to"), bool(req.get("fresh_session")))
            for name, p in list(self.procs.items()):
                if p.poll() is not None:
                    del self.procs[name]
                    self.k.append("kernel", "sys.proc", {"box": name, "event": "exit", "code": p.returncode},
                                  group=self.k.boxes[name]["cell"])
                    if not self.finished(name) and not self.k.ended:
                        time.sleep(0.2 * len(self.k.exits.get(name, [1])))
                        self.start(self.k.boxes[name])
            seats = [n for n, b in self.k.boxes.items() if b.get("cmd")]
            if (seats and all(self.finished(n) for n in seats) and not self.k.judge.pending()) or time.time() > deadline:
                self.stop_all()
                self.k.end("completed" if time.time() <= deadline else "ticks")
                return
        self.stop_all()


def serve_run(folder: Path):
    from swarmory.kernel.kernel import Kernel
    k = Kernel(folder.resolve())
    pub = Server(("127.0.0.1", 0), Handler)
    pub.kernel, pub.internal = k, False
    link, sock_dir = k.folder / "internal.sock", None
    if len(str(link).encode()) > 100:
        sock_dir = Path(tempfile.mkdtemp(prefix="sw-sock-"))
        os.chmod(sock_dir, 0o750)
        target = sock_dir / "internal.sock"
    else:
        target = link
    if link.exists() or link.is_symlink():
        link.unlink()
    old_umask = os.umask(0o117)
    try:
        internal = UnixServer(str(target), Handler)
        internal.kernel, internal.internal = k, True
        os.chmod(target, 0o660)
    finally:
        os.umask(old_umask)
    if target != link:
        link.symlink_to(target)
    k.store.internal_sock = str(target)
    k.url = f"http://127.0.0.1:{pub.server_address[1]}"
    (k.folder / "url").write_text(k.url)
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
            Launcher(k).supervise()
    finally:
        pub.shutdown()
        internal.shutdown()
        for p in (link, target):
            if p.exists() or p.is_symlink():
                p.unlink()
        if sock_dir is not None:
            shutil.rmtree(sock_dir, ignore_errors=True)
        k.close()


if __name__ == "__main__":
    serve_run(Path(sys.argv[1]))

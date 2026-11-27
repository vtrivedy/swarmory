"""`python -m swarmory.kernel RUN_FOLDER`: serves public HTTP and isolated internal.sock until run end."""
import hmac
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .door import Refusal
from .log import KeyMismatch
from .meter import Over, nodes
from .run import Kernel
from .store import Denied, need

ERRORS = {ValueError: 400, Denied: 403, Over: 402, KeyMismatch: 409}


class Server(ThreadingHTTPServer):
    allow_reuse_address, daemon_threads, request_queue_size = True, True, 1024


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads, request_queue_size = True, 128


class Handler(BaseHTTPRequestHandler):
    protocol_version, timeout = "HTTP/1.1", 120
    log_message = lambda self, *a: None
    address_string = lambda self: self.client_address[0] if isinstance(self.client_address, tuple) else "unix"
    gone = lambda self: setattr(self, "close_connection", True)
    do_GET = do_POST = lambda self: self.route()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.gone()

    def body(self, limit: int) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = bytearray()
            while (n := int(self.rfile.readline().split(b";", 1)[0], 16)):
                if n < 0 or len(out) + n > limit:
                    self.gone()
                    raise Refusal("too_large", "request body exceeds limit")
                out += self.rfile.read(n); self.rfile.read(2)
            self.rfile.readline()
            return bytes(out)
        raw_cl = self.headers.get("Content-Length") or "0"
        if not raw_cl.isdigit():
            raise Refusal("bad_schema", "invalid Content-Length")
        cl = int(raw_cl)
        if cl > limit:
            self.gone()
            raise Refusal("too_large", "request body exceeds limit")
        return self.rfile.read(cl)

    def send_json(self, code: int, obj):
        payload = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload))); self.end_headers(); self.wfile.write(payload)

    def stream(self, status: int, headers: dict, proc):
        try:
            self.send_response(status)
            for k, v in headers.items():
                if k.lower() not in ("content-length", "transfer-encoding"):
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            while chunk := proc.stdout.read1(65536):
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"); self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def route(self):
        k: Kernel = self.server.kernel
        path, _, query = self.path.partition("?")
        tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        act_cap = k.limits.max_act_bytes
        try:
            if self.server.internal:
                if not hmac.compare_digest(tok, k.gw_auth):
                    raise Denied("gateway auth required")
                if path == "/internal/boot" and self.command == "GET":
                    return self.send_json(200, k.log.events[0]["body"] if k.log.events else {})
                if path not in INTERNAL or self.command != "POST":
                    raise LookupError(f"no such internal call {path}")
                return self.send_json(200, INTERNAL[path](k, json.loads(self.body(act_cap) or b"{}")))
            if path.startswith("/internal/"):
                raise LookupError("not found")
            if path == "/op":
                if not hmac.compare_digest(tok, k.op_token):
                    raise Denied("operator token required")
                return self.send_json(200, k.op(json.loads(self.body(act_cap) or b"{}")))
            if path in ("/log", "/status"):
                if not (hmac.compare_digest(tok, k.view_token) or hmac.compare_digest(tok, k.op_token)):
                    raise Denied("view or operator token required")
                return self.send_json(200, {"ended": k.ended, "tick": k.tick, "events": len(k.log.events)}
                                      if path == "/status" else k.log.events[int((parse_qs(query).get("after") or ["0"])[0]):])
            box = k.who_seat(tok)
            if path.startswith("/git/"):
                return self.stream(*k.store.serve(box["name"], box["caps"], self.command, path[4:], query,
                                                  self.headers.get("Content-Type", ""), self.body(k.limits.max_push_bytes)))
            raw = self.body(act_cap)
            if path == "/act":
                return self.send_json(200, k.act(box, raw))
            if path not in SEAT:
                raise LookupError(f"no such call {path}")
            return self.send_json(200, SEAT[path](k, box, json.loads(raw or b"{}")))
        except (BrokenPipeError, ConnectionResetError):
            self.gone()
        except Exception as e:
            code, payload = (e.status, {"kind": e.kind, "error": e.text}) if isinstance(e, Refusal) else (
                next((c for t, c in ERRORS.items() if isinstance(e, t)), 404 if isinstance(e, LookupError) else 500),
                {"error": str(e)})
            try:
                self.send_json(code, payload)
            except (BrokenPipeError, ConnectionResetError):
                self.gone()


def _ref(k: Kernel, box: dict, req: dict) -> dict:
    name, sha = str(req.get("ref", "")), str(req.get("sha", ""))
    need(box["caps"], "ref", "ref/" + name.removeprefix("refs/"))
    if not k.store.reachable(sha, box["caps"]):
        raise Denied("you may point a ref only at a commit you can read")
    k.store.move(name, sha)
    return k.append(box["name"], "sys.ref", {"ref": name, "sha": sha}, group=box["cell"])


SEAT = {
    "/read": lambda k, b, r: k.read_for(b, int(r.get("after", 0)), r.get("kinds") or (), float(r.get("wait", 0))),
    "/next": lambda k, b, r: {"tick": k.tick, "facts": k.read_for(b, int(r.get("after", 0)), wait=float(r.get("wait", 0)))},
    "/inbox": lambda k, b, r: {"tick": k.tick, "facts": k.read_for(b, int(r.get("after", 0)))},
    "/turn-end": lambda k, b, r: k.append("kernel", "sys.turn.end", {"seat": b["name"], "turn": r.get("turn", 0), "status": r.get("status", "ok")}, group=b["cell"]),
    "/submit": lambda k, b, r: k.judge.submit(b, r), "/ref": _ref, "/whoami": lambda k, b, r: b,
}
INTERNAL = {
    "/internal/hold": lambda k, r: k.internal_hold(r),
    "/internal/charge": lambda k, r: k.append("gateway", "meter.charge", {**r, "nodes": nodes(k.boxes[r["seat"]])},
                                              key=f"#charge:{r['call']}", group=k.boxes[r["seat"]]["cell"]),
    "/internal/pause": lambda k, r: k.append("gateway", "meter.pause", r, key=f"#pause:{r.get('key', time.time())}",
                                             group=k.boxes[r["seat"]]["cell"] if r.get("seat") in k.boxes else None),
}


def main(folder: str):
    k = Kernel(Path(folder).resolve())
    pub = Server(("127.0.0.1", 0), Handler); pub.kernel, pub.internal = k, False
    link, sock_dir = k.folder / "internal.sock", None
    if len(str(link).encode()) > 100:
        sock_dir = Path(tempfile.mkdtemp(prefix="sw-sock-")); os.chmod(sock_dir, 0o750)
        target = sock_dir / "internal.sock"
    else:
        target = link
    if link.exists() or link.is_symlink():
        link.unlink()
    old_umask = os.umask(0o117)
    try:
        internal = UnixServer(str(target), Handler); internal.kernel, internal.internal = k, True
        os.chmod(target, 0o660)
    finally:
        os.umask(old_umask)
    if target != link:
        link.symlink_to(target)
    k.url = f"http://127.0.0.1:{pub.server_address[1]}"; (k.folder / "url").write_text(k.url)
    for srv in (pub, internal):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    for _ in range(k.boot.get("checkers", 4)):
        threading.Thread(target=k.judge.work, daemon=True).start()
    try:
        if not k.ended:
            k.supervise()
    finally:
        pub.shutdown(); internal.shutdown()
        for p in (link, target):
            if p.exists() or p.is_symlink():
                p.unlink()
        if sock_dir is not None:
            shutil.rmtree(sock_dir, ignore_errors=True)
        k.close()


if __name__ == "__main__":
    main(sys.argv[1])

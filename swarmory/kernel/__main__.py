"""`python -m swarmory.kernel RUN_FOLDER`: serves one run over HTTP until it ends."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .meter import Over
from .run import KERNEL, Kernel
from .store import Denied, allows, need

ERRORS = {ValueError: 400, Denied: 403, Over: 402}


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 1024


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, *args):
        pass

    def gone(self):
        self.close_connection = True

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.gone()

    def body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = bytearray()
            while (n := int(self.rfile.readline().split(b";", 1)[0], 16)):
                out += self.rfile.read(n)
                self.rfile.read(2)
            self.rfile.readline()
            return bytes(out)
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def answer(self, code: int, payload: bytes, headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def stream(self, status: int, headers: dict, proc):
        try:
            self.send_response(status)
            for k, v in headers.items():
                if k.lower() not in ("content-length", "transfer-encoding"):
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while chunk := proc.stdout.read1(65536):
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    do_GET = do_POST = lambda self: self.route()

    def route(self):
        k: Kernel = self.server.kernel
        path, _, query = self.path.partition("?")
        try:
            box = k.who((self.headers.get("Authorization") or "").removeprefix("Bearer "))
            if path.startswith("/git/"):
                return self.stream(*k.store.serve(box["name"], box["caps"], self.command, path[4:], query,
                                                  self.headers.get("Content-Type", ""), self.body()))
            if path not in VERBS:
                raise LookupError(f"no such call {path}")
            out = VERBS[path](k, box, json.loads(self.body() or b"{}"))
            self.answer(200, json.dumps(out).encode(), [("Content-Type", "application/json")])
        except (BrokenPipeError, ConnectionResetError):
            self.gone()
        except Exception as e:
            code = next((c for t, c in ERRORS.items() if isinstance(e, t)), 404 if isinstance(e, LookupError) else 500)
            try:
                self.answer(code, json.dumps({"error": str(e)}).encode())
            except (BrokenPipeError, ConnectionResetError):
                self.gone()


def append(k: Kernel, box: dict, req: dict) -> dict:
    topic = str(req.get("topic", ""))
    if topic.startswith(KERNEL):
        raise Denied(f"{topic} is written only by the kernel")
    need(box["caps"], "append", f"log/{topic}")
    return k.append(box["name"], topic, dict(req.get("body") or {}), req.get("key"))


def read(k: Kernel, box: dict, req: dict) -> list:
    caps, seen = box["caps"], {}
    visible = lambda t: seen.setdefault(t, allows(caps, "read", f"log/{t}"))
    return k.log.read(int(req.get("after", 0)), visible, req.get("topics") or (), min(float(req.get("wait", 0)), 30))


def ref(k: Kernel, box: dict, req: dict) -> dict:
    name, sha = str(req.get("ref", "")), str(req.get("sha", ""))
    need(box["caps"], "ref", "ref/" + name.removeprefix("refs/"))
    if not k.store.reachable(sha, box["caps"]):
        raise Denied("you may point a ref only at a commit you can read")
    k.store.move(name, sha)
    return k.append(box["name"], "sys/ref", {"ref": name, "sha": sha})


VERBS = {"/append": append, "/read": read, "/ref": ref,
         "/submit": lambda k, box, req: k.judge.submit(box, req), "/whoami": lambda k, box, req: box}


def main(folder: str):
    k = Kernel(Path(folder).resolve())
    server = Server(("127.0.0.1", 0), Handler)
    server.kernel = k
    k.url = f"http://127.0.0.1:{server.server_address[1]}"
    (k.folder / "url").write_text(k.url)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for _ in range(k.boot.get("checkers", 4)):
        threading.Thread(target=k.judge.work, daemon=True).start()
    if not k.ended:
        k.supervise()
    server.shutdown()


if __name__ == "__main__":
    main(sys.argv[1])

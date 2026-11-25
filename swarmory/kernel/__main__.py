"""`python -m swarmory.kernel RUN_FOLDER`: serves one run over HTTP until it ends. Every call carries a box's token.

  POST /append    {topic, body, expect?, key?}       a box's own topics; sys/, judge/ and meter/ are the kernel's
  POST /read      {after, topics?, wait?}            the events the box may read, long-polled
  POST /submit    {target, commit, expect?, note?, key?}
  POST /challenge {attempt, case}
  POST /ref       {ref, sha}                          set a ref the box may move, at a commit it can read
  POST /call      {model, in, out, key?}              charge a model call to the meter
  POST /spawn     {name, cmd, caps, ...}              a child box with a subset of the caller's capabilities
  GET  /whoami
  *    /git/...                                       the store, filtered by the box's capabilities"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .caps import Denied, allows, need
from .log import Conflict
from .meter import Over
from .run import KERNEL, Kernel

ERRORS = {ValueError: 400, Denied: 403, Conflict: 409, Over: 402}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 1024


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def answer(self, code: int, payload: bytes, headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        k: Kernel = self.server.kernel
        path, _, query = self.path.partition("?")
        try:
            box = k.who((self.headers.get("Authorization") or "").removeprefix("Bearer "))
            if path.startswith("/git/"):
                status, headers, payload = k.store.serve(box["name"], box["caps"], self.command, path[4:], query,
                                                         self.headers.get("Content-Type", ""), self.body())
                return self.answer(status, payload, headers.items())
            if path not in VERBS:
                raise LookupError(f"no such call {path}")
            out = VERBS[path](k, box, json.loads(self.body() or b"{}"))
            self.answer(200, json.dumps(out).encode(), [("Content-Type", "application/json")])
        except Exception as e:
            code = next((c for t, c in ERRORS.items() if isinstance(e, t)), 404 if isinstance(e, LookupError) else 500)
            self.answer(code, json.dumps({"error": str(e)}).encode())


def append(k: Kernel, box: dict, req: dict) -> dict:
    topic = str(req.get("topic", ""))
    if topic.startswith(KERNEL):
        raise Denied(f"{topic} is written only by the kernel")
    need(box["caps"], "append", f"log/{topic}")
    return k.append(box["name"], topic, dict(req.get("body") or {}), req.get("expect"), req.get("key"))


def read(k: Kernel, box: dict, req: dict) -> list:
    caps, seen = box["caps"], {}

    def visible(topic):
        if topic not in seen:
            seen[topic] = allows(caps, "read", f"log/{topic}")
        return seen[topic]
    return k.log.read(int(req.get("after", 0)), visible, req.get("topics") or (), min(float(req.get("wait", 0)), 30))


def ref(k: Kernel, box: dict, req: dict) -> dict:
    name, sha = str(req.get("ref", "")), str(req.get("sha", ""))
    need(box["caps"], "ref", "ref/" + name.removeprefix("refs/"))
    if not k.store.reachable(sha, box["caps"]):
        raise Denied("you may point a ref only at a commit you can read")
    k.store.move(name, sha)
    return k.append(box["name"], "sys/ref", {"ref": name, "sha": sha})


def call(k: Kernel, box: dict, req: dict) -> dict:
    model = str(req.get("model", ""))
    need(box["caps"], "call", f"model/{model}")
    cost = k.meter.price(model, int(req.get("in", 0)), int(req.get("out", 0)))
    return k.charge(box, cost, key=req.get("key"), model=model, tokens_in=int(req.get("in", 0)))


VERBS = {
    "/append": append, "/read": read, "/ref": ref, "/call": call,
    "/submit": lambda k, box, req: k.judge.submit(box, req),
    "/challenge": lambda k, box, req: k.judge.challenge(box, req),
    "/spawn": lambda k, box, req: k.start(k.spawn(box, req)) or k.boxes[req["name"]],
    "/whoami": lambda k, box, req: box,
}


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

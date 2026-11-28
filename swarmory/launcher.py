"""Trusted launcher: starts, restarts (with session bump), supervises seats, and manages run server lifecycle."""
import base64
import hmac
import json
import os
import re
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

from swarmory.traces import MAX_TRACE_BYTES_PER_SEAT, MAX_TRACE_FILES, TRACE_NAME_RE, make_trace_sink, safe_trace_name

SAFE_ENV = ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")
_safe_trace_name = safe_trace_name
IDENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}\Z")


def _parse_opt_int(raw: str | None, allow_neg: bool = False) -> int | None:
    if raw is None or not raw.isascii() or len(raw) > 12:
        return None
    s = raw[1:] if (allow_neg and raw.startswith("-")) else raw
    return int(raw) if s.isdigit() else None


def _get_trace_sink(server, k):
    sink = getattr(server, "trace_sink", None)
    if sink is None:
        sink = make_trace_sink(k.folder, k.boot.get("trace_sink"))
        server.trace_sink = sink
    return sink
FORBIDDEN_EXACT = frozenset({
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_AUTH_JSON",
    "SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_GW_AUTH", "SWARMORY_OPERATOR_TOKEN",
    "UV_CACHE_DIR",
})


class PreflightError(ValueError):
    pass


def check_seat_env(env: dict):
    """Fail-closed check: refuses provider keys, Modal Secrets, kernel credentials, or shared UV_CACHE_DIR in seat env."""
    for k in env:
        ku = k.upper()
        if (ku in FORBIDDEN_EXACT or ku.endswith(("_API_KEY", "_OAUTH_TOKEN", "_SECRET_KEY"))
                or ku.startswith(("MODAL_TOKEN_", "MODAL_SECRET_"))):
            raise PreflightError(f"forbidden variable {k!r} in seat box environment")


def preflight(design: dict, env: dict = None, box_kind: str = "process", seat_env: dict = None,
              subscription: bool = False, check_cli: bool = False):
    """Unified preflight shared by --dry-run, ask, and launch."""
    from swarmory.harness import get_harness
    from swarmory.pricing import model_provider
    from swarmory.spec import expand_seats
    if seat_env:
        check_seat_env(seat_env)
    if box_kind not in ("process", "container", "modal"):
        raise PreflightError(f"unknown box_kind {box_kind!r}")
    tick_driver = (design.get("tick") or {}).get("driver", "wall")
    hooks_midturn = bool(design.get("hooks_midturn", False))
    if tick_driver == "lockstep" and hooks_midturn:
        raise PreflightError("lockstep tick driver forbids hooks_midturn=True")
    host_env = os.environ if env is None else env
    for seat in expand_seats(design):
        hname = seat.get("harness")
        if not hname:
            continue
        try:
            h = get_harness(hname, seat)
        except ValueError as e:
            raise PreflightError(str(e)) from None
        if hooks_midturn and not h.hooks:
            raise PreflightError(f"seat {seat['name']}: harness {h.name!r} does not support hooks_midturn=True")
        if design.get("resume") and not h.can_resume:
            raise PreflightError(f"seat {seat['name']}: harness {h.name!r} does not support session resume")
        if model := seat.get("model"):
            prov = model_provider(model)
            if h.providers and prov and prov not in h.providers:
                raise PreflightError(
                    f"seat {seat['name']}: harness {h.name!r} does not support provider {prov!r} for model {model!r} "
                    f"(use a multi-provider harness such as 'pi' or 'deepagents')"
                )
        if check_cli and box_kind == "process" and h.cli and not shutil.which(h.cli):
            raise PreflightError(f"seat {seat['name']}: CLI {h.cli!r} not found on PATH")
        if subscription and h.login and not host_env.get(h.login):
            raise PreflightError(f"seat {seat['name']}: subscription mode requires {h.login} in gateway environment")


def state_dir(run_id: str, base: Path = None) -> Path:
    return (base or Path(os.environ.get("SWARMORY_STATE_DIR") or Path.home() / ".swarmory" / "state")) / run_id


def seats_dir(run_id: str, state_base: Path = None) -> Path:
    if env_dir := os.environ.get("SWARMORY_SEATS_DIR"):
        return Path(env_dir) / run_id
    if state_base is not None:
        return state_base.parent / "seats" / run_id
    return Path.home() / ".swarmory" / "seats" / run_id


def load_secrets(run_id: str, base: Path = None) -> dict:
    d, out = state_dir(run_id, base), {}
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o750)
    for name, mode in (("secret", 0o600), ("op", 0o600), ("view", 0o600), ("gateway", 0o640)):
        if name == "gateway" and (gw_file := os.environ.get("SWARMORY_GW_AUTH_FILE")) and Path(gw_file).is_file():
            out["gateway"] = Path(gw_file).read_text().strip()
            continue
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
        auth_hdr = self.headers.get("Authorization") or ""
        if path.startswith("/git/") and auth_hdr.startswith("Basic "):
            try:
                tok = base64.b64decode(auth_hdr[6:]).decode().partition(":")[2].strip()
            except Exception:
                tok = ""
        else:
            tok = auth_hdr.removeprefix("Bearer ").strip()
        cap = k.limits.max_act_bytes
        try:
            if self.server.internal:
                if not hmac.compare_digest(tok, k.gw_auth):
                    raise Refusal("stale_token", "gateway auth required", 403)
                if path == "/internal/boot":
                    req = json.loads(read_http_body(self, cap) or b"{}") if self.command == "POST" else {}
                    return self.send_json(200, k.internal_boot(req))
                if self.command != "POST":
                    raise LookupError(f"no such internal call {path}")
                req = json.loads(read_http_body(self, cap) or b"{}")
                if path == "/internal/hold":
                    return self.send_json(200, k.internal_hold(req))
                if path == "/internal/push":
                    return self.send_json(200, k.internal_push(req))
                if path == "/internal/charge":
                    return self.send_json(200, k.internal_charge(req))
                if path == "/internal/pause":
                    grp = k.boxes[req["seat"]]["cell"] if req.get("seat") in k.boxes else None
                    return self.send_json(200, k.append("gateway", "meter.pause", req,
                                                        key=f"#pause:{req.get('key', time.time())}", group=grp))
                raise LookupError(f"no such internal call {path}")
            if path.startswith("/internal/"):
                raise LookupError("not found")
            if path == "/op":
                if self.command != "POST":
                    raise Refusal("method_not_allowed", "POST required", 405)
                raw_op = read_http_body(self, cap)
                if not hmac.compare_digest(tok, k.op_token):
                    raise Refusal("stale_token", "operator token required", 403)
                req = json.loads(raw_op or b"{}")
                return self.send_json(200, handle_op(k, req, getattr(self.server, "launcher", None)))
            if path in ("/log", "/status") or path == "/traces" or path.startswith("/traces/"):
                if self.command != "GET":
                    raise Refusal("method_not_allowed", "GET required", 405)
                if not (hmac.compare_digest(tok, k.view_token) or hmac.compare_digest(tok, k.op_token)):
                    raise Refusal("stale_token", "view or operator token required", 403)
                if path == "/status":
                    return self.send_json(200, {"ended": k.ended, "tick": k.tick, "events": len(k.log.events)})
                if path == "/log":
                    raw_after = (parse_qs(query).get("after") or ["0"])[0]
                    try:
                        after = max(0, int(raw_after))
                    except ValueError:
                        raise Refusal("bad_schema", "invalid after") from None
                    return self.send_json(200, k.log.events[after:])
                sink = _get_trace_sink(self.server, k)
                qs = parse_qs(query)
                q_turn = (qs.get("turn") or [None])[0]
                q_text = (qs.get("q") or [None])[0]
                q_after = (qs.get("after") or ["0"])[0]
                turn_i = _parse_opt_int(q_turn, allow_neg=True)
                after_i = _parse_opt_int(q_after, allow_neg=False) or 0
                if path == "/traces":
                    q_seat = (qs.get("seat") or [None])[0]
                    if not q_seat:
                        return self.send_json(200, {"seats": sink.list_seats()})
                    return self.send_json(200, sink.query(q_seat, turn=turn_i, q=q_text, after=after_i))
                seat = _safe_trace_name(path[len("/traces/"):])
                return self.send_json(200, sink.query(seat, turn=turn_i, q=q_text, after=after_i))
            if path.startswith("/git/"):
                if not tok:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="swarmory"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                box = k.who_seat(tok)
                vrefs, href = k.visible_refs(box)
                return stream_chunked(self, *k.store.serve(
                    box["name"], vrefs, href, self.command, path[4:], query,
                    self.headers.get("Content-Type", ""), read_http_body(self, k.limits.max_push_bytes)))
            if self.command != "POST":
                raise Refusal("method_not_allowed", "POST required", 405)
            box = k.who_seat(tok)
            raw = read_http_body(self, cap)
            if path == "/act":
                ev = k.act(box, raw)
                return self.send_json(200, {"ok": True, "kind": ev["kind"], "key": ev["key"], "tick": ev["tick"]})
            req = json.loads(raw or b"{}")
            if path in ("/next", "/inbox"):
                raw_ord = (self.headers.get("X-Swarmory-Last-Ordinal") or "").strip()
                if raw_ord.isascii() and raw_ord.isdigit() and len(raw_ord) <= 12:
                    k.check_gap(box, int(raw_ord))
                trig = "turn" if path == "/next" else "hook"
                return self.send_json(200, k.sight.deliver(box["name"], trig, float(req.get("wait", 0))))
            if path == "/turn-end":
                return self.send_json(200, k.turn_end(box, req))
            if path == "/submit":
                return self.send_json(200, k.judge.submit(box, req))
            if path == "/whoami":
                return self.send_json(200, {**box, "acts": k.acts})
            if path == "/trace":
                fname = _safe_trace_name(req.get("file", "session.jsonl"))
                data = req.get("data", "")
                turn = int(req.get("turn", 0)) if not isinstance(req.get("turn", 0), bool) else 0
                sink = _get_trace_sink(self.server, k)
                nbytes = sink.append(box["name"], turn, data, file=fname)
                return self.send_json(200, {"ok": True, "bytes": nbytes})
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

    def seat_dir(self, name: str) -> Path:
        run_id = self.k.boot.get("run_id") or self.k.folder.name
        sbase = Path(self.k.boot["state_dir"]) if self.k.boot.get("state_dir") else None
        return seats_dir(run_id, sbase) / name

    def build_seat_env(self, box: dict, reset_to: str = None, fresh_session: bool = False) -> tuple[Path, dict, list[str]]:
        name = box["name"]
        sdir = self.seat_dir(name)
        shome = sdir / "home"
        sdir.mkdir(parents=True, exist_ok=True)
        shome.mkdir(parents=True, exist_ok=True)
        os.chmod(shome, 0o700)
        env = {k: v for k, v in os.environ.items() if k in SAFE_ENV and k != "HOME"}
        env["HOME"] = str(shome)
        env.update(
            SWARMORY_URL=self.k.url,
            SWARMORY_NAME=name,
            SWARMORY_CELL=box["cell"],
            SWARMORY_LINE=box["line"],
            SWARMORY_SEED=str(self.k.boot["seed"]),
            SWARMORY_TICK_DRIVER=self.k.tick_driver,
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        if box.get("harness"):
            tok_file = sdir / ".door_token"
            with os.fdopen(os.open(tok_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400), "w") as f:
                f.write(self.k.door_token(name))
            os.chmod(tok_file, 0o400)
            src_guide = self.k.folder / "guides" / f"{name}.md"
            dst_guide = sdir / "guide.md"
            if src_guide.is_file():
                shutil.copyfile(src_guide, dst_guide)
            raw_args = box.get("args")
            cli_args = raw_args if isinstance(raw_args, list) else []
            model_name = box.get("model") or ""
            mmeta = (self.k.boot.get("model_meta") or {}).get(model_name)
            hspec = {k: box[k] for k in ("run", "resume", "setup") if k in box}
            env.update(
                SWARMORY_TOKEN_FILE=str(tok_file),
                SWARMORY_GW_TOKEN=self.k.gw_token(name),
                SWARMORY_GATEWAY_URL=getattr(self.k, "gateway_url", self.k.url.rstrip("/") + "/model"),
                SWARMORY_HARNESS=box["harness"],
                **({"SWARMORY_HARNESS_SPEC": json.dumps(hspec)} if hspec else {}),
                SWARMORY_MODEL=model_name,
                **({"SWARMORY_MODEL_META": json.dumps(mmeta)} if mmeta else {}),
                SWARMORY_DIR=str(sdir),
                SWARMORY_GUIDE=str(dst_guide),
                SWARMORY_ARGS=json.dumps(cli_args),
                SWARMORY_HOOKS_MIDTURN="1" if self.k.design.get("hooks_midturn") else "0",
            )
            if reset_to:
                env["SWARMORY_RESET_TO"] = reset_to
            if fresh_session:
                env["SWARMORY_FRESH_SESSION"] = "1"
            cmd = [sys.executable, "-m", "swarmory.worker"]
        else:
            env["SWARMORY_TOKEN"] = self.k.door_token(name)
            env["SWARMORY_ARGS"] = json.dumps(box.get("args", {}))
            cmd = [c.format(python=sys.executable, design=self.k.folder / "design") for c in box["cmd"]]
        check_seat_env({k: v for k, v in env.items() if k not in ("SWARMORY_GW_TOKEN", "SWARMORY_TOKEN")})
        return sdir, env, cmd

    def start(self, box: dict, reset_to: str = None, fresh_session: bool = False):
        name = box["name"]
        sdir, env, cmd = self.build_seat_env(box, reset_to=reset_to, fresh_session=fresh_session)
        with (sdir / "out.log").open("a") as out:
            p = subprocess.Popen(cmd, cwd=sdir, env=env, stdout=out, stderr=subprocess.STDOUT,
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
        if (box.get("cmd") or box.get("harness")) and not self.k.ended:
            self.start(box, reset_to=reset_to, fresh_session=fresh_session)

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
            if (box.get("cmd") or box.get("harness")) and not self.finished(name):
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
            seats = [n for n, b in self.k.boxes.items() if b.get("cmd") or b.get("harness")]
            if (seats and all(self.finished(n) for n in seats) and not self.k.judge.pending()) or time.time() > deadline:
                self.stop_all()
                self.k.end("completed" if time.time() <= deadline else "ticks")
                return
        self.stop_all()


def apply_live_op(k, ev: dict):
    """Pure idempotent fold of outside-core op.hire / op.fire / op.budget events onto a Kernel."""
    kind, b = ev.get("kind"), ev.get("body") or {}
    if kind == "op.hire":
        box = dict(b["seat"])
        name, grp, line = box["name"], box["cell"], box["line"]
        k.boxes[name] = box
        k.sessions.setdefault(name, 0)
        k.meter.limits[f"box/{name}"] = box.get("budget") or {}
        if name not in k.sight.seats:
            k.sight.seats.append(name)
        k.sight.groups.add(grp)
        k.sight.groups_by_seat[name] = grp
        k.sight.line_by_group.setdefault(grp, line)
        k.sight.seat_state.setdefault(name, "waiting")
    elif kind == "op.fire":
        name = b["seat"]
        if name in k.boxes:
            k.sight.seat_state[name] = "fired"
            exits = k.exits.setdefault(name, [])
            if not exits or exits[-1] != 0:
                exits.append(0)
    elif kind == "op.budget":
        node, clean_b = b["node"], b["budget"]
        if node == "run" and "ticks" in clean_b:
            k.boot.setdefault("budget", {})["ticks"] = clean_b["ticks"]
        k.meter.limits[node] = {**k.meter.limits.get(node, {}), **{a: v for a, v in clean_b.items() if a != "ticks"}}


def replay_live_ops(k):
    """Reconstructs outside-core op.hire / op.fire / op.budget state from k.log.events (zero core edits)."""
    with k.lock:
        for ev in k.log.events:
            if ev.get("kind") in ("op.hire", "op.fire", "op.budget"):
                apply_live_op(k, ev)


def _write_hired_guide(k, box: dict):
    from swarmory.guide import generate_guide
    from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
    try:
        resolved, _ = load_plugins(k.design, registry=REGISTRY, kits_dir=KITS_DIR)
        plugins = resolved.get("plugin") or []
    except Exception:
        plugins = k.design.get("plugin") or []
    gdir = k.folder / "guides"
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / f"{box['name']}.md").write_text(generate_guide(box, k.mission, k.acts, plugins, REGISTRY))


def handle_op(k, req: dict, launcher=None) -> dict:
    """Handles /op verbs: core steer|stop plus outside-core live hire|fire|budget (all logged & flag `steered`)."""
    from swarmory.kernel.door import ACT_KEY_RE, Refusal
    verb, key = req.get("verb"), req.get("key")
    if verb in ("steer", "stop"):
        return k.op(req)
    if verb not in ("hire", "fire", "budget") or type(key) is not str or not ACT_KEY_RE.match(key):
        raise Refusal("bad_schema", "op requires verb steer|stop|hire|fire|budget and valid key")
    if verb == "hire":
        seat = req.get("seat")
        if type(seat) is not dict or type(seat.get("name")) is not str or not IDENT_RE.match(seat["name"]):
            raise Refusal("bad_schema", "op.hire requires seat dict with valid identifier name")
        name = seat["name"]
        grp = seat.get("group") or seat.get("cell") or (next(iter(k.sight.groups), "all"))
        if type(grp) is not str or not IDENT_RE.match(grp):
            raise Refusal("bad_schema", f"invalid group identifier {grp!r}")
        line = k.sight.line_by_group.get(grp, k.lines[0] if k.lines else "main")
        box = {**seat, "name": name, "cell": grp, "line": line, "budget": seat.get("budget") or {}}
        with k.lock:
            is_replay = ("op", "op.hire", key) in k.log.keys
            if not is_replay and (name in k.boxes or name == "judge"):
                raise Refusal("bad_schema", f"seat {name!r} already exists")
            ev = k.append("op", "op.hire", {"seat": box}, key=key, group=grp)
            if is_replay:
                return ev
            apply_live_op(k, ev)
            _write_hired_guide(k, box)
            k.bump_session(name, state="hired")
        if launcher is not None and (box.get("cmd") or box.get("harness")) and not k.ended:
            launcher.start(box)
        return ev
    if verb == "fire":
        name = req.get("seat")
        if type(name) is not str or not IDENT_RE.match(name) or name not in k.boxes or name == "judge":
            raise Refusal("not_found", f"unknown seat {name!r}", 404)
        why = str(req.get("why", "operator"))
        with k.lock:
            is_replay = ("op", "op.fire", key) in k.log.keys
            ev = k.append("op", "op.fire", {"seat": name, "why": why}, key=key, group=k.boxes[name]["cell"])
            if is_replay:
                return ev
            k.bump_session(name, state="fired")
            apply_live_op(k, ev)
        if launcher is not None and (p := launcher.procs.pop(name, None)):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
        return ev
    # verb == "budget"
    node, budget = req.get("node", "run"), req.get("budget")
    if type(node) is not str or type(budget) is not dict:
        raise Refusal("bad_schema", "op.budget requires node and budget dict")
    clean_b = {}
    for ax, val in budget.items():
        if ax not in ("usd", "tokens", "checks", "ticks") or isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise Refusal("bad_schema", f"invalid budget axis {ax}={val!r}")
        clean_b[ax] = float(val) if ax == "usd" else int(val)
    with k.lock:
        is_replay = ("op", "op.budget", key) in k.log.keys
        ev = k.append("op", "op.budget", {"node": node, "budget": clean_b}, key=key)
        if not is_replay:
            apply_live_op(k, ev)
        return ev


def serve_run(folder: Path):
    from swarmory.kernel.kernel import Kernel
    k = Kernel(folder.resolve())
    replay_live_ops(k)
    pub = Server(("127.0.0.1", 0), Handler)
    pub.kernel, pub.internal = k, False
    pub.trace_sink = make_trace_sink(k.folder, k.boot.get("trace_sink"))
    launcher = Launcher(k)
    pub.launcher = launcher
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
            launcher.supervise()
    finally:
        pub.shutdown()
        internal.shutdown()
        if hasattr(pub.trace_sink, "close"):
            pub.trace_sink.close()
        for p in (link, target):
            if p.exists() or p.is_symlink():
                p.unlink()
        if sock_dir is not None:
            shutil.rmtree(sock_dir, ignore_errors=True)
        k.close()


if __name__ == "__main__":
    serve_run(Path(sys.argv[1]))

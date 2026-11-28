"""Trusted Model Gateway: route-agnostic dispatcher over native Routes, atomic /internal/hold, outage pause."""
import argparse
import http.client
import json
import math
import os
import re
import secrets
import socket
import socketserver
import threading
import time
import zlib
from collections import deque
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from swarmory.gateway_routes import resolve_route
from swarmory.pricing import BUCKETS, estimate_usd, is_model_snapshot, strip_provider

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
DAY = 24 * 3600
MAX_BODY = 32 << 20
RATE_WINDOW, RATE_LIMIT = 60.0, 30
HOP_RESP = frozenset({"connection", "transfer-encoding", "keep-alive", "proxy-connection", "te", "upgrade", "content-length"})


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 30.0):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = str(sock_path)

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._sock_path)
        self.sock = s


def unix_json(sock_path: str, method: str, path: str, auth: str, body: dict = None, timeout: float = 15.0) -> tuple[int, dict]:
    conn = UnixHTTPConnection(sock_path, timeout=timeout)
    try:
        data = json.dumps(body).encode() if body is not None else b""
        hdrs = {"Authorization": f"Bearer {auth}", "Content-Type": "application/json", "Content-Length": str(len(data))}
        conn.request(method, path, body=data if method == "POST" else None, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"error": raw.decode(errors="replace")}
        return resp.status, parsed
    finally:
        conn.close()


def plain(body: bytes, encoding: str) -> bytes:
    if encoding.strip().lower() in ("gzip", "x-gzip", "deflate"):
        try:
            return zlib.decompress(body, 47)
        except zlib.error:
            pass
    return body


def busy(status: int) -> bool:
    return status == 429 or status >= 500


def retry_delay(resp, body: bytes, default_s: float = 60.0) -> float:
    after = (resp.getheader("retry-after") or "").strip() if resp is not None else ""
    try:
        wait = float(after)
    except ValueError:
        try:
            wait = parsedate_to_datetime(after).timestamp() - time.time()
        except (TypeError, ValueError):
            if m := re.search(rb'"(retryDelay|resets_in_seconds|resets_at)"\s*:\s*"?(\d+(?:\.\d+)?)s?"?\s*[,}\]]', body):
                wait = float(m[2]) - (time.time() if m[1] == b"resets_at" else 0.0)
            else:
                wait = default_s
    return min(max(1.0, wait), DAY) if math.isfinite(wait) else default_s


def send_json(h, status: int, obj: dict):
    data = json.dumps(obj).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


def _read_gateway_body(h, max_body: int) -> tuple[int, str, bytes]:
    te = (h.headers.get("Transfer-Encoding") or "").strip()
    cl_hdr = h.headers.get("Content-Length")
    if te and cl_hdr is not None:
        return 400, "ambiguous Content-Length and Transfer-Encoding", b""
    if te:
        if te.lower() != "chunked":
            return 400, "unsupported Transfer-Encoding", b""
        out = bytearray()
        while True:
            sz_line = h.rfile.readline(1024)
            if not sz_line or not sz_line.endswith(b"\r\n"):
                return 400, "truncated chunk", b""
            tok = sz_line[:-2].split(b";", 1)[0].strip()
            if not tok or len(tok) > 8 or not all(c in b"0123456789abcdefABCDEF" for c in tok):
                return 400, "invalid chunk size", b""
            n = int(tok, 16)
            if n == 0:
                if h.rfile.readline(1024) != b"\r\n":
                    return 400, "chunked trailers not allowed", b""
                return 200, "", bytes(out)
            if len(out) + n > max_body:
                return 413, "request exceeds 32 MB", b""
            chunk = h.rfile.read(n)
            term = h.rfile.read(2)
            if len(chunk) != n or term != b"\r\n":
                return 400, "malformed chunk", b""
            out += chunk
    raw_cl = (cl_hdr or "0").strip()
    if not raw_cl.isascii() or not raw_cl.isdigit():
        return 411, "Content-Length required", b""
    cl = int(raw_cl)
    if cl > max_body:
        return 413, "request exceeds 32 MB", b""
    return 200, "", (h.rfile.read(cl) if cl else b"")


def relay(fn) -> bool:
    try:
        fn()
        return True
    except OSError:
        return False


class Gateway:
    def __init__(self, env: dict = None, runs: dict = None, default_run: str = None,
                 subscription: bool = False, upstream_timeout: float = 900.0,
                 charge_retries: int = 30, outage_base_s: float = 60.0,
                 runs_dir: str = None, gw_auth_file: str = None):
        self.env = dict(os.environ if env is None else env)
        self.runs: dict[str, tuple[str, str]] = dict(runs or {})
        self.default_run = default_run
        self.subscription = subscription
        self.upstream_timeout = upstream_timeout
        self.charge_retries = charge_retries
        self.outage_base_s = outage_base_s
        self.runs_dir = Path(runs_dir) if runs_dir else None
        self.gw_auth_file = Path(gw_auth_file) if gw_auth_file else (
            Path(self.env["SWARMORY_GW_AUTH_FILE"]) if self.env.get("SWARMORY_GW_AUTH_FILE") else None
        )
        self.lock = threading.Lock()
        self.boot_cache: dict[str, dict] = {}
        self.streak: dict[str, int] = {}
        self.rate_hist: dict[str, deque] = {}
        self.avg_usd: dict[str, tuple[float, int]] = {}

    @property
    def upstream(self) -> str:
        return (self.env.get("SWARMORY_PROXY_ANTHROPIC") or "https://api.anthropic.com").rstrip("/")

    @upstream.setter
    def upstream(self, value: str):
        self.env["SWARMORY_PROXY_ANTHROPIC"] = value

    def register_run(self, run_id: str, internal_sock: str, gw_auth: str):
        with self.lock:
            self.runs[run_id] = (str(internal_sock), gw_auth)

    def _run_target(self, run_id: str) -> tuple[str, str] | None:
        if not run_id or not RUN_ID_RE.match(run_id):
            return None
        with self.lock:
            if run_id in self.runs:
                return self.runs[run_id]
        if self.runs_dir is not None and self.gw_auth_file is not None and self.gw_auth_file.is_file():
            sock = self.runs_dir / run_id / "internal.sock"
            if sock.exists() or sock.is_symlink():
                return str(sock), self.gw_auth_file.read_text().strip()
        return None

    def boot_run(self, run_id: str) -> dict:
        target = self._run_target(run_id)
        if not target:
            raise LookupError(f"unknown run {run_id!r}")
        sock, auth = target
        code, data = unix_json(sock, "POST", "/internal/boot", auth, {"gw_pid": os.getpid()})
        if code != 200:
            raise RuntimeError(f"internal boot failed ({code}): {data}")
        with self.lock:
            self.boot_cache[run_id] = data
        return data

    def _boot_info(self, run_id: str) -> dict:
        with self.lock:
            if run_id in self.boot_cache:
                return self.boot_cache[run_id]
        return self.boot_run(run_id)

    def _rate_ok(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.rate_hist.setdefault(key, deque())
            while q and now - q[0] > RATE_WINDOW:
                q.popleft()
            if len(q) >= RATE_LIMIT:
                return False
            q.append(now)
            return True

    def _post_charge(self, sock: str, auth: str, payload: dict, run_id: str = None):
        for attempt in range(max(1, self.charge_retries)):
            try:
                code, resp = unix_json(sock, "POST", "/internal/charge", auth, payload, timeout=10.0)
                if code == 200:
                    usd = (resp.get("body") or {}).get("usd") if isinstance(resp, dict) else None
                    if run_id and isinstance(usd, (int, float)) and usd > 0:
                        with self.lock:
                            tot_u, tot_n = self.avg_usd.get(run_id, (0.0, 0))
                            self.avg_usd[run_id] = (tot_u + float(usd), tot_n + 1)
                    return True
            except OSError:
                pass
            time.sleep(min(0.05 * (2 ** min(attempt, 6)), 1.0))
        return False

    def _post_pause(self, sock: str, auth: str, seat: str, why: str, wait_s: float, call_id: str):
        payload = {"seat": seat, "why": why, "until_wall": round(time.time() + wait_s, 3),
                   "release_call": call_id, "key": f"p-{call_id}"}
        try:
            unix_json(sock, "POST", "/internal/pause", auth, payload, timeout=10.0)
        except OSError:
            pass

    def _extract_token(self, h) -> str:
        auth = h.headers.get("Authorization") or ""
        return (h.headers.get("x-api-key") or h.headers.get("x-goog-api-key")
                or (auth[7:] if auth.startswith("Bearer ") else "")).strip()

    def _canonical_hold_model(self, boot: dict, seat_hint: str, route_name: str, asked: str) -> str:
        # Multi-provider harnesses send bare model on route, and CLIs may send a strict dated/versioned snapshot.
        for s in boot.get("seats") or ():
            if s.get("name") == seat_hint and (cfg := s.get("model")):
                if cfg in (asked, f"{route_name}/{asked}", f"gemini/{asked}") or is_model_snapshot(asked, cfg):
                    return cfg
        return asked

    def handle(self, h):
        raw_path, _, query = h.path.partition("?")
        run_id = (h.headers.get("X-Swarmory-Run") or self.default_run or "").strip()
        target = self._run_target(run_id)
        if not target:
            return send_json(h, 404, {"error": "unknown run"})
        sock, auth = target
        resolved = resolve_route(h.command, raw_path)
        if not resolved:
            return send_json(h, 404, {"error": f"gateway does not serve {h.command} {raw_path}"})
        route, model_call, route_key, subpath, path_model = resolved
        bcode, berr, body = _read_gateway_body(h, MAX_BODY)
        if bcode != 200:
            return send_json(h, bcode, route.error_body(bcode, berr))
        token = self._extract_token(h)
        if not token:
            return send_json(h, 401, route.error_body(401, "missing gateway token"))
        try:
            boot = self._boot_info(run_id)
        except Exception as e:
            return send_json(h, 503, route.error_body(503, f"kernel unavailable: {e}"))

        if not model_call:
            code, info = unix_json(sock, "POST", "/internal/hold", auth,
                                   {"gw_token": token, "call": f"chk-{secrets.token_hex(6)}", "est": 0, "check_only": True})
            if code != 200:
                return send_json(h, 403 if code == 403 else code, route.error_body(code, info.get("error", "unauthorized")))
            seat = info["seat"]
            if not self._rate_ok(f"{run_id}:{seat}:{route_key}"):
                return send_json(h, 429, route.error_body(429, "non-model route rate limit exceeded"))
            if route_key.endswith("/models"):
                models = [strip_provider(info["model"])] if info.get("model") else sorted(boot.get("prices", {}))
                return send_json(h, 200, route.static_models(models))
            return send_json(h, 200, {"input_tokens": max(1, len(body) // 4), "totalTokens": max(1, len(body) // 4)})

        try:
            req = json.loads(body) if body else None
        except (ValueError, RecursionError):
            req = None
        if not isinstance(req, dict):
            return send_json(h, 400, route.error_body(400, "JSON object body required"))
        asked = (req.get("model") if isinstance(req.get("model"), str) else "") or (path_model or "")
        if not asked:
            return send_json(h, 400, route.error_body(400, "model is required"))
        seat_hint = token.rsplit(".", 2)[0] if "." in token else ""
        seat_info = next((s for s in (boot.get("seats") or ()) if s.get("name") == seat_hint), {})
        use_sub = self.subscription and seat_info.get("harness") in ("claude-code", "codex", None)
        signed = route.signin(self.env, use_sub)
        if not signed:
            what = route.login_var if use_sub else route.env_key
            return send_json(h, 503, route.error_body(503, f"gateway holds no {route.name} credential ({what})"))
        sign_fn, base_url, expires = signed
        if expires is not None and expires < time.time():
            return send_json(h, 503, route.error_body(503, f"{route.name} subscription login expired"))

        hold_model = self._canonical_hold_model(boot, seat_hint, route.name, asked)
        call_id = f"c-{secrets.token_hex(8)}"
        with self.lock:
            tot_u, tot_n = self.avg_usd.get(run_id, (0.0, 0))
        est = estimate_usd(boot.get("prices", {}), hold_model, len(body), (tot_u / tot_n) if tot_n else 0.0)
        try:
            code, hold = unix_json(sock, "POST", "/internal/hold", auth,
                                   {"gw_token": token, "call": call_id, "est": est, "gw_pid": os.getpid(), "model": hold_model})
        except OSError as e:
            return send_json(h, 503, route.error_body(503, f"kernel hold failed: {e}"))
        if code != 200:
            err_code = 429 if code == 402 else (403 if code == 403 else code)
            return send_json(h, err_code, route.error_body(err_code, hold.get("error", "hold refused")))

        seat, sealed = hold["seat"], bool(hold.get("sealed", boot.get("sealed")))
        out_body, up_headers, up_path = route.forward(route_key, req, dict(h.headers.items()), subpath, query, sealed, sign_fn)
        up = urlsplit(base_url)
        conn_cls = http.client.HTTPConnection if up.scheme == "http" else http.client.HTTPSConnection
        conn = conn_cls(up.hostname, up.port, timeout=self.upstream_timeout)
        t0, status, seen, stream_err, settled = time.monotonic(), None, bytearray(), None, False
        try:
            try:
                conn.request(h.command, up.path.rstrip("/") + "/" + up_path.lstrip("/"), out_body, up_headers)
                resp = conn.getresponse()
                status = resp.status
                h.close_connection = True
                h.send_response(status)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_RESP:
                        h.send_header(k, v)
                h.send_header("Connection", "close")
                caller = relay(h.end_headers)
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        if resp.length not in (None, 0):
                            stream_err = http.client.IncompleteRead(bytes(seen), resp.length)
                        break
                    seen += chunk
                    caller = caller and relay(lambda: (h.wfile.write(chunk), h.wfile.flush()))
            except (OSError, http.client.HTTPException) as e:
                stream_err = e
                if status is None:
                    with self.lock:
                        streak = self.streak.get(seat, 0)
                        self.streak[seat] = streak + 1
                    wait_s = min(self.outage_base_s * (2 ** streak), 3600.0)
                    self._post_pause(sock, auth, seat, "outage", wait_s, call_id)
                    settled = True
                    return send_json(h, 502, route.error_body(502, f"upstream unreachable: {e}"))
            finally:
                conn.close()
            ms = int((time.monotonic() - t0) * 1000)
            decoded = plain(bytes(seen), resp.getheader("Content-Encoding") or "")
            if busy(status):
                with self.lock:
                    streak = self.streak.get(seat, 0)
                    self.streak[seat] = streak + 1
                base_wait = retry_delay(resp, decoded, self.outage_base_s)
                wait_s = max(base_wait, min(self.outage_base_s * (2 ** streak), 3600.0) if streak else 0.0)
                self._post_pause(sock, auth, seat, "rate_limit" if status == 429 else "outage", wait_s, call_id)
                settled = True
                return
            if not 200 <= status < 300:
                self._post_charge(sock, auth, {"call": call_id, "seat": seat, "model": hold_model, "aborted": True, "ms": ms})
                settled = True
                return
            resp_model, used = route.usage(decoded)
            if stream_err is None:
                with self.lock:
                    self.streak[seat] = 0
            self._post_charge(sock, auth, {
                "call": call_id, "seat": seat, "model": resp_model or hold_model, "asked_model": hold_model,
                **{k: used[k] for k in BUCKETS}, "ms": ms, "incomplete": stream_err is not None,
            }, run_id=run_id)
            settled = True
        finally:
            if not settled:
                ms = int((time.monotonic() - t0) * 1000)
                if status is None:
                    self._post_charge(sock, auth, {"call": call_id, "seat": seat, "model": hold_model, "aborted": True, "ms": ms})
                else:
                    self._post_charge(sock, auth, {
                        "call": call_id, "seat": seat, "model": hold_model, "asked_model": hold_model,
                        **dict.fromkeys(BUCKETS, 0), "ms": ms, "incomplete": True,
                    })


class _GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, *args):
        return None

    def address_string(self):
        return self.client_address[0] if isinstance(self.client_address, tuple) else "unix"

    def do_GET(self):
        self.server.gateway.handle(self)

    def do_POST(self):
        self.server.gateway.handle(self)


class GatewayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


class GatewayUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 256


def start_gateway_server(gateway: Gateway, socket_path: Path = None, host: str = "127.0.0.1", port: int = 0):
    if socket_path is not None:
        sp = Path(socket_path)
        sp.parent.mkdir(parents=True, exist_ok=True)
        if sp.exists() or sp.is_symlink():
            sp.unlink()
        old_umask = os.umask(0o111)
        try:
            srv = GatewayUnixServer(str(sp), _GatewayHandler)
            os.chmod(sp, 0o666)
        finally:
            os.umask(old_umask)
    else:
        srv = GatewayHTTPServer((host, port), _GatewayHandler)
    srv.gateway = gateway
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t


def main(argv=None):
    ap = argparse.ArgumentParser(prog="swarmory.gateway")
    ap.add_argument("--socket", help="Unix domain socket path to listen on")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--run", dest="run_id", help="Single run id")
    ap.add_argument("--internal-sock", help="Kernel internal.sock for --run")
    ap.add_argument("--runs-dir", help="Directory containing <run>/internal.sock")
    ap.add_argument("--gw-auth-file", help="Path to 0640 GwAuth file")
    ap.add_argument("--subscription", action="store_true")
    ns = ap.parse_args(argv)
    runs = {}
    if ns.run_id and ns.internal_sock and ns.gw_auth_file:
        runs[ns.run_id] = (ns.internal_sock, Path(ns.gw_auth_file).read_text().strip())
    gw = Gateway(runs=runs, default_run=ns.run_id, subscription=ns.subscription,
                 runs_dir=ns.runs_dir, gw_auth_file=ns.gw_auth_file)
    if ns.run_id:
        gw.boot_run(ns.run_id)
    srv, _ = start_gateway_server(gw, Path(ns.socket) if ns.socket else None, ns.host, ns.port)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()

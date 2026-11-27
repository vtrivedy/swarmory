"""Trusted Model Gateway: sole key/OAuth boundary, atomic /internal/hold, 5-bucket usage, outage pause."""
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

from swarmory.harness.claude_code import ClaudeCode
from swarmory.pricing import BUCKETS, estimate_usd

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
DAY = 24 * 3600
MAX_BODY = 32 << 20
RATE_WINDOW, RATE_LIMIT = 60.0, 30
ALLOWED_HEADERS = frozenset({"content-type", "anthropic-version", "anthropic-beta"})
SAFE_SEALED_BETAS = frozenset({
    "prompt-caching-2024-07-31", "extended-cache-ttl-2025-04-11", "interleaved-thinking-2025-05-14",
    "context-1m-2025-08-07", "fine-grained-tool-streaming-2025-05-14", "output-128k-2025-02-19",
})
HOP_RESP = frozenset({"connection", "transfer-encoding", "keep-alive", "proxy-connection", "te", "upgrade", "content-length"})
ALLOWED_FIELDS = frozenset({
    "model", "messages", "system", "max_tokens", "stream", "temperature", "top_p", "top_k",
    "stop_sequences", "tools", "tool_choice", "thinking", "output_config", "metadata",
})
SEALED_TOOL_PREFIXES = ("web_search", "web_fetch", "mcp")
ROUTES = {
    ("POST", "v1/messages"): True,
    ("POST", "v1/messages/count_tokens"): False,
    ("GET", "v1/models"): False,
}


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


def parse_anthropic_usage(body: bytes) -> tuple[str, dict]:
    try:
        parsed = json.loads(body)
        events = parsed if isinstance(parsed, list) else [parsed]
    except (ValueError, RecursionError):
        events = []
        for line in (x[5:] for x in body.splitlines() if x.startswith(b"data:")):
            try:
                events.append(json.loads(line))
            except (ValueError, RecursionError):
                pass
    model = ""
    raw_in = raw_cached = raw_cc = raw_1h = raw_out = 0
    for e in events:
        if not isinstance(e, dict):
            continue
        r = e.get("message") if isinstance(e.get("message"), dict) else e
        model = r.get("model") or model
        u = r.get("usage") or e.get("usage") or {}
        if not isinstance(u, dict):
            continue
        split = u.get("cache_creation")
        if isinstance(split, dict) and split.get("ephemeral_1h_input_tokens"):
            raw_1h = max(raw_1h, int(split["ephemeral_1h_input_tokens"]))
        raw_in = max(raw_in, int(u.get("input_tokens") or 0))
        raw_cached = max(raw_cached, int(u.get("cache_read_input_tokens") or 0))
        raw_cc = max(raw_cc, int(u.get("cache_creation_input_tokens") or 0))
        raw_out = max(raw_out, int(u.get("output_tokens") or 0))
    written_5m = max(0, raw_cc - raw_1h) if raw_cc else 0
    return model, {"input": raw_in, "cached": raw_cached, "written": written_5m, "written_1h": raw_1h, "output": raw_out}


def sanitize_request(req: dict, sealed: bool) -> dict:
    out = {k: v for k, v in req.items() if k in ALLOWED_FIELDS}
    if sealed and isinstance(out.get("tools"), list):
        kept = []
        for t in out["tools"]:
            if not isinstance(t, dict):
                continue
            ttype, tname = str(t.get("type") or "").lower(), str(t.get("name") or "").lower()
            if ttype.startswith(SEALED_TOOL_PREFIXES) or tname.startswith(SEALED_TOOL_PREFIXES):
                continue
            kept.append(t)
        out["tools"] = kept
    return out


def send_error(h, status: int, message: str):
    data = json.dumps({"type": "error", "error": {"type": "proxy_error", "message": message}}).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


def relay(fn) -> bool:
    try:
        fn()
        return True
    except OSError:
        return False


class Gateway:
    def __init__(self, env: dict = None, runs: dict = None, default_run: str = None,
                 subscription: bool = False, upstream_timeout: float = 900.0,
                 charge_retries: int = 30, outage_base_s: float = 60.0):
        self.env = dict(os.environ if env is None else env)
        self.runs: dict[str, tuple[str, str]] = dict(runs or {})
        self.default_run = default_run
        self.subscription = subscription
        self.upstream_timeout = upstream_timeout
        self.charge_retries = charge_retries
        self.outage_base_s = outage_base_s
        self.upstream = (self.env.get("SWARMORY_PROXY_ANTHROPIC") or "https://api.anthropic.com").rstrip("/")
        self.api_key = self.env.get("ANTHROPIC_API_KEY") or ""
        oauth = self.env.get("CLAUDE_CODE_OAUTH_TOKEN") or ""
        self.login = ClaudeCode().signin(oauth) if (subscription and oauth) else None
        self.lock = threading.Lock()
        self.boot_cache: dict[str, dict] = {}
        self.streak: dict[str, int] = {}
        self.rate_hist: dict[str, deque] = {}
        self.avg_usd: dict[str, tuple[float, int]] = {}

    def register_run(self, run_id: str, internal_sock: str, gw_auth: str):
        with self.lock:
            self.runs[run_id] = (str(internal_sock), gw_auth)

    def _run_target(self, run_id: str) -> tuple[str, str] | None:
        if not run_id or not RUN_ID_RE.match(run_id):
            return None
        with self.lock:
            return self.runs.get(run_id)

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

    def handle(self, h):
        raw_path, _, query = h.path.partition("?")
        run_id = (h.headers.get("X-Swarmory-Run") or self.default_run or "").strip()
        target = self._run_target(run_id)
        if not target:
            return send_error(h, 404, "unknown run")
        sock, auth = target
        route = raw_path.strip("/")
        for prefix in ("model/", "anthropic/"):
            if route.startswith(prefix):
                route = route[len(prefix):]
        model_call = ROUTES.get((h.command, route))
        if model_call is None:
            return send_error(h, 404, f"gateway does not serve {h.command} /{route}")
        raw_cl = (h.headers.get("Content-Length") or "0").strip()
        if not raw_cl.isdigit() or h.headers.get("Transfer-Encoding"):
            return send_error(h, 411, "Content-Length required")
        cl = int(raw_cl)
        if cl > MAX_BODY:
            return send_error(h, 413, "request exceeds 32 MB")
        body = h.rfile.read(cl) if cl else b""
        token = (h.headers.get("x-api-key") or (h.headers.get("Authorization") or "").removeprefix("Bearer ")).strip()
        if not token:
            return send_error(h, 401, "missing gateway token")
        try:
            boot = self._boot_info(run_id)
        except Exception as e:
            return send_error(h, 503, f"kernel unavailable: {e}")

        if not model_call:
            code, info = unix_json(sock, "POST", "/internal/hold", auth,
                                   {"gw_token": token, "call": f"chk-{secrets.token_hex(6)}", "est": 0, "check_only": True})
            if code != 200:
                return send_error(h, 403 if code == 403 else code, info.get("error", "unauthorized"))
            seat = info["seat"]
            if not self._rate_ok(f"{run_id}:{seat}:{route}"):
                return send_error(h, 429, "non-model route rate limit exceeded")
            if route == "v1/models":
                models = [info["model"]] if info.get("model") else sorted(boot.get("prices", {}))
                payload = json.dumps({"data": [{"id": m, "type": "model"} for m in models]}).encode()
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(payload)))
                h.end_headers()
                h.wfile.write(payload)
                return
            payload = json.dumps({"input_tokens": max(1, len(body) // 4)}).encode()
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(payload)))
            h.end_headers()
            h.wfile.write(payload)
            return

        try:
            req = json.loads(body) if body else None
        except (ValueError, RecursionError):
            req = None
        if not isinstance(req, dict):
            return send_error(h, 400, "JSON object body required")
        asked = req.get("model") if isinstance(req.get("model"), str) else ""
        if not asked:
            return send_error(h, 400, "model is required")
        if self.subscription:
            if not self.login:
                return send_error(h, 503, "gateway holds no Anthropic subscription login")
            if self.login.expires and self.login.expires < time.time():
                return send_error(h, 503, "Anthropic subscription login expired")
        elif not self.api_key:
            return send_error(h, 503, "gateway holds no ANTHROPIC_API_KEY")

        call_id = f"c-{secrets.token_hex(8)}"
        with self.lock:
            tot_u, tot_n = self.avg_usd.get(run_id, (0.0, 0))
        est = estimate_usd(boot.get("prices", {}), asked, len(body), (tot_u / tot_n) if tot_n else 0.0)
        try:
            code, hold = unix_json(sock, "POST", "/internal/hold", auth,
                                   {"gw_token": token, "call": call_id, "est": est, "gw_pid": os.getpid(), "model": asked})
        except OSError as e:
            return send_error(h, 503, f"kernel hold failed: {e}")
        if code != 200:
            err_code = 429 if code == 402 else (403 if code == 403 else code)
            return send_error(h, err_code, hold.get("error", "hold refused"))
        seat, sealed = hold["seat"], bool(hold.get("sealed", boot.get("sealed")))
        clean_req = sanitize_request(req, sealed)
        out_body = json.dumps(clean_req).encode()
        up_headers = {k.lower(): v for k, v in h.headers.items() if k.lower() in ALLOWED_HEADERS}
        if sealed and "anthropic-beta" in up_headers:
            safe = [b.strip() for b in up_headers["anthropic-beta"].split(",") if b.strip() in SAFE_SEALED_BETAS]
            if safe:
                up_headers["anthropic-beta"] = ",".join(safe)
            else:
                up_headers.pop("anthropic-beta", None)
        up_headers["content-type"] = "application/json"
        up_headers["accept-encoding"] = "identity"
        up_path = route + (f"?{query}" if query else "")
        if self.subscription:
            up_headers, up_path = self.login.sign(up_headers, up_path)
        else:
            up_headers["x-api-key"] = self.api_key
        up = urlsplit(self.upstream)
        conn_cls = http.client.HTTPConnection if up.scheme == "http" else http.client.HTTPSConnection
        conn = conn_cls(up.hostname, up.port, timeout=self.upstream_timeout)
        t0, status, seen, stream_err, settled = time.monotonic(), None, bytearray(), None, False
        try:
            try:
                conn.request(h.command, up.path.rstrip("/") + "/" + up_path, out_body, up_headers)
                resp = conn.getresponse()
                status = resp.status
                h.send_response(status)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_RESP:
                        h.send_header(k, v)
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
                    return send_error(h, 502, f"upstream unreachable: {e}")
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
                self._post_charge(sock, auth, {"call": call_id, "seat": seat, "model": asked, "aborted": True, "ms": ms})
                settled = True
                return
            resp_model, used = parse_anthropic_usage(decoded)
            if stream_err is None:
                with self.lock:
                    self.streak[seat] = 0
            self._post_charge(sock, auth, {
                "call": call_id, "seat": seat, "model": resp_model or asked,
                **{k: used[k] for k in BUCKETS}, "ms": ms, "incomplete": stream_err is not None,
            }, run_id=run_id)
            settled = True
        finally:
            if not settled:
                ms = int((time.monotonic() - t0) * 1000)
                if status is None:
                    self._post_charge(sock, auth, {"call": call_id, "seat": seat, "model": asked, "aborted": True, "ms": ms})
                else:
                    self._post_charge(sock, auth, {
                        "call": call_id, "seat": seat, "model": asked,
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
        old_umask = os.umask(0o117)
        try:
            srv = GatewayUnixServer(str(sp), _GatewayHandler)
            os.chmod(sp, 0o660)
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
    ap.add_argument("--gw-auth-file", help="Path to 0640 GwAuth file for --run")
    ap.add_argument("--subscription", action="store_true")
    ns = ap.parse_args(argv)
    runs = {}
    if ns.run_id and ns.internal_sock and ns.gw_auth_file:
        runs[ns.run_id] = (ns.internal_sock, Path(ns.gw_auth_file).read_text().strip())
    gw = Gateway(runs=runs, default_run=ns.run_id, subscription=ns.subscription)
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

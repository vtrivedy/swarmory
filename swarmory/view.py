"""Pure-reader Viewer server: ViewToken read-only default, opt-in local OpToken --steer, strict CSP."""
import json
import os
import secrets
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from swarmory.launcher import _safe_trace_name, load_secrets
from swarmory.traces import make_trace_sink

HTML_PATH = Path(__file__).resolve().parent / "viewer" / "view.html"
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def seat_view(events: list[dict], seat: str) -> list[dict]:
    """Pure fold: reconstruct exact delivered facts and ordinals as seen by `seat` (embargoed facts absent)."""
    by_seq = {e["seq"]: e for e in events if "seq" in e}
    boot = next((e["body"] for e in events if e.get("kind") == "sys.boot"), {})
    grp = next((s.get("cell", "all") for s in boot.get("seats", ()) if s.get("name") == seat), "all")
    seq_to_ord, out = {}, []
    for e in events:
        if e.get("kind") != "sys.deliver" or e["body"].get("seat") != seat:
            continue
        for s in e["body"].get("seqs", ()):
            if s in seq_to_ord or s not in by_seq:
                continue
            seq_to_ord[s] = len(seq_to_ord) + 1
            f = by_seq[s]
            reason = ("self" if f["by"] == seat else "addressed" if f.get("to") == seat else
                      "group" if (f.get("to") == grp or f.get("group") == grp) else "ambient")
            body = ({k: v for k, v in f["body"].items() if k not in ("submit_seq", "spent", "seconds")}
                    if f["kind"] == "judge.verdict" else f["body"])
            out.append({"ordinal": seq_to_ord[s], "tick": f["tick"], "by": f["by"], "kind": f["kind"],
                        "on": seq_to_ord.get(f["on"]) if f.get("on") is not None else None,
                        "to": f.get("to"), "reason": reason, "body": body})
    return out


class ViewerState:
    def __init__(self, target: str | Path, steer: bool = False, view_token: str = None, op_token: str = None):
        s = str(target)
        self.steer, self.folder, self.live_url = bool(steer), None, None
        self.view_token, self.op_token = view_token or "", (op_token if steer else "")
        if s.startswith(("http://", "https://")):
            self.live_url = self.name = s.rstrip("/")
        else:
            self.folder = Path(s).resolve()
            self.name = self.folder.name
            if (boot_p := self.folder / "boot.json").is_file():
                boot = json.loads(boot_p.read_text())
                sdir = Path(boot["state_dir"]) if boot.get("state_dir") else None
                rid = boot.get("run_id") or self.folder.name
                rstate = (sdir / rid) if sdir is not None else (
                    Path(os.environ.get("SWARMORY_STATE_DIR") or Path.home() / ".swarmory" / "state") / rid
                )
                if rstate.is_dir():
                    try:
                        sec = load_secrets(rid, sdir)
                        self.view_token = self.view_token or sec["view"]
                        if self.steer and not self.op_token:
                            self.op_token = sec["op"]
                    except OSError:
                        pass
            if (url_p := self.folder / "url").is_file():
                self.live_url = url_p.read_text().strip().rstrip("/")
        if not self.view_token:
            self.view_token = os.environ.get("SWARMORY_VIEW_TOKEN", "")
        if self.steer and not self.op_token:
            self.op_token = os.environ.get("SWARMORY_OP_TOKEN", "")

    def _proxy(self, method: str, path: str, token: str, body: dict = None) -> tuple[int, dict | list]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.live_url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with OPENER.open(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get_log(self, after: int = 0) -> list:
        if self.live_url and self.view_token:
            try:
                code, data = self._proxy("GET", f"/log?after={after}", self.view_token)
                if code == 200 and isinstance(data, list):
                    return data
            except Exception:
                pass
        if self.folder and (lp := self.folder / "log.jsonl").is_file():
            return [json.loads(ln) for ln in lp.read_text().splitlines() if ln.strip()][after:]
        return []

    def get_status(self) -> dict:
        if self.live_url and self.view_token:
            try:
                code, data = self._proxy("GET", "/status", self.view_token)
                if code == 200 and isinstance(data, dict):
                    return data
            except Exception:
                pass
        evs = self.get_log(0)
        return {
            "ended": any(e.get("kind") == "sys.end" for e in evs),
            "tick": max((int(e.get("tick", 0)) for e in evs), default=0),
            "events": len(evs),
        }

    def get_traces(self, seat: str = None, turn: int | None = None, q: str | None = None, after: int = 0) -> dict:
        if seat is not None:
            seat = _safe_trace_name(seat)
        if self.live_url and self.view_token:
            try:
                qp = {}
                if seat:
                    qp["seat"] = seat
                if turn is not None:
                    qp["turn"] = str(turn)
                if q:
                    qp["q"] = q
                if after:
                    qp["after"] = str(after)
                url_path = f"/traces?{urlencode(qp)}" if qp else "/traces"
                code, data = self._proxy("GET", url_path, self.view_token)
                if code == 200 and isinstance(data, dict):
                    return data
            except Exception:
                pass
        if not self.folder:
            return {"seats": []} if seat is None else {"seat": seat, "files": {}, "entries": []}
        sink = make_trace_sink(self.folder)
        try:
            if seat is None:
                return {"seats": sink.list_seats()}
            return sink.query(seat, turn=turn, q=q, after=after)
        finally:
            if hasattr(sink, "close"):
                sink.close()

    def post_op(self, req: dict) -> tuple[int, dict]:
        if not self.steer or not self.op_token or not self.live_url:
            return 403, {"error": "steering disabled (restart viewer with --steer on a live local run)"}
        return self._proxy("POST", "/op", self.op_token, {**req, "key": req.get("key") or f"viewer:{secrets.token_hex(8)}"})


def _parse_opt_int(raw: str | None, allow_neg: bool = False) -> int | None:
    if raw is None or not raw.isascii() or len(raw) > 12:
        return None
    s = raw[1:] if (allow_neg and raw.startswith("-")) else raw
    return int(raw) if s.isdigit() else None


class _ViewHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return None

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        st: ViewerState = self.server.state
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            return self._send(200, HTML_PATH.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/meta":
            return self._json(200, {"run": st.name, "mode": "live" if st.live_url else "folder",
                                    "can_steer": bool(st.steer and st.op_token and st.live_url)})
        if path == "/api/status":
            return self._json(200, st.get_status())
        if path == "/api/log":
            raw_after = (parse_qs(query).get("after") or ["0"])[0]
            try:
                after = max(0, int(raw_after))
            except ValueError:
                return self._json(400, {"error": "invalid after"})
            return self._json(200, st.get_log(after))
        if path == "/api/traces" or path.startswith("/api/traces/"):
            qs = parse_qs(query)
            seat = path[len("/api/traces/"):] if path.startswith("/api/traces/") else (qs.get("seat") or [None])[0]
            q_turn = (qs.get("turn") or [None])[0]
            q_text = (qs.get("q") or [None])[0]
            q_after = (qs.get("after") or ["0"])[0]
            turn_i = _parse_opt_int(q_turn, allow_neg=True)
            after_i = _parse_opt_int(q_after, allow_neg=False) or 0
            try:
                return self._json(200, st.get_traces(seat=seat, turn=turn_i, q=q_text, after=after_i))
            except Exception as e:
                return self._json(400, {"error": str(e)})
        if path.startswith("/api/seat-view/"):
            seat = path[len("/api/seat-view/"):]
            return self._json(200, {"seat": seat, "facts": seat_view(st.get_log(0), seat)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        st: ViewerState = self.server.state
        if self.path != "/api/op":
            return self._json(404, {"error": "not found"})
        if not st.steer or not st.op_token:
            return self._json(403, {"error": "steering disabled"})
        if self.headers.get("X-Swarmory-Viewer") != "1":
            return self._json(403, {"error": "missing X-Swarmory-Viewer header"})
        port = self.server.server_address[1]
        origin = self.headers.get("Origin")
        if origin is not None and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
            return self._json(403, {"error": "disallowed Origin"})
        raw_cl = (self.headers.get("Content-Length") or "0").strip()
        if not raw_cl.isascii() or not raw_cl.isdigit():
            return self._json(400, {"error": "invalid Content-Length"})
        cl = int(raw_cl)
        if cl > 16384:
            return self._json(413, {"error": "body too large"})
        try:
            code, data = st.post_op(json.loads(self.rfile.read(cl) or b"{}"))
            return self._json(code, data)
        except Exception as e:
            return self._json(400, {"error": str(e)})


def create_viewer_server(target: str | Path, steer: bool = False, host: str = "127.0.0.1", port: int = 0,
                         view_token: str = None, op_token: str = None) -> ThreadingHTTPServer:
    if steer and host not in ("127.0.0.1", "localhost"):
        raise ValueError("steering viewer must bind strictly to 127.0.0.1")
    srv = ThreadingHTTPServer((host, port), _ViewHandler)
    srv.daemon_threads = True
    srv.state = ViewerState(target, steer=steer, view_token=view_token, op_token=op_token)
    return srv


def serve_viewer(target: str | Path, steer: bool = False, port: int = 8765,
                 view_token: str = None, op_token: str = None):
    srv = create_viewer_server(target, steer=steer, host="127.0.0.1", port=port,
                               view_token=view_token, op_token=op_token)
    mode = "steer-enabled (OpToken)" if srv.state.steer else "read-only (ViewToken)"
    print(f"Swarmory Viewer [{mode}]: http://127.0.0.1:{srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

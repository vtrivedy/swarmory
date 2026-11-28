"""Minimal zero-secret asyncio Front Router: /r/<run>/model/* -> gateway, /r/<run>/* -> public (never internal)."""
import argparse
import asyncio
import re
from urllib.parse import urlsplit

RUN_PATH_RE = re.compile(r"^/r/([A-Za-z0-9_-]{1,64})(/.*)?\Z")
CHUNK_HEX_RE = re.compile(rb"^[0-9a-fA-F]{1,8}\Z")
MAX_BODY = 32 << 20
HOP = frozenset({"connection", "keep-alive", "proxy-connection", "te", "upgrade"})
ALLOWED_METHODS = frozenset({"GET", "POST"})
ALLOWED_VERSIONS = frozenset({"HTTP/1.0", "HTTP/1.1"})


def _has_ctl(s: str) -> bool:
    return any(c in s for c in ("\r", "\n", "\x00"))


def _bad_path(path: str) -> bool:
    low = path.lower()
    if "//" in path or "\\" in path or _has_ctl(path) or "%2e" in low or "%2f" in low or "%5c" in low:
        return True
    return any(seg in (".", "..") for seg in path.split("/"))


async def _open_upstream(target: str):
    if target.startswith("unix:"):
        return await asyncio.open_unix_connection(target[5:])
    u = urlsplit(target)
    return await asyncio.open_connection(u.hostname, u.port or (443 if u.scheme == "https" else 80))


async def _send_err(writer: asyncio.StreamWriter, code: int, msg: str):
    body = f'{{"error":"{msg}"}}'.encode()
    writer.write(f"HTTP/1.1 {code} Error\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
    await writer.drain()


class FrontRouter:
    def __init__(self, gateway_target: str, public_targets: dict[str, str] = None, runs_sock_dir: str = None):
        self.gateway_target = gateway_target
        self.public_targets = dict(public_targets or {})
        self.runs_sock_dir = runs_sock_dir

    def _public_for(self, run_id: str) -> str | None:
        if run_id in self.public_targets:
            return self.public_targets[run_id]
        if self.runs_sock_dir:
            return f"unix:{self.runs_sock_dir.rstrip('/')}/{run_id}/public.sock"
        return None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        up_w = None
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
            if not req_line:
                return
            req_str = req_line.decode("latin-1")
            if req_str.endswith("\r\n"):
                req_str = req_str[:-2]
            elif req_str.endswith("\n"):
                req_str = req_str[:-1]
            if _has_ctl(req_str):
                return await _send_err(writer, 400, "invalid control character in request line")
            parts = req_str.split(" ")
            if len(parts) != 3:
                return await _send_err(writer, 400, "bad request line")
            method, raw_target, version = parts
            if method not in ALLOWED_METHODS:
                return await _send_err(writer, 405, "method not allowed")
            if version not in ALLOWED_VERSIONS:
                return await _send_err(writer, 400, "unsupported http version")
            headers = []
            cl, seen_cl, chunked = 0, False, False
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=30.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                if b":" not in line:
                    return await _send_err(writer, 400, "malformed header")
                hdr_str = line.decode("latin-1")
                hdr_str = hdr_str[:-2] if hdr_str.endswith("\r\n") else hdr_str.rstrip("\n")
                if _has_ctl(hdr_str):
                    return await _send_err(writer, 400, "invalid control character in header")
                k, _, v = hdr_str.partition(":")
                kl, vv = k.strip().lower(), v.strip()
                if kl == "content-length":
                    if seen_cl or not vv.isascii() or not vv.isdigit():
                        return await _send_err(writer, 400, "invalid content-length")
                    seen_cl = True
                    cl = int(vv)
                    if cl > MAX_BODY:
                        return await _send_err(writer, 413, "body too large")
                elif kl == "transfer-encoding":
                    if vv.lower() != "chunked":
                        return await _send_err(writer, 400, "unsupported transfer-encoding")
                    chunked = True
                if kl not in HOP and kl != "x-swarmory-run":
                    headers.append((k.strip(), vv))
            if seen_cl and chunked:
                return await _send_err(writer, 400, "ambiguous content-length and transfer-encoding")
            path, qsep, query = raw_target.partition("?")
            if _bad_path(path):
                return await _send_err(writer, 400, "invalid path")
            m = RUN_PATH_RE.match(path)
            if not m:
                return await _send_err(writer, 404, "not found")
            run_id, rest = m[1], (m[2] or "/")
            if rest.startswith("/internal/") or rest == "/internal":
                return await _send_err(writer, 404, "not found")
            if rest.startswith("/model/"):
                upstream, out_path = self.gateway_target, rest + (qsep + query if qsep else "")
                headers.append(("X-Swarmory-Run", run_id))
            else:
                upstream = self._public_for(run_id)
                if not upstream:
                    return await _send_err(writer, 404, "unknown run")
                out_path = rest + (qsep + query if qsep else "")
            headers.append(("Connection", "close"))
            try:
                up_r, up_w = await asyncio.wait_for(_open_upstream(upstream), timeout=15.0)
            except OSError:
                return await _send_err(writer, 502, "upstream unavailable")
            head = f"{method} {out_path} {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
            up_w.write(head.encode("latin-1"))
            await up_w.drain()
            if chunked:
                total = 0
                up_alive = True
                while True:
                    sz_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
                    if not sz_line or not sz_line.endswith(b"\r\n"):
                        return await _send_err(writer, 400, "truncated chunk")
                    sz_tok = sz_line[:-2].split(b";", 1)[0].strip()
                    if not CHUNK_HEX_RE.match(sz_tok):
                        return await _send_err(writer, 400, "invalid chunk size")
                    sz = int(sz_tok, 16)
                    if sz < 0 or total + sz > MAX_BODY:
                        return await _send_err(writer, 413, "body too large")
                    total += sz
                    if up_alive:
                        up_w.write(sz_line)
                    if sz:
                        data = await asyncio.wait_for(reader.readexactly(sz + 2), timeout=30.0)
                        if not data.endswith(b"\r\n"):
                            return await _send_err(writer, 400, "malformed chunk terminator")
                        if up_alive:
                            up_w.write(data)
                    else:
                        tr = await asyncio.wait_for(reader.readline(), timeout=30.0)
                        if tr != b"\r\n":
                            return await _send_err(writer, 400, "chunked trailers not allowed")
                        if up_alive:
                            up_w.write(tr)
                            try:
                                await up_w.drain()
                            except (BrokenPipeError, ConnectionResetError):
                                up_alive = False
                        break
                    if up_alive:
                        try:
                            await up_w.drain()
                        except (BrokenPipeError, ConnectionResetError):
                            up_alive = False
            elif cl:
                rem = cl
                up_alive = True
                while rem > 0:
                    chunk = await asyncio.wait_for(reader.read(min(65536, rem)), timeout=30.0)
                    if not chunk:
                        break
                    if up_alive:
                        try:
                            up_w.write(chunk)
                            await up_w.drain()
                        except (BrokenPipeError, ConnectionResetError):
                            up_alive = False
                    rem -= len(chunk)
            while True:
                try:
                    chunk = await up_r.read(65536)
                except ConnectionResetError:
                    break
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except Exception:
            pass
        finally:
            if up_w is not None:
                up_w.close()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def serve_front(host: str, port: int, router: FrontRouter):
    srv = await asyncio.start_server(router.handle, host, port)
    async with srv:
        await srv.serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="swarmory.front")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--gateway", required=True, help="unix:/path or http://host:port")
    ap.add_argument("--route", action="append", default=[], help="RUN_ID=unix:/path|http://host:port")
    ap.add_argument("--runs-dir", help="Directory containing <run>/public.sock")
    ns = ap.parse_args(argv)
    pub = dict(item.split("=", 1) for item in ns.route)
    asyncio.run(serve_front(ns.host, ns.port, FrontRouter(ns.gateway, pub, ns.runs_dir)))


if __name__ == "__main__":
    main()

"""Stdio shared by the operator and worker MCP servers. Depends on the standard library only."""
from __future__ import annotations

from collections.abc import Callable
import json
import signal
import sys
import threading
import time
from typing import Any

from swarmory import __version__
from swarmory.client import Refused
from swarmory.mcp_events import EXTENSION, FILTERS, SUBSCRIPTION, Feed, Page, descriptor, integer

VERSION = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOL = "io.modelcontextprotocol/protocolVersion"
INFO = {"name": "swarmory", "version": __version__}
MAX_STREAMS = 16
Send = Callable[[dict[str, Any]], None]


class ToolFailure(ValueError):
    """A failed operation with useful output, such as an exited child's log path."""

    def __init__(self, message: str, data: dict[str, Any]):
        super().__init__(message)
        self.data = data


def _check_arguments(tools: list[dict[str, Any]], name: str, args: dict[str, Any]) -> None:
    """Check top-level arguments before dispatch. Never coerce 'false' to permission."""
    schema = next((tool["inputSchema"] for tool in tools if tool["name"] == name), None)
    if schema is None:
        raise ValueError(f"unknown tool: {name!r}")
    props = schema.get("properties") or {}
    if missing := set(schema.get("required", ())) - args.keys():
        raise ValueError(f"missing arguments: {sorted(missing)}")
    if not schema.get("additionalProperties", False):
        if unknown := args.keys() - props.keys():
            raise ValueError(f"unknown arguments: {sorted(unknown)}")
    types = {"boolean": (bool,), "number": (int, float), "integer": (int,), "object": (dict,),
             "array": (list,), "string": (str,), "null": (type(None),)}
    for field, value in args.items():
        spec = props.get(field)
        if spec is None:
            continue
        expected = spec.get("type")
        if expected is not None and not any(type(value) in types[t] for t in ([expected] if isinstance(expected, str) else expected)):
            raise ValueError(f"argument {field} must have type {expected}")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError(f"invalid argument {field}, expected one of {spec['enum']}")


class MCPServer:
    """Tools work with both protocol generations. Events are negotiated by server/discover."""

    event_name: str
    tools: list[dict[str, Any]]

    def __init__(self) -> None:
        self._streams: dict[str | int, threading.Event] = {}
        self._lock = threading.Lock()

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def feed(self, arguments: dict[str, Any]) -> Feed:
        raise NotImplementedError

    def shutdown(self) -> None:
        with self._lock:
            for stop in self._streams.values():
                stop.set()
            self._streams.clear()

    def handle_request(self, req: dict[str, Any], send: Send | None = None) -> dict[str, Any] | None:
        rid, method = req.get("id"), req.get("method")
        params = req.get("params", {})

        def error(code: int, message: str, **data: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message, "data": data}}

        if rid is None:
            if method == "notifications/cancelled" and isinstance(params, dict):
                target = params.get("requestId")
                with self._lock:
                    if type(target) in (int, str) and (stop := self._streams.pop(target, None)):
                        stop.set()
            return None
        if type(rid) not in (int, str) or not isinstance(method, str) or req.get("jsonrpc") != "2.0":
            return error(-32600, "Invalid request")
        if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
            return error(-32602, "Invalid params")
        version = params.get("_meta", {}).get(PROTOCOL)
        if version is not None and version != VERSION:
            return error(-32022, "Unsupported protocol version", supported=[VERSION], requested=version)

        try:
            if method == "server/discover":
                result = {"supportedVersions": [VERSION], "capabilities": {"tools": {}, "extensions": {EXTENSION: {}}},
                          "_meta": {"io.modelcontextprotocol/serverInfo": INFO}}
            elif method == "initialize":
                client_version = params.get("protocolVersion")
                result = {"protocolVersion": client_version if client_version in LEGACY else LEGACY[0],
                          "capabilities": {"tools": {}}, "serverInfo": INFO}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools}
            elif method == "tools/call":
                name, args = params.get("name"), params.get("arguments", {})
                if not isinstance(name, str) or not isinstance(args, dict):
                    return error(-32602, "Expected a tool name and an arguments object")
                try:
                    _check_arguments(self.tools, name, args)
                    out = self.call_tool(name, args)
                    failed = False
                except Exception as exc:
                    failed = True
                    out = {"error": type(exc).__name__, "detail": str(exc)}
                    if isinstance(exc, Refused):
                        out.update(error=exc.error, status=exc.status)
                    if isinstance(exc, ToolFailure):
                        out.update(exc.data)
                result = {"isError": failed, "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]}
                if isinstance(out, dict):
                    result["structuredContent"] = out
            elif method == "events/list":
                result = {"events": [descriptor(self.event_name, operator=self.event_name == "swarmory.run")]}
            elif method in ("events/poll", "events/stream"):
                if params.get("name") != self.event_name:
                    return error(-32023, "NotFound", kind="event", name=params.get("name"))
                args = params.get("arguments", {})
                if not isinstance(args, dict):
                    return error(-32602, "Expected an arguments object")
                allowed = set(FILTERS)
                if self.event_name == "swarmory.run":
                    allowed.add("run")
                    if not isinstance(args.get("run"), str) or not args["run"]:
                        return error(-32602, "Expected a run directory")
                if set(args) - allowed:
                    return error(-32602, "Unknown event argument")
                feed = self.feed(args)
                if method == "events/poll":
                    result = feed.poll(params)
                else:
                    if send is None:
                        return error(-32026, "Unsupported", delivery="push")
                    heartbeat = max(250, min(60000, integer(params.get("heartbeatMs", 30000), "heartbeatMs", 1)))
                    page, stop = feed.resume(params), threading.Event()
                    with self._lock:
                        if rid in self._streams:
                            return error(-32600, "Duplicate request id")
                        if len(self._streams) >= MAX_STREAMS:
                            return error(-32025, "ResourceExhausted", limit="subscriptions", max=MAX_STREAMS)
                        self._streams[rid] = stop
                    threading.Thread(target=self._stream, args=(rid, feed, page, heartbeat, stop, send),
                                     daemon=True, name=f"events-{rid}").start()
                    return None
            else:
                return error(-32601, f"Method not found: {method}")
            if version or method == "server/discover" or method.startswith("events/"):
                result["resultType"] = "complete"
                if method in ("server/discover", "tools/list", "events/list"):
                    result.update(ttlMs=0, cacheScope="private")
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except (KeyError, TypeError, ValueError) as exc:
            return error(-32602, "InvalidParams", reason=str(exc))
        except FileNotFoundError:
            return error(-32023, "NotFound", kind="run")
        except (PermissionError, Refused):
            return error(-32024, "Forbidden")
        except Exception as exc:
            return error(-32603, "Internal error", reason=str(exc))

    def _stream(self, rid: str | int, feed: Feed, page: Page, heartbeat: int, stop: threading.Event, send: Send) -> None:
        meta = {SUBSCRIPTION: rid}
        last = 0.0

        def notify(kind: str, **payload: Any) -> None:
            nonlocal last
            if not stop.is_set():
                send({"jsonrpc": "2.0", "method": f"notifications/events/{kind}", "params": {**payload, "_meta": meta}})
                last = time.monotonic()

        try:
            initial = True
            while not stop.is_set():
                if initial:
                    notify("active", cursor=feed.cursor(page.start), truncated=page.truncated, heartbeatMs=heartbeat)
                    initial = False
                for event in page.events:
                    notify("event", cursor=feed.cursor(event["seq"]), **feed.occurrence(event))
                delay = heartbeat / 1000 - (time.monotonic() - last)
                if delay <= 0:
                    notify("heartbeat", cursor=feed.cursor(page.cursor))
                    delay = heartbeat / 1000
                if stop.wait(0 if page.more else min(0.25, delay)):
                    return
                try:
                    page = feed.page(page.cursor, 100, floor=page.floor if page.more else None)
                except (PermissionError, FileNotFoundError, Refused) as exc:
                    code, msg = (-32023, "NotFound") if isinstance(exc, FileNotFoundError) else (-32024, "Forbidden")
                    notify("terminated", error={"code": code, "message": msg})
                    if not stop.is_set():
                        send({"jsonrpc": "2.0", "id": rid, "result": {"resultType": "complete", "_meta": meta}})
                    return
                except Exception as exc:
                    notify("error", error={"code": -32603, "message": type(exc).__name__})
                    page = Page([], page.cursor, page.cursor, page.cursor)
        except (OSError, ValueError):
            return  # The pipe closed.
        finally:
            with self._lock:
                if self._streams.get(rid) is stop:
                    del self._streams[rid]


def _read_exact(stream: Any, n: int) -> bytes:
    chunks: list[bytes] = []
    rem = n
    while rem > 0:
        chunk = stream.read(rem)
        if not chunk:
            break
        chunks.append(chunk)
        rem -= len(chunk)
    return b"".join(chunks)


def _read_message(stream: Any) -> tuple[dict[str, Any] | None, str]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC from stdin."""
    while True:
        line = stream.readline()
        if not line:
            return None, "jsonl"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith((b"{", b"[")):
            return json.loads(stripped.decode("utf-8")), "jsonl"
        headers: dict[str, str] = {}
        cur = stripped
        while True:
            if b":" not in cur:
                raise ValueError(f"malformed header line: {cur!r}")
            k, v = cur.split(b":", 1)
            headers[k.strip().lower().decode("ascii", errors="replace")] = v.strip().decode("ascii", errors="replace")
            nxt = stream.readline()
            if not nxt or nxt in (b"\r\n", b"\n"):
                break
            cur = nxt.strip()
            if not cur:
                break
        if "content-length" not in headers:
            raise ValueError("missing Content-Length header")
        length = int(headers["content-length"])
        if length < 0:
            raise ValueError(f"invalid Content-Length: {length}")
        body = _read_exact(stream, length)
        if len(body) < length:
            return None, "lsp"
        return json.loads(body.decode("utf-8")), "lsp"


def _write_message(stream: Any, msg: dict[str, Any], mode: str) -> None:
    payload = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if mode == "lsp":
        stream.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
    else:
        stream.write(payload + b"\n")
    stream.flush()


def serve_stdio(server: MCPServer) -> int:
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    writer = threading.Lock()

    def emit(message: dict[str, Any], mode: str) -> None:
        with writer:
            _write_message(out, message, mode)

    def terminate(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, terminate)
    try:
        while True:
            try:
                req, mode = _read_message(inp)
            except (ValueError, UnicodeError) as exc:
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, "jsonl")
                continue
            if req is None:
                return 0
            if not isinstance(req, dict):
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}, mode)
                continue
            response = server.handle_request(req, lambda message, framing=mode: emit(message, framing))
            if response is not None:
                emit(response, mode)
    except BrokenPipeError:
        return 0
    finally:
        server.shutdown()
        for sig, handler in previous.items():
            signal.signal(sig, handler)

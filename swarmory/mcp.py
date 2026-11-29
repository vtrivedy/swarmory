"""Lean stdlib JSON-RPC 2.0 MCP server over stdio exposing Swarmory launch, live ops, inspection, and offline tools."""
from __future__ import annotations

import asyncio
import atexit
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen

from swarmory.cli import (
    build_status_report,
    git_apply_run,
    git_diff_run,
)
from swarmory.selftest import run_try_checks
from swarmory.tools import compare_runs, fork_run, why_event
from swarmory.viewer.server import ViewerState


def _read_live(run_dir: Path) -> dict[str, Any]:
    lf = Path(run_dir) / "live.json"
    if not lf.is_file():
        return {}
    try:
        return json.loads(lf.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def _op_post(url: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = UrlRequest(
        f"{url.rstrip('/')}/op",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=30.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"op refused ({exc.code}): {body}") from None
    except (URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"op server unreachable ({url}): {reason}") from None

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "swarmory", "version": "0.5.0"}


def _schema(props: dict[str, Any], required: list[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(required)}


TOOLS: list[dict[str, Any]] = [
    {"name": "swarmory_try", "description": "Run zero-spend offline smoke checks across chat, team (git.land), and eval (embargo + external extension).", "inputSchema": _schema({})},
    {
        "name": "swarmory_launch",
        "description": "Launch a local or Modal Swarmory run asynchronously and return run_id, run_dir, pid, and log_path.",
        "inputSchema": _schema({
            "repo": {"type": "string", "description": "Optional seed repository or folder path."},
            "team": {"type": "string", "description": "Team spec, e.g. 'claude-code:claude-haiku-4-5=2,codex:gpt-5.4-mini=2' or 'mock:mock=2'."},
            "design": {"type": "string", "description": "Optional path to design.toml (alternative to team/kit)."},
            "kit": {"type": "string", "enum": ["team", "chat", "eval"], "default": "team"},
            "goal": {"type": "string", "description": "Inline goal text or path to BRIEF.md."},
            "mission": {"type": "string", "description": "Optional path to mission directory (mission.toml)."},
            "sandbox": {"type": "string", "enum": ["local", "modal"], "default": "local"},
            "budget": {"type": "number", "description": "Optional USD spend cap."},
            "seconds": {"type": "number", "description": "Optional wall-clock timeout seconds."},
            "out": {"type": "string", "default": "./runs", "description": "Output parent directory for run folder."},
            "blind": {"type": "boolean", "default": False},
            "record_llm": {"type": "boolean", "default": False},
            "subscription": {"type": "boolean", "default": False},
            "upstream_proxy": {"type": "string"},
            "wait_ready_seconds": {"type": "number", "default": 4.0, "description": "Max seconds to wait for run folder & live.json."},
        }),
    },
    {"name": "swarmory_runs", "description": "List Swarmory runs inside a directory with status, spend, seats, and git lands.", "inputSchema": _schema({"out": {"type": "string", "default": "./runs"}, "limit": {"type": "integer", "default": 20}})},
    {"name": "swarmory_status", "description": "Get self-explaining health, spend, main git pulse, and per-seat state for a run.", "inputSchema": _schema({"run": {"type": "string"}}, ["run"])},
    {
        "name": "swarmory_inspect",
        "description": "Read-only inspection of a run: summary, events (with routing topics), commits, commit diff, FTS5 traces, chronological agent_trace, brief, or extension snapshot.",
        "inputSchema": _schema({
            "run": {"type": "string"},
            "what": {"type": "string", "enum": ["summary", "events", "commits", "commit", "traces", "agent_trace", "brief", "ext"], "default": "summary"},
            "after": {"type": "integer", "default": 0},
            "limit": {"type": "integer", "default": 100},
            "sha": {"type": "string"},
            "q": {"type": "string"},
            "seat": {"type": "string"},
            "kind": {"type": "string"},
            "ext": {"type": "string"},
        }, ["run"]),
    },
    {"name": "swarmory_steer", "description": "Send a live operator steer message to a running swarm.", "inputSchema": _schema({"run": {"type": "string"}, "text": {"type": "string"}, "to": {"type": "string"}}, ["run", "text"])},
    {"name": "swarmory_budget", "description": "Update live USD or token budget for run, group/<g>, or seat/<s>.", "inputSchema": _schema({"run": {"type": "string"}, "node": {"type": "string", "default": "run"}, "usd": {"type": "number"}, "tokens": {"type": "number"}}, ["run"])},
    {"name": "swarmory_seat", "description": "Add, restart, or remove a seat in a live run.", "inputSchema": _schema({"run": {"type": "string"}, "action": {"type": "string", "enum": ["add", "restart", "remove"]}, "name": {"type": "string"}, "group": {"type": "string", "default": "all"}, "harness": {"type": "string"}, "model": {"type": "string"}, "reset_to": {"type": "string", "description": "Optional git ref/SHA to reset workspace to on restart."}, "fresh_session": {"type": "boolean", "default": False, "description": "Start a fresh harness session on restart."}}, ["run", "action", "name"])},
    {"name": "swarmory_stop", "description": "Gracefully stop a live run.", "inputSchema": _schema({"run": {"type": "string"}, "why": {"type": "string", "default": "mcp_operator"}}, ["run"])},
    {"name": "swarmory_diff", "description": "Inspect landed git diff for a run branch.", "inputSchema": _schema({"run": {"type": "string"}, "branch": {"type": "string", "default": "main"}, "stat": {"type": "boolean", "default": True}}, ["run"])},
    {"name": "swarmory_apply", "description": "Apply (or dry-run check) a run's landed git diff onto a target repository.", "inputSchema": _schema({"run": {"type": "string"}, "to": {"type": "string"}, "branch": {"type": "string", "default": "main"}, "check_only": {"type": "boolean", "default": False}}, ["run", "to"])},
    {"name": "swarmory_why", "description": "Explain why a seat waited, stopped, or was refused.", "inputSchema": _schema({"run": {"type": "string"}, "seat": {"type": "string"}, "seq": {"type": "integer", "description": "Optional specific event sequence number to explain."}}, ["run", "seat"])},
    {"name": "swarmory_fork", "description": "Create a deterministic fork of a run at an event sequence number.", "inputSchema": _schema({"run": {"type": "string"}, "seq": {"type": "integer"}, "out": {"type": "string", "default": "./forks"}}, ["run", "seq"])},
    {"name": "swarmory_compare", "description": "Compare two runs at equal USD budget.", "inputSchema": _schema({"run_a": {"type": "string"}, "run_b": {"type": "string"}, "budget_usd": {"type": "number"}}, ["run_a", "run_b"])},
]


class SwarmoryMCPServer:
    """Stateless-plus-process-table MCP server wrapping Swarmory CLI & read-only ViewerState."""

    def __init__(self) -> None:
        self._procs: list[subprocess.Popen[Any]] = []

    def _reap_finished(self) -> None:
        alive: list[subprocess.Popen[Any]] = []
        for p in self._procs:
            if p.poll() is None:
                alive.append(p)
        self._procs = alive

    def shutdown(self, timeout: float = 2.5) -> None:
        """Terminate and reap all child subprocesses launched by this MCP server."""
        procs = list(self._procs)
        self._procs.clear()
        running: list[subprocess.Popen[Any]] = []
        for p in procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
                running.append(p)
        deadline = time.monotonic() + max(0.2, float(timeout))
        for p in running:
            rem = max(0.0, deadline - time.monotonic())
            try:
                p.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except OSError:
                    pass
                try:
                    p.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass

    def _resolve_live_op(self, run: str) -> tuple[str, str]:
        live = _read_live(Path(run))
        url, token = str(live.get("url") or live.get("server_url") or "").strip(), str(live.get("op_token") or "").strip()
        if not url or not token:
            raise ValueError(f"no live server metadata in {Path(run) / 'live.json'}")
        return url, token

    def call_tool(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        a = dict(args or {})
        if name == "swarmory_try":
            return asyncio.run(run_try_checks())
        if name == "swarmory_launch":
            return self._launch(a)
        if name == "swarmory_runs":
            return self._list_runs(Path(a.get("out") or "./runs"), int(a.get("limit") or 20))
        if name == "swarmory_status":
            return build_status_report(Path(a["run"]))
        if name == "swarmory_inspect":
            return self._inspect(a)
        if name == "swarmory_steer":
            url, tok = self._resolve_live_op(a["run"])
            return _op_post(url, tok, {"verb": "steer", "key": f"steer-{secrets.token_hex(4)}", "text": str(a["text"]), "to": a.get("to")})
        if name == "swarmory_budget":
            url, tok = self._resolve_live_op(a["run"])
            lims = {k: float(a[k]) for k in ("usd", "tokens") if a.get(k) is not None}
            if not lims:
                raise ValueError("specify usd and/or tokens")
            return _op_post(url, tok, {"verb": "budget", "key": f"budget-{secrets.token_hex(4)}", "node": str(a.get("node") or "run"), "limits": lims})
        if name == "swarmory_seat":
            url, tok = self._resolve_live_op(a["run"])
            act, sname = str(a["action"]), str(a["name"])
            if act == "add":
                seat = {"name": sname, "group": str(a.get("group") or "all"), **{k: a[k] for k in ("harness", "model") if a.get(k)}}
                payload = {"verb": "add", "key": f"add-{sname}-{secrets.token_hex(3)}", "seat": seat}
            elif act == "remove":
                payload = {"verb": "remove", "key": f"rm-{sname}-{secrets.token_hex(3)}", "seat": sname}
            elif act == "restart":
                payload = {
                    "verb": "restart", "key": f"rs-{sname}-{secrets.token_hex(3)}", "seat": sname,
                    "reset_to": a.get("reset_to"), "fresh_session": bool(a.get("fresh_session", False)),
                }
            else:
                raise ValueError(f"unknown seat action: {act!r}")
            return _op_post(url, tok, payload)
        if name == "swarmory_stop":
            url, tok = self._resolve_live_op(a["run"])
            return _op_post(url, tok, {"verb": "stop", "key": f"stop-{secrets.token_hex(4)}", "why": str(a.get("why") or "mcp_operator")})
        if name == "swarmory_diff":
            txt = git_diff_run(Path(a["run"]), branch=str(a.get("branch") or "main"), stat=bool(a.get("stat", True)))
            return {"branch": str(a.get("branch") or "main"), "diff": txt[:131072], "truncated": len(txt) > 131072}
        if name == "swarmory_apply":
            patch = git_apply_run(Path(a["run"]), Path(a["to"]), branch=str(a.get("branch") or "main"), check_only=bool(a.get("check_only", False)))
            return {"ok": True, "applied_bytes": len(patch.encode("utf-8")), "check_only": bool(a.get("check_only", False))}
        if name == "swarmory_why":
            return why_event(Path(a["run"]), str(a["seat"]), seq=(int(a["seq"]) if a.get("seq") is not None else None))
        if name == "swarmory_fork":
            dest = fork_run(Path(a["run"]), int(a["seq"]), Path(a.get("out") or "./forks"))
            return {"fork_dir": str(dest), "at_seq": int(a["seq"])}
        if name == "swarmory_compare":
            return compare_runs([Path(a["run_a"]), Path(a["run_b"])], equal_budget=True, budget_usd=(float(a["budget_usd"]) if a.get("budget_usd") is not None else None))
        raise KeyError(f"unknown tool: {name!r}")

    def _launch(self, a: dict[str, Any]) -> dict[str, Any]:
        if not a.get("team") and not a.get("design"):
            raise ValueError("specify either 'team' or 'design'")
        out_dir = Path(a.get("out") or "./runs").expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        before = {p.name for p in out_dir.iterdir() if p.is_dir()}
        cmd = [sys.executable, "-m", "swarmory.cli", "run"]
        if a.get("repo"):
            cmd.append(str(a["repo"]))
        if a.get("design"):
            cmd += ["--design", str(a["design"])]
        if a.get("team"):
            cmd += ["--team", str(a["team"])]
        if a.get("kit"):
            cmd += ["--kit", str(a["kit"])]
        if a.get("goal"):
            cmd += ["--goal", str(a["goal"])]
        if a.get("mission"):
            cmd += ["--mission", str(a["mission"])]
        if a.get("sandbox"):
            cmd += ["--sandbox", str(a["sandbox"])]
        self._reap_finished()
        if a.get("budget") is not None:
            cmd += ["--budget", str(a["budget"])]
        if a.get("seconds") is not None:
            cmd += ["--seconds", str(int(round(float(a["seconds"]))))]
        if a.get("blind"):
            cmd.append("--blind")
        if a.get("record_llm"):
            cmd.append("--record-llm")
        if a.get("subscription"):
            cmd.append("--subscription")
        if a.get("upstream_proxy"):
            cmd += ["--upstream-proxy", str(a["upstream_proxy"])]
        cmd += ["--out", str(out_dir)]

        log_path = out_dir / f"mcp-launch-{secrets.token_hex(4)}.log"
        with log_path.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=dict(os.environ))
        self._procs.append(proc)

        wait_s = max(0.2, min(30.0, float(a.get("wait_ready_seconds", 4.0))))
        deadline = time.monotonic() + wait_s
        run_dir: Path | None = None
        live_url: str | None = None
        while time.monotonic() < deadline:
            if run_dir is None:
                added = sorted(
                    (p for p in out_dir.iterdir() if p.is_dir() and p.name not in before and p.name.startswith("run-")),
                    key=lambda p: p.stat().st_mtime,
                )
                if added:
                    run_dir = added[-1]
            if run_dir is not None and (run_dir / "live.json").is_file():
                live = _read_live(run_dir)
                if u := (live.get("url") or live.get("server_url")):
                    live_url = str(u)
                    break
            if proc.poll() is not None:
                break
            time.sleep(0.1)

        out: dict[str, Any] = {
            "pid": proc.pid,
            "running": proc.poll() is None,
            "returncode": proc.poll(),
            "run_id": run_dir.name if run_dir else None,
            "run_dir": str(run_dir) if run_dir else None,
            "url": live_url,
            "log_path": str(log_path),
        }
        if proc.poll() not in (None, 0):
            out["log_tail"] = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        return out

    def _list_runs(self, out_dir: Path, limit: int) -> dict[str, Any]:
        root = out_dir.expanduser().resolve()
        if not root.is_dir():
            return {"out": str(root), "runs": []}
        dirs = sorted((p for p in root.iterdir() if p.is_dir() and (p / "events.sqlite").is_file()), key=lambda p: p.stat().st_mtime, reverse=True)[:max(1, min(100, limit))]
        items = []
        for d in dirs:
            try:
                st = build_status_report(d)
                items.append({
                    "run_id": st["run_id"], "run_dir": str(d), "health": st["health"], "ended": st["ended"],
                    "tick": st["tick"], "usd": st["spent"]["usd"], "seats": len(st["seats"]), "lands": st["main_pulse"]["lands"],
                })
            except Exception as exc:
                items.append({"run_id": d.name, "run_dir": str(d), "error": str(exc)})
        return {"out": str(root), "runs": items}

    def _inspect(self, a: dict[str, Any]) -> dict[str, Any]:
        vs = ViewerState(run_dir=Path(a["run"]))
        try:
            what = str(a.get("what") or "summary")
            if what == "summary":
                return vs.summary(force=True)
            if what == "brief":
                return {"text": vs.brief_text()}
            if what == "events":
                return vs.events_page(after=int(a.get("after") or 0), limit=int(a.get("limit") or 100))
            if what == "commits":
                return vs.commits(limit=int(a.get("limit") or 200))
            if what == "commit":
                det = vs.commit_detail(str(a.get("sha") or "").strip().lower())
                if det is None:
                    raise ValueError(f"commit not found: {a.get('sha')!r}")
                return det
            if what == "traces":
                return vs.traces.search(q=a.get("q") or None, seat=a.get("seat") or None, kind=a.get("kind") or None, after=int(a.get("after") or 0), limit=int(a.get("limit") or 50))
            if what == "agent_trace":
                if not a.get("seat"):
                    raise ValueError("seat is required for agent_trace")
                return vs.traces.seat_trace(str(a["seat"]), after=int(a.get("after") or 0), limit=int(a.get("limit") or 200))
            if what == "ext":
                ext_name = str(a.get("ext") or "")
                snap = vs.view_ext(ext_name, {})
                if snap is None:
                    raise ValueError(f"extension not found: {ext_name!r}")
                return snap
            raise ValueError(f"unsupported inspect mode: {what!r}")
        finally:
            vs.close()

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        rid = req.get("id")
        if rid is None:
            return None
        try:
            if method == "initialize":
                cver = (req.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
                res = {"protocolVersion": cver, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
            elif method == "ping":
                res = {}
            elif method == "tools/list":
                res = {"tools": TOOLS}
            elif method == "tools/call":
                params = req.get("params") or {}
                tname = str(params.get("name") or "")
                targs = params.get("arguments") or {}
                try:
                    out = self.call_tool(tname, targs)
                    res = {"content": [{"type": "text", "text": json.dumps(out, separators=(",", ":"), ensure_ascii=False)}], "isError": False}
                except Exception as exc:
                    res = {"content": [{"type": "text", "text": json.dumps({"error": type(exc).__name__, "detail": str(exc)})}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": rid, "result": res}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(exc)}}


def _read_message(stream: Any) -> tuple[dict[str, Any] | None, str]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC from stdin."""
    while True:
        line = stream.readline()
        if not line:
            return None, "jsonl"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return (json.loads(body.decode("utf-8")) if body else None), "lsp"
        return json.loads(stripped.decode("utf-8")), "jsonl"


def _write_message(stream: Any, msg: dict[str, Any], mode: str) -> None:
    payload = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if mode == "lsp":
        stream.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
    else:
        stream.write(payload + b"\n")
    stream.flush()


def serve_stdio() -> int:
    srv = SwarmoryMCPServer()
    atexit.register(srv.shutdown)
    prev_handlers: dict[int, Any] = {}

    def _on_signal(_signum: int, _frame: Any) -> None:
        srv.shutdown()
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    inp, out = sys.stdin.buffer, sys.stdout.buffer
    try:
        while True:
            try:
                req, mode = _read_message(inp)
            except Exception as exc:
                _write_message(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, "jsonl")
                continue
            if req is None:
                return 0
            resp = srv.handle_request(req)
            if resp is not None:
                _write_message(out, resp, mode)
    finally:
        srv.shutdown()
        atexit.unregister(srv.shutdown)
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass

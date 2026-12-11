"""Lean stdlib JSON-RPC 2.0 MCP server over stdio exposing Swarmory run, live ops, inspection, and offline tools."""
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

from swarmory.cli import build_status_report, git_apply_run, git_diff_run
from swarmory.client import AgentClient, Refused, build_op_payload, post_op, read_live_meta, resolve_op_target
from swarmory.reader import has_event_source, has_local_events
from swarmory.selftest import run_checks
from swarmory.tools import compare_runs, explain_event, fork_run
from swarmory.viewer.server import ViewerState

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "swarmory", "version": "0.5.0"}

_RUN_VALUE_FLAGS = (
    ("config", "--config"),
    ("agents", "--agents"),
    ("kit", "--kit"),
    ("goal", "--goal"),
    ("sandbox", "--sandbox"),
    ("server_url", "--server-url"),
    ("proxy_url", "--proxy-url"),
    ("upstream_proxy", "--upstream-proxy"),
)
_RUN_BOOL_FLAGS = (
    ("record_llm", "--record-llm"),
    ("subscription", "--subscription"),
    ("no_web", "--no-web"),
    ("strip_agent_docs", "--strip-agent-docs"),
)


def _schema(props: dict[str, Any], required: list[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(required)}


TOOLS: list[dict[str, Any]] = [
    {"name": "swarmory_check", "description": "Run zero-credential offline smoke checks across built-in extensions, co-located InProcessMeter proxy, custom external extensions, and schema coercion.", "inputSchema": _schema({})},
    {
        "name": "swarmory_run",
        "description": "Launch a Swarmory run (local or any Harbor backend such as docker, modal, daytona, e2b) asynchronously and return run_id, run_dir, pid, and log_path.",
        "inputSchema": _schema({
            "path": {"type": "string", "description": "Optional seed repository, instruction.md folder, or Harbor task directory."},
            "agents": {"type": "string", "description": "Agent spec, e.g. 'claude-code:claude-haiku-4-5=2,codex:gpt-5.4-mini=2' or 'mock:mock=2'."},
            "config": {"type": "string", "description": "Optional path to swarmory.toml (alternative to agents/kit)."},
            "kit": {"type": "string", "default": "message-board", "description": "Topology kit preset (default: 'message-board' with channels+issues+git)."},
            "no_web": {"type": "boolean", "default": False, "description": "Strip provider-side web search, fetch, and hosted tools at the proxy."},
            "goal": {"type": "string", "description": "Inline goal text or path to instruction.md."},
            "sandbox": {"type": "string", "default": "local", "description": "Execution backend: 'local' or any Harbor backend (docker, modal, daytona, e2b, ...)."},
            "server_url": {"type": "string", "description": "Optional externally reachable server URL for remote Harbor backends."},
            "proxy_url": {"type": "string", "description": "Optional externally reachable proxy URL for remote Harbor backends."},
            "budget": {"type": ["number", "string"], "description": "Optional USD spend cap (number, or 'none' for uncapped)."},
            "seconds": {"type": "number", "description": "Optional wall-clock timeout seconds."},
            "out": {"type": "string", "default": "./runs", "description": "Output parent directory for run folder."},
            "record_llm": {"type": "boolean", "default": False},
            "subscription": {"type": "boolean", "default": False},
            "max_oauth_agents": {"type": ["integer", "string"], "description": "Max agents under subscription OAuth (int, or 0/'none' for unlimited)."},
            "strip_agent_docs": {"type": "boolean", "default": False, "description": "Strip target repo AGENTS.md/CLAUDE.md/GEMINI.md from staged seed copy."},
            "upstream_proxy": {"type": "string"},
            "wait_ready_seconds": {"type": "number", "default": 4.0, "description": "Max seconds to wait for run folder and live.json."},
        }),
    },
    {"name": "swarmory_runs", "description": "List Swarmory runs inside a directory with status, spend, agents, and git lands.", "inputSchema": _schema({"out": {"type": "string", "default": "./runs"}, "limit": {"type": "integer", "default": 20}})},
    {"name": "swarmory_status", "description": "Get self-explaining status, spend, git summary, and per-agent state for a run.", "inputSchema": _schema({"run": {"type": "string"}, "trust_extensions": {"type": "boolean", "default": False}}, ["run"])},
    {
        "name": "swarmory_inspect",
        "description": "Read-only inspection of a run: summary, events (with routing topics), commits, commit diff, trace search, chronological agent_trace, brief, or extension state.",
        "inputSchema": _schema({
            "run": {"type": "string"},
            "what": {"type": "string", "enum": ["summary", "events", "commits", "commit", "traces", "agent_trace", "brief", "ext"], "default": "summary"},
            "after": {"type": "integer", "default": 0},
            "limit": {"type": "integer", "default": 100},
            "sha": {"type": "string"},
            "q": {"type": "string"},
            "agent": {"type": "string"},
            "kind": {"type": "string"},
            "ext": {"type": "string"},
            "params": {"type": "object", "description": "Optional query parameters passed through for what='ext'."},
            "trust_extensions": {"type": "boolean", "default": False, "description": "Import external extensions during offline replay."},
        }, ["run"]),
    },
    {"name": "swarmory_steer", "description": "Send a live operator steer message to a running swarm.", "inputSchema": _schema({"run": {"type": "string"}, "text": {"type": "string"}, "to": {"type": "string"}}, ["run", "text"])},
    {"name": "swarmory_budget", "description": "Update live USD or token budget for run, team/<t>, or agent/<a>.", "inputSchema": _schema({"run": {"type": "string"}, "scope": {"type": "string", "default": "run"}, "usd": {"type": "number"}, "tokens": {"type": "number"}}, ["run"])},
    {"name": "swarmory_agent", "description": "Add, restart, or remove an agent in a live run.", "inputSchema": _schema({"run": {"type": "string"}, "action": {"type": "string", "enum": ["add", "restart", "remove"]}, "name": {"type": "string"}, "team": {"type": "string", "default": "default"}, "harness": {"type": "string"}, "model": {"type": "string"}, "reset_to": {"type": "string", "description": "Optional git ref/SHA to reset workspace to on restart."}, "fresh_session": {"type": "boolean", "default": False, "description": "Start a fresh harness session on restart."}}, ["run", "action", "name"])},
    {"name": "swarmory_stop", "description": "Gracefully stop a live run.", "inputSchema": _schema({"run": {"type": "string"}, "reason": {"type": "string", "default": "mcp_operator"}}, ["run"])},
    {"name": "swarmory_diff", "description": "Inspect landed git diff for a run branch.", "inputSchema": _schema({"run": {"type": "string"}, "branch": {"type": "string", "default": "main"}, "stat": {"type": "boolean", "default": True}}, ["run"])},
    {"name": "swarmory_apply", "description": "Apply (or dry-run check) a run's landed git diff onto a target repository.", "inputSchema": _schema({"run": {"type": "string"}, "to": {"type": "string"}, "branch": {"type": "string", "default": "main"}, "check_only": {"type": "boolean", "default": False}}, ["run", "to"])},
    {"name": "swarmory_explain", "description": "Explain event visibility and refusals for an agent.", "inputSchema": _schema({"run": {"type": "string"}, "agent": {"type": "string"}, "seq": {"type": "integer", "description": "Optional specific event sequence number to explain."}}, ["run", "agent"])},
    {"name": "swarmory_fork", "description": "Create a deterministic fork of a run at an event sequence number.", "inputSchema": _schema({"run": {"type": "string"}, "at_seq": {"type": "integer"}, "out": {"type": "string", "default": "./forks"}}, ["run", "at_seq"])},
    {"name": "swarmory_compare", "description": "Compare two runs at equal USD budget.", "inputSchema": _schema({"run_a": {"type": "string"}, "run_b": {"type": "string"}, "budget_usd": {"type": "number"}, "trust_extensions": {"type": "boolean", "default": False}}, ["run_a", "run_b"])},
]


class SwarmoryMCPServer:
    """Stateless-plus-process-table MCP server wrapping Swarmory CLI & read-only ViewerState."""

    def __init__(self) -> None:
        self._procs: list[subprocess.Popen[Any]] = []

    def _reap_finished(self) -> None:
        self._procs = [p for p in self._procs if p.poll() is None]

    def shutdown(self, timeout: float = 2.5) -> None:
        """Terminate and reap all child subprocesses launched by this MCP server."""
        procs, self._procs = list(self._procs), []
        running = [p for p in procs if p.poll() is None]
        for p in running:
            try:
                p.terminate()
            except OSError:
                pass
        deadline = time.monotonic() + max(0.2, float(timeout))
        for p in running:
            try:
                p.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                    p.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    def _post_live_op(self, run: str, action: str, **kwargs: Any) -> dict[str, Any]:
        url, tok = resolve_op_target(run=run)
        return post_op(url, tok, build_op_payload(action, **kwargs))

    def call_tool(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        a = dict(args or {})
        if name == "swarmory_check":
            return asyncio.run(run_checks())
        if name == "swarmory_run":
            return self._run(a)
        if name == "swarmory_runs":
            return self._list_runs(Path(a.get("out") or "./runs"), int(a.get("limit") or 20))
        if name == "swarmory_status":
            return build_status_report(Path(a["run"]), trust_extensions=bool(a.get("trust_extensions", False)))
        if name == "swarmory_inspect":
            return self._inspect(a)
        if name == "swarmory_steer":
            return self._post_live_op(a["run"], "steer", text=a["text"], to=a.get("to"))
        if name == "swarmory_budget":
            return self._post_live_op(a["run"], "budget", scope=a.get("scope") or "run", usd=a.get("usd"), tokens=a.get("tokens"))
        if name == "swarmory_agent":
            act = str(a["action"])
            if act not in ("add", "remove", "restart"):
                raise ValueError(f"unknown agent action: {act!r}")
            return self._post_live_op(
                a["run"], act, name=a["name"], team=a.get("team") or "default",
                harness=a.get("harness"), model=a.get("model"),
                reset_to=a.get("reset_to"), fresh_session=bool(a.get("fresh_session", False)),
            )
        if name == "swarmory_stop":
            return self._post_live_op(a["run"], "stop", reason=a.get("reason") or "mcp_operator")
        if name == "swarmory_diff":
            branch = str(a.get("branch") or "main")
            txt = git_diff_run(Path(a["run"]), branch=branch, stat=bool(a.get("stat", True)))
            return {"branch": branch, "diff": txt[:131072], "truncated": len(txt) > 131072}
        if name == "swarmory_apply":
            check_only = bool(a.get("check_only", False))
            patch = git_apply_run(Path(a["run"]), Path(a["to"]), branch=str(a.get("branch") or "main"), check_only=check_only)
            return {"ok": True, "applied_bytes": len(patch.encode("utf-8")), "check_only": check_only}
        if name == "swarmory_explain":
            return explain_event(Path(a["run"]), str(a["agent"]), seq=(int(a["seq"]) if a.get("seq") is not None else None))
        if name == "swarmory_fork":
            dest = fork_run(Path(a["run"]), int(a["at_seq"]), Path(a.get("out") or "./forks"))
            return {"fork_dir": str(dest), "at_seq": int(a["at_seq"])}
        if name == "swarmory_compare":
            return compare_runs(
                [Path(a["run_a"]), Path(a["run_b"])],
                equal_budget=True,
                budget_usd=(float(a["budget_usd"]) if a.get("budget_usd") is not None else None),
                trust_extensions=bool(a.get("trust_extensions", False)),
            )
        raise KeyError(f"unknown tool: {name!r}")

    def _run(self, a: dict[str, Any]) -> dict[str, Any]:
        if not a.get("agents") and not a.get("config"):
            cand = Path(str(a["path"])).expanduser().resolve() if a.get("path") else None
            cand_dir = (cand if cand.is_dir() else cand.parent) if cand is not None else None
            if cand_dir is None or not (cand_dir / "swarmory.toml").is_file():
                raise ValueError("specify 'agents', 'config', or a 'path' containing swarmory.toml")
        self._reap_finished()
        out_dir = Path(a.get("out") or "./runs").expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        before = {p.name for p in out_dir.iterdir() if p.is_dir()}
        cmd = [sys.executable, "-m", "swarmory.cli", "run"]
        if a.get("path"):
            cmd.append(str(a["path"]))
        for key, flag in _RUN_VALUE_FLAGS:
            if a.get(key):
                cmd += [flag, str(a[key])]
        if a.get("budget") is not None:
            cmd += ["--budget", str(a["budget"])]
        if a.get("seconds") is not None:
            cmd += ["--seconds", str(int(round(float(a["seconds"]))))]
        if a.get("max_oauth_agents") is not None:
            cmd += ["--max-oauth-agents", str(a["max_oauth_agents"])]
        for key, flag in _RUN_BOOL_FLAGS:
            if a.get(key):
                cmd.append(flag)
        cmd += ["--out", str(out_dir)]

        log_path = out_dir / f"mcp-run-{secrets.token_hex(4)}.log"
        with log_path.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=dict(os.environ))
        self._procs.append(proc)

        wait_s = max(0.2, min(30.0, float(a.get("wait_ready_seconds", 4.0))))
        deadline = time.monotonic() + wait_s
        run_dir: Path | None = None
        server_url: str | None = None
        while time.monotonic() < deadline:
            if run_dir is None:
                added = sorted(
                    (p for p in out_dir.iterdir() if p.is_dir() and p.name not in before and p.name.startswith("run-")),
                    key=lambda p: p.stat().st_mtime,
                )
                if added:
                    run_dir = added[-1]
            if run_dir is not None and (u := read_live_meta(run_dir).get("server_url")):
                server_url = str(u)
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
            "server_url": server_url,
            "log_path": str(log_path),
        }
        if proc.poll() not in (None, 0):
            out["log_tail"] = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        return out

    def _list_runs(self, out_dir: Path, limit: int) -> dict[str, Any]:
        root = out_dir.expanduser().resolve()
        if not root.is_dir():
            return {"out": str(root), "runs": []}
        dirs = sorted(
            (p for p in root.iterdir() if p.is_dir() and has_event_source(p)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:max(1, min(100, limit))]
        items = []
        for d in dirs:
            try:
                st = build_status_report(d)
                items.append({
                    "run_id": st["run_id"], "run_dir": str(d), "status": st["status"], "ended": st["ended"],
                    "tick": st["tick"], "usd": st["spent"]["usd"], "agents": len(st["agents"]), "lands": st["git_summary"]["lands"],
                })
            except Exception as exc:
                items.append({"run_id": d.name, "run_dir": str(d), "error": str(exc)})
        return {"out": str(root), "runs": items}

    def _inspect(self, a: dict[str, Any]) -> dict[str, Any]:
        run_path = Path(a["run"])
        what = str(a.get("what") or "summary")
        if what == "ext":
            ext_name = str(a.get("ext") or "")
            raw_params = a.get("params")
            params = {str(k): str(v) for k, v in raw_params.items()} if isinstance(raw_params, dict) else {}
            live = read_live_meta(run_path)
            if (base := str(live.get("server_url") or "").strip()) and (tok := str(live.get("view_token") or live.get("op_token") or "").strip()):
                try:
                    return AgentClient(base, tok, "mcp", timeout=15.0, max_retries=1).state(ext_name, params or None)
                except Refused as exc:
                    if exc.status == 404:
                        raise ValueError(f"extension not found: {ext_name!r}") from None
                    raise
                except ConnectionError:
                    if not has_local_events(run_path):
                        raise
        vs = ViewerState(run_dir=run_path, trust_extensions=bool(a.get("trust_extensions", False)))
        try:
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
                return vs.traces.search(q=a.get("q") or None, agent=a.get("agent") or None, kind=a.get("kind") or None, after=int(a.get("after") or 0), limit=int(a.get("limit") or 50))
            if what == "agent_trace":
                if not a.get("agent"):
                    raise ValueError("agent is required for agent_trace")
                return vs.traces.agent_trace(str(a["agent"]), after=int(a.get("after") or 0), limit=int(a.get("limit") or 200))
            if what == "ext":
                ext_name = str(a.get("ext") or "")
                raw_params = a.get("params")
                params = {str(k): str(v) for k, v in raw_params.items()} if isinstance(raw_params, dict) else {}
                snap = vs.state_ext(ext_name, params)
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

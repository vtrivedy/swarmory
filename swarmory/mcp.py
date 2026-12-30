"""Lean stdlib JSON-RPC 2.0 MCP server over stdio exposing the 5 Operator tools (`run`, `inspect`, `steer`, `agent`, `stop`)."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from swarmory.client import AgentClient, Refused, build_op_payload, post_op, read_live_meta, resolve_op_target
from swarmory.gitutil import git_diff_run
from swarmory.mcp_events import FILTERS, Feed, integer
from swarmory.mcp_stdio import MCPServer, ToolFailure
from swarmory.reader import (
    coordinator_present,
    has_event_source,
    has_local_events,
    inspect_run,
    iter_sqlite_events,
    load_run_config,
    read_event_topics,
    read_terminal_state,
)
from swarmory.run import RunOptions, new_run_id
from swarmory.viewer.server import ViewerState


def _schema(props: dict[str, Any], required: list[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


def _op_schema(props: dict[str, Any], *required: str) -> dict[str, Any]:
    return _schema({"run": {"type": "string"}, "key": {
        "type": "string", "description": "Reuse this key when retrying the same operation.",
        "pattern": "^[A-Za-z0-9_.:-]{1,128}$",
    }, **props}, ["run", *required])


TOOLS: list[dict[str, Any]] = [
    {
        "name": "swarmory_run",
        "description": "Launch a Swarmory run (local or Harbor backend such as docker, modal, daytona, e2b) asynchronously and return run_id, run_dir, pid, and log_path.",
        "inputSchema": _schema({
            "path": {"type": "string", "description": "Optional seed repository, instruction.md folder, or Harbor task directory."},
            "agents": {"type": "string", "description": "Agent spec, e.g. 'claude-code:claude-haiku-4-5=2,codex:gpt-5.4-mini=2' or 'mock:mock=2'."},
            "config": {"type": "string", "description": "Optional path to swarmory.toml (alternative to agents/kit)."},
            "kit": {"type": "string", "default": "team", "description": "Topology kit preset (default: 'team' with Message Board and Git)."},
            "plugins": {"type": ["string", "array"], "description": "Optional plugin list or comma-separated names (e.g. ['task-board', 'git', './my_ext.py:MyExt']); messaging is enabled by default."},
            "delivery": {"type": "string", "enum": ["midturn", "turn_boundary", "pull"], "description": "Message delivery mode: midturn, turn_boundary, or pull."},
            "no_web": {"type": "boolean", "default": False, "description": "Strip provider-side web search, fetch, and hosted tools at the proxy."},
            "goal": {"type": "string", "description": "Inline goal text or path to instruction.md."},
            "sandbox": {"type": "string", "default": "local", "description": "Execution backend: 'local' or any Harbor backend (docker, modal, daytona, e2b, ...)."},
            "container_mode": {"type": "string", "enum": ["separate-container", "shared-container"], "description": "Container layout for Harbor backends: 'separate-container' (default) or 'shared-container' (all agents share 1 container)."},
            "server_url": {"type": "string", "description": "Optional externally reachable server URL for remote Harbor backends."},
            "proxy_url": {"type": "string", "description": "Optional externally reachable proxy URL for remote Harbor backends."},
            "budget": {"type": ["number", "string"], "description": "Optional USD spend cap (number, or 'none' for uncapped)."},
            "seconds": {"type": "integer", "minimum": 1, "description": "Optional wall-clock timeout seconds."},
            "out": {"type": "string", "default": "./runs", "description": "Output parent directory for run folder."},
            "record_llm": {"type": "boolean", "default": True},
            "stop_when_idle": {"type": "boolean", "description": "Stop automatically once all active agents are parked with no pending wakes (defaults to true for agents launches; follows config file when config is passed)."},
            "subscription": {"type": "boolean", "default": False},
            "max_oauth_agents": {"type": ["integer", "string"], "description": "Max agents under subscription OAuth (int, or 0/'none' for unlimited)."},
            "strip_agent_docs": {"type": "boolean", "default": False},
            "upstream_proxy": {"type": "string"},
            "detached": {"type": "boolean", "default": False, "description": "Keep running across MCP disconnects. Reconnect by run directory and stop explicitly or set seconds."},
            "wait_ready_seconds": {"type": "number", "default": 4.0, "description": "Max seconds to wait for run folder and live.json."},
        }),
    },
    {
        "name": "swarmory_inspect",
        "description": "Inspect a live or finished run: summary, events, commits, commit, diff, traces, agent_trace, brief, or ext state. Set wait_idle=true to wait observationally for quiescence or run end.",
        "inputSchema": _schema({
            "run": {"type": "string"},
            "what": {"type": "string", "enum": ["summary", "events", "commits", "commit", "diff", "traces", "agent_trace", "brief", "ext"], "default": "summary"},
            "wait_idle": {"type": "boolean", "default": False, "description": "Wait up to timeout_seconds for all active agents to become idle (or run to end) after after_seq."},
            "timeout_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 25},
            "after_seq": {"type": "integer", "minimum": 0, "default": 0, "description": "Minimum event seq (e.g. from swarmory_steer) to observe before reporting idle."},
            "after": {"type": "integer", "default": 0, "description": "Use the previous page cursor. last_seq is the log head."},
            "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "description": "Wait for matching events."},
            **FILTERS,
            "limit": {"type": "integer", "default": 100},
            "sha": {"type": "string"},
            "branch": {"type": "string", "default": "main"},
            "stat": {"type": "boolean", "default": True},
            "q": {"type": "string"},
            "agent": {"type": "string"},
            "kind": {"type": "string"},
            "ext": {"type": "string"},
            "params": {"type": "object", "description": "Optional query parameters passed through for what='ext'."},
            "trust_extensions": {"type": "boolean", "default": False, "description": "Import external extensions during offline replay."},
        }, ["run"]),
    },
    {"name": "swarmory_steer", "description": "Message a worker, team, or the whole run.", "inputSchema": _op_schema({
        "text": {"type": "string"}, "to": {"type": "string"},
    }, "text")},
    {"name": "swarmory_agent", "description": "Add, restart, or remove one worker live. Supply a harness and model when adding.",
     "inputSchema": _op_schema({
         "action": {"type": "string", "enum": ["add", "restart", "remove"]}, "name": {"type": "string"},
         "team": {"type": "string", "default": "default"}, "harness": {"type": "string"}, "model": {"type": "string"},
         "role": {"type": "string"}, "actions": {"type": "array", "items": {"type": "string"}},
         "git_access": {"type": "string", "enum": ["read", "write"]},
         "reset_to": {"type": "string", "description": "Git ref to reset to on restart."},
         "fresh_session": {"type": "boolean", "default": False},
     }, "action", "name")},
    {"name": "swarmory_stop", "description": "Gracefully stop a live run.", "inputSchema": _op_schema({
        "reason": {"type": "string", "default": "operator"},
    })},
]


class SwarmoryMCPServer(MCPServer):
    """Operator tools. Runs belong to the connection unless explicitly detached."""

    tools = TOOLS
    event_name = "swarmory.run"

    def __init__(self) -> None:
        super().__init__()
        self._owned: dict[Path, subprocess.Popen[Any]] = {}

    def shutdown(self, timeout: float = 10.0) -> None:
        super().shutdown()
        owned, self._owned = self._owned, {}
        deadline = time.monotonic() + timeout
        for folder, proc in owned.items():
            if proc.poll() is not None:
                continue
            try:
                url, token = resolve_op_target(run=folder)
                post_op(url, token, build_op_payload("stop", reason="mcp_disconnect"), timeout=1.0)
            except (ValueError, ConnectionError, Refused, OSError):
                if proc.poll() is None and not has_local_events(folder):
                    proc.terminate()
        for proc in owned.values():
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def call_tool(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        a = dict(args or {})
        if name == "swarmory_run":
            return self._run(a)
        if name == "swarmory_inspect":
            if a.get("wait_idle"):
                if "what" in a and a["what"] != "summary":
                    raise ValueError(f"wait_idle=true cannot be combined with what={a['what']!r}")
                return self._wait_idle(a)
            return self._inspect(a)
        if name in ("swarmory_steer", "swarmory_agent", "swarmory_stop"):
            action = name.removeprefix("swarmory_")
            if action == "agent":
                action = a.pop("action")
                if action not in ("add", "remove", "restart"):
                    raise ValueError(f"unknown agent action: {action!r}")
            url, token = resolve_op_target(run=a.pop("run"))
            return post_op(url, token, build_op_payload(action, **a))
        raise KeyError(f"unknown tool: {name!r}")

    def _run(self, a: dict[str, Any]) -> dict[str, Any]:
        wait_s = max(0.0, min(30.0, float(a.pop("wait_ready_seconds", 4.0))))
        detached = a.pop("detached", False)
        if type(detached) is not bool:
            raise ValueError("detached must be a boolean")
        if "stop_when_idle" not in a and a.get("agents") and not a.get("config"):
            a["stop_when_idle"] = True
        options, run_id = RunOptions(**a), new_run_id()
        folder = Path(options.out).expanduser().resolve() / run_id
        folder.parent.mkdir(parents=True, exist_ok=True)
        log = folder.with_suffix(".log")
        self._owned = {d: p for d, p in self._owned.items() if p.poll() is None}
        with tempfile.TemporaryFile(mode="w+") as payload, log.open("x") as output:
            json.dump(asdict(options), payload, allow_nan=False)
            payload.seek(0)
            proc = subprocess.Popen(
                [sys.executable, "-m", "swarmory.run", run_id],
                stdin=payload, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
        if not detached:
            self._owned[folder] = proc
        url, deadline = None, time.monotonic() + wait_s
        while proc.poll() is None and time.monotonic() < deadline:
            live = read_live_meta(folder)
            if live.get("run_id") == run_id and live.get("server_url") and live.get("view_token"):
                try:
                    client = AgentClient(live["server_url"], live["view_token"], "mcp", timeout=0.5, max_retries=0)
                    if client.status().get("run_id") == run_id:
                        url = live["server_url"]
                        break
                except (ConnectionError, Refused, OSError):
                    pass
            time.sleep(0.05)
        code = proc.poll()
        info = {
            "pid": proc.pid, "running": code is None, "ready": bool(url) and code is None,
            "returncode": code, "detached": detached, "run_id": run_id, "run_dir": str(folder),
            "server_url": url, "log_path": str(log),
        }
        if code:
            raise ToolFailure(f"Run exited with code {code}. See {log}", info)
        return info

    def _wait_idle(self, a: dict[str, Any]) -> dict[str, Any]:
        folder = Path(a["run"]).expanduser().resolve()
        timeout = max(0.0, min(25.0, float(a.get("timeout_seconds", 25.0))))
        after_seq = max(0, integer(a.get("after_seq", 0), "after_seq"))
        deadline = time.monotonic() + timeout
        last_st: dict[str, Any] = {}
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            live = read_live_meta(folder)
            st: dict[str, Any] | None = None
            if (base := str(live.get("server_url") or "").strip()) and (tok := str(live.get("view_token") or live.get("op_token") or "").strip()):
                req_timeout = min(2.0, max(0.15, remaining)) if timeout > 0 else 0.15
                try:
                    st = AgentClient(base, tok, "mcp", timeout=req_timeout, max_retries=0).status()
                except (ConnectionError, OSError, Refused):
                    st = None
            if st is None:
                if has_local_events(folder):
                    term = read_terminal_state(folder)
                    st = {
                        "run_id": folder.name, "ended": term["ended"], "end_reason": term["end_reason"],
                        "idle": False, "idle_reasons": ["ended" if term["ended"] else "offline"], "last_seq": term["last_seq"],
                    }
                else:
                    st = {"run_id": folder.name, "ended": False, "end_reason": None, "idle": False, "idle_reasons": ["starting"], "last_seq": 0}
            last_st = st
            if st.get("ended"):
                return {
                    "state": "ended", "idle": False, "ended": True, "end_reason": st.get("end_reason"),
                    "last_seq": int(st.get("last_seq", 0)), "idle_reasons": list(st.get("idle_reasons") or []), "status": st,
                }
            if int(st.get("last_seq", 0)) >= after_seq and st.get("idle") is True:
                return {
                    "state": "idle", "idle": True, "ended": False, "end_reason": None,
                    "last_seq": int(st.get("last_seq", 0)), "idle_reasons": [], "status": st,
                }
            if time.monotonic() >= deadline:
                return {
                    "state": "timeout", "idle": False, "ended": False, "end_reason": None,
                    "last_seq": int(st.get("last_seq", 0)), "idle_reasons": list(st.get("idle_reasons") or []), "status": last_st,
                }
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    def feed(self, arguments: dict[str, Any]) -> Feed:
        run = Path(arguments["run"]).expanduser().resolve()
        run_id = load_run_config(run).get("run_id") or read_live_meta(run).get("run_id")
        if not run_id:
            first, _ = iter_sqlite_events(run, limit=1)
            run_id = (first[0].body.get("run_id") if first else None) or run.name

        def read(after: int, limit: int) -> tuple[list[dict[str, Any]], int]:
            events, head = iter_sqlite_events(run, after=after, limit=limit)
            return [e.to_dict(include_meta=False) for e in events], head

        return Feed(self.event_name, run_id, read, scope=str(run), **{k: arguments[k] for k in FILTERS if k in arguments})

    def _inspect(self, a: dict[str, Any]) -> dict[str, Any]:
        run_path = Path(a["run"]).expanduser().resolve()
        what = str(a.get("what") or "summary")
        if what == "diff":
            from swarmory.config import has_git
            branch = str(a.get("branch") or "main")
            if not run_path.is_dir() or not has_event_source(run_path):
                raise FileNotFoundError(f"run directory not found or missing event log: {run_path}")
            if not (run_path / "store.git").is_dir():
                if has_git(load_run_config(run_path)):
                    raise FileNotFoundError(f"missing store.git in git-enabled run {run_path}")
                return {"branch": branch, "has_git": False, "diff": "", "truncated": False}
            txt = git_diff_run(run_path, branch=branch, stat=bool(a.get("stat", True)))
            return {"branch": branch, "has_git": True, "diff": txt[:131072], "truncated": len(txt) > 131072}
        if what == "events":
            feed = self.feed({key: a[key] for key in ("run", *FILTERS) if key in a})
            after = integer(a.get("after", 0), "after")
            limit = integer(a.get("limit", 100), "limit", 1)
            deadline = time.monotonic() + min(25, float(a.get("wait_seconds", 0)))
            while True:
                page = feed.page(after, limit, quiet=False)
                if page.events or page.truncated or page.more or time.monotonic() >= deadline or not coordinator_present(run_path):
                    break
                after = page.cursor
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
            if page.events:
                topics = read_event_topics(run_path, page.events[0]["seq"], page.cursor)
                for ev in page.events:
                    if ev["seq"] in topics:
                        ev["topics"] = topics[ev["seq"]]
            return {"events": page.events, "last_seq": page.head, "cursor": page.cursor,
                    "has_more": page.more, "truncated": page.truncated}
        ext_params: dict[str, str] = {}
        if what == "ext":
            ext_name = str(a.get("ext") or "")
            raw_params = a.get("params")
            if isinstance(raw_params, dict):
                ext_params = {str(k): str(v) for k, v in raw_params.items() if v is not None}
            live = read_live_meta(run_path)
            if (base := str(live.get("server_url") or "").strip()) and (tok := str(live.get("view_token") or live.get("op_token") or "").strip()):
                try:
                    return AgentClient(base, tok, "mcp", timeout=15.0, max_retries=1).state(ext_name, ext_params or None)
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
                if not run_path.is_dir() or not has_event_source(run_path):
                    raise FileNotFoundError(f"run directory not found or missing event log: {run_path}")
                out = vs.summary(force=True)
                try:
                    ins = inspect_run(run_path, trust_extensions=bool(a.get("trust_extensions", False)))
                    out = {**out, "llm_calls": ins["llm_calls"], "messages": ins["messages"]}
                except Exception:
                    pass
                return out
            if what == "brief":
                return {"text": vs.brief_text()}
            if what == "commits":
                return vs.commits(limit=max(1, int(a.get("limit") or 200)))
            if what == "commit":
                det = vs.commit_detail(str(a.get("sha") or "").strip().lower())
                if det is None:
                    raise ValueError(f"commit not found: {a.get('sha')!r}")
                return det
            if what == "traces":
                return vs.traces.search(q=a.get("q") or None, agent=a.get("agent") or None, kind=a.get("kind") or None, after=max(0, int(a.get("after") or 0)), limit=max(1, int(a.get("limit") or 50)))
            if what == "agent_trace":
                if not a.get("agent"):
                    raise ValueError("agent is required for agent_trace")
                return vs.traces.agent_trace(str(a["agent"]), after=max(0, int(a.get("after") or 0)), limit=max(1, int(a.get("limit") or 200)))
            if what == "ext":
                snap = vs.state_ext(str(a.get("ext") or ""), ext_params)
                if snap is None:
                    raise ValueError(f"extension not found: {a.get('ext')!r}")
                return snap
            raise ValueError(f"unsupported inspect mode: {what!r}")
        finally:
            vs.close()

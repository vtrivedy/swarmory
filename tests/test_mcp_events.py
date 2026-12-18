"""MCP Events over a real stdio pipe and a live SQLite log."""

from contextlib import contextmanager
import json
from pathlib import Path
from queue import Queue
import subprocess
import sys
import threading
import time

from swarmory.core import Runtime
from swarmory.extensions import TaskBoard
from swarmory.mcp import SwarmoryMCPServer
from swarmory.mcp_events import EXTENSION, SUBSCRIPTION
from swarmory.mcp_stdio import PROTOCOL, VERSION

CFG = {"agents": [{"name": "ada"}]}
SEC = {k: f"test-{k}" for k in ("secret", "proxy", "op", "view")}


@contextmanager
def pipe(*arguments, env=None, timeout=5):
    with subprocess.Popen([sys.executable, "-m", "swarmory.cli", "mcp", *arguments], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        incoming = Queue()

        def reader():
            for line in proc.stdout:
                incoming.put(json.loads(line))

        def send(method, rid=None, **params):
            req = {"jsonrpc": "2.0", "method": method, "params": params}
            if rid is not None:
                req["id"] = rid
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            yield send, lambda: incoming.get(timeout=timeout)
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
            thread.join(timeout=1)


def test_push_is_multiplexed_quiet_resumable_and_cancellable(tmp_path):
    with Runtime(tmp_path, CFG, SEC) as rt, pipe() as (send, recv):
        meta = {PROTOCOL: VERSION, "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {"extensions": {EXTENSION: {}}}}
        send("server/discover", 1, _meta=meta)
        reply = recv()["result"]
        assert reply["supportedVersions"] == [VERSION]
        assert reply["capabilities"]["extensions"] == {EXTENSION: {}}
        assert reply["resultType"] == "complete"
        send("events/list", 2, _meta=meta)
        [desc] = recv()["result"]["events"]
        assert desc["name"] == "swarmory.run" and desc["delivery"] == ["poll", "push"]
        assert desc["inputSchema"]["required"] == ["run"]
        args = {"run": str(tmp_path), "kinds": ["op.steer"]}
        sub = {"name": desc["name"], "arguments": args, "_meta": meta}
        send("events/stream", "s", **sub, heartbeatMs=300)
        active = recv()
        assert active["method"] == "notifications/events/active"
        assert active["params"]["_meta"][SUBSCRIPTION] == "s"
        rt.step_tick()
        quiet = recv()
        assert quiet["method"] == "notifications/events/heartbeat"
        assert quiet["params"]["cursor"] != active["params"]["cursor"]
        send("events/stream", "another", **{**sub, "arguments": {"run": str(tmp_path)}})
        assert recv()["params"]["_meta"][SUBSCRIPTION] == "another"
        send("notifications/cancelled", requestId="s")
        send("tools/call", 3, name="swarmory_status", arguments={"run": str(tmp_path)}, _meta=meta)
        assert recv()["result"]["structuredContent"]["tick"] == 1
        one = rt.op({"action": "steer", "key": "test", "text": "sync"})
        msg = recv()
        assert msg["method"] == "notifications/events/event"
        assert msg["params"]["data"]["seq"] == one.seq
        assert msg["params"]["_meta"][SUBSCRIPTION] == "another"
        send("notifications/cancelled", requestId="another")
        send("events/stream", 4, **sub, cursor=quiet["params"]["cursor"])
        assert recv()["method"] == "notifications/events/active"
        replay = recv()["params"]
        assert replay["eventId"] == msg["params"]["eventId"]
        assert replay["_meta"][SUBSCRIPTION] == 4
        send("notifications/cancelled", requestId=4)
        rt.op({"action": "steer", "key": "next", "text": "one more"})
        send("events/poll", 5, **sub, cursor=replay["cursor"])
        [event] = recv()["result"]["events"]
        assert event["data"]["body"]["text"] == "one more" and "cursor" not in event


def rpc(server, method, **params):
    return server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def test_correlation_and_pagination_use_the_consumed_position(tmp_path):
    with Runtime(tmp_path, CFG, SEC, [TaskBoard()]) as rt:
        server = SwarmoryMCPServer()
        args = {"run": str(tmp_path)}
        sub = {"name": "swarmory.run", "arguments": args}
        def poll(**params):
            return rpc(server, "events/poll", **sub, **params)["result"]
        rt.step_tick()
        start = poll()
        assert start == poll(cursor=None) and start["events"] == []
        rt.act("ada", b'{"action":"task-board.open","key":"a","body":{"title":"delivery"}}')
        start = poll()
        issue = rt.act("ada", b'{"action":"task-board.claim_next","key":"claim","body":{}}')
        first = poll(cursor=start["cursor"], maxEvents=1)
        assert first["hasMore"] and first["events"][0]["data"]["result"]["id"] == issue.result["id"]
        second = poll(cursor=first["cursor"], maxEvents=1)
        assert second["events"][0]["data"]["on"] == issue.seq
        assert not second["hasMore"]
        reply = server.call_tool("swarmory_inspect", {**args, "what": "events", "after": issue.seq, "on": issue.seq})
        assert [e["seq"] for e in reply["events"]] == [second["events"][0]["data"]["seq"]]
        page = server.call_tool("swarmory_inspect", {**args, "what": "events", "limit": 1})
        assert page["has_more"] and page["cursor"] == 1 < page["last_seq"]
        rt.step_tick()
        empty = poll(cursor=second["cursor"])
        assert not empty["events"] and empty["cursor"] != second["cursor"]
        rt.append("core", "notice", {"value": "old"}, ts=time.time() - 60)
        rt.append("core", "notice", {"value": "new"}, meta={"private": "hidden"})
        fresh = poll(cursor=empty["cursor"], maxAgeMs=5000)
        assert fresh["truncated"]
        [current] = fresh["events"]
        assert current["data"]["body"] == {"value": "new"} and "meta" not in current["data"]
        assert current["timestamp"].endswith("Z")


def test_cursor_is_bound_to_run_and_filters_and_errors_are_explicit(tmp_path):
    server = SwarmoryMCPServer()
    assert "extensions" not in rpc(server, "initialize", protocolVersion="2025-11-25")["result"]["capabilities"]
    assert rpc(server, "server/discover", _meta={PROTOCOL: "invalid"})["error"]["code"] == -32022
    assert rpc(server, "events/poll", name="unknown")["error"]["code"] == -32023
    with Runtime(tmp_path / "a", CFG, SEC), Runtime(tmp_path / "b", CFG, SEC):
        def poll(folder="a", kinds=None, **params):
            args = {"run": str(tmp_path / folder)}
            if kinds is not None:
                args["kinds"] = kinds
            return rpc(server, "events/poll", name="swarmory.run", arguments=args, **params)
        cursor = poll()["result"]["cursor"]
        for response in [poll("b", cursor=cursor), poll(kinds=["sys.end"], cursor=cursor),
                         poll(maxEvents=0), poll(maxEvents=True), poll(kinds=[]), poll(cursor="bad")]:
            assert response["error"]["code"] == -32602
        assert poll("missing")["error"]["code"] == -32023


def test_more_than_one_scan_of_filtered_rows(tmp_path):
    server = SwarmoryMCPServer()
    with Runtime(tmp_path, CFG, SEC) as rt:
        def poll(**params):
            return rpc(server, "events/poll", name="swarmory.run",
                       arguments={"run": str(tmp_path), "kinds": ["op.steer"]}, **params)["result"]
        start = poll()
        for idx in range(525):
            rt.append("core", "noise", {"i": idx})
        target = rt.op({"action": "steer", "key": "final", "text": "done"})
        middle = poll(cursor=start["cursor"])
        assert not middle["events"] and middle["hasMore"]
        end = poll(cursor=middle["cursor"])
        assert end["events"][0]["data"]["seq"] == target.seq and not end["hasMore"]


def test_worker_mcp_uses_session_scoped_tools_and_independent_inbox(tmp_path):
    import os
    from test_harnesses import _LiveServer

    cfg = {"agents": [{"name": "ada", "team": "red", "git_access": "read", "actions": ["task-board.claim_next"]},
                      {"name": "bea", "team": "red"}, {"name": "cam", "team": "blue"}],
           "teams": [{"name": "red"}, {"name": "blue"}]}
    with _LiveServer(Runtime(tmp_path, cfg, SEC, [TaskBoard()])) as live:
        rt = live.rt
        env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": rt.agent_token("ada"),
               "SWARMORY_AGENT": "ada", "SWARMORY_DIR": str(tmp_path / "worker")}
        with pipe(env=env) as (send, recv):
            def call(tool, **kwargs):
                send("tools/call", 1, name=tool, arguments=kwargs)
                return recv()["result"]
            send("tools/list", 0)
            assert {t["name"] for t in recv()["result"]["tools"]} == {"claim_task", "list_tasks", "swarmory_act", "swarmory_read", "swarmory_inbox"}
            assert call("swarmory_stop")["isError"]
            assert set(call("swarmory_read", view="actions")["structuredContent"]) == {"task-board.claim_next"}
            assert call("swarmory_act", action="task-board.open", key="nope", body={"title": "no"})["isError"]
            sub = {"name": "swarmory.inbox", "arguments": {}}
            send("events/poll", 2, **sub)
            cursor = recv()["result"]["cursor"]
            rt.op({"action": "steer", "key": "other", "to": "blue", "text": "private"})
            rt.op({"action": "steer", "key": "us", "to": "red", "text": "visible"})
            send("events/poll", 3, **sub, cursor=cursor)
            page = recv()["result"]
            assert [e["data"]["body"]["text"] for e in page["events"]] == ["visible"]
            assert not (tmp_path / "worker" / ".seen_cursor").exists()
            assert "private" not in json.dumps(call("swarmory_inbox", after=0))
            assert not (tmp_path / "worker" / ".seen_cursor").exists()
            assert "visible" in json.dumps(call("swarmory_inbox"))
            assert (tmp_path / "worker" / ".seen_cursor").exists()
            rt.act("bea", b'{"action":"task-board.open","key":"item","body":{"title":"Task"}}')
            req = {"action": "task-board.claim_next", "key": "claim"}
            result = call("swarmory_act", **req)["structuredContent"]
            assert result["result"]["id"] == "i1"
            assert result == call("swarmory_act", **req)["structuredContent"]
            # key is optional: omitting key auto-generates a unique idempotency key.
            rt.act("bea", b'{"action":"task-board.open","key":"item2","body":{"title":"Task 2"}}')
            auto_res = call("swarmory_act", action="task-board.claim_next")["structuredContent"]
            assert auto_res["result"]["id"] == "i2"
            rt.op({"action": "restart", "agent": "ada", "key": "restart"})
            assert call("swarmory_read")["isError"]
            send("events/poll", 4, **sub, cursor=page["cursor"])
            assert recv()["error"]["code"] == -32024


def test_operator_filters_reject_unknown_fields_and_omit_private_configuration(tmp_path):
    server = SwarmoryMCPServer()
    run = str(tmp_path)
    with Runtime(tmp_path, {"run_id": "explicit-id", "agents": [{"name": "a", "private_prompt": "SECRET"}]}, SEC) as rt:
        sub = {"name": "swarmory.run", "arguments": {"run": run}}
        start = rpc(server, "events/poll", **sub)["result"]
        rt.op({"action": "add", "key": "new", "agent": {"name": "b", "private_prompt": "SECRET",
                                                           "setup": {"private": "SECRET"}}})
        rt.op({"action": "steer", "key": "b", "to": "b", "text": "look"})
        pushed = rpc(server, "events/poll", **sub, cursor=start["cursor"])["result"]
        assert "SECRET" not in json.dumps(pushed)
        assert pushed["events"][0]["eventId"].startswith("explicit-id:")
        assert pushed["events"][0]["data"]["body"]["agent"]["name"] == "b"
        for unknown in ("scope", "anything", "read"):
            bad = rpc(server, "events/poll", name="swarmory.run", arguments={"run": run, unknown: "s"})
            assert bad["error"]["code"] == -32602
        page = server.call_tool("swarmory_inspect", {"run": run, "what": "events"})
        assert "SECRET" not in json.dumps(page)
        assert page["events"][-1]["topics"] == ["agent:b"]
        rt.end()
    reply = server.call_tool("swarmory_inspect", {"what": "events", "run": run, "after": page["cursor"],
                                                  "kinds": ["op.steer"], "wait_seconds": 10})
    assert reply["events"] == [] and reply["cursor"] == reply["last_seq"]


def test_stream_keeps_the_age_floor_across_internal_pages(tmp_path):
    with Runtime(tmp_path, CFG, SEC) as rt, pipe() as (send, receive):
        sub = {"name": "swarmory.run", "arguments": {"run": str(tmp_path)}}
        send("events/poll", 1, **sub)
        cursor = receive()["result"]["cursor"]
        old = time.time() - 60
        for i in range(518):
            rt.append("core", "notice", {"id": i}, ts=old)
        recent = rt.append("core", "notice", {"id": "current"})
        send("events/stream", 2, **sub, cursor=cursor, maxAgeMs=5000)
        assert receive()["params"]["truncated"]
        assert receive()["params"]["data"]["seq"] == recent.seq
        send("notifications/cancelled", requestId=2)


def test_supervisor_observes_a_worker_handoff_across_reconnect(tmp_path):
    config = tmp_path / "swarmory.toml"
    cmd = json.dumps(["{python}", str(Path(__file__).resolve())])
    config.write_text('kit = "team"\n[[extension]]\nuse = "git"\nenabled = false\n[[extension]]\nuse = "task-board"\n' + "".join(
        f'[[agent]]\nname="{name}"\nharness="mock"\ncmd={cmd}\n' for name in ("ada", "bea")
    ))
    with pipe(timeout=15) as (send, recv):
        def tool(name, **arguments):
            send("tools/call", name, name=name, arguments=arguments)
            reply = recv()["result"]
            assert not reply["isError"], reply
            return reply["structuredContent"]

        launch = tool("swarmory_run", config=str(config), out=str(tmp_path), goal="Wait for work", seconds=30)
        run = launch["run_dir"]
        kinds = ["a.task-board.open", "a.task-board.claim_next", "task-board.claimed", "a.task-board.close", "sys.end"]
        sub = {"name": "swarmory.run", "arguments": {"run": run, "kinds": kinds}}
        send("events/poll", "start", **sub)
        checkpoint = recv()["result"]["cursor"]
        steer = dict(run=run, to="ada", key="go", text="Hand off the parser")
        assert tool("swarmory_steer", **steer) == tool("swarmory_steer", **steer)
        with pipe(timeout=10) as (listen, read):
            listen("events/stream", "first", cursor=checkpoint, **sub)
            assert read()["method"] == "notifications/events/active"
            first = read()["params"]
            assert first["data"]["kind"] == "a.task-board.open" and first["data"]["by"] == "ada"

        # The observer went away. A new process can resume even if the claim is already committed.
        with pipe(timeout=10) as (listen, read):
            listen("events/stream", "second", cursor=first["cursor"], **sub)
            assert read()["method"] == "notifications/events/active"
            claim, receipt, close = [read()["params"]["data"] for _ in range(3)]
            assert [claim["kind"], receipt["kind"], close["kind"]] == kinds[1:4]
            assert claim["by"] == close["by"] == "bea" and receipt["on"] == claim["seq"]
            assert first["data"]["result"]["id"] == claim["result"]["id"] == close["body"]["id"]
            # A committed close is not proof that the worker completed its turn.
            after = close["seq"]
            while True:
                page = tool("swarmory_inspect", run=run, what="events", after=after, wait_seconds=5,
                            kinds=["sys.turn.end", "sys.worker_exit"])
                assert page["events"] and all(ev["kind"] == "sys.turn.end" for ev in page["events"]), page
                if any(ev["body"]["agent"] == "bea" and ev["body"]["status"] == "ok" for ev in page["events"]):
                    break
                after = page["cursor"]
            tool("swarmory_stop", run=run, reason="handoff_verified")
            end = read()["params"]["data"]
            assert end["kind"] == "sys.end" and end["body"]["reason"] == "handoff_verified"

        send("events/poll", "replay", cursor=checkpoint, **sub)
        events = recv()["result"]["events"]
        assert [ev["data"] for ev in events] == [first["data"], claim, receipt, close, end]


def test_direct_messaging_mcp_tools_without_channels(tmp_path):
    import os
    from swarmory.extensions import BoardExtension, MessageBoard, TaskBoard
    from test_harnesses import _LiveServer

    cfg = {"agents": [{"name": "ada"}, {"name": "bea"}, {"name": "cam"}]}
    exts = [MessageBoard(allow_dms=True, channels=False), TaskBoard(), BoardExtension()]
    with _LiveServer(Runtime(tmp_path, cfg, SEC, exts)) as live:
        rt = live.rt
        ada_env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": rt.agent_token("ada"),
                   "SWARMORY_AGENT": "ada", "SWARMORY_DIR": str(tmp_path / "ada")}
        bea_env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": rt.agent_token("bea"),
                   "SWARMORY_AGENT": "bea", "SWARMORY_DIR": str(tmp_path / "bea")}
        cam_env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": rt.agent_token("cam"),
                   "SWARMORY_AGENT": "cam", "SWARMORY_DIR": str(tmp_path / "cam")}
        with pipe(env=ada_env) as (send_a, recv_a), pipe(env=bea_env) as (send_b, recv_b), pipe(env=cam_env) as (send_c, recv_c):
            send_a("tools/list", 1)
            tools = {t["name"]: t for t in recv_a()["result"]["tools"]}
            assert {"send_message", "read_messages", "open_task", "claim_task", "release_task", "close_task", "list_tasks", "publish_finding", "read_board"} <= set(tools)
            assert "channel" not in tools["send_message"]["inputSchema"]["properties"]

            send_a("tools/call", 2, name="send_message", arguments={"text": "secret dm for @bea", "to": "bea"})
            sent = recv_a()["result"]
            assert not sent["isError"] and sent["structuredContent"]["kind"] == "a.message-board.send"

            # read_messages is non-consuming (does not create .seen_cursor) and enforces DM privacy (bea sees it, cam does not).
            send_b("tools/call", 3, name="read_messages", arguments={})
            inbox_b = recv_b()["result"]
            assert not inbox_b["isError"] and "secret dm for @bea" in json.dumps(inbox_b["structuredContent"])
            assert not (tmp_path / "bea" / ".seen_cursor").exists()

            send_c("tools/call", 4, name="read_messages", arguments={})
            inbox_c = recv_c()["result"]
            assert not inbox_c["isError"] and "secret dm for @bea" not in json.dumps(inbox_c["structuredContent"])

            # Direct native task & board tools
            send_a("tools/call", 5, name="open_task", arguments={"title": "Bench B1", "tags": ["opt"]})
            opened = recv_a()["result"]
            assert not opened["isError"] and opened["structuredContent"]["result"]["id"] == "i1"

            send_b("tools/call", 6, name="claim_task", arguments={"tags": ["opt"]})
            claimed = recv_b()["result"]
            assert not claimed["isError"] and claimed["structuredContent"]["result"]["id"] == "i1"

            send_b("tools/call", 7, name="release_task", arguments={"id": "i1", "note": "handoff"})
            assert not recv_b()["result"]["isError"]

            send_a("tools/call", 8, name="claim_task", arguments={"id": "i1"})
            assert not recv_a()["result"]["isError"]

            send_a("tools/call", 9, name="close_task", arguments={"id": "i1", "resolution": "done"})
            assert not recv_a()["result"]["isError"]

            send_a("tools/call", 10, name="publish_finding", arguments={"topic": "k1", "summary": "improved", "metrics": "1.2x"})
            assert not recv_a()["result"]["isError"]

            send_b("tools/call", 11, name="read_board", arguments={"topic": "k1"})
            board_b = recv_b()["result"]
            assert not board_b["isError"] and board_b["structuredContent"]["latest"]["k1"]["metrics"] == "1.2x"


def test_custom_extension_auto_exposes_symmetric_read_and_write_mcp_tools(tmp_path):
    import os
    from swarmory.core import BaseExtension, Event, RunView
    from test_harnesses import _LiveServer

    class MetricsExt(BaseExtension):
        name = "exp-metrics"
        actions = {"exp-metrics.log": {"metric": ("str", 64), "value": ("float", 0.0, 100.0)}}

        def __init__(self):
            self.rows: list[dict] = []

        def apply_event(self, ev: Event) -> None:
            if ev.kind == "a.exp-metrics.log":
                self.rows.append({"by": ev.by, **ev.body})

        def read_state(self, params: dict, view: RunView) -> dict:
            flt = params.get("metric")
            rows = [r for r in self.rows if not flt or r["metric"] == flt]
            return {"count": len(rows), "rows": rows}

    class NamedReadExt(BaseExtension):
        name = "custom-store"
        read_tool = {
            "name": "lookup_store",
            "description": "Look up a key.",
            "inputSchema": {"type": "object", "additionalProperties": False, "properties": {"k": {"type": "string"}}},
        }

        def read_state(self, params: dict, view: RunView) -> dict:
            return {"got": params.get("k")}

    class WriteOnlyExt(BaseExtension):
        name = "ping-only"
        actions = {"ping-only.hit": {"note": ("str", 32)}}

    cfg = {"agents": [{"name": "ada"}]}
    exts = [MetricsExt(), NamedReadExt(), WriteOnlyExt()]
    with _LiveServer(Runtime(tmp_path, cfg, SEC, exts)) as live:
        env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": live.rt.agent_token("ada"),
               "SWARMORY_AGENT": "ada", "SWARMORY_DIR": str(tmp_path / "ada")}
        with pipe(env=env) as (send, recv):
            send("tools/list", 1)
            tools = {t["name"]: t for t in recv()["result"]["tools"]}
            assert {"exp_metrics_log", "read_exp_metrics", "lookup_store", "ping_only_hit"} <= set(tools)
            assert "read_ping_only" not in tools
            assert tools["lookup_store"]["inputSchema"]["properties"] == {"k": {"type": "string"}}

            send("tools/call", 2, name="exp_metrics_log", arguments={"metric": "loss", "value": 0.42})
            assert not recv()["result"]["isError"]
            send("tools/call", 3, name="read_exp_metrics", arguments={"metric": "loss"})
            res = recv()["result"]
            assert not res["isError"] and res["structuredContent"] == {"count": 1, "rows": [{"by": "ada", "metric": "loss", "value": 0.42}]}
            send("tools/call", 4, name="lookup_store", arguments={"k": "alpha"})
            res2 = recv()["result"]
            assert not res2["isError"] and res2["structuredContent"] == {"got": "alpha"}


def test_standard_json_schema_actions_validate_expose_mcp_and_coerce_cli(tmp_path):
    import os
    import pytest
    from swarmory.cli import _parse_act_body
    from swarmory.core import BaseExtension, Event, Refusal, RunView
    from test_harnesses import _LiveServer

    class JsonSchemaExt(BaseExtension):
        name = "exp"
        actions = {
            "exp.record": {
                "type": "object",
                "description": "Record a benchmark metric.",
                "required": ["metric", "score"],
                "properties": {
                    "metric": {"type": "string", "minLength": 1, "maxLength": 32},
                    "score": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
                    "mode": {"type": "string", "enum": ["train", "eval"], "default": "eval"},
                    "meta_obj": {"type": "object", "properties": {"step": {"type": "integer", "minimum": 0}}},
                    "note": {"type": ["string", "null"]},
                },
            }
        }

        def __init__(self):
            self.items: list[dict] = []

        def apply_event(self, ev: Event) -> None:
            if ev.kind == "a.exp.record":
                self.items.append(ev.body)

        def read_state(self, params: dict, view: RunView) -> dict:
            return {"items": self.items}

    cfg = {"agents": [{"name": "ada"}]}
    with _LiveServer(Runtime(tmp_path, cfg, SEC, [JsonSchemaExt()])) as live:
        rt = live.rt
        # /guide renders cleanly for standard JSON Schema actions (never crashes with KeyError)
        from swarmory.client import AgentClient
        guide_md = AgentClient(live.url, rt.agent_token("ada"), "ada").fetch_text("/guide")
        assert "`exp.record`" in guide_md and "score number(0.0..1.0)" in guide_md and "tags?[]" in guide_md

        # CLI flag coercion against standard JSON Schema
        cli_body = _parse_act_body(
            "exp.record", None, None,
            ["--metric", "acc", "--score", "0.85", "--tags", "fast,v2", "--meta-obj", '{"step": 4}'],
            schemas=rt.action_schemas("ada"),
        )
        assert cli_body == {"metric": "acc", "score": 0.85, "tags": ["fast", "v2"], "meta_obj": {"step": 4}}

        # Direct runtime validation checks
        with pytest.raises(Refusal):
            rt.act("ada", json.dumps({"action": "exp.record", "key": "bad1", "body": {"metric": "acc", "score": 1.5}}).encode())
        with pytest.raises(Refusal):
            rt.act("ada", json.dumps({"action": "exp.record", "key": "bad2", "body": {"metric": "acc", "score": True}}).encode())
        with pytest.raises(Refusal):
            rt.act("ada", json.dumps({"action": "exp.record", "key": "bad3", "body": {"metric": "acc", "score": 0.5, "unknown": 1}}).encode())
        with pytest.raises(Refusal):
            rt.act("ada", json.dumps({"action": "exp.record", "key": "bad4", "body": {"metric": "a\x00b", "score": 0.5}}).encode())

        env = {**os.environ, "SWARMORY_SERVER_URL": live.url, "SWARMORY_TOKEN": rt.agent_token("ada"),
               "SWARMORY_AGENT": "ada", "SWARMORY_DIR": str(tmp_path / "ada")}
        with pipe(env=env) as (send, recv):
            send("tools/list", 1)
            tools = {t["name"]: t for t in recv()["result"]["tools"]}
            assert "exp_record" in tools and "read_exp" in tools
            assert tools["exp_record"]["description"] == "Record a benchmark metric."
            assert tools["exp_record"]["inputSchema"]["required"] == ["metric", "score"]
            assert tools["exp_record"]["inputSchema"]["properties"]["score"]["maximum"] == 1.0

            send("tools/call", 2, name="exp_record", arguments={
                "metric": "pass_at_1", "score": 0.9, "tags": ["opus"], "meta_obj": {"step": 10}, "note": None,
            })
            res = recv()["result"]
            assert not res["isError"]
            assert res["structuredContent"]["body"] == {
                "metric": "pass_at_1", "score": 0.9, "tags": ["opus"], "mode": "eval",
                "meta_obj": {"step": 10}, "note": None,
            }

            send("tools/call", 3, name="read_exp", arguments={})
            rd = recv()["result"]
            assert not rd["isError"] and len(rd["structuredContent"]["items"]) == 1


if __name__ == "__main__":
    # A deterministic replacement for model inference. Each worker has its own real MCP subprocess.
    from swarmory.worker import AgentWorker

    worker = AgentWorker()
    with pipe() as (send, recv):
        def act(action, **body):
            send("tools/call", action, name="swarmory_act", arguments={"action": action, "key": action, "body": body})
            reply = recv()["result"]
            assert not reply["isError"], reply
            return reply["structuredContent"]

        def session(turn, prompt):
            if worker.agent == "ada" and "Hand off the parser" in prompt:
                act("task-board.open", title="Parse a record")
            if worker.agent == "bea" and "ada a.task-board.open]" in prompt:
                issue = act("task-board.claim_next")["result"]
                act("task-board.close", id=issue["id"])
            return 0, [], None, ""

        worker.run_session = session
        worker.live()

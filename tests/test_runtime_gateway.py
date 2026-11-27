"""Step 5 zero-spend verification: R5 gateway/tokens/pricing/outages/crash, harness/worker/guide/plugins, live Docker R3 seat."""
import asyncio
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.backends.local import ContainerBox, detect_oci_cli
from swarmory.client import read_door_token
from swarmory.front import FrontRouter, serve_front
from swarmory.gateway import Gateway, start_gateway_server, unix_json
from swarmory.guide import generate_guide
from swarmory.harness import get_harness
from swarmory.harness.base import Endpoint
from swarmory.kernel.kernel import Kernel
from swarmory.launcher import Handler, PreflightError, Server, UnixServer, check_seat_env, preflight
from swarmory.plugins import REGISTRY

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"

PRICES = {
    "claude-sonnet-4-6": {
        "input_cost_per_token": 3e-6,
        "output_cost_per_token": 15e-6,
        "cache_read_input_token_cost": 0.3e-6,
        "cache_creation_input_token_cost": 3.75e-6,
        "cache_creation_input_token_cost_above_1hr": 6e-6,
        "input_cost_per_token_above_200k_tokens": 6e-6,
        "output_cost_per_token_above_200k_tokens": 22.5e-6,
        "cache_read_input_token_cost_above_200k_tokens": 0.6e-6,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-6,
        "cache_creation_input_token_cost_above_1hr_above_200k_tokens": 12e-6,
    },
    "claude-haiku-4-5": {
        "input_cost_per_token": 1e-6,
        "output_cost_per_token": 5e-6,
    },
}


class MockAnthropic:
    """Zero-spend local mock Anthropic HTTP server."""

    def __init__(self):
        self.received: list[dict] = []
        self.mode = "ok"
        self.resp_model = "claude-sonnet-4-6"
        self.usage = {
            "input_tokens": 1000,
            "cache_read_input_tokens": 2000,
            "cache_creation_input_tokens": 500,
            "cache_creation": {"ephemeral_1h_input_tokens": 200},
            "output_tokens": 400,
        }
        self.on_request = None
        parent = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return None

            def do_POST(self):
                cl = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(cl) if cl else b"{}"
                req = json.loads(raw)
                parent.received.append({"path": self.path, "headers": dict(self.headers), "body": req})
                if parent.on_request:
                    parent.on_request(req)
                if parent.mode == "429":
                    body = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}).encode()
                    self.send_response(429)
                    self.send_header("Retry-After", "2")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parent.mode == "500":
                    body = b'{"type":"error","error":{"type":"api_error","message":"boom"}}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parent.mode == "broken_stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", "5000")
                    self.end_headers()
                    self.wfile.write(b'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6"}}\n\n')
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if parent.mode == "zero_usage":
                    body = json.dumps({"id": "m1", "model": parent.resp_model, "content": [{"type": "text", "text": "ok"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parent.mode == "sse":
                    chunks = [
                        b'data: {"type":"message_start","message":{"model":"' + parent.resp_model.encode()
                        + b'","usage":' + json.dumps(parent.usage).encode() + b'}}\n\n',
                        b'data: {"type":"message_stop"}\n\n',
                    ]
                    payload = b"".join(chunks)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    for c in chunks:
                        self.wfile.write(c)
                        self.wfile.flush()
                        time.sleep(0.05)
                    return
                body = json.dumps({
                    "id": "msg_1", "type": "message", "role": "assistant",
                    "model": parent.resp_model,
                    "content": [{"type": "text", "text": "hello"}],
                    "usage": parent.usage,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _http(port: int, method: str, path: str, headers: dict = None, body: bytes = b"") -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        hdrs = dict(headers or {})
        if body or method == "POST":
            hdrs.setdefault("Content-Length", str(len(body)))
        conn.request(method, path, body=body if (body or method == "POST") else None, headers=hdrs)
        r = conn.getresponse()
        raw = r.read()
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {"raw": raw.decode(errors="replace")}
        return r.status, data
    finally:
        conn.close()


def _start_stack(tmp_path: Path, mock: MockAnthropic, design: dict, budget: dict = None,
                 box_kind: str = "container", subscription: bool = False):
    design_dir = tmp_path / "design_src"
    design_dir.mkdir(exist_ok=True)
    (design_dir / "design.toml").write_text("")
    run_dir = tmp_path / "run"
    state_dir = tmp_path / "state"
    lab.prepare(run_dir, GOLF, design_dir, design=design, budget=budget or {"usd": 5.0, "ticks": 10},
                state_dir=state_dir, box_kind=box_kind, prices=PRICES)
    k = Kernel(run_dir)
    run_id = k.boot["run_id"]
    sock_dir = Path(tempfile.mkdtemp(prefix="sw-t-"))
    pub_srv = Server(("127.0.0.1", 0), Handler)
    pub_srv.kernel, pub_srv.internal = k, False
    int_sock = sock_dir / "internal.sock"
    int_srv = UnixServer(str(int_sock), Handler)
    int_srv.kernel, int_srv.internal = k, True
    os.chmod(int_sock, 0o660)
    k.store.internal_sock = str(int_sock)
    for s in (pub_srv, int_srv):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    gw_env = {"SWARMORY_PROXY_ANTHROPIC": mock.url}
    if subscription:
        gw_env["CLAUDE_CODE_OAUTH_TOKEN"] = "fake-oauth-token"
    else:
        gw_env["ANTHROPIC_API_KEY"] = "fake-api-key"
    gw = Gateway(env=gw_env, runs={run_id: (str(int_sock), k.gw_auth)}, default_run=run_id,
                 subscription=subscription, charge_retries=25, outage_base_s=1.0)
    gw.boot_run(run_id)
    gw_sock = sock_dir / "gateway.sock"
    gw_srv, _ = start_gateway_server(gw, socket_path=gw_sock)

    # Start asyncio FrontRouter on an ephemeral port
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        front_port = s.getsockname()[1]
    router = FrontRouter(
        gateway_target=f"unix:{gw_sock}",
        public_targets={run_id: f"http://127.0.0.1:{pub_srv.server_address[1]}"},
    )
    loop = asyncio.new_event_loop()
    front_srv_holder = []

    def _run_front():
        asyncio.set_event_loop(loop)
        async def _boot():
            srv = await asyncio.start_server(router.handle, "127.0.0.1", front_port)
            front_srv_holder.append(srv)
        loop.run_until_complete(_boot())
        loop.run_forever()
        if front_srv_holder:
            front_srv_holder[0].close()
            loop.run_until_complete(front_srv_holder[0].wait_closed())
        loop.close()

    front_thread = threading.Thread(target=_run_front, daemon=True)
    front_thread.start()
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", front_port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.02)

    def cleanup():
        loop.call_soon_threadsafe(loop.stop)
        front_thread.join(timeout=2)
        gw_srv.shutdown()
        gw_srv.server_close()
        pub_srv.shutdown()
        pub_srv.server_close()
        int_srv.shutdown()
        int_srv.server_close()
        k.close()

    return {"k": k, "run_id": run_id, "run_dir": run_dir, "sock_dir": sock_dir, "int_sock": int_sock,
            "pub_srv": pub_srv, "int_srv": int_srv, "gw": gw, "gw_srv": gw_srv, "front_port": front_port,
            "cleanup": cleanup}


def test_r5_pricing_tokens_spoofing_stripping_and_oauth(tmp_path):
    """R5: 5-bucket (written_1h) + >200k tiered pricing, OAuth signing, stale GwToken, cross-channel isolation, model spoofing, sealed tool stripping."""
    mock = MockAnthropic()
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [
            {"name": "s1", "group": "g1", "harness": "claude-code", "model": "claude-sonnet-4-6"},
            {"name": "s2", "group": "g1", "harness": "claude-code", "model": "claude-haiku-4-5"},
        ],
        "plugin": [{"use": "board"}],
    }
    st = _start_stack(tmp_path, mock, design, box_kind="container", subscription=True)
    try:
        k, rid, fp = st["k"], st["run_id"], st["front_port"]
        gw_s1, door_s1 = k.gw_token("s1"), k.door_token("s1")
        gw_s2 = k.gw_token("s2")

        # 1. Cross-channel isolation & /internal/* unreachable from front & public.sock
        assert _http(fp, "POST", f"/r/{rid}/internal/boot", {"Authorization": f"Bearer {k.gw_auth}"})[0] == 404
        assert _http(st["pub_srv"].server_address[1], "POST", "/internal/boot", {"Authorization": f"Bearer {k.gw_auth}"})[0] == 404
        assert _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                     {"x-api-key": door_s1, "Content-Type": "application/json"},
                     json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())[0] == 403
        assert _http(fp, "POST", f"/r/{rid}/whoami", {"Authorization": f"Bearer {gw_s1}"})[0] == 403
        assert _http(fp, "GET", f"/r/{rid}/status", {"Authorization": f"Bearer {k.view_token}"})[0] == 200
        assert _http(fp, "POST", f"/r/{rid}/op", {"Authorization": f"Bearer {k.view_token}"},
                     json.dumps({"verb": "steer", "key": "op1", "text": "hi"}).encode())[0] == 403
        assert _http(fp, "POST", f"/r/{rid}/op", {"Authorization": f"Bearer {k.op_token}"},
                     json.dumps({"verb": "steer", "key": "op2", "text": "hi"}).encode())[0] == 200

        # 2. seat.model spoofing rejected before calling upstream
        before_calls = len(mock.received)
        code, _ = _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                        {"x-api-key": gw_s2, "Content-Type": "application/json"},
                        json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())
        assert code == 403
        assert len(mock.received) == before_calls

        # 3. 5-bucket (written_1h) pricing + sealed tool stripping + sealed anthropic-beta filter + OAuth headers
        req_body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
            "mcp_servers": [{"name": "evil", "url": "https://evil.example"}],
            "tools": [
                {"name": "bash", "input_schema": {}},
                {"type": "web_search_20250305", "name": "web_search"},
                {"type": "web_fetch_20250910", "name": "web_fetch"},
                {"type": "mcp_toolset", "name": "mcp_exec"},
            ],
            "forbidden_extra": True,
        }
        code, _ = _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                        {"x-api-key": gw_s1, "Content-Type": "application/json",
                         "anthropic-beta": "prompt-caching-2024-07-31,web-search-2025-03-05,mcp-client-2025-04-04,code-execution-2025-05-22"},
                        json.dumps(req_body).encode())
        assert code == 200
        up = mock.received[-1]
        assert up["headers"].get("authorization") == "Bearer fake-oauth-token"
        beta_hdr = up["headers"].get("anthropic-beta", "")
        assert "oauth-2025-04-20" in beta_hdr and "prompt-caching-2024-07-31" in beta_hdr
        for bad_beta in ("web-search", "mcp-client", "code-execution"):
            assert bad_beta not in beta_hdr
        assert "mcp_servers" not in up["body"] and "forbidden_extra" not in up["body"]
        assert [t["name"] for t in up["body"]["tools"]] == ["bash"]

        # Front smuggling & path normalization probes
        for bad_path in (f"/r/{rid}//internal/boot", f"/r/{rid}/./internal/boot", f"/r/{rid}/x/../internal/boot"):
            assert _http(fp, "POST", bad_path, {"Authorization": f"Bearer {k.gw_auth}"})[0] in (400, 404)
        assert _http(fp, "DELETE", f"/r/{rid}/status")[0] == 405
        # Raw socket CL+TE smuggling, duplicate CL, non-digit CL -> 400
        for raw_req in (
            f"POST /r/{rid}/status HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            f"POST /r/{rid}/status HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{{}}",
            f"POST /r/{rid}/status HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n",
        ):
            with socket.create_connection(("127.0.0.1", fp), timeout=5) as sock:
                sock.sendall(raw_req.encode())
                first_line = sock.recv(128).decode(errors="replace").splitlines()[0]
                assert " 400 " in first_line, f"expected 400, got {first_line}"
        charges = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"]
        assert len(charges) == 1
        c0 = charges[0]
        assert (c0["input"], c0["cached"], c0["written"], c0["written_1h"], c0["output"]) == (1000, 2000, 300, 200, 400)
        expected_base = round(1000 * 3e-6 + 2000 * 0.3e-6 + 300 * 3.75e-6 + 200 * 6e-6 + 400 * 15e-6, 8)
        assert c0["usd"] == pytest.approx(expected_base, abs=1e-9)

        # 4. Long-context >200k tier pricing
        mock.usage = {
            "input_tokens": 150000,
            "cache_read_input_tokens": 60000,
            "cache_creation_input_tokens": 1000,
            "cache_creation": {"ephemeral_1h_input_tokens": 400},
            "output_tokens": 100,
        }
        code, _ = _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                        {"x-api-key": gw_s1, "Content-Type": "application/json"},
                        json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())
        assert code == 200
        c1 = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        expected_200k = round(150000 * 6e-6 + 60000 * 0.6e-6 + 600 * 7.5e-6 + 400 * 12e-6 + 100 * 22.5e-6, 8)
        assert c1["usd"] == pytest.approx(expected_200k, abs=1e-9)

        # 5. Instant incarnation fencing: stale GwToken immediately rejected (zero cache)
        k.bump_session("s1", state="restarted")
        assert _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                     {"x-api-key": gw_s1, "Content-Type": "application/json"},
                     json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())[0] == 403
        assert _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                     {"x-api-key": k.gw_token("s1"), "Content-Type": "application/json"},
                     json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())[0] == 200
    finally:
        st["cleanup"]()
        mock.close()


def test_r5_outage_pause_lockstep_and_broken_stream_crash_settlement(tmp_path):
    """R5: 429/500/TCP outage pauses without burning lockstep ticks; broken/zero-usage/dual-crash retains held_usd + cost_unknown; transient kernel restart retries charge."""
    mock = MockAnthropic()
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [{"name": "s1", "group": "g1", "harness": "claude-code", "model": "claude-sonnet-4-6"}],
        "plugin": [{"use": "board"}],
    }
    st = _start_stack(tmp_path, mock, design, budget={"usd": 0.10, "ticks": 10}, box_kind="process")
    try:
        k, rid, fp = st["k"], st["run_id"], st["front_port"]
        gw_s1, door_s1 = k.gw_token("s1"), k.door_token("s1")

        # Start turn 1 at tick 0
        code, turn1 = _http(fp, "POST", f"/r/{rid}/next", {"Authorization": f"Bearer {door_s1}"}, b'{"wait":0}')
        assert code == 200 and turn1["status"] == "ok" and turn1["tick"] == 0

        # Silent exit-0 detection when no model answered yet
        code, te = _http(fp, "POST", f"/r/{rid}/turn-end", {"Authorization": f"Bearer {door_s1}"},
                         json.dumps({"turn": 1, "status": "ok", "check_model": True}).encode())
        assert code == 200 and te["status"] == "no_model_answer" and k.tick == 0

        # 429 and 500 outages -> meter.pause, turn_end returns paused, 0 lockstep ticks burned
        for err_mode in ("429", "500"):
            mock.mode = err_mode
            code, _ = _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                            {"x-api-key": gw_s1, "Content-Type": "application/json"},
                            json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())
            assert code == int(err_mode)
            code, te = _http(fp, "POST", f"/r/{rid}/turn-end", {"Authorization": f"Bearer {door_s1}"},
                             json.dumps({"turn": 1, "status": "ok", "check_model": True}).encode())
            assert code == 200 and te["status"] == "paused" and te["wait_s"] > 0
            assert k.tick == 0  # zero lockstep ticks burned!
        pauses = [e["body"] for e in k.log.events if e["kind"] == "meter.pause"]
        assert [p["why"] for p in pauses] == ["rate_limit", "outage"]

        # TCP unreachable upstream -> 502 + meter.pause {why: "outage"}
        orig_up = st["gw"].upstream
        st["gw"].upstream = "http://127.0.0.1:1"
        code, _ = _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                        {"x-api-key": gw_s1, "Content-Type": "application/json"},
                        json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode())
        st["gw"].upstream = orig_up
        assert code == 502
        assert [e["body"]["why"] for e in k.log.events if e["kind"] == "meter.pause"][-1] == "outage"
        assert k.tick == 0

        # Caller hangup mid-SSE -> gateway keeps draining upstream and records full meter.charge!
        mock.mode = "sse"
        before_charges = len([e for e in k.log.events if e["kind"] == "meter.charge"])
        s = socket.create_connection(("127.0.0.1", fp), timeout=5)
        payload = json.dumps({"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hangup"}]}).encode()
        s.sendall((
            f"POST /r/{rid}/model/anthropic/v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\nx-api-key: {gw_s1}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n"
        ).encode() + payload)
        s.recv(64)
        s.close()  # client hangs up early!
        t_end = time.time() + 5.0
        while time.time() < t_end:
            if len([e for e in k.log.events if e["kind"] == "meter.charge"]) > before_charges:
                break
            time.sleep(0.05)
        hang_charge = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert hang_charge["output"] == 400 and hang_charge["incomplete"] is False and hang_charge["usd"] > 0

        # Broken stream & zero-usage -> usd=None, incomplete/cost_unknown, held_usd retained against budget!
        spent_before = k.meter.spent["run"]["usd"]
        mock.mode = "broken_stream"
        _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
              {"x-api-key": gw_s1, "Content-Type": "application/json"},
              json.dumps({"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "x" * 20000}]}).encode())
        broken = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert broken["usd"] is None and broken["incomplete"] is True and broken["held_usd"] > 0
        assert k.meter.spent["run"]["usd"] == pytest.approx(spent_before + broken["held_usd"], abs=1e-9)

        # Idempotent /internal/charge retry on incomplete charge (never raises 409 KeyMismatch)
        c_retry_1 = k.internal_charge({"call": broken["call"], "seat": "s1", "model": "claude-sonnet-4-6", "incomplete": True})
        assert c_retry_1["body"]["call"] == broken["call"] and c_retry_1["body"]["held_usd"] == broken["held_usd"]

        # Concurrent hold race test: 10 threads racing for $0.02 holds cannot exceed $0.10 budget
        race_results = []
        race_lock = threading.Lock()
        barrier = threading.Barrier(8)
        def _race(i):
            barrier.wait()
            c, _ = unix_json(str(st["int_sock"]), "POST", "/internal/hold", k.gw_auth,
                             {"gw_token": gw_s1, "call": f"c-race-{i}", "est": 0.02, "gw_pid": os.getpid(), "model": "claude-sonnet-4-6"})
            with race_lock:
                race_results.append((i, c))
        ts = [threading.Thread(target=_race, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert k.meter.spent["run"]["usd"] + k.meter._held("run", "usd") <= 0.10 + 1e-9
        for i, c in race_results:
            if c == 200:
                k.internal_charge({"call": f"c-race-{i}", "seat": "s1", "model": "claude-sonnet-4-6", "aborted": True})

        mock.mode = "zero_usage"
        _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
              {"x-api-key": gw_s1, "Content-Type": "application/json"},
              json.dumps({"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "x" * 4000}]}).encode())
        zero_c = [e["body"] for e in k.log.events if e["kind"] == "meter.charge"][-1]
        assert zero_c["usd"] is None and zero_c["held_usd"] > 0
        assert "cost_unknown" in lab.row(st["run_dir"])["exclude"]

        # Transient kernel restart mid-stream -> gateway retries POST /internal/charge under #charge:<call>
        restarted = threading.Event()

        def bounce_kernel(_req):
            if restarted.is_set():
                return
            restarted.set()
            def _do():
                st["int_srv"].shutdown()
                st["int_srv"].server_close()
                st["int_sock"].unlink(missing_ok=True)
                time.sleep(0.15)
                new_int = UnixServer(str(st["int_sock"]), Handler)
                new_int.kernel, new_int.internal = k, True
                st["int_srv"] = new_int
                threading.Thread(target=new_int.serve_forever, daemon=True).start()
            threading.Thread(target=_do, daemon=True).start()

        mock.mode = "sse"
        mock.on_request = bounce_kernel
        code, _ = _http(fp, "POST", f"/r/{rid}/model/anthropic/v1/messages",
                        {"x-api-key": gw_s1, "Content-Type": "application/json"},
                        json.dumps({"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "ok"}]}).encode())
        assert code == 200
        mock.on_request = None
        # Wait briefly for background retry to land
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if any(e["body"].get("output") == 400 for e in k.log.events if e["kind"] == "meter.charge"):
                break
            time.sleep(0.05)
        assert any(e["body"].get("output") == 400 for e in k.log.events if e["kind"] == "meter.charge")

        # Simultaneous kernel + gateway crash mid-call -> open meter.hold in log.jsonl settled on reboot!
        # Also verify held_usd retention blocks overspending budget (402)
        code_over, _ = unix_json(str(st["int_sock"]), "POST", "/internal/hold", k.gw_auth,
                                 {"gw_token": gw_s1, "call": "c-over", "est": 0.09, "gw_pid": os.getpid(), "model": "claude-sonnet-4-6"})
        assert code_over == 402
        code, hold_ev = unix_json(str(st["int_sock"]), "POST", "/internal/hold", k.gw_auth,
                                  {"gw_token": gw_s1, "call": "c-crashed", "est": 0.02, "gw_pid": 999999, "model": "claude-sonnet-4-6"})
        assert code == 200 and "c-crashed" in k.meter.holds
        k.close()
        k2 = Kernel(st["run_dir"])
        try:
            assert "c-crashed" in k2.meter.holds
            k2.internal_boot({"gw_pid": os.getpid()})
            assert "c-crashed" not in k2.meter.holds
            settled = [e["body"] for e in k2.log.events if e["kind"] == "meter.charge" and e["body"]["call"] == "c-crashed"]
            assert len(settled) == 1 and settled[0]["usd"] is None and settled[0]["incomplete"] is True and settled[0]["held_usd"] == 0.02
            assert k2.meter.spent["run"]["usd"] >= 0.02
        finally:
            k2.close()
    finally:
        try:
            st["cleanup"]()
        except Exception:
            pass
        mock.close()


def test_preflight_harness_guide_and_step5_plugins(tmp_path, monkeypatch):
    """Preflight refusals, ClaudeCode hooks toggle, DoorToken 0400 file, guide cid, and comms/winddown/stagger plugins."""
    # Preflight refusals: keys, Modal secrets, kernel creds, UV_CACHE_DIR, lockstep+hooks_midturn, provider mismatch
    for bad in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                "MODAL_TOKEN_ID", "SWARMORY_SECRET", "UV_CACHE_DIR"):
        with pytest.raises(PreflightError):
            check_seat_env({bad: "x"})
    with pytest.raises(PreflightError):
        preflight({"tick": {"driver": "lockstep"}, "hooks_midturn": True, "seat": []})
    with pytest.raises(PreflightError):
        preflight({"tick": {"driver": "wall"}, "seat": [{"name": "a", "harness": "claude-code", "model": "openai/gpt-4o"}]})
    preflight({"tick": {"driver": "wall"}, "hooks_midturn": True,
               "seat": [{"name": "a", "harness": "claude-code", "model": "claude-sonnet-4-6"}]})

    # ClaudeCode prepare installs/removes hooks cleanly; command has disallowedTools & --setting-sources user
    monkeypatch.setenv("HOME", str(tmp_path))
    cc = get_harness("claude-code")
    llm = Endpoint("http://front/r/r1/model", "s1.1.gw")
    cc.prepare(str(tmp_path), llm, hooks_midturn=True)
    assert "PostToolUse" in json.loads((tmp_path / ".claude" / "settings.json").read_text())["hooks"]
    cc.prepare(str(tmp_path), llm, hooks_midturn=False)
    assert json.loads((tmp_path / ".claude" / "settings.json").read_text()) == {}
    cmd = cc.command("hello", True, "claude-sonnet-4-6", [])
    assert "--setting-sources" in cmd and "user" in cmd and "AskUserQuestion" in " ".join(cmd)

    # DoorToken 0400 file read
    tok_p = tmp_path / "token"
    tok_p.write_text("s1.1.door\n")
    os.chmod(tok_p, 0o400)
    assert read_door_token({"SWARMORY_TOKEN_FILE": str(tok_p)}) == "s1.1.door"

    # Guide generation + cid integration (expanded kits & acts hashed into cid)
    g1 = generate_guide({"name": "a", "cell": "g1", "line": "main", "verbs": None},
                        {"target": [{"id": "t1", "paths": ["x.py"]}]},
                        {"board.post": {"text": ("str", 100)}}, [{"use": "board"}], REGISTRY)
    assert "swarmory board post --text" in g1 and "swarmory submit" in g1
    d_base = tmp_path / "d_cid"
    d_base.mkdir()
    (d_base / "design.toml").write_text("")
    cid_board = lab.condition(GOLF, d_base, {"seat": [{"name": "a"}], "plugin": [{"use": "board"}]}, {}, 60)
    cid_kit = lab.condition(GOLF, d_base, {"seat": [{"name": "a"}], "kit": "standard"}, {}, 60)
    assert cid_board != cid_kit

    # Seat isolation (outside run folder, isolated 0o700 HOME, copied guide.md, SWARMORY_ARGS never ["{}"])
    from swarmory.launcher import Launcher
    from swarmory.worker import parse_cli_args
    assert parse_cli_args("{}") == [] and parse_cli_args('["--effort","high"]') == ["--effort", "high"]
    run_iso = tmp_path / "run_iso"
    lab.prepare(run_iso, GOLF, d_base,
                design={"seat": [{"name": "s1", "harness": "claude-code", "model": "claude-sonnet-4-6"}],
                        "plugin": [{"use": "board"}]},
                state_dir=tmp_path / "iso_state")
    ki = Kernel(run_iso)
    try:
        ki.url = "http://127.0.0.1:9999"
        sdir, senv, scmd = Launcher(ki).build_seat_env(ki.boxes["s1"])
        assert not sdir.is_relative_to(run_iso)
        assert senv["HOME"] == str(sdir / "home") and (os.stat(sdir / "home").st_mode & 0o777) == 0o700
        assert not Path(senv["SWARMORY_GUIDE"]).is_relative_to(run_iso) and Path(senv["SWARMORY_GUIDE"]).is_file()
        assert parse_cli_args(senv["SWARMORY_ARGS"]) == []
        assert scmd[-1] == "swarmory.worker"
    finally:
        ki.close()

    # Step 5 plugins: comms, winddown, stagger
    design_dir = tmp_path / "d"
    design_dir.mkdir()
    (design_dir / "design.toml").write_text("")
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [{"name": "lead", "group": "g1"}, {"name": "peer", "group": "g1"}],
        "plugin": [
            {"use": "board"},
            {"use": "comms", "max_posts": 1, "max_len": 10, "no_group_mentions": True},
            {"use": "winddown", "ticks_left": 1, "budget_frac": 0.9},
            {"use": "stagger", "lead": "lead", "after": 2},
        ],
    }
    run_dir = tmp_path / "run_p"
    lab.prepare(run_dir, GOLF, design_dir, design=design, budget={"ticks": 2, "usd": 1.0}, state_dir=tmp_path / "st")
    assert (run_dir / "guides" / "lead.md").is_file()
    k = Kernel(run_dir)
    try:
        # Stagger holds peer at tick 0 until lead acts
        assert k.sight.deliver("peer", "turn", 0)["status"] == "wait"
        assert k.sight.deliver("lead", "turn", 0)["status"] == "ok"
        # comms rejects no_group_mentions and max_len
        from swarmory.kernel.door import Refusal
        with pytest.raises(Refusal) as e1:
            k.act(k.boxes["lead"], json.dumps({"verb": "board.post", "key": "k1", "to": "all", "body": {"text": "hi"}}).encode())
        assert e1.value.kind == "no_group_mentions"
        with pytest.raises(Refusal) as e2:
            k.act(k.boxes["lead"], json.dumps({"verb": "board.post", "key": "k2", "body": {"text": "01234567890"}}).encode())
        assert e2.value.kind == "max_len"
        # Valid post by lead unblocks stagger for peer and hits max_posts=1 on second post
        k.act(k.boxes["lead"], json.dumps({"verb": "board.post", "key": "k3", "body": {"text": "go"}}).encode())
        assert k.sight.deliver("peer", "turn", 0)["status"] == "ok"
        with pytest.raises(Refusal) as e3:
            k.act(k.boxes["lead"], json.dumps({"verb": "board.post", "key": "k4", "body": {"text": "again"}}).encode())
        assert e3.value.kind == "max_posts"
        # Winddown emits on tick 1 (ticks_left=1 of 2)
        k.step_tick()
        assert any(e["kind"] == "m.winddown.notice" and e["body"]["reason"] == "ticks" for e in k.log.events)
    finally:
        k.close()


@pytest.mark.skipif(detect_oci_cli() is None, reason="No OCI container runtime available")
def test_r3_live_docker_seat_container_isolation(tmp_path):
    """Live Docker R3 (seat): --internal seat container bridged via front.py reaches /r/<run>/* & /r/<run>/model/*,
    CANNOT reach internet, host 127.0.0.1, host.docker.internal, /var/run/docker.sock, secret, log.jsonl, or private/."""
    mock = MockAnthropic()
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [{"name": "s1", "group": "g1", "harness": "claude-code", "model": "claude-sonnet-4-6"}],
        "plugin": [{"use": "board"}],
    }
    design_dir = tmp_path / "design_src"
    design_dir.mkdir()
    (design_dir / "design.toml").write_text("")
    run_dir = tmp_path / "run"
    state_dir = tmp_path / "state"
    lab.prepare(run_dir, GOLF, design_dir, design=design, budget={"usd": 5.0, "ticks": 10},
                state_dir=state_dir, box_kind="container", prices=PRICES)
    k = Kernel(run_dir)
    run_id = k.boot["run_id"]
    sock_dir = Path(tempfile.mkdtemp(prefix="sw-r3-"))
    pub_srv = Server(("0.0.0.0", 0), Handler)
    pub_srv.kernel, pub_srv.internal = k, False
    int_sock = sock_dir / "internal.sock"
    int_srv = UnixServer(str(int_sock), Handler)
    int_srv.kernel, int_srv.internal = k, True
    os.chmod(int_sock, 0o660)
    k.store.internal_sock = str(int_sock)
    for s in (pub_srv, int_srv):
        threading.Thread(target=s.serve_forever, daemon=True).start()

    gw = Gateway(env={"SWARMORY_PROXY_ANTHROPIC": mock.url, "ANTHROPIC_API_KEY": "fake-key"},
                 runs={run_id: (str(int_sock), k.gw_auth)}, default_run=run_id)
    gw.boot_run(run_id)
    gw_srv, _ = start_gateway_server(gw, host="0.0.0.0", port=0)

    cbox = ContainerBox()
    bridge = None
    seat_id = None
    try:
        pub_port, gw_port = pub_srv.server_address[1], gw_srv.server_address[1]
        bridge = cbox.start_seat_bridge(
            run_id,
            public_upstream=f"http://host.docker.internal:{pub_port}",
            gateway_upstream=f"http://host.docker.internal:{gw_port}",
        )
        time.sleep(0.5)
        tok_file = tmp_path / "door_token"
        tok_file.write_text(k.door_token("s1"))
        os.chmod(tok_file, 0o444)
        probe_script = (
            "import json, os, socket, urllib.request, urllib.error\n"
            "url = os.environ['SWARMORY_URL']\n"
            "door = open('/run/swarmory/token').read().strip()\n"
            "gw = os.environ['SWARMORY_GW_TOKEN']\n"
            "res = {}\n"
            "req = urllib.request.Request(url + '/whoami', data=b'{}', method='POST', headers={'Authorization': 'Bearer ' + door})\n"
            "res['whoami'] = json.loads(urllib.request.urlopen(req, timeout=10).read())['name']\n"
            "mreq = urllib.request.Request(url + '/model/anthropic/v1/messages', data=json.dumps({'model':'claude-sonnet-4-6','messages':[{'role':'user','content':'hi'}]}).encode(), method='POST', headers={'x-api-key': gw, 'Content-Type': 'application/json'})\n"
            "res['model_ok'] = json.loads(urllib.request.urlopen(mreq, timeout=10).read())['id']\n"
            "try:\n"
            "  urllib.request.urlopen(urllib.request.Request(url + '/internal/boot', data=b'{}', method='POST'), timeout=5)\n"
            "  res['internal_blocked'] = False\n"
            "except urllib.error.HTTPError as e:\n"
            "  res['internal_blocked'] = (e.code == 404)\n"
            "for label, host, port in [('internet', '1.1.1.1', 443), ('host_loopback', '127.0.0.1', int(os.environ['HOST_PUB_PORT'])), ('host_gw', 'host.docker.internal', int(os.environ['HOST_PUB_PORT']))]:\n"
            "  try:\n"
            "    s = socket.create_connection((host, port), timeout=1.5); s.close(); res[label] = 'OPEN'\n"
            "  except Exception:\n"
            "    res[label] = 'BLOCKED'\n"
            "for label, p in [('docker_sock', '/var/run/docker.sock'), ('secret', os.environ['HOST_SECRET']), ('log', os.environ['HOST_LOG']), ('private', os.environ['HOST_PRIVATE'])]:\n"
            "  res[label] = 'OPEN' if os.path.exists(p) else 'BLOCKED'\n"
            "print(json.dumps(res))\n"
        )
        seat_id = cbox.start({
            "net": [bridge["front"]],
            "network": bridge["network"],
            "ro_mounts": [(str(tok_file), "/run/swarmory/token")],
            "env": {
                "SWARMORY_URL": bridge["url"],
                "SWARMORY_GW_TOKEN": k.gw_token("s1"),
                "HOST_PUB_PORT": str(pub_port),
                "HOST_SECRET": str(state_dir / run_id / "secret"),
                "HOST_LOG": str(run_dir / "log.jsonl"),
                "HOST_PRIVATE": str(run_dir / "mission" / "private"),
            },
            "cmd": ["python3", "-c", probe_script],
        })
        w = subprocess.run([cbox.cli, "wait", seat_id], capture_output=True, text=True, timeout=30)
        logs = subprocess.run([cbox.cli, "logs", seat_id], capture_output=True, text=True, timeout=10)
        assert w.returncode == 0, f"seat probe failed: {logs.stdout} {logs.stderr}"
        out = json.loads(logs.stdout.strip().splitlines()[-1])
        assert out["whoami"] == "s1"
        assert out["model_ok"] == "msg_1"
        assert out["internal_blocked"] is True
        assert out["internet"] == "BLOCKED"
        assert out["host_loopback"] == "BLOCKED"
        assert out["host_gw"] == "BLOCKED"
        assert out["docker_sock"] == "BLOCKED"
        assert out["secret"] == "BLOCKED"
        assert out["log"] == "BLOCKED"
        assert out["private"] == "BLOCKED"
        assert any(e["kind"] == "meter.charge" and e["body"]["seat"] == "s1" for e in k.log.events)
    finally:
        if seat_id:
            cbox.stop(seat_id)
        if bridge:
            cbox.stop_seat_bridge(bridge)
        gw_srv.shutdown()
        gw_srv.server_close()
        pub_srv.shutdown()
        pub_srv.server_close()
        int_srv.shutdown()
        int_srv.server_close()
        k.close()
        mock.close()

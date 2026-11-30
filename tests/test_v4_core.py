"""Aggressive test suite for Swarmory v4 core, config, registry, paths, and async server."""
import ast
import asyncio
from collections import defaultdict
import json
from pathlib import Path
import secrets
import threading
import time

import httpx
import pytest
from starlette.responses import JSONResponse
from starlette.routing import Route

from swarmory.config import ConfigError, load_design, load_limits, load_proxy_policy, parse_team_spec
from swarmory.core import (
    Act,
    AlreadyLocked,
    BaseExtension,
    Budgets,
    EmittedEvent,
    Event,
    EventLog,
    KeyMismatch,
    OverBudget,
    Refusal,
    RouteDirective,
    RunView,
    Runtime,
    make_token,
    verify_token,
)
from swarmory.paths import check_collisions, check_mode, check_path, in_paths, norm_rel_path
from swarmory.registry import compute_cid, load_extension, load_object
from swarmory.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = REPO_ROOT / "swarmory" / "core"


def _make_secrets() -> dict[str, str]:
    return {
        "secret": secrets.token_hex(32),
        "op": secrets.token_hex(16),
        "view": secrets.token_hex(16),
        "gateway": secrets.token_hex(16),
    }


def _base_config(seats: list[dict] | None = None, **extra) -> dict:
    return {
        "run_id": "test-run",
        "cid": "abc123",
        "seed": "42",
        "seats": seats or [{"name": "a1", "group": "all"}, {"name": "a2", "group": "all"}],
        "groups": [{"name": "all"}],
        "budget": {"usd": 10.0},
        **extra,
    }


class PingExt(BaseExtension):
    name = "ping"
    group_scoped = True
    actions = {
        "ping.say": {
            "text": ("str", 512),
            "score": ("opt", ("float", -1.0, 100.0)),
            "urgent": ("opt", ("bool",)),
            "tags": ("opt", ("list", ("str", 32), 256)),
        },
        "ping.whisper": {
            "text": ("str", 256),
            "target": ("seat",),
        },
    }

    def __init__(self, *, emit_chain: bool = False):
        self.emit_chain = emit_chain
        self.by_group: dict[str, list[dict]] = defaultdict(list)

    def state_for(self, group: str | None):
        return list(self.by_group.get(group or "all", ()))

    def on_event(self, ev: Event) -> None:
        if ev.kind == "a.ping.say":
            self.by_group[ev.group or "all"].append({"seq": ev.seq, "by": ev.by, "text": ev.body["text"], "score": ev.body.get("score")})

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind == "a.ping.say" and ev.body.get("urgent"):
            return [EmittedEvent(kind="ping.alert", body={"from": ev.by, "text": ev.body["text"]}, group=ev.group)]
        if self.emit_chain and ev.kind == "ping.alert":
            return [EmittedEvent(kind="ping.alert2", body={"should_never": True}, group=ev.group)]
        return []

    def snapshot(self, params: dict, view: RunView) -> dict:
        if view.viewer_group is not None:
            items = self.state_for(view.viewer_group)
        else:
            items = [x for vals in self.by_group.values() for x in vals]
        return {"count": len(items), "items": items[-5:] if params.get("compact") else items}


class EmbargoTestExt(BaseExtension):
    name = "embargo"
    group_scoped = True

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.group is None:
            return None
        if ev.to and ev.to != "all" and ev.to in view._rt.seats and view._rt.seats[ev.to]["group"] != ev.group:
            return RouteDirective(topics=())
        return RouteDirective(topics=(f"group:{ev.group}",))


class ServiceTestExt(BaseExtension):
    name = "svc"

    def __init__(self):
        self.started = False
        self.stopped_why: str | None = None
        self.allow_tick = True

    async def on_start(self, rt) -> None:
        self.started = True

    async def on_stop(self, rt, why: str) -> None:
        self.stopped_why = why

    def before_tick(self, rt) -> bool:
        return self.allow_tick

    def routes(self, rt) -> list[Route]:
        async def _ping(request):
            seat = rt.auth_seat(request)
            return JSONResponse({"svc": "ok", "seat": seat["name"]})

        return [Route("/svc/ping", _ping, methods=["GET"])]


# 1. Core purity, LOC <= 600, 0 semicolons, 0 forbidden imports
def test_core_purity_and_loc():
    py_files = sorted(CORE_DIR.glob("*.py"))
    names = [p.name for p in py_files]
    assert set(names) == {"__init__.py", "auth.py", "budgets.py", "event_log.py", "extensions.py", "runtime.py"}
    total_loc = 0
    forbidden_imports = {"git", "judge", "starlette", "uvicorn", "httpx", "launcher", "pricing"}
    for p in py_files:
        src = p.read_text(encoding="utf-8")
        lines = src.splitlines()
        total_loc += len(lines)
        assert ";" not in src, f"semicolon found in {p.name}"
        tree = ast.parse(src, filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not (set(alias.name.split(".")) & forbidden_imports), f"forbidden import {alias.name} in {p.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not (set(mod.split(".")) & forbidden_imports), f"forbidden import-from {mod} in {p.name}"
    assert total_loc <= 600, f"core LOC is {total_loc}, must be <= 600"


# 2. SQLite WAL concurrency, flock exclusivity, idempotency, backup_to() & JSONL round-trip
def test_event_log_wal_concurrency_backup_and_jsonl(tmp_path: Path):
    log = EventLog(tmp_path / "events.sqlite")
    try:
        assert log.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        with pytest.raises(AlreadyLocked):
            EventLog(tmp_path / "events.sqlite")

        # Concurrent writers across 16 threads
        errors: list[Exception] = []
        def _worker(tid: int):
            try:
                for i in range(25):
                    ev, ins = log.append(f"seat-{tid}", "a.ping.say", {"n": i}, key=f"k-{tid}-{i}", group="all", meta={"seen_cursor": i})
                    assert ins
                    log.add_topics([("all", ev.seq, ev.seq)])
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert log.last_seq() == 400

        # Idempotency + KeyMismatch
        ev1, ins1 = log.append("seat-0", "a.ping.say", {"n": 0}, key="k-0-0", group="all")
        assert not ins1 and ev1.body == {"n": 0}
        with pytest.raises(KeyMismatch):
            log.append("seat-0", "a.ping.say", {"n": 999}, key="k-0-0", group="all")

        # Atomic backup_to() & restoration
        backup_file = tmp_path / "backups" / "events.sqlite"
        log.backup_to(backup_file)
        assert backup_file.is_file()
        assert not backup_file.with_name(backup_file.name + ".tmp").exists()
        restored = EventLog(backup_file, lock_path=tmp_path / "backups" / "restore.lock")
        try:
            assert restored.last_seq() == 400
            evs, cur, more = restored.query_topics(("all",), after=0, limit=50)
            assert len(evs) == 50 and cur == 50 and more is True
            assert evs[0].meta == {"seen_cursor": 0}
        finally:
            restored.close()

        # JSONL export / import round-trip
        jl = tmp_path / "export.jsonl"
        assert log.export_jsonl(jl) == 400
        fresh = EventLog(tmp_path / "reimport" / "events.sqlite")
        try:
            assert fresh.import_jsonl(jl) == 400
            assert fresh.last_seq() == 400
            assert fresh.get(1).meta == log.get(1).meta
            assert fresh.get(400).body == log.get(400).body
        finally:
            fresh.close()
    finally:
        log.close()


# 3. Auth tokens, float/bool/list-256 actions, seen_cursor meta stripped on delivery, depth-1 emit
def test_auth_actions_meta_and_depth1_emit(tmp_path: Path):
    rt = Runtime(tmp_path, _base_config(), _make_secrets(), extensions=[PingExt(emit_chain=True)])
    try:
        # Token fencing
        t1 = rt.seat_token("a1")
        assert rt.verify_seat_token(t1)["name"] == "a1"
        with pytest.raises(Refusal):
            rt.verify_proxy_token(t1)  # wrong domain

        # Float, bool, list up to 256, meta watermark
        tags_200 = [f"t{i}" for i in range(200)]
        ev = rt.act("a1", json.dumps({
            "action": "ping.say",
            "key": "k1",
            "body": {"text": "hello", "score": 98.5, "urgent": True, "tags": tags_200},
            "meta": {"turn": 1, "seen_cursor": 3, "call_id": "c-1"},
        }).encode())
        assert ev.body["score"] == 98.5
        assert ev.body["urgent"] is True
        assert len(ev.body["tags"]) == 200
        assert ev.meta == {"turn": 1, "seen_cursor": 3, "call_id": "c-1"}

        # Reject bool as float or int, reject NaN, reject reserved namespace
        for bad_body in [
            {"text": "x", "score": True},
            {"text": "x", "score": float("nan")},
            {"text": "x", "urgent": 1},
            {"text": "x", "tags": ["a"] * 257},
        ]:
            with pytest.raises(Refusal):
                rt.act("a1", json.dumps({"action": "ping.say", "key": f"bad-{id(bad_body)}", "body": bad_body}).encode())

        # Depth-1 emit: ping.alert emitted, ping.alert2 MUST NOT be emitted
        all_evs = rt.log.iter_events()
        kinds = [e.kind for e in all_evs]
        assert "ping.alert" in kinds
        assert "ping.alert2" not in kinds

        # Deliver strips `meta`, zero sys.deliver rows by default
        res = rt.deliver("a2", after=0, limit=50)
        assert res["status"] == "ok"
        assert len(res["events"]) == 2  # a.ping.say + ping.alert
        assert all("meta" not in e for e in res["events"])
        assert not any(e.kind == "sys.deliver" for e in rt.log.iter_events())

        # Session bump invalidates old token
        rt.op({"action": "restart", "key": "op-r1", "seat": "a1"})
        with pytest.raises(Refusal):
            rt.verify_seat_token(t1)
        assert rt.verify_seat_token(rt.seat_token("a1"))["name"] == "a1"
    finally:
        rt.close()


# 4. O(1) Budgets: holds, 60s TTL sweep, inflight cap, custom axes, pauses
def test_budgets_holds_ttl_and_custom_axes(tmp_path: Path):
    b = Budgets({"run": {"usd": 1.0, "checks": 2}, "seat/a1": {"usd": 0.6}}, hold_ttl=60.0, max_inflight=2)
    t0 = 1000.0
    b.place_hold("c1", "a1", "all", 0.3, now=t0)
    b.place_hold("c2", "a1", "all", 0.3, now=t0)
    assert b.held_by_node["run"] == pytest.approx(0.6)
    assert b.inflight_by_seat["a1"] == 2
    with pytest.raises(Refusal) as exc:
        b.place_hold("c3", "a1", "all", 0.1, now=t0)
    assert exc.value.status == 429

    # TTL sweep frees holds cleanly after 60s
    assert b.sweep_holds(now=t0 + 61.0) == 2
    assert b.held_by_node["run"] == 0.0
    assert b.inflight_by_seat["a1"] == 0

    # Over-budget check
    with pytest.raises(OverBudget):
        b.place_hold("c4", "a1", "all", 0.7, now=t0 + 62.0)

    # Custom axis via Runtime.charge_axis
    rt = Runtime(tmp_path, _base_config(budget={"usd": 5.0, "checks": 2}), _make_secrets())
    try:
        rt.charge_axis("a1", "checks", 1, key="chk-1")
        rt.charge_axis("a1", "checks", 1, key="chk-2")
        assert rt.budgets.spent_of("run", "checks") == 2.0
        with pytest.raises(OverBudget):
            rt.charge_axis("a1", "checks", 1, key="chk-3")
    finally:
        rt.close()


# 5. SUTVA group_scoped guard under embargo
def test_sutva_group_scoped_embargo(tmp_path: Path):
    cfg = _base_config(
        seats=[{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
        groups=[{"name": "red"}, {"name": "blue"}],
        embargo=True,
    )
    rt = Runtime(tmp_path, cfg, _make_secrets(), extensions=[PingExt(), EmbargoTestExt()])
    try:
        rt.act("r1", json.dumps({"action": "ping.say", "key": "r-1", "body": {"text": "secret-red"}}).encode())
        rt.act("b1", json.dumps({"action": "ping.say", "key": "b-1", "body": {"text": "secret-blue"}}).encode())

        # Delivery isolation
        red_del = rt.deliver("r1", after=0)
        blue_del = rt.deliver("b1", after=0)
        assert [e["body"]["text"] for e in red_del["events"]] == ["secret-red"]
        assert [e["body"]["text"] for e in blue_del["events"]] == ["secret-blue"]

        # RunView SUTVA guard
        rv = rt.view(viewer_seat="r1")
        assert rv.viewer_group == "red"
        assert rv.seats == ("r1",)
        assert rv.groups == ("red",)
        with pytest.raises(PermissionError):
            rv.group("b1")
        with pytest.raises(PermissionError):
            rv.ext_state("ping", group="blue")
        with pytest.raises(PermissionError):
            rv.remaining("blue", "usd")
        assert len(rv.ext_state("ping")) == 1
        assert rv.ext_state("ping")[0]["text"] == "secret-red"

        # Snapshot isolation
        snap = rt.exts.by_name["ping"].snapshot({}, rv)
        assert [x["text"] for x in snap["items"]] == ["secret-red"]

        # Runtime.act() SUTVA guard: cross-group ("seat",) field and cross-group `to` rejected
        with pytest.raises(Refusal) as r_seat:
            rt.act("r1", json.dumps({"action": "ping.whisper", "key": "x-1", "body": {"text": "hi", "target": "b1"}}).encode())
        assert r_seat.value.kind == "bad_schema"
        with pytest.raises(Refusal) as r_to:
            rt.act("r1", json.dumps({"action": "ping.say", "key": "x-2", "to": "blue", "body": {"text": "hi"}}).encode())
        assert r_to.value.kind == "bad_schema"
        with pytest.raises(Refusal) as r_to2:
            rt.act("r1", json.dumps({"action": "ping.say", "key": "x-3", "to": "b1", "body": {"text": "hi"}}).encode())
        assert r_to2.value.kind == "bad_schema"
        # Same-group ("seat",) field still works
        ok_w = rt.act("r1", json.dumps({"action": "ping.whisper", "key": "x-4", "body": {"text": "self", "target": "r1"}}).encode())
        assert ok_w.body["target"] == "r1"
    finally:
        rt.close()


# 5b. Embargoed GET /status scoping + unsafe seat name rejection in Runtime
@pytest.mark.asyncio
async def test_embargo_status_scoping_and_seat_name_validation(tmp_path: Path):
    cfg = _base_config(
        seats=[{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
        groups=[{"name": "red"}, {"name": "blue"}],
        embargo=True,
    )
    rt = Runtime(tmp_path / "emb", cfg, _make_secrets(), extensions=[PingExt(), EmbargoTestExt()])
    try:
        # Unsafe seat names rejected on op.add
        for bad in ("../evil", "foo/bar", ".dot", "a..b"):
            with pytest.raises(Refusal):
                rt.op({"action": "add", "key": f"bad-{abs(hash(bad))}", "seat": {"name": bad, "group": "red"}})

        rt.internal_charge({"call": "c-r", "seat": "r1", "usd": 0.25, "tokens": 100})
        rt.internal_charge({"call": "c-b", "seat": "b1", "usd": 0.75, "tokens": 300})
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r_red = await client.get("/status", headers={"Authorization": f"Bearer {rt.seat_token('r1')}"})
                assert r_red.status_code == 200
                body = r_red.json()
                assert body["group"] == "red"
                assert set(body["seats"]) == {"r1"}
                assert "b1" not in body["seats"]
                assert "last_seq" not in body
                assert body["spent"]["usd"] == pytest.approx(0.25)

                # ViewToken gets full unscoped status
                r_view = await client.get("/status", headers={"Authorization": f"Bearer {rt.view_token}"})
                assert r_view.status_code == 200
                vbody = r_view.json()
                assert set(vbody["seats"]) == {"r1", "b1"}
                assert vbody["spent"]["usd"] == pytest.approx(1.0)
    finally:
        rt.close()


# 6. External ./tmp_ext.py:Ext loading + AST hash cid + config + paths
def test_external_extension_loading_config_and_paths(tmp_path: Path):
    ext_file = tmp_path / "s3_scorer.py"
    ext_file.write_text(
        "from swarmory.core import BaseExtension, EmittedEvent\n"
        "class Scorer(BaseExtension):\n"
        "    name = 's3'\n"
        "    actions = {'s3.answer': {'val': ('float', 0.0, 1.0)}}\n"
        "    def __init__(self, target=0.75):\n"
        "        self.target = float(target)\n"
        "        self.scores = {}\n"
        "    def on_event(self, ev):\n"
        "        if ev.kind == 's3.score':\n"
        "            self.scores[ev.body['seat']] = ev.body['score']\n"
        "    def emit(self, ev, view):\n"
        "        if ev.kind == 'a.s3.answer':\n"
        "            s = round(1.0 - abs(ev.body['val'] - self.target), 4)\n"
        "            return [EmittedEvent(kind='s3.score', body={'seat': ev.by, 'score': s}, group=ev.group)]\n"
        "        return []\n"
        "    def snapshot(self, params, view):\n"
        "        return {'scores': dict(self.scores)}\n",
        encoding="utf-8",
    )
    inst, h1 = load_extension({"use": "./s3_scorer.py:Scorer", "target": 0.8}, base_dir=tmp_path)
    assert inst.name == "s3" and len(h1) == 16
    rt = Runtime(tmp_path / "run", _base_config(), _make_secrets(), extensions=[inst])
    try:
        rt.act("a1", json.dumps({"action": "s3.answer", "key": "ans-1", "body": {"val": 0.75}}).encode())
        assert inst.scores["a1"] == pytest.approx(0.95)
    finally:
        rt.close()

    # AST hash ignores comment/whitespace changes but changes on logic edit
    ext_file.write_text(ext_file.read_text() + "\n# trailing comment\n", encoding="utf-8")
    _, h2 = load_object("./s3_scorer.py:Scorer", base_dir=tmp_path)
    assert h1 == h2
    cid = compute_cid({"seat": []}, {"s3": h1})
    assert len(cid) == 16

    # Config strictness: private_prompt, canonical proxy_policy + blind preset, safe seat names, no fake judge seat
    design = load_design({
        "group": [{"name": "all", "branch": "main"}],
        "seat": [{"name": "coder", "group": "all", "private_prompt": "Be concise."}],
        "extension": [{"use": "./s3_scorer.py:Scorer"}],
        "proxy_policy": {"strip_tool_prefixes": ["web_search"], "blind": True},
    })
    assert design["seats"][0]["private_prompt"] == "Be concise."
    assert design["proxy_policy"]["blind"] is True
    assert design["proxy_policy"]["strip_tool_prefixes"] == ["web_search"]
    assert design["proxy_policy"]["force_store_false"] is True
    assert "mcp_servers" in design["proxy_policy"]["strip_fields"]
    with pytest.raises(ConfigError):
        load_design({"seat": [{"name": "judge"}]})
    for bad_seat in ("../escape", "a/b", ".hidden", "a..b"):
        with pytest.raises(ConfigError):
            load_design({"seat": [{"name": bad_seat}]})
    assert load_limits({"hold_ttl": 30.0}).hold_ttl == 30.0
    pol = load_proxy_policy({"force_store_false": True, "strip_fields": ["mcp_servers"]})
    assert pol == {"force_store_false": True, "strip_fields": ["mcp_servers"]}
    spec_3 = parse_team_spec("claude-code:claude-sonnet-4-6=3", kit="chat")
    assert len(spec_3["seat"]) == 3
    assert len({s["name"] for s in spec_3["seat"]}) == 3

    # Paths guards
    assert norm_rel_path("./src/a.py/") == "src/a.py"
    assert in_paths("src/a.py", ["src"])
    check_path("src/ok.py")
    check_mode("100644")
    check_collisions(["a.py", "b.py"])
    with pytest.raises(Refusal):
        check_path("../escape.py")
    with pytest.raises(Refusal):
        check_path(".git/config")
    with pytest.raises(Refusal):
        check_mode("120000")
    with pytest.raises(Refusal):
        check_collisions(["ReadMe.md", "readme.md"])


# 7. Async Starlette server: /deliver long-poll wakeup, /internal/{boot,hold,charge,pause}, /op, /view/*, RO /api/*, ServiceExtension
@pytest.mark.asyncio
async def test_async_server_endpoints_longpoll_and_security(tmp_path: Path):
    svc = ServiceTestExt()
    backup_dir = tmp_path / "vol_backup"
    rt = Runtime(tmp_path / "run", _base_config(seats=[{"name": "a1", "group": "all", "model": "deepseek/deepseek-chat"}, {"name": "a2", "group": "all"}]),
                 _make_secrets(), extensions=[PingExt(), svc])
    app = create_app(rt, backup_dir=backup_dir, backup_interval=60.0)
    try:
        async with app.router.lifespan_context(app):
            assert svc.started is True
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                h_a1 = {"Authorization": f"Bearer {rt.seat_token('a1')}"}
                h_a2 = {"Authorization": f"Bearer {rt.seat_token('a2')}"}
                h_op = {"Authorization": f"Bearer {rt.op_token}"}
                h_view = {"Authorization": f"Bearer {rt.view_token}"}
                h_gw = {"Authorization": f"Bearer {rt.gw_auth}"}

                # ServiceExtension custom route
                r = await client.get("/svc/ping", headers=h_a1)
                assert r.status_code == 200 and r.json() == {"svc": "ok", "seat": "a1"}

                # Long-poll /deliver wakes immediately when a1 posts /act
                poll_task = asyncio.create_task(client.get("/deliver?after=0&limit=50&wait=5", headers=h_a2))
                await asyncio.sleep(0.05)
                t0 = time.monotonic()
                act_r = await client.post("/act", headers=h_a1, json={
                    "action": "ping.say", "key": "lp-1", "body": {"text": "wake up!"}, "meta": {"seen_cursor": 0},
                })
                assert act_r.status_code == 200 and act_r.json()["woke_count"] == 1
                poll_r = await poll_task
                elapsed = time.monotonic() - t0
                assert elapsed < 1.0, f"long-poll took {elapsed}s instead of waking immediately"
                assert poll_r.status_code == 200
                data = poll_r.json()
                assert len(data["events"]) == 1 and data["events"][0]["body"]["text"] == "wake up!"
                assert "meta" not in data["events"][0]

                # /heartbeat, /turn-end, /traces/append
                assert (await client.post("/heartbeat", headers=h_a1, json={})).json()["ok"] is True
                te = await client.post("/turn-end", headers=h_a1, json={"seen_cursor": data["cursor"], "call_id": "c-9"})
                assert te.status_code == 200 and te.json()["turn"] == 1
                tr = await client.post("/traces/append", headers=h_a1, content=b'{"kind":"msg","text":"hi"}\n')
                assert tr.status_code == 200 and (tmp_path / "run" / "traces" / "a1.jsonl").is_file()

                # /view/brief and /view/ping
                brief = (await client.get("/view/brief", headers=h_a2)).json()
                assert brief["sections"]["ping"]["count"] == 1
                assert (await client.get("/view/ping", headers=h_a2)).json()["count"] == 1

                # /internal/{boot,hold,charge,pause}
                boot = await client.post("/internal/boot", headers=h_gw, json={"gw_pid": 123})
                assert boot.status_code == 200 and boot.json()["run_id"] == "test-run"
                hold = await client.post("/internal/hold", headers=h_gw, json={
                    "gw_token": rt.proxy_token("a1"), "call": "call-1", "est": 0.25, "model": "deepseek-chat",
                })
                assert hold.status_code == 200 and hold.json()["seat"] == "a1"
                charge = await client.post("/internal/charge", headers=h_gw, json={
                    "call": "call-1", "seat": "a1", "model": "deepseek-chat", "usd": 0.12, "input": 1000, "output": 200,
                })
                assert charge.status_code == 200 and charge.json()["tokens"] == 1200
                assert rt.budgets.spent_of("run", "usd") == pytest.approx(0.12)
                pause = await client.post("/internal/pause", headers=h_gw, json={"seat": "a1", "seconds": 0.2, "why": "429"})
                assert pause.status_code == 200
                assert (await client.get("/deliver?after=0&wait=0", headers=h_a1)).json()["status"] == "paused"
                await asyncio.sleep(0.25)

                # ViewToken RO enforcement: GET /api/* allowed, writes 403, /op 403, /internal/* 403
                assert (await client.get("/api/status", headers=h_view)).status_code == 200
                assert (await client.get("/api/events", headers=h_view)).status_code == 200
                assert (await client.post("/api/op", headers=h_view, json={"action": "stop", "key": "x"})).status_code == 403
                assert (await client.post("/op", headers=h_view, json={"action": "stop", "key": "x"})).status_code == 403
                assert (await client.post("/internal/boot", headers=h_view, json={})).status_code == 403

                # Operator op: add + budget + steer + remove
                assert (await client.post("/op", headers=h_op, json={"action": "add", "key": "op-add-1", "seat": {"name": "a3", "group": "all"}})).status_code == 200
                assert (await client.post("/op", headers=h_op, json={"action": "budget", "key": "op-b-1", "node": "run", "limits": {"usd": 20.0}})).status_code == 200
                assert (await client.post("/op", headers=h_op, json={"action": "remove", "key": "op-rm-1", "seat": "a3"})).status_code == 200
                assert rt.seat_states["a3"] == "removed"
        assert svc.stopped_why == "shutdown"
        assert (backup_dir / "events.sqlite").is_file()
    finally:
        rt.close()


# 8. 250-concurrent-seat async stress test (/act + /deliver + /heartbeat)
@pytest.mark.asyncio
async def test_250_concurrent_seats_async_stress(tmp_path: Path):
    n_seats = 250
    seats = [{"name": f"s-{i}", "group": f"g-{i % 5}"} for i in range(n_seats)]
    groups = [{"name": f"g-{g}"} for g in range(5)]
    rt = Runtime(tmp_path / "stress", _base_config(seats=seats, groups=groups, budget={"usd": 500.0}),
                 _make_secrets(), extensions=[PingExt()])
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async def _seat_loop(idx: int):
                    name = f"s-{idx}"
                    hdrs = {"Authorization": f"Bearer {rt.seat_token(name)}"}
                    hb = await client.post("/heartbeat", headers=hdrs, json={})
                    assert hb.status_code == 200
                    act = await client.post("/act", headers=hdrs, json={
                        "action": "ping.say",
                        "key": f"stress-{idx}",
                        "to": f"g-{idx % 5}",
                        "body": {"text": f"msg-{idx}", "score": float(idx % 10)},
                        "meta": {"turn": 1, "seen_cursor": 0},
                    })
                    assert act.status_code == 200
                    dl = await client.get("/deliver?after=0&limit=100&wait=0", headers=hdrs)
                    assert dl.status_code == 200 and dl.json()["status"] == "ok"
                    return len(dl.json()["events"])

                t0 = time.monotonic()
                counts = await asyncio.gather(*(_seat_loop(i) for i in range(n_seats)))
                elapsed = time.monotonic() - t0
                assert len(counts) == n_seats
                assert all(c >= 1 for c in counts)
                assert elapsed < 15.0, f"250-seat stress took too long: {elapsed:.2f}s"

                # Every group has exact 50 acts folded with zero drops/dupes
                ping_ext = rt.exts.by_name["ping"]
                for g in range(5):
                    assert len(ping_ext.by_group[f"g-{g}"]) == 50
                assert len(rt.heartbeats) == n_seats
    finally:
        rt.close()


# 9. Replay, JSONL topic reconstruction, opt-in record_deliveries, and lockstep before_tick barrier
def test_replay_record_deliveries_and_lockstep(tmp_path: Path):
    sec = _make_secrets()
    svc = ServiceTestExt()
    svc.allow_tick = False
    cfg = _base_config(tick={"driver": "lockstep", "period": 10}, budget={"usd": 10.0, "ticks": 1}, record_deliveries=True)
    rt = Runtime(tmp_path / "run", cfg, sec, extensions=[PingExt(), svc])
    try:
        rt.act("a1", json.dumps({"action": "ping.say", "key": "r1", "body": {"text": "persist me"}}).encode())
        res = rt.deliver("a2", after=0)
        assert len(res["events"]) == 1
        assert any(e.kind == "sys.deliver" for e in rt.log.iter_events())

        # Lockstep blocked while before_tick returns False
        assert rt.turn_end("a1")["tick"] == 0
        assert rt.tick == 0
        svc.allow_tick = True
        assert rt.turn_end("a2")["tick"] == 1
        assert rt.tick == 1
        # Next advance hits budget.ticks == 1 and ends cleanly
        assert rt.maybe_advance() is False
        assert rt.ended is True

        jl = tmp_path / "dump.jsonl"
        rt.log.export_jsonl(jl)
    finally:
        rt.close()

    # Reopen Runtime directly on SQLite DB -> state & extensions replayed
    ping2 = PingExt()
    rt2 = Runtime(tmp_path / "run", cfg, sec, extensions=[ping2])
    try:
        assert rt2.tick == 1 and rt2.ended is True
        assert len(ping2.by_group["all"]) == 1
    finally:
        rt2.close()

    # Import JSONL into fresh DB and open Runtime -> event_topics reconstructed automatically
    fresh_dir = tmp_path / "rebuilt"
    fresh_log = EventLog(fresh_dir / "events.sqlite")
    fresh_log.import_jsonl(tmp_path / "dump.jsonl")
    fresh_log.close()
    rt3 = Runtime(fresh_dir, {**cfg, "record_deliveries": False}, sec, extensions=[PingExt()])
    try:
        assert rt3.log.has_topics() is True
        assert rt3.tick == 1 and rt3.ended is True
    finally:
        rt3.close()


# 10. Targeted wake_seats routing, same-provider _model_ok, unpriced charges, non-waking sleep, check_model, wall tick, resilient stop
@pytest.mark.asyncio
async def test_core_routing_model_ok_unpriced_nonwaking_and_server_durability(tmp_path: Path):
    class TargetedExt(BaseExtension):
        name = "targ"
        actions = {"targ.ping": {"text": ("str", 200), "quiet": ("opt", ("bool",))}}

        def route(self, ev: Event, view: RunView) -> RouteDirective | None:
            if ev.kind == "a.targ.ping":
                if ev.body.get("quiet"):
                    return RouteDirective(topics=("group:all",), wake_topics=(), wake_seats=(), suppress_wake=True)
                # Explicitly set wake_seats ONLY (wake_topics=None) -> MUST NOT fall back to waking "all"!
                return RouteDirective(wake_seats=("a2",))
            return None

    class FailingStopExt(BaseExtension):
        name = "failstop"

        async def on_stop(self, rt, why: str) -> None:
            raise RuntimeError("boom on stop")

    backup_dir = tmp_path / "bkp"
    cfg = _base_config(
        seats=[
            {"name": "a1", "group": "all", "model": "claude-opus-4-6"},
            {"name": "a2", "group": "all", "model": "gpt-5.4"},
            {"name": "a3", "group": "all", "model": "gemini-2.5-pro"},
        ],
        tick={"driver": "wall", "period": 0.1},
    )
    rt = Runtime(tmp_path / "run", cfg, _make_secrets(), extensions=[TargetedExt(), FailingStopExt()])
    try:
        # 1. wake_seats with wake_topics=None wakes ONLY a2 (woke_count == 1, NOT 2!)
        ev_t = rt.act("a1", json.dumps({"action": "targ.ping", "key": "t1", "body": {"text": "only a2"}}).encode())
        assert rt.woke_count(ev_t.seq) == 1
        assert rt.deliver("a2", after=0)["wake"] is True
        assert rt.deliver("a3", after=0)["wake"] is False

        # 2. _model_ok allows same-provider auxiliary models (Haiku on Opus, mini on gpt-5.4, flash on gemini-pro)
        h_haiku = rt.internal_hold({"token": rt.proxy_token("a1"), "call_id": "c-aux-1", "est_usd": 0.01, "model": "claude-haiku-4-5-20251001"})
        assert h_haiku["ok"] is True
        h_mini = rt.internal_hold({"token": rt.proxy_token("a2"), "call_id": "c-aux-2", "est_usd": 0.01, "model": "gpt-5.4-mini"})
        assert h_mini["ok"] is True
        h_flash = rt.internal_hold({"token": rt.proxy_token("a3"), "call_id": "c-aux-3", "est_usd": 0.01, "model": "gemini-2.5-flash"})
        assert h_flash["ok"] is True
        # Cross-provider still blocked with 403 model_mismatch
        with pytest.raises(Refusal) as ref_mm:
            rt.internal_hold({"token": rt.proxy_token("a1"), "call_id": "c-bad", "est_usd": 0.01, "model": "gpt-5.4"})
        assert ref_mm.value.kind == "model_mismatch" and ref_mm.value.status == 403

        # 3. Unpriced charge: logs usd=None, unpriced=True, adds 0.0 to budget totals, increments unpriced count
        ch = rt.internal_charge({"call_id": "c-aux-1", "seat": "a1", "model": "claude-future-9", "usd": None, "unpriced": True, "tokens": 500, "subscription": True})
        assert ch["usd"] is None and ch["unpriced"] is True
        assert rt.budgets.spent_of("run", "usd") == 0.0
        assert rt.budgets.unpriced["run"] == 1
        assert rt.status()["unpriced"] == 1
        charge_ev = rt.log.get(ch["seq"])
        assert charge_ev is not None and charge_ev.body["usd"] is None and charge_ev.body["unpriced"] is True and charge_ev.body["subscription"] is True

        # 4. check_model in turn_end succeeds even if mid-turn deliver() runs AFTER model answered!
        rt.deliver("a1", after=0)
        te_ok = rt.turn_end("a1", {"turn": 1, "check_model": True})
        assert te_ok["status"] == "ok"
        # Next turn without a new model answer still fails check_model
        te_no = rt.turn_end("a1", {"turn": 2, "check_model": True})
        assert te_no["status"] == "no_model_answer"

        # 5. Non-waking poll + wall-clock tick loop + resilient backup on failing on_stop
        app = create_app(rt, backup_dir=backup_dir, backup_interval=60.0)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                h_a1 = {"Authorization": f"Bearer {rt.seat_token('a1')}"}
                h_a3 = {"Authorization": f"Bearer {rt.seat_token('a3')}"}
                cur3 = rt.deliver("a3", after=0)["cursor"]
                # Post a quiet (non-waking) event -> sleeping /deliver?wait=0.25 must NOT return it
                await client.post("/act", headers=h_a1, json={"action": "targ.ping", "key": "q1", "body": {"text": "quiet", "quiet": True}})
                r_sleep = await client.get(f"/deliver?after={cur3}&wait=0.25", headers=h_a3)
                assert r_sleep.status_code == 200
                assert r_sleep.json()["events"] == []
                assert r_sleep.json()["wake"] is False
                # Synchronous wait=0 inbox still sees the quiet event with wake=False
                r_inbox = await client.get(f"/deliver?after={cur3}&wait=0", headers=h_a3)
                assert len(r_inbox.json()["events"]) == 1 and r_inbox.json()["wake"] is False
                # Wall-clock tick loop advanced sys.tick automatically during lifespan!
                assert rt.tick >= 1
        # Even though FailingStopExt.on_stop raised, backup_now STILL ran!
        assert (backup_dir / "events.sqlite").is_file()
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_deliver_pagination_past_50_quiet_events_and_instant_turn1(tmp_path: Path):
    """Regression: >50 quiet #general posts before a DM must not starve the recipient, and Turn 1 starts without 25s wait."""
    from swarmory.extensions.channels import ChannelsExtension

    sec = _make_secrets()
    cfg = _base_config(seats=[{"name": "ada", "group": "all"}, {"name": "grace", "group": "all"}], groups=[{"name": "all"}])
    rt = Runtime(tmp_path / "run_page", cfg, sec, extensions=[ChannelsExtension()])
    try:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                h_ada = {"Authorization": f"Bearer {rt.seat_token('ada')}"}
                h_grace = {"Authorization": f"Bearer {rt.seat_token('grace')}"}

                # Turn 1 (wait=0) returns immediately with 0 events (no 25s stall)
                t0 = time.monotonic()
                r0 = await client.get("/deliver?after=0&wait=0", headers=h_grace)
                assert r0.status_code == 200 and (time.monotonic() - t0) < 0.5

                # Post 55 quiet #general messages, then 1 waking DM to grace at #56
                for i in range(55):
                    rt.act("ada", json.dumps({"action": "channels.send", "key": f"q{i}", "body": {"text": f"quiet {i}"}}).encode())
                rt.act("ada", json.dumps({"action": "channels.send", "key": "dm-wake", "to": "grace", "body": {"text": "wake up grace!"}}).encode())

                # Long-poll page 1 advances cursor past the 50 quiet events (has_more=True, wake=False) immediately
                t1 = time.monotonic()
                p1 = (await client.get("/deliver?after=0&limit=50&wait=2", headers=h_grace)).json()
                assert (time.monotonic() - t1) < 0.5
                assert p1["has_more"] is True and p1["wake"] is False and p1["cursor"] > 0

                # Next poll immediately receives the waking DM (wake=True)
                p2 = (await client.get(f"/deliver?after={p1['cursor']}&limit=50&wait=2", headers=h_grace)).json()
                assert p2["wake"] is True
                assert any(e["body"].get("text") == "wake up grace!" for e in p2["events"])
    finally:
        rt.close()


def test_design_toml_seat_without_name_picks_unique_random_names():
    """Omitting `name` in design.toml [[seat]] auto-picks unique memorable names without colliding with explicit names."""
    from swarmory.config import NAMES, expand_seats

    seats = expand_seats({
        "seat": [
            {"name": "ada", "harness": "codex", "model": "gpt-6-luna"},
            {"harness": "claude-code", "model": "claude-haiku-4-5", "count": 5},
            {"harness": "codex", "model": "gpt-6-luna", "count": 5},
        ]
    })
    names = [s["name"] for s in seats]
    assert names[0] == "ada"
    assert len(names) == 11 and len(set(names)) == 11
    assert all(n in NAMES for n in names[1:])
    assert "ada" not in names[1:]


def test_expand_kits_merges_extension_overrides_and_disables_and_export_copies_ext(tmp_path: Path):
    """Kit extensions can be overridden by `use` (e.g. review require_review=true) or disabled (`enabled=false`), and `export` copies `ext/`."""
    from swarmory.cli import export_run_bundle
    from swarmory.config import load_design

    cfg = load_design({
        "kit": "team",
        "seat": [{"harness": "mock", "model": "mock"}],
        "extension": [
            {"use": "review", "require_review": True},
            {"use": "stagger", "enabled": False},
        ],
    })
    uses = [e["use"] for e in cfg["extension"]]
    assert uses.count("review") == 1
    assert "stagger" not in uses
    rev = next(e for e in cfg["extension"] if e["use"] == "review")
    assert rev["require_review"] is True

    # export_run_bundle preserves ext/ alongside events/config
    src = tmp_path / "run-src"
    (src / "ext").mkdir(parents=True)
    (src / "ext" / "0_custom.py").write_text("x = 1\n", encoding="utf-8")
    (src / "config.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "run-exported"
    res = export_run_bundle(src, out)
    assert "ext" in res["files"]
    assert (out / "ext" / "0_custom.py").read_text(encoding="utf-8") == "x = 1\n"

    # Composable comma-separated kits (e.g. --kit eval,blind) apply kits/blind.toml cleanly without special-case CLI flags
    from swarmory.config import parse_team_spec
    blind_cfg = load_design(parse_team_spec("mock:mock=2", kit="eval,blind"))
    assert blind_cfg["proxy_policy"]["blind"] is True
    assert "web_search" in blind_cfg["proxy_policy"]["strip_tool_prefixes"]
    assert any(e["use"] == "judge" for e in blind_cfg["extension"])


def test_sandbox_schema_design_keys_seat_args_limits_and_cid_determinism(tmp_path: Path):
    """[sandbox] validation, hooks_midturn & prices in design.toml, seat.args list, zero limits, and deterministic cid."""
    from swarmory.cli import _canonical_cid_design, _copy_seed_tree, build_parser, prepare_run_config
    from swarmory.config import load_sandbox

    # 1. [sandbox] canonical schema + strict rejections
    sb = load_sandbox({
        "image": "ubuntu:24.04",
        "apt": ["ripgrep", "jq"],
        "pip": ["numpy"],
        "run": ["echo ok"],
        "env": {"MY_FLAG": "1"},
        "cpu": [0.5, 4.0],
        "memory": [1024, 8192],
    })
    assert sb == {
        "image": "ubuntu:24.04",
        "apt": ["ripgrep", "jq"],
        "pip": ["numpy"],
        "run": ["echo ok"],
        "env": {"MY_FLAG": "1"},
        "cpu": [0.5, 4.0],
        "memory": [1024, 8192],
    }
    assert load_sandbox(None) == {}
    assert load_sandbox({"cpu": 2, "memory": 512}) == {"cpu": 2.0, "memory": 512}
    for bad in (
        {"unknown": 1},
        {"image": "bad image"},
        {"image": ""},
        {"env": {"ANTHROPIC_API_KEY": "sk-bad"}},
        {"env": {"SWARMORY_SECRET": "x"}},
        {"env": {"PATH": "/tmp"}},
        {"env": {"HOME": "/tmp"}},
        {"env": {"PYTHONPATH": "/tmp"}},
        {"cpu": 0},
        {"cpu": [4.0, 1.0]},
        {"memory": 64},
        {"memory": [2048, 1024]},
    ):
        with pytest.raises(ConfigError):
            load_sandbox(bad)

    # 2. hooks_midturn, prices, sandbox, and seat.args list[str] in design.toml
    design_toml = tmp_path / "design.toml"
    design_toml.write_text(
        'kit = "chat"\n'
        'hooks_midturn = true\n'
        '[budget]\nseconds = 420\n'
        '[prices."custom-model"]\ninput_cost_per_token = 0.000001\n'
        '[sandbox]\nimage = "python:3.12-slim"\npip = ["scipy"]\nenv = { FOO = "bar" }\n'
        '[[seat]]\nname = "ada"\nharness = "mock"\nargs = ["--verbose", "--fast"]\n',
        encoding="utf-8",
    )
    d = load_design(design_toml)
    assert d["hooks_midturn"] is True
    assert d["prices"]["custom-model"]["input_cost_per_token"] == pytest.approx(1e-6)
    assert d["sandbox"] == {"image": "python:3.12-slim", "pip": ["scipy"], "env": {"FOO": "bar"}}
    assert d["seats"][0]["args"] == {"cli_args": ["--verbose", "--fast"]}
    with pytest.raises(ConfigError):
        load_design({"hooks_midturn": "yes", "seat": [{"name": "a1"}]})

    # 3. Limits defaults and 0 = unlimited/disabled
    lim_def = load_limits()
    assert lim_def.max_tree_bytes == 0 and lim_def.max_tree_files == 0
    assert lim_def.max_push_bytes == 128 * 1024 * 1024
    assert lim_def.max_act_bytes == 65536 and lim_def.max_str_bytes == 16384 and lim_def.max_emit_per_fact == 64
    lim_zero = load_limits({"max_tree_bytes": 0, "max_tree_files": 0, "max_push_bytes": 0, "sealed_k": 0})
    assert lim_zero.sealed_k == 0 and lim_zero.max_push_bytes == 0

    # 4. cid determinism across different run_ids & mission_dirs + --seconds resolution
    parser = build_parser()
    a1 = parser.parse_args(["run", "--design", str(design_toml), "--out", str(tmp_path / "r1")])
    a2 = parser.parse_args(["run", "--design", str(design_toml), "--out", str(tmp_path / "r2")])
    cfg1, *_ = prepare_run_config(a1)
    cfg2, *_ = prepare_run_config(a2)
    assert cfg1["run_id"] != cfg2["run_id"]
    assert cfg1["seconds"] == 420 and cfg2["seconds"] == 420
    cfg1["mission_dir"] = "/host-a/mission"
    cfg2["mission_dir"] = "/host-b/mission"
    assert compute_cid(_canonical_cid_design(cfg1), {"ch": "abc"}) == compute_cid(_canonical_cid_design(cfg2), {"ch": "abc"})

    # 5. _copy_seed_tree respects .gitignore, preserves tracked runs/ and .env.example, strips .env
    import subprocess
    repo = tmp_path / "seed_git"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("skip\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / ".env.example").write_text("SECRET=placeholder\n", encoding="utf-8")
    (repo / "runs").mkdir()
    (repo / "runs" / "tracked.txt").write_text("keep\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", ".env.example", "runs/tracked.txt"], cwd=repo, check=True)
    dst = tmp_path / "seed_dst"
    _copy_seed_tree(repo, dst)
    assert not (dst / "ignored.txt").exists()
    assert not (dst / ".env").exists()
    assert (dst / ".env.example").is_file()
    assert (dst / "runs" / "tracked.txt").is_file()


def test_server_backup_skips_unchanged_store_git_and_handles_transient_fnf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """backup_now skips re-copying unchanged store.git and survives transient FileNotFoundError."""
    import shutil
    import subprocess

    rt = Runtime(tmp_path / "run", _base_config(), _make_secrets())
    try:
        store_git = rt.folder / "store.git"
        subprocess.run(["git", "init", "--bare", "-q", str(store_git)], check=True)
        bkp = tmp_path / "bkp"
        app = create_app(rt, backup_dir=bkp)
        srt = app.state.server_runtime

        calls = 0
        real_copytree = shutil.copytree

        def _counting_copytree(*a, **kw):
            nonlocal calls
            calls += 1
            return real_copytree(*a, **kw)

        monkeypatch.setattr(shutil, "copytree", _counting_copytree)
        srt.backup_now()
        first_calls = calls
        assert first_calls >= 1 and (bkp / "store.git").is_dir()
        srt.backup_now()
        assert calls == first_calls  # unchanged refs -> skipped

        # Transient FileNotFoundError during copytree does not raise
        srt._last_git_refs_hash = None
        monkeypatch.setattr(shutil, "copytree", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("vanished")))
        assert srt.backup_now() == bkp / "events.sqlite"
    finally:
        rt.close()

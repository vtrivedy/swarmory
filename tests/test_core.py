import ast, asyncio, json, secrets, time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx, pytest
from starlette.responses import JSONResponse
from starlette.routing import Route

from swarmory.config import NAMES, ConfigError, expand_agents, load_design, load_limits, parse_agents_spec
from swarmory.core import AlreadyLocked, BaseExtension, Budgets, EmittedEvent, Event, EventLog, ExtensionHost, KeyMismatch, OverBudget, Refusal, RouteDirective, RunView, Runtime
from swarmory.paths import check_collisions, check_mode, check_path, in_paths, norm_rel_path
from swarmory.registry import compute_config_hash, load_extension, load_object
from swarmory.server import create_app
from swarmory.traces import TraceStore

CORE_DIR = Path(__file__).resolve().parents[1] / "swarmory" / "core"
_secrets = lambda: {k: secrets.token_hex(32 if k == "secret" else 16) for k in ("secret", "op", "view", "proxy")}
_hdr = lambda token: {"Authorization": f"Bearer {token}"}
_act = lambda rt, agent, action, key, body, **extra: rt.act(agent, json.dumps({"action": action, "key": key, "body": body, **extra}).encode())
_cfg = lambda agents=None, **extra: {"run_id": "test-run", "config_hash": "abc123", "rng_seed": "42", "agents": agents or [{"name": "a1", "team": "default"}, {"name": "a2", "team": "default"}], "teams": [{"name": "default"}], "budget": {"usd": 10.0}, **extra}


@pytest.fixture
def open_rt():
    opened: list[Runtime] = []
    def _make(folder: Path, cfg: dict, sec: dict | None = None, extensions: list | None = None, **kw) -> Runtime:
        rt = Runtime(folder, cfg, sec or _secrets(), extensions=extensions, **kw)
        opened.append(rt)
        return rt
    yield _make
    for rt in reversed(opened):
        rt.close()


class PingExt(BaseExtension):
    name, team_scoped = "ping", True
    actions = {
        "ping.say": {"text": ("str", 512), "score": ("opt", ("float", -1.0, 100.0)), "urgent": ("opt", ("bool",)), "quiet": ("opt", ("bool",)), "wake_only": ("opt", ("agent",)), "tags": ("opt", ("list", ("str", 32), 256))},
        "ping.whisper": {"text": ("str", 256), "target": ("agent",)},
    }
    def __init__(self, *, emit_chain: bool = False):
        self.emit_chain, self.by_team = emit_chain, defaultdict(list)
    def state_for(self, team: str | None):
        return list(self.by_team.get(team or "default", ()))
    def apply_event(self, ev: Event) -> None:
        if ev.kind == "a.ping.say":
            self.by_team[ev.team or "default"].append({"seq": ev.seq, "by": ev.by, "text": ev.body["text"]})
    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind != "a.ping.say":
            return None
        if ev.body.get("quiet"):
            return RouteDirective(topics=(f"team:{ev.team or 'default'}",), wake_topics=(), wake_agents=(), suppress_wake=True)
        return RouteDirective(wake_agents=(ev.body["wake_only"],)) if ev.body.get("wake_only") else None
    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind == "a.ping.say" and ev.body.get("urgent"):
            return [EmittedEvent(kind="ping.alert", body={"from": ev.by, "text": ev.body["text"]}, team=ev.team)]
        if self.emit_chain and ev.kind == "ping.alert":
            return [EmittedEvent(kind="ping.alert2", body={"nested": True}, team=ev.team)]
        return []
    def read_state(self, params: dict, view: RunView) -> dict:
        items = self.state_for(view.viewer_team) if view.viewer_team is not None else [x for v in self.by_team.values() for x in v]
        return {"count": len(items), "items": items[-5:] if params.get("compact") else items}


class ServiceTestExt(BaseExtension):
    name = "svc"
    def __init__(self, *, fail_stop: bool = False):
        self.started, self.stopped_reason, self.fail_stop = False, None, fail_stop
        self.committed_kinds: list[str] = []
    async def on_start(self, rt) -> None:
        self.started = True
    async def on_commit(self, events: list[Event], srt) -> None:
        self.committed_kinds.extend(ev.kind for ev in events)
    async def on_stop(self, rt, reason: str) -> None:
        self.stopped_reason = reason
        if self.fail_stop:
            raise RuntimeError("boom on stop")
    def http_routes(self, rt) -> list[Route]:
        async def _ping(request):
            return JSONResponse({"svc": "ok", "agent": rt.auth_agent(request)["name"]})
        return [Route("/svc/ping", _ping, methods=["GET"])]


def test_core_import_boundary():
    py_files = sorted(CORE_DIR.glob("*.py"))
    assert {p.name for p in py_files} == {"__init__.py", "auth.py", "budgets.py", "event_log.py", "extensions.py", "runtime.py", "view.py"}
    forbidden = {"git", "verify", "harbor", "starlette", "uvicorn", "httpx", "launcher", "pricing"}
    for p in py_files:
        src = p.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(src, filename=str(p))):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for mod in mods:
                assert not (set(mod.split(".")) & forbidden)


def test_topo_sort_needs_cycle_and_action_schemas():
    class ExtA(BaseExtension):
        name = "a"
        needs = ("b",)
        actions = {"a.go": {"x": ("int", 1, 10), "tags": ("opt", ("list", ("str", 16), 4))}}
    class ExtB(BaseExtension):
        name = "b"
        needs = ()
    class ExtC1(BaseExtension):
        name = "c1"
        needs = ("c2",)
    class ExtC2(BaseExtension):
        name = "c2"
        needs = ("c1",)

    host = ExtensionHost([ExtA(), ExtB()])
    assert [e.name for e in host.list] == ["b", "a"]
    schemas = host.actions
    assert json.loads(json.dumps(schemas)) == {"a.go": {"x": ["int", 1, 10], "tags": ["opt", ["list", ["str", 16], 4]]}}
    with pytest.raises(ValueError, match="cyclic"):
        ExtensionHost([ExtC1(), ExtC2()])
    with pytest.raises(ValueError, match="missing"):
        ExtensionHost([ExtA()])


def test_event_log_wal_durability_backup_and_jsonl(tmp_path: Path):
    with closing(EventLog(tmp_path / "events.sqlite")) as log:
        assert log.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        with pytest.raises(AlreadyLocked):
            EventLog(tmp_path / "events.sqlite")

        def _worker(tid: int):
            for i in range(20):
                ev, ins = log.append(f"a-{tid}", "a.ping.say", {"n": i}, key=f"k-{tid}-{i}", team="default", meta={"seen_cursor": i})
                assert ins
                log.add_topics([("team:default", ev.seq)])

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_worker, range(8)))
        assert log.last_seq() == 160

        ev1, ins1 = log.append("a-0", "a.ping.say", {"n": 0}, key="k-0-0", team="default")
        assert not ins1 and ev1.body == {"n": 0}
        with pytest.raises(KeyMismatch):
            log.append("a-0", "a.ping.say", {"n": 999}, key="k-0-0", team="default")

        with closing(EventLog(tmp_path / "events.sqlite", read_only=True)) as ro_log:
            evs, cur, more = ro_log.query_topics(("team:default",), after=0, limit=50)
            assert ro_log.last_seq() == 160 and len(evs) == 50 and cur == 50 and more is True and evs[0].meta == {"seen_cursor": 0}

        jl = tmp_path / "export.jsonl"
        assert log.export_jsonl(jl) == 160
        with closing(EventLog(tmp_path / "reimport" / "events.sqlite")) as fresh:
            assert fresh.import_jsonl(jl) == 160 and fresh.last_seq() == 160
            assert fresh.get(1).meta == log.get(1).meta and fresh.get(160).body == log.get(160).body


def test_auth_schema_scoped_token_and_depth1_emit(tmp_path: Path, open_rt):
    rt = open_rt(tmp_path, _cfg(agents=[{"name": "a1", "team": "default", "model": "claude-opus-4-6"}, {"name": "a2", "team": "default"}]), extensions=[PingExt(emit_chain=True)])
    t1 = rt.agent_token("a1")
    assert rt.verify_agent_token(t1)["name"] == "a1"
    with pytest.raises(Refusal):
        rt.verify_proxy_token(t1)

    # Scoped proxy token works across models, stays session-fenced, and revokes on restart
    sc_tok = rt.scoped_proxy_token("a1", "job:j1")
    hold = rt.internal_hold({"token": sc_tok, "call_id": "sc-1", "est_usd": 0.01, "model": "gpt-5.4"})
    assert hold["ok"] is True and hold["agent"] == "a1"
    assert "ping.say" in rt.action_schemas()

    ev = _act(rt, "a1", "ping.say", "k1", {"text": "hello", "score": 98.5, "urgent": True, "tags": [f"t{i}" for i in range(200)]}, meta={"turn": 1, "seen_cursor": 3})
    assert ev.body["score"] == 98.5 and ev.body["urgent"] is True and len(ev.body["tags"]) == 200 and ev.meta == {"turn": 1, "seen_cursor": 3}

    for i, bad in enumerate([{"text": "x", "score": True}, {"text": "x", "score": float("nan")}, {"text": "x", "urgent": 1}, {"text": "x", "tags": ["a"] * 257}]):
        with pytest.raises(Refusal):
            _act(rt, "a1", "ping.say", f"bad-{i}", bad)
    for i, bad_name in enumerate(("../evil", "foo/bar", ".dot", "a..b")):
        with pytest.raises(Refusal):
            rt.op({"action": "add", "key": f"add-{i}", "agent": {"name": bad_name, "team": "default"}})

    kinds = [e.kind for e in rt.log.iter_events()]
    assert "ping.alert" in kinds and "ping.alert2" not in kinds and "sys.deliver" not in kinds
    res = rt.deliver("a2", after=0, limit=50)
    assert res["status"] == "ok" and len(res["events"]) == 2 and all("meta" not in e for e in res["events"])

    rt.op({"action": "restart", "key": "op-r1", "agent": "a1"})
    with pytest.raises(Refusal):
        rt.verify_agent_token(t1)
    with pytest.raises(Refusal):
        rt.internal_hold({"token": sc_tok, "call_id": "sc-stale", "est_usd": 0.01})
    t2 = rt.agent_token("a1")
    assert rt.verify_agent_token(t2)["name"] == "a1"
    rt.op({"action": "remove", "key": "op-rm", "agent": "a1"})
    with pytest.raises(Refusal):
        rt.verify_agent_token(t2)


def test_budgets_holds_ttl_overbudget_winddown_and_custom_axes(tmp_path: Path, open_rt):
    b = Budgets({"run": {"usd": 1.0, "checks": 2}, "agent/a1": {"usd": 0.6}}, hold_ttl=60.0, max_inflight=2)
    b.place_hold("c1", "a1", "default", 0.3, now=1000.0)
    b.place_hold("c2", "a1", "default", 0.3, now=1000.0)
    with pytest.raises(Refusal) as exc_429:
        b.place_hold("c3", "a1", "default", 0.1, now=1000.0)
    assert exc_429.value.status == 429 and b.sweep_holds(now=1061.0) == 2
    with pytest.raises(OverBudget) as exc_402:
        b.place_hold("c4", "a1", "default", 0.7, now=1062.0)
    assert exc_402.value.status == 402

    rt = open_rt(tmp_path, _cfg(budget={"usd": 1.0, "checks": 2, "seconds": 60}))
    rt.charge_axis("a1", "checks", 1, key="chk-1")
    rt.charge_axis("a1", "checks", 1, key="chk-2")
    with pytest.raises(OverBudget):
        rt.charge_axis("a1", "checks", 1, key="chk-3")
    unp = rt.internal_charge({"call_id": "u1", "agent": "a1", "model": "claude-future", "usd": None, "unpriced": True, "tokens": 500})
    assert unp["usd"] is None and unp["unpriced"] is True and rt.status()["unpriced"] == 1
    rt.internal_charge({"call_id": "c-92", "agent": "a1", "usd": 0.92, "tokens": 100})
    # No synthetic sys.winddown events are emitted near budget or time limits.
    rt.step_tick()
    rt.started_at -= 50.0
    rt.step_tick()
    assert not any(e.kind == "sys.winddown" for e in rt.log.iter_events())

    rt.internal_charge({"call_id": "c-cap", "agent": "a1", "usd": 0.15, "tokens": 100})
    assert rt.deliver("a1", after=0)["status"] == "budget_spent"
    rt.op({"action": "budget", "key": "bg-raise", "scope": "run", "limits": {"usd": 5.0, "checks": 5}})
    assert rt.deliver("a1", after=0)["status"] == "ok"


@pytest.mark.asyncio
async def test_team_scoping_and_global_steer(tmp_path: Path, open_rt):
    cfg = _cfg(agents=[{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}], teams=[{"name": "red"}, {"name": "blue"}])
    rt = open_rt(tmp_path, cfg, extensions=[PingExt()])
    _act(rt, "r1", "ping.say", "r-1", {"text": "secret-red"})
    _act(rt, "b1", "ping.say", "b-1", {"text": "secret-blue"})
    assert [e["body"]["text"] for e in rt.deliver("r1", after=0)["events"]] == ["secret-red"]
    assert [e["body"]["text"] for e in rt.deliver("b1", after=0)["events"]] == ["secret-blue"]

    rv = rt.view(viewer_agent="r1")
    assert rv.viewer_team == "red" and rv.agents == ("r1",) and rv.teams == ("red",) and [x["text"] for x in rv.ext_state("ping")] == ["secret-red"]
    for fn in (lambda: rv.team("b1"), lambda: rv.ext_state("ping", team="blue"), lambda: rv.remaining("team/blue", "usd")):
        with pytest.raises(PermissionError):
            fn()
    for key, act_name, body, extra in [("x-1", "ping.whisper", {"text": "hi", "target": "b1"}, {}), ("x-2", "ping.say", {"text": "hi"}, {"to": "blue"}), ("x-3", "ping.say", {"text": "hi"}, {"to": "b1"})]:
        with pytest.raises(Refusal):
            _act(rt, "r1", act_name, key, body, **extra)
    assert _act(rt, "r1", "ping.whisper", "x-4", {"text": "ok", "target": "r1"}).body["target"] == "r1"

    rt.internal_charge({"call_id": "c-r", "agent": "r1", "usd": 0.25, "tokens": 100})
    rt.internal_charge({"call_id": "c-b", "agent": "b1", "usd": 0.75, "tokens": 300})
    rt.op({"action": "steer", "key": "st-all", "text": "wrap up"})
    app = create_app(rt)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r_red = (await c.get("/status", headers=_hdr(rt.agent_token("r1")))).json()
            assert r_red["team"] == "red" and set(r_red["agents"]) == {"r1"} and "last_seq" not in r_red and r_red["spent"]["usd"] == pytest.approx(0.25)
            r_view = (await c.get("/status", headers=_hdr(rt.view_token))).json()
            assert set(r_view["agents"]) == {"r1", "b1"} and r_view["spent"]["usd"] == pytest.approx(1.0)
            for agent in ("r1", "b1"):
                assert any(e["kind"] == "op.steer" and e["body"]["text"] == "wrap up" for e in (await c.get("/deliver?after=0&wait=0", headers=_hdr(rt.agent_token(agent)))).json()["events"])


def test_config_kits_external_ext_and_resources(tmp_path: Path, open_rt):
    ext_file = tmp_path / "scorer.py"
    ext_file.write_text(
        "from swarmory.core import BaseExtension, EmittedEvent\nclass Scorer(BaseExtension):\n"
        "    name, actions = 's3', {'s3.answer': {'val': ('float', 0.0, 1.0)}}\n"
        "    def __init__(self, target=0.75): self.target, self.scores = float(target), {}\n"
        "    def apply_event(self, ev):\n        if ev.kind == 's3.score': self.scores[ev.body['agent']] = ev.body['score']\n"
        "    def react(self, ev, view):\n        return [EmittedEvent(kind='s3.score', body={'agent': ev.by, 'score': round(1.0 - abs(ev.body['val'] - self.target), 4)}, team=ev.team)] if ev.kind == 'a.s3.answer' else []\n",
        encoding="utf-8",
    )
    inst, h1 = load_extension({"use": "./scorer.py:Scorer", "target": 0.8}, base_dir=tmp_path)
    rt = open_rt(tmp_path / "run", _cfg(), extensions=[inst])
    _act(rt, "a1", "s3.answer", "ans-1", {"val": 0.75})
    assert inst.scores["a1"] == pytest.approx(0.95)
    ext_file.write_text(ext_file.read_text(encoding="utf-8") + "\n# trailing comment\n", encoding="utf-8")
    assert load_object("./scorer.py:Scorer", base_dir=tmp_path)[1] == h1 and len(compute_config_hash({"agent": []}, {"s3": h1})) == 16

    kit_cfg = load_design({
        "kit": "team",
        "agent": [{"harness": "mock", "model": "mock", "private_prompt": "Be concise.", "resources": {"cpu": [1, 4], "memory": 2048, "gpu": "A10G"}}],
        "extension": [{"use": "git", "enabled": False}, {"use": "review", "require_review": True}],
        "limits": {"max_oauth_agents": 12},
    })
    uses = [e["use"] for e in kit_cfg["extension"]]
    assert uses == ["message-board", "review"] and "workspace" not in kit_cfg and kit_cfg["limits"]["max_oauth_agents"] == 12
    assert kit_cfg["agents"][0]["private_prompt"] == "Be concise." and kit_cfg["agents"][0]["resources"] == {"cpu": (1.0, 4.0), "memory": 2048, "gpu": "A10G"}

    # Git is configured only as an extension. Access belongs to each agent.
    git_cfg = load_design({"extension": [{"use": "git", "default_branch": "dev", "max_push_bytes": 1024}], "agent": [{"name": "a1", "git_access": "read"}]})
    assert git_cfg["extension"] == [{"use": "git", "default_branch": "dev", "max_push_bytes": 1024}]
    assert git_cfg["agents"][0]["git_access"] == "read"
    shared_cfg = load_design({"kit": "team", "extension": [{"use": "git", "enabled": False}], "sandbox": {"shared_workdir": True}, "agent": [{"name": "a1"}]})
    assert shared_cfg["sandbox"]["shared_workdir"] is True and [e["use"] for e in shared_cfg["extension"]] == ["message-board"]
    none_cfg = load_design({"agent": [{"name": "a1"}]})
    assert none_cfg["extension"] == []
    for bad_ws in (
        {"kit": "message-board", "agent": [{"name": "a1"}]},
        {"workspace": {"mode": "git"}, "agent": [{"name": "a1"}]},
        {"extension": [{"use": "git", "mode": "none"}]},
        {"extension": [{"use": "git", "mode": "bogus"}]},
        {"workspace": "git"},
        {"agent": [{"name": "a1", "workspace": "admin"}]},
        {"agent": [{"name": "a1", "git_access": "admin"}]},
        {"extension": [{"use": "git", "mode": "git"}]},
        {"sandbox": {"shared_workdir": "yes"}},
        {"kit": "team", "sandbox": {"shared_workdir": True}},
    ):
        with pytest.raises(ConfigError):
            load_design(bad_ws)

    no_web_cfg = load_design(parse_agents_spec("mock:mock=3", kit="team", no_web=True))
    assert no_web_cfg["no_web"] is True and len({a["name"] for a in no_web_cfg["agents"]}) == 3
    names = [a["name"] for a in expand_agents({"agent": [{"name": "ada"}, {"count": 5}, {"count": 5}]})]
    assert names[0] == "ada" and len(set(names)) == 11 and all(n in NAMES for n in names[1:])
    assert load_limits({"hold_ttl": 30.0, "max_oauth_agents": 5}).max_oauth_agents == 5

    # Deleted legacy keys are rejected cleanly
    for bad in (
        {"kit": "eval", "agent": [{"name": "a1"}]},
        {"kit": "fork-and-flush", "agent": [{"name": "a1"}]},
        {"tick": {"driver": "lockstep"}},
        {"isolate": True},
        {"pacing": True},
        {"proxy_policy": {"no_hosted_tools": True}},
        {"proxy_service": [{"name": "s", "upstream": "https://example.com", "auth": "none"}]},
        {"limits": {"modal_max_inputs": 100}},
        {"agent": [{"name": "verify"}]},
        {"agent": [{"name": "../escape"}]},
        {"agent": [{"name": "a1", "resources": {"cpu": 999}}]},
        {"agent": [{"name": "a1", "resources": {"memory": 64}}]},
        {"agent": [{"name": "a1", "resources": {"gpu": "bad gpu!"}}]},
    ):
        with pytest.raises(ConfigError):
            load_design(bad)

    assert norm_rel_path("./src/a.py/") == "src/a.py" and in_paths("src/a.py", ["src"])
    check_path("src/ok.py")
    check_mode("100644")
    check_collisions(["a.py", "b.py"])
    for fn in (lambda: check_path("../escape.py"), lambda: check_path(".git/config"), lambda: check_mode("120000"), lambda: check_collisions(["ReadMe.md", "readme.md"])):
        with pytest.raises(Refusal):
            fn()


@pytest.mark.asyncio
async def test_async_server_endpoints_longpoll_on_commit_and_auth(tmp_path: Path, open_rt):
    svc = ServiceTestExt(fail_stop=True)
    cfg = _cfg(agents=[{"name": "a1", "team": "default", "model": "claude-opus-4-6"}, {"name": "a2", "team": "default", "model": "gpt-5.4"}, {"name": "a3", "team": "default"}], budget={"usd": 0.50}, no_web=True)
    rt = open_rt(tmp_path / "run", cfg, extensions=[PingExt(), svc])
    app = create_app(rt)
    async with app.router.lifespan_context(app):
        assert svc.started is True
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            h1, h2, h3, h_op, h_v, h_px = _hdr(rt.agent_token("a1")), _hdr(rt.agent_token("a2")), _hdr(rt.agent_token("a3")), _hdr(rt.op_token), _hdr(rt.view_token), _hdr(rt.proxy_auth)
            assert (await c.get("/healthz")).json()["ok"] is True and (await c.get("/svc/ping", headers=h1)).json() == {"svc": "ok", "agent": "a1"}

            poll = asyncio.create_task(c.get("/deliver?after=0&limit=50&wait=5", headers=h2))
            await asyncio.sleep(0.03)
            t0 = time.monotonic()
            act_r = await c.post("/act", headers=h1, json={"action": "ping.say", "key": "lp-1", "body": {"text": "wake!", "wake_only": "a2"}})
            assert act_r.status_code == 200 and act_r.json()["woke_count"] == 1 and (time.monotonic() - t0) < 1.0 and (await poll).json()["wake"] is True
            assert (await c.get("/deliver?after=0&wait=0", headers=h3)).json()["wake"] is False
            await asyncio.sleep(0.02)
            assert "a.ping.say" in svc.committed_kinds

            cur3 = (await c.get("/deliver?after=0&wait=0", headers=h3)).json()["cursor"]
            await c.post("/act", headers=h1, json={"action": "ping.say", "key": "q1", "body": {"text": "quiet", "quiet": True}})
            assert (await c.get(f"/deliver?after={cur3}&wait=0.12", headers=h3)).json()["events"] == []
            assert len((await c.get(f"/deliver?after={cur3}&wait=0", headers=h3)).json()["events"]) == 1
            assert (await c.post("/heartbeat", headers=h1, json={})).json()["ok"] is True
            assert (await c.get("/state/overview", headers=h2)).json()["sections"]["ping"]["count"] == 2 and (await c.get("/state/ping", headers=h2)).json()["count"] == 2

            boot_resp = (await c.post("/internal/boot", headers=h_px, json={})).json()
            assert boot_resp["run_id"] == "test-run" and boot_resp["no_web"] is True and "proxy_policy" not in boot_resp
            assert (await c.post("/internal/hold", headers=h_px, json={"token": rt.proxy_token("a1"), "call_id": "c1", "est_usd": 0.2, "model": "claude-haiku-4-5"})).status_code == 200
            assert (await c.post("/internal/hold", headers=h_px, json={"token": rt.proxy_token("a1"), "call_id": "c-bad", "est_usd": 0.01, "model": "gpt-5.4"})).status_code == 403
            assert (await c.post("/internal/hold", headers=h_px, json={"token": rt.proxy_token("a1"), "call_id": "c-big", "est_usd": 5.0, "model": "claude-opus-4-6"})).status_code == 402
            assert (await c.post("/internal/charge", headers=h_px, json={"call_id": "c1", "agent": "a1", "model": "claude-opus-4-6", "usd": 0.12, "usage": {"input": 1000, "output": 200}})).json()["tokens"] == 1200
            assert (await c.post("/turn-end", headers=h1, json={"turn": 1, "check_model": True})).json()["status"] == "ok"
            assert (await c.post("/turn-end", headers=h1, json={"turn": 2, "check_model": True})).json()["status"] == "no_model_answer"
            assert (await c.post("/internal/pause", headers=h_px, json={"agent": "a1", "seconds": 0.15, "reason": "429"})).status_code == 200
            assert (await c.get("/deliver?after=0&wait=0", headers=h1)).json()["status"] == "paused"

            assert (await c.get("/api/status", headers=h_v)).status_code == 200
            for path, body in (("/op", {"action": "stop", "key": "x"}), ("/api/op", {"action": "stop", "key": "x"}), ("/internal/boot", {})):
                assert (await c.post(path, headers=h_v, json=body)).status_code == 403
            assert (await c.get("/deliver?after=0", headers=_hdr("bad-token"))).status_code in (401, 403)
            for payload in ({"action": "add", "key": "op-add", "agent": {"name": "a4", "team": "default"}}, {"action": "budget", "key": "op-bg", "scope": "run", "limits": {"usd": 20.0}}, {"action": "remove", "key": "op-rm", "agent": "a4"}):
                assert (await c.post("/op", headers=h_op, json=payload)).status_code == 200
    assert svc.stopped_reason == "shutdown"


def test_read_only_runtime_and_replay_determinism(tmp_path: Path, open_rt):
    sec = _secrets()
    cfg = _cfg(budget={"usd": 10.0}, record_deliveries=True)
    with closing(Runtime(tmp_path / "run", cfg, sec, extensions=[PingExt()])) as rt:
        _act(rt, "a1", "ping.say", "r1", {"text": "persist"})
        assert len(rt.deliver("a2", after=0)["events"]) == 1 and any(e.kind == "sys.deliver" for e in rt.log.iter_events())
        rt.step_tick()
        rt.end("completed")
        rt.log.export_jsonl(tmp_path / "dump.jsonl")
        # Read-only Runtime can open concurrently while live writer holds lock, without mutating lock or writing
        ping_ro = PingExt()
        with closing(Runtime(tmp_path / "run", cfg, extensions=[ping_ro], read_only=True)) as ro:
            assert ro.tick == 1 and ro.ended is True and len(ping_ro.by_team["default"]) == 1
            with pytest.raises(PermissionError):
                ro.step_tick()
            with pytest.raises(PermissionError):
                ro.append("core", "sys.tick", {"n": 99})

    fresh_dir = tmp_path / "rebuilt"
    with closing(EventLog(fresh_dir / "events.sqlite")) as fresh_log:
        fresh_log.import_jsonl(tmp_path / "dump.jsonl")
    rt3 = open_rt(fresh_dir, {**cfg, "record_deliveries": False}, sec, extensions=[PingExt()])
    assert rt3.log.has_topics() is True and rt3.tick == 1 and rt3.ended is True


@pytest.mark.asyncio
async def test_concurrent_agents_fast(tmp_path: Path, open_rt):
    n_agents = 40
    agents = [{"name": f"a-{i}", "team": f"t-{i % 4}"} for i in range(n_agents)]
    rt = open_rt(tmp_path / "conc", _cfg(agents=agents, teams=[{"name": f"t-{t}"} for t in range(4)], budget={"usd": 100.0}), extensions=[PingExt()])
    app = create_app(rt)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            async def _step(idx: int) -> int:
                h = _hdr(rt.agent_token(f"a-{idx}"))
                assert (await c.post("/heartbeat", headers=h, json={})).status_code == 200
                assert (await c.post("/act", headers=h, json={"action": "ping.say", "key": f"c-{idx}", "to": f"t-{idx % 4}", "body": {"text": f"m-{idx}"}})).status_code == 200
                dl = await c.get("/deliver?after=0&limit=50&wait=0", headers=h)
                assert dl.status_code == 200 and dl.json()["status"] == "ok"
                return len(dl.json()["events"])

            counts = await asyncio.gather(*(_step(i) for i in range(n_agents)))
            assert len(counts) == n_agents and all(n >= 1 for n in counts)
            assert all(len(rt.exts.by_name["ping"].by_team[f"t-{t}"]) == 10 for t in range(4))


def test_sandbox_config_midturn_inbox_and_zero_limits(tmp_path: Path):
    from swarmory.config import load_limits, load_sandbox

    assert load_sandbox({"image": "ubuntu:24.04", "apt": ["jq"], "pip": ["numpy"], "run": ["echo ok"], "env": {"MY_FLAG": "1"}, "cpu": [0.5, 4.0], "memory": [1024, 8192]})["cpu"] == [0.5, 4.0]
    for bad in ({"unknown": 1}, {"image": "bad image"}, {"env": {"ANTHROPIC_API_KEY": "sk"}}, {"env": {"PATH": "/tmp"}}, {"cpu": [4.0, 1.0]}, {"memory": 64}):
        with pytest.raises(ConfigError):
            load_sandbox(bad)

    dt = tmp_path / "swarmory.toml"
    dt.write_text('kit = "team"\nmidturn_inbox = true\n[budget]\nseconds = 420\n[sandbox]\nimage = "python:3.12-slim"\npip = ["scipy"]\nenv = { FOO = "bar" }\n[[agent]]\nname = "ada"\nharness = "mock"\nargs = ["--verbose"]\n', encoding="utf-8")
    d = load_design(dt)
    assert d["midturn_inbox"] is True and d["sandbox"]["pip"] == ["scipy"] and d["agents"][0]["args"] == {"cli_args": ["--verbose"]}
    with pytest.raises(ConfigError, match="unknown key"):
        load_limits({"max_tree_bytes": 0})


def test_traces_store_ro_live_agents_and_malformed_turn_ts(tmp_path: Path):
    tr_dir = tmp_path / "traces"
    w = TraceStore(tr_dir)
    ro = TraceStore(tr_dir, read_only=True)
    try:
        assert ro.list_agents() == []
        # Malformed turn/ts values (null, string, bool, NaN) must not crash
        w.append_jsonl("a1", '{"turn":null,"ts":"not-a-float","text":"hi"}\n{"turn":"bad","ts":true,"text":"ok"}\nnot json', turn=2)
        assert ro.list_agents() == ["a1"]
        # Newly added agent appears immediately in read-only list_agents (no stale cache)
        w.append_jsonl("b2", '{"kind":"msg","text":"from b2"}', turn=1)
        assert ro.list_agents() == ["a1", "b2"]
        res = ro.agent_trace("a1")
        assert res["total"] == 3 and all(it["turn"] == 2 for it in res["items"])
    finally:
        ro.close()
        w.close()


def test_active_turn_working_state_and_extension_driven_guide(tmp_path: Path, open_rt):
    from swarmory.extensions.message_board import MessageBoard
    from swarmory.extensions.task_board import TaskBoard
    from swarmory.guide import generate_guide
    from swarmory.viewer.server import ViewerState

    rt = Runtime(tmp_path / "live-state", {"run_id": "r-live", "agents": [{"name": "lead", "team": "default"}, {"name": "w1", "team": "default"}]}, _secrets())
    try:
        assert rt.status()["agents"]["lead"]["state"] == "waiting" and rt.status()["agents"]["lead"]["turn"] == 0
        rt.heartbeat("lead", {"turn": 1, "state": "working"})
        assert rt.status()["agents"]["lead"]["state"] == "working" and rt.status()["agents"]["lead"]["turn"] == 1
        vs = ViewerState(runtime=rt)
        lead_row = next(a for a in vs.summary(force=True)["agents"] if a["name"] == "lead")
        assert lead_row["state"] == "working" and lead_row["turn"] == 1
        rt.internal_hold({"token": rt.proxy_token("w1"), "call_id": "c1", "est_usd": 0.01})
        assert rt.status()["agents"]["w1"]["state"] == "working" and rt.status()["agents"]["w1"]["turn"] == 1
        rt.turn_end("lead", {"turn": 1, "status": "ok"})
        assert rt.status()["agents"]["lead"]["state"] == "waiting" and rt.status()["agents"]["lead"]["turn"] == 1
        rt.end("completed")
        assert rt.status()["agents"]["w1"]["state"] == "stopping"
        rt.internal_charge({"agent": "w1", "call_id": "c1", "usd": 0.01})
        assert rt.status()["agents"]["w1"]["state"] == "stopped"
        with pytest.raises(Refusal, match="final accounting"):
            rt.append("core", "after", {})
        assert rt.log.get(rt.log.last_seq()).kind == "sys.end"
    finally:
        rt.close()

    guide = generate_guide({"name": "ada", "team": "default"}, extensions=[MessageBoard(), PingExt()])
    assert "`message-board.create` name, about?, members?[]" in guide and "## Messaging" in guide
    assert "`ping.say` text" in guide and "Swarmory MCP tools" in guide and "## Team Workflow" not in guide

    # Timer ticks are suppressed when nothing needs them, and enabled for TaskBoard or explicit [tick] / ticks budget.
    rt_quiet = open_rt(tmp_path / "quiet", {"agents": [{"name": "a1"}]}, extensions=[MessageBoard(allow_dms=True, channels=False)])
    assert not rt_quiet.needs_timer_ticks()
    rt_tb = open_rt(tmp_path / "with-tb", {"agents": [{"name": "a1"}]}, extensions=[TaskBoard()])
    assert rt_tb.needs_timer_ticks()
    rt_explicit = open_rt(tmp_path / "with-tick", {"agents": [{"name": "a1"}], "tick": {"driver": "timer", "interval_seconds": 10}}, extensions=[])
    assert rt_explicit.needs_timer_ticks()
    rt_budget = open_rt(tmp_path / "with-tb-bud", {"agents": [{"name": "a1"}], "budget": {"ticks": 5}}, extensions=[])
    assert rt_budget.needs_timer_ticks()

    # Deterministic agent name generation via rng_seed (including 0)
    d_zero_1 = load_design({"rng_seed": 0, "agent": [{"harness": "mock", "model": "mock", "count": 3}]})
    d_zero_2 = load_design({"rng_seed": 0, "agent": [{"harness": "mock", "model": "mock", "count": 3}]})
    assert [a["name"] for a in d_zero_1["agents"]] == [a["name"] for a in d_zero_2["agents"]]
    with pytest.raises(ConfigError, match="rng_seed"):
        load_design({"rng_seed": True, "agent": [{"harness": "mock", "model": "mock"}]})


@pytest.mark.asyncio
async def test_p0_stop_flushes_commits_multiteam_all_wakeup_meter_locks_and_transitive_needs(tmp_path: Path, open_rt, monkeypatch):
    from swarmory.reader import fold_run_state

    # 1. apply_op("stop") awaits flush_commits() before running on_stop()
    order: list[str] = []

    class SlowCommitExt(BaseExtension):
        name = "slow"
        async def on_commit(self, events, srt):
            if any(e.kind == "a.ping.say" for e in events):
                await asyncio.sleep(0.05)
                order.append("commit_done")
        async def on_stop(self, srt, reason):
            order.append(f"stop:{reason}")

    rt_s = open_rt(tmp_path / "stop-race", _cfg(), extensions=[PingExt(), SlowCommitExt()])
    app_s = create_app(rt_s)
    async with app_s.router.lifespan_context(app_s):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_s), base_url="http://test") as c:
            assert (await c.post("/act", headers=_hdr(rt_s.agent_token("a1")), json={"action": "ping.say", "key": "k1", "body": {"text": "hi"}})).status_code == 200
            assert (await c.post("/op", headers=_hdr(rt_s.op_token), json={"action": "stop", "key": "st1", "reason": "done"})).status_code == 200
    assert order == ["commit_done", "stop:done"]

    # 2. Multi-team long-poll wakes immediately on broadcast "all" op.steer
    mt_cfg = _cfg(agents=[{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}], teams=[{"name": "red"}, {"name": "blue"}])
    rt_mt = open_rt(tmp_path / "mt-wake", mt_cfg, extensions=[PingExt()])
    app_mt = create_app(rt_mt)
    async with app_mt.router.lifespan_context(app_mt):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mt), base_url="http://test") as c:
            poll = asyncio.create_task(c.get("/deliver?after=0&wait=5", headers=_hdr(rt_mt.agent_token("r1"))))
            await asyncio.sleep(0.03)
            t0 = time.monotonic()
            assert (await c.post("/op", headers=_hdr(rt_mt.op_token), json={"action": "steer", "key": "st-all", "text": "wrap up"})).status_code == 200
            resp = await poll
            assert (time.monotonic() - t0) < 1.0 and any(e["kind"] == "op.steer" for e in resp.json()["events"])

    # 3. Concurrent InProcessMeter calls under Runtime.lock alongside live op.add/turn_end
    rt_c = open_rt(tmp_path / "meter-lock", _cfg(budget={"usd": 100.0}))
    tok_a1 = rt_c.proxy_token("a1")

    def _meter_worker(idx: int) -> None:
        rt_c.internal_boot({})
        rt_c.internal_hold({"token": tok_a1, "call_id": f"c-{idx}", "est_usd": 0.01})
        rt_c.internal_charge({"call_id": f"c-{idx}", "agent": "a1", "usd": 0.005, "tokens": 10})
        if idx % 5 == 0:
            rt_c.internal_pause({"agent": "a2", "seconds": 0.01, "reason": "429", "key": f"p-{idx}"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_meter_worker, i) for i in range(20)]
        for j in range(5):
            rt_c.op({"action": "add", "key": f"add-{j}", "agent": {"name": f"dyn-{j}", "team": "default"}})
            rt_c.turn_end("a1", {"turn": j + 1})
        for f in futs:
            f.result()
    assert rt_c.budgets.spent_of("agent/a1", "tokens") == 200

    # 4. Offline replay drops transitive dependents C -> B -> A when A is untrusted
    class ExtB(BaseExtension):
        name, needs = "ext_b", ("ext_a",)
    class ExtC(BaseExtension):
        name, needs = "ext_c", ("ext_b",)

    ext_a_file = tmp_path / "ext_a.py"
    ext_a_file.write_text("from swarmory.core import BaseExtension\nclass ExtA(BaseExtension):\n    name = 'ext_a'\n", encoding="utf-8")
    tr_dir = tmp_path / "trans-needs"
    tr_cfg = {**_cfg(), "extension": [{"use": f"{ext_a_file}:ExtA"}, {"use": "ext_b"}, {"use": "ext_c"}]}
    with closing(Runtime(tr_dir, tr_cfg, _secrets(), extensions=[])):
        pass
    (tr_dir / "config.json").write_text(json.dumps(tr_cfg), encoding="utf-8")
    monkeypatch.setattr("swarmory.reader.get_extensions_registry", lambda: {"ext_b": ExtB, "ext_c": ExtC})
    folded = fold_run_state(tr_dir, trust_extensions=False)
    assert "ext_b" not in folded["sections"] and "ext_c" not in folded["sections"]

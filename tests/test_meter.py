"""Call admission, delivery and turn completion must agree on a single meter."""

import asyncio
import time

import httpx
import pytest

from swarmory.core import KeyMismatch, OverBudget, Refusal, Runtime
from swarmory.proxy.usage import load_pricing_catalog, price_usage
from swarmory.server import create_app

CFG = {"agents": [{"name": "alice"}, {"name": "bob"}], "budget": {"usd": 1, "tokens": 50, "jobs": 1}}
SEC = {k: f"test-{k}" for k in ("secret", "proxy", "op", "view")}


def reserve(rt, agent, call, amount):
    return rt.internal_hold({"token": rt.proxy_token(agent), "call_id": call, "est_usd": amount})


@pytest.mark.asyncio
@pytest.mark.parametrize("release", ["charge", "pause", "expire"])
async def test_worker_wakes_without_a_cap_change(tmp_path, release):
    with Runtime(tmp_path, CFG, SEC) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://coordinator"
        ) as client:
            rt.budgets.place_hold("one", "alice", "default", 0.8)
            with pytest.raises(OverBudget):
                reserve(rt, "bob", "two", 0.3)
            assert rt.turn_end("bob", {"turn": 1, "status": "budget_spent"})["reason"] == "reserved"
            assert rt.turns["bob"] == 0
            assert rt.deliver("bob")["reason"] == "reserved"
            headers = {"Authorization": f"Bearer {rt.agent_token('bob')}"}
            poll = asyncio.create_task(client.get("/deliver?wait=10", headers=headers))
            await asyncio.sleep(0.01)
            assert not poll.done()
            if release == "charge":
                rt.internal_charge({"call_id": "one", "agent": "alice", "tokens": 2, "usd": 0.1})
            elif release == "pause":
                rt.internal_pause({"release_call_id": "one", "agent": "alice", "seconds": 30})
            else:
                rt.budgets.sweep_holds(time.monotonic() + 1000)
                rt.step_tick()
            assert (await asyncio.wait_for(poll, 1)).json()["status"] == "ok"
            # A retry that missed the release must not wait for another event.
            ready = client.get("/deliver?wait=10&until_ready=1", headers=headers)
            assert (await asyncio.wait_for(ready, 1)).json()["status"] == "ok"
            assert reserve(rt, "bob", "two", 0.3)["turn"] == 1
            rt.internal_charge({"call_id": "two", "agent": "bob", "tokens": 2, "usd": 0.3})
            assert rt.turn_end("bob", {"turn": 1, "check_model": True})["status"] == "ok"


@pytest.mark.parametrize("expire", [False, True])
def test_old_settlement_is_billed_once_and_never_credits_a_new_session(tmp_path, expire):
    with Runtime(tmp_path, CFG, SEC) as rt:
        hold = reserve(rt, "alice", "c", 0.1)
        assert hold == reserve(rt, "alice", "c", 0.1)
        with pytest.raises(Refusal):
            reserve(rt, "bob", "c", 0.1)
        with pytest.raises(Refusal):
            rt.internal_charge({"call_id": "c", "agent": "bob", "usd": 0.03})
        rt.op({"action": "restart", "agent": "alice", "key": "again"})
        charge = {"agent": "alice", "call_id": "c", "usd": 0.03, "tokens": 10}
        if expire:
            rt.budgets.sweep_holds(time.monotonic() + 1000)
            charge.update(session=hold["session"], turn=hold["turn"])
        assert rt.internal_charge(charge) == rt.internal_charge(charge)
        assert rt.budgets.totals()["tokens"] == 10
        with pytest.raises(KeyMismatch):
            rt.internal_charge(dict(charge, tokens=11))
        with pytest.raises(Refusal):
            reserve(rt, "alice", "c", 0.1)
    with Runtime(tmp_path, CFG, SEC) as rt:
        assert rt.turn_end("alice", {"turn": 1, "check_model": True})["status"] == "no_model_answer"
        reserve(rt, "alice", "d", 0.1)
        rt.internal_charge({"agent": "alice", "call_id": "d", "tokens": 40, "usd": 0.1})
        assert rt.turn_end("alice", {"turn": 1, "check_model": True})["status"] == "ok"
        assert rt.deliver("bob")["reason"] == "limit"
        with pytest.raises(OverBudget):
            reserve(rt, "bob", "over", 0)


def test_custom_axes_cannot_forge_charges_or_block_unrelated_model_calls(tmp_path):
    with Runtime(tmp_path, CFG, SEC) as rt:
        detail = {"scopes": ["agent/bob"], "tokens": 500, "call_id": "forged"}
        first = rt.charge_axis("alice", "jobs", 1, key="one", detail=detail)
        assert first.seq == rt.charge_axis("alice", "jobs", 1, key="one", detail=detail).seq
        assert rt.budgets.totals()["tokens"] == 0
        assert rt.budgets.spent_of("agent/alice", "jobs") == 1
        with pytest.raises(OverBudget):
            rt.charge_axis("alice", "jobs", 1, key="two")
        for bad in (-1, float("nan"), float("inf")):
            with pytest.raises(Refusal):
                rt.charge_axis("alice", "jobs", bad)
        assert reserve(rt, "alice", "ok", 0.3)["ok"]
        rt.end()
        with pytest.raises(Refusal):
            rt.internal_hold({"token": rt.proxy_token("alice"), "check_only": True})
        rt.internal_charge({"call_id": "ok", "agent": "alice", "usd": None, "incomplete": True})
        assert rt.finalized
        assert rt.log.get(rt.log.last_seq()).body["incomplete"] == 1
        with pytest.raises(Refusal):
            rt.internal_charge({"call_id": "new", "agent": "alice", "usd": 1})


def test_astra_standard_and_long_context_estimates():
    rates = load_pricing_catalog()
    assert price_usage(rates, "gpt-6.3-astra", {"input": 272000, "output": 1}) == pytest.approx(2.17604)
    assert price_usage(rates, "gpt-6.3-astra", {"input": 272000, "cached": 1, "output": 1}) == pytest.approx(4.3520608)


def test_authorized_hold_knows_the_current_roster_and_configured_price(tmp_path):
    cfg = {"agents": [{"name": "alice", "harness": "codex", "model": "openai/gpt-6.3-astra",
                       "private_prompt": "never needed by the proxy"}],
           "prices": {"openai/gpt-6.3-astra": {"input_cost_per_token": 0.01, "output_cost_per_token": 0.02}}}
    with Runtime(tmp_path, cfg, SEC) as rt:
        boot = rt.internal_boot()
        assert "agents" not in boot
        rates = load_pricing_catalog(boot["prices"])
        assert price_usage(rates, "gpt-6.3-astra", {"input": 1}) == 0.01
        assert price_usage(rates, "openai/gpt-6.3-astra", {"input": 1}) == 0.01
        before = reserve(rt, "alice", "one", 0.1)
        assert before["harness"] == "codex" and before["harness_count"] == 1
        rt.op({"action": "add", "agent": {"name": "bob", "harness": "codex", "model": "gpt-5.4"}, "key": "add"})
        assert reserve(rt, "alice", "two", 0.1)["harness_count"] == 2
        rt.op({"action": "remove", "agent": "bob", "key": "remove"})
        assert reserve(rt, "alice", "three", 0.1)["harness_count"] == 1


def test_subscription_usage_is_a_budget_estimate_in_live_and_offline_reports(tmp_path):
    from swarmory.reader import build_status_report, format_usage

    with Runtime(tmp_path, CFG, SEC) as rt:
        charge = {"agent": "alice", "subscription": True, "call_id": "sub", "usd": 0.2, "tokens": 7}
        rt.internal_charge(charge)
        rt.internal_charge(charge)
        rt.internal_charge({**charge, "call_id": "failed", "aborted": True})
        rt.internal_charge({**charge, "call_id": "other", "subscription": False, "usd": 0.1})
        live = rt.status()
        final = rt.end().body
    offline = build_status_report(tmp_path)
    for status in (live, final, offline):
        assert status["subscription_usage"] == {"calls": 1, "estimated_usd": 0.2}
        assert status["spent"]["usd"] == 0.3 and status["spent"]["tokens"] == 14
        assert "subscription_calls=1" in format_usage(status)
    assert "unavailable" in format_usage({})


@pytest.mark.parametrize("scope", ["run", "team", "agent"])
def test_usd_limits_require_rates_but_token_only_runs_can_report_unknown_usage(scope):
    from swarmory.launcher import PreflightError, preflight

    agent = {"name": "a", "harness": "codex", "model": "openai/gpt-future"}
    team = {"name": "default"}
    design = {"agents": [agent], "teams": [team], "budget": {"tokens": 400}}
    opts = {"env": {"OPENAI_API_KEY": "local-test"}}
    assert "no known price" in preflight(design, **opts)["warnings"][0]
    ({"run": design, "team": team, "agent": agent}[scope])["budget"] = {"usd": 3}
    with pytest.raises(PreflightError, match="known price"):
        preflight(design, **opts)
    rates = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}
    for invalid in ({}, {**rates, "output_cost_per_token": -1}, {**rates, "input_cost_per_token": float("nan")}):
        with pytest.raises(PreflightError, match="rates"):
            preflight({**design, "prices": {"gpt-future": invalid}}, **opts)
    assert preflight({**design, "prices": {"gpt-future": rates}}, **opts)["ok"]


@pytest.mark.asyncio
async def test_live_usd_cap_rejects_unknown_model_before_upstream(tmp_path):
    from swarmory.proxy import InProcessMeter, ProxyServer, create_app as proxy_app

    agent = {"name": "alice", "harness": "codex", "model": "openai/gpt-future"}
    sent = []
    def upstream(req):
        sent.append(req.url.path)
        return httpx.Response(200, json={"model": "gpt-future", "status": "completed",
                                         "usage": {"input_tokens": 6, "output_tokens": 2}})
    with Runtime(tmp_path, {"run_id": "smoke", "agents": [agent]}, SEC) as rt:
        proxy = ProxyServer(meter=InProcessMeter(rt), default_run="smoke", env={"OPENAI_API_KEY": "test"},
                            upstream_transport=httpx.MockTransport(upstream))
        app = proxy_app(proxy)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://proxy",
            headers={"authorization": "Bearer " + rt.proxy_token("alice")}
        ) as http:
            req = {"model": "gpt-future", "input": "test"}
            assert (await http.post("/openai/v1/responses", json=req)).status_code == 200
            assert rt.budgets.unpriced["run"] == 1
            rt.op({"action": "budget", "key": "cap", "scope": "agent/alice", "limits": {"usd": 1}})
            reply = await http.post("/openai/v1/responses", json=req)
            assert reply.status_code == 403 and "[prices]" in reply.text
            assert len(sent) == 1 and not rt.budgets.holds
            with pytest.raises(Refusal, match="provider"):
                rt.internal_hold({"token": rt.proxy_token("alice"), "call_id": "misrouted", "model": agent["model"],
                                  "provider": "anthropic"})


def test_final_accounting_includes_actual_overruns(tmp_path):
    from swarmory.reader import build_status_report

    with Runtime(tmp_path, CFG, SEC) as rt:
        reserve(rt, "alice", "expensive", 0.5)
        rt.internal_charge({"call_id": "expensive", "agent": "alice", "usd": 1.2, "tokens": 90})
        expected = {"run": {"usd": 0.2, "tokens": 40}}
        assert rt.status()["over_budget"] == rt.end().body["over_budget"] == expected
    assert build_status_report(tmp_path)["over_budget"] == expected

"""Invariants across the accepted command, delivery, replay and snapshots."""
import json
from unittest.mock import patch

import pytest

from swarmory.core import BaseExtension, EmittedEvent, Refusal, Runtime
from swarmory.extensions import MessageBoard, TaskBoard
from swarmory.reader import fold_run_state
from swarmory.tools.fork import fork_run

SECRETS = {k: f"test-{k}" for k in ("op", "secret", "view", "proxy")}
CFG = {"agents": [{"name": "ada"}, {"name": "bea"}]}


def act(rt, verb, key, by="ada", **body):
    return rt.act(by, json.dumps(dict(action=verb, key=key, body=body)).encode())


class Fault(BaseExtension):
    name = "fault"

    def react(self, ev, view):
        if ev.key == "react":
            raise RuntimeError("injected reaction failure")
        if ev.kind == "a.task-board.open":
            return [EmittedEvent("fault.stop", {})]
        return []

    def route_event(self, ev, view):
        if ev.kind == "fault.stop" and ev.on == self.fail_route_on:
            raise RuntimeError("injected routing failure")

    fail_route_on = None


def test_failed_batch_has_no_live_or_durable_effects(tmp_path):
    notifications = []
    ext, fault = TaskBoard(), Fault()
    with Runtime(tmp_path, CFG, SECRETS, [ext, fault], on_commit=lambda *args: notifications.append(args)) as rt:
        before = rt.log.last_seq()
        fault.fail_route_on = before + 1
        for key in ("react", "route"):
            with pytest.raises(RuntimeError, match="injected"):
                act(rt, "task-board.open", key, title=key)
            assert rt.log.last_seq() == rt.log.last_routed() == before
            assert rt.deliver("bea")["events"] == []
            assert not ext.state_for("default").issues
            assert len(notifications) == before
        fault.fail_route_on = None
        assert act(rt, "task-board.open", "saved", title="ok").result["id"] == "i1"
        assert not rt.ended  # A local fault.stop is not a run stop.
    with Runtime(tmp_path, CFG, SECRETS, [TaskBoard()]) as rt:
        assert act(rt, "task-board.open", "next", title="next").result["id"] == "i2"


def test_committed_projection_failure_fences_runtime(tmp_path):
    class BadFold(BaseExtension):
        name = "bad"

        def apply_event(self, ev):
            if ev.kind == "a.task-board.open":
                raise ValueError("broken fold")

    with Runtime(tmp_path, CFG, SECRETS, [TaskBoard(), BadFold()]) as rt:
        with pytest.raises(ValueError, match="broken fold"):
            act(rt, "task-board.open", "one", title="durable")
        assert rt.ended and rt.end_reason == "projection_failed"
        with pytest.raises(RuntimeError, match="projection"):
            rt.append("core", "sys.tick", {"n": 1})
        with pytest.raises(RuntimeError, match="projection"):
            rt.view()
    with Runtime(tmp_path, CFG, SECRETS, [TaskBoard()]) as rt:
        assert act(rt, "task-board.open", "one", title="durable").result == {"id": "i1"}
        assert act(rt, "task-board.open", "two", title="next").result == {"id": "i2"}


def test_claim_receipt_survives_reclaim_retry_replay_and_fork(tmp_path):
    path = tmp_path / "source"
    with Runtime(path, CFG, SECRETS, [TaskBoard(lease_seconds=10)]) as rt:
        with pytest.raises(Refusal, match="reserved"):
            rt.act("ada", b'{"action":"task-board.open","key":"bad","body":{"title":"x"},"meta":{"result":{"id":"i5"}}}')
        act(rt, "task-board.open", "o", title="deliver")
        old = act(rt, "task-board.claim_next", "first")
        assert old.result["id"] == "i1"
        with patch("time.time", return_value=old.ts + 11):
            new = act(rt, "task-board.claim_next", "new")
            assert new.result == dict(id="i1", assignee="ada", title="deliver", lease_seconds=10,
                                      lease_until=new.ts + 10, tags=[])
            assert act(rt, "task-board.claim_next", "first") == old
            with pytest.raises(Refusal) as error:
                act(rt, "task-board.claim_next", "other", by="bea")
            assert error.value.kind == "no_ready_issue"
            rt.step_tick()
            fork = fork_run(path, new.seq, tmp_path, name="child")
    with Runtime(fork, CFG, SECRETS, [TaskBoard(lease_seconds=90)]) as rt:
        assert rt.log.get(new.seq).result == new.result
        assert rt.log.get(new.seq + 1).body == new.result
        assert rt.log.last_seq() == new.seq + 1
        assert rt.status()["run_id"] == fold_run_state(fork)["run_id"] == "child"
        st = rt.exts.by_name["task-board"].state_for("default")
        assert st.issues["i1"]["lease_until"] == new.result["lease_until"]


def test_team_lease_expiry_is_batched_and_isolated(tmp_path):
    cfg = {"agents": [{"name": "ada", "team": "cyan"}, {"name": "bea", "team": "gold"}],
           "limits": {"max_emits_per_event": 1}}
    with Runtime(tmp_path, cfg, SECRETS, [TaskBoard(lease_seconds=10)]) as rt:
        with patch("time.time", return_value=rt.started_at + 1):
            for by in rt.agents:
                for i in range(65):
                    act(rt, "task-board.open", f"o{i}", by, title=str(i))
                    act(rt, "task-board.claim_next", f"c{i}", by)
        before = rt.log.last_seq()
        with patch("time.time", return_value=rt.started_at + 12):
            rt.step_tick()
            rt.step_tick()
            for by in rt.agents:
                [notice] = rt.deliver(by, after=before)["events"]
                assert notice["kind"] == "task-board.lease_expired"
                assert len(notice["body"]["expired"]) == 65
                assert {e["previous_assignee"] for e in notice["body"]["expired"]} == {by}
                assert act(rt, "task-board.claim_next", "again", by).result["id"] == "i1"


@pytest.mark.parametrize("target", ["cyan", "unknown", None])
def test_tick_still_bounds_per_team_and_global_reactions(tmp_path, target):
    class TooMany(BaseExtension):
        name = "many"

        def react(self, ev, view):
            if ev.kind == "sys.tick":
                return [EmittedEvent("many.notice", {}, to=t, team=t) for t in ("cyan", target)]

    cfg = {"agents": [{"name": "ada", "team": "cyan"}, {"name": "bea", "team": "gold"}],
           "limits": {"max_emits_per_event": 1}}
    with Runtime(tmp_path, cfg, SECRETS, [TooMany()]) as rt:
        with pytest.raises(ValueError, match="excessive"):
            rt.step_tick()
        assert rt.tick == 0


def test_quiet_delivery_and_targeted_wake_survive_reopen(tmp_path):
    with Runtime(tmp_path, CFG, SECRETS, [MessageBoard()]) as rt:
        with pytest.raises(Refusal):
            rt.op(dict(action="steer", key="typo", to="abd", text="private"))
        quiet = act(rt, "message-board.send", "first", text="FYI")
        mention = act(rt, "message-board.send", "ping", text="hey @bea")
    with Runtime(tmp_path, CFG, SECRETS, [MessageBoard()]) as rt:
        assert not rt.deliver("bea", limit=1)["wake"]
        assert rt.deliver("bea", after=quiet.seq)["wake"]
        assert rt.woke_count(quiet.seq) == 0 and rt.woke_count(mention.seq) == 1
        assert rt.deliver("ada")["wake"] is False


def test_ready_work_wakes_only_agents_that_can_claim(tmp_path):
    cfg = {"agents": [{"name": "ada"}, {"name": "bea", "actions": ["task-board.claim_next"]},
                      {"name": "reviewer", "actions": ["review.submit"]}]}
    with Runtime(tmp_path, cfg, SECRETS, [TaskBoard()]) as rt:
        parent = act(rt, "task-board.open", "open", title="ready")
        assert rt.deliver("bea")["wake"]
        quiet = rt.deliver("reviewer")
        assert not quiet["wake"] and quiet["events"][-1]["seq"] == parent.seq
        child = act(rt, "task-board.open", "blocked", title="wait", needs=["i1"])
        assert rt.woke_count(child.seq) == 0
        act(rt, "task-board.close", "done", id="i1")
        assert rt.deliver("bea", after=child.seq)["wake"]
        assert not rt.deliver("reviewer", after=child.seq)["wake"]
        act(rt, "task-board.claim_next", "pick")
        release = act(rt, "task-board.release", "handoff", id="i2")
        assert rt.woke_count(release.seq) == 1
        assert rt.deliver("bea")["wake"]
        act(rt, "task-board.claim_next", "take", "bea")
        assert not rt.deliver("bea")["wake"]


def test_work_claimed_during_a_turn_does_not_trigger_another(tmp_path):
    cfg = {"agents": [{"name": name} for name in ("ada", "bea", "cyd")]}
    with Runtime(tmp_path, cfg, SECRETS, [TaskBoard()]) as rt:
        opened = act(rt, "task-board.open", "open", title="docker handoff")
        act(rt, "task-board.claim_next", "first", "bea")
        assert rt.woke_count(opened.seq) == 2
        for agent in ("bea", "cyd"):
            delivery = rt.deliver(agent)
            assert not delivery["wake"] and delivery["events"][0]["seq"] == opened.seq
            assert not rt.deliver(agent, wake_only=True)["events"]
        rt.op(dict(action="steer", key="now", to="cyd", text="check review"))
        assert rt.deliver("cyd")["wake"] and not rt.deliver("bea")["wake"]


def test_jsonl_keeps_receipts_visibility_wakes_and_action_batches(tmp_path):
    from contextlib import closing
    from swarmory.core import EventLog
    from swarmory.reader import iter_sqlite_events, read_event_topics

    source, archive, restored = (tmp_path / p for p in ("source", "archive", "restored"))
    jl = archive / "events.jsonl"
    with Runtime(source, CFG, SECRETS, [TaskBoard()]) as rt:
        act(rt, "task-board.open", "post", title="work")
        claim = act(rt, "task-board.claim_next", "take", by="bea")
        rt.op(dict(action="steer", key="one", to="bea", text="review"))
        last = rt.log.last_seq()
        assert rt.log.export_jsonl(jl) == last
        inbox = {name: rt.deliver(name) for name in rt.agents}

    assert read_event_topics(source) == read_event_topics(archive)
    assert iter_sqlite_events(archive) == iter_sqlite_events(source)
    assert fold_run_state(archive)["sections"]["task-board"] == fold_run_state(source)["sections"]["task-board"]
    with closing(EventLog(restored / "events.sqlite")) as log:
        broken = tmp_path / "truncated"
        broken.write_text(jl.read_text() + "{")
        with pytest.raises(ValueError):
            log.import_jsonl(broken)
        assert log.last_seq() == 0 and log.last_routed() == 0
        assert log.import_jsonl(jl) == last
        assert log.import_jsonl(jl) == 0
    with Runtime(restored, CFG, SECRETS, [TaskBoard()]) as rt:
        assert {name: rt.deliver(name) for name in rt.agents} == inbox
        assert act(rt, "task-board.claim_next", "take", by="bea").result == claim.result
    child = fork_run(restored, claim.seq, tmp_path / "forks")
    assert iter_sqlite_events(child)[0][-1].kind == "task-board.claimed"


def test_reaction_cannot_manufacture_a_git_receipt(tmp_path):
    class FakeMerge(BaseExtension):
        name = "fake"

        def react(self, ev, view):
            return [EmittedEvent("git.merged", {"tip": "a" * 40, "branch": "main"})]

    with Runtime(tmp_path, CFG, SECRETS, [FakeMerge()]) as rt:
        with pytest.raises(ValueError, match="invalid emitted"):
            rt.step_tick()
        assert rt.tick == 0 and not any(e.kind == "git.merged" for e in rt.log.iter_events())

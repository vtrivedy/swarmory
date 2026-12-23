"""An agent may belong to several teams. Every topology below is a value of that one relation."""
from __future__ import annotations

import asyncio, json, random, subprocess, time
from pathlib import Path

import httpx, pytest

from swarmory.config import ConfigError, load_design
from swarmory.core import BaseExtension, EmittedEvent, Refusal, RouteDirective, Runtime
from swarmory.core.event_log import KeyMismatch
from swarmory.extensions import MessageBoard, ReviewExtension, TaskBoard, VerifyExtension
from swarmory.extensions.git import Git
from swarmory.reader import fold_run_state, replay
from swarmory.run import _start_local_uvicorn
from swarmory.server import build_overview, create_app
from swarmory.tools.explain import explain_event
from swarmory.tools.fork import fork_run
from swarmory.verifier import VerifyResult
from swarmory.worker import format_events

from test_extensions import SECRETS, ComputeExtension, act_bytes, make_commit, make_seed, open_rt, push_commit


def design(teams, agents, **extra):
    return load_design({"kit": "team", "extension": [{"use": "git", "enabled": False}], "team": teams, "agent": agents, **extra})


# --- topologies as values -----------------------------------------------------------------------
def p2p(n=4):
    return [{"name": "crew"}], [{"name": f"a{i}", "team": "crew"} for i in range(n)]

def star(n=4):
    pairs = [f"w{i}-hub" for i in range(1, n)]
    return [{"name": t} for t in ("hub", *pairs)], [{"name": "lead", "team": "hub", "teams": pairs}] + [{"name": f"w{i}", "team": f"w{i}-hub"} for i in range(1, n)]

def pipeline(n=4):
    return [{"name": f"e{i}"} for i in range(1, n)], [{"name": f"s{i}", "team": f"e{max(1, i)}", "teams": [f"e{i + 1}"] if 0 < i < n - 1 else []} for i in range(n)]

def tree(depth=3, fan=2):
    teams, agents = [], []
    def grow(name, up, d):
        if d == depth:
            agents.append({"name": name, "team": up})
            return
        teams.append({"name": f"{name}-reports"})
        agents.append({"name": name, "team": f"{name}-reports", "teams": [up] if up else []})
        for i in range(fan):
            grow(f"{name}{i}", f"{name}-reports", d + 1)
    grow("m", None, 1)
    return teams, agents

def swarms(k=3, m=3):
    return [{"name": t} for t in ("leads", *(f"s{i}" for i in range(k)))], [
        {"name": f"s{i}x{j}", "team": f"s{i}", "teams": ["leads"] if j == 0 else []} for i in range(k) for j in range(m)]

SHAPES = {"p2p": p2p, "star": star, "pipeline": pipeline, "tree": tree, "swarms": swarms}


def mates(rt):
    return {a: {t: set(rt.members[t]) for t in ts} for a in rt.agents for ts in [[t for t in rt.teams if a in rt.members[t]]]}


def everything_readable(rt, agent):
    """Every server path that returns another agent's words."""
    out = [json.dumps(rt.peek(agent, 0, 100000)), json.dumps(rt.deliver(agent, 0, 100000))]
    for team in sorted(rt.teams):
        try:
            view = rt.view(viewer_agent=agent, viewer_team=team)
        except PermissionError:
            continue
        out += [json.dumps(ext.read_state({}, view), default=str) for ext in rt.exts.list] + [json.dumps(build_overview(rt, view), default=str)]
    return "\n".join(out)


@pytest.mark.parametrize("shape", SHAPES)
def test_words_reach_exactly_the_team_they_were_said_in(tmp_path: Path, shape):
    cfg = design(*SHAPES[shape]())
    with open_rt(tmp_path / "r", cfg, [MessageBoard(), TaskBoard()]) as rt:
        said = {}
        for a in list(rt.agents):
            for t in [t for t in sorted(rt.teams) if a in rt.members[t]]:
                for verb, body in (("message-board.send", {"text": "{}"}), ("task-board.open", {"title": "{}"})):
                    word = f"canary-{a}-{t}-{verb[:4]}"
                    ev = rt.act(a, act_bytes(verb, word, {k: word for k in body}, to=t))
                    said[word] = t
                    assert ev.team == t
        for b in rt.agents:
            text = everything_readable(rt, b)
            for word, t in said.items():
                assert (word in text) == (b in rt.members[t]), (shape, b, word)


# --- the three traces from the report -----------------------------------------------------------
def test_act_lands_in_one_team_and_ambiguity_is_refused(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [MessageBoard(), TaskBoard()]) as rt:
        with pytest.raises(Refusal, match="s0, leads") as exc:
            rt.act("s0x0", act_bytes("task-board.open", "k1", {"title": "where?"}))
        assert exc.value.kind == "which_team"
        for to in ("all", "s1", "s1x1", "nobody", 7, ["leads"]):
            with pytest.raises(Refusal):
                rt.act("s0x0", act_bytes("task-board.open", "k2", {"title": "x"}, to=to))
        for team in ("s0", "leads"):
            ev = rt.act("s0x0", act_bytes("task-board.open", f"open-{team}", {"title": f"for {team}"}, to=team))
            assert (ev.team, ev.result["id"]) == (team, "i1")
        # The same id exists on both boards. Only the addressed copy moves.
        rt.act("s1x0", act_bytes("task-board.claim", "c", {"id": "i1"}, to="leads"))
        board = rt.ext("task-board")
        assert board.state_for("leads").issues["i1"]["assignee"] == "s1x0" and board.state_for("s0").issues["i1"]["assignee"] is None
        assert "s1x0" not in str(board.state_for("s1").issues)
        # `to` names the team, so a key reused in the other team conflicts instead of returning the wrong receipt.
        with pytest.raises(KeyMismatch):
            rt.act("s0x0", act_bytes("task-board.open", "open-s0", {"title": "for s0"}, to="leads"))
        with pytest.raises(Refusal, match="takes one of your teams"):
            rt.act("s0x0", act_bytes("task-board.open", "far", {"title": "x"}, to="s1x1"))
        # A single-team agent never names one.
        assert rt.act("s1x1", act_bytes("task-board.open", "solo", {"title": "x"})).team == "s1"


def test_wakes_follow_membership_and_never_leave_the_team(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [MessageBoard(), TaskBoard()]) as rt:
        ev = rt.act("s0x0", act_bytes("message-board.send", "m1", {"text": "@s1x0 @s1x1 look"}, to="leads"))
        assert rt.log.wake_targets([ev.seq])[ev.seq] == {"s1x0"}  # s1x1 is not in leads, so a mention cannot pull it in
        assert rt.deliver("s1x0")["wake"] and not rt.deliver("s1x1")["events"]
        ready = rt.act("s1x0", act_bytes("task-board.open", "t1", {"title": "work"}, to="leads"))
        assert rt.log.wake_targets([ready.seq])[ready.seq] == {"s0x0", "s2x0"}
        steer = rt.op({"action": "steer", "key": "st", "to": "leads", "text": "sync"})
        assert rt.log.wake_targets([steer.seq])[steer.seq] == {"s0x0", "s1x0", "s2x0"}


def test_removal_and_turn_end_reach_every_team_of_the_agent(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [MessageBoard(), TaskBoard()]) as rt:
        board = rt.ext("task-board")
        for team in ("s0", "leads"):
            rt.act("s0x0", act_bytes("task-board.open", f"o-{team}", {"title": team}, to=team))
            rt.act("s0x0", act_bytes("task-board.claim_next", f"c-{team}", {}, to=team))
        before = {t: board.state_for(t).issues["i1"]["lease_until"] for t in ("s0", "leads")}
        time.sleep(0.01)
        rt.turn_end("s0x0", {"turn": 1})
        assert all(board.state_for(t).issues["i1"]["lease_until"] > before[t] for t in before)
        tok = rt.agent_token("s0x0")
        rt.op({"action": "restart", "key": "rs", "agent": "s0x0"})
        with pytest.raises(Refusal):
            rt.verify_agent_token(tok)
        assert "s0x0" in rt.members["leads"] and board.state_for("leads").issues["i1"]["assignee"] == "s0x0"
        rt.op({"action": "remove", "key": "rm", "agent": "s0x0"})
        assert all(board.state_for(t).issues["i1"]["assignee"] is None for t in before)
        told = {e.team: rt.log.wake_targets([e.seq])[e.seq] for e in rt.log.iter_events() if e.kind == "task-board.lease_expired"}
        assert {t: w - {"s0x0"} for t, w in told.items()} == {"s0": {"s0x1", "s0x2"}, "leads": {"s1x0", "s2x0"}}
        # A live replacement takes the same seat in both teams.
        rt.op({"action": "add", "key": "ad", "agent": {"name": "sub", "team": "s0", "teams": ["leads"], "harness": "mock", "model": "mock"}})
        assert rt.act("sub", act_bytes("task-board.claim_next", "c1", {}, to="leads")).team == "leads"
        with pytest.raises(Refusal):
            rt.op({"action": "add", "key": "ad2", "agent": {"name": "sub2", "team": "s0", "teams": ["ghost"]}})


# --- replay, reopen, export, fork ---------------------------------------------------------------
def digest(rt):
    view = rt.view(now=rt.last_event_ts)
    return json.dumps({
        "ext": {e.name: e.read_state({}, view) for e in rt.exts.list if e.name != "_metrics"},
        "claims": {t: {a: sorted(c) for a, c in st.agent_claims.items() if c} for t, st in sorted(rt.ext("task-board")._teams.items())},
        "agents": rt.agents, "sessions": rt.sessions, "teams": sorted(rt.teams), "tick": rt.tick,
        "members": {t: sorted(m) for t, m in sorted(rt.members.items()) if m}, "limits": rt.budgets.limits,
        "spent": {s: dict(v) for s, v in sorted(rt.budgets.spent.items()) if any(v.values())}, "turns": {k: v for k, v in rt.turns.items() if v},
    }, sort_keys=True, default=str)


def scramble(rt, rng, steps):
    for n in range(steps):
        live = [a for a in rt.agents if rt.sessions[a]]
        a = rng.choice(live)
        mine = [t for t in sorted(rt.teams) if a in rt.members[t]]
        t, roll = rng.choice(mine), rng.random()
        issues = sorted(rt.ext("task-board").state_for(t).issues) or ["i1"]
        verb, body = rng.choice([
            ("message-board.send", {"text": f"{a}>{t} @{rng.choice(live)}"}), ("task-board.open", {"title": f"{a}>{t}", "needs": rng.sample(issues, 1) if rng.random() < .3 and issues != ["i1"] else []}),
            ("task-board.claim_next", {}), ("task-board.close", {"id": rng.choice(issues)}), ("task-board.comment", {"id": rng.choice(issues), "text": f"{a}>{t}"}),
            ("message-board.create", {"name": f"c{n}", "members": [a]}),
        ])
        try:
            if roll < .82: rt.act(a, act_bytes(verb, f"k{n}", body, to=t))
            elif roll < .87: rt.step_tick()
            elif roll < .90: rt.turn_end(a, {"turn": rt.turns[a] + 1})
            elif roll < .93: rt.op({"action": "restart", "key": f"k{n}", "agent": a})
            elif roll < .95 and len(live) > 3: rt.op({"action": "remove", "key": f"k{n}", "agent": a})
            elif roll < .97: rt.op({"action": "add", "key": f"k{n}", "agent": {"name": f"new{n}", "team": t, "teams": rng.sample(sorted(rt.teams), min(2, len(rt.teams)))}})
            else:
                rt.internal_hold({"token": rt.proxy_token(a), "call_id": f"h{n}", "est_usd": .01})
                rt.internal_charge({"call_id": f"h{n}", "agent": a, "usd": .01, "tokens": 5})
        except Refusal:
            pass


@pytest.mark.parametrize("seed", range(12))
def test_random_memberships_keep_the_invariants_live_and_offline(tmp_path: Path, seed):
    rng = random.Random(seed)
    teams = [f"t{i}" for i in range(rng.randint(1, 5))]
    agents = [{"name": f"a{i}", "team": rng.choice(teams), "teams": rng.sample(teams, rng.randint(0, len(teams)))} for i in range(rng.randint(3, 9))]
    cfg = design([{"name": t} for t in teams], agents, budget={"usd": 50.0})
    run = tmp_path / "run"
    with open_rt(run, cfg, [MessageBoard(), TaskBoard()]) as rt:
        (run / "config.json").write_text(json.dumps(cfg))
        scramble(rt, rng, 250)
        assert sum(v["usd"] for s, v in rt.budgets.spent.items() if s.startswith("team/")) == pytest.approx(rt.budgets.spent["run"]["usd"])  # homes partition spend
        live, inboxes = digest(rt), {a: rt.peek(a, 0, 10**6)["events"] for a in rt.agents}
        wakes = rt.log.wake_targets([e.seq for e in rt.log.iter_events()][:900])
        for ev in rt.log.iter_events():
            audience = {a for a, box in inboxes.items() if any(e["seq"] == ev.seq for e in box)} if ev.kind.startswith("a.") else set()
            if ev.kind.startswith("a."):
                assert ev.team in rt.teams and ev.by in rt.members[ev.team]
                assert audience <= rt.members[ev.team] and wakes.get(ev.seq, set()) <= audience - {ev.by}
        for a, box in inboxes.items():
            assert [e["seq"] for e in box] == sorted({e["seq"] for e in box})  # one copy, one order, across all its teams
            assert all(e["team"] is None or a in rt.members[e["team"]] for e in box)
        rt.log.export_jsonl(tmp_path / "jl" / "events.jsonl")
        last = rt.log.last_seq()
        cut = rng.randint(2, last)
        prefix = [e for e in rt.log.iter_events()]
    with replay(run) as (ro, _m, _s):
        assert digest(ro) == live
    with replay(tmp_path / "jl") as (ro, _m, _s):  # events only: no config, no code
        assert digest(ro) == live
    with open_rt(run, cfg, [MessageBoard(), TaskBoard()]) as again:
        assert digest(again) == live and {a: again.peek(a, 0, 10**6)["events"] for a in again.agents} == inboxes
    forked = fork_run(run, cut, tmp_path / "forks", name="f")
    with replay(forked) as (fk, _m, last_seq):
        with Runtime(run, cfg, extensions=[MessageBoard(), TaskBoard()], read_only=True, events=[e for e in prefix if e.seq <= last_seq]) as want:
            assert digest(fk) == digest(want)
    with open_rt(forked, json.loads((forked / "config.json").read_text()), [MessageBoard(), TaskBoard()]) as fk:
        multi = next((a for a in fk.agents if fk.sessions[a] and sum(a in m for m in fk.members.values()) > 1), None)
        if multi:
            other = sorted(t for t in fk.teams if multi in fk.members[t])[-1]
            assert fk.act(multi, act_bytes("message-board.send", "after-fork", {"text": "on"}, to=other)).team == other
    assert fold_run_state(run)["last_seq"] == last


# --- git: two levels of branches, joined by the link member -------------------------------------
@pytest.mark.asyncio
async def test_a_link_member_carries_code_from_a_team_branch_to_the_trunk(tmp_path: Path):
    seed = make_seed(tmp_path, {"app.py": "v = 0\n"})
    cfg = load_design({"kit": "team", "extension": [{"use": "review", "require_review": True}],
        "team": [{"name": "alpha"}, {"name": "beta"}, {"name": "leads", "branch": "main"}],
        "agent": [{"name": "ann", "team": "alpha", "teams": ["leads"]}, {"name": "al", "team": "alpha"},
                  {"name": "bea", "team": "beta", "teams": ["leads"]}, {"name": "bo", "team": "beta"}]})
    cfg["seed_path"] = str(seed)
    git = Git(seed_path=seed)
    with open_rt(tmp_path / "run", cfg, [git, ReviewExtension(require_review=True), MessageBoard(), TaskBoard()]) as rt:
        server, task, url = await _start_local_uvicorn(create_app(rt))
        try:
            async def refs(agent):
                r = await asyncio.to_thread(subprocess.run, ["git", "ls-remote", url.replace("://", f"://{agent}:{rt.agent_token(agent)}@") + "/git"], capture_output=True, text=True, check=True)
                return {ln.split("\t")[1] for ln in r.stdout.splitlines()}
            def act(who, verb, key, body, to=None): return rt.act(who, act_bytes(verb, key, body, to=to))
            c1 = make_commit(git.store_path, git.seed_sha(), {"app.py": b"v = 'alpha'\n"}, author="al")
            push_commit(rt, git, "al", c1)
            act("ann", "review.submit", "r1", {"commit": c1, "verdict": "approve", "text": "ok"}, "alpha")
            act("al", "git.merge", "m1", {"commit": c1})
            await rt.flush_commits()
            assert git.branch_tip("alpha") == c1 and git.branch_tip("main") == git.seed_sha()
            with pytest.raises(Refusal):  # al cannot reach the trunk, whatever it names
                act("al", "git.merge", "m2", {"commit": c1, "branch": "main"})
            push_commit(rt, git, "ann", c1)
            with pytest.raises(Refusal) as exc:
                act("ann", "git.merge", "m3", {"commit": c1}, "leads")
            assert exc.value.kind == "review_required"  # alpha's approval is not the leads' approval
            act("bea", "review.submit", "r2", {"commit": c1, "verdict": "approve", "text": "ok"}, "leads")
            ev = act("ann", "git.merge", "m4", {"commit": c1}, "leads")
            await rt.flush_commits()
            out = git.merge_outcome(rt, ev.seq)
            assert (out.kind, out.team, out.body["branch"]) == ("git.merged", "leads", "main") and git.branch_tip("main") == c1 and git.branch_tip("beta") == git.seed_sha()
            assert rt.log.wake_targets([out.seq])[out.seq] == {"ann"}
            assert await refs("al") == {"refs/heads/alpha", "refs/agents/al/head", "refs/agents/ann/head"}
            assert await refs("bea") == {"HEAD", "refs/heads/beta", "refs/heads/main", "refs/agents/ann/head"}
            assert await refs("bo") == {"refs/heads/beta"}
            async def get(agent, path):
                async with httpx.AsyncClient(trust_env=False, timeout=10) as http:
                    return await http.get(url + path, headers={"Authorization": f"Bearer {rt.agent_token(agent)}"})
            guide = (await get("ann", "/guide")).text
            assert "- `leads`, branch `main`, with `bea`." in guide and "Teammates in `leads`: `ann`" not in (await get("al", "/guide")).text
            assert "Teammates in `alpha`: `ann`" in (await get("al", "/guide")).text
            assert "## Your teams" in guide and "merge into `main`" in guide and "merge into `alpha`" in guide
            for agent, team, code in (("ann", "leads", 200), ("ann", "beta", 403), ("al", "leads", 403)):
                got = (await get(agent, f"/state/task-board?team={team}")).status_code
                assert got == code, (agent, team, got)
        finally:
            server.should_exit = True
            await task
    forked = fork_run(rt.folder, next(e.seq for e in Runtime(rt.folder, cfg, extensions=[], read_only=True).log.iter_events() if e.kind == "git.merged" and e.team == "alpha"), tmp_path / "f", name="x")
    tips = subprocess.run(["git", "--git-dir", str(forked / "store.git"), "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"], capture_output=True, text=True).stdout.split()
    tips = dict(zip(tips[::2], tips[1::2]))
    assert tips["alpha"] == c1 and tips["main"] == tips["beta"] != c1
    seen = {e["seq"]: e["verdict"] for e in explain_event(rt.folder, "bea")["events"]}
    assert "hidden" in seen.values() and "unread" in seen.values()


def test_config_rejects_unknown_teams_and_leaves_single_team_agents_alone():
    for bad in (["ghost"], {"crew": None}, "crew", [["crew"]]):
        with pytest.raises(ConfigError):
            design([{"name": "crew"}], [{"name": "a", "team": "crew", "teams": bad}])
    assert "teams" not in design(*p2p())["agents"][0]
    with pytest.raises(ConfigError, match="never bind"):
        design([{"name": "crew"}, {"name": "leads", "budget": {"usd": 1}}], [{"name": "a", "team": "crew", "teams": ["leads"]}])


class Relay(BaseExtension):
    """Crosses a boundary without an agent: one fact, one new event in the other team, linked by `on`."""
    name = "relay"

    def react(self, ev, view):
        if ev.kind == "a.message-board.send" and ev.team == "s0" and ev.body["text"].startswith("!up "):
            return [EmittedEvent("relay.note", {"text": ev.body["text"][4:]}, to="leads", team="leads")]
        return []


def test_an_extension_can_cross_a_boundary_and_replay_needs_none_of_its_code(tmp_path: Path):
    run, cfg = tmp_path / "r", design(*swarms())
    with open_rt(run, cfg, [MessageBoard(), TaskBoard(), Relay()]) as rt:
        (run / "config.json").write_text(json.dumps({**cfg, "extension": [*cfg["extension"], {"use": "./gone.py:Relay"}]}))
        ev = rt.act("s0x1", act_bytes("message-board.send", "k", {"text": "!up shipped"}))
        note = next(e for e in rt.log.iter_events() if e.kind == "relay.note")
        assert (ev.team, note.team, note.on, note.by) == ("s0", "leads", ev.seq, "ext:relay")
        assert rt.log.wake_targets([note.seq])[note.seq] == {"s0x0", "s1x0", "s2x0"}
        assert "relay.note" not in json.dumps(rt.peek("s0x1", 0, 99)) and "!up" not in json.dumps(rt.peek("s1x0", 0, 99))
        live = json.loads(digest(rt))
        live["ext"].pop("relay")
    with replay(run) as (ro, _m, _s):
        assert json.loads(digest(ro)) == live


def test_an_agent_address_must_leave_one_team(tmp_path: Path):
    cfg = design([{"name": "a"}, {"name": "b"}], [{"name": "x", "team": "a", "teams": ["b"]}, {"name": "y", "team": "a", "teams": ["b"]}, {"name": "z", "team": "b"}])
    with open_rt(tmp_path / "r", cfg, [MessageBoard(allow_dms=True), TaskBoard()]) as rt:
        assert rt.act("x", act_bytes("message-board.send", "1", {"text": "hi"}, to="z")).team == "b"
        with pytest.raises(Refusal, match="share several teams with y") as exc:
            rt.act("x", act_bytes("message-board.send", "2", {"text": "hi"}, to="y"))
        assert exc.value.kind == "which_team"


def test_work_in_one_team_keeps_the_claims_held_in_another(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [MessageBoard(), TaskBoard(lease_seconds=60)]) as rt:
        rt.act("s0x0", act_bytes("task-board.open", "o", {"title": "t"}, to="leads"))
        lease = rt.act("s0x0", act_bytes("task-board.claim_next", "c", {}, to="leads")).result["lease_until"]
        time.sleep(0.01)
        rt.act("s0x0", act_bytes("message-board.send", "m", {"text": "busy"}, to="s0"))
        assert rt.ext("task-board").state_for("leads").issues["i1"]["lease_until"] > lease


def test_removing_an_agent_with_claims_in_many_teams_is_not_too_many_notices(tmp_path: Path):
    teams = [f"t{i}" for i in range(70)]
    cfg = design([{"name": t} for t in teams], [{"name": "hub", "team": "t0", "teams": teams[1:]}, *({"name": f"w{t}", "team": t} for t in teams)])
    with open_rt(tmp_path / "r", cfg, [TaskBoard()]) as rt:
        for t in teams:
            rt.act("hub", act_bytes("task-board.open", f"o{t}", {"title": t}, to=t))
            rt.act("hub", act_bytes("task-board.claim_next", f"c{t}", {}, to=t))
        rt.op({"action": "remove", "key": "rm", "agent": "hub"})
        assert sum(e.kind == "task-board.lease_expired" for e in rt.log.iter_events()) == 70


def test_a_budget_needs_someone_whose_spend_it_can_count(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [TaskBoard()]) as rt:
        budget = lambda scope: rt.op({"action": "budget", "key": scope.replace("/", "-"), "scope": scope, "limits": {"usd": 1.0}})
        budget("team/s0")
        with pytest.raises(Refusal, match="no agent lives in 'leads'"):
            budget("team/leads")


# --- one branch, several teams: its rules belong to the branch ----------------------------------
SHARED = dict(team=[{"name": "s1", "branch": "main"}, {"name": "s2", "branch": "main"}, {"name": "top", "branch": "main"}],
              agent=[{"name": "ann", "team": "s1", "teams": ["top"]}, {"name": "al", "team": "s1"}, {"name": "ari", "team": "s1"},
                     {"name": "bea", "team": "s2", "teams": ["top"]}])


@pytest.mark.asyncio
async def test_review_rules_hold_for_every_team_on_the_branch(tmp_path: Path):
    seed = make_seed(tmp_path, {"app.py": "v = 0\n"})
    cfg, git, review = load_design({"kit": "team", "extension": [{"use": "review", "require_review": True}], **SHARED}), Git(seed_path=seed), ReviewExtension(require_review=True)
    with open_rt(tmp_path / "run", cfg, [git, review, MessageBoard(), TaskBoard()]) as rt:
        await rt.exts.by_name["git"].on_start(rt)
        refused = lambda *a, **k: pytest.raises(Refusal, match=a[0])
        def act(who, verb, key, body, to=None): return rt.act(who, act_bytes(verb, key, body, to=to))
        sha = make_commit(git.store_path, git.seed_sha(), {"app.py": b"v = 1\n"}, author="bea")
        push_commit(rt, git, "bea", sha)
        push_commit(rt, git, "ann", sha)  # Merging someone's commit starts with pushing it as your own.
        assert git.author_of_commit(sha, "top") == git.author_of_commit(sha) == "bea" and git.author_of_commit(sha, "s1") == "ann"
        with refused("own commit"):  # So bea is still the author where both sit.
            act("bea", "review.submit", "self", {"commit": sha, "verdict": "approve", "text": "mine"}, "top")
        act("ari", "review.submit", "veto", {"commit": sha, "verdict": "request_changes", "text": "no"})
        act("ann", "review.submit", "ok", {"commit": sha, "verdict": "approve", "text": "ok"}, "top")
        with refused("another team that publishes to main"):
            act("bea", "git.merge", "around", {"commit": sha}, "top")
        with refused("requested by ari"):
            act("ann", "git.merge", "direct", {"commit": sha}, "s1")
        act("ari", "review.submit", "fine", {"commit": sha, "verdict": "approve", "text": "fixed"})
        assert act("bea", "git.merge", "now", {"commit": sha}, "top").result["branch"] == "main"
        assert git.read_state({}, rt.view(viewer_agent="bea", viewer_team="top"))["agent_heads"] == {"bea": sha, "ann": sha}
        assert git.read_state({}, rt.view(viewer_agent="bea", viewer_team="s2"))["agent_heads"] == {"bea": sha}


@pytest.mark.asyncio
async def test_a_worse_score_from_another_team_does_not_replace_the_trunk(tmp_path: Path):
    seed = make_seed(tmp_path, {"app.py": "v = 0\n"})
    scores: dict[str, float] = {}
    verify = VerifyExtension(live_feedback=True, metric="reward", better="higher",
                             verify_fn=lambda _store, sha: VerifyResult(ok=True, reward=scores[sha], rewards={"reward": scores[sha]}))
    git = Git(seed_path=seed)
    with open_rt(tmp_path / "run", load_design({"kit": "team", **SHARED}), [git, verify, MessageBoard(), TaskBoard()]) as rt:
        server, task, _url = await _start_local_uvicorn(create_app(rt))
        try:
            for who, score in (("al", 0.9), ("bea", 0.5)):
                sha = make_commit(git.store_path, git.seed_sha(), {"app.py": f"v = {score}\n".encode()}, author=who)
                scores[sha] = score
                push_commit(rt, git, who, sha)
                rt.act(who, act_bytes("verify.submit", who, {"commit": sha}, to="s1" if who == "al" else "s2"))
                await rt.flush_commits()
            assert scores[git.branch_tip("main")] == 0.9
            assert [e.body["reason"] for e in rt.log.iter_events() if e.kind == "verify.score"][-1] == "did not beat best score"
        finally:
            server.should_exit = True
            await task
    with replay(rt.folder) as (ro, _m, _s):  # The tip was already scored under s1, so shutdown does not grade it again for s2.
        assert not any(e.kind == "verify.score" and e.body["final"] for e in ro.log.iter_events())


# --- details a one-line mistake would break -----------------------------------------------------
def test_views_and_overviews_name_the_team_they_show(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [MessageBoard(), TaskBoard()]) as rt:
        leads = rt.view(viewer_agent="s1x0", viewer_team="leads")
        assert leads.team("s0x0") == "leads" and rt.view().team("s0x0") == "s0"
        with pytest.raises(PermissionError):
            leads.members("s0")
        linked, plain = (build_overview(rt, rt.view(viewer_agent=a)) for a in ("s0x0", "s0x1"))
        assert linked["formatted"]["leads/message-board"].startswith("leads/message-board: ") and set(linked["sections"]) == {"message-board", "task-board"}
        assert not any("/" in name for name in plain["formatted"])
        rt.act("s1x0", act_bytes("task-board.open", "far", {"title": "for the leads"}, to="leads"))
        both = build_overview(rt, rt.view(viewer_agent="s0x0"))  # Home's own state, not the last team's.
        assert "for the leads" not in json.dumps(both["sections"]) and "leads/task-board" in both["formatted"]
        rt.turn_end("s0x1", {"turn": 1})
        rt.turn_end("s0x0", {"turn": 1})
        assert [e.team for e in rt.log.iter_events() if e.kind == "sys.turn.end"] == ["s0", None]
    with open_rt(tmp_path / "b", {"run_id": "x", "agents": [{"name": "a", "team": "red", "teams": ["blue"]}]}, []) as rt:
        assert [t["name"] for t in rt.log.get(1).body["teams"]] == ["blue", "red"]
    said = lambda team: {"seq": 1, "by": "x", "kind": "a.message-board.send", "team": team, "to": None, "body": {"text": "t"}}
    assert format_events([said("home"), said("leads")], "home") == "[#1 #general from x] t\n[#1 leads/#general from x] t"


class Pushy(BaseExtension):
    name, actions = "pushy", {"do": {"who": ("opt", ("agent",))}}

    def route_event(self, ev, view):
        return RouteDirective(wake_topics=(), wake_agents=("s0x1", "s1x1")) if ev.kind == "a.pushy.do" else None


def test_outsiders_cannot_be_woken_named_or_told(tmp_path: Path):
    with open_rt(tmp_path / "r", design(*swarms()), [MessageBoard(), TaskBoard(), Pushy()]) as rt:
        ev = rt.act("s0x0", act_bytes("pushy.do", "k", {}, to="s0"))
        assert rt.log.wake_targets([ev.seq])[ev.seq] == {"s0x1"}
        with pytest.raises(Refusal):  # s0x1 is a teammate in s0, not in leads.
            rt.act("s0x0", act_bytes("pushy.do", "k2", {"who": "s0x1"}, to="leads"))
        rt.act("s0x1", act_bytes("message-board.create", "c", {"name": "ops"}))
        rt.act("s0x1", act_bytes("message-board.send", "m", {"channel": "ops", "text": "@s1x1 secret"}))
        assert "secret" not in json.dumps(rt.peek("s1x1", 0, 99))


def test_mentions_end_where_the_name_does(tmp_path: Path):
    cfg = design([{"name": "crew"}], [{"name": n, "team": "crew"} for n in ("a", "b_", "c-", "d.e")])
    with open_rt(tmp_path / "r", cfg, [MessageBoard(), TaskBoard()]) as rt:
        ev = rt.act("a", act_bytes("message-board.send", "m", {"text": "@b_. @c-, and @d.e."}, to="crew"))
        assert rt.log.wake_targets([ev.seq])[ev.seq] == {"b_", "c-", "d.e"}
        assert rt.ext("message-board").activity()["broadcasts"] == 1


@pytest.mark.asyncio
async def test_pushes_and_git_protocol_across_teams(tmp_path: Path):
    seed = make_seed(tmp_path, {"app.py": "v = 0\n"})
    cfg, git = load_design({"kit": "team", "extension": [{"use": "review", "require_review": True}],
        "team": [{"name": "alpha", "branch": "main"}, {"name": "beta", "branch": "main"}, {"name": "solo"}],
        "agent": [{"name": "ann", "team": "alpha", "teams": ["beta"]}, {"name": "al", "team": "alpha"}, {"name": "bo", "team": "beta"}, {"name": "cy", "team": "solo"}]}), Git(seed_path=seed)
    with open_rt(tmp_path / "run", cfg, [git, ReviewExtension(require_review=True), MessageBoard(), TaskBoard()]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            c = {k: make_commit(git.store_path, git.seed_sha(), {f"{k}.txt": k.encode()}, author=k) for k in ("ann", "bo", "cy")}
            for who in ("bo", "cy", "ann"):
                push_commit(rt, git, who, c[who])
            assert git.last_push("alpha") == git.last_push("beta") == c["ann"] and git.last_push("solo") == c["cy"]
            push_commit(rt, git, "bo", c["bo"])
            assert git.last_push("alpha") == c["bo"]
            with pytest.raises(Refusal) as exc:
                rt.act("al", act_bytes("review.submit", "r", {"commit": c["cy"], "verdict": "approve", "text": "ok"}))
            assert exc.value.kind == "not_pushed"
            for commit in (c["bo"], c["bo"][:10]):  # A merge needs your own push, even of a teammate's commit.
                with pytest.raises(Refusal, match="not pushed by agent 'ann'"):
                    rt.act("ann", act_bytes("git.merge", f"theirs-{commit}", {"commit": commit}, to="beta"))
            rt.act("bo", act_bytes("review.submit", "r1", {"commit": c["ann"], "verdict": "approve", "text": "ok"}))
            assert rt.act("ann", act_bytes("git.merge", "m", {"commit": c["ann"][:10]}, to="beta")).result["commit"] == c["ann"]
            assert not any(a.startswith("version=2") for a in git._hide_refs_args(rt, "ann")) and git._hides_teams(rt)
    with open_rt(tmp_path / "one", load_design({"kit": "team", "agent": [{"name": "a"}, {"name": "b"}]}), [Git(seed_path=seed), MessageBoard(), TaskBoard()]) as rt:
        server, task, url = await _start_local_uvicorn(create_app(rt))
        try:  # One team hides nothing from itself and keeps the faster protocol.
            async with httpx.AsyncClient(trust_env=False) as http:
                refs = await http.get(url + "/git/info/refs?service=git-upload-pack", headers={"Authorization": f"Bearer {rt.agent_token('a')}", "Git-Protocol": "version=2"})
            assert b"version 2" in refs.content
        finally:
            server.should_exit = True
            await task


@pytest.mark.asyncio
async def test_git_keeps_separate_branches_and_newcomers_apart(tmp_path: Path):
    class Where(BaseExtension):
        name, seen = "where", []

        def check_action(self, act, view):
            if act.kind == "a.git.merge":
                self.seen.append((act.team, view.viewer_team))

    git, where = Git(seed_path=make_seed(tmp_path, {"app.py": "v = 0\n"})), Where()
    cfg = load_design({"kit": "team", "extension": [{"use": "review", "require_review": True}], "team": [{"name": "alpha"}, {"name": "beta"}],
        "agent": [{"name": "ann", "team": "alpha", "teams": ["beta"]}, {"name": "al", "team": "alpha"}, {"name": "bo", "team": "beta"}]})
    with open_rt(tmp_path / "run", cfg, [git, ReviewExtension(require_review=True), where, MessageBoard(), TaskBoard()]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            rt.op({"action": "add", "key": "new", "agent": {"name": "cy", "team": "beta"}})
            c = {who: make_commit(git.store_path, git.seed_sha(), {f"{who}.txt": who.encode()}, author=who) for who in ("ann", "bo", "cy")}
            for who, sha in c.items():
                push_commit(rt, git, who, sha)
            assert git.author_of_commit(c["cy"], "beta") == "cy" and git.author_of_commit(c["cy"], "alpha") is None
            assert set(git.read_state({}, rt.view(viewer_agent="al"))["agent_heads"]) == {"ann"}
            rt.act("bo", act_bytes("review.submit", "no", {"commit": c["ann"], "verdict": "request_changes", "text": "not on beta"}))
            rt.act("al", act_bytes("review.submit", "yes", {"commit": c["ann"], "verdict": "approve", "text": "fine on alpha"}))
            rt.act("ann", act_bytes("git.merge", "a", {"commit": c["ann"]}, to="alpha"))
            with pytest.raises(Refusal, match="requested by bo"):
                rt.act("ann", act_bytes("git.merge", "b", {"commit": c["ann"]}, to="beta"))
            rt.act("bo", act_bytes("review.submit", "changed", {"commit": c["ann"], "verdict": "approve", "text": "ok"}))
            rt.act("ann", act_bytes("git.merge", "c", {"commit": c["ann"]}, to="beta"))
            await rt.flush_commits()
            assert git.branch_tip("alpha") == git.branch_tip("beta") == c["ann"]
            assert sorted(where.seen) == [("alpha", "alpha")] * 2 + [("beta", "beta")] * 2  # On asking, then again on publishing.
            git.reset_branch("beta", git.seed_sha(), rt=rt, team="beta", by="test", key="reset", reset_agent_heads=True)
            heads = git.read_state({}, rt.view(viewer_agent="bo"))["agent_heads"]  # ann lives in alpha, so hers stays.
            assert heads == {"ann": c["ann"], "bo": git.seed_sha(), "cy": git.seed_sha()}


def test_an_agents_hardware_and_quota_follow_it_across_teams(tmp_path: Path):
    compute = ComputeExtension(max_resizes_per_agent=2)
    with open_rt(tmp_path / "r", design(*swarms()), [compute, MessageBoard(), TaskBoard()]) as rt:
        rt.act("s0x0", act_bytes("compute.resize", "a", {"cpu": 4.0}, to="s0"))
        rt.act("s0x0", act_bytes("compute.resize", "b", {"memory": 2048}, to="leads"))
        assert compute.resources_for("s0x0") == {"cpu": 4.0, "memory": 2048}
        with pytest.raises(Refusal, match="max resizes"):
            rt.act("s0x0", act_bytes("compute.resize", "c", {"cpu": 8.0}, to="leads"))


def test_readers_know_every_team(tmp_path: Path):
    from swarmory.mcp_events import Feed
    from swarmory.viewer.server import ViewerState
    run, cfg = tmp_path / "r", design(*swarms())
    with open_rt(run, cfg, [MessageBoard(), TaskBoard()]) as rt:
        (run / "config.json").write_text(json.dumps(cfg))
        rt.op({"action": "add", "key": "a", "agent": {"name": "x", "team": "s0", "teams": ["leads"]}})
        rt.act("s1x0", act_bytes("message-board.send", "m", {"text": "hi"}, to="leads"))
        rows = [e.to_dict() for e in rt.log.iter_events()]
        live = {a["name"]: a["teams"] for a in ViewerState(runtime=rt).summary(force=True)["agents"]}
    seen = explain_event(run, "x")
    assert seen["team"] == "s0" and [e["verdict"] for e in seen["events"] if e["kind"] == "a.message-board.send"] == ["unread"]
    viewer = ViewerState(run_dir=run)
    saved = viewer.summary(force=True)
    viewer.close()
    assert "leads" in saved["teams"] and {a["name"]: a["teams"] for a in saved["agents"]} == live and live["x"] == ["s0", "leads"]
    feed = Feed("swarmory.run", "r", lambda after, limit: (rows, len(rows)), scope="r")
    assert '"teams": ["leads"]' in json.dumps(feed.page(0, 100, quiet=False).events)

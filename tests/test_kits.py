"""Kits turn a roster into teams and agents. What they promise about who can see whom is checked on the server."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from harbor.agents.base import AgentContext
import pytest

from swarmory.cli import _kit_arg, _kit_label, build_parser, main as cli_main
from swarmory.client import build_op_payload, post_op, resolve_op_target
from swarmory.config import ConfigError, load_design, parse_agents_spec
from swarmory.core import BaseExtension, Refusal, Runtime
from swarmory.core.extensions import verb_allowed
from swarmory.extensions import MessageBoard, TaskBoard
from swarmory.extensions.git import Git
from swarmory.guide import generate_guide
from swarmory.harbor_agent import SwarmoryAgent, build_local_swarm_toml
from swarmory.kits import ANY, KITS, cast
from swarmory.reader import fold_run_state, iter_sqlite_events, replay
from swarmory.run import RunOptions, _canonical_hash_design, _start_local_uvicorn, new_run_id, prepare_run_config, run as run_swarm
from swarmory.server import build_overview, create_app
from swarmory.tools import compare_runs, fork_run

from test_extensions import act_bytes, make_commit, make_seed, open_rt, push_commit
from test_membership import everything_readable

NO_GIT = [{"use": "git", "enabled": False}]


def made(kit, n=6, **extra):
    return load_design({"kit": kit, "agent": [{"harness": "mock", "model": "mock", "count": n}], **extra})


def seats(cfg):
    return {a["name"]: {a["team"], *a.get("teams", ())} for a in cfg["agents"]}


def meets(cfg):
    at = seats(cfg)
    return {frozenset((a, b)) for a in at for b in at if a < b and at[a] & at[b]}


# --- what each kit makes ------------------------------------------------------------------------
def test_one_roster_fits_every_kit():
    assert meets(made("independent")) == set()
    assert len(meets(made("p2p"))) == 15
    star = made("orchestrator")
    assert meets(star) == {frozenset(("lead", f"worker-{i}")) for i in range(1, 6)}
    assert len(meets(made({"use": "orchestrator", "peers": True}))) == 15
    squads = made("swarm-of-swarms")
    crossing = {pair for pair in meets(squads) if len({name[:2] for name in pair}) == 2}
    assert crossing == {frozenset(("s1-peer-1", "s2-peer-1"))}
    nested = made({"use": "swarm-of-swarms", "squads": 2, "inner": "orchestrator"})
    assert meets(nested) == {frozenset(p) for p in (
        ("s1-lead", "s2-lead"), ("s1-lead", "s1-worker-1"), ("s1-lead", "s1-worker-2"), ("s2-lead", "s2-worker-1"), ("s2-lead", "s2-worker-2"))}
    for kit in KITS:
        cfg = made(kit)
        assert len(cfg["agents"]) == 6 and cfg["kit"] == kit
        assert made(kit) == cfg  # Names come from roles, so the same launch has the same config hash.
        assert {t["branch"] for t in cfg["teams"]} == ({"main"} if kit != "independent" else {f"try-{i}" for i in range(1, 7)})
    solo = made("independent", 1)
    assert [t["name"] for t in solo["teams"]] == ["default"] and [e["use"] for e in solo["extension"]] == ["git"]


def test_roles_take_the_agents_you_give_them():
    cfg = load_design({"kit": "orchestrator", "agent": [
        {"model": "small", "count": 2}, {"model": "large", "role": "lead", "private_prompt": "Prefer Rust."}, {"name": "ada", "model": "tiny"}]})
    assert {a["name"]: (a["role"], a["model"]) for a in cfg["agents"]} == {
        "lead": ("lead", "large"), "worker-1": ("worker", "small"), "worker-2": ("worker", "small"), "ada": ("worker", "tiny")}
    lead, *workers = cfg["agents"]
    assert lead["private_prompt"].startswith("You lead") and lead["private_prompt"].endswith("Prefer Rust.")
    assert all(w["idle_start"] for w in workers) and "idle_start" not in lead
    squads = load_design({"kit": {"use": "swarm-of-swarms", "inner": "orchestrator"},
                          "agent": [{"model": "small", "count": 4}, {"model": "large", "role": "lead", "count": 2}]})
    assert {a["name"] for a in squads["agents"] if a["model"] == "large"} == {"s1-lead", "s2-lead"}
    first_leads = load_design(parse_agents_spec("mock:large=1,mock:small=2", kit="orchestrator"))["agents"]
    assert [(a["name"], a["model"]) for a in first_leads] == [("lead", "large"), ("worker-1", "small"), ("worker-2", "small")]


@pytest.mark.parametrize("design, says", [
    ({"kit": "orchestrater"}, "unknown kit 'orchestrater', expected independent, orchestrator"),
    ({"kit": {"use": "orchestrater"}}, "unknown kit"),
    ({"kit": {"use": "team"}}, 'write kit = "team"'),
    ({"kit": {"squads": 2}}, "needs `use`"),
    ({"kit": {"use": "swarm-of-swarms", "squad": 2}}, "unexpected keyword argument 'squad'"),
    ({"kit": {"use": "swarm-of-swarms", "squads": 9}}, "from 2 to your 4"),
    ({"kit": {"use": "swarm-of-swarms", "inner": "independent"}}, "expected p2p or orchestrator"),
    ({"kit": {"use": "orchestrator", "peers": "no"}}, "peers must be true or false"),
    ({"kit": "./ring.py"}, "or ./file.py:function"),
    ({"kit": "orchestrator", "agent": [{}]}, "needs 1 lead and at least 1 worker, got 1"),
    ({"kit": "orchestrator", "agent": [{"role": "lead", "count": 2}, {}]}, "needs 1 lead"),
    ({"kit": "p2p", "agent": [{"role": "Reviews everything"}]}, "Put instructions in private_prompt"),
    ({"kit": "p2p", "agent": [{"team": "x"}]}, "places the agents"),
    ({"kit": "p2p", "agent": [{"count": 0}]}, "expected positive int"),
    ({"kit": "p2p", "team": [{"name": "x"}]}, "Remove [[team]]"),
    ({"kit": "./nowhere.py:kit"}, "not found"),
    ({"kit": "independent", "extension": [{"use": "sync_workdir"}]}, "nothing would be exported"),
])
def test_mistakes_are_named(design, says):
    with pytest.raises(ConfigError) as exc:
        load_design({"agent": [{"count": 4}], **design})
    assert says in str(exc.value)


# --- what the server enforces -------------------------------------------------------------------
@pytest.mark.parametrize("kit", ["p2p", "orchestrator", "swarm-of-swarms", {"use": "swarm-of-swarms", "inner": "orchestrator"}])
def test_words_only_reach_agents_the_kit_seats_together(tmp_path: Path, kit):
    cfg = made(kit, extension=NO_GIT)
    with open_rt(tmp_path / "r", cfg, [MessageBoard(allow_dms=True), TaskBoard()]) as rt:
        said = {}
        for name, teams in seats(cfg).items():
            for team in teams:
                for verb, field in (("message-board.send", "text"), ("task-board.open", "title")):
                    word = f"canary-{name}-{team}-{field}"
                    try:
                        rt.act(name, act_bytes(verb, word, {field: f"{word} @all " + " ".join(f"@{a}" for a in rt.agents)}, to=team))
                        said[word] = team
                    except Refusal as exc:
                        assert exc.kind == "unauthorized_action" and verb == "task-board.open" and "worker" in name
            for other, theirs in seats(cfg).items():
                if not teams & theirs:
                    with pytest.raises(Refusal):
                        rt.act(name, act_bytes("message-board.send", f"dm-{name}-{other}", {"text": "psst"}, to=other))
        for name, teams in seats(cfg).items():
            text = everything_readable(rt, name)
            for word, team in said.items():
                assert (word in text) == (team in teams), (name, word)


def test_workers_cannot_assign_or_merge_and_other_extensions_still_work(tmp_path: Path):
    class Notes(BaseExtension):
        name, actions = "notes", {"add": {"text": ("str", 100)}}

    forbidden = ("git.merge", "task-board.open", "task-board.reopen")
    with open_rt(tmp_path / "r", made("orchestrator", 3), [Git(), MessageBoard(), TaskBoard(), Notes()]) as rt:
        for verb, body in zip(forbidden, ({}, {"title": "mine"}, {"id": "i1"})):
            assert verb in rt.action_schemas("lead") and verb not in rt.action_schemas("worker-1")
            with pytest.raises(Refusal) as exc:
                rt.act("worker-1", act_bytes(verb, verb, body))
            assert exc.value.kind == "unauthorized_action"
        rt.act("worker-1", act_bytes("notes.add", "n", {"text": "a kit does not hide verbs it has never heard of"}))
    assert all("!verify.submit" in a["actions"] for a in made("orchestrator", 3)["agents"][1:])
    assert [verb_allowed(rules, "x.a") for rules in (None, [], ["x.a"], ["x.b"], ["!x.a"], ["!x.b"], ["x.b", "!x.c"], ["x.a", "!x.a"])] == [
        True, False, True, False, False, True, False, False]


def test_a_misspelled_ban_is_an_error_not_a_permission(tmp_path: Path):
    agent = lambda *rules: load_design({"kit": "team", "extension": NO_GIT, "agent": [{"name": "a", "actions": list(rules)}]})
    for n, rule in enumerate(("!task-board.opne", "!open")):
        with pytest.raises(ValueError, match="forbids no known action"):
            Runtime(tmp_path / str(n), agent(rule), {k: "x" for k in ("secret", "op", "view", "proxy")}, [TaskBoard()])
    with open_rt(tmp_path / "ok", agent("!task-board.open", "!not-loaded.verb"), [TaskBoard()]) as rt:
        with pytest.raises(Refusal, match="forbids no known action"):
            rt.op({"action": "add", "key": "k", "agent": {"name": "b", "actions": ["!task-board.cloze"]}})


def test_an_idle_agent_starts_when_something_reaches_it(tmp_path: Path):
    run, cfg = tmp_path / "r", made("orchestrator", 4, extension=NO_GIT, budget={"usd": 10.0, "seconds": 1000})
    sec = {k: k * 8 for k in ("secret", "op", "view", "proxy")}
    boards = lambda: [MessageBoard(), TaskBoard()]
    with Runtime(run, cfg, sec, boards()) as rt:
        assert rt.deliver("lead")["status"] == "ok"
        rt.started_at -= 990
        rt.step_tick()  # Emits sys.winddown, which is no reason to begin.
        assert any(e.kind == "sys.winddown" for e in rt.log.iter_events())
        rt.act("lead", act_bytes("message-board.send", "fyi", {"text": "no mention, no wake"}, to="with-worker-1"))
        assert {rt.deliver(f"worker-{i}")["status"] for i in (1, 2, 3)} == {"wait"}
        rt.act("lead", act_bytes("task-board.open", "t", {"title": "go"}, to="with-worker-1"))
        first = rt.deliver("worker-1")
        assert first["status"] == "ok" and first["wake"] and [e["kind"] for e in first["events"]][-1] == "a.task-board.open"
        assert rt.deliver("worker-2")["status"] == "wait"
        rt.op({"action": "steer", "key": "s", "to": "worker-2", "text": "start"})
        assert rt.deliver("worker-2")["status"] == "ok"
    with Runtime(run, cfg, sec, boards()) as rt:  # The answer comes from the log, so a reopened run agrees.
        assert [rt.deliver(f"worker-{i}")["status"] for i in (1, 2, 3)] == ["ok", "ok", "wait"]


def test_an_operator_restart_starts_an_idle_agent(tmp_path: Path):
    with open_rt(tmp_path / "r", made("orchestrator", 3, extension=NO_GIT), [MessageBoard(), TaskBoard()]) as rt:
        rt.append("core", "sys.worker_exit", {"agent": "worker-1", "session": 1, "attempt": 6, "exit_code": 1, "retry": False})
        ev = rt.act("lead", act_bytes("task-board.open", "t", {"title": "go"}, to="with-worker-1"))
        assert rt.log.wake_targets([ev.seq])[ev.seq] == set()  # It was down, so nothing woke it.
        rt.op({"action": "restart", "key": "r", "agent": "worker-1"})
        assert rt.deliver("worker-1")["status"] == "ok" and rt.deliver("worker-2")["status"] == "wait"


def test_live_agents_join_existing_teams(tmp_path: Path):
    parse = lambda *argv: build_op_payload("add", **{**vars(build_parser().parse_args(["agent", "add", "x", "--run", "r", *argv])), "key": "k"})["agent"]
    assert parse() == {"name": "x", "team": "default"}
    late = parse("--team", "s1", "--teams", "top", "--actions", "!git.merge")
    assert late == {"name": "x", "team": "s1", "teams": ["top"], "actions": ["!git.merge"]}
    with open_rt(tmp_path / "r", made("swarm-of-swarms", 4, extension=NO_GIT), [MessageBoard(), TaskBoard()]) as rt:
        rt.op({"action": "add", "key": "a", "agent": late})
        assert rt.members["top"] == {"s1-peer-1", "s2-peer-1", "x"} and "x" in rt.members["s1"]


@pytest.mark.asyncio
async def test_a_first_turn_includes_the_event_that_woke_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarmory.client import AgentClient
    from swarmory.worker import AgentWorker

    with open_rt(tmp_path / "r", made("orchestrator", 3, extension=NO_GIT), [MessageBoard(), TaskBoard()]) as rt:
        server, task, url = await _start_local_uvicorn(create_app(rt))
        try:
            for i in range(60):
                rt.act("lead", act_bytes("message-board.send", f"n{i}", {"text": f"note {i}"}, to="with-worker-1"))
            rt.act("lead", act_bytes("task-board.open", "t", {"title": "the actual work"}, to="with-worker-1"))
            prompts: list[str] = []
            env = {"SWARMORY_SERVER_URL": url, "SWARMORY_TOKEN": rt.agent_token("worker-1"), "SWARMORY_AGENT": "worker-1", "SWARMORY_TEAM": "with-worker-1",
                   "SWARMORY_HARNESS": "mock", "SWARMORY_HAS_GIT": "0", "SWARMORY_DIR": str(tmp_path / "w"), "HOME": str(tmp_path / "w"), "PATH": "/usr/bin:/bin"}
            (tmp_path / "w").mkdir()
            monkeypatch.setattr(AgentWorker, "run_session", lambda self, turn, prompt: (prompts.append(prompt), rt.end("done"), (0, [], None, ""))[-1])
            await asyncio.to_thread(AgentWorker(env=env, client=AgentClient(url, rt.agent_token("worker-1"), "worker-1", team="with-worker-1")).live)
            assert len(prompts) == 1 and "the actual work" in prompts[0]
        finally:
            server.should_exit = True
            await task


# --- what agents are told -----------------------------------------------------------------------
def guide_of(rt, name):
    view = rt.view(viewer_agent=name)
    seen = [rt.agents[a] for a in sorted({a for scope in view.scopes() for a in scope.agents})]
    return generate_guide(rt.agents[name], extensions=rt.exts.list, design=rt.config, agents=seen, view=view)


def test_each_role_is_told_what_it_can_do_and_who_it_is_with(tmp_path: Path):
    cfg = load_design({"kit": "orchestrator", "agent": [{"model": "large"}, {"model": "small", "count": 2}]})
    with open_rt(tmp_path / "r", cfg, [Git(), MessageBoard(), TaskBoard()]) as rt:
        lead, worker = guide_of(rt, "lead"), guide_of(rt, "worker-1")
        for i in (1, 2):
            assert f"- `with-worker-{i}`" in lead and f"`worker-{i}` (small, worker)" in lead
        assert "You lead." in lead and "Merge to update the team branch" in lead
        assert "`lead` (large, lead)" in worker and "worker-2" not in worker and "Your teams" not in worker
        assert "Merge to update the team branch" not in worker and "`git.merge`" not in worker.split("## Allowed actions")[1]
        rt.act("worker-2", act_bytes("message-board.send", "m", {"text": "hello"}))
        overview = build_overview(rt, rt.view(viewer_agent="lead"))
        assert overview["agents"] == ["lead", "worker-1", "worker-2"] and "with-worker-2/task-board" not in overview["sections"]
        assert overview["formatted"]["with-worker-2/message-board"] == "with-worker-2/message-board: #general(1)"
    alone_at_home = [{"name": "ann", "team": "a", "teams": ["b"]}, {"name": "bo", "team": "b"}]
    with open_rt(tmp_path / "b", load_design({"kit": "team", "extension": NO_GIT, "team": [{"name": "a"}, {"name": "b"}], "agent": alone_at_home}), [MessageBoard(), TaskBoard()]) as rt:
        assert "## Team Workflow" in guide_of(rt, "ann") and "- `a` (home), branch `a`, with nobody else." in guide_of(rt, "ann")
    squads = {a["name"]: a["private_prompt"] for a in made("swarm-of-swarms")["agents"]}
    assert "`s1-peer-1` proposes" in squads["s2-peer-1"] and "You proposes" not in squads["s1-peer-1"]
    assert "mention `s2-peer-1`" in squads["s2-peer-2"] and "in squad `s2`" in squads["s2-peer-3"]


@pytest.mark.asyncio
async def test_git_keeps_unlinked_workers_apart_even_by_sha(tmp_path: Path):
    seed = make_seed(tmp_path, {"app.py": "v = 0\n"})
    cfg, git = made("orchestrator", 3), Git(seed_path=seed)
    with open_rt(tmp_path / "run", cfg, [git, MessageBoard(), TaskBoard()]) as rt:
        server, task, url = await _start_local_uvicorn(create_app(rt))
        try:
            sha = make_commit(git.store_path, git.seed_sha(), {"w1.txt": b"mine\n"}, author="worker-1")
            push_commit(rt, git, "worker-1", sha)
            for version in ("0", "2"):
                for who, allowed in (("lead", True), ("worker-2", False)):
                    for want in ("refs/agents/worker-1/head", sha):
                        repo = tmp_path / f"{who}-{version}-{want[:5]}"
                        subprocess.run(["git", "init", "-q", str(repo)], check=True)
                        got = await asyncio.to_thread(subprocess.run, [
                            "git", "-C", str(repo), "-c", f"protocol.version={version}", "fetch", "-q",
                            url.replace("://", f"://{who}:{rt.agent_token(who)}@") + "/git", want], capture_output=True, text=True)
                        assert (got.returncode == 0) == allowed, (who, version, want, got.stderr)
            assert git.last_push("with-worker-2") == sha  # One trunk, so an unmerged fallback grade sees every team's push.
        finally:
            server.should_exit = True
            await task


def test_waiting_agents_do_not_rescan_the_log(tmp_path: Path):
    with open_rt(tmp_path / "r", made({"use": "orchestrator", "peers": True}, 3, extension=NO_GIT), [MessageBoard(), TaskBoard()]) as rt:
        looked, real = [], rt.log.was_woken
        rt.log.was_woken = lambda agent, topics, after=0: (looked.append(after), real(agent, topics, after))[1]
        for i in range(3):
            assert rt.deliver("worker-2")["status"] == "wait"
            rt.act("lead", act_bytes("message-board.send", f"m{i}", {"text": "@worker-1 go"}))  # Someone else's wake.
        assert looked == [0, 1, 2]
        rt.act("lead", act_bytes("message-board.send", "go", {"text": "@worker-2 go"}))
        assert [rt.deliver("worker-2")["status"] for _ in range(2)] == ["ok", "ok"]
        last, topics = rt.log.last_seq(), rt.inbox_topics("worker-2")
        assert real("worker-2", topics, last - 1) and not real("worker-2", topics, last)


# --- your own kit -------------------------------------------------------------------------------
PIPELINE = (Path(__file__).resolve().parents[1] / "examples" / "kits" / "pipeline.py").read_text()
COUNTED = '''
from swarmory.core import BaseExtension

class Hops(BaseExtension):
    name, replay_fields = "hops", ("limit",)
    def __init__(self, limit=3):
        self.limit, self.seen = limit, 0
    def apply_event(self, ev):
        self.seen += ev.kind == "a.message-board.send"
    def read_state(self, params, view):
        return {"seen": self.seen}

def counted(agents, limit, **options):
    return {**pipeline(agents, **options), "extension": [{"use": Hops, "limit": limit}]}
'''


def test_a_kit_is_one_function_and_the_run_does_not_need_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    source = tmp_path / "mine" / "pipeline.py"
    source.parent.mkdir()
    source.write_text(PIPELINE + COUNTED)
    toml = source.parent / "swarmory.toml"
    toml.write_text('kit = { use = "./pipeline.py:counted", limit = 5, stages = ["plan", "build", "ship"] }\n'
                    '[[extension]]\nuse = "git"\nenabled = false\n[[agent]]\nharness = "mock"\nmodel = "mock"\ncount = 3\n')
    cfg = load_design(toml)
    assert seats(cfg) == {"plan": {"plan-build"}, "build": {"plan-build", "build-ship"}, "ship": {"build-ship"}}
    assert [e for e in cfg["extension"] if e["use"].endswith(":Hops")] == [{"use": f"{source}:Hops", "limit": 5}]

    def go(**options):
        asyncio.run(run_swarm(RunOptions(goal="x", out=str(tmp_path / "runs"), seconds=3, **options)))
        return max((tmp_path / "runs").glob("run-*"), key=lambda p: p.stat().st_mtime)

    mine = go(config=str(toml))
    monkeypatch.chdir(source.parent)
    other = go(config=str(toml), kit={"use": "p2p"})
    source.unlink()
    toml.unlink()
    with replay(mine, trust_extensions=True) as (rt, _m, _seq):
        assert rt.members["plan-build"] == {"plan", "build"} and rt.ext("hops").limit == 5
    forked = fork_run(mine, 1, tmp_path / "forks")
    assert set(fold_run_state(forked)["agents"]) == {"plan", "build", "ship"}
    assert set(fold_run_state(other)["agents"]) == {"peer-1", "peer-2", "peer-3"}
    assert [r["kit"] for r in compare_runs([mine, other])["runs"]] == [{"use": "./pipeline.py:counted", "limit": 5, "stages": ["plan", "build", "ship"]}, {"use": "p2p"}]
    capsys.readouterr()
    cli_main(["compare", str(mine), str(other)])
    assert "kit=./pipeline.py:counted(limit=5, stages=['plan', 'build', 'ship'])" in capsys.readouterr().out
    with pytest.raises(ConfigError, match="at least two stages"):
        load_design({"kit": {"use": f"{Path(__file__).resolve().parents[1] / 'examples/kits/pipeline.py'}:pipeline", "stages": ["all"]}, "agent": [{}]})


def test_two_kits_that_disagree_about_an_extension_cannot_share_a_run():
    from swarmory.kits import nest, p2p
    a = {**p2p([{}]), "extension": [{"use": "message-board", "allow_dms": True}]}
    assert nest({"x": a, "y": p2p([{}])})["extension"] == a["extension"]
    with pytest.raises(ConfigError, match="nested again"):
        nest({"z": nest({"x": a, "y": a})})
    with pytest.raises(ConfigError, match="message-board"):
        nest({"x": a, "y": {**a, "extension": [{"use": "message-board"}]}})


def test_your_tables_win_over_the_kits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    source = """
from swarmory.extensions import MessageBoard
def k(agents):
    return {"kit": "team", "limits": {"max_inflight": 2, "max_act_bytes": 1000},
            "extension": [{"use": "task-board", "lease_seconds": 7}, {"use": MessageBoard, "allow_dms": True}],
            "agent": [{**a, "name": a.get("name") or f"WHERE{i}"} for i, a in enumerate(agents)]}
"""
    for where in ("here", "conf"):
        (tmp_path / where).mkdir()
        (tmp_path / where / "k.py").write_text(source.replace("WHERE", where))
    toml = tmp_path / "conf" / "swarmory.toml"
    toml.write_text('kit = "./k.py:k"\n[limits]\nmax_inflight = 5\n[[extension]]\nuse = "task-board"\nlease_seconds = 60\n[[agent]]\nname = "x"\ncount = 2\n[[agent]]\n')
    monkeypatch.chdir(tmp_path / "here")
    cfg = load_design(toml)
    ext = {e["use"]: e for e in cfg["extension"]}
    assert (cfg["limits"]["max_inflight"], cfg["limits"]["max_act_bytes"]) == (5, 1000)
    assert ext["task-board"]["lease_seconds"] == 60 and ext["message-board"]["allow_dms"]
    assert [a["name"] for a in cfg["agents"]] == ["x-1", "x-2", "conf2"]
    prepared = prepare_run_config(RunOptions(config=str(toml), kit="./k.py:k", out=str(tmp_path / "o")))
    assert prepared.config["agents"][2]["name"] == "here2"  # A kit from the command line is relative to where you are.
    assert "replaces the one in" in capsys.readouterr().err
    hashed = lambda folder: _canonical_hash_design({"extension": [{"use": f"{folder}/x.py:X"}]})
    assert hashed("/a") == hashed("/b") != _canonical_hash_design({"extension": [{"use": "/a/y.py:X"}]})


def test_seats_are_dealt_evenly():
    assert [a["role"] for a in cast([{}] * 3, worker=ANY, chair=1)] == ["worker", "worker", "chair"]
    large, small = {"role": "lead", "model": "large"}, {"model": "small"}
    cfg = load_design({"kit": {"use": "swarm-of-swarms", "inner": "orchestrator"}, "agent": [large, small, large, small]})
    assert {a["name"] for a in cfg["agents"] if a["model"] == "large"} == {"s1-lead", "s2-lead"}
    assert [a["name"] for a in made("swarm-of-swarms", 4)["agents"] if a.get("idle_start")] == ["s1-peer-2", "s2-peer-2"]
    load_design({"kit": "independent", "extension": [{"use": "sync_workdir", "branch": "try-1"}], "agent": [{"count": 2}]})
    with pytest.raises(ConfigError, match="idle_start"):
        load_design({"agent": [{"idle_start": "no"}]})


@pytest.mark.asyncio
async def test_the_harbor_adapter_reports_mistakes_early_and_hands_its_kit_to_the_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    agent = lambda **k: SwarmoryAgent(logs_dir=tmp_path, model_name="anthropic/claude-haiku-4-5", **k)
    agent(kit={"use": "swarm-of-swarms", "inner": {"use": "orchestrator", "peers": True}}, count=6)
    for kit, says in (("nope", "unknown kit"), ("independent", "nothing would be exported"), ("./mine.py:kit", "only packaged kits")):
        with pytest.raises(ValueError, match=says):
            agent(kit=kit)
    roster = tmp_path / "roster.toml"
    roster.write_text('kit = "p2p"\n[[agent]]\nharness = "mock"\ncount = 3\n')

    class Env:
        sent = None

        async def upload_dir(self, src, dst):
            if (launch := Path(src) / "launch.json").exists():
                self.sent = json.loads(launch.read_text())["kit"], (Path(src) / "swarmory.toml").read_text().split("\n")[0]

        async def exec(self, command, **_):
            return SimpleNamespace(return_code=0, stdout="/app", stderr="")

    for options, sent in (({"config_path": str(roster)}, (None, 'kit = "p2p"')), ({"config_path": str(roster), "kit": "orchestrator"}, ("orchestrator", 'kit = "p2p"')),
                          ({"kit": "orchestrator"}, (None, 'kit = "orchestrator"'))):
        env = Env()
        await agent(**options).run("go", env, AgentContext())
        assert env.sent == sent
    with pytest.raises(ValueError, match="needs 1 lead"):
        roster.write_text('kit = "p2p"\n[[agent]]\nharness = "mock"\n')
        agent(config_path=str(roster), kit="orchestrator")


def test_every_launch_path_takes_the_same_kit(tmp_path: Path, capsys):
    parse = lambda *argv: build_parser().parse_args(["run", *argv, "--out", str(tmp_path / "o")])
    args = parse("--agents", "mock:mock=6", "--kit", "swarm-of-swarms", "--set", "squads=3", "--set", "inner=orchestrator")
    args.kit = _kit_arg(args)
    assert args.kit == {"use": "swarm-of-swarms", "squads": 3, "inner": "orchestrator"}
    cfg = prepare_run_config(RunOptions.from_cli(args)).config
    assert len(cfg["agents"]) == 6 and "s3-lead" in seats(cfg)
    assert prepare_run_config(RunOptions.from_cli(parse("--agents", "mock:mock=1"))).config["kit"] == "team"

    toml = tmp_path / "in-container.toml"
    nested = {**args.kit, "inner": {"use": "orchestrator", "peers": False}}
    toml.write_text(build_local_swarm_toml(model="mock", harness="mock", count=6, kit=nested, use_git=True, workdir="/app",
                                           allow_dms=False, midturn_inbox=True, no_web=True))
    assert seats(load_design(toml)) == seats(cfg)

    cli_main(["kits"])
    listed = capsys.readouterr().out
    assert all(name in listed for name in (*KITS, "team")) and "squads=2" in listed
    cli_main(["kits", "orchestrator", "--agents", "mock:mock=3"])
    assert "lead                 with-worker-1 + with-worker-2\n" in capsys.readouterr().out
    cli_main(["kits", "orchestrator", "--agents", "mock:mock=3", "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert [a["name"] for a in shown["agents"]] == ["lead", "worker-1", "worker-2"]
    assert (_kit_label(["team", "x"]), _kit_label(None)) == ("team,x", "-")
    with pytest.raises(SystemExit, match="--set needs --kit"):
        cli_main(["run", "--agents", "mock:mock=1", "--set", "squads=2"])
    with pytest.raises(SystemExit, match="unknown kit"):
        cli_main(["kits", "nope"])


def test_an_orchestrated_run_lands_every_workers_commit(tmp_path: Path):
    """Real processes, the real worker loop and Git over HTTP. Only the model is scripted."""
    script, crew, project = str(Path(__file__).with_name("kit_agent.py")), ["worker-1", "worker-2"], tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n")
    toml = tmp_path / "swarmory.toml"
    row = lambda *argv, **extra: "[[agent]]\nharness = \"mock\"\nmodel = \"mock\"\n" + f"cmd = {json.dumps(['{python}', script, *argv])}\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in extra.items())
    toml.write_text('kit = "orchestrator"\n' + row("lead", *crew, role="lead") + row("worker", "lead", count=2))
    folder = tmp_path / "runs" / (run_id := new_run_id())

    async def until_landed() -> int:
        running = asyncio.create_task(run_swarm(RunOptions(config=str(toml), goal="land it", path=str(project), out=str(tmp_path / "runs"), seconds=60), run_id=run_id))
        while not running.done():
            await asyncio.sleep(0.2)
            if (folder / "events.sqlite").is_file() and any(e.kind == "git.merged" for e in iter_sqlite_events(folder)[0]):
                await asyncio.to_thread(post_op, *resolve_op_target(run=folder), build_op_payload("stop"))
                break
        return await running

    assert asyncio.run(until_landed()) == 0
    files = subprocess.run(["git", "--git-dir", str(folder / "store.git"), "ls-tree", "--name-only", "main"], capture_output=True, text=True).stdout.split()
    assert files == ["app.py", "worker-1.txt", "worker-2.txt"]
    with replay(folder) as (rt, _m, _seq):
        events = rt.log.iter_events()
    opened = {e.to: e.seq for e in events if e.kind == "a.task-board.open"}
    for name in crew:
        assert min(e.seq for e in events if e.by == name or e.body.get("agent") == name) > opened[f"with-{name}"]
    assert [e.body["by"] for e in events if e.kind == "git.merged"] == ["lead"]

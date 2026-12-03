"""Behavior tests for Fork-and-Flush extension, kit auto-branching, verify and LLM selectors, ablations, clocks, and replay."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from swarmory.config import KITS_DIR, load_design, parse_agents_spec
from swarmory.core import Runtime
from swarmory.extensions.channels import ChannelsExtension
from swarmory.extensions.fork_flush import ForkFlushExtension, _model_tier, _parse_verdict_json
from swarmory.extensions.git import GitExtension, build_tree, commit_tree, run_git
from swarmory.extensions.isolate import IsolateExtension
from swarmory.extensions.stall import StallExtension
from swarmory.extensions.ui import UIExtension
from swarmory.extensions.verify import VerifyExtension
from swarmory.reader import fold_run_state
from swarmory.server import ServerRuntime
from swarmory.verifier import VerifyResult

SECRETS = {"secret": "test-secret", "op": "op-tok", "view": "view-tok", "proxy": "px-tok"}


def _make_commit(git_ext: GitExtension, parent: str, filename: str, content: str, author: str) -> str:
    store = git_ext.store_path
    blob = str(run_git(store, "hash-object", "-w", "--stdin", input=content))
    entries = {filename: ("100644", blob, len(content))}
    tree = build_tree(store, entries)
    return commit_tree(store, tree, [parent], f"update {filename}", author=author)


def test_kit_auto_assigns_solo_branches_and_preserves_mini_swarms() -> None:
    # 1. --agents ...=6 --kit fork-and-flush -> 6 isolated solo branches b1..b6
    solo = load_design(parse_agents_spec("codex:gpt-6-luna=6", kit="fork-and-flush", seed=42), kits_dir=KITS_DIR)
    assert solo["isolate"] is True
    assert [t["name"] for t in solo["teams"]] == ["b1", "b2", "b3", "b4", "b5", "b6"]
    assert [a["team"] for a in solo["agents"]] == ["b1", "b2", "b3", "b4", "b5", "b6"]
    assert [a["branch"] for a in solo["agents"]] == ["b1", "b2", "b3", "b4", "b5", "b6"]
    assert any(e["use"] == "fork_flush" for e in solo["extension"])
    assert any(e["use"] == "isolate" for e in solo["extension"])

    # 2. Explicit [[team]] blocks -> 3 mini-swarm branches x 2 agents = 6 agents preserved untouched
    mini = load_design({
        "kit": "fork-and-flush",
        "team": [{"name": "alpha", "branch": "alpha"}, {"name": "beta", "branch": "beta"}, {"name": "gamma", "branch": "gamma"}],
        "agent": [
            {"team": "alpha", "harness": "codex", "model": "gpt-6-luna", "count": 2},
            {"team": "beta", "harness": "codex", "model": "gpt-6-luna", "count": 2},
            {"team": "gamma", "harness": "codex", "model": "gpt-6-luna", "count": 2},
        ],
    }, kits_dir=KITS_DIR)
    assert [t["name"] for t in mini["teams"]] == ["alpha", "beta", "gamma"]
    assert len(mini["agents"]) == 6
    assert [a["team"] for a in mini["agents"]].count("alpha") == 2

    # 3. Single agent -> stays on default/main
    single = load_design(parse_agents_spec("codex:gpt-6-luna=1", kit="fork-and-flush", seed=1), kits_dir=KITS_DIR)
    assert [t["name"] for t in single["teams"]] == ["default"]
    assert single["agents"][0]["branch"] == "main"


def test_horizon_clock_supports_usd_tokens_and_time_only(tmp_path: Path) -> None:
    ff = ForkFlushExtension()
    rt_time = Runtime(
        tmp_path / "r_time",
        {"run_id": "r_time", "seconds": 100, "agents": [{"name": "a1", "team": "default"}]},
        SECRETS,
        extensions=[GitExtension(), ff],
    )
    try:
        rt_time.started_at -= 40.0
        prog, axis, _ = ff._clock(rt_time)
        assert axis == "seconds" and 0.38 <= prog <= 0.50
    finally:
        rt_time.close()

    rt_mixed = Runtime(
        tmp_path / "r_mixed",
        {"run_id": "r_mixed", "seconds": 100, "budget": {"usd": 10.0}, "agents": [{"name": "a1", "team": "default"}]},
        SECRETS,
        extensions=[GitExtension(), ff],
    )
    try:
        rt_mixed.internal_charge({"call_id": "c1", "agent": "a1", "usd": 0.10, "tokens": 500})
        rt_mixed.started_at -= 50.0
        prog, axis, _ = ff._clock(rt_mixed)
        assert axis == "seconds" and prog >= 0.48
    finally:
        rt_mixed.close()

    rt_usd = Runtime(
        tmp_path / "r_usd",
        {"run_id": "r_usd", "seconds": 1000, "budget": {"usd": 1.0}, "agents": [{"name": "a1", "team": "default"}]},
        SECRETS,
        extensions=[GitExtension(), ff],
    )
    try:
        rt_usd.internal_charge({"call_id": "c2", "agent": "a1", "usd": 0.40, "tokens": 1000})
        prog, axis, _ = ff._clock(rt_usd)
        assert axis == "usd" and abs(prog - 0.40) < 1e-4
    finally:
        rt_usd.close()

    rt_tok = Runtime(
        tmp_path / "r_tok",
        {"run_id": "r_tok", "seconds": 10000, "budget": {"tokens": 2000}, "agents": [{"name": "a1", "team": "default"}]},
        SECRETS,
        extensions=[GitExtension(), ff],
    )
    try:
        rt_tok.internal_charge({"call_id": "c3", "agent": "a1", "usd": 0.0, "tokens": 1200})
        prog, axis, _ = ff._clock(rt_tok)
        assert axis == "tokens" and abs(prog - 0.60) < 1e-4
    finally:
        rt_tok.close()


def test_verify_selector_monotonic_trunk_parking_isolation_and_fork_flush(tmp_path: Path) -> None:
    asyncio.run(_run_verify_lifecycle(tmp_path))


async def _run_verify_lifecycle(tmp_path: Path) -> None:
    clock_state = {"prog": 0.0, "axis": "usd"}
    scores_by_content: dict[str, float] = {"v1": 0.50, "v2": 0.80, "v3": 0.40, "v2_trunk": 0.88, "v_weak": 0.70}

    def fake_verify(store: Path, commit_sha: str) -> VerifyResult:
        txt = str(run_git(store, "show", f"{commit_sha}:sol.txt", check=False) or "").strip()
        sc = scores_by_content.get(txt, 0.10)
        return VerifyResult(ok=sc > 0.0, reward=sc, rewards={"reward": sc}, stdout="HIDDEN_VERIFIER_LOG")

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "sol.txt").write_text("base\n", encoding="utf-8")

    git_ext = GitExtension(seed_path=seed_dir)
    verify_ext = VerifyExtension(live_feedback=True, metric="reward", better="higher", verify_fn=fake_verify, task_name="opt")
    stall_ext = StallExtension(activity_timeout_ticks=1, heartbeat_timeout=0)
    ff = ForkFlushExtension(
        triggers=(0.33, 0.67),
        branch_frac=0.06,
        selector="auto",
        check_interval=60.0,
        clock_fn=lambda _rt: (clock_state["prog"], clock_state["axis"], {"axis": clock_state["axis"], "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
    )

    cfg = {
        "run_id": "ff-verify",
        "isolate": True,
        "seconds": 300,
        "teams": [{"name": "b1", "branch": "b1"}, {"name": "b2", "branch": "b2"}, {"name": "b3", "branch": "b3"}],
        "agents": [
            {"name": "a1", "team": "b1", "branch": "b1"},
            {"name": "a2", "team": "b2", "branch": "b2"},
            {"name": "a3", "team": "b3", "branch": "b3"},
        ],
        "extension": [{"use": "verify", "live_feedback": True}, {"use": "fork_flush"}],
    }
    rt = Runtime(tmp_path / "run", cfg, SECRETS, extensions=[ChannelsExtension(), git_ext, IsolateExtension(), verify_ext, stall_ext, ff])
    restarted_ops: list[dict[str, Any]] = []
    srt = ServerRuntime(rt, op_callback=lambda ev: restarted_ops.append(dict(ev.body)) if ev.kind == "op.restart" else None)

    await git_ext.on_start(srt)
    await verify_ext.on_start(srt)
    await ff.on_start(srt)
    try:
        seed = git_ext.seed_sha()
        assert seed is not None

        # Round 0 fan-out: all 3 branches push and submit; b2 wins with 0.80
        for ag, val in (("a1", "v1"), ("a2", "v2"), ("a3", "v3")):
            sha = _make_commit(git_ext, seed, "sol.txt", val, ag)
            git_ext.record_push(rt, ag, sha, f"refs/agents/{ag}/head")
            rt.act(ag, f'{{"action":"verify.submit","key":"s0-{ag}","body":{{"commit":"{sha}"}}}}'.encode())
        await verify_ext.drain()

        clock_state["prog"] = 0.20
        assert await ff.step_once() == "selected"
        win0 = git_ext.branch_tip("main")
        snap_op = ff.read_state({}, rt.view())
        assert snap_op["leader"] == "b2" and snap_op["best_score"] == 0.80 and snap_op["selector"] == "verify"
        assert win0 == git_ext.branch_tip("b2")

        # b1 and b3 are parked -> deliver() returns wait, b2 stays active
        assert rt.deliver("a1", after=0)["status"] == "wait"
        assert rt.deliver("a3", after=0)["status"] == "wait"
        d_b2 = rt.deliver("a2", after=0)
        assert d_b2["status"] == "ok"
        assert not any(e["kind"] == "fork_flush.selected" for e in d_b2["events"])
        assert "HIDDEN_VERIFIER_LOG" not in str(d_b2)
        assert ff.read_state({}, rt.view(viewer_agent="a2"))["branch"] == "b2"
        assert "parked_teams" not in ff.read_state({}, rt.view(viewer_agent="a2"))

        # Parked teams do not trigger stall.notice
        rt.step_tick()
        rt.step_tick()
        stall_evs = [e for e in rt.log.iter_events() if e.kind == "stall.notice"]
        assert all(e.team not in ("b1", "b3") for e in stall_evs)

        # During serial TRUNK, leader b2 deepens solution to 0.88
        trunk_sha = _make_commit(git_ext, win0, "sol.txt", "v2_trunk", "a2")
        git_ext.record_push(rt, "a2", trunk_sha, "refs/agents/a2/head")
        rt.act("a2", f'{{"action":"verify.submit","key":"s-trunk","body":{{"commit":"{trunk_sha}"}}}}'.encode())
        await verify_ext.drain()

        # Trigger 1 fires at 0.33 -> promotes 0.88 trunk, resets all branches + agent heads + isolated views + verify baselines
        clock_state["prog"] = 0.34
        assert await ff.step_once() == "forked"
        assert git_ext.branch_tip("main") == trunk_sha
        for br, ag in (("b1", "a1"), ("b2", "a2"), ("b3", "a3")):
            assert git_ext.branch_tip(br) == trunk_sha
            assert run_git(git_ext.team_view_path(br), "rev-parse", f"refs/heads/{br}") == trunk_sha
            assert run_git(git_ext.team_view_path(br), "rev-parse", f"refs/agents/{ag}/head") == trunk_sha
        assert len(restarted_ops) == 3
        assert all(op["reset_to"] == trunk_sha and op["fresh_session"] is True for op in restarted_ops)
        assert rt.deliver("a1", after=0)["status"] == "ok"

        # Round 1: b1 submits weaker 0.70 -> verify refuses to regress b1 (baseline aligned to 0.88) and incumbent stays 0.88 on main
        weak_sha = _make_commit(git_ext, trunk_sha, "sol.txt", "v_weak", "a1")
        git_ext.record_push(rt, "a1", weak_sha, "refs/agents/a1/head")
        rt.act("a1", f'{{"action":"verify.submit","key":"s1-a1","body":{{"commit":"{weak_sha}"}}}}'.encode())
        await verify_ext.drain()
        assert git_ext.branch_tip("b1") == trunk_sha

        clock_state["prog"] = 0.60
        assert await ff.step_once() == "selected"
        assert git_ext.branch_tip("main") == trunk_sha
        assert ff.read_state({}, rt.view())["best_score"] == 0.88

        # Offline fold reconstructs fork_flush state and promoted trunk tip in git_summary
        (tmp_path / "run" / "config.json").write_text('{"extension":[{"use":"verify","live_feedback":true},{"use":"fork_flush"}]}', encoding="utf-8")
        folded = fold_run_state(tmp_path / "run")
        assert folded["sections"]["fork_flush"]["best_score"] == 0.88
        assert folded["git_summary"]["tips"]["main"] == trunk_sha
        assert len(folded["sections"]["fork_flush"]["rounds"]) == 2
        assert folded["sections"]["fork_flush"]["rounds"][1]["incumbent_protected"] is True
    finally:
        await ff.on_stop(srt, "test")
        await verify_ext.on_stop(srt, "test")
        await git_ext.on_stop(srt, "test")
        rt.close()


def test_verify_selector_grades_ungraded_branch_tips_privately(tmp_path: Path) -> None:
    asyncio.run(_run_verify_ungraded_private(tmp_path))


async def _run_verify_ungraded_private(tmp_path: Path) -> None:
    clock_state = {"prog": 0.0}
    graded_commits: list[str] = []

    def fake_verify(store: Path, commit_sha: str) -> VerifyResult:
        graded_commits.append(commit_sha)
        txt = str(run_git(store, "show", f"{commit_sha}:ans.txt", check=False) or "").strip()
        sc = 1.0 if txt == "correct" else 0.0
        return VerifyResult(ok=(sc >= 1.0), reward=sc, rewards={"reward": sc}, stdout="PRIVATE_VERIFIER_TRACE")

    seed_dir = tmp_path / "seed_priv"
    seed_dir.mkdir()
    (seed_dir / "ans.txt").write_text("init\n", encoding="utf-8")

    git_ext = GitExtension(seed_path=seed_dir)
    # Private default: live_feedback=False so agents never call verify.submit and never see verify.score
    verify_ext = VerifyExtension(live_feedback=False, verify_fn=fake_verify, task_name="priv-bench")
    ff = ForkFlushExtension(
        triggers=(0.50,),
        branch_frac=0.05,
        selector="verify",
        check_interval=60.0,
        clock_fn=lambda _rt: (clock_state["prog"], "seconds", {"axis": "seconds", "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
    )
    cfg = {
        "run_id": "ff-priv",
        "isolate": True,
        "seconds": 200,
        "teams": [{"name": "b1", "branch": "b1"}, {"name": "b2", "branch": "b2"}],
        "agents": [{"name": "a1", "team": "b1", "branch": "b1"}, {"name": "a2", "team": "b2", "branch": "b2"}],
    }
    rt = Runtime(tmp_path / "run_priv", cfg, SECRETS, extensions=[ChannelsExtension(), git_ext, IsolateExtension(), verify_ext, ff])
    srt = ServerRuntime(rt)
    await git_ext.on_start(srt)
    await verify_ext.on_start(srt)
    await ff.on_start(srt)
    try:
        seed = git_ext.seed_sha()
        assert seed is not None
        # Branches push commits without ever calling verify.submit (b2 pushes correct solution)
        c1 = _make_commit(git_ext, seed, "ans.txt", "wrong", "a1")
        c2 = _make_commit(git_ext, seed, "ans.txt", "correct", "a2")
        git_ext.record_push(rt, "a1", c1, "refs/agents/a1/head")
        git_ext.record_push(rt, "a2", c2, "refs/agents/a2/head")

        clock_state["prog"] = 0.20
        assert await ff.step_once() == "selected"
        assert {c1, c2}.issubset(set(graded_commits))
        assert git_ext.branch_tip("main") == c2
        assert ff.read_state({}, rt.view())["leader"] == "b2"
        assert ff.read_state({}, rt.view())["best_score"] == 1.0

        # Private verify.score must have zero event_topics rows and redacted agent snapshot
        score_seqs = [e.seq for e in rt.log.iter_events() if e.kind == "verify.score"]
        assert len(score_seqs) >= 2
        topic_rows = rt.log.conn.execute(
            f"SELECT COUNT(*) FROM event_topics WHERE event_seq IN ({','.join('?' for _ in score_seqs)})",
            score_seqs,
        ).fetchone()[0]
        assert topic_rows == 0
        assert verify_ext.read_state({}, rt.view(viewer_agent="a2")) == {"mode": "private"}
        d_a2 = rt.deliver("a2", after=0, limit=100)
        assert not any(e["kind"] == "verify.score" for e in d_a2["events"])
        assert "PRIVATE_VERIFIER_TRACE" not in str(d_a2)
        # Private mode must not leak verifier score in agent-delivered fork_flush.trunk or fork_flush.round
        trunk_ev = next(e for e in d_a2["events"] if e["kind"] == "fork_flush.trunk")
        assert trunk_ev["body"]["score"] is None

        clock_state["prog"] = 0.52
        assert await ff.step_once() == "forked"
        round_evs = [e for e in rt.log.iter_events() if e.kind == "fork_flush.round"]
        assert round_evs and all(e.body["incumbent_score"] is None and "score=" not in e.body["text"] for e in round_evs)
    finally:
        # Shutdown order: fork_flush.on_stop promotes trunk before verify.on_stop grades ONLY trunk using cached result
        calls_before_stop = len(graded_commits)
        await ff.on_stop(srt, "test")
        await verify_ext.on_stop(srt, "test")
        await git_ext.on_stop(srt, "test")
        final_evs = [e for e in rt.log.iter_events() if e.kind == "verify.score" and e.body.get("final")]
        assert len(final_evs) == 1 and final_evs[0].body["branch"] == "main" and final_evs[0].body["score"] == 1.0
        assert len(graded_commits) == calls_before_stop
        rt.close()


def test_blind_llm_selector_and_mini_swarm_ablations(tmp_path: Path) -> None:
    asyncio.run(_run_llm_and_ablations(tmp_path))


async def _run_llm_and_ablations(tmp_path: Path) -> None:
    clock_state = {"prog": 0.0}
    seen_calls: list[tuple[list[dict[str, Any]], str, str]] = []

    def mock_llm_selector(labeled: list[dict[str, Any]], brief: str, rubric: str) -> dict[str, Any]:
        seen_calls.append((labeled, brief, rubric))
        for tag in ("SUPER_FAST_ALGO", "FAST_ALGO"):
            for item in labeled:
                if tag in item["diff"]:
                    return {"winner": item["label"], "rationale": f"Cleaner implementation ({tag}) matching rubric."}
        return {"winner": labeled[0]["label"], "rationale": "Fallback first."}

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "app.py").write_text("def solve(): return 0\n", encoding="utf-8")

    git_ext = GitExtension(seed_path=seed_dir)
    ui_ext = UIExtension()
    ff = ForkFlushExtension(
        triggers=(0.35,),
        branch_frac=0.05,
        selector="llm",
        rubric="Prefer O(n) memory-safe approaches.",
        flush=False,  # fork-only ablation
        check_interval=60.0,
        clock_fn=lambda _rt: (clock_state["prog"], "seconds", {"axis": "seconds", "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
        llm_select_fn=mock_llm_selector,
    )
    cfg = {
        "run_id": "ff-mini-6",
        "isolate": True,
        "seconds": 200,
        "brief": "Optimize solve() in app.py",
        "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}, {"name": "t3", "branch": "t3"}],
        "agents": [
            {"name": "a1", "team": "t1", "branch": "t1"}, {"name": "a2", "team": "t1", "branch": "t1"},
            {"name": "a3", "team": "t2", "branch": "t2"}, {"name": "a4", "team": "t2", "branch": "t2"},
            {"name": "a5", "team": "t3", "branch": "t3"}, {"name": "a6", "team": "t3", "branch": "t3"},
        ],
    }
    rt = Runtime(tmp_path / "run_mini", cfg, SECRETS, extensions=[ChannelsExtension(), git_ext, ui_ext, IsolateExtension(), ff])
    restarted: list[dict[str, Any]] = []
    srt = ServerRuntime(rt, op_callback=lambda ev: restarted.append(dict(ev.body)) if ev.kind == "op.restart" else None)
    await git_ext.on_start(srt)
    await ff.on_start(srt)
    try:
        seed = git_ext.seed_sha()
        assert seed is not None
        clock_state["prog"] = 0.25
        assert await ff.step_once() is None

        c1 = _make_commit(git_ext, seed, "app.py", "# SLOW_ALGO\ndef solve(): return 1\n", "a1")
        c2 = _make_commit(git_ext, seed, "app.py", "# FAST_ALGO\ndef solve(): return 2\n", "a3")
        c3 = _make_commit(git_ext, seed, "app.py", "# BRUTE_ALGO\ndef solve(): return 3\n", "a5")
        git_ext.record_push(rt, "a1", c1, "refs/agents/a1/head")
        git_ext.record_push(rt, "a3", c2, "refs/agents/a3/head")
        git_ext.record_push(rt, "a5", c3, "refs/agents/a5/head")
        rt.act("a3", b'{"action":"ui.fact","key":"f1","body":{"id":"perf","kind":"metric","label":"Speed","value":"10x faster"}}')

        clock_state["prog"] = 0.25
        assert await ff.step_once() == "selected"
        assert len(seen_calls) == 1
        labeled, brief, rubric = seen_calls[0]
        assert "Optimize solve()" in brief and "O(n)" in rubric
        assert {e["label"] for e in labeled} == {"A", "B", "C"}
        assert any("10x faster" in "\n".join(e["facts"]) for e in labeled)
        snap = ff.read_state({}, rt.view())
        assert snap["leader"] == "t2" and git_ext.branch_tip("main") == c2 and set(snap["parked_teams"]) == {"t1", "t3"}

        # Trigger fork-only (flush=False): rescues late non-leader commit before forking
        c_late = _make_commit(git_ext, seed, "app.py", "# FAST_ALGO SUPER_FAST_ALGO\ndef solve(): return 99\n", "a5")
        git_ext.record_push(rt, "a5", c_late, "refs/agents/a5/head")
        clock_state["prog"] = 0.36
        assert await ff.step_once() == "forked"
        assert len(restarted) == 6
        assert all(op["reset_to"] == c_late and op["fresh_session"] is False for op in restarted)
        assert git_ext.branch_tip("main") == c_late
    finally:
        await ff.on_stop(srt, "test")
        await git_ext.on_stop(srt, "test")
        rt.close()

    # Flush-only ablation (fork=False, flush=True): keeps branches separate and flushes session
    git2 = GitExtension(seed_path=seed_dir)
    ff2 = ForkFlushExtension(
        triggers=(0.30,),
        fork=False,
        flush=True,
        check_interval=60.0,
        clock_fn=lambda _rt: (clock_state["prog"], "seconds", {"axis": "seconds", "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
    )
    rt2 = Runtime(
        tmp_path / "run_flush_only",
        {"run_id": "ff-flush", "seconds": 100, "teams": [{"name": "b1", "branch": "b1"}], "agents": [{"name": "a1", "team": "b1", "branch": "b1"}]},
        SECRETS,
        extensions=[git2, ff2],
    )
    ops2: list[dict[str, Any]] = []
    srt2 = ServerRuntime(rt2, op_callback=lambda ev: ops2.append(dict(ev.body)) if ev.kind == "op.restart" else None)
    await git2.on_start(srt2)
    await ff2.on_start(srt2)
    try:
        clock_state["prog"] = 0.35
        assert await ff2.step_once() == "forked"
        assert len(ops2) == 1
        assert ops2[0]["reset_to"] is None and ops2[0]["fresh_session"] is True
    finally:
        await ff2.on_stop(srt2, "test")
        await git2.on_stop(srt2, "test")
        rt2.close()


def test_verdict_parser_and_model_tier_helpers() -> None:
    assert _parse_verdict_json("A stronger choice is clearly the second one.", {"A", "B"})[0] is None
    assert _parse_verdict_json('Notes {braces} then {"winner": "Candidate B", "rationale": "Faster"}', {"A", "B"}) == ("B", "Faster")
    assert _model_tier("claude-sonnet-4-6") > _model_tier("gpt-5.4-mini")
    assert _model_tier("gpt-5") > _model_tier("gpt-6-luna")


def test_fork_flush_isolate_ordering_no_leak_no_gaps_and_stale_next_trigger(tmp_path: Path) -> None:
    """Regressions for #339/#340: monotonic topics=() across [fork_flush, isolate] order, contiguous team_seq, non-stale next_trigger text, and no op.restart after sys.end."""
    from swarmory.reader import read_event_topics

    async def _run() -> None:
        seed = tmp_path / "seed_iso"
        seed.mkdir()
        (seed / "app.py").write_text("def solve(): return 0\n", encoding="utf-8")
        for order in ("iso_first", "ff_first"):
            git_ext = GitExtension(seed_path=seed)
            iso = IsolateExtension()
            clock_state = {"prog": 0.0}
            ff = ForkFlushExtension(
                triggers=(0.35, 0.70),
                branch_frac=0.05,
                selector="llm",
                llm_select_fn=lambda cands, _b, _r: {"winner": cands[0]["label"], "rationale": "clean"},
                check_interval=60.0,
                clock_fn=lambda _rt: (clock_state["prog"], "seconds", {"axis": "seconds", "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
            )
            exts = [git_ext, iso, ff] if order == "iso_first" else [git_ext, ff, iso]
            run_dir = tmp_path / f"run_{order}"
            rt = Runtime(
                run_dir,
                {
                    "run_id": f"ff-{order}", "seconds": 100, "isolate": True,
                    "teams": [{"name": "b1", "branch": "b1"}, {"name": "b2", "branch": "b2"}],
                    "agents": [{"name": "a1", "team": "b1", "branch": "b1"}, {"name": "a2", "team": "b2", "branch": "b2"}],
                },
                SECRETS,
                extensions=exts,
            )
            ops: list[dict[str, Any]] = []
            srt = ServerRuntime(rt, op_callback=lambda ev: ops.append(dict(ev.body)) if ev.kind == "op.restart" else None)
            await git_ext.on_start(srt)
            await ff.on_start(srt)
            try:
                seed_sha = git_ext.seed_sha()
                assert seed_sha is not None
                c1 = _make_commit(git_ext, seed_sha, "app.py", "def solve(): return 1\n", "a1")
                c2 = _make_commit(git_ext, seed_sha, "app.py", "def solve(): return 2\n", "a2")
                git_ext.record_push(rt, "a1", c1, "refs/agents/a1/head")
                git_ext.record_push(rt, "a2", c2, "refs/agents/a2/head")
                # At prog=0.52 > triggers[0]=0.35, closing fanout must NOT say "until 35% budget"
                clock_state["prog"] = 0.52
                assert await ff.step_once() == "selected"
                topics_map = read_event_topics(run_dir)
                evs = list(rt.log.iter_events())
                for ev in evs:
                    if ev.kind in ("fork_flush.selected", "fork_flush.promoted"):
                        assert topics_map.get(ev.seq, []) == [], f"{order}: {ev.kind} leaked topics {topics_map.get(ev.seq)}"
                # team_seq for team:b1 must be strictly contiguous (no gaps from fork_flush.selected/promoted)
                b1_seqs = sorted(tseq for rows in topics_map.values() for topic, tseq in rows if topic == "team:b1")
                assert b1_seqs == list(range(1, len(b1_seqs) + 1))
                trunk_ev = next(e for e in evs if e.kind == "fork_flush.trunk")
                assert "35% budget" not in trunk_ev.body["text"] and "until the next checkpoint" in trunk_ev.body["text"]

                # Ending the run BEFORE/DURING restart must prevent emitting op.restart or fork_flush.round after sys.end
                rt.end("timeout")
                ops.clear()
                await ff._trigger_fork_and_flush(0.55, "seconds")
                assert ops == []
                assert not any(e.kind == "fork_flush.round" for e in rt.log.iter_events())
            finally:
                await ff.on_stop(srt, "test")
                await git_ext.on_stop(srt, "test")
                rt.close()

    asyncio.run(_run())

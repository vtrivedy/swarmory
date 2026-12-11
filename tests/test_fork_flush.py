"""Behavior tests for out-of-tree `examples/extensions/fork_flush.py` plugin: verify & LLM selectors, ablations, clocks, and replay."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from swarmory.core import Runtime
from swarmory.extensions.channels import ChannelsExtension
from swarmory.extensions.verify import VerifyExtension
from swarmory.gitutil import build_tree, commit_tree, run_git
from swarmory.reader import fold_run_state, read_event_topics
from swarmory.registry import load_extension, load_object
from swarmory.server import ServerRuntime
from swarmory.verifier import VerifyResult
from swarmory.workspace import Workspace

REPO_ROOT = Path(__file__).resolve().parents[1]
FF_PATH = REPO_ROOT / "examples" / "extensions" / "fork_flush.py"
UI_PATH = REPO_ROOT / "examples" / "extensions" / "ui.py"
FF_SPEC = f"{FF_PATH}:ForkFlushExtension"
UI_SPEC = f"{UI_PATH}:UIExtension"

ForkFlushExtension, _ = load_object(FF_SPEC)
_model_tier, _ = load_object(f"{FF_PATH}:_model_tier")
_parse_verdict_json, _ = load_object(f"{FF_PATH}:_parse_verdict_json")
UIExtension, _ = load_object(UI_SPEC)

SECRETS = {"secret": "test-secret", "op": "op-tok", "view": "view-tok", "proxy": "px-tok"}


def _make_commit(git_ext: Workspace, parent: str, filename: str, content: str, author: str) -> str:
    store = git_ext.store_path
    blob = str(run_git(store, "hash-object", "-w", "--stdin", input=content))
    entries = {filename: ("100644", blob, len(content))}
    tree = build_tree(store, entries)
    return commit_tree(store, tree, [parent], f"update {filename}", author=author)


def test_fork_flush_loads_as_external_plugin_and_tracks_horizon_clock(tmp_path: Path) -> None:
    ff_inst, h = load_extension({"use": FF_SPEC, "triggers": [0.4, 0.8]}, base_dir=REPO_ROOT)
    assert ff_inst.name == "fork_flush" and ff_inst.triggers == (0.4, 0.8) and len(h) == 16

    ff = ForkFlushExtension()
    rt_time = Runtime(
        tmp_path / "r_time",
        {"run_id": "r_time", "seconds": 100, "agents": [{"name": "a1", "team": "default"}]},
        SECRETS,
        extensions=[ff],
        workspace=Workspace(),
    )
    try:
        rt_time.started_at -= 40.0
        prog, axis, _ = ff._clock(rt_time)
        assert axis == "seconds" and 0.38 <= prog <= 0.50
    finally:
        rt_time.close()

    rt_usd = Runtime(
        tmp_path / "r_usd",
        {"run_id": "r_usd", "seconds": 1000, "budget": {"usd": 1.0}, "agents": [{"name": "a1", "team": "default"}]},
        SECRETS,
        extensions=[ff],
        workspace=Workspace(),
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
        extensions=[ff],
        workspace=Workspace(),
    )
    try:
        rt_tok.internal_charge({"call_id": "c3", "agent": "a1", "usd": 0.0, "tokens": 1200})
        prog, axis, _ = ff._clock(rt_tok)
        assert axis == "tokens" and abs(prog - 0.60) < 1e-4
    finally:
        rt_tok.close()


def test_verify_selector_monotonic_trunk_parking_and_offline_replay(tmp_path: Path) -> None:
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

    git_ext = Workspace(seed_path=seed_dir)
    verify_ext = VerifyExtension(live_feedback=True, metric="reward", better="higher", verify_fn=fake_verify, task_name="opt")
    ff = ForkFlushExtension(
        triggers=(0.33, 0.67),
        branch_frac=0.06,
        selector="auto",
        check_interval=60.0,
        clock_fn=lambda _rt: (clock_state["prog"], clock_state["axis"], {"axis": clock_state["axis"], "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
    )

    cfg = {
        "run_id": "ff-verify",
        "seconds": 300,
        "workspace": {"mode": "git"},
        "teams": [{"name": "b1", "branch": "b1"}, {"name": "b2", "branch": "b2"}, {"name": "b3", "branch": "b3"}],
        "agents": [
            {"name": "a1", "team": "b1", "branch": "b1"},
            {"name": "a2", "team": "b2", "branch": "b2"},
            {"name": "a3", "team": "b3", "branch": "b3"},
        ],
        "extension": [{"use": "verify", "live_feedback": True}, {"use": FF_SPEC}],
    }
    rt = Runtime(tmp_path / "run", cfg, SECRETS, extensions=[ChannelsExtension(), verify_ext, ff], workspace=git_ext)
    restarted_ops: list[dict[str, Any]] = []
    srt = ServerRuntime(rt, op_callback=lambda ev: restarted_ops.append(dict(ev.body)) if ev.kind == "op.restart" else None)

    await git_ext.on_start(srt)
    await verify_ext.on_start(srt)
    await ff.on_start(srt)
    try:
        seed = git_ext.seed_sha()
        assert seed is not None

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

        assert rt.deliver("a1", after=0)["status"] == "wait"
        assert rt.deliver("a3", after=0)["status"] == "wait"
        d_b2 = rt.deliver("a2", after=0)
        assert d_b2["status"] == "ok"
        assert not any(e["kind"] == "fork_flush.selected" for e in d_b2["events"])
        assert "HIDDEN_VERIFIER_LOG" not in str(d_b2)
        assert ff.read_state({}, rt.view(viewer_agent="a2"))["branch"] == "b2"
        assert "parked_teams" not in ff.read_state({}, rt.view(viewer_agent="a2"))

        # During serial TRUNK, leader b2 deepens solution to 0.88
        trunk_sha = _make_commit(git_ext, win0, "sol.txt", "v2_trunk", "a2")
        git_ext.record_push(rt, "a2", trunk_sha, "refs/agents/a2/head")
        rt.act("a2", f'{{"action":"verify.submit","key":"s-trunk","body":{{"commit":"{trunk_sha}"}}}}'.encode())
        await verify_ext.drain()

        # Trigger 1 fires at 0.33 -> promotes 0.88 trunk, resets all branches & agent heads, emits git.landed
        clock_state["prog"] = 0.34
        assert await ff.step_once() == "forked"
        assert git_ext.branch_tip("main") == trunk_sha
        for br, ag in (("b1", "a1"), ("b2", "a2"), ("b3", "a3")):
            assert git_ext.branch_tip(br) == trunk_sha
            assert run_git(git_ext.store_path, "rev-parse", f"refs/agents/{ag}/head") == trunk_sha
        assert len(restarted_ops) == 3
        assert all(op["reset_to"] == trunk_sha and op["fresh_session"] is True for op in restarted_ops)
        assert rt.deliver("a1", after=0)["status"] == "ok"

        # Round 1: b1 submits weaker 0.70 -> incumbent 0.88 stays protected on main
        weak_sha = _make_commit(git_ext, trunk_sha, "sol.txt", "v_weak", "a1")
        git_ext.record_push(rt, "a1", weak_sha, "refs/agents/a1/head")
        rt.act("a1", f'{{"action":"verify.submit","key":"s1-a1","body":{{"commit":"{weak_sha}"}}}}'.encode())
        await verify_ext.drain()

        clock_state["prog"] = 0.60
        assert await ff.step_once() == "selected"
        assert git_ext.branch_tip("main") == trunk_sha
        assert ff.read_state({}, rt.view())["best_score"] == 0.88

        # Offline fold: untrusted falls back cleanly, trusted reconstructs full ForkFlushExtension state
        (tmp_path / "run" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        untrusted = fold_run_state(tmp_path / "run", trust_extensions=False)
        assert untrusted["git_summary"]["tips"]["main"] == trunk_sha
        assert untrusted["sections"]["fork_flush"]["count"] > 0

        trusted = fold_run_state(tmp_path / "run", trust_extensions=True)
        assert trusted["sections"]["fork_flush"]["best_score"] == 0.88
        assert trusted["git_summary"]["tips"]["main"] == trunk_sha
        assert len(trusted["sections"]["fork_flush"]["rounds"]) == 2
        assert trusted["sections"]["fork_flush"]["rounds"][1]["incumbent_protected"] is True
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

    git_ext = Workspace(seed_path=seed_dir)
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
        "seconds": 200,
        "teams": [{"name": "b1", "branch": "b1"}, {"name": "b2", "branch": "b2"}],
        "agents": [{"name": "a1", "team": "b1", "branch": "b1"}, {"name": "a2", "team": "b2", "branch": "b2"}],
    }
    rt = Runtime(tmp_path / "run_priv", cfg, SECRETS, extensions=[ChannelsExtension(), verify_ext, ff], workspace=git_ext)
    srt = ServerRuntime(rt)
    await git_ext.on_start(srt)
    await verify_ext.on_start(srt)
    await ff.on_start(srt)
    try:
        seed = git_ext.seed_sha()
        assert seed is not None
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
        trunk_ev = next(e for e in d_a2["events"] if e["kind"] == "fork_flush.trunk")
        assert trunk_ev["body"]["score"] is None

        clock_state["prog"] = 0.52
        assert await ff.step_once() == "forked"
        round_evs = [e for e in rt.log.iter_events() if e.kind == "fork_flush.round"]
        assert round_evs and all(e.body["incumbent_score"] is None and "score=" not in e.body["text"] for e in round_evs)
    finally:
        await ff.on_stop(srt, "test")
        await verify_ext.on_stop(srt, "test")
        await git_ext.on_stop(srt, "test")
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

    git_ext = Workspace(seed_path=seed_dir)
    ui_ext = UIExtension()
    ff = ForkFlushExtension(
        triggers=(0.35,),
        branch_frac=0.05,
        selector="llm",
        rubric="Prefer O(n) memory-safe approaches.",
        flush=False,
        check_interval=60.0,
        clock_fn=lambda _rt: (clock_state["prog"], "seconds", {"axis": "seconds", "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
        llm_select_fn=mock_llm_selector,
    )
    cfg = {
        "run_id": "ff-mini-6",
        "seconds": 200,
        "brief": "Optimize solve() in app.py",
        "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}, {"name": "t3", "branch": "t3"}],
        "agents": [
            {"name": "a1", "team": "t1", "branch": "t1"}, {"name": "a2", "team": "t1", "branch": "t1"},
            {"name": "a3", "team": "t2", "branch": "t2"}, {"name": "a4", "team": "t2", "branch": "t2"},
            {"name": "a5", "team": "t3", "branch": "t3"}, {"name": "a6", "team": "t3", "branch": "t3"},
        ],
    }
    rt = Runtime(tmp_path / "run_mini", cfg, SECRETS, extensions=[ChannelsExtension(), ui_ext, ff], workspace=git_ext)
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

    # Flush-only ablation (fork=False, flush=True)
    git2 = Workspace(seed_path=seed_dir)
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
        extensions=[ff2],
        workspace=git2,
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


def test_verdict_parser_model_tier_and_no_leak_after_end(tmp_path: Path) -> None:
    assert _parse_verdict_json("A stronger choice is clearly the second one.", {"A", "B"})[0] is None
    assert _parse_verdict_json('Notes {braces} then {"winner": "Candidate B", "rationale": "Faster"}', {"A", "B"}) == ("B", "Faster")
    assert _model_tier("claude-sonnet-4-6") > _model_tier("gpt-5.4-mini")
    assert _model_tier("gpt-5") > _model_tier("gpt-6-luna")

    async def _run() -> None:
        seed = tmp_path / "seed_nl"
        seed.mkdir()
        (seed / "app.py").write_text("def solve(): return 0\n", encoding="utf-8")
        git_ext = Workspace(seed_path=seed)
        clock_state = {"prog": 0.0}
        ff = ForkFlushExtension(
            triggers=(0.35, 0.70),
            branch_frac=0.05,
            selector="llm",
            llm_select_fn=lambda cands, _b, _r: {"winner": cands[0]["label"], "rationale": "clean"},
            check_interval=60.0,
            clock_fn=lambda _rt: (clock_state["prog"], "seconds", {"axis": "seconds", "used": clock_state["prog"], "total": 1.0, "progress": clock_state["prog"]}),
        )
        run_dir = tmp_path / "run_nl"
        rt = Runtime(
            run_dir,
            {
                "run_id": "ff-nl", "seconds": 100,
                "teams": [{"name": "b1", "branch": "b1"}, {"name": "b2", "branch": "b2"}],
                "agents": [{"name": "a1", "team": "b1", "branch": "b1"}, {"name": "a2", "team": "b2", "branch": "b2"}],
            },
            SECRETS,
            extensions=[ff],
            workspace=git_ext,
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
            clock_state["prog"] = 0.52
            assert await ff.step_once() == "selected"
            topics_map = read_event_topics(run_dir)
            evs = list(rt.log.iter_events())
            for ev in evs:
                if ev.kind in ("fork_flush.selected", "fork_flush.promoted"):
                    assert topics_map.get(ev.seq, []) == []
            trunk_ev = next(e for e in evs if e.kind == "fork_flush.trunk")
            assert "35% budget" not in trunk_ev.body["text"] and "until the next checkpoint" in trunk_ev.body["text"]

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

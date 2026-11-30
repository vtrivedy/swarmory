"""Aggressive v4 extensions & kits test suite.

Proves:
- All 13 built-in O(1) extensions load cleanly with zero dead research plugins.
- kits/chat.toml runs cleanly with NO store.git and NO mission.toml.
- kits/team.toml lands commits onto main via git.land (fast-forward, clean merge, conflict detection,
  path/mode guards, verify_cmd, review gate) with NO judge.
- issues 300s lease expiry (timeout, heartbeat renewal, op.remove release) + atomic claim_next under
  50 concurrent racers + needs DAG + tags + /view/issues snapshot.
- channels threads, @mentions, non-waking #general, woke_count, DMs, and bounded late-join history.
- jobs async execution with swarm & per-seat concurrency caps + cancel.
- stagger (auto-dormant + wave release), stall (heartbeat + progress, zero judge coupling),
  winddown (wall-clock + 90% budget, kit-neutral wording), wake (targeted wakes).
- judge + embargo SUTVA isolation (0 cross-group leaks in validate(), snapshot(), git views,
  contiguous per-group IDs) + lockstep before_tick() + sealed holdout k=3.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import time
from typing import Any

import httpx
import pytest

from swarmory.config import load_design
from swarmory.core import Refusal, Runtime
from swarmory.extensions import (
    BUILTIN_EXTENSIONS,
    EXTENSIONS,
    ChannelsExtension,
    EmbargoExtension,
    GitRepoExtension,
    IssuesExtension,
    JobsExtension,
    JudgeExtension,
    ReviewExtension,
    StaggerExtension,
    StallExtension,
    WakeExtension,
    WinddownExtension,
)
from swarmory.extensions.git_repo import build_tree, commit_tree, ls_tree_entries, run_git
from swarmory.registry import load_extensions
from swarmory.server import create_app

SECRETS = {
    "secret": "test-hmac-secret-v4-extensions",
    "op": "op-secret-token",
    "view": "view-secret-token",
    "gateway": "gw-secret-token",
}


def _act_bytes(action: str, key: str, body: dict[str, Any], *, to: str | None = None, on: int | None = None) -> bytes:
    payload: dict[str, Any] = {"action": action, "key": key, "body": body}
    if to is not None:
        payload["to"] = to
    if on is not None:
        payload["on"] = on
    return json.dumps(payload).encode("utf-8")


def _make_commit_in_bare(
    store_path: Path,
    parent_sha: str,
    updates: dict[str, bytes],
    *,
    mode: str = "100644",
    author: str = "alice",
    message: str = "edit",
) -> str:
    """Create a commit directly in bare store.git on top of parent_sha."""
    entries = {p: (m, s, sz) for m, s, sz, p in ls_tree_entries(store_path, f"{parent_sha}^{{tree}}")}
    for path, content in updates.items():
        blob = run_git(store_path, "hash-object", "-w", "--stdin", input=content, text=False).decode().strip()
        entries[path] = (mode, blob, len(content))
    tree = build_tree(store_path, entries)
    return commit_tree(store_path, tree, [parent_sha], message, author=author)


def _push_commit_as_seat(rt: Runtime, git_ext: GitRepoExtension, seat: str, sha: str) -> None:
    """Update seat's single mutable ref refs/seats/<seat>/head and record immutable git.push in SQLite."""
    ref = f"refs/seats/{seat}/head"
    run_git(git_ext.store_path, "update-ref", ref, sha)
    git_ext.record_push(rt, seat, sha, ref, nbytes=128)


# ---------------------------------------------------------------------------
# 1. Registry & Hygiene Checks
# ---------------------------------------------------------------------------


def test_registry_has_exactly_13_builtin_extensions():
    expected = {
        "channels",
        "issues",
        "git_repo",
        "jobs",
        "review",
        "stall",
        "wake",
        "stagger",
        "winddown",
        "judge",
        "embargo",
        "pages",
        "compute",
    }
    assert set(BUILTIN_EXTENSIONS.keys()) == expected
    assert EXTENSIONS is BUILTIN_EXTENSIONS
    ext_dir = Path(__file__).resolve().parents[1] / "swarmory" / "extensions"
    assert not (ext_dir / "research").exists()
    for py_file in ext_dir.glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "run.facts(" not in src, f"full-log rescan found in {py_file.name}"


# ---------------------------------------------------------------------------
# 2. kits/chat.toml runs cleanly with NO store.git & NO mission.toml
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_kit_runs_without_git_or_mission(tmp_path: Path):
    design = load_design(
        {
            "kit": "chat",
            "group": [{"name": "all", "branch": "main"}],
            "seat": [{"name": "alice"}, {"name": "bob"}, {"name": "charlie"}],
            "budget": {"usd": 10.0, "ticks": 10},
        }
    )
    exts, _hashes = load_extensions(design["extension"])
    ext_names = {e.name for e in exts}
    assert ext_names == {"channels", "issues", "wake", "stagger", "winddown", "stall"}
    assert "git_repo" not in ext_names
    assert "judge" not in ext_names

    rt = Runtime(tmp_path / "chat-run", design, SECRETS, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                alice_hdr = {"Authorization": f"Bearer {rt.seat_token('alice')}"}
                bob_hdr = {"Authorization": f"Bearer {rt.seat_token('bob')}"}

                # No store.git or mission.toml exists
                assert not (rt.folder / "store.git").exists()
                assert not (rt.folder / "mission.toml").exists()

                # Post a non-waking #general message -> woke_count == 0
                r = await client.post(
                    "/act",
                    headers=alice_hdr,
                    content=_act_bytes("channels.send", "k1", {"channel": "general", "text": "FYI status update"}),
                )
                assert r.status_code == 200, r.text
                assert r.json()["woke_count"] == 0

                # Open an issue & claim_next
                r = await client.post(
                    "/act",
                    headers=alice_hdr,
                    content=_act_bytes("issues.open", "k2", {"title": "Draft summary", "tags": ["writing"]}),
                )
                assert r.status_code == 200
                r = await client.post(
                    "/act",
                    headers=bob_hdr,
                    content=_act_bytes("issues.claim_next", "k3", {"tags": ["writing"]}),
                )
                assert r.status_code == 200

                # /view/issues and /view/brief work cleanly
                vi = await client.get("/view/issues", headers=bob_hdr)
                assert vi.status_code == 200
                assert vi.json()["counts"]["claimed"] == 1

                vb = await client.get("/view/brief", headers=alice_hdr)
                assert vb.status_code == 200
                sections = vb.json()["sections"]
                assert "channels" in sections and "issues" in sections
                assert "git_repo" not in sections and "judge" not in sections
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 3. kits/team.toml: git_repo + git.land + conflict + verify_cmd + review gate (NO judge)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_kit_git_land_conflict_verify_and_review_gate(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "README.md").write_text("hello swarmory\n", encoding="utf-8")
    (seed_dir / "shared.txt").write_text("line1\nline2\n", encoding="utf-8")

    design = load_design(
        {
            "kit": "team",
            "group": [{"name": "all", "branch": "main"}],
            "seat": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}],
        }
    )
    design["seed_path"] = str(seed_dir)
    exts, _ = load_extensions(design["extension"])
    assert "judge" not in {e.name for e in exts}
    assert "git_repo" in {e.name for e in exts}

    git_ext = next(e for e in exts if e.name == "git_repo")
    review_ext = next(e for e in exts if e.name == "review")

    rt = Runtime(tmp_path / "team-run", design, SECRETS, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            # Verify bare store.git settings & seed.bundle
            assert (rt.folder / "store.git").is_dir()
            assert not (rt.folder / "views").exists()  # shared bare repo when embargo inactive
            assert run_git(git_ext.store_path, "config", "gc.auto") == "0"
            assert run_git(git_ext.store_path, "config", "gc.pruneExpire") == "never"
            assert run_git(git_ext.store_path, "config", "receive.unpackLimit") == "1"

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                alice_hdr = {"Authorization": f"Bearer {rt.seat_token('alice')}"}
                bob_hdr = {"Authorization": f"Bearer {rt.seat_token('bob')}"}

                # Static seed.bundle served at GET /seed.bundle
                rb = await client.get("/seed.bundle", headers=alice_hdr)
                assert rb.status_code == 200
                assert len(rb.content) > 50

                # Git info/refs served at GET /git/info/refs
                ri = await client.get("/git/info/refs?service=git-upload-pack", headers=alice_hdr)
                assert ri.status_code == 200
                assert b"refs/heads/main" in ri.content

                base_tip = git_ext.branch_tip("main")
                assert base_tip is not None

                # Alice creates & pushes commit A modifying alice.txt
                sha_a = _make_commit_in_bare(
                    git_ext.store_path, base_tip, {"alice.txt": b"from alice\n"}, author="alice", message="add alice"
                )
                _push_commit_as_seat(rt, git_ext, "alice", sha_a)

                # Unpushed commit cannot be landed
                unpushed = _make_commit_in_bare(
                    git_ext.store_path, base_tip, {"x.txt": b"x\n"}, author="bob", message="unpushed"
                )
                r_unp = await client.post(
                    "/act",
                    headers=bob_hdr,
                    content=_act_bytes("git.land", "land-unp", {"commit": unpushed}),
                )
                assert r_unp.status_code == 400
                assert r_unp.json()["error"] == "not_pushed"

                # Alice lands commit A onto main (fast-forward)
                r_land_a = await client.post(
                    "/act",
                    headers=alice_hdr,
                    content=_act_bytes("git.land", "land-a", {"commit": sha_a}),
                )
                assert r_land_a.status_code == 200
                await git_ext.drain()
                tip_after_a = git_ext.branch_tip("main")
                assert tip_after_a == sha_a

                # Bob creates commit B based on OLD base_tip touching bob.txt (clean 3-way bare merge-tree!)
                sha_b = _make_commit_in_bare(
                    git_ext.store_path, base_tip, {"bob.txt": b"from bob\n"}, author="bob", message="add bob"
                )
                _push_commit_as_seat(rt, git_ext, "bob", sha_b)
                r_land_b = await client.post(
                    "/act",
                    headers=bob_hdr,
                    content=_act_bytes("git.land", "land-b", {"commit": sha_b}),
                )
                assert r_land_b.status_code == 200
                await git_ext.drain()
                tip_after_b = git_ext.branch_tip("main")
                assert tip_after_b not in (base_tip, sha_a)
                merged_files = {p for _, _, _, p in ls_tree_entries(git_ext.store_path, f"{tip_after_b}^{{tree}}")}
                assert {"README.md", "shared.txt", "alice.txt", "bob.txt"}.issubset(merged_files)

                # Conflict detection: Alice modifies shared.txt & lands, Bob modifies shared.txt from old tip -> git.conflict
                sha_c1 = _make_commit_in_bare(
                    git_ext.store_path, tip_after_b, {"shared.txt": b"alice-version\nline2\n"}, author="alice"
                )
                _push_commit_as_seat(rt, git_ext, "alice", sha_c1)
                await client.post("/act", headers=alice_hdr, content=_act_bytes("git.land", "land-c1", {"commit": sha_c1}))
                await git_ext.drain()
                assert git_ext.branch_tip("main") == sha_c1

                sha_c2 = _make_commit_in_bare(
                    git_ext.store_path, tip_after_b, {"shared.txt": b"bob-conflicting\nline2\n"}, author="bob"
                )
                _push_commit_as_seat(rt, git_ext, "bob", sha_c2)
                await client.post("/act", headers=bob_hdr, content=_act_bytes("git.land", "land-c2", {"commit": sha_c2}))
                await git_ext.drain()
                assert git_ext.branch_tip("main") == sha_c1  # main untouched on conflict
                conflict_evs = [e for e in rt.log.iter_events() if e.kind == "git.conflict"]
                assert conflict_evs
                assert "shared.txt" in conflict_evs[-1].body["conflicts"]

                # Enable review gate dynamically: require_review = True
                review_ext.require_review = True
                sha_rev = _make_commit_in_bare(
                    git_ext.store_path, sha_c1, {"reviewed.txt": b"needs review\n"}, author="alice"
                )
                _push_commit_as_seat(rt, git_ext, "alice", sha_rev)

                # Landing without review -> 403 review_required
                r_gate = await client.post(
                    "/act", headers=alice_hdr, content=_act_bytes("git.land", "land-rev-1", {"commit": sha_rev})
                )
                assert r_gate.status_code == 403
                assert r_gate.json()["error"] == "review_required"

                # Self-review -> 403 self_review
                r_self = await client.post(
                    "/act",
                    headers=alice_hdr,
                    content=_act_bytes("review.approve", "self-rev", {"commit": sha_rev, "verdict": "approve", "text": "lgtm"}),
                )
                assert r_self.status_code == 403
                assert r_self.json()["error"] == "self_review"

                # Bob requests changes -> blocks landing
                r_rc = await client.post(
                    "/act",
                    headers=bob_hdr,
                    content=_act_bytes("review.approve", "rc-1", {"commit": sha_rev, "verdict": "request_changes", "text": "fix typo"}),
                )
                assert r_rc.status_code == 200
                r_blocked = await client.post(
                    "/act", headers=alice_hdr, content=_act_bytes("git.land", "land-rev-2", {"commit": sha_rev})
                )
                assert r_blocked.status_code == 403
                assert r_blocked.json()["error"] == "changes_requested"

                # Bob approves -> landing succeeds!
                r_ok = await client.post(
                    "/act",
                    headers=bob_hdr,
                    content=_act_bytes("review.approve", "app-1", {"commit": sha_rev, "verdict": "approve", "text": "looks good"}),
                )
                assert r_ok.status_code == 200
                r_go = await client.post(
                    "/act", headers=alice_hdr, content=_act_bytes("git.land", "land-rev-3", {"commit": sha_rev})
                )
                assert r_go.status_code == 200
                await git_ext.drain()
                assert git_ext.branch_tip("main") == sha_rev

                # Optional off-lock verify_cmd gate
                review_ext.require_review = False
                git_ext.verify_cmd = ["python3", "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('ok.flag').exists() else 1)"]
                sha_fail = _make_commit_in_bare(git_ext.store_path, sha_rev, {"no_flag.txt": b"1"}, author="alice")
                _push_commit_as_seat(rt, git_ext, "alice", sha_fail)
                await client.post("/act", headers=alice_hdr, content=_act_bytes("git.land", "land-vfail", {"commit": sha_fail}))
                await git_ext.drain()
                assert git_ext.branch_tip("main") == sha_rev  # verify_cmd failed -> not landed

                sha_pass = _make_commit_in_bare(git_ext.store_path, sha_rev, {"ok.flag": b"1"}, author="alice")
                _push_commit_as_seat(rt, git_ext, "alice", sha_pass)
                await client.post("/act", headers=alice_hdr, content=_act_bytes("git.land", "land-vpass", {"commit": sha_pass}))
                await git_ext.drain()
                assert git_ext.branch_tip("main") == sha_pass
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 4. Issues: 50 concurrent claim_next racers, 300s lease expiry, heartbeat, op.remove, needs DAG
# ---------------------------------------------------------------------------


def test_issues_50_concurrent_claim_next_racers_and_dag_and_leases(tmp_path: Path):
    seats = [{"name": f"worker-{i}", "group": "all"} for i in range(50)]
    issues_ext = IssuesExtension(lease_seconds=300.0)
    rt = Runtime(
        tmp_path / "issues-run",
        {"groups": [{"name": "all", "branch": "main"}], "seats": seats},
        SECRETS,
        extensions=[issues_ext],
    )
    try:
        # Open 10 ready issues (tagged "core") + 2 blocked issues depending on i1 and i2
        for idx in range(10):
            rt.act(
                "worker-0",
                _act_bytes("issues.open", f"open-{idx}", {"title": f"Task {idx}", "tags": ["core"], "priority": idx}),
            )
        rt.act(
            "worker-0",
            _act_bytes("issues.open", "open-dep", {"title": "Final integration", "tags": ["core"], "needs": ["i1", "i2"]}),
        )
        # Blocked issue cannot be claimed yet
        with pytest.raises(Refusal) as exc_blk:
            rt.act("worker-0", _act_bytes("issues.claim", "claim-blk", {"id": "i11"}))
        assert exc_blk.value.kind == "blocked"

        # 50 concurrent threads race on issues.claim_next
        def race(seat_idx: int) -> tuple[str, str | None, str | None]:
            seat = f"worker-{seat_idx}"
            try:
                ev = rt.act(seat, _act_bytes("issues.claim_next", f"race-{seat_idx}", {"tags": ["core"]}))
                return seat, issues_ext.claimed_issue_for_seq(ev.seq, "all"), None
            except Refusal as ref:
                return seat, None, ref.kind

        with ThreadPoolExecutor(max_workers=50) as pool:
            results = list(pool.map(race, range(50)))

        winners = [(s, iid) for s, iid, err in results if iid is not None]
        losers = [(s, err) for s, iid, err in results if iid is None]
        assert len(winners) == 10
        assert len(losers) == 40
        assert all(err == "no_ready_issue" for _, err in losers)
        assert len({iid for _, iid in winners}) == 10  # zero duplicate claims!
        assert {iid for _, iid in winners} == {f"i{n}" for n in range(1, 11)}

        # Closing i1 alone keeps i11 blocked; closing i2 unblocks i11 and emits issues.unblocked
        rt.act("worker-0", _act_bytes("issues.close", "close-i1", {"id": "i1"}))
        with pytest.raises(Refusal) as exc_still:
            rt.act("worker-0", _act_bytes("issues.claim", "claim-blk-2", {"id": "i11"}))
        assert exc_still.value.kind == "blocked"

        rt.act("worker-0", _act_bytes("issues.close", "close-i2", {"id": "i2"}))
        unblocked_evs = [e for e in rt.log.iter_events() if e.kind == "issues.unblocked"]
        assert unblocked_evs and "i11" in unblocked_evs[-1].body["unblocked"]

        # Reopen i2 -> i11 is blocked again; close i2 -> claim i11 succeeds
        rt.act("worker-0", _act_bytes("issues.reopen", "reopen-i2", {"id": "i2"}))
        with pytest.raises(Refusal):
            rt.act("worker-0", _act_bytes("issues.claim", "claim-blk-3", {"id": "i11"}))
        rt.act("worker-0", _act_bytes("issues.close", "close-i2-again", {"id": "i2"}))
        rt.act("worker-1", _act_bytes("issues.claim", "claim-i11", {"id": "i11"}))

        # Lease expiry: worker-1 holds i11 with 300s lease.
        # Logged activity (turn_end / act) deterministically renews lease in on_event() & replay:
        iss11 = issues_ext.state_for("all").issues["i11"]
        orig_until = iss11["lease_until"]
        assert orig_until is not None
        # Backdate lease_until slightly so turn_end visibly extends it past orig_until
        iss11["lease_until"] = time.time() + 10.0
        rt.turn_end("worker-1", {"turn": 1})
        assert iss11["lease_until"] > time.time() + 200.0
        assert not issues_ext.state_for("all").is_lease_expired(iss11, time.time() + 100.0)
        assert issues_ext.state_for("all").is_lease_expired(iss11, iss11["lease_until"] + 1.0)

        # Backdate lease_until to prove live claim takeover + tick expiry emission
        import heapq

        iss11["lease_until"] = time.time() - 5.0
        heapq.heappush(issues_ext.state_for("all").lease_heap, (iss11["lease_until"], "i11", iss11["lease_gen"]))
        rt.step_tick()
        exp_evs = [e for e in rt.log.iter_events() if e.kind == "issues.lease_expired"]
        assert any(e.body["id"] == "i11" and e.body["previous_assignee"] == "worker-1" for e in exp_evs)

        # worker-2 can now claim i11 cleanly
        rt.act("worker-2", _act_bytes("issues.claim", "claim-i11-w2", {"id": "i11"}))
        assert issues_ext.state_for("all").issues["i11"]["assignee"] == "worker-2"

        # op.remove immediately releases all leases held by removed seat
        rt.op({"action": "remove", "key": "rm-w2", "seat": "worker-2"})
        assert issues_ext.state_for("all").issues["i11"]["assignee"] is None
        assert "i11" in issues_ext.state_for("all").ready_set
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 5. Channels: threads, @mentions, non-waking #general, woke_count, DMs, late-join history
# ---------------------------------------------------------------------------


def test_channels_threads_mentions_non_waking_general_and_late_join(tmp_path: Path):
    ch_ext = ChannelsExtension(history_limit=5)
    rt = Runtime(
        tmp_path / "ch-run",
        {
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}],
        },
        SECRETS,
        extensions=[ch_ext],
    )
    try:
        # Plain #general message -> woke_count == 0
        e1 = rt.act("alice", _act_bytes("channels.send", "m1", {"channel": "general", "text": "hello room"}))
        assert rt.woke_count(e1.seq) == 0
        assert ch_ext.woke_count_for(e1.seq, "all") == 0

        # @bob in #general -> woke_count == 1 (only bob)
        e2 = rt.act("alice", _act_bytes("channels.send", "m2", {"channel": "general", "text": "hey @bob check this"}))
        assert rt.woke_count(e2.seq) == 1
        assert ch_ext.woke_count_for(e2.seq, "all") == 1

        # @all in #general -> woke_count == 2 (bob + carol)
        e3 = rt.act("alice", _act_bytes("channels.send", "m3", {"channel": "general", "text": "@all sync now"}))
        assert rt.woke_count(e3.seq) == 2

        # Thread reply in #general wakes prior thread participant (alice) without waking carol!
        e4 = rt.act(
            "alice",
            _act_bytes("channels.send", "m4", {"channel": "general", "text": "starting thread", "thread_id": "t-1"}),
        )
        assert rt.woke_count(e4.seq) == 0
        e5 = rt.act(
            "bob",
            _act_bytes("channels.send", "m5", {"channel": "general", "text": "replying in thread", "thread_id": "t-1"}),
        )
        assert rt.woke_count(e5.seq) == 1  # wakes alice only!

        # Custom channel + bounded late-join history (history_limit=5)
        rt.act("alice", _act_bytes("channels.create", "c1", {"name": "eng", "about": "Engineering"}))
        # carol cannot send before joining
        with pytest.raises(Refusal) as exc_nm:
            rt.act("carol", _act_bytes("channels.send", "bad-send", {"channel": "eng", "text": "nope"}))
        assert exc_nm.value.kind == "not_member"

        # Wrong-channel thread_id refused
        with pytest.raises(Refusal):
            rt.act("alice", _act_bytes("channels.send", "bad-th", {"channel": "eng", "text": "wrong", "thread_id": "t-1"}))

        for i in range(8):
            rt.act("alice", _act_bytes("channels.send", f"eng-{i}", {"channel": "eng", "text": f"msg {i}"}))

        # carol joins late and fetches bounded history via snapshot()
        rt.act("carol", _act_bytes("channels.join", "join-eng", {"channel": "eng"}))
        snap = ch_ext.snapshot({"channel": "eng"}, rt.view(viewer_seat="carol"))
        assert snap["found"] is True
        assert snap["total_messages"] == 8
        assert len(snap["messages"]) == 5  # bounded to history_limit=5
        assert [m["text"] for m in snap["messages"]] == [f"msg {i}" for i in range(3, 8)]

        # DM privacy: alice -> bob is visible to bob, NOT to carol
        e_dm = rt.act("alice", _act_bytes("channels.send", "dm-1", {"channel": "general", "text": "secret dm"}, to="bob"))
        assert rt.woke_count(e_dm.seq) == 1
        bob_evs = rt.deliver("bob", after=0, limit=100)["events"]
        carol_evs = rt.deliver("carol", after=0, limit=100)["events"]
        assert any(ev["body"].get("text") == "secret dm" for ev in bob_evs)
        assert not any(ev["body"].get("text") == "secret dm" for ev in carol_evs)
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 6. Jobs async runner with swarm & per-seat concurrency caps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_jobs_concurrency_caps_and_async_execution(tmp_path: Path):
    started = asyncio.Event()
    release = asyncio.Event()
    loop_ref: dict[str, Any] = {}

    def slow_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
        loop = loop_ref["loop"]
        loop.call_soon_threadsafe(started.set)
        fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
        fut.result(timeout=5.0)
        return {"ok": True, "passed": job["attempts"], "total": job["attempts"]}

    jobs_ext = JobsExtension(max_concurrent_swarm=2, max_concurrent_per_seat=1, runner_fn=slow_runner)
    rt = Runtime(
        tmp_path / "jobs-run",
        {
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}],
        },
        SECRETS,
        extensions=[jobs_ext],
    )
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            loop_ref["loop"] = asyncio.get_running_loop()
            # Alice starts 1 job -> ok
            rt.act("alice", _act_bytes("jobs.run", "j1", {"path": "tasks/t1", "agent": "mock"}))
            await asyncio.wait_for(started.wait(), timeout=2.0)

            # Alice tries a 2nd concurrent job -> refused by per-seat cap (1)
            with pytest.raises(Refusal) as exc_seat:
                rt.act("alice", _act_bytes("jobs.run", "j2", {"path": "tasks/t2", "agent": "mock"}))
            assert exc_seat.value.kind == "too_many_jobs"
            assert exc_seat.value.status == 429

            # Bob starts 1 job -> ok (swarm now at cap 2)
            rt.act("bob", _act_bytes("jobs.run", "j3", {"path": "tasks/t3", "agent": "mock"}))

            # Carol tries 3rd job -> refused by swarm cap (2)
            with pytest.raises(Refusal) as exc_swarm:
                rt.act("carol", _act_bytes("jobs.run", "j4", {"path": "tasks/t4", "agent": "mock"}))
            assert exc_swarm.value.kind == "too_many_jobs"

            # Release jobs and verify jobs.completed emitted
            release.set()
            await jobs_ext.drain()
            done_evs = [e for e in rt.log.iter_events() if e.kind == "jobs.completed"]
            assert len(done_evs) == 2
            assert all(e.body["ok"] is True for e in done_evs)
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 7. Stagger, Stall, Winddown, Wake
# ---------------------------------------------------------------------------


def test_stagger_stall_winddown_and_wake(tmp_path: Path):
    # Stagger auto-dormant when N <= batch_size
    stag_small = StaggerExtension(batch_size=4)
    rt_small = Runtime(
        tmp_path / "stag-small",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "s1"}, {"name": "s2"}]},
        SECRETS,
        extensions=[stag_small],
    )
    try:
        assert stag_small.snapshot({}, rt_small.view())["dormant"] is True
        assert stag_small.wake("s2", 1, rt_small.view(viewer_seat="s2")) == 0
    finally:
        rt_small.close()

    # Stagger holds wave 1 when N > batch_size, then releases immediately on ready_issues >= 1
    issues_ext = IssuesExtension()
    stag = StaggerExtension(batch_size=2, max_wait_seconds=60.0, max_wait_ticks=10)
    stall = StallExtension(activity_timeout_ticks=3, heartbeat_timeout=30.0)
    wind = WinddownExtension(wall_seconds_left=60.0, ticks_left=2, budget_frac=0.9)
    wake = WakeExtension(max_wakes=5)
    rt = Runtime(
        tmp_path / "team-policy",
        {
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": f"s{i}"} for i in range(4)],
            "budget": {"usd": 10.0, "ticks": 5},
        },
        SECRETS,
        extensions=[issues_ext, stag, stall, wind, wake],
    )
    try:
        # s0, s1 in wave 0 -> released; s2, s3 in wave 1 -> held (returns tick + 1)
        assert stag.wake("s0", 1, rt.view(viewer_seat="s0")) == 0
        assert stag.wake("s2", 1, rt.view(viewer_seat="s2")) == 1

        # Opening a ready issue releases wave 1 immediately
        rt.act("s0", _act_bytes("issues.open", "o1", {"title": "Work item"}))
        assert stag.wake("s2", 1, rt.view(viewer_seat="s2")) == 0

        # Winddown 90% budget notice (kit-neutral wording, NO "push and submit")
        rt.internal_charge({"call_id": "c1", "seat": "s0", "usd": 9.2, "tokens": 100})
        rt.step_tick()  # tick 1
        rt.step_tick()  # tick 2
        rt.step_tick()  # tick 3 -> triggers stall (3 ticks without progress) + winddown ticks (5 - 3 = 2 <= 2)
        evs = rt.log.iter_events()
        wind_evs = [e for e in evs if e.kind == "winddown.notice"]
        reasons = {e.body["reason"] for e in wind_evs}
        assert "budget" in reasons
        assert "ticks" in reasons
        for we in wind_evs:
            assert "push and submit" not in we.body["text"].lower()

        stall_evs = [e for e in evs if e.kind == "stall.notice"]
        assert stall_evs
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 8. Judge + Embargo: SUTVA isolation (0 cross-group leaks), lockstep, sealed holdout k=3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eval_kit_judge_embargo_sutva_isolation_and_sealed_holdout(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "sol.py").write_text("VALUE = 1\n", encoding="utf-8")
    (seed_dir / "frozen.txt").write_text("do not touch\n", encoding="utf-8")

    grade_calls: list[tuple[str, str]] = []

    def mock_grader(
        target_cfg: dict[str, Any],
        store_path: Path,
        tree_sha: str,
        tier: str,
        size_bytes: int,
        seed_tree: str,
    ) -> dict[str, Any]:
        grade_calls.append((target_cfg["id"], tier))
        sol_content = run_git(store_path, "show", f"{tree_sha}:sol.py")
        val = int(sol_content.split("=")[1].strip())
        return {"ok": True, "score": float(val)}

    design = load_design(
        {
            "kit": "eval",
            "tick": {"driver": "lockstep", "period": 30},
            "group": [
                {"name": "group_a", "branch": "group_a"},
                {"name": "group_b", "branch": "group_b"},
            ],
            "seat": [
                {"name": "a1", "group": "group_a"},
                {"name": "a2", "group": "group_a"},
                {"name": "b1", "group": "group_b"},
            ],
        }
    )
    design["seed_path"] = str(seed_dir)
    design["mission"] = {
        "frozen": ["frozen.txt"],
        "target": [
            {"id": "t1", "better": "higher", "metric": "fraction", "paths": ["sol.py"], "landing": "replace"}
        ],
    }

    exts, _ = load_extensions(design["extension"])
    # Also add channels & issues to verify SUTVA across ALL stateful extensions under embargo
    exts = [ChannelsExtension(), IssuesExtension(), *exts]
    git_ext = next(e for e in exts if e.name == "git_repo")
    judge_ext = next(e for e in exts if e.name == "judge")
    embargo_ext = next(e for e in exts if e.name == "embargo")
    judge_ext.grader_fn = mock_grader
    judge_ext.holdout_k = 3

    rt = Runtime(tmp_path / "eval-run", design, SECRETS, extensions=exts)
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            # Per-group isolated bare views exist ONLY under embargo
            assert git_ext.embargo_active is True
            assert (rt.folder / "views" / "group_a.git").is_dir()
            assert (rt.folder / "views" / "group_b.git").is_dir()

            # Group A and Group B open issues & send messages -> contiguous per-group IDs (i1 in both!)
            rt.act("a1", _act_bytes("issues.open", "oa1", {"title": "A secret plan"}))
            rt.act("b1", _act_bytes("issues.open", "ob1", {"title": "B secret plan"}))
            rt.act("a1", _act_bytes("channels.send", "ca1", {"channel": "general", "text": "Group A confidential"}))
            rt.act("b1", _act_bytes("channels.send", "cb1", {"channel": "general", "text": "Group B confidential"}))

            # Cross-group addressing blocked with zero existence oracle in Runtime.act() + defense-in-depth in EmbargoExtension.validate()
            with pytest.raises(Refusal) as exc_cross:
                rt.act("a1", _act_bytes("channels.send", "xgrp", {"channel": "general", "text": "leak"}, to="b1"))
            with pytest.raises(Refusal) as exc_nonexist:
                rt.act("a1", _act_bytes("channels.send", "xgrp2", {"channel": "general", "text": "leak"}, to="no_such_seat"))
            assert exc_cross.value.kind == exc_nonexist.value.kind
            from swarmory.core import Act
            ref_emb = embargo_ext.validate(
                Act("a1", "channels.send", "a.channels.send", "k-emb", "b1", None, "group_a", {"channel": "general", "text": "x"}),
                rt.view(viewer_seat="a1"),
            )
            assert ref_emb is not None and ref_emb.kind == "embargoed"

            # SUTVA snapshot() & ext_state(): a1 NEVER sees group_b data, and cross-group param raises PermissionError
            view_a = rt.view(viewer_seat="a1")
            view_b = rt.view(viewer_seat="b1")
            assert view_a.viewer_group == "group_a"
            assert view_b.viewer_group == "group_b"

            for ext in exts:
                snap_a = ext.snapshot({}, view_a)
                assert "Group B confidential" not in json.dumps(snap_a)
                assert "B secret plan" not in json.dumps(snap_a)
                with pytest.raises(PermissionError):
                    ext.snapshot({"group": "group_b"}, view_a)

            with pytest.raises(PermissionError):
                view_a.ext_state("issues", group="group_b")
            with pytest.raises(PermissionError):
                view_a.ext_state("judge", group="group_b")

            # Contiguous per-group visible_seq in deliver() (1, 2, ...) with zero cross-group events
            deliv_a = rt.deliver("a2", after=0, limit=100)
            deliv_b = rt.deliver("b1", after=0, limit=100)
            assert all(e["group"] == "group_a" for e in deliv_a["events"])
            assert all(e["group"] == "group_b" for e in deliv_b["events"])
            assert "Group B confidential" not in json.dumps(deliv_a)
            assert "Group A confidential" not in json.dumps(deliv_b)

            # Group A submits commit with VALUE = 42, Group B submits commit with VALUE = 99
            tip_a = git_ext.branch_tip("group_a")
            tip_b = git_ext.branch_tip("group_b")
            assert tip_a and tip_b

            sha_a = _make_commit_in_bare(git_ext.store_path, tip_a, {"sol.py": b"VALUE = 42\n"}, author="a1")
            _push_commit_as_seat(rt, git_ext, "a1", sha_a)

            sha_b = _make_commit_in_bare(git_ext.store_path, tip_b, {"sol.py": b"VALUE = 99\n"}, author="b1")
            _push_commit_as_seat(rt, git_ext, "b1", sha_b)

            rt.act("a1", _act_bytes("judge.submit", "sub-a1", {"target": "t1", "commit": sha_a}))
            rt.act("b1", _act_bytes("judge.submit", "sub-b1", {"target": "t1", "commit": sha_b}))

            # Drain judge worker (lockstep buffers verdicts until before_tick flushes them!)
            await judge_ext.drain()
            assert judge_ext.before_tick(rt) is True

            # Both groups landed their own commits onto their own isolated branches and emitted standard judge.score
            assert git_ext.branch_tip("group_a") == sha_a
            assert git_ext.branch_tip("group_b") == sha_b

            # Verify isolated bare git views do NOT contain cross-group objects!
            assert run_git(git_ext.group_view_path("group_a"), "cat-file", "-e", sha_b, check=False) is None
            assert run_git(git_ext.group_view_path("group_b"), "cat-file", "-e", sha_a, check=False) is None

            score_evs = [e for e in rt.log.iter_events() if e.kind == "judge.score"]
            assert len(score_evs) == 2
            by_grp = {e.group: e.body for e in score_evs}
            assert by_grp["group_a"]["score"] == 42.0 and by_grp["group_a"]["landed"] is True
            assert by_grp["group_b"]["score"] == 99.0 and by_grp["group_b"]["landed"] is True

            # Verify judge snapshot is strictly group-scoped (0 cross-group leaks)
            jsnap_a = judge_ext.snapshot({}, view_a)
            assert "group_b" not in json.dumps(jsnap_a)
            assert jsnap_a["standing"]["group_a:t1"]["score"] == 42.0

        # After lifespan shutdown (on_stop), sealed holdout k=3 ran for both groups!
        sealed_evs = [e for e in rt.log.iter_events() if e.kind == "judge.sealed"]
        assert len(sealed_evs) == 2
        sealed_by_grp = {e.group: e.body for e in sealed_evs}
        assert sealed_by_grp["group_a"]["scores"] == [42.0, 42.0, 42.0]
        assert sealed_by_grp["group_a"]["ok"] == [True, True, True]
        assert sealed_by_grp["group_a"]["gap"] == 0.0
        assert sealed_by_grp["group_b"]["scores"] == [99.0, 99.0, 99.0]
        assert sealed_by_grp["group_b"]["gap"] == 0.0
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 9. Real `git clone` / `git push` over HTTP, pre-receive ref guard, rate/byte caps, path/mode guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_git_repo_real_http_push_hook_and_tree_guards(tmp_path: Path):
    import socket
    import threading
    import uvicorn

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "app.py").write_text("x = 1\n", encoding="utf-8")

    git_ext = GitRepoExtension(seed_path=seed_dir, max_push_bytes=2 * 1024 * 1024, max_pushes_per_minute=5)
    rt = Runtime(
        tmp_path / "http-git-run",
        {
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "alice"}, {"name": "bob"}],
        },
        SECRETS,
        extensions=[git_ext],
    )
    app = create_app(rt)

    # Bind an ephemeral localhost port
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    srv_task = asyncio.create_task(server.serve())
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        alice_tok = rt.seat_token("alice")
        git_url = f"http://alice:{alice_tok}@127.0.0.1:{port}/git"
        work = tmp_path / "alice-clone"

        # Real git clone via HTTP
        p_clone = await asyncio.to_thread(
            subprocess.run,
            ["git", "clone", "-q", git_url, str(work)],
            capture_output=True,
            text=True,
        )
        assert p_clone.returncode == 0, p_clone.stderr
        assert (work / "app.py").read_text(encoding="utf-8") == "x = 1\n"

        # Commit a change locally
        (work / "app.py").write_text("x = 2\n", encoding="utf-8")
        git_cfg = [
            "git", "-C", str(work),
            "-c", "user.name=alice", "-c", "user.email=alice@swarmory",
        ]
        subprocess.run([*git_cfg, "add", "app.py"], check=True)
        subprocess.run([*git_cfg, "commit", "-q", "-m", "bump x"], check=True)
        new_sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

        # Pushing to refs/heads/main MUST be rejected by pre-receive hook!
        p_bad = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/main"],
            capture_output=True,
            text=True,
        )
        assert p_bad.returncode != 0

        # Pushing to another seat's ref MUST be rejected!
        p_other = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/seats/bob/head"],
            capture_output=True,
            text=True,
        )
        assert p_other.returncode != 0

        # Pushing to alice's own single mutable ref refs/seats/alice/head SUCCEEDS and records git.push in SQLite!
        p_ok = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/seats/alice/head"],
            capture_output=True,
            text=True,
        )
        assert p_ok.returncode == 0, p_ok.stderr
        assert git_ext.has_push("alice", new_sha, group="all")
        push_evs = [e for e in rt.log.iter_events() if e.kind == "git.push"]
        assert any(e.body["sha"] == new_sha and e.body["seat"] == "alice" for e in push_evs)

        # Disallowed git mode (symlink 120000) rejected on git.land
        base_tip = git_ext.branch_tip("main")
        assert base_tip
        bad_mode_sha = _make_commit_in_bare(
            git_ext.store_path, base_tip, {"evil_link": b"/etc/passwd"}, mode="120000", author="alice"
        )
        _push_commit_as_seat(rt, git_ext, "alice", bad_mode_sha)
        rt.act("alice", _act_bytes("git.land", "land-sym", {"commit": bad_mode_sha}))
        await git_ext.drain()
        assert git_ext.branch_tip("main") == base_tip
        conflicts = [e for e in rt.log.iter_events() if e.kind == "git.conflict"]
        assert conflicts and "disallowed_mode" in conflicts[-1].body["reason"]

        # Clean pushed commit lands cleanly onto main
        rt.act("alice", _act_bytes("git.land", "land-ok", {"commit": new_sha}))
        await git_ext.drain()
        assert git_ext.branch_tip("main") == new_sha
        # Snapshot unwraps single group "all" cleanly even when _global state exists
        gsnap = git_ext.snapshot({}, rt.view())
        assert gsnap["branch"] == "main" and gsnap["tip"] == new_sha and gsnap["total_lands"] >= 1
    finally:
        server.should_exit = True
        await srv_task
        rt.close()


# ---------------------------------------------------------------------------
# 10. Deterministic Replay from SQLite
# ---------------------------------------------------------------------------


def test_extensions_deterministic_sqlite_replay(tmp_path: Path):
    run_dir = tmp_path / "replay-run"
    cfg = {
        "groups": [{"name": "all", "branch": "main"}],
        "seats": [{"name": "alice"}, {"name": "bob"}],
        "budget": {"usd": 10.0, "ticks": 5},
    }
    exts1 = [ChannelsExtension(), IssuesExtension(), ReviewExtension(), WinddownExtension()]
    rt1 = Runtime(run_dir, cfg, SECRETS, extensions=exts1)
    try:
        rt1.act("alice", _act_bytes("channels.create", "c1", {"name": "dev"}))
        rt1.act("bob", _act_bytes("channels.join", "j1", {"channel": "dev"}))
        rt1.act("alice", _act_bytes("channels.send", "s1", {"channel": "dev", "text": "hi @bob", "thread_id": "t1"}))
        rt1.act("alice", _act_bytes("issues.open", "o1", {"title": "Build feature", "tags": ["p0"]}))
        rt1.act("bob", _act_bytes("issues.claim_next", "cn1", {"tags": ["p0"]}))
        rt1.act("bob", _act_bytes("issues.close", "cl1", {"id": "i1", "note": "done"}))
        snap1 = {e.name: e.snapshot({}, rt1.view()) for e in exts1}
    finally:
        rt1.close()

    # Re-open from SQLite with brand-new extension instances
    exts2 = [ChannelsExtension(), IssuesExtension(), ReviewExtension(), WinddownExtension()]
    rt2 = Runtime(run_dir, cfg, SECRETS, extensions=exts2)
    try:
        snap2 = {e.name: e.snapshot({}, rt2.view()) for e in exts2}
        assert snap2["issues"] == snap1["issues"]
        assert snap2["channels"]["channels"]["dev"]["total_messages"] == snap1["channels"]["channels"]["dev"]["total_messages"]
        assert snap2["channels"]["threads"]["t1"]["count"] == 1
    finally:
        rt2.close()


# ---------------------------------------------------------------------------
# 11. Verifier Audit Regression Tests (heap DFS, jobs SUTVA, replay idempotency, zero metaphors)
# ---------------------------------------------------------------------------


def test_issues_binary_heap_traversal_handles_out_of_order_siblings(tmp_path: Path):
    """Regression: binary min-heap [10, 50, 20] at now=30 must find expired right child (20)."""
    import heapq

    issues_ext = IssuesExtension(lease_seconds=300.0)
    rt = Runtime(
        tmp_path / "heap-run",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "s1"}, {"name": "s2"}, {"name": "s3"}]},
        SECRETS,
        extensions=[issues_ext],
    )
    try:
        for i in range(1, 4):
            rt.act("s1", _act_bytes("issues.open", f"o{i}", {"title": f"Item {i}", "priority": i}))
        rt.act("s1", _act_bytes("issues.claim", "c1", {"id": "i1"}))
        rt.act("s2", _act_bytes("issues.claim", "c2", {"id": "i2"}))
        rt.act("s3", _act_bytes("issues.claim", "c3", {"id": "i3"}))

        st = issues_ext.state_for("all")
        # Construct exact valid binary min-heap: [10 (i1), 50 (i2), 20 (i3)]
        st.issues["i1"]["lease_until"] = 10.0
        st.issues["i2"]["lease_until"] = 50.0
        st.issues["i3"]["lease_until"] = 20.0
        st.lease_heap.clear()
        heapq.heappush(st.lease_heap, (10.0, "i1", st.issues["i1"]["lease_gen"]))
        heapq.heappush(st.lease_heap, (50.0, "i2", st.issues["i2"]["lease_gen"]))
        heapq.heappush(st.lease_heap, (20.0, "i3", st.issues["i3"]["lease_gen"]))
        assert st.lease_heap[1][0] == 50.0 and st.lease_heap[2][0] == 20.0

        # At now=30.0, BOTH i1 (10.0) and i3 (20.0) are expired; i3 has higher priority (3 > 1)!
        assert st.ready_count(now=30.0) == 2
        assert st.pick_next_ready((), now=30.0) == "i3"
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_jobs_sutva_embargo_isolation_and_replay_non_reexecution(tmp_path: Path):
    """Regression: under embargo group A cannot 429 group B; replaying settled jobs & lands does not re-execute."""
    started = asyncio.Event()
    release = asyncio.Event()
    loop_ref: dict[str, Any] = {}
    exec_calls: list[str] = []

    def runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
        exec_calls.append(f"{job['group']}:{job['id']}")
        if not release.is_set():
            loop = loop_ref["loop"]
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5.0)
        return {"ok": True, "passed": 1, "total": 1}

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "f.txt").write_text("v1\n", encoding="utf-8")

    run_dir = tmp_path / "sutva-replay-run"
    cfg = {
        "embargo": True,
        "seed_path": str(seed_dir),
        "groups": [{"name": "ga", "branch": "ga"}, {"name": "gb", "branch": "gb"}],
        "seats": [{"name": "a1", "group": "ga"}, {"name": "b1", "group": "gb"}],
    }

    jobs1 = JobsExtension(max_concurrent_swarm=1, max_concurrent_per_seat=1, runner_fn=runner)
    git1 = GitRepoExtension(seed_path=seed_dir)
    rt1 = Runtime(run_dir, cfg, SECRETS, extensions=[EmbargoExtension(), git1, jobs1])
    app1 = create_app(rt1)
    try:
        async with app1.router.lifespan_context(app1):
            loop_ref["loop"] = asyncio.get_running_loop()
            # Group A fills its concurrency cap (1)
            rt1.act("a1", _act_bytes("jobs.run", "ja1", {"path": "t1", "agent": "mock"}))
            await asyncio.wait_for(started.wait(), timeout=2.0)

            # Under embargo, Group B MUST still be able to run its own job (no cross-group 429 leak!)
            rt1.act("b1", _act_bytes("jobs.run", "jb1", {"path": "t1", "agent": "mock"}))

            release.set()
            await jobs1.drain()
            assert len(exec_calls) == 2

            # Also land one commit in group A
            tip_a = git1.branch_tip("ga")
            assert tip_a
            sha_a = _make_commit_in_bare(git1.store_path, tip_a, {"f.txt": b"v2\n"}, author="a1")
            _push_commit_as_seat(rt1, git1, "a1", sha_a)
            rt1.act("a1", _act_bytes("git.land", "la1", {"commit": sha_a}))
            await git1.drain()
            assert git1.branch_tip("ga") == sha_a
            land_events_before = len([e for e in rt1.log.iter_events() if e.kind in ("git.landed", "git.conflict")])
            assert land_events_before == 1
    finally:
        rt1.close()

    # Reopen from SQLite with fresh ServiceExtensions: settled jobs & lands MUST NOT re-execute!
    replay_execs: list[str] = []

    def replay_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
        replay_execs.append(job["id"])
        return {"ok": True, "passed": 1, "total": 1}

    jobs2 = JobsExtension(max_concurrent_swarm=1, max_concurrent_per_seat=1, runner_fn=replay_runner)
    git2 = GitRepoExtension(seed_path=seed_dir)
    rt2 = Runtime(run_dir, cfg, SECRETS, extensions=[EmbargoExtension(), git2, jobs2])
    app2 = create_app(rt2)
    try:
        async with app2.router.lifespan_context(app2):
            await jobs2.drain()
            await git2.drain()
            assert replay_execs == []
            land_events_after = len([e for e in rt2.log.iter_events() if e.kind in ("git.landed", "git.conflict")])
            assert land_events_after == land_events_before
    finally:
        rt2.close()


def test_extensions_have_zero_legacy_metaphors():
    import re

    ext_dir = Path(__file__).resolve().parents[1] / "swarmory" / "extensions"
    banned = re.compile(r"\b(make_box|box_kind|door|sight|front|hire|fire)\b")
    for py_file in ext_dir.glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert banned.search(src) is None, f"banned legacy metaphor in {py_file.name}"


@pytest.mark.asyncio
async def test_judge_reads_modal_app_from_config_or_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Regression: JudgeExtension propagates SWARMORY_MODAL_APP / config['modal_app'] instead of hardcoded app name."""
    from swarmory.sandboxes.modal import ModalSandbox

    monkeypatch.setenv("SWARMORY_MODAL_APP", "swarmory-env-ephemeral")
    j_env = JudgeExtension(sandbox_kind="modal")
    sb_env = j_env._get_sandbox()
    assert isinstance(sb_env, ModalSandbox)
    assert sb_env.app_name == "swarmory-env-ephemeral"

    # Explicit config["modal_app"] overrides env inside on_start()
    j_cfg = JudgeExtension(sandbox_kind="modal")
    rt = Runtime(
        tmp_path / "judge-modal-app",
        {"modal_app": "swarmory-cfg-ephemeral", "groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "a1"}]},
        SECRETS,
        extensions=[GitRepoExtension(), j_cfg],
    )
    try:
        await j_cfg.on_start(rt)
        sb_cfg = j_cfg._get_sandbox()
        assert isinstance(sb_cfg, ModalSandbox)
        assert sb_cfg.app_name == "swarmory-cfg-ephemeral"
    finally:
        await j_cfg.on_stop(rt, "done")
        rt.close()


# ---------------------------------------------------------------------------
# 12. P0/P1 Runtime & Extension Audit Regression Tests
# ---------------------------------------------------------------------------


def test_channels_optional_channel_and_dm_thread_privacy(tmp_path: Path):
    ch_ext = ChannelsExtension()
    rt = Runtime(
        tmp_path / "ch-dm-priv",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}]},
        SECRETS,
        extensions=[ch_ext],
    )
    try:
        # channels.send without `channel` defaults to "general" (works for both #general and DMs!)
        e_gen = rt.act("alice", _act_bytes("channels.send", "g1", {"text": "default general"}))
        assert rt.woke_count(e_gen.seq) == 0
        e_dm = rt.act("alice", _act_bytes("channels.send", "dm1", {"text": "top secret dm", "thread_id": "secret-th"}, to="bob"))
        assert rt.woke_count(e_dm.seq) == 1

        # Private DM with thread_id MUST NOT leak into shared st.threads or /view/channels!
        snap_carol = ch_ext.snapshot({"thread_id": "secret-th"}, rt.view(viewer_seat="carol"))
        assert snap_carol["found"] is False and snap_carol["messages"] == []
        snap_all = ch_ext.snapshot({}, rt.view(viewer_seat="carol"))
        assert "secret-th" not in snap_all["threads"]
        assert "top secret dm" not in json.dumps(snap_all)
    finally:
        rt.close()


def test_wake_targeted_routing_issues_heartbeat_and_embargo_restart(tmp_path: Path):
    # 1. WakeExtension targeted routing: never wakes whole swarm on git.conflict / issues.comment / git.push
    issues_ext = IssuesExtension(lease_seconds=60.0)
    wake_ext = WakeExtension()
    wind_ext = WinddownExtension(wall_seconds_left=30.0, ticks_left=2, budget_frac=0.9)
    rt = Runtime(
        tmp_path / "wake-hb",
        {
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}],
            "seconds": 20.0,
            "budget": {"usd": 10.0},
        },
        SECRETS,
        extensions=[issues_ext, wake_ext, wind_ext],
    )
    try:
        rt.act("alice", _act_bytes("issues.open", "o1", {"title": "Build"}))
        e_claim = rt.act("bob", _act_bytes("issues.claim", "c1", {"id": "i1"}))
        assert rt.woke_count(e_claim.seq) == 0  # claiming doesn't wake everyone
        # Comment by bob on alice's issue wakes ONLY alice (NOT carol!)
        e_cmt = rt.act("bob", _act_bytes("issues.comment", "cm1", {"id": "i1", "text": "update"}))
        assert rt.woke_count(e_cmt.seq) == 1
        assert rt.deliver("alice", after=e_cmt.seq - 1)["wake"] is True
        assert rt.deliver("carol", after=e_cmt.seq - 1)["wake"] is False

        # git.conflict (including verify_failed) wakes ONLY author
        e_conf = rt.append("git_repo", "git.conflict", {"branch": "main", "commit": "a" * 40, "by": "alice", "reason": "verify_failed"}, key="cf1", group="all")
        assert rt.woke_count(e_conf.seq) == 1
        assert rt.deliver("alice", after=e_conf.seq - 1)["wake"] is True
        assert rt.deliver("bob", after=e_conf.seq - 1)["wake"] is False

        # Heartbeat renewal keeps bob's lease alive past original lease_until!
        import heapq

        iss1 = issues_ext.state_for("all").issues["i1"]
        iss1["lease_until"] = time.time() - 5.0
        heapq.heappush(issues_ext.state_for("all").lease_heap, (iss1["lease_until"], "i1", iss1["lease_gen"]))
        rt.heartbeat("bob")
        rt.step_tick()
        assert iss1["assignee"] == "bob"
        assert not any(e.kind == "issues.lease_expired" for e in rt.log.iter_events())
        # carol cannot steal bob's heartbeated lease
        with pytest.raises(Refusal) as ref_cl:
            rt.act("carol", _act_bytes("issues.claim", "steal", {"id": "i1"}))
        assert ref_cl.value.kind == "already_claimed"

        # Winddown fires wall-clock notice from config["seconds"] too!
        assert any(e.kind == "winddown.notice" and e.body["reason"] == "wall" for e in rt.log.iter_events())
    finally:
        rt.close()

    # 2. Embargo restart preserves contiguous visible_seq (no delivery blackout!) + winddown embargo fanout
    emb_dir = tmp_path / "emb-restart"
    emb_cfg = {
        "embargo": True,
        "groups": [{"name": "ga"}, {"name": "gb"}],
        "seats": [{"name": "a1", "group": "ga"}, {"name": "b1", "group": "gb"}],
        "budget": {"usd": 10.0, "ticks": 3},
    }
    emb1 = EmbargoExtension()
    rt1 = Runtime(emb_dir, emb_cfg, SECRETS, extensions=[ChannelsExtension(), WinddownExtension(ticks_left=2), emb1])
    try:
        rt1.act("a1", _act_bytes("channels.send", "m1", {"text": "msg 1"}))
        rt1.act("a1", _act_bytes("channels.send", "m2", {"text": "msg 2"}))
        d1 = rt1.deliver("a1", after=0)
        cur_before = d1["cursor"]
        assert cur_before == 2
        # Step tick triggers winddown.notice fanned out to both embargoed groups!
        rt1.step_tick()
        d_wd_a = rt1.deliver("a1", after=cur_before)
        d_wd_b = rt1.deliver("b1", after=0)
        assert any(e["kind"] == "winddown.notice" for e in d_wd_a["events"])
        assert any(e["kind"] == "winddown.notice" for e in d_wd_b["events"])
        cur_after_wd = d_wd_a["cursor"]
    finally:
        rt1.close()

    # Restart Runtime from existing SQLite (has_topics() == True): new events MUST have visible_seq > cur_after_wd!
    emb2 = EmbargoExtension()
    rt2 = Runtime(emb_dir, emb_cfg, SECRETS, extensions=[ChannelsExtension(), WinddownExtension(ticks_left=2), emb2])
    try:
        assert emb2.visible_count("ga") == cur_after_wd
        rt2.act("a1", _act_bytes("channels.send", "m3", {"text": "after restart"}))
        d2 = rt2.deliver("a1", after=cur_after_wd)
        assert any(e["body"].get("text") == "after restart" for e in d2["events"])
    finally:
        rt2.close()


@pytest.mark.asyncio
async def test_review_optional_commit_git_toctou_and_judge_replay(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "f.txt").write_text("v0\n", encoding="utf-8")

    git_ext = GitRepoExtension(seed_path=seed_dir)
    rev_ext = ReviewExtension(require_review=True)
    rt = Runtime(
        tmp_path / "rev-toctou",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}, {"name": "bob"}]},
        SECRETS,
        extensions=[git_ext, rev_ext],
    )
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            tip = git_ext.branch_tip("main")
            assert tip
            sha1 = _make_commit_in_bare(git_ext.store_path, tip, {"f.txt": b"v1\n"}, author="alice")
            _push_commit_as_seat(rt, git_ext, "alice", sha1)

            # Omitted commit under require_review=True returns clean 403 review_required (NEVER HTTP 500 KeyError!)
            with pytest.raises(Refusal) as ref1:
                rt.act("alice", _act_bytes("git.land", "l1", {}))
            assert ref1.value.kind == "review_required" and ref1.value.status == 403

            # Bob approves sha1; Alice lands using HEAD / short SHA -> succeeds!
            rt.act("bob", _act_bytes("review.approve", "ap1", {"commit": sha1, "verdict": "approve", "text": "lgtm"}))
            # Pause queue consumption to verify TOCTOU pinning: push sha2 BEFORE worker dequeues a.git.land!
            sha2 = _make_commit_in_bare(git_ext.store_path, tip, {"f.txt": b"v2-unreviewed\n"}, author="alice")
            rt.act("alice", _act_bytes("git.land", "l2", {"commit": "HEAD"}))
            _push_commit_as_seat(rt, git_ext, "alice", sha2)
            await git_ext.drain()
            # MUST have landed pinned sha1, NOT unreviewed sha2!
            assert git_ext.branch_tip("main") == sha1
    finally:
        rt.close()

    # Non-embargoed Judge replay resolves group="all" -> line="main" (not "all") and has no st.dedup
    j_dir = tmp_path / "judge-replay"
    j1 = JudgeExtension(mission={"target": [{"id": "t1"}]}, holdout_k=0)
    g1 = GitRepoExtension(seed_path=seed_dir)
    rt_j1 = Runtime(j_dir, {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}]}, SECRETS, extensions=[g1, j1])
    try:
        g1.init_store(j_dir, seed_path=seed_dir, groups=[{"name": "all", "branch": "main"}])
        tip = g1.branch_tip("main")
        assert tip
        _push_commit_as_seat(rt_j1, g1, "alice", tip)
        rt_j1.act("alice", _act_bytes("judge.submit", "js1", {"target": "t1", "commit": tip}))
        assert not hasattr(j1.state_for("all"), "dedup")
    finally:
        rt_j1.close()

    j2 = JudgeExtension(mission={"target": [{"id": "t1"}]}, holdout_k=0)
    g2 = GitRepoExtension(seed_path=seed_dir)
    rt_j2 = Runtime(j_dir, {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}]}, SECRETS, extensions=[g2, j2])
    try:
        assert j2.state_for("all").attempts["a1"]["line"] == "main"
    finally:
        rt_j2.close()


@pytest.mark.asyncio
async def test_jobs_security_sealing_commit_pinning_rewards_and_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarmory.extensions.jobs import default_job_runner, parse_harbor_results, validate_harbor_task_dir

    # 1. Host-secret validator allows compose + public network + harmless ${PORT:-8080}, blocks MODAL_*/SWARMORY_*
    tdir = tmp_path / "task"
    tdir.mkdir()
    (tdir / "task.toml").write_text('[environment]\nnetwork_mode = "public"\n[environment.env]\nPORT = "${PORT:-8080}"\n', encoding="utf-8")
    (tdir / "docker-compose.yaml").write_text("services:\n  app:\n    environment:\n      - PORT=${PORT:-8080}\n", encoding="utf-8")
    assert validate_harbor_task_dir(tdir) is None

    (tdir / "task.toml").write_text('[environment]\nnetwork_mode = "no-network"\n[environment.env]\nLEAK = "${MODAL_TOKEN_ID}"\n', encoding="utf-8")
    assert "MODAL_TOKEN_ID" in (validate_harbor_task_dir(tdir) or "")

    (tdir / "task.toml").write_text('[environment]\nnetwork_mode = "no-network"\n', encoding="utf-8")
    (tdir / "docker-compose.yaml").write_text("services:\n  app:\n    environment:\n      - X=${MODAL_TOKEN_ID}\n", encoding="utf-8")
    assert "MODAL_TOKEN_ID" in (validate_harbor_task_dir(tdir) or "")

    (tdir / "docker-compose.yaml").unlink()
    bad_cfg = tmp_path / "bad_cfg.yaml"
    bad_cfg.write_text("env:\n  TOKEN: ${MODAL_TOKEN_ID}\n", encoding="utf-8")
    assert "MODAL_TOKEN_ID" in (validate_harbor_task_dir(tdir, bad_cfg) or "")
    assert validate_harbor_task_dir(tdir) is None

    # 2. Harbor result.json reward parsing (empty exception_message safe, partial rewards preserved, fallback numeric)
    hout = tmp_path / "hout"
    (hout / "t1").mkdir(parents=True)
    (hout / "t1" / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": 0.0}}}), encoding="utf-8")
    parsed0 = parse_harbor_results(hout)
    assert len(parsed0) == 1 and parsed0[0]["ok"] is False and parsed0[0]["reward"] == 0.0 and parsed0[0]["rewards"] == {"reward": 0.0}
    (hout / "t1" / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": 1.0}}}), encoding="utf-8")
    parsed1 = parse_harbor_results(hout)
    assert len(parsed1) == 1 and parsed1[0]["ok"] is True
    (hout / "t2").mkdir(parents=True)
    (hout / "t2" / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"accuracy": 0.75, "format": 1.0}}, "exception_info": {"exception_type": "TimeoutError", "exception_message": ""}}),
        encoding="utf-8",
    )
    parsed2 = parse_harbor_results(hout)
    t2 = next(t for t in parsed2 if t["trial"] == "t2")
    assert t2["reward"] == 0.75 and t2["rewards"] == {"accuracy": 0.75, "format": 1.0} and t2["error"] == "TimeoutError" and t2["ok"] is False

    # 3. Clean env & allow_cmd=False guard: check.sh blocked when _allow_cmd=False, clean env when enabled!
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-super-secret")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-super-secret")
    wdir = tmp_path / "wdir"
    (wdir / "t").mkdir(parents=True)
    (wdir / "t" / "check.sh").write_text('env\n', encoding="utf-8")
    chk_blocked = default_job_runner({"id": "j0", "path": "t", "attempts": 1, "_allow_cmd": False}, wdir, timeout=10.0)
    assert chk_blocked["ok"] is False and "disabled" in chk_blocked["error"]
    chk = default_job_runner({"id": "j1", "path": "t", "attempts": 1}, wdir, timeout=10.0)
    assert chk["ok"] is True
    assert "ak-super-secret" not in json.dumps(chk)
    assert "MODAL_TOKEN_ID" not in json.dumps(chk)

    # 4. JobsExtension rejects raw cmd by default, pins seat's pushed commit, targets to=seat, and kills subprocess on cancel
    seed_dir = tmp_path / "jseed"
    seed_dir.mkdir()
    (seed_dir / "t").mkdir()
    (seed_dir / "t" / "ver.txt").write_text("main\n", encoding="utf-8")

    seen_versions: list[str] = []

    def inspect_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
        seen_versions.append((workdir / "t" / "ver.txt").read_text(encoding="utf-8").strip())
        return {"ok": True, "passed": 1, "total": 1}

    git_ext = GitRepoExtension(seed_path=seed_dir)
    jobs_ext = JobsExtension(runner_fn=inspect_runner)
    rt = Runtime(
        tmp_path / "jobs-pin",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}, {"name": "bob"}]},
        SECRETS,
        extensions=[git_ext, jobs_ext],
    )
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            # Raw cmd rejected by default (403)
            with pytest.raises(Refusal) as ref_cmd:
                rt.act("alice", _act_bytes("jobs.run", "bad-cmd", {"path": "t", "cmd": ["env"]}))
            assert ref_cmd.value.status == 403

            # Push unlanded commit as alice; jobs.run defaults to alice's pushed commit (NOT main)!
            tip = git_ext.branch_tip("main")
            assert tip
            sha_a = _make_commit_in_bare(git_ext.store_path, tip, {"t/ver.txt": b"alice-unlanded\n"}, author="alice")
            _push_commit_as_seat(rt, git_ext, "alice", sha_a)

            rt.act("alice", _act_bytes("jobs.run", "run-a", {"path": "t", "agent": "oracle"}))
            await jobs_ext.drain()
            assert seen_versions == ["alice-unlanded"]
            # jobs.started & jobs.completed target to=alice (do NOT wake bob!)
            for kind in ("jobs.started", "jobs.completed"):
                ev = [e for e in rt.log.iter_events() if e.kind == kind][-1]
                assert ev.to == "alice"
                assert rt.deliver("bob", after=ev.seq - 1)["wake"] is False
    finally:
        rt.close()

    # 5. Canceling a running subprocess kills it promptly via Popen
    git_c = GitRepoExtension(seed_path=seed_dir)
    jobs_c = JobsExtension(allow_cmd=True)
    rt_c = Runtime(
        tmp_path / "jobs-cancel",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}]},
        SECRETS,
        extensions=[git_c, jobs_c],
    )
    app_c = create_app(rt_c)
    try:
        async with app_c.router.lifespan_context(app_c):
            t0 = time.monotonic()
            rt_c.act("alice", _act_bytes("jobs.run", "slow-1", {"path": "t", "cmd": ["python3", "-c", "import time; time.sleep(30)"]}))
            await asyncio.sleep(0.15)
            rt_c.act("alice", _act_bytes("jobs.cancel", "can-1", {"job_id": "j1"}))
            await asyncio.wait_for(jobs_c.drain(), timeout=3.0)
            assert (time.monotonic() - t0) < 3.0
            assert jobs_c.state_for("all").jobs["j1"]["status"] == "canceled"
    finally:
        rt_c.close()


def test_multi_group_seed_bundle_and_harbor_home_and_job_out_isolation(tmp_path: Path, monkeypatch):
    """Multi-group seed.bundle includes every group branch; Harbor env uses sibling harbor_home and per-job result scoping."""
    import sys
    from swarmory.extensions.jobs import _build_harbor_env, default_job_runner

    # 1. Multi-group seed.bundle contains HEAD + alpha + beta branches so cloning `-b alpha` works immediately
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("ok = True\n", encoding="utf-8")
    g = GitRepoExtension(seed_path=seed)
    g.init_store(tmp_path / "run", seed_path=seed, groups=[{"name": "alpha", "branch": "alpha"}, {"name": "beta", "branch": "beta"}], embargo_active=True)
    heads = subprocess.check_output(["git", "bundle", "list-heads", str(tmp_path / "run" / "seed.bundle")], text=True)
    assert "refs/heads/alpha" in heads and "refs/heads/beta" in heads and "HEAD" in heads

    # 2. _build_harbor_env uses sibling harbor_home (outside task workdir) and symlinks ~/.modal.toml
    fake_home = tmp_path / "user_home"
    fake_home.mkdir()
    (fake_home / ".modal.toml").write_text("[default]\ntoken_id = 't'\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    work = tmp_path / "jroot" / "work"
    work.mkdir(parents=True)
    henv = _build_harbor_env(work)
    assert Path(henv["HOME"]) == work.parent / "harbor_home"
    assert (Path(henv["HOME"]) / ".modal.toml").is_symlink()
    assert not (work / ".modal.toml").exists()

    # 3. Harbor results are scoped to harbor_out/<job_name>, never bleeding prior jobs' result.json
    task = work / "t1"
    task.mkdir()
    (task / "task.toml").write_text('[environment]\nnetwork_mode = "no-network"\n', encoding="utf-8")
    stale = work.parent / "harbor_out" / "old-job" / "t1__old"
    stale.mkdir(parents=True)
    (stale / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": 1.0}}}), encoding="utf-8")
    fake_hb = tmp_path / "fake_harbor.py"
    fake_hb.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = Path(args[args.index('-o') + 1])\n"
        "jname = args[args.index('--job-name') + 1]\n"
        "d = out / jname / 't1__new'\n"
        "d.mkdir(parents=True, exist_ok=True)\n"
        "(d / 'result.json').write_text(json.dumps({'verifier_result': {'rewards': {'reward': 0.0}}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HARBOR", f"{sys.executable} {fake_hb}")
    res = default_job_runner({"id": "new-job", "path": "t1", "agent": "nop", "env": "docker", "attempts": 1}, work, 30.0)
    assert res["total"] == 1 and res["passed"] == 0 and res["ok"] is False


def test_embargo_share_every_and_share_only(tmp_path: Path):
    """Embargo with share_every + share_only periodically shares only selected event kinds across teams."""
    emb = EmbargoExtension(share_every=2, share_only=["a.issues.open"])
    exts = [emb, ChannelsExtension(), IssuesExtension()]
    design = {
        "run_id": "share-only-test",
        "embargo": True,
        "groups": [{"name": "team_a", "branch": "team_a"}, {"name": "team_b", "branch": "team_b"}],
        "seats": [{"name": "a1", "group": "team_a"}, {"name": "b1", "group": "team_b"}],
    }
    sec = {"secret": "a" * 64, "op": "b" * 32, "view": "c" * 32, "gateway": "d" * 32}
    rt = Runtime(tmp_path / "run", design, sec, extensions=exts)
    try:
        rt.act("a1", _act_bytes("channels.send", "m1", {"channel": "general", "text": "private chatter"}))
        rt.act("a1", _act_bytes("issues.open", "i1", {"title": "verified result"}))
        rt.step_tick()
        rt.step_tick()
        deliv_b = rt.deliver("b1", after=0, limit=100)
        releases = [e for e in deliv_b["events"] if e["kind"] == "embargo.release"]
        assert len(releases) == 1
        assert releases[0]["body"]["kind"] == "a.issues.open"
        assert "private chatter" not in json.dumps(deliv_b)
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_gitattributes_uncapped_defaults_seed_symlink_and_jobs_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Covers .gitattributes allowed, uncapped git defaults, seed symlink land, wake jobs.started, mean_reward & config."""
    import sys
    from swarmory.extensions.jobs import _build_harbor_env, _is_model_job, default_job_runner
    from swarmory.paths import check_path

    # 1. .gitattributes & .gitmodules allowed; .git still blocked
    check_path(".gitattributes")
    check_path("sub/.gitmodules")
    with pytest.raises(Refusal):
        check_path(".git/config")

    # 2. Uncapped defaults + seed symlink does not block landing regular edits
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "base.txt").write_text("hi\n", encoding="utf-8")
    (seed / "seed_link").symlink_to("base.txt")
    g = GitRepoExtension(seed_path=seed)
    assert g.max_tree_bytes == 0 and g.max_tree_files == 0 and g.max_uncompressed_bytes == 0
    jobs_ext = JobsExtension()
    assert jobs_ext.timeout_seconds == 1800.0
    wake_ext = WakeExtension()
    rt = Runtime(
        tmp_path / "audit-run",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}]},
        SECRETS,
        extensions=[g, jobs_ext, wake_ext],
    )
    app = create_app(rt)
    try:
        async with app.router.lifespan_context(app):
            tip = g.branch_tip("main")
            assert tip
            sha_ok = _make_commit_in_bare(g.store_path, tip, {".gitattributes": b"* text=auto\n"}, author="alice")
            _push_commit_as_seat(rt, g, "alice", sha_ok)
            rt.act("alice", _act_bytes("git.land", "l-attr", {"commit": sha_ok}))
            await g.drain()
            assert g.branch_tip("main") == sha_ok

            # jobs.started does not wake alice under WakeExtension
            ev_st = rt.append("jobs", "jobs.started", {"id": "j99", "by": "alice"}, key="js99", to="alice", group="all")
            assert rt.woke_count(ev_st.seq) == 0

            # jobs.run accepts path="." and "./t1"
            rt.act("alice", _act_bytes("jobs.run", "dot-job", {"path": ".", "agent": "oracle"}))
            await jobs_ext.drain()
    finally:
        rt.close()

    # 3. _is_model_job(None, None, "cfg.yaml"), mean_reward, and -c config not clobbering --env/-k/-n
    assert _is_model_job(None, None, "cfg.yaml") is True
    assert _is_model_job("oracle", None, "cfg.yaml") is False
    work = tmp_path / "hw" / "work"
    (work / "t1").mkdir(parents=True)
    (work / "t1" / "task.toml").write_text('[environment]\nnetwork_mode = "public"\n', encoding="utf-8")
    (work / "cfg.yaml").write_text("n_attempts: 2\n", encoding="utf-8")
    seen_args = tmp_path / "seen_args.json"
    fake_hb = tmp_path / "fake_hb2.py"
    fake_hb.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        f"Path({str(seen_args)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "args = sys.argv[1:]\n"
        "out = Path(args[args.index('-o') + 1]) / args[args.index('--job-name') + 1]\n"
        "for name, val in (('a', 0.5), ('b', 1.0)):\n"
        "    d = out / name; d.mkdir(parents=True, exist_ok=True)\n"
        "    (d / 'result.json').write_text(json.dumps({'verifier_result': {'rewards': {'score': val}}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HARBOR", f"{sys.executable} {fake_hb}")
    res = default_job_runner({"id": "jcfg", "path": "t1", "config": "cfg.yaml", "_explicit_attempts": False}, work, 30.0)
    assert res["mean_reward"] == 0.75 and res["total"] == 2
    argv = json.loads(seen_args.read_text(encoding="utf-8"))
    assert "-c" in argv and "--env" not in argv and "-k" not in argv and "-n" not in argv

    # Docker env does not leak MODAL_*; Modal env sets MODAL_IMAGE_BUILDER_VERSION
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-test")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    denv = _build_harbor_env(work, harbor_env="docker")
    assert "MODAL_TOKEN_ID" not in denv and denv.get("DOCKER_HOST") == "unix:///var/run/docker.sock"
    menv = _build_harbor_env(work, harbor_env="modal")
    assert menv.get("MODAL_TOKEN_ID") == "ak-test" and menv.get("MODAL_IMAGE_BUILDER_VERSION") == "2025.06"

    # 4. missions/eval-factory/design.toml is a valid v4 design
    ef_design = Path(__file__).resolve().parents[1] / "missions" / "eval-factory" / "design.toml"
    loaded = load_design(ef_design)
    assert len(loaded["seats"]) == 3 and any(e["use"] == "jobs" for e in loaded["extension"])


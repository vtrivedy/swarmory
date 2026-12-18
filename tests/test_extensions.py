from __future__ import annotations

import asyncio, contextlib, json, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

import httpx, pytest

from swarmory.config import load_design
from swarmory.core import Refusal, Runtime
from swarmory.extensions import (
    BUILTIN_EXTENSIONS,
    MessageBoard,
    TaskBoard,
    ReviewExtension,
    SyncWorkdirExtension,
    VerifyExtension,
)
from swarmory.gitutil import build_tree, commit_tree, ls_tree_entries, run_git
from swarmory.reader import fold_run_state
from swarmory.registry import load_extensions, load_object
from swarmory.run import _start_local_uvicorn
from swarmory.server import create_app
from swarmory.tools.fork import fork_run
from swarmory.extensions.git import Git

REPO_ROOT = Path(__file__).resolve().parents[1]
JOBS_EXT_SPEC = str(REPO_ROOT / "missions" / "eval-factory" / "jobs_ext.py") + ":JobsExtension"
UI_EXT_SPEC = str(REPO_ROOT / "examples" / "extensions" / "ui.py") + ":UIExtension"
COMPUTE_EXT_SPEC = str(REPO_ROOT / "examples" / "extensions" / "compute.py") + ":ComputeExtension"

JobsExtension, _ = load_object(JOBS_EXT_SPEC)
_run_local_cmd, _ = load_object(str(REPO_ROOT / "missions" / "eval-factory" / "jobs_ext.py") + ":_run_local_cmd")
build_harbor_job_config, _ = load_object(str(REPO_ROOT / "missions" / "eval-factory" / "jobs_ext.py") + ":build_harbor_job_config")
validate_harbor_task_dir, _ = load_object(str(REPO_ROOT / "missions" / "eval-factory" / "jobs_ext.py") + ":validate_harbor_task_dir")
_build_harbor_serve_env, _ = load_object(str(REPO_ROOT / "missions" / "eval-factory" / "jobs_ext.py") + ":_build_harbor_serve_env")
UIExtension, _ = load_object(UI_EXT_SPEC)
ComputeExtension, _ = load_object(COMPUTE_EXT_SPEC)

SECRETS = {"secret": "test-hmac-secret-ext", "op": "op-tok", "view": "view-tok", "proxy": "px-tok"}


@contextlib.contextmanager
def open_rt(folder: Path, cfg: dict[str, Any], extensions: list[Any]) -> Iterator[Runtime]:
    rt = Runtime(folder, cfg, SECRETS, extensions=extensions)
    try:
        yield rt
    finally:
        rt.close()


def act_bytes(action: str, key: str, body: dict[str, Any], *, to: str | None = None) -> bytes:
    payload: dict[str, Any] = {"action": action, "key": key, "body": body}
    if to is not None:
        payload["to"] = to
    return json.dumps(payload).encode("utf-8")


def assert_refusal(
    rt: Runtime, agent: str, action: str, key: str, body: dict[str, Any], kind: str | None = None, *, status: int | None = None, to: str | None = None
) -> Refusal:
    with pytest.raises(Refusal) as exc:
        rt.act(agent, act_bytes(action, key, body, to=to))
    if kind is not None:
        assert exc.value.kind == kind
    if status is not None:
        assert exc.value.status == status
    return exc.value


def make_commit(store: Path, parent: str, updates: dict[str, bytes], *, mode: str = "100644", author: str = "alice") -> str:
    entries = {p: (m, s, sz) for m, s, sz, p in ls_tree_entries(store, f"{parent}^{{tree}}")}
    for path, content in updates.items():
        blob = run_git(store, "hash-object", "-w", "--stdin", input=content, text=False).decode().strip()
        entries[path] = (mode, blob, len(content))
    return commit_tree(store, build_tree(store, entries), [parent], "edit", author=author)


def push_commit(rt: Runtime, ws: Git, agent: str, sha: str) -> None:
    ref = f"refs/agents/{agent}/head"
    run_git(ws.store_path, "update-ref", ref, sha)
    ws.record_push(rt, agent, sha, ref, nbytes=128)


def make_seed(tmp_path: Path, files: dict[str, str], name: str = "seed") -> Path:
    seed = tmp_path / name
    for rel, content in files.items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return seed


def base_cfg(agents: list[str] | list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"teams": [{"name": "default", "branch": "main"}], "agents": [{"name": a} if isinstance(a, str) else a for a in agents], **extra}


def test_builtin_extension_registry_is_lean():
    assert set(BUILTIN_EXTENSIONS) == {"board", "message-board", "task-board", "git", "verify", "review", "sync_workdir"}


@pytest.mark.asyncio
async def test_chat_kit_channels_and_issues_without_git(tmp_path: Path):
    design = load_design({"kit": "team", "extension": [{"use": "git", "enabled": False}, {"use": "task-board"}], "team": [{"name": "default", "branch": "main"}], "agent": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}], "budget": {"usd": 10.0, "ticks": 10}})
    with open_rt(tmp_path / "chat-run", design, load_extensions(design["extension"])[0]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert not (rt.folder / "store.git").exists() and not (rt.folder / "task.toml").exists()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ah, bh = {"Authorization": f"Bearer {rt.agent_token('alice')}"}, {"Authorization": f"Bearer {rt.agent_token('bob')}"}
                assert (await client.post("/act", headers=ah, content=act_bytes("message-board.send", "k1", {"text": "FYI"}))).json()["woke_count"] == 0
                assert (await client.post("/act", headers=ah, content=act_bytes("message-board.send", "k2", {"channel": "general", "text": "ping @bob"}))).json()["woke_count"] == 1
                assert (await client.post("/act", headers=ah, content=act_bytes("message-board.send", "k3", {"channel": "general", "text": "@all sync"}))).json()["woke_count"] == 2
                assert (await client.post("/act", headers=ah, content=act_bytes("task-board.open", "k4", {"title": "Draft", "tags": ["w"]}))).status_code == 200
                assert (await client.post("/act", headers=bh, content=act_bytes("task-board.claim_next", "k5", {"tags": ["w"]}))).status_code == 200
                assert (await client.get("/state/task-board", headers=bh)).json()["counts"]["claimed"] == 1
                sections = (await client.get("/state/overview", headers=ah)).json()["sections"]
                assert set(sections) == {"message-board", "task-board"}


def test_channels_threads_custom_history_and_dm_privacy(tmp_path: Path):
    ch_ext = MessageBoard(history_limit=5, allow_dms=True)
    with open_rt(tmp_path / "ch-run", base_cfg(["alice", "bob", "carol"]), [ch_ext]) as rt:
        assert rt.woke_count(rt.act("alice", act_bytes("message-board.send", "m1", {"channel": "general", "text": "start", "thread_id": "t-1"})).seq) == 0
        assert rt.woke_count(rt.act("bob", act_bytes("message-board.send", "m2", {"channel": "general", "text": "reply", "thread_id": "t-1"})).seq) == 1

        rt.act("alice", act_bytes("message-board.create", "c1", {"name": "eng", "about": "Eng"}))
        assert_refusal(rt, "carol", "message-board.send", "bad", {"channel": "eng", "text": "nope"}, "not_member")
        assert_refusal(rt, "alice", "message-board.send", "bad-th", {"channel": "eng", "text": "x", "thread_id": "t-1"})

        for i in range(8):
            rt.act("alice", act_bytes("message-board.send", f"eng-{i}", {"channel": "eng", "text": f"msg {i}"}))
        rt.act("carol", act_bytes("message-board.join", "j1", {"channel": "eng"}))
        snap = ch_ext.read_state({"channel": "eng"}, rt.view(viewer_agent="carol"))
        assert snap["found"] is True and snap["total_messages"] == 8 and [m["text"] for m in snap["messages"]] == [f"msg {i}" for i in range(3, 8)]
        assert snap["has_more"] is True and snap["next_before"] == snap["messages"][0]["seq"]

        older = ch_ext.read_state({"channel": "eng", "before": snap["next_before"]}, rt.view(viewer_agent="carol"))
        assert older["has_more"] is False and older["next_before"] is None
        assert [m["text"] for m in older["messages"]] == ["msg 0", "msg 1", "msg 2"]

        e_dm = rt.act("alice", act_bytes("message-board.send", "dm-1", {"text": "secret dm", "thread_id": "dm-th"}, to="bob"))
        assert rt.woke_count(e_dm.seq) == 1
        assert any(ev["body"].get("text") == "secret dm" for ev in rt.deliver("bob", after=0, limit=100)["events"])
        assert not any(ev["body"].get("text") == "secret dm" for ev in rt.deliver("carol", after=0, limit=100)["events"])
        assert ch_ext.read_state({"thread_id": "dm-th"}, rt.view(viewer_agent="carol"))["found"] is False
        assert "secret dm" not in json.dumps(ch_ext.read_state({}, rt.view(viewer_agent="carol")))


def test_channels_ban_dms_quiet_create_invite_and_thread_scroll(tmp_path: Path):
    from swarmory.guide import generate_guide

    ch_ext = MessageBoard(history_limit=3)
    assert ch_ext.allow_dms is False
    cfg = base_cfg(["alice", "bob", "carol"])
    with open_rt(tmp_path / "ch-nodm", cfg, [ch_ext]) as rt:
        # Private DMs are banned by default; guide reflects this
        assert_refusal(rt, "alice", "message-board.send", "dm-no", {"text": "psst"}, "dms_disabled", to="bob")
        guide = generate_guide(cfg["agents"][0], extensions=[ch_ext], view=rt.view(viewer_agent="alice"))
        assert "DMs are disabled" in guide and "DM a peer" not in guide and "message-board.invite" in guide

        # Creating a channel with --members is quiet (wakes nobody) and enrolls bob immediately
        assert_refusal(rt, "alice", "message-board.create", "c-bad", {"name": "eng", "members": ["ghost"]}, "not_found")
        e_create = rt.act("alice", act_bytes("message-board.create", "c1", {"name": "eng", "about": "Eng", "members": ["bob"]}))
        assert rt.woke_count(e_create.seq) == 0

        # First message in #eng wakes only bob (not carol)
        e_msg = rt.act("alice", act_bytes("message-board.send", "m1", {"channel": "eng", "text": "kickoff", "thread_id": "th1"}))
        assert rt.woke_count(e_msg.seq) == 1
        assert rt.log.wake_targets([e_msg.seq])[e_msg.seq] == {"bob"}

        # Non-member cannot invite; member invite is quiet and adds carol
        assert_refusal(rt, "carol", "message-board.invite", "inv-bad", {"channel": "eng", "members": ["carol"]}, "not_member")
        assert_refusal(rt, "alice", "message-board.invite", "inv-empty", {"channel": "eng", "members": []}, "bad_schema")
        assert_refusal(rt, "alice", "message-board.invite", "inv-ghost", {"channel": "eng", "members": ["ghost"]}, "not_found")
        e_inv = rt.act("alice", act_bytes("message-board.invite", "inv-1", {"channel": "eng", "members": ["carol"]}))
        assert rt.woke_count(e_inv.seq) == 0

        # Now carol is a member, wakes on sends, and can post directly; leave/join stay quiet
        e_msg2 = rt.act("bob", act_bytes("message-board.send", "m2", {"channel": "eng", "text": "welcome", "thread_id": "th1"}))
        assert rt.log.wake_targets([e_msg2.seq])[e_msg2.seq] == {"alice", "carol"}
        assert rt.woke_count(rt.act("carol", act_bytes("message-board.leave", "lv1", {"channel": "eng"})).seq) == 0
        assert rt.woke_count(rt.act("carol", act_bytes("message-board.join", "jn1", {"channel": "eng"})).seq) == 0

        # Thread scrolling with --before works cleanly past history_limit=3
        for i in range(3, 7):
            rt.act("carol", act_bytes("message-board.send", f"m{i}", {"channel": "eng", "text": f"t-{i}", "thread_id": "th1"}))
        p1 = ch_ext.read_state({"thread_id": "th1"}, rt.view(viewer_agent="alice"))
        assert p1["found"] is True and p1["count"] == 6 and p1["has_more"] is True
        assert [m["text"] for m in p1["messages"]] == ["t-4", "t-5", "t-6"]
        p2 = ch_ext.read_state({"thread_id": "th1", "before": p1["next_before"]}, rt.view(viewer_agent="alice"))
        assert p2["has_more"] is False and p2["next_before"] is None
        assert [m["text"] for m in p2["messages"]] == ["kickoff", "welcome", "t-3"]


def test_issues_concurrency_dag_log_time_leases_and_quiet_routing(tmp_path: Path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    agents = [{"name": f"worker-{i}", "team": "default"} for i in range(25)]
    issues_ext = TaskBoard(lease_seconds=60)
    with open_rt(tmp_path / "issues-run", base_cfg(agents), [issues_ext]) as rt:
        for i in range(8):
            rt.act("worker-0", act_bytes("task-board.open", f"o-{i}", {"title": f"Task {i}", "tags": ["core"], "priority": i}))
        rt.act("worker-0", act_bytes("task-board.open", "o-dep", {"title": "Final", "tags": ["core"], "needs": ["i1", "i2"]}))
        assert_refusal(rt, "worker-0", "task-board.claim", "c-blk", {"id": "i9"}, "blocked")

        def race(idx: int) -> tuple[str | None, str | None]:
            try:
                ev = rt.act(f"worker-{idx}", act_bytes("task-board.claim_next", f"r-{idx}", {"tags": ["core"]}))
                return ev.result["id"], None
            except Refusal as ref:
                return None, ref.kind

        with ThreadPoolExecutor(max_workers=25) as pool:
            results = list(pool.map(race, range(25)))
        winners, losers = [i for i, _ in results if i], [e for i, e in results if not i]
        assert len(winners) == 8 and set(winners) == {f"i{n}" for n in range(1, 9)} and losers == ["no_ready_issue"] * 17

        # Quiet routing: claim/close do not wake; comment wakes only author/assignee
        rt.act("worker-0", act_bytes("task-board.close", "cl-1", {"id": "i1"}))
        assert_refusal(rt, "worker-0", "task-board.claim", "c-blk2", {"id": "i9"}, "blocked")
        rt.act("worker-0", act_bytes("task-board.close", "cl-2", {"id": "i2"}))
        assert any(e.kind == "task-board.unblocked" and "i9" in e.body["unblocked"] for e in rt.log.iter_events())

        rt.act("worker-2", act_bytes("task-board.claim", "claim-dependent", {"id": "i9"}))
        rt.act("worker-0", act_bytes("task-board.reopen", "ro-2", {"id": "i2"}))
        assert_refusal(rt, "worker-2", "task-board.close", "close-blocked", {"id": "i9"}, "blocked")
        assert_refusal(rt, "worker-0", "task-board.claim", "c-blk3", {"id": "i9"}, "blocked")
        rt.act("worker-0", act_bytes("task-board.close", "cl-2b", {"id": "i2"}))

        e_cl = rt.act("worker-1", act_bytes("task-board.claim", "c-i9", {"id": "i9"}))
        assert rt.woke_count(e_cl.seq) == 0
        e_cmt = rt.act("worker-1", act_bytes("task-board.comment", "cm-i9", {"id": "i9", "text": "starting"}))
        assert rt.woke_count(e_cmt.seq) == 1
        assert rt.deliver("worker-0", after=e_cmt.seq - 1)["wake"] is True
        assert rt.deliver("worker-2", after=e_cmt.seq - 1)["wake"] is False

        # Advance past the original deadline but stay inside the renewed lease.
        now += 30
        rt.turn_end("worker-1")
        now += 31
        assert_refusal(rt, "worker-2", "task-board.claim", "steal", {"id": "i9"}, "already_claimed")

        now += 30
        rt.step_tick()
        assert any({"id": "i9", "previous_assignee": "worker-1"} in e.body["expired"]
                   for e in rt.log.iter_events() if e.kind == "task-board.lease_expired")

        rt.act("worker-2", act_bytes("task-board.claim", "c-i9-w2", {"id": "i9"}))
        rt.op({"action": "remove", "key": "rm-w2", "agent": "worker-2"})
        iss9 = next(i for i in issues_ext.read_state({}, rt.view())["issues"] if i["id"] == "i9")
        assert iss9["assignee"] is None and iss9["ready"] is True


@pytest.mark.asyncio
async def test_code_kit_git_merge_conflict_review_and_guards(tmp_path: Path):
    seed_dir = make_seed(tmp_path, {"README.md": "hello\n", "shared.txt": "line1\nline2\n"})
    design = load_design({
        "kit": "team",
        "extension": [{"use": "review", "require_review": False}],
        "team": [{"name": "default", "branch": "main"}],
        "agent": [{"name": "alice"}, {"name": "bob"}, {"name": "reader", "git_access": "read"}],
    })
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    review_ext = next(e for e in exts if e.name == "review")

    with open_rt(tmp_path / "code-run", design, exts) as rt:
        git_ext = rt.ext("git")
        assert isinstance(git_ext, Git) and rt.view().ext("git") is git_ext

        async def merge_new(agent: str, parent: str, updates: dict[str, bytes], key: str, *, mode: str = "100644") -> str:
            sha = make_commit(git_ext.store_path, parent, updates, mode=mode, author=agent)
            push_commit(rt, git_ext, agent, sha)
            rt.act(agent, act_bytes("git.merge", key, {"commit": sha}))
            await rt.flush_commits()
            return sha

        server, srv_task, url = await _start_local_uvicorn(create_app(rt))
        try:
            work = tmp_path / "alice-clone"
            git_url = url.replace("://", f"://alice:{rt.agent_token('alice')}@") + "/git"
            assert (await asyncio.to_thread(subprocess.run, ["git", "clone", "-q", git_url, str(work)], capture_output=True)).returncode == 0
            (work / "alice.txt").write_text("from alice\n", encoding="utf-8")
            gcfg = ["git", "-C", str(work), "-c", "user.name=alice", "-c", "user.email=alice@swarmory"]
            subprocess.run([*gcfg, "add", "alice.txt"], check=True)
            subprocess.run([*gcfg, "commit", "-q", "-m", "add alice"], check=True)
            sha_a = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

            for ref, ok in (("HEAD:refs/heads/main", False), ("HEAD:refs/agents/bob/head", False), ("HEAD:refs/agents/alice/head", True)):
                rc = (await asyncio.to_thread(subprocess.run, ["git", "-C", str(work), "push", "-q", "origin", ref], capture_output=True)).returncode
                assert (rc == 0) is ok
            assert git_ext.has_push("alice", sha_a, team="default")

            # Read-only agent (`git_access = "read"`) can clone/fetch, but HTTP git-receive-pack and git.merge return 403 unauthorized_action.
            ro_work = tmp_path / "reader-clone"
            ro_url = url.replace("://", f"://reader:{rt.agent_token('reader')}@") + "/git"
            assert (await asyncio.to_thread(subprocess.run, ["git", "clone", "-q", ro_url, str(ro_work)], capture_output=True)).returncode == 0
            (ro_work / "ro.txt").write_text("nope\n", encoding="utf-8")
            ro_cfg = ["git", "-C", str(ro_work), "-c", "user.name=reader", "-c", "user.email=reader@swarmory"]
            subprocess.run([*ro_cfg, "add", "ro.txt"], check=True)
            subprocess.run([*ro_cfg, "commit", "-q", "-m", "ro attempt"], check=True)
            assert (await asyncio.to_thread(subprocess.run, ["git", "-C", str(ro_work), "push", "-q", "origin", "HEAD:refs/agents/reader/head"], capture_output=True)).returncode != 0
            async with httpx.AsyncClient(base_url=url) as hc:
                rh = {"Authorization": f"Bearer {rt.agent_token('reader')}"}
                r_refs = await hc.get("/git/info/refs?service=git-receive-pack", headers=rh)
                assert r_refs.status_code == 403 and r_refs.json()["error"] == "unauthorized_action"
                r_push = await hc.post("/git/git-receive-pack", headers=rh, content=b"")
                assert r_push.status_code == 403 and r_push.json()["error"] == "unauthorized_action"
                r_up = await hc.get("/git/info/refs?service=git-upload-pack", headers=rh)
                assert r_up.status_code == 200
            assert_refusal(rt, "reader", "git.merge", "l-ro", {"commit": sha_a}, "unauthorized_action", status=403)

            git_ext.max_push_bytes = 0
            (work / "zero_cap.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run([*gcfg, "add", "zero_cap.txt"], check=True)
            subprocess.run([*gcfg, "commit", "-q", "-m", "zero cap"], check=True)
            assert (await asyncio.to_thread(subprocess.run, ["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/agents/alice/head"], capture_output=True)).returncode == 0

            base_tip = git_ext.branch_tip("main")
            assert base_tip is not None
            assert_refusal(rt, "bob", "git.merge", "l-unp", {"commit": make_commit(git_ext.store_path, base_tip, {"x.txt": b"x\n"}, author="bob")}, "not_pushed")

            rt.act("alice", act_bytes("git.merge", "l-a", {"commit": sha_a}))
            await rt.flush_commits()
            assert git_ext.branch_tip("main") == sha_a

            await merge_new("bob", base_tip, {"bob.txt": b"from bob\n"}, "l-b")
            tip_b = git_ext.branch_tip("main")
            assert tip_b not in (base_tip, sha_a) and {"README.md", "shared.txt", "alice.txt", "bob.txt"}.issubset({p for _, _, _, p in ls_tree_entries(git_ext.store_path, f"{tip_b}^{{tree}}")})

            sha_c1 = await merge_new("alice", tip_b, {"shared.txt": b"alice-v\nline2\n"}, "l-c1")
            await merge_new("bob", tip_b, {"shared.txt": b"bob-v\nline2\n"}, "l-c2")
            assert git_ext.branch_tip("main") == sha_c1 and any(e.kind == "git.merge_failed" and "shared.txt" in e.body.get("conflicts", []) for e in rt.log.iter_events())

            await merge_new("alice", sha_c1, {"evil": b"/etc/passwd"}, "l-sym", mode="120000")
            assert git_ext.branch_tip("main") == sha_c1 and any(e.kind == "git.merge_failed" and "disallowed_mode" in str(e.body.get("reason", "")) for e in rt.log.iter_events())

            await merge_new("alice", sha_c1, {"readme.md": b"clash\n"}, "l-col")
            assert git_ext.branch_tip("main") == sha_c1 and any(e.kind == "git.merge_failed" and "path_collision" in str(e.body.get("reason", "")) for e in rt.log.iter_events())

            review_ext.require_review = True
            sha_r1 = make_commit(git_ext.store_path, sha_c1, {"rev.txt": b"v1\n"}, author="alice")
            push_commit(rt, git_ext, "alice", sha_r1)
            assert_refusal(rt, "alice", "git.merge", "l-r0", {}, "review_required", status=403)
            assert_refusal(rt, "alice", "review.submit", "self", {"commit": sha_r1, "verdict": "approve", "text": "lgtm"}, "self_review")
            request = rt.act("alice", act_bytes("review.ask", "ask", {"commit": sha_r1}))
            assert rt.deliver("bob", after=request.seq - 1)["wake"]
            rt.act("bob", act_bytes("review.submit", "rc", {"commit": sha_r1, "verdict": "request_changes", "text": "fix"}))
            assert not rt.deliver("bob", after=request.seq - 1)["wake"]
            assert_refusal(rt, "alice", "git.merge", "l-r1", {"commit": sha_r1}, "changes_requested")

            rt.act("bob", act_bytes("review.submit", "ok", {"commit": sha_r1, "verdict": "approve", "text": "ok"}))
            sha_r2 = make_commit(git_ext.store_path, sha_c1, {"rev.txt": b"unreviewed\n"}, author="alice")
            rt.act("alice", act_bytes("git.merge", "l-r2", {"commit": "HEAD"}))
            push_commit(rt, git_ext, "alice", sha_r2)
            await rt.flush_commits()
            assert git_ext.branch_tip("main") == sha_r1

            review_ext.require_review = False
            git_ext.verify_cmd = [sys.executable, "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('ok.flag').exists() else 1)"]
            await merge_new("alice", sha_r1, {"no.flag": b"1"}, "l-vf")
            assert git_ext.branch_tip("main") == sha_r1
            sha_vp = await merge_new("alice", sha_r1, {"ok.flag": b"1"}, "l-vp")
            assert git_ext.branch_tip("main") == sha_vp
            state = git_ext.read_state({}, rt.view(viewer_agent="alice"))
            assert state["total_merges"] == 5 and state["total_failed_merges"] == 4
            failure = state["recent_failed_merges"][-1]
            assert failure["reason"] == "verify_failed" and failure["conflicts"] == []
        finally:
            server.should_exit = True
            await srv_task


@pytest.mark.asyncio
async def test_git_single_store_hide_refs_team_isolation(tmp_path: Path):
    """Single store.git hides sibling team refs via -c uploadpack.hideRefs without creating views/*.git."""
    seed_dir = make_seed(tmp_path, {"app.py": "v = 0\n"})
    cfg = {
        "seed_path": str(seed_dir),
        "teams": [{"name": "red", "branch": "red"}, {"name": "blue", "branch": "blue"}],
        "agents": [{"name": "r1", "team": "red", "branch": "red"}, {"name": "b1", "team": "blue", "branch": "blue"}],
    }
    ws = Git(seed_path=seed_dir)
    with open_rt(tmp_path / "hide-run", cfg, [ws]) as rt:
        git_ext = rt.ext("git")
        server, srv_task, url = await _start_local_uvicorn(create_app(rt))
        try:
            assert not (rt.folder / "views").exists()

            seed_sha = git_ext.seed_sha()
            assert seed_sha is not None
            sha_r = make_commit(git_ext.store_path, seed_sha, {"app.py": b"v = 'red'\n"}, author="r1")
            sha_b = make_commit(git_ext.store_path, seed_sha, {"app.py": b"v = 'blue'\n"}, author="b1")
            push_commit(rt, git_ext, "r1", sha_r)
            push_commit(rt, git_ext, "b1", sha_b)
            rt.act("r1", act_bytes("git.merge", "red", {"commit": sha_r}))
            rt.act("b1", act_bytes("git.merge", "blue", {"commit": sha_b}))
            await rt.flush_commits()

            red_url = url.replace("://", f"://r1:{rt.agent_token('r1')}@") + "/git"
            ls_out = (await asyncio.to_thread(subprocess.run, ["git", "ls-remote", red_url], capture_output=True, text=True, check=True)).stdout
            assert "refs/heads/red" in ls_out and "refs/agents/r1/head" in ls_out
            assert "refs/heads/blue" not in ls_out and "refs/agents/b1/head" not in ls_out and "refs/seed" not in ls_out and "refs/heads/main" not in ls_out
        finally:
            server.should_exit = True
            await srv_task


@pytest.mark.parametrize(("toml_text", "compose_text", "err_substr"), [
    ('[environment]\nnetwork_mode = "public"\n[environment.env]\nPORT = "${PORT:-8080}"\n', "services:\n  app:\n    environment:\n      - PORT=${PORT:-8080}\n", None),
    ('[environment]\nnetwork_mode = "no-network"\n[environment.env]\nLEAK = "${MODAL_TOKEN_ID}"\n', None, "MODAL_TOKEN_ID"),
    ('[environment]\nnetwork_mode = "no-network"\n', "services:\n  app:\n    environment:\n      - X=${MODAL_TOKEN_ID}\n", "MODAL_TOKEN_ID"),
    ('[environment]\nnetwork_mode = "no-network"\n', None, None),
])
def test_jobs_harbor_sealing(tmp_path: Path, toml_text: str, compose_text: str | None, err_substr: str | None):
    tdir = tmp_path / "task"
    tdir.mkdir()
    (tdir / "task.toml").write_text(toml_text, encoding="utf-8")
    if compose_text:
        (tdir / "docker-compose.yaml").write_text(compose_text, encoding="utf-8")
    err = validate_harbor_task_dir(tdir)
    assert err is None if err_substr is None else (err is not None and err_substr in err)
    from swarmory.paths import check_path
    check_path(".gitattributes")
    check_path("sub/.gitmodules")


@pytest.mark.asyncio
async def test_jobs_caps_pinning_cancel_and_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-secret")
    wdir = tmp_path / "wdir"
    (wdir / "t").mkdir(parents=True)
    (wdir / "t" / "check.sh").write_text("env\n", encoding="utf-8")
    chk = await _run_local_cmd(["sh", "check.sh"], cwd=wdir / "t", timeout=10.0, attempts=1, cancel_ev=asyncio.Event())
    assert chk["ok"] is True and "ak-secret" not in json.dumps(chk)

    started, release, loop_ref, seen = asyncio.Event(), asyncio.Event(), {}, []

    def runner(job: dict[str, Any], workdir: Path, _timeout: float) -> dict[str, Any]:
        seen.append((job["by"], (workdir / "t" / "ver.txt").read_text(encoding="utf-8").strip()))
        if not release.is_set():
            loop_ref["loop"].call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop_ref["loop"]).result(timeout=5.0)
        return {"ok": True, "passed": 1, "total": 1}

    seed_dir, run_dir = make_seed(tmp_path, {"t/ver.txt": "main\n"}), tmp_path / "jobs-run"
    cfg = base_cfg(["alice", "bob", "carol"], seed_path=str(seed_dir))
    jobs1 = JobsExtension(max_concurrent_swarm=2, max_concurrent_per_agent=1, runner_fn=runner)
    with open_rt(run_dir, cfg, [Git(seed_path=seed_dir), jobs1]) as rt1:
        git1 = rt1.ext("git")
        app1 = create_app(rt1)
        async with app1.router.lifespan_context(app1):
            loop_ref["loop"] = asyncio.get_running_loop()
            assert_refusal(rt1, "alice", "jobs.run", "bad-cmd", {"path": "t", "cmd": ["env"]}, status=403)
            push_commit(rt1, git1, "alice", make_commit(git1.store_path, git1.branch_tip("main"), {"t/ver.txt": b"alice-pin\n"}, author="alice"))

            job = rt1.act("alice", act_bytes("jobs.run", "j1", {"path": "t", "harbor_agent": "oracle"}))
            assert job.result["commit"] == git1.last_push("default")
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert_refusal(rt1, "alice", "jobs.run", "j2", {"path": "t", "harbor_agent": "oracle"}, "too_many_jobs", status=429)

            rt1.act("bob", act_bytes("jobs.run", "j3", {"path": "t", "harbor_agent": "oracle"}))
            assert_refusal(rt1, "carol", "jobs.run", "j4", {"path": "t", "harbor_agent": "oracle"}, "too_many_jobs")

            release.set()
            await jobs1.drain()
            assert ("alice", "alice-pin") in seen and ("bob", "main") in seen
            done = [e for e in rt1.log.iter_events() if e.kind == "jobs.completed"]
            assert len(done) == 2 and all(e.body["ok"] is True for e in done) and rt1.deliver("carol", after=done[0].seq - 1)["wake"] is False

    replayed: list[str] = []
    jobs2 = JobsExtension(runner_fn=lambda j, _w, _t: (replayed.append(j["id"]) or {"ok": True, "passed": 1, "total": 1}))
    with open_rt(run_dir, cfg, [Git(seed_path=seed_dir), jobs2]) as rt2:
        assert jobs2.state_for("default").jobs["j1"]["commit"] == job.result["commit"]
        app2 = create_app(rt2)
        async with app2.router.lifespan_context(app2):
            await jobs2.drain()
            assert replayed == []

    jobs_c = JobsExtension(allow_cmd=True)
    with open_rt(tmp_path / "jobs-cancel", base_cfg(["alice"], seed_path=str(seed_dir)), [Git(seed_path=seed_dir), jobs_c]) as rt_c:
        app_c = create_app(rt_c)
        async with app_c.router.lifespan_context(app_c):
            t0 = time.monotonic()
            rt_c.act("alice", act_bytes("jobs.run", "slow", {"path": "t", "cmd": [sys.executable, "-c", "import time; time.sleep(30)"]}))
            await asyncio.sleep(0.15)
            rt_c.act("alice", act_bytes("jobs.cancel", "can", {"job_id": "j1"}))
            await asyncio.wait_for(jobs_c.drain(), timeout=3.0)
            assert (time.monotonic() - t0) < 3.0 and jobs_c.read_state({}, rt_c.view())["jobs"][0]["status"] == "canceled"


@pytest.mark.asyncio
async def test_verify_private_mode_secrecy_redaction_and_on_stop_grading(tmp_path: Path):
    from swarmory.verifier import VerifyResult

    assert VerifyExtension().actions == {}
    seed_dir = make_seed(tmp_path, {"sol.py": "VALUE = 1\n"})
    design = load_design({
        "kit": "team",
        "no_web": True,
        "team": [{"name": "team_a", "branch": "team_a"}, {"name": "team_b", "branch": "team_b"}],
        "agent": [{"name": "a1", "team": "team_a"}, {"name": "b1", "team": "team_b"}],
        "extension": [{"use": "verify"}],
    })
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    verify_ext = next(e for e in exts if e.name == "verify")
    assert verify_ext.live_feedback is False and verify_ext.actions == {}

    def fake_verify(store: Path, commit_sha: str) -> VerifyResult:
        val = float(int(run_git(store, "show", f"{commit_sha}:sol.py").split("=")[1].strip()))
        sc = 1.0 if val >= 50 else 0.25
        return VerifyResult(ok=(sc >= 1.0), reward=sc, rewards={"reward": sc}, stdout="SECRET_TEST_STDOUT")

    verify_ext.verify_fn = fake_verify
    verify_ext.task_name = "bench-private"
    run_dir = tmp_path / "verify-priv"
    with open_rt(run_dir, design, exts) as rt:
        git_ext = rt.ext("git")
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            with pytest.raises(Refusal):
                rt.act("a1", act_bytes("verify.submit", "s-bad", {}))

            sha_a = make_commit(git_ext.store_path, git_ext.branch_tip("team_a"), {"sol.py": b"VALUE = 80\n"}, author="a1")
            sha_b = make_commit(git_ext.store_path, git_ext.branch_tip("team_b"), {"sol.py": b"VALUE = 10\n"}, author="b1")
            push_commit(rt, git_ext, "a1", sha_a)
            push_commit(rt, git_ext, "b1", sha_b)
            rt.act("a1", act_bytes("git.merge", "l-a", {"commit": sha_a}))
            await rt.flush_commits()
            assert git_ext.branch_tip("team_a") == sha_a

            await verify_ext.verify_commit_now(sha_b, team="team_b", branch="team_b", by="verify", private=True, key="mid-b")
            assert verify_ext.read_state({}, rt.view(viewer_agent="a1")) == {"mode": "private"}
            assert verify_ext.read_state({}, rt.view(viewer_agent="b1")) == {"mode": "private"}
            assert not any(e["kind"] == "verify.score" for e in rt.deliver("b1", after=0, limit=100)["events"])

        scores = [e for e in rt.log.iter_events() if e.kind == "verify.score"]
        finals = {e.team: e.body for e in scores if e.body.get("final")}
        assert finals["team_a"]["score"] == 1.0 and finals["team_a"]["ok"] is True and finals["team_a"]["commit"] == sha_a
        assert finals["team_b"]["score"] == 0.25 and finals["team_b"]["ok"] is False and finals["team_b"]["commit"] == sha_b
        assert all("SECRET_TEST_STDOUT" not in json.dumps(e.body) for e in scores)

        seqs = [e.seq for e in scores]
        topic_count = rt.log.conn.execute(
            f"SELECT COUNT(*) FROM event_topics WHERE event_seq IN ({','.join('?' for _ in seqs)})",
            seqs,
        ).fetchone()[0]
        assert topic_count == 0

        op_snap = verify_ext.read_state({}, rt.view())
        assert op_snap["mode"] == "private" and op_snap["teams"]["team_a"]["best"]["team_a"]["score"] == 1.0
        assert verify_ext.read_state({}, rt.view(viewer_agent="a1")) == {"mode": "private"}

    exts2 = load_extensions(design["extension"])[0]
    v2 = next(e for e in exts2 if e.name == "verify")
    with open_rt(run_dir, design, exts2) as rt2:
        assert v2.read_state({}, rt2.view(viewer_agent="a1")) == {"mode": "private"}
        assert v2.read_state({}, rt2.view())["teams"]["team_a"]["best"]["team_a"]["score"] == 1.0


@pytest.mark.asyncio
async def test_verify_live_feedback_frozen_better_git_merged_and_fork(tmp_path: Path):
    from swarmory.verifier import VerifyResult

    seed_dir = make_seed(tmp_path, {"sol.py": "x = 1234567890\n", "frozen.txt": "keep\n"})
    design = load_design({
        "kit": "team",
        "no_web": True,
        "team": [{"name": "team_a", "branch": "team_a"}, {"name": "team_b", "branch": "team_b"}],
        "agent": [{"name": "a1", "team": "team_a"}, {"name": "a2", "team": "team_a"}, {"name": "b1", "team": "team_b"}],
        "extension": [
            {"use": "task-board"},
            {"use": "verify", "live_feedback": True, "metric": "bytes", "better": "lower", "frozen": ["frozen.txt"], "task_name": "golf"},
        ],
    })
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    verify_ext = next(e for e in exts if e.name == "verify")
    assert "verify.submit" in verify_ext.actions

    def fake_golf(store: Path, commit_sha: str) -> VerifyResult:
        raw = run_git(store, "show", f"{commit_sha}:sol.py", check=False, text=False) or b""
        ok = b"PASS" in raw
        return VerifyResult(
            ok=ok,
            reward=float(len(raw)) if ok else None,
            rewards={"reward": 1.0 if ok else 0.0, **({"bytes": float(len(raw))} if ok else {})},
            stdout="SECRET_GOLF_STDOUT",
        )

    verify_ext.verify_fn = fake_golf
    run_dir = tmp_path / "eval-live"
    with open_rt(run_dir, design, exts) as rt:
        git_ext = rt.ext("git")
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            rt.act("a1", act_bytes("task-board.open", "oa1", {"title": "A plan"}))
            rt.act("b1", act_bytes("task-board.open", "ob1", {"title": "B plan"}))
            rt.act("a1", act_bytes("message-board.send", "ca1", {"channel": "general", "text": "A secret"}))
            rt.act("b1", act_bytes("message-board.send", "cb1", {"channel": "general", "text": "B secret"}))

            assert_refusal(rt, "a1", "message-board.send", "x1", {"text": "leak"}, to="b1")
            view_a = rt.view(viewer_agent="a1")
            for ext in exts:
                dumped = json.dumps(ext.read_state({}, view_a))
                assert "B secret" not in dumped and "B plan" not in dumped
                if getattr(ext, "team_scoped", False):
                    with pytest.raises(PermissionError):
                        ext.read_state({"team": "team_b"}, view_a)

            deliv_a = rt.deliver("a2", after=0, limit=100)
            assert all(e["team"] == "team_a" for e in deliv_a["events"]) and "B secret" not in json.dumps(deliv_a)

            seed_a = git_ext.branch_tip("team_a")
            sha_frozen = make_commit(git_ext.store_path, seed_a, {"sol.py": b"#PASS\n", "frozen.txt": b"tampered\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha_frozen)
            rt.act("a1", act_bytes("verify.submit", "sf", {"commit": sha_frozen}))
            await rt.flush_commits()
            assert git_ext.branch_tip("team_a") == seed_a
            refused_ev = next(e for e in rt.log.iter_events() if e.kind == "verify.score" and e.body.get("commit") == sha_frozen)
            assert refused_ev.body["state"] == "refused" and "frozen" in (refused_ev.body.get("reason") or "")

            sha_a1 = make_commit(git_ext.store_path, seed_a, {"sol.py": b"# PASS 1234567890\n"}, author="a1")
            sha_b1 = make_commit(git_ext.store_path, git_ext.branch_tip("team_b"), {"sol.py": b"# PASS\n"}, author="b1")
            push_commit(rt, git_ext, "a1", sha_a1)
            push_commit(rt, git_ext, "b1", sha_b1)
            rt.act("a1", act_bytes("verify.submit", "sa1", {"commit": sha_a1}))
            rt.act("b1", act_bytes("verify.submit", "sb1", {"commit": sha_b1}))
            await rt.flush_commits()
            assert git_ext.branch_tip("team_a") == sha_a1 and git_ext.branch_tip("team_b") == sha_b1
            # Verify emits git.merged on branch advance
            merge_seq_a1 = next(e.seq for e in rt.log.iter_events() if e.kind == "git.merged" and e.body.get("branch") == "team_a" and e.body.get("tip") == sha_a1)

            sha_worse = make_commit(git_ext.store_path, sha_a1, {"sol.py": b"# PASS 1234567890_much_longer\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha_worse)
            rt.act("a1", act_bytes("verify.submit", "sa-worse", {"commit": sha_worse}))
            await rt.flush_commits()
            assert git_ext.branch_tip("team_a") == sha_a1

            sha_better = make_commit(git_ext.store_path, sha_a1, {"sol.py": b"# PASS!\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha_better)
            rt.act("a1", act_bytes("verify.submit", "sa-better", {"commit": sha_better}))
            await rt.flush_commits()
            assert git_ext.branch_tip("team_a") == sha_better
            assert verify_ext.read_state({}, view_a)["best"]["team_a"]["score"] == 8.0
            assert all("SECRET_GOLF_STDOUT" not in json.dumps(e.body) for e in rt.log.iter_events() if e.kind == "verify.score")

        # Forking at merge_seq_a1 rewinds team_a cleanly using git.merged alone
        forked = fork_run(run_dir, merge_seq_a1, tmp_path / "forks", name="mid-fork")
        assert run_git(forked / "store.git", "rev-parse", "refs/heads/team_a") == sha_a1


def test_ui_example_extension_inline_and_untrusted_fallback(tmp_path: Path):
    """Out-of-tree examples/extensions/ui.py stores bodies inline (zero git I/O) and folds cleanly with trust_extensions."""
    ui_ext = UIExtension(max_interfaces=2, max_facts=2, max_bytes=200)
    run_dir = tmp_path / "ui-run"
    cfg = {
        "teams": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}],
        "agents": [{"name": "a1", "team": "ta"}, {"name": "b1", "team": "tb"}],
        "extension": [{"use": UI_EXT_SPEC, "max_interfaces": 2, "max_facts": 2, "max_bytes": 200}],
    }
    woken: list[tuple[list[str], set[str], set[str]]] = []
    with Runtime(run_dir, cfg, SECRETS, extensions=[ui_ext], on_commit=lambda evs, wt, wa: woken.append(([e.kind for e in evs], set(wt), set(wa)))) as rt:
        woken.clear()
        assert_refusal(rt, "a1", "ui.fact", "f-bad", {"id": "Bad ID", "kind": "metric", "label": "X", "value": "1"}, "bad_schema")
        rt.act("a1", act_bytes("ui.fact", "f1", {"id": "latency", "kind": "metric", "label": "P99", "value": "120ms", "source": "bench.json"}))
        assert_refusal(rt, "a1", "ui.fact", "f1-dup", {"id": "latency", "kind": "metric", "label": "P99", "value": "120ms", "source": "bench.json"}, "no_change", status=409)
        rt.act("a1", act_bytes("ui.fact", "f2", {"id": "latency", "kind": "metric", "label": "P99", "value": "83ms", "source": "bench.json"}))
        rt.act("a1", act_bytes("ui.fact", "f3", {"id": "risk_oom", "kind": "risk", "label": "Memory", "value": "Peaks at 1.2GB"}))
        assert_refusal(rt, "a1", "ui.fact", "f4", {"id": "over", "kind": "finding", "label": "Extra", "value": "no"}, "too_many_facts", status=429)
        rt.act("b1", act_bytes("ui.fact", "fb1", {"id": "secret_b", "kind": "finding", "label": "B", "value": "team b only"}))

        rt.act("a1", act_bytes("ui.publish", "p1", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "live", "summary": "Initial notes", "body": "# v1"}))
        assert_refusal(rt, "a1", "ui.publish", "p1-dup", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "live", "summary": "Initial notes", "body": "# v1"}, "no_change", status=409)
        changed = rt.act("a1", act_bytes("ui.publish", "summary", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "live", "summary": "Changed", "body": "# v1"}))
        assert changed.result == {"slug": "notes", "version": 2}
        assert not any(e.kind in ("ui.published", "ui.fact_recorded") for e in rt.log.iter_events())
        rt.act("a1", act_bytes("ui.publish", "p2", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "needs_review", "summary": "Added benchmarks", "body": "# v2"}))
        rt.act("a1", act_bytes("ui.publish", "p3", {"slug": "review", "title": "Review", "format": "html", "status": "final", "summary": "Done", "body": "<h1>v1</h1>", "pin": True}))
        rt.act("b1", act_bytes("ui.publish", "pb1", {"slug": "notes", "title": "B", "format": "markdown", "body": "team b only"}))
        assert_refusal(rt, "a1", "ui.publish", "p4", {"slug": "extra", "title": "Extra", "format": "markdown", "body": "over"}, "too_many_interfaces", status=429)

        # ui events are quiet (never wake peers; refusals wake only the refused agent)
        ui_commits = [(ks, wt, wa) for ks, wt, wa in woken if "sys.refusal" not in ks]
        assert ui_commits and all(not wt and not wa for _, wt, wa in ui_commits)
        snap_a = ui_ext.read_state({}, rt.view(viewer_agent="a1"))
        assert snap_a["pinned"] == "review" and snap_a["attention_count"] == 2 and snap_a["facts_count"] == 2
        assert "team b only" not in json.dumps(snap_a)
        with pytest.raises(PermissionError):
            ui_ext.read_state({"team": "tb"}, rt.view(viewer_agent="a1"))

    (run_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    # Default trust_extensions=False falls back cleanly to generic namespace stats without executing external .py
    untrusted = fold_run_state(run_dir)["sections"]["ui"]
    assert untrusted["count"] > 0 and "kinds" in untrusted and "_pages" not in untrusted
    # trust_extensions=True loads the external UIExtension and folds rich state
    trusted = fold_run_state(run_dir, trust_extensions=True)["sections"]["ui"]
    assert len(trusted["_pages"]) == 3 and trusted["facts_count"] == 3 and trusted["attention_count"] == 2


@pytest.mark.parametrize(("cfg_kw", "body", "expected_kind", "expected_status"), [
    ({}, {}, "bad_schema", 400),
    ({"max_cpu": 4.0}, {"cpu": 8.0}, "limit_exceeded", 403),
    ({"max_memory": 4096}, {"memory": 8192}, "limit_exceeded", 403),
    ({"allow_gpu": False}, {"gpu": "T4"}, "gpu_disabled", 403),
    ({"allowed_gpus": ["T4", "L4"]}, {"gpu": "H100"}, "gpu_not_allowed", 403),
])
def test_compute_ceiling_refusals(tmp_path: Path, cfg_kw: dict[str, Any], body: dict[str, Any], expected_kind: str, expected_status: int):
    with open_rt(tmp_path / "comp-ref", base_cfg(["alice"]), [ComputeExtension(**cfg_kw)]) as rt:
        assert_refusal(rt, "alice", "compute.resize", "r1", body, expected_kind, status=expected_status)


@pytest.mark.asyncio
async def test_compute_example_passthrough_on_commit_and_replay(tmp_path: Path):
    run_dir = tmp_path / "comp-run"
    cfg = {"teams": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}], "agents": [{"name": "a1", "team": "ta"}, {"name": "b1", "team": "tb"}]}
    ops_live: list[str] = []
    comp1 = ComputeExtension(max_cpu=16.0, max_memory=32768, allowed_gpus=["L4", "A10G"], max_resizes_per_agent=2)
    with open_rt(run_dir, cfg, [comp1]) as rt1:
        app1 = create_app(rt1, op_callback=lambda ev: ops_live.append(ev.kind))
        async with app1.router.lifespan_context(app1):
            rt1.act("a1", act_bytes("compute.resize", "r1", {"cpu": 8.0, "memory": 16384, "gpu": "L4", "reason": "train"}))
            rt1.act("a1", act_bytes("compute.resize", "r2", {"gpu": "none"}))
            assert_refusal(rt1, "a1", "compute.resize", "r3", {"cpu": 4.0}, "too_many_resizes", status=429)

            rt1.act("b1", act_bytes("compute.resize", "rb1", {"cpu": 4.0, "gpu": "A10G"}))
            await asyncio.sleep(0.05)
            snap_a = comp1.read_state({}, rt1.view(viewer_agent="a1"))
            assert snap_a["agents"]["a1"]["resources"] == {"cpu": 8.0, "memory": 16384} and snap_a["agents"]["a1"]["resizes"] == 2 and "b1" not in snap_a["agents"]
            with pytest.raises(PermissionError):
                comp1.read_state({"team": "tb"}, rt1.view(viewer_agent="a1"))
            assert ops_live.count("op.restart") == 3

    ops_replay: list[str] = []
    comp2 = ComputeExtension(max_cpu=16.0, max_memory=32768, allowed_gpus=["L4", "A10G"], max_resizes_per_agent=2)
    with open_rt(run_dir, cfg, [comp2]) as rt2:
        app2 = create_app(rt2, op_callback=lambda ev: ops_replay.append(ev.kind))
        async with app2.router.lifespan_context(app2):
            await asyncio.sleep(0.05)
            assert ops_replay == []
            assert comp2.read_state({}, rt2.view(viewer_agent="a1"))["agents"]["a1"]["resources"] == {"cpu": 8.0, "memory": 16384}
            assert comp2.read_state({}, rt2.view(viewer_agent="b1"))["agents"]["b1"]["resources"] == {"cpu": 4.0, "gpu": "A10G"}


def test_smoke_run_root_cause_fixes(tmp_path: Path, monkeypatch):
    import io
    from swarmory.config import Limits
    from swarmory.reader import iter_sqlite_events

    assert Limits().hold_ttl == 300.0
    tdir = tmp_path / "repo" / "tasks" / "t1"
    tdir.mkdir(parents=True)
    (tdir / "task.toml").write_text('[environment]\nnetwork_mode = "public"\n', encoding="utf-8")
    jcfg, jerr = build_harbor_job_config(
        {"path": "tasks/t1", "harbor_agent": "claude-code", "model": "claude-sonnet-5-5", "attempts": 3},
        tmp_path / "repo", harbor_env="modal", job_name="r1-default-j1",
        proxy_url="https://proxy.example.modal.run", proxy_token="job-proxy-tok",
    )
    assert jerr is None and jcfg is not None
    aenv = jcfg["agents"][0]["env"]
    assert aenv["ANTHROPIC_API_KEY"] == "job-proxy-tok" and aenv["OPENAI_API_KEY"] == "job-proxy-tok" and aenv["GEMINI_API_KEY"] == "job-proxy-tok"
    assert aenv["ANTHROPIC_BASE_URL"] == "https://proxy.example.modal.run/anthropic"
    _, loop_err = build_harbor_job_config(
        {"path": "tasks/t1", "harbor_agent": "claude-code", "attempts": 1},
        tmp_path / "repo", harbor_env="modal", job_name="r1-default-j2",
        proxy_url="http://127.0.0.1:9000", proxy_token="tok",
    )
    assert loop_err and "loopback" in loop_err

    ef_dir = REPO_ROOT / "missions" / "eval-factory"
    ef = load_design(ef_dir / "swarmory.toml")
    assert len(ef["agents"]) == 3 and "pytest" in (ef.get("sandbox", {}).get("pip") or ())
    ef_exts, _ = load_extensions(ef["extension"], base_dir=ef_dir)
    assert "jobs" in {e.name for e in ef_exts}

    live_dir = tmp_path / "live_modal_run"
    live_dir.mkdir()
    (live_dir / "live.json").write_text(json.dumps({"server_url": "https://example.modal.run", "view_token": "vt-1"}), encoding="utf-8")

    class _Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _fake_urlopen(req, timeout=15.0):
        assert req.headers.get("Authorization") == "Bearer vt-1"
        return _Resp(json.dumps({"last_seq": 1, "events": [{"seq": 1, "ts": 100.0, "tick": 0, "by": "core", "kind": "sys.boot", "body": {"run_id": "r-live", "agents": []}}]}).encode())

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    evs, last_seq = iter_sqlite_events(live_dir)
    assert last_seq == 1 and len(evs) == 1 and evs[0].kind == "sys.boot"

    with open_rt(tmp_path / "iss_hint", {"teams": [{"name": "default", "branch": "main"}], "agents": [{"name": "a", "team": "default"}]}, [TaskBoard()]) as rt:
        rt.act("a", act_bytes("task-board.open", "o1", {"title": "Task one"}))
        with pytest.raises(Refusal) as exc:
            rt.act("a", act_bytes("task-board.claim", "c1", {"id": "99"}))
        assert "i1" in exc.value.text


@pytest.mark.asyncio
async def test_jobs_harbor_serve_client_lifecycle_artifacts_and_team_scope(tmp_path: Path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import os, threading
    from urllib.parse import parse_qs, urlsplit

    b64_img = "A" * 1024
    secret_tok = "a1.1.sc-deadbeef-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    state: dict[str, Any] = {"jobs": {}, "rollouts": {}, "canceled": [], "counter": 0}
    files_by_uri: dict[str, bytes] = {
        "file:///harbor/r1/trajectory.json": json.dumps({
            "steps": [{"data": b64_img, "note": f"tok={secret_tok} api=sk-ant-1234567890abcdef1234"}]
        }).encode("utf-8"),
        "file:///harbor/r1/verifier.txt": b"HEAD\nline1\nFINAL_ERROR: detector D7\n",
        "file:///harbor/r2/verifier.txt": b"team2 diagnostic only\n",
        "file:///harbor/secret.txt": b"UNLISTED_SECRET",
    }

    class _MockHarbor(BaseHTTPRequestHandler):
        def log_message(self, *_a): pass
        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(ln) or b"{}")
            if self.path == "/jobs/submit":
                agent_name = (body.get("config", {}).get("agents") or [{}])[0].get("name")
                if agent_name == "conflict409":
                    self._send(409, b"conflict plain text", "text/plain"); return
                state["counter"] += 1
                hid = f"hj{state['counter']}"
                j_state = "running" if agent_name == "slow" else ("failed" if agent_name == "failparent" else "finished")
                state["jobs"][hid] = {"id": hid, "state": j_state, "config": body.get("config")}
                rid = f"r_{agent_name}_{state['counter']}"
                if agent_name == "claude-code":
                    state["rollouts"][rid] = {
                        "id": rid, "job_id": hid, "name": "t1__a1", "state": "finished",
                        "retry_ids": [rid], "rewards": {"reward": 0.0}, "error_type": "VerifierFail",
                        "result": {"exception_info": {"exception_type": "VerifierFail", "exception_message": "detector D7 missed"}},
                        "artifacts": {"trajectory.json": "file:///harbor/r1/trajectory.json", "verifier.txt": "file:///harbor/r1/verifier.txt"},
                    }
                    sup_id = f"{rid}_old"
                    state["rollouts"][sup_id] = {
                        "id": sup_id, "job_id": hid, "name": "t1__a1_superseded", "state": "finished",
                        "retry_ids": [sup_id, rid], "rewards": {"reward": 1.0}, "error_type": None, "result": None, "artifacts": {},
                    }
                else:
                    state["rollouts"][rid] = {
                        "id": rid, "job_id": hid, "name": "t2__b1", "state": "finished",
                        "retry_ids": [rid], "rewards": {"reward": 1.0}, "error_type": None, "result": None,
                        "artifacts": {"verifier.txt": "file:///harbor/r2/verifier.txt"},
                    }
                self._send(200, json.dumps({"job_id": hid}).encode()); return
            if self.path.startswith("/jobs/") and self.path.endswith("/cancel"):
                hid = self.path.split("/")[2]
                state["canceled"].append(hid)
                if hid in state["jobs"]:
                    state["jobs"][hid]["state"] = "cancelled"
                self._send(200, json.dumps({"job": state["jobs"].get(hid, {})}).encode()); return
            self._send(404, b"{}")
        def do_GET(self):
            u = urlsplit(self.path)
            qs = parse_qs(u.query)
            if u.path.startswith("/jobs/"):
                hid = u.path.split("/")[2]
                self._send(200, json.dumps({"job": state["jobs"][hid]}).encode()); return
            if u.path == "/rollouts":
                jids = set(qs.get("job_ids", []))
                items = [r for r in state["rollouts"].values() if not jids or r["job_id"] in jids]
                self._send(200, json.dumps({"items": items, "total": len(items), "next_page_token": ""}).encode()); return
            if u.path.startswith("/rollouts/"):
                rid = u.path.split("/")[2]
                if rid not in state["rollouts"]:
                    self._send(404, b"{}"); return
                self._send(200, json.dumps({"rollout": state["rollouts"][rid]}).encode()); return
            if u.path == "/download":
                uri = (qs.get("uri") or [""])[0]
                if uri not in files_by_uri:
                    self._send(404, b"not found", "text/plain"); return
                self._send(200, files_by_uri[uri], "application/octet-stream"); return
            self._send(404, b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHarbor)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        harbor_url = f"http://127.0.0.1:{srv.server_port}"
        seed = make_seed(tmp_path, {
            "t1/task.toml": '[environment]\nnetwork_mode = "public"\n',
            "t2/task.toml": '[environment]\nnetwork_mode = "public"\n',
        })
        cfg = {
            "proxy_url": "https://proxy.example.modal.run",
            "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}],
            "agents": [{"name": "a1", "team": "t1"}, {"name": "b1", "team": "t2"}],
        }
        ws = Git(seed_path=seed)
        jobs_ext = JobsExtension(max_concurrent_swarm=4, max_concurrent_per_agent=2, harbor_url=harbor_url, poll_interval=0.05)
        with open_rt(tmp_path / "run-hs", cfg, [ws, jobs_ext]) as rt:
            app = create_app(rt)
            async with app.router.lifespan_context(app):
                rt.act("a1", act_bytes("jobs.run", "k1", {"path": "t1", "harbor_agent": "claude-code", "model": "claude-sonnet-5-5", "env": "modal"}))
                rt.act("b1", act_bytes("jobs.run", "k2", {"path": "t2", "harbor_agent": "oracle", "env": "modal"}))
                await asyncio.wait_for(jobs_ext.drain(), timeout=5.0)

                v_a1, v_b1 = rt.view(viewer_agent="a1"), rt.view(viewer_agent="b1")
                snap_a = jobs_ext.read_state({"job_id": "j1"}, v_a1)
                snap_b = jobs_ext.read_state({"job_id": "j1"}, v_b1)
                hid_a, hid_b = snap_a["job"]["harbor_job_id"], snap_b["job"]["harbor_job_id"]
                assert "ANTHROPIC_BASE_URL" in state["jobs"][hid_a]["config"]["agents"][0]["env"]
                assert ".sc-" in state["jobs"][hid_a]["config"]["agents"][0]["env"]["ANTHROPIC_API_KEY"]
                assert "env" not in state["jobs"][hid_b]["config"]["agents"][0]

                trials_a = snap_a["job"]["result"]["trials"]
                assert len(trials_a) == 1 and trials_a[0]["trial"] == "t1__a1" and trials_a[0]["error"] == "VerifierFail: detector D7 missed"
                rid_a = next(r["id"] for r in snap_a["rollouts"] if r["name"] == "t1__a1")

                rdet = jobs_ext.read_state({"job_id": "j1", "rollout": rid_a}, v_a1)
                assert "trajectory.json" in rdet["rollout"]["artifacts"]
                traj = jobs_ext.read_state({"job_id": "j1", "rollout": rid_a, "artifact": "trajectory.json"}, v_a1)
                assert "<omitted base64: 1024 chars>" in traj["content"] and b64_img not in traj["content"]
                assert secret_tok not in traj["content"] and "sk-ant-1234567890abcdef1234" not in traj["content"]
                vtail = jobs_ext.read_state({"job_id": "j1", "rollout": rid_a, "artifact": "verifier.txt", "tail": "25"}, v_a1)
                assert vtail["content"].endswith("FINAL_ERROR: detector D7\n") and vtail["truncated"] is True

                with pytest.raises(PermissionError):
                    jobs_ext.read_state({"job_id": "j1", "team": "t1"}, v_b1)
                with pytest.raises(Refusal):
                    jobs_ext.read_state({"job_id": "j1", "rollout": rid_a}, v_b1)
                with pytest.raises(Refusal):
                    jobs_ext.read_state({"job_id": "j1", "rollout": "../download?uri=file:///harbor/secret.txt"}, v_a1)
                with pytest.raises(Refusal):
                    jobs_ext.read_state({"job_id": "j1", "rollout": rid_a, "uri": "file:///harbor/secret.txt"}, v_a1)
                b_art = jobs_ext.read_state({"job_id": "j1", "artifact": "verifier.txt"}, v_b1)
                assert b_art["team"] == "t2" and "team2 diagnostic only" in b_art["content"]

                os.environ["OPENROUTER_API_KEY"] = "sk-or-secret"
                try:
                    assert "OPENROUTER_API_KEY" not in _build_harbor_serve_env()
                finally:
                    os.environ.pop("OPENROUTER_API_KEY", None)

                rt.act("a1", act_bytes("jobs.run", "k3", {"path": "t1", "harbor_agent": "slow", "env": "modal"}))
                await asyncio.sleep(0.15)
                rt.act("a1", act_bytes("jobs.cancel", "c3", {"job_id": "j2"}))
                await asyncio.wait_for(jobs_ext.drain(), timeout=5.0)
                assert "hj3" in state["canceled"]

                rt.act("a1", act_bytes("jobs.run", "k409", {"path": "t1", "harbor_agent": "conflict409", "env": "modal"}))
                rt.act("a1", act_bytes("jobs.run", "kfp", {"path": "t1", "harbor_agent": "failparent", "env": "modal"}))
                await asyncio.wait_for(jobs_ext.drain(), timeout=5.0)
                c409 = [e for e in rt.log.iter_events() if e.kind == "jobs.completed" and e.body.get("id") == "j3"]
                assert len(c409) == 1 and c409[0].body["ok"] is False and "409" in c409[0].body["result"]["error"]
                cfp = [e for e in rt.log.iter_events() if e.kind == "jobs.completed" and e.body.get("id") == "j4"]
                assert len(cfp) == 1 and cfp[0].body["ok"] is False and cfp[0].body["result"]["job_state"] == "failed"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_review_git_dependency_global_exclusion_and_truthful_core(tmp_path: Path):
    from swarmory.tools.compare import compare_runs
    from swarmory.tools.explain import explain_event

    # Git dependencies are checked when registering the extensions.
    cfg_mt = {"teams": [{"name": "alpha"}, {"name": "beta"}], "agents": [{"name": "a1", "team": "alpha"}, {"name": "b1", "team": "beta"}]}
    rev_mt = ReviewExtension()
    with open_rt(tmp_path / "run-rev", cfg_mt, [Git(), rev_mt]) as rt_mt:
        assert [e.name for e in rt_mt.exts.list] == ["git", "review"]
        assert rt_mt.teams == {"alpha", "beta"} and "default" not in rt_mt.teams
        rev_mt._team(None)
        snap = rev_mt.read_state({}, rt_mt.view())
        assert "_global" not in snap["teams"] and {"alpha", "beta"} <= set(snap["teams"])

    for ext in (ReviewExtension(), VerifyExtension(), SyncWorkdirExtension()):
        with pytest.raises(ValueError, match="requires missing 'git'"):
            with open_rt(tmp_path / f"no-git-{ext.name}", cfg_mt, [ext]):
                pass

    # Global seq cursors + explain + atomic batch rollback + duplicate op.restart idempotency
    cfg = {"record_deliveries": True, "teams": [{"name": "red"}, {"name": "blue"}], "agents": [{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}]}
    with open_rt(tmp_path / "run-iso", cfg, [MessageBoard()]) as rt:
        rt.act("r1", act_bytes("message-board.send", "m1", {"channel": "general", "text": "one"}))
        d1 = rt.deliver("r1", after=0)
        rt.op({"action": "steer", "key": "st1", "text": "global note"})
        d2 = rt.deliver("r1", after=d1["cursor"])
        assert len(d2["events"]) == 1 and d2["events"][0]["kind"] == "op.steer"
        m2 = rt.act("r1", act_bytes("message-board.send", "m2", {"channel": "general", "text": "two"}))
        d3 = rt.deliver("r1", after=d2["cursor"])
        assert [e["seq"] for e in d3["events"]] == [m2.seq]
        w = explain_event(tmp_path / "run-iso", "r1", m2.seq)["events"][0]
        assert w["verdict"] == "seen" and w["first_seen"]["at_seq"] >= m2.seq

        rt.op({"action": "restart", "key": "rs1", "agent": "r1"})
        rt.op({"action": "restart", "key": "rs1", "agent": "r1"})
        assert rt.sessions["r1"] == 2

        prev_seq = rt.log.last_seq()
        with pytest.raises(RuntimeError):
            with rt.log.batch():
                rt.log.append("r1", "a.message-board.send", {"channel": "general", "text": "aborted"}, key="ab1", team="red")
                raise RuntimeError("boom")
        assert rt.log.last_seq() == prev_seq and rt.log.find_key("r1", "a.message-board.send", "ab1") is None

    # Lower-is-better offline best_score + compare unpriced spend warning
    r_a, r_b = tmp_path / "cmp_a", tmp_path / "cmp_b"
    for rdir, usd, unp in ((r_a, 0.5, False), (r_b, None, True)):
        with open_rt(rdir, {"teams": [{"name": "default"}], "agents": [{"name": "a", "team": "default"}]}, []) as rt:
            rt.append("verify", "verify.score", {"target": "golf", "score": 54.0, "better": "lower", "merged": True, "by": "a"}, key="s1")
            rt.append("verify", "verify.score", {"target": "golf", "score": 25.0, "better": "lower", "merged": True, "by": "a"}, key="s2")
            rt.append("verify", "verify.score", {"target": "golf", "score": 10.0, "better": "lower", "merged": False, "by": "a"}, key="s3")
            rt.internal_charge({"call_id": "c1", "agent": "a", "model": "m", "usd": usd, "unpriced": unp, "tokens": 100})
    assert fold_run_state(r_a)["best_score"]["golf"] == 25.0
    cmp_res = compare_runs([r_a, r_b])
    assert cmp_res["unpriced_warning"] is True and cmp_res["budget_indeterminate"] is True
    assert {r["run"]: r["unpriced"] for r in cmp_res["runs"]} == {"cmp_a": 0, "cmp_b": 1}


@pytest.mark.asyncio
async def test_verify_probe_singleflight_merge_tip_and_multi_team_bundle(tmp_path: Path):
    from swarmory.verifier import VerifyResult

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    git_iso = Git(seed_path=seed)
    git_iso.init_store(
        tmp_path / "run_iso_bundle",
        teams=[{"name": "alpha", "branch": "alpha"}, {"name": "beta", "branch": "beta"}],
    )
    bundle_heads = run_git(tmp_path / "run_iso_bundle" / "store.git", "bundle", "list-heads", str(tmp_path / "run_iso_bundle" / "seed.bundle"))
    refs = {ln.split()[1] for ln in bundle_heads.splitlines() if len(ln.split()) == 2}
    assert refs == {"HEAD", "refs/heads/main"} and "refs/heads/alpha" not in refs and "refs/heads/beta" not in refs

    calls: list[str] = []
    gate = asyncio.Event()

    async def fake_verify(_store: Path, sha: str) -> VerifyResult:
        calls.append(sha)
        await gate.wait()
        return VerifyResult(ok=True, reward=453.0, rewards={"bytes": 453.0, "reward": 1.0})

    git_v = Git(seed_path=seed)
    ver = VerifyExtension(live_feedback=True, metric="bytes", better="lower", verify_fn=fake_verify, task_name="swarmory/golf")
    cfg = {
        "run_id": "run-ver-reg",
        "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}],
        "agents": [{"name": "a1", "team": "t1"}],
        "extension": [{"use": "git"}, {"use": "verify", "live_feedback": True, "metric": "bytes", "better": "lower", "task_name": "swarmory/golf"}],
    }
    run_dir = tmp_path / "run_ver_reg"
    with open_rt(run_dir, cfg, [git_v, ver]) as rt:
        rt.bind_service_loop(asyncio.get_running_loop())
        await git_v.on_start(rt)
        await ver.on_start(rt)
        try:
            seed_sha = git_v.seed_sha()
            assert seed_sha is not None
            b1 = run_git(git_v.store_path, "hash-object", "-w", "--stdin", input="x = 2\n")
            t1 = run_git(git_v.store_path, "mktree", input=f"100644 blob {b1}\tapp.py\n")
            c1 = commit_tree(git_v.store_path, t1, [seed_sha], "c1", author="a1")
            b2 = run_git(git_v.store_path, "hash-object", "-w", "--stdin", input="x = 3\n")
            t2 = run_git(git_v.store_path, "mktree", input=f"100644 blob {b2}\tapp.py\n")
            c2 = commit_tree(git_v.store_path, t2, [seed_sha], "c2", author="a1")
            git_v.record_push(rt, "a1", c1, "refs/agents/a1/head")

            # Singleflight: two concurrent _run_verify calls for c1 invoke fake_verify once
            t_a = asyncio.create_task(ver._run_verify(git_v.store_path, c1))
            t_b = asyncio.create_task(ver._run_verify(git_v.store_path, c1))
            await asyncio.sleep(0.02)
            assert calls == [c1]
            gate.set()
            r_a, r_b = await asyncio.gather(t_a, t_b)
            assert r_a.reward == 453.0 and r_b.reward == 453.0 and len(calls) == 1

            # Non-merging probe must not poison st.best["t1"]
            probe = await ver.verify_commit_now(c1, team="t1", branch="t1", by="probe")
            assert probe["merged"] is False and "t1" not in ver._team("t1").best

            # Submit c1 -> on_commit dispatches to grade worker and merges c1
            rt.act("a1", act_bytes("verify.submit", "sub-1", {"commit": c1}))
            await rt.flush_commits()
            assert git_v.branch_tip("t1") == c1
            assert ver._team("t1").best["t1"]["score"] == 453.0

            # A better score cannot replace a conflicting change already on t1.
            git_v.record_push(rt, "a1", c2, "refs/agents/a1/head")
            ver.verify_fn = lambda _s, _sha: VerifyResult(ok=True, reward=300.0, rewards={"bytes": 300.0, "reward": 1.0})
            rt.act("a1", act_bytes("verify.submit", "sub-2", {"commit": c2}))
            await rt.flush_commits()
            res2 = ver._team("t1").verdicts["v2"]
            assert not res2["merged"] and res2["reason"] == "merge_conflict"
            assert git_v.branch_tip("t1") == c1

            await ver.verify_commit_now(c2, team=None, branch="main", by="verify", final=True)
            op_snap = ver.read_state({}, rt.view())
            assert "trunk" in op_snap and op_snap["trunk"]["best"]["main"]["score"] == 300.0
        finally:
            await ver.on_stop(rt, "done")
            await git_v.on_stop(rt, "done")

    (run_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    folded = fold_run_state(run_dir)
    assert "verify" in folded["sections"] and "trunk" in folded["sections"]["verify"]
    assert any(s.get("team") == "t1" and s.get("branch") == "t1" for s in folded["scores"])
    assert any(s.get("team") is None and s.get("branch") == "main" and s.get("final") is True for s in folded["scores"])


@pytest.mark.asyncio
async def test_verify_cmd_forwards_sandbox_kind_and_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarmory.verifier import VerifyResult

    seen: list[dict[str, Any]] = []

    async def _fake_verify_cmd_commit(store_path, tree_sha, cmd, **kw):
        seen.append({"cmd": cmd, **kw})
        return VerifyResult(ok=True, reward=1.0, rewards={"reward": 1.0})

    monkeypatch.setattr("swarmory.extensions.verify.verify_cmd_commit", _fake_verify_cmd_commit)
    seed = make_seed(tmp_path, {"app.py": "x = 1\n"})
    git_ext = Git(seed_path=seed)
    ver_ext = VerifyExtension(live_feedback=True, verify_cmd=["pytest", "-q"])
    cfg = {
        "teams": [{"name": "default", "branch": "main"}],
        "agents": [{"name": "a1", "team": "default"}],
        "sandbox_kind": "docker",
        "sandbox": {"image": "python:3.12-slim"},
    }
    with open_rt(tmp_path / "ver-sb", cfg, [git_ext, ver_ext]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            sha = make_commit(git_ext.store_path, git_ext.branch_tip("main"), {"app.py": b"x = 2\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha)
            rt.act("a1", act_bytes("verify.submit", "s1", {"commit": sha}))
            await rt.flush_commits()
    assert len(seen) == 1 and seen[0]["sandbox_kind"] == "docker" and seen[0]["sandbox_cfg"] == {"image": "python:3.12-slim"}


@pytest.mark.asyncio
async def test_score_is_evidence_and_cannot_bypass_acceptance_or_sync(tmp_path: Path):
    from swarmory.verifier import VerifyResult

    seed = make_seed(tmp_path, {"seed.txt": "base\n"})
    target = tmp_path / "target"
    target.mkdir()
    ws = Git(seed_path=seed)
    review = ReviewExtension(require_review=True)
    verify = VerifyExtension(live_feedback=True, verify_fn=lambda *_: VerifyResult(ok=True, reward=1, rewards={"reward": 1}))
    sync = SyncWorkdirExtension(target_dir=str(target))
    with open_rt(tmp_path / "publish", base_cfg([{"name": "dev"}, {"name": "peer"}]), [ws, review, verify, sync]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            base = ws.seed_sha()
            sha = make_commit(ws.store_path, base, {"candidate.txt": b"candidate"})
            push_commit(rt, ws, "dev", sha)

            def review_as_peer(key, verdict):
                rt.act("peer", act_bytes("review.submit", key, {"commit": sha, "verdict": verdict, "text": key}))

            assert_refusal(rt, "dev", "git.merge", "direct", {}, "review_required")
            submitted = rt.act("dev", act_bytes("verify.submit", "score", {"commit": sha[:8]}))
            await rt.flush_commits()
            verdict = verify.state_for("default").verdicts[submitted.result["attempt"]]
            assert verdict["score"] == 1 and not verdict["merged"] and verdict["reason"] == "review_required"
            review_as_peer("ok", "approve")
            ws.verify_cmd = [sys.executable, "-c", "raise SystemExit(1)"]
            rt.act("dev", act_bytes("verify.submit", "retry", {}))
            await rt.flush_commits()
            assert verify.state_for("default").verdicts["v2"]["reason"] == "verify_failed"

            ws.verify_cmd = None
            direct = rt.act("dev", act_bytes("git.merge", "accepted", {}))
            review_as_peer("withdraw", "request_changes")
            await rt.flush_commits()
            outcome = next(e for e in rt.log.iter_events(after=direct.seq) if e.on == direct.seq)
            assert outcome.kind == "git.merge_failed" and outcome.body["reason"] == "changes_requested"
            assert ws.branch_tip("main") == base
        assert not (target / "candidate.txt").exists()


@pytest.mark.asyncio
async def test_score_checks_the_merged_tip_and_replay_needs_no_checkout(tmp_path: Path):
    from swarmory.gitutil import git_apply_run, git_diff_bytes
    from swarmory.verifier import VerifyResult

    checked = []

    def score(store, sha):
        files = {p for *_, p in ls_tree_entries(store, sha)}
        checked.append(sha)
        value = 0.8 if "merged.txt" in files else 0.9
        return VerifyResult(ok=True, reward=value, rewards={"reward": value})

    ws = Git(seed_path=make_seed(tmp_path, {"seed.txt": "base\n"}))
    verify = VerifyExtension(live_feedback=True, verify_fn=score)
    config = load_design({"kit": "team", "team": [{"name": "red", "branch": "custom"}],
                          "agent": [{"name": "a", "team": "red"}, {"name": "b", "team": "red"}]})
    folder = tmp_path / "run"
    with open_rt(folder, config, [ws, verify]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            base = ws.seed_sha()
            first = make_commit(ws.store_path, base, {"merged.txt": b"caf\xe9\n"})
            second = make_commit(ws.store_path, base, {"candidate.txt": b"works"})
            other = make_commit(ws.store_path, base, {"other.txt": b"new"})
            push_commit(rt, ws, "a", first)
            direct = rt.act("a", act_bytes("git.merge", "merge", {}))
            push_commit(rt, ws, "a", other)
            assert direct.result == {"commit": first, "branch": "custom"}
            await rt.flush_commits()
            assert ws.branch_tip("custom") == first
            for sha in (second, other, second):
                push_commit(rt, ws, "b", sha)
            request = act_bytes("verify.submit", "grade", {})
            ev = rt.act("b", request)
            push_commit(rt, ws, "b", other)
            await rt.flush_commits()
            assert rt.act("b", request) == ev
            assert ev.result == {"commit": second, "branch": "custom", "attempt": "v1"}
            tip = ws.branch_tip("custom")
            assert tip not in (first, second) and checked == [second, tip]
            result = next(e for e in rt.log.iter_events() if e.kind == "verify.score" and e.on == ev.seq)
            assert result.body["merged"] and result.body["commit"] == result.body["tip"] == tip
            assert result.body["score"] == 0.8 and result.body["candidate"] == second

            # The next submission scores 0.9 on its own and 0.8 combined.
            # Only the latter decides the rejection. Keep that tree in the receipt.
            retry = rt.act("b", act_bytes("verify.submit", "grade-other", {}))
            await rt.flush_commits()
            failure = ws.merge_outcome(rt, retry.seq)
            rejected = verify.state_for("red").verdicts["v2"]
            assert failure.kind == "git.merge_failed" and failure.body["rejected_tip"] == checked[-1]
            assert rejected["candidate"] == other and rejected["commit"] == checked[-1] != other
            assert not rejected["merged"] and rejected["score"] == 0.8
            assert rejected["reason"] == "did not beat best score" and ws.branch_tip("custom") == tip

    dest = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(dest)], check=True)
    raw = git_apply_run(folder, dest, branch="custom")
    assert raw == git_diff_bytes(folder, branch="custom") and b"caf\xe9" in raw
    assert (dest / "merged.txt").read_bytes() == b"caf\xe9\n"
    assert (dest / "candidate.txt").read_bytes() == b"works"
    assert not (dest / "other.txt").exists()
    replay = VerifyExtension(live_feedback=True)
    with Runtime(folder, config, extensions=[*load_extensions(config["extension"])[0], replay], read_only=True) as rt:
        assert rt.ext("git").maybe_store_path is None and rt.ext("git").team_branch("red") == "custom"
        assert replay.state_for("red").attempts == verify.state_for("red").attempts
        assert replay.state_for("red").best["custom"]["tip"] == tip


def test_offline_replay_never_loads_external_entry_points_without_opt_in(monkeypatch):
    from importlib.metadata import EntryPoint
    from swarmory.registry import load_extension

    installed = EntryPoint(name="third_party", value="third_party:Extension", group="swarmory.extensions")
    loads = []
    monkeypatch.setattr(EntryPoint, "load", lambda ep: loads.append(ep.name) or TaskBoard)
    entry, registry = {"use": installed.name}, {installed.name: installed}
    with pytest.raises(PermissionError):
        load_extension(entry, registry=registry, trust_external=False)
    assert not loads
    assert isinstance(load_extension(entry, registry=registry, trust_external=True)[0], TaskBoard)
    assert loads == ["third_party"]


@pytest.mark.asyncio
async def test_crash_between_ref_and_receipt_never_exports_unaccepted_work(tmp_path):
    from swarmory.gitutil import git_diff_bytes

    folder = tmp_path / "run"
    cfg = load_design({"kit": "team", "agent": [{"name": "alice"}]})
    with open_rt(folder, cfg, load_extensions(cfg["extension"])[0]) as rt:
        ws = rt.ext("git")
        seed = ws.init_store(folder, teams=cfg["teams"])
        sha = make_commit(ws.store_path, seed, {"file.txt": b"candidate\n"})
        push_commit(rt, ws, "alice", sha)
        request = rt.act("alice", act_bytes("git.merge", "request", {}))
    # Exit inside the publishing process, bypassing all exception handlers and finally blocks.
    child = """
import asyncio, json, os, sys
from swarmory.core import Runtime
from swarmory.registry import load_extensions
cfg = json.loads(sys.argv[2])
rt = Runtime(sys.argv[1], cfg, json.loads(sys.argv[3]), load_extensions(cfg["extension"])[0])
ws = rt.ext("git")
ws.init_store(rt.folder, teams=rt.config["teams"])
ws._emit_merged = lambda *args, **kwargs: os._exit(73)
asyncio.run(ws.merge_commit_async(rt, rt.log.get(int(sys.argv[4]))))
"""
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", child, str(folder),
                                                 json.dumps(cfg), json.dumps(SECRETS), str(request.seq))
    assert await proc.wait() == 73
    assert ws.branch_tip("main") == sha
    assert git_diff_bytes(folder) == b""
    # A later unrecorded push must not become valid evidence, either.
    extra = make_commit(ws.store_path, sha, {"other.txt": b"unrecorded\n"})
    run_git(ws.store_path, "update-ref", "refs/agents/alice/head", extra)
    with open_rt(folder, cfg, load_extensions(cfg["extension"])[0]) as resumed:
        app = create_app(resumed)
        async with app.router.lifespan_context(app):
            rebuilt = resumed.ext("git")
            assert rebuilt._agent_head("alice") == sha and not rebuilt.has_push("alice", extra)
            [outcome] = [e for e in resumed.log.iter_events() if e.kind == "git.merged"]
            assert outcome.on == request.seq and outcome.body["old_tip"] == seed
            assert outcome.body["tip"] == rebuilt.branch_tip("main") == sha
            patch = git_diff_bytes(folder)
            assert b"candidate" in patch and b"unrecorded" not in patch


def test_failed_experiment_reset_restores_every_affected_ref(tmp_path, monkeypatch):
    folder = tmp_path / "run"
    cfg = load_design({"kit": "team", "agent": [{"name": "alice"}, {"name": "bob"}]})
    with open_rt(folder, cfg, load_extensions(cfg["extension"])[0]) as rt:
        ws = rt.ext("git")
        seed = ws.init_store(folder, teams=cfg["teams"])
        one = make_commit(ws.store_path, seed, {"one": b"one"})
        two = make_commit(ws.store_path, seed, {"two": b"two"})
        push_commit(rt, ws, "alice", one)
        push_commit(rt, ws, "bob", two)

        with pytest.raises(ValueError, match="requires a team"):
            ws.reset_branch("main", two, rt=rt, by="test", key="global", reset_agent_heads=True)
        # receive-pack has moved Alice's ref but has not recorded its push yet.
        run_git(ws.store_path, "update-ref", "refs/agents/alice/head", seed)
        with pytest.raises(RuntimeError, match="update-ref"):
            ws.reset_branch("main", two, rt=rt, team="default", by="test", key="race", reset_agent_heads=True)
        assert ws.branch_tip("main") == seed and ws._agent_head("alice") == seed
        run_git(ws.store_path, "update-ref", "refs/agents/alice/head", one)

        def fail(*args, **kwargs):
            raise RuntimeError("could not record reset")

        monkeypatch.setattr(rt, "append", fail)
        with pytest.raises(RuntimeError, match="could not record"):
            ws.reset_branch("main", two, rt=rt, team="default", by="test", key="reset", reset_agent_heads=True)
        assert ws.branch_tip("main") == seed
        assert ws._agent_head("alice") == one and ws._agent_head("bob") == two


def test_team_extensions_can_be_selected_independently(tmp_path):
    from swarmory.guide import generate_guide

    agent = {"name": "ada"}
    cfg = load_design({"kit": "team", "agent": [agent], "extension": [
        {"use": "message-board", "allow_dms": False},
        {"use": "task-board", "enabled": False},
        {"use": "git", "enabled": False},
    ]})
    assert cfg["extension"] == [{"use": "message-board", "allow_dms": False, "channels": False}]
    with open_rt(tmp_path / "chat", cfg, load_extensions(cfg["extension"])[0]) as rt:
        assert rt.ext("git") is None and rt.ext("workspace") is None
        assert rt.ext("message-board") is rt.view().ext("message-board")
        assert rt.ext("task-board") is None
        assert "message-board.send" in rt.action_schemas()
        assert "task-board.open" not in rt.action_schemas() and "git.merge" not in rt.action_schemas()

    cfg = load_design({"agent": [agent], "extension": [
        {"use": "review", "require_review": True}, {"use": "git", "max_tree_files": 17}, {"use": "task-board"},
    ]})
    exts, hashes = load_extensions(cfg["extension"])
    assert set(hashes) == {"git", "review", "task-board"}
    with open_rt(tmp_path / "git", cfg, list(reversed(exts))) as rt:
        ws = rt.view().ext("git")
        assert ws is rt.ext("git") and rt.ext("workspace") is None
        assert rt.ext("task-board") is rt.view().ext("task-board")
        assert ws.max_tree_files == 17 and rt.exts.list.index(ws) < rt.exts.list.index(rt.view().ext("review"))
        guide = generate_guide(agent, extensions=rt.exts.list, view=rt.view(viewer_agent="ada"))
        assert guide.count("## Git") == 1 and "## Tasks" in guide and "## Messaging" not in guide
        assert_refusal(rt, "ada", "git.merge", "no-push", {}, "not_pushed")


def test_team_names_and_empty_boards_survive_event_only_replay(tmp_path):
    cfg = load_design({"kit": "team", "agent": [{"name": "alice"}]})
    with open_rt(tmp_path, cfg, load_extensions(cfg["extension"])[0]) as rt:
        assert set(rt.exts.by_name) == {"message-board", "git"}
        assert {"message-board.send", "git.merge"} <= rt.action_schemas().keys()
        assert "task-board.open" not in rt.action_schemas()
        assert_refusal(rt, "alice", "workspace.land", "old-verb", {}, "unknown_action")
        assert_refusal(rt, "alice", "git.land", "removed-verb", {}, "unknown_action")
        for action in ("channels.send", "issues.open", "workspace.merge"):
            assert rt.ext(action.split(".")[0]) is None
            assert_refusal(rt, "alice", action, action, {}, "unknown_action")
    assert set(fold_run_state(tmp_path)["sections"]) == {"message-board", "git"}


def test_chat_kit_and_channels_disabled(tmp_path):
    cfg = load_design({"kit": "chat", "agent": [{"name": "alice"}, {"name": "bob"}]})
    assert cfg["extension"] == [{"use": "message-board", "allow_dms": True, "channels": False}]
    with open_rt(tmp_path, cfg, load_extensions(cfg["extension"])[0]) as rt:
        assert set(rt.exts.by_name) == {"message-board"}
        assert set(rt.action_schemas()) == {"message-board.send"}
        assert not rt.needs_timer_ticks()
        rt.act("alice", act_bytes("message-board.send", "m1", {"text": "hi @bob"}))
        rt.act("alice", act_bytes("message-board.send", "m2", {"text": "dm"}, to="bob"))
        assert_refusal(rt, "alice", "message-board.send", "m3", {"channel": "secret", "text": "no"}, "channels_disabled")
        assert_refusal(rt, "alice", "message-board.create", "c1", {"name": "eng"}, "unknown_action")


def test_star_topology_pull_delivery_and_findings_board(tmp_path):
    # Star topology restricts worker->worker DMs and isolates worker reads to hub+self; pull suppresses message wakes.
    cfg = load_design({
        "delivery": "pull",
        "extension": [
            {"use": "message-board", "allow_dms": True, "channels": False, "topology": "star", "hub": "lead"},
            {"use": "board"},
        ],
        "agent": [{"name": "lead"}, {"name": "w1"}, {"name": "w2"}],
    })
    assert cfg["midturn_inbox"] is False
    with open_rt(tmp_path / "star", cfg, load_extensions(cfg["extension"])[0]) as rt:
        # Worker cannot DM another worker
        assert_refusal(rt, "w1", "message-board.send", "bad-dm", {"text": "secret"}, "topology_restricted", to="w2")
        # Worker message routes only to self + hub and does not wake under delivery="pull"
        e_w1 = rt.act("w1", act_bytes("message-board.send", "m1", {"text": "report to @lead"}))
        assert rt.woke_count(e_w1.seq) == 0
        assert any(ev["seq"] == e_w1.seq for ev in rt.peek("lead", after=0, limit=50)["events"])
        assert not any(ev["seq"] == e_w1.seq for ev in rt.peek("w2", after=0, limit=50)["events"])
        # Non-hub read_state hides other workers' messages
        w2_snap = rt.ext("message-board").read_state({}, rt.view(viewer_agent="w2"))
        assert not any("report to @lead" in m["text"] for m in w2_snap["channels"]["general"]["recent"])
        # Operator steer still wakes under pull delivery
        e_op = rt.op({"action": "steer", "key": "op1", "to": "w1", "text": "go"})
        assert rt.woke_count(e_op.seq) == 1
        # Findings board stores structured metrics quietly
        e_b = rt.act("w1", act_bytes("board.publish", "b1", {"topic": "b1-dp", "summary": "dp weight 100", "metrics": "cost=2.86e11"}))
        assert rt.woke_count(e_b.seq) == 0
        bsnap = rt.ext("board").read_state({}, rt.view(viewer_agent="lead"))
        assert bsnap["total"] == 1 and bsnap["latest"]["b1-dp"]["metrics"] == "cost=2.86e11"

    # topology=none disables all messaging actions cleanly
    cfg_none = load_design({
        "extension": [{"use": "message-board", "topology": "none"}],
        "agent": [{"name": "a"}, {"name": "b"}],
    })
    with open_rt(tmp_path / "none", cfg_none, load_extensions(cfg_none["extension"])[0]) as rt:
        assert rt.action_schemas("a") == {}
        assert_refusal(rt, "a", "message-board.send", "n1", {"text": "hi"}, "unknown_action")


def test_failed_merge_replay_recovers_initial_tip_without_rewinding_success(tmp_path: Path):
    cfg = load_design({"extension": [{"use": "git"}], "agent": [{"name": "alice"}]})
    seed, accepted, rejected = "a" * 40, "b" * 40, "c" * 40
    failed = {"branch": "main", "by": "alice", "commit": rejected, "tip": seed, "reason": "verify_failed"}
    with open_rt(tmp_path, cfg, [Git()]) as rt:
        rt.append("git", "git.merge_failed", failed, team="default")
        state = fold_run_state(tmp_path)
        assert state["sections"]["git"]["tip"] == seed
        assert state["git_summary"]["tips"] == {"main": seed}
        assert state["git_summary"]["merges"] == 0
        rt.append("git", "git.merged", {"branch": "main", "by": "alice", "commit": accepted,
                                         "old_tip": seed, "tip": accepted}, team="default")
        rt.append("git", "git.merge_failed", failed, team="default")
    state = fold_run_state(tmp_path)
    assert state["sections"]["git"]["tip"] == accepted
    assert state["git_summary"]["tips"] == {"main": accepted}
    assert state["git_summary"]["merges"] == 1


@pytest.mark.asyncio
async def test_reset_restores_export_even_when_returning_to_seed(tmp_path: Path):
    seed = make_seed(tmp_path, {"base": "original"})
    target = make_seed(tmp_path, {"base": "original", "unrelated": "keep"}, "target")
    git = Git(seed_path=seed)
    sync = SyncWorkdirExtension(target_dir=str(target))
    with open_rt(tmp_path / "run", base_cfg(["alice"]), [git, sync]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            original = git.seed_sha()
            sha = make_commit(git.store_path, original, {"base": b"new", "candidate": b"only in trial"})
            push_commit(rt, git, "alice", sha)
            rt.act("alice", act_bytes("git.merge", "accept", {}))
            await rt.flush_commits()
            assert (target / "candidate").exists()
            git.reset_branch("main", original, rt=rt, by="experiment", key="reset")
            await rt.flush_commits()
            assert not (target / "candidate").exists()
            assert git.summary()["tips"] == {"main": original}
            assert git.last_push("default") is None
            assert fold_run_state(tmp_path / "run")["git_summary"]["tips"] == {"main": original}
        assert (target / "base").read_text() == "original"
        assert (target / "unrelated").read_text() == "keep"


def test_custom_branch_and_board_settings_survive_event_only_replay(tmp_path: Path):
    cfg = load_design({"kit": "team", "team": [{"name": "red", "branch": "dev"}],
                       "extension": [{"use": "message-board", "allow_dms": True}],
                       "agent": [{"name": "alice", "team": "red"}]})
    with open_rt(tmp_path, cfg, load_extensions(cfg["extension"])[0]) as rt:
        rt.append("git", "git.merged", {"branch": "dev", "by": "alice", "commit": "a" * 40,
                                         "old_tip": "b" * 40, "tip": "a" * 40}, team="red")
        live = rt.ext("git").read_state({}, rt.view())
        board = rt.ext("message-board").read_state({}, rt.view())
    assert not (tmp_path / "config.json").exists()
    replayed = fold_run_state(tmp_path)
    assert replayed["sections"]["git"] == live
    assert replayed["git_summary"]["tips"] == {"dev": "a" * 40}
    assert replayed["sections"]["message-board"] == board


def test_action_owner_refusal_precedes_dependent_checks(tmp_path: Path):
    from swarmory.core import BaseExtension

    class Jobs(BaseExtension):
        name = "jobs"
        actions = {"start": {}}

        def check_action(self, act, view):
            return Refusal("bad_state", "missing input")

    class Policy(BaseExtension):
        name = "policy"

        def check_action(self, act, view):
            pytest.fail("the action owner already refused this request")

    with open_rt(tmp_path, base_cfg(["alice"]), [Policy(), Jobs()]) as rt:
        assert_refusal(rt, "alice", "jobs.start", "submit", {}, "bad_state")


@pytest.mark.asyncio
async def test_agent_mcp_false_filters_round_trip(tmp_path: Path):
    from swarmory.agent_mcp import AgentMCPServer
    from swarmory.client import AgentClient

    with open_rt(tmp_path, base_cfg(["alice"]), [TaskBoard()]) as rt:
        server, task, url = await _start_local_uvicorn(create_app(rt))
        try:
            client = AgentMCPServer(AgentClient(url, rt.agent_token("alice"), "alice"))
            rt.act("alice", act_bytes("task-board.open", "post", {"title": "one", "body": "detail"}))
            rt.act("alice", act_bytes("task-board.claim_next", "take", {}))

            async def read(**params):
                return await asyncio.to_thread(client.call_tool, "swarmory_read", {"view": "task-board", "params": params})

            assert (await read(ready_only=False, compact=False))["issues"][0]["body"] == "detail"
            assert (await read(ready_only=True))["issues"] == []
            assert (await read(ready_only="0"))["issues"] == (await read())["issues"]
        finally:
            server.should_exit = True
            await task


@pytest.mark.asyncio
async def test_verified_only_publication_preserves_review_and_read_only_roles(tmp_path: Path):
    from swarmory.guide import generate_guide
    from swarmory.verifier import VerifyResult

    git = Git(seed_path=make_seed(tmp_path, {"x": "base"}))
    verify = VerifyExtension(live_feedback=True, verify_fn=lambda *_: VerifyResult(ok=True, reward=1, rewards={"reward": 1}))
    cfg = base_cfg([{"name": "dev", "actions": ["verify.submit"]}, {"name": "peer", "git_access": "read"}])
    exts = [git, ReviewExtension(require_review=True), verify, SyncWorkdirExtension(target_dir=str(tmp_path / "target"))]
    with open_rt(tmp_path / "run", cfg, exts) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert set(rt.action_schemas("dev")) == {"verify.submit"}
            assert "verify.submit" not in rt.action_schemas("peer")
            for name in ("dev", "peer"):
                guide = generate_guide(rt.agents[name], extensions=exts)
                assert "git.merge`" not in guide
                assert ("verify.submit" in guide) == (name == "dev")
            sha = make_commit(git.store_path, git.seed_sha(), {"x": b"new"})
            push_commit(rt, git, "dev", sha)
            assert_refusal(rt, "peer", "verify.submit", "forbidden", {}, "unauthorized_action")
            assert_refusal(rt, "dev", "git.merge", "direct", {}, "unauthorized_action")
            rt.act("dev", act_bytes("verify.submit", "early", {}))
            await rt.flush_commits()
            assert verify.state_for("default").verdicts["v1"]["reason"] == "review_required"
            rt.act("peer", act_bytes("review.submit", "approval", {"commit": sha, "verdict": "approve", "text": "ok"}))
            rt.act("dev", act_bytes("verify.submit", "approved", {}))
            await rt.flush_commits()
            assert verify.state_for("default").verdicts["v2"]["merged"]
            assert git.branch_tip("main") == sha
            assert (tmp_path / "target" / "x").read_text() == "new"
            state = verify.state_for("default")
            best = dict(state.best["main"])
            rt.act("dev", act_bytes("verify.submit", "same-sha", {}))
            await rt.flush_commits()
            assert not state.verdicts["v3"]["merged"]
            git.reset_branch("main", git.seed_sha(), rt=rt, by="test", key="back")
            assert "main" not in state.best
            git.reset_branch("main", sha, rt=rt, by="test", key="restore")
            assert state.best["main"] == best


@pytest.mark.asyncio
async def test_removed_agent_cannot_publish_pending_merge(tmp_path: Path):
    git = Git(seed_path=make_seed(tmp_path, {"x": "base"}))
    with open_rt(tmp_path / "run", base_cfg(["dev"]), [git]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            sha = make_commit(git.store_path, git.seed_sha(), {"x": b"new"})
            push_commit(rt, git, "dev", sha)
            pending = rt.act("dev", act_bytes("git.merge", "pending", {}))
            rt.append("op", "op.remove", {"agent": "dev"}, team="default")
            await rt.flush_commits()
            assert git.merge_outcome(rt, pending.seq).body["reason"] == "agent_removed"
            assert git.branch_tip("main") == git.seed_sha()


def test_action_namespace_belongs_to_its_extension(tmp_path: Path):
    from swarmory.core import BaseExtension
    from swarmory.core.extensions import ExtensionHost

    class Jobs(BaseExtension):
        name = "jobs"
        actions = {"git.merge": {}}

    with pytest.raises(ValueError, match="action"):
        ExtensionHost([Jobs()])
    with pytest.raises(ValueError, match="extension name"):
        ExtensionHost([type("Reserved", (BaseExtension,), {"name": "sys"})()])


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [True, False])
async def test_restart_recovers_deciding_tree_and_missing_export(tmp_path: Path, merged: bool):
    from swarmory.verifier import VerifyResult

    folder, target = tmp_path / "run", tmp_path / "export"
    seed = make_seed(tmp_path, {"base": "original"})
    cfg = base_cfg(["writer"])
    git = Git(seed_path=seed)
    with open_rt(folder, cfg, [git, VerifyExtension(live_feedback=True), SyncWorkdirExtension(str(target))]) as rt:
        original = git.init_store(folder, teams=cfg["teams"])
        candidate = make_commit(git.store_path, original, {"fix": b"yes"})
        combined = make_commit(git.store_path, candidate, {"other": b"other"})
        push_commit(rt, git, "writer", candidate)
        request = rt.act("writer", act_bytes("verify.submit", "request", {}))
        if merged:
            git._emit_merged(rt, "main", candidate, combined, original, "writer", key=f"#merge:{request.seq}",
                             on=request.seq, team="default")
        else:
            git._emit_merge_failed(rt, request, "main", candidate, original, "declined", rejected_tip=combined)

    checked = []

    def unavailable(store, sha):
        checked.append(sha)
        return VerifyResult(ok=False, reward=None, rewards={}, error="offline")

    verify = VerifyExtension(live_feedback=True, verify_fn=unavailable)
    sync = SyncWorkdirExtension(str(target))
    with open_rt(folder, cfg, [Git(seed_path=seed), verify, sync]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert checked == [combined]
            grade = verify.state_for("default").verdicts["v1"]
            assert grade["merged"] == merged and grade["state"] == "error" and grade["score"] is None
            assert grade["commit"] == combined and grade["candidate"] == candidate
            assert not verify.state_for("default").best
            if not merged:
                assert grade["tip"] is None and not (target / "other").exists()
                return
            assert grade["tip"] == combined and (target / "other").read_bytes() == b"other"
            [receipt] = [e for e in rt.log.iter_events() if e.kind == "git.merged"]
            rt.ext("git").reset_branch("main", original, rt=rt, by="test", key="reset")
            await rt.flush_commits()
            await sync.on_commit([receipt], rt)
            assert not (target / "other").exists() and not (target / "fix").exists()


@pytest.mark.asyncio
async def test_failed_merge_retry_discards_speculative_grade(tmp_path: Path, monkeypatch):
    from swarmory.verifier import VerifyResult

    seen = []

    def score(store, sha):
        seen.append(sha)
        return VerifyResult(ok=True, reward=1, rewards={"reward": 1})

    git = Git(seed_path=make_seed(tmp_path, {"base": "original"}))
    verify = VerifyExtension(live_feedback=True, verify_fn=score)
    with open_rt(tmp_path / "run", base_cfg(["writer"]), [git, verify]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            original = git.seed_sha()
            candidate = make_commit(git.store_path, original, {"fix": b"yes"})
            combined = make_commit(git.store_path, candidate, {"other": b"other"})
            push_commit(rt, git, "writer", candidate)
            attempts = iter([("ready", (original, None, combined)), ("failed", (original, "merge_conflict", []))])
            monkeypatch.setattr(git, "_prepare_merge", lambda *args: next(attempts))
            monkeypatch.setattr(git, "_publish", lambda *args: None)
            rt.act("writer", act_bytes("verify.submit", "request", {}))
            await rt.flush_commits()
            assert seen == [candidate, combined]
            grade = verify.state_for("default").verdicts["v1"]
            assert grade["reason"] == "merge_conflict" and grade["commit"] == candidate
            assert not grade["merged"] and not grade.get("tip")
            assert ("main", combined) not in verify.state_for("default").published_scores

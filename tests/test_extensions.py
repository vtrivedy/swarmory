from __future__ import annotations

import asyncio, contextlib, json, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

import httpx, pytest, uvicorn

from swarmory.config import load_design
from swarmory.core import Act, Refusal, Runtime
from swarmory.extensions import (
    ChannelsExtension, ComputeExtension, GitExtension, IsolateExtension,
    IssuesExtension, JobsExtension, UIExtension,
    StaggerExtension, StallExtension, WakeExtension, WinddownExtension,
)
from swarmory.extensions.git import build_tree, commit_tree, ls_tree_entries, run_git
from swarmory.extensions.jobs import _run_local_cmd, build_harbor_job_config, validate_harbor_task_dir
from swarmory.reader import fold_run_state
from swarmory.registry import load_extensions
from swarmory.server import create_app
from swarmory.viewer.server import ViewerState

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


def push_commit(rt: Runtime, git_ext: GitExtension, agent: str, sha: str) -> None:
    ref = f"refs/agents/{agent}/head"
    run_git(git_ext.store_path, "update-ref", ref, sha)
    git_ext.record_push(rt, agent, sha, ref, nbytes=128)


def make_seed(tmp_path: Path, files: dict[str, str], name: str = "seed") -> Path:
    seed = tmp_path / name
    for rel, content in files.items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return seed


def base_cfg(agents: list[str] | list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"teams": [{"name": "default", "branch": "main"}], "agents": [{"name": a} if isinstance(a, str) else a for a in agents], **extra}


@pytest.mark.asyncio
async def test_chat_kit_channels_and_issues_without_git(tmp_path: Path):
    design = load_design({"kit": "message-board", "extension": [{"use": "git", "enabled": False}], "team": [{"name": "default", "branch": "main"}], "agent": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}], "budget": {"usd": 10.0, "ticks": 10}})
    with open_rt(tmp_path / "chat-run", design, load_extensions(design["extension"])[0]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert not (rt.folder / "store.git").exists() and not (rt.folder / "task.toml").exists()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ah, bh = {"Authorization": f"Bearer {rt.agent_token('alice')}"}, {"Authorization": f"Bearer {rt.agent_token('bob')}"}
                assert (await client.post("/act", headers=ah, content=act_bytes("channels.send", "k1", {"text": "FYI"}))).json()["woke_count"] == 0
                assert (await client.post("/act", headers=ah, content=act_bytes("channels.send", "k2", {"channel": "general", "text": "ping @bob"}))).json()["woke_count"] == 1
                assert (await client.post("/act", headers=ah, content=act_bytes("channels.send", "k3", {"channel": "general", "text": "@all sync"}))).json()["woke_count"] == 2
                assert (await client.post("/act", headers=ah, content=act_bytes("issues.open", "k4", {"title": "Draft", "tags": ["w"]}))).status_code == 200
                assert (await client.post("/act", headers=bh, content=act_bytes("issues.claim_next", "k5", {"tags": ["w"]}))).status_code == 200
                assert (await client.get("/state/issues", headers=bh)).json()["counts"]["claimed"] == 1
                sections = (await client.get("/state/overview", headers=ah)).json()["sections"]
                assert {"channels", "issues", "ui"}.issubset(sections) and "git" not in sections and "verify" not in sections


def test_channels_threads_custom_history_and_dm_privacy(tmp_path: Path):
    ch_ext = ChannelsExtension(history_limit=5, allow_dms=True)
    with open_rt(tmp_path / "ch-run", base_cfg(["alice", "bob", "carol"]), [ch_ext]) as rt:
        assert rt.woke_count(rt.act("alice", act_bytes("channels.send", "m1", {"channel": "general", "text": "start", "thread_id": "t-1"})).seq) == 0
        assert rt.woke_count(rt.act("bob", act_bytes("channels.send", "m2", {"channel": "general", "text": "reply", "thread_id": "t-1"})).seq) == 1

        rt.act("alice", act_bytes("channels.create", "c1", {"name": "eng", "about": "Eng"}))
        assert_refusal(rt, "carol", "channels.send", "bad", {"channel": "eng", "text": "nope"}, "not_member")
        assert_refusal(rt, "alice", "channels.send", "bad-th", {"channel": "eng", "text": "x", "thread_id": "t-1"})

        for i in range(8):
            rt.act("alice", act_bytes("channels.send", f"eng-{i}", {"channel": "eng", "text": f"msg {i}"}))
        rt.act("carol", act_bytes("channels.join", "j1", {"channel": "eng"}))
        snap = ch_ext.read_state({"channel": "eng"}, rt.view(viewer_agent="carol"))
        assert snap["found"] is True and snap["total_messages"] == 8 and [m["text"] for m in snap["messages"]] == [f"msg {i}" for i in range(3, 8)]
        assert snap["has_more"] is True and snap["next_before"] == snap["messages"][0]["seq"]

        older = ch_ext.read_state({"channel": "eng", "before": snap["next_before"]}, rt.view(viewer_agent="carol"))
        assert older["has_more"] is False and older["next_before"] is None
        assert [m["text"] for m in older["messages"]] == ["msg 0", "msg 1", "msg 2"]

        e_dm = rt.act("alice", act_bytes("channels.send", "dm-1", {"text": "secret dm", "thread_id": "dm-th"}, to="bob"))
        assert rt.woke_count(e_dm.seq) == 1
        assert any(ev["body"].get("text") == "secret dm" for ev in rt.deliver("bob", after=0, limit=100)["events"])
        assert not any(ev["body"].get("text") == "secret dm" for ev in rt.deliver("carol", after=0, limit=100)["events"])
        assert ch_ext.read_state({"thread_id": "dm-th"}, rt.view(viewer_agent="carol"))["found"] is False
        assert "secret dm" not in json.dumps(ch_ext.read_state({}, rt.view(viewer_agent="carol")))


def test_channels_ban_dms_quiet_create_invite_and_thread_scroll(tmp_path: Path):
    from swarmory.guide import generate_guide

    ch_ext = ChannelsExtension(history_limit=3)
    assert ch_ext.allow_dms is False
    cfg = base_cfg(["alice", "bob", "carol"])
    with open_rt(tmp_path / "ch-nodm", cfg, [ch_ext]) as rt:
        # Private DMs are banned by default; guide reflects this
        assert_refusal(rt, "alice", "channels.send", "dm-no", {"text": "psst"}, "dms_disabled", to="bob")
        guide = generate_guide(cfg["agents"][0], extensions=[ch_ext], view=rt.view(viewer_agent="alice"))
        assert "No private DMs" in guide and "Private 1-to-1 DMs" not in guide and "channels.invite" in guide

        # Creating a channel with --members is quiet (wokes nobody) and enrolls bob immediately
        assert_refusal(rt, "alice", "channels.create", "c-bad", {"name": "eng", "members": ["ghost"]}, "not_found")
        e_create = rt.act("alice", act_bytes("channels.create", "c1", {"name": "eng", "about": "Eng", "members": ["bob"]}))
        assert rt.woke_count(e_create.seq) == 0

        # First message in #eng wakes only bob (not carol)
        e_msg = rt.act("alice", act_bytes("channels.send", "m1", {"channel": "eng", "text": "kickoff", "thread_id": "th1"}))
        assert rt.woke_count(e_msg.seq) == 1
        assert rt._wake_targets[e_msg.seq][1] == {"bob"}

        # Non-member cannot invite; member invite is quiet and adds carol
        assert_refusal(rt, "carol", "channels.invite", "inv-bad", {"channel": "eng", "members": ["carol"]}, "not_member")
        assert_refusal(rt, "alice", "channels.invite", "inv-empty", {"channel": "eng", "members": []}, "bad_schema")
        assert_refusal(rt, "alice", "channels.invite", "inv-ghost", {"channel": "eng", "members": ["ghost"]}, "not_found")
        e_inv = rt.act("alice", act_bytes("channels.invite", "inv-1", {"channel": "eng", "members": ["carol"]}))
        assert rt.woke_count(e_inv.seq) == 0

        # Now carol is a member, wakes on sends, and can post directly; leave/join stay quiet
        e_msg2 = rt.act("bob", act_bytes("channels.send", "m2", {"channel": "eng", "text": "welcome", "thread_id": "th1"}))
        assert rt._wake_targets[e_msg2.seq][1] == {"alice", "carol"}
        assert rt.woke_count(rt.act("carol", act_bytes("channels.leave", "lv1", {"channel": "eng"})).seq) == 0
        assert rt.woke_count(rt.act("carol", act_bytes("channels.join", "jn1", {"channel": "eng"})).seq) == 0

        # Thread scrolling with --before works cleanly past history_limit=3
        for i in range(3, 7):
            rt.act("carol", act_bytes("channels.send", f"m{i}", {"channel": "eng", "text": f"t-{i}", "thread_id": "th1"}))
        p1 = ch_ext.read_state({"thread_id": "th1"}, rt.view(viewer_agent="alice"))
        assert p1["found"] is True and p1["count"] == 6 and p1["has_more"] is True
        assert [m["text"] for m in p1["messages"]] == ["t-4", "t-5", "t-6"]
        p2 = ch_ext.read_state({"thread_id": "th1", "before": p1["next_before"]}, rt.view(viewer_agent="alice"))
        assert p2["has_more"] is False and p2["next_before"] is None
        assert [m["text"] for m in p2["messages"]] == ["kickoff", "welcome", "t-3"]


def test_issues_concurrency_dag_and_leases(tmp_path: Path):
    agents = [{"name": f"worker-{i}", "team": "default"} for i in range(25)]
    issues_ext = IssuesExtension(lease_seconds=0.06)
    with open_rt(tmp_path / "issues-run", base_cfg(agents), [issues_ext]) as rt:
        for i in range(8):
            rt.act("worker-0", act_bytes("issues.open", f"o-{i}", {"title": f"Task {i}", "tags": ["core"], "priority": i}))
        rt.act("worker-0", act_bytes("issues.open", "o-dep", {"title": "Final", "tags": ["core"], "needs": ["i1", "i2"]}))
        assert_refusal(rt, "worker-0", "issues.claim", "c-blk", {"id": "i9"}, "blocked")

        def race(idx: int) -> tuple[str | None, str | None]:
            try:
                ev = rt.act(f"worker-{idx}", act_bytes("issues.claim_next", f"r-{idx}", {"tags": ["core"]}))
                return issues_ext.claimed_issue_for_seq(ev.seq, "default"), None
            except Refusal as ref:
                return None, ref.kind

        with ThreadPoolExecutor(max_workers=25) as pool:
            results = list(pool.map(race, range(25)))
        winners, losers = [i for i, _ in results if i], [e for i, e in results if not i]
        assert len(winners) == 8 and set(winners) == {f"i{n}" for n in range(1, 9)} and losers == ["no_ready_issue"] * 17

        rt.act("worker-0", act_bytes("issues.close", "cl-1", {"id": "i1"}))
        assert_refusal(rt, "worker-0", "issues.claim", "c-blk2", {"id": "i9"}, "blocked")
        rt.act("worker-0", act_bytes("issues.close", "cl-2", {"id": "i2"}))
        assert any(e.kind == "issues.unblocked" and "i9" in e.body["unblocked"] for e in rt.log.iter_events())

        rt.act("worker-0", act_bytes("issues.reopen", "ro-2", {"id": "i2"}))
        assert_refusal(rt, "worker-0", "issues.claim", "c-blk3", {"id": "i9"}, "blocked")
        rt.act("worker-0", act_bytes("issues.close", "cl-2b", {"id": "i2"}))

        rt.act("worker-1", act_bytes("issues.claim", "c-i9", {"id": "i9"}))
        time.sleep(0.03)
        rt.heartbeat("worker-1")
        assert_refusal(rt, "worker-2", "issues.claim", "steal", {"id": "i9"}, "already_claimed")

        time.sleep(0.09)
        rt.step_tick()
        assert any(e.kind == "issues.lease_expired" and e.body["id"] == "i9" and e.body["previous_assignee"] == "worker-1" for e in rt.log.iter_events())

        rt.act("worker-2", act_bytes("issues.claim", "c-i9-w2", {"id": "i9"}))
        rt.op({"action": "remove", "key": "rm-w2", "agent": "worker-2"})
        iss9 = next(i for i in issues_ext.read_state({}, rt.view())["issues"] if i["id"] == "i9")
        assert iss9["assignee"] is None and iss9["ready"] is True


@pytest.mark.asyncio
async def test_code_kit_git_land_conflict_review_and_guards(tmp_path: Path):
    seed_dir = make_seed(tmp_path, {"README.md": "hello\n", "shared.txt": "line1\nline2\n"})
    design = load_design({"kit": "message-board", "extension": [{"use": "review", "require_review": False}], "team": [{"name": "default", "branch": "main"}], "agent": [{"name": "alice"}, {"name": "bob"}]})
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    git_ext, review_ext = next(e for e in exts if e.name == "git"), next(e for e in exts if e.name == "review")

    with open_rt(tmp_path / "code-run", design, exts) as rt:
        async def land_new(agent: str, parent: str, updates: dict[str, bytes], key: str, *, mode: str = "100644") -> str:
            sha = make_commit(git_ext.store_path, parent, updates, mode=mode, author=agent)
            push_commit(rt, git_ext, agent, sha)
            rt.act(agent, act_bytes("git.land", key, {"commit": sha}))
            await git_ext.drain()
            return sha

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(rt), host="127.0.0.1", port=port, log_level="error"))
        srv_task = asyncio.create_task(server.serve())
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.03)
            assert server.started

            work = tmp_path / "alice-clone"
            git_url = f"http://alice:{rt.agent_token('alice')}@127.0.0.1:{port}/git"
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

            # max_push_bytes=0 disables push size cap (must not reject with HTTP 413)
            git_ext.max_push_bytes = 0
            (work / "zero_cap.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run([*gcfg, "add", "zero_cap.txt"], check=True)
            subprocess.run([*gcfg, "commit", "-q", "-m", "zero cap"], check=True)
            assert (await asyncio.to_thread(subprocess.run, ["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/agents/alice/head"], capture_output=True)).returncode == 0

            base_tip = git_ext.branch_tip("main")
            assert base_tip is not None
            assert_refusal(rt, "bob", "git.land", "l-unp", {"commit": make_commit(git_ext.store_path, base_tip, {"x.txt": b"x\n"}, author="bob")}, "not_pushed")

            rt.act("alice", act_bytes("git.land", "l-a", {"commit": sha_a}))
            await git_ext.drain()
            assert git_ext.branch_tip("main") == sha_a

            await land_new("bob", base_tip, {"bob.txt": b"from bob\n"}, "l-b")
            tip_b = git_ext.branch_tip("main")
            assert tip_b not in (base_tip, sha_a) and {"README.md", "shared.txt", "alice.txt", "bob.txt"}.issubset({p for _, _, _, p in ls_tree_entries(git_ext.store_path, f"{tip_b}^{{tree}}")})

            sha_c1 = await land_new("alice", tip_b, {"shared.txt": b"alice-v\nline2\n"}, "l-c1")
            await land_new("bob", tip_b, {"shared.txt": b"bob-v\nline2\n"}, "l-c2")
            assert git_ext.branch_tip("main") == sha_c1 and any(e.kind == "git.conflict" and "shared.txt" in e.body.get("conflicts", []) for e in rt.log.iter_events())

            await land_new("alice", sha_c1, {"evil": b"/etc/passwd"}, "l-sym", mode="120000")
            assert git_ext.branch_tip("main") == sha_c1 and any(e.kind == "git.conflict" and "disallowed_mode" in str(e.body.get("reason", "")) for e in rt.log.iter_events())

            await land_new("alice", sha_c1, {"readme.md": b"clash\n"}, "l-col")
            assert git_ext.branch_tip("main") == sha_c1 and any(e.kind == "git.conflict" and "path_collision" in str(e.body.get("reason", "")) for e in rt.log.iter_events())

            review_ext.require_review = True
            sha_r1 = make_commit(git_ext.store_path, sha_c1, {"rev.txt": b"v1\n"}, author="alice")
            push_commit(rt, git_ext, "alice", sha_r1)
            assert_refusal(rt, "alice", "git.land", "l-r0", {}, "review_required", status=403)
            assert_refusal(rt, "alice", "review.submit", "self", {"commit": sha_r1, "verdict": "approve", "text": "lgtm"}, "self_review")
            rt.act("bob", act_bytes("review.submit", "rc", {"commit": sha_r1, "verdict": "request_changes", "text": "fix"}))
            assert_refusal(rt, "alice", "git.land", "l-r1", {"commit": sha_r1}, "changes_requested")

            rt.act("bob", act_bytes("review.submit", "ok", {"commit": sha_r1, "verdict": "approve", "text": "ok"}))
            sha_r2 = make_commit(git_ext.store_path, sha_c1, {"rev.txt": b"unreviewed\n"}, author="alice")
            rt.act("alice", act_bytes("git.land", "l-r2", {"commit": "HEAD"}))
            push_commit(rt, git_ext, "alice", sha_r2)
            await git_ext.drain()
            assert git_ext.branch_tip("main") == sha_r1

            review_ext.require_review = False
            git_ext.verify_cmd = [sys.executable, "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('ok.flag').exists() else 1)"]
            await land_new("alice", sha_r1, {"no.flag": b"1"}, "l-vf")
            assert git_ext.branch_tip("main") == sha_r1
            sha_vp = await land_new("alice", sha_r1, {"ok.flag": b"1"}, "l-vp")
            assert git_ext.branch_tip("main") == sha_vp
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
    git1, jobs1 = GitExtension(seed_path=seed_dir), JobsExtension(max_concurrent_swarm=2, max_concurrent_per_agent=1, runner_fn=runner)
    with open_rt(run_dir, cfg, [git1, jobs1]) as rt1:
        app1 = create_app(rt1)
        async with app1.router.lifespan_context(app1):
            loop_ref["loop"] = asyncio.get_running_loop()
            assert_refusal(rt1, "alice", "jobs.run", "bad-cmd", {"path": "t", "cmd": ["env"]}, status=403)
            push_commit(rt1, git1, "alice", make_commit(git1.store_path, git1.branch_tip("main"), {"t/ver.txt": b"alice-pin\n"}, author="alice"))

            rt1.act("alice", act_bytes("jobs.run", "j1", {"path": "t", "harbor_agent": "oracle"}))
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
    with open_rt(run_dir, cfg, [GitExtension(seed_path=seed_dir), jobs2]) as rt2:
        app2 = create_app(rt2)
        async with app2.router.lifespan_context(app2):
            await jobs2.drain()
            assert replayed == []

    jobs_c = JobsExtension(allow_cmd=True)
    with open_rt(tmp_path / "jobs-cancel", base_cfg(["alice"], seed_path=str(seed_dir)), [GitExtension(seed_path=seed_dir), jobs_c]) as rt_c:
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
    from swarmory.extensions.verify import VerifyExtension
    from swarmory.verifier import VerifyResult

    assert VerifyExtension().actions == {}
    seed_dir = make_seed(tmp_path, {"sol.py": "VALUE = 1\n"})
    design = load_design({
        "kit": "message-board",
        "isolate": True,
        "no_web": True,
        "team": [{"name": "team_a", "branch": "team_a"}, {"name": "team_b", "branch": "team_b"}],
        "agent": [{"name": "a1", "team": "team_a"}, {"name": "b1", "team": "team_b"}],
        "extension": [{"use": "verify"}],
    })
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    git_ext, verify_ext = (next(e for e in exts if e.name == n) for n in ("git", "verify"))
    assert verify_ext.live_feedback is False and verify_ext.actions == {}

    def fake_verify(store: Path, commit_sha: str) -> VerifyResult:
        val = float(int(run_git(store, "show", f"{commit_sha}:sol.py").split("=")[1].strip()))
        sc = 1.0 if val >= 50 else 0.25
        return VerifyResult(ok=(sc >= 1.0), reward=sc, rewards={"reward": sc}, stdout="SECRET_TEST_STDOUT")

    verify_ext.verify_fn = fake_verify
    verify_ext.task_name = "bench-private"
    run_dir = tmp_path / "verify-priv"
    with open_rt(run_dir, design, exts) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            # Private mode exposes no verify.submit action
            with pytest.raises(Refusal):
                rt.act("a1", act_bytes("verify.submit", "s-bad", {}))

            # team_a lands its commit; team_b only pushes without landing (tests on_stop pushed fallback)
            sha_a = make_commit(git_ext.store_path, git_ext.branch_tip("team_a"), {"sol.py": b"VALUE = 80\n"}, author="a1")
            sha_b = make_commit(git_ext.store_path, git_ext.branch_tip("team_b"), {"sol.py": b"VALUE = 10\n"}, author="b1")
            push_commit(rt, git_ext, "a1", sha_a)
            push_commit(rt, git_ext, "b1", sha_b)
            rt.act("a1", act_bytes("git.land", "l-a", {"commit": sha_a}))
            await git_ext.drain()
            assert git_ext.branch_tip("team_a") == sha_a

            # Mid-run private verify_commit_now must redact agent snapshot and omit event_topics rows
            await verify_ext.verify_commit_now(sha_b, team="team_b", branch="team_b", by="verify", private=True, key="mid-b")
            assert verify_ext.read_state({}, rt.view(viewer_agent="a1")) == {"mode": "private"}
            assert verify_ext.read_state({}, rt.view(viewer_agent="b1")) == {"mode": "private"}
            assert not any(e["kind"] == "verify.score" for e in rt.deliver("b1", after=0, limit=100)["events"])

        # After lifespan exit, on_stop graded both team_a (landed tip) and team_b (pushed fallback)
        scores = [e for e in rt.log.iter_events() if e.kind == "verify.score"]
        finals = {e.team: e.body for e in scores if e.body.get("final")}
        assert finals["team_a"]["score"] == 1.0 and finals["team_a"]["ok"] is True and finals["team_a"]["commit"] == sha_a
        assert finals["team_b"]["score"] == 0.25 and finals["team_b"]["ok"] is False and finals["team_b"]["commit"] == sha_b
        assert all("SECRET_TEST_STDOUT" not in json.dumps(e.body) for e in scores)

        # Every private verify.score has zero event_topics rows
        seqs = [e.seq for e in scores]
        topic_count = rt.log.conn.execute(
            f"SELECT COUNT(*) FROM event_topics WHERE event_seq IN ({','.join('?' for _ in seqs)})",
            seqs,
        ).fetchone()[0]
        assert topic_count == 0

        # Operator snapshot sees scores; agent snapshot remains redacted
        op_snap = verify_ext.read_state({}, rt.view())
        assert op_snap["mode"] == "private" and op_snap["teams"]["team_a"]["best"]["team_a"]["score"] == 1.0
        assert verify_ext.read_state({}, rt.view(viewer_agent="a1")) == {"mode": "private"}

    # Replay restores operator view while preserving agent redaction
    exts2 = load_extensions(design["extension"])[0]
    v2 = next(e for e in exts2 if e.name == "verify")
    with open_rt(run_dir, design, exts2) as rt2:
        assert v2.read_state({}, rt2.view(viewer_agent="a1")) == {"mode": "private"}
        assert v2.read_state({}, rt2.view())["teams"]["team_a"]["best"]["team_a"]["score"] == 1.0


@pytest.mark.asyncio
async def test_verify_live_feedback_frozen_better_isolate_and_replay(tmp_path: Path):
    from swarmory.verifier import VerifyResult

    seed_dir = make_seed(tmp_path, {"sol.py": "x = 1234567890\n", "frozen.txt": "keep\n"})
    design = load_design({
        "kit": "message-board",
        "isolate": True,
        "no_web": True,
        "tick": {"driver": "lockstep", "interval_seconds": 30},
        "team": [{"name": "team_a", "branch": "team_a"}, {"name": "team_b", "branch": "team_b"}],
        "agent": [{"name": "a1", "team": "team_a"}, {"name": "a2", "team": "team_a"}, {"name": "b1", "team": "team_b"}],
        "extension": [
            {"use": "verify", "live_feedback": True, "metric": "bytes", "better": "lower", "frozen": ["frozen.txt"], "task_name": "golf"},
        ],
    })
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    git_ext, verify_ext, iso_ext = (next(e for e in exts if e.name == n) for n in ("git", "verify", "isolate"))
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
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert git_ext.isolated is True and (rt.folder / "views" / "team_a.git").is_dir() and (rt.folder / "views" / "team_b.git").is_dir()
            rt.act("a1", act_bytes("issues.open", "oa1", {"title": "A plan"}))
            rt.act("b1", act_bytes("issues.open", "ob1", {"title": "B plan"}))
            rt.act("a1", act_bytes("channels.send", "ca1", {"channel": "general", "text": "A secret"}))
            rt.act("b1", act_bytes("channels.send", "cb1", {"channel": "general", "text": "B secret"}))

            assert assert_refusal(rt, "a1", "channels.send", "x1", {"text": "leak"}, to="b1").kind == assert_refusal(rt, "a1", "channels.send", "x2", {"text": "leak"}, to="no_such_agent").kind
            assert iso_ext.check_action(Act("a1", "channels.send", "a.channels.send", "k", "b1", None, "team_a", {"text": "x"}), rt.view(viewer_agent="a1")).kind == "cross_team_blocked"

            view_a = rt.view(viewer_agent="a1")
            for ext in exts:
                dumped = json.dumps(ext.read_state({}, view_a))
                assert "B secret" not in dumped and "B plan" not in dumped
                if getattr(ext, "team_scoped", False):
                    with pytest.raises(PermissionError):
                        ext.read_state({"team": "team_b"}, view_a)
            with pytest.raises(PermissionError):
                view_a.ext_state("verify", team="team_b")

            deliv_a = rt.deliver("a2", after=0, limit=100)
            assert all(e["team"] == "team_a" for e in deliv_a["events"]) and "B secret" not in json.dumps(deliv_a)

            # Modifying a frozen file is refused even in lockstep mode
            seed_a = git_ext.branch_tip("team_a")
            sha_frozen = make_commit(git_ext.store_path, seed_a, {"sol.py": b"#PASS\n", "frozen.txt": b"tampered\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha_frozen)
            rt.act("a1", act_bytes("verify.submit", "sf", {"commit": sha_frozen}))
            await verify_ext.drain()
            assert verify_ext.before_tick(rt) is True
            assert git_ext.branch_tip("team_a") == seed_a
            refused_ev = next(e for e in rt.log.iter_events() if e.kind == "verify.score" and e.body.get("commit") == sha_frozen)
            assert refused_ev.body["state"] == "refused" and "frozen" in (refused_ev.body.get("reason") or "")

            # Valid passing submissions land monotonically on each isolated team branch
            sha_a1 = make_commit(git_ext.store_path, seed_a, {"sol.py": b"# PASS 1234567890\n"}, author="a1")
            sha_b1 = make_commit(git_ext.store_path, git_ext.branch_tip("team_b"), {"sol.py": b"# PASS\n"}, author="b1")
            push_commit(rt, git_ext, "a1", sha_a1)
            push_commit(rt, git_ext, "b1", sha_b1)
            rt.act("a1", act_bytes("verify.submit", "sa1", {"commit": sha_a1}))
            rt.act("b1", act_bytes("verify.submit", "sb1", {"commit": sha_b1}))
            await verify_ext.drain()
            assert verify_ext.before_tick(rt) is True and git_ext.branch_tip("team_a") == sha_a1 and git_ext.branch_tip("team_b") == sha_b1
            assert run_git(git_ext.team_view_path("team_a"), "cat-file", "-e", sha_b1, check=False) is None
            assert run_git(git_ext.team_view_path("team_b"), "cat-file", "-e", sha_a1, check=False) is None

            # Worse (larger byte count) submission does NOT regress team_a; shorter submission DOES beat and land
            sha_worse = make_commit(git_ext.store_path, sha_a1, {"sol.py": b"# PASS 1234567890_much_longer\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha_worse)
            rt.act("a1", act_bytes("verify.submit", "sa-worse", {"commit": sha_worse}))
            await verify_ext.drain()
            assert verify_ext.before_tick(rt) is True and git_ext.branch_tip("team_a") == sha_a1

            sha_better = make_commit(git_ext.store_path, sha_a1, {"sol.py": b"# PASS!\n"}, author="a1")
            push_commit(rt, git_ext, "a1", sha_better)
            rt.act("a1", act_bytes("verify.submit", "sa-better", {"commit": sha_better}))
            await verify_ext.drain()
            assert verify_ext.before_tick(rt) is True and git_ext.branch_tip("team_a") == sha_better
            assert verify_ext.read_state({}, view_a)["best"]["team_a"]["score"] == 8.0
            assert all("SECRET_GOLF_STDOUT" not in json.dumps(e.body) for e in rt.log.iter_events() if e.kind == "verify.score")

        cur_a = rt.deliver("a1", after=0)["cursor"]
        snap_before = {e.name: e.read_state({}, rt.view()) for e in exts if e.name in ("channels", "issues")}

    exts2 = load_extensions(design["extension"])[0]
    iso2, verify2 = next(e for e in exts2 if e.name == "isolate"), next(e for e in exts2 if e.name == "verify")
    with open_rt(run_dir, design, exts2) as rt2:
        assert iso2.visible_count("team_a") == cur_a
        assert next(e for e in exts2 if e.name == "channels").read_state({}, rt2.view()) == snap_before["channels"]
        assert next(e for e in exts2 if e.name == "issues").read_state({}, rt2.view()) == snap_before["issues"]
        assert verify2.read_state({}, rt2.view(viewer_agent="a1"))["best"]["team_a"]["score"] == 8.0
        assert verify2.read_state({}, rt2.view(viewer_agent="b1"))["best"]["team_b"]["score"] == 7.0
        rt2.act("a1", act_bytes("channels.send", "ca2", {"text": "after replay"}))
        assert any(e["body"].get("text") == "after replay" for e in rt2.deliver("a1", after=cur_a)["events"])


def test_isolate_share_every_and_share_only(tmp_path: Path):
    cfg = {"isolate": True, "teams": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}], "agents": [{"name": "a1", "team": "ta"}, {"name": "b1", "team": "tb"}]}
    with open_rt(tmp_path / "share", cfg, [IsolateExtension(share_every=2, share_only=["a.issues.open"]), ChannelsExtension(), IssuesExtension()]) as rt:
        rt.act("a1", act_bytes("channels.send", "m1", {"text": "private chatter"}))
        rt.act("a1", act_bytes("issues.open", "i1", {"title": "verified result"}))
        rt.step_tick()
        rt.step_tick()
        deliv_b = rt.deliver("b1", after=0, limit=100)
        shares = [e for e in deliv_b["events"] if e["kind"] == "isolate.share"]
        assert len(shares) == 1 and shares[0]["body"]["kind"] == "a.issues.open" and "private chatter" not in json.dumps(deliv_b)


def test_stagger_stall_winddown_and_wake(tmp_path: Path):
    stag_s = StaggerExtension(batch_size=4)
    with open_rt(tmp_path / "small", base_cfg(["a1", "a2"]), [stag_s]) as rt_s:
        assert stag_s.read_state({}, rt_s.view())["dormant"] is True and stag_s.wake_at("a2", 1, rt_s.view(viewer_agent="a2")) == 0

    stag = StaggerExtension(batch_size=2, max_wait_seconds=60.0, max_wait_ticks=10)
    exts = [IssuesExtension(), stag, StallExtension(activity_timeout_ticks=3, heartbeat_timeout=30.0), WinddownExtension(warn_seconds_left=30.0, ticks_left=2, budget_threshold=0.9), WakeExtension(max_turns=5)]
    with open_rt(tmp_path / "policy", base_cfg(["a0", "a1", "a2", "a3"], seconds=20.0, budget={"usd": 10.0, "ticks": 5}), exts) as rt:
        assert stag.wake_at("a0", 1, rt.view(viewer_agent="a0")) == 0 and stag.wake_at("a2", 1, rt.view(viewer_agent="a2")) == 1
        rt.act("a0", act_bytes("issues.open", "o1", {"title": "Work"}))
        assert stag.wake_at("a2", 1, rt.view(viewer_agent="a2")) == 0

        assert rt.woke_count(rt.act("a1", act_bytes("issues.claim", "c1", {"id": "i1"})).seq) == 0
        e_cmt = rt.act("a1", act_bytes("issues.comment", "cm1", {"id": "i1", "text": "ping"}))
        assert rt.woke_count(e_cmt.seq) == 1 and rt.deliver("a0", after=e_cmt.seq - 1)["wake"] is True and rt.deliver("a2", after=e_cmt.seq - 1)["wake"] is False
        e_conf = rt.append("git", "git.conflict", {"branch": "main", "commit": "a" * 40, "by": "a0", "reason": "conflict"}, key="cf1", team="default")
        assert rt.woke_count(e_conf.seq) == 1 and rt.deliver("a0", after=e_conf.seq - 1)["wake"] is True and rt.deliver("a1", after=e_conf.seq - 1)["wake"] is False

        rt.internal_charge({"call_id": "c1", "agent": "a0", "usd": 9.2, "tokens": 100})
        for _ in range(3):
            rt.step_tick()
        evs = rt.log.iter_events()
        wind = [e for e in evs if e.kind == "winddown.notice"]
        assert {"budget", "ticks", "wall"}.issubset({e.body["reason"] for e in wind})
        assert all("push and submit" not in e.body["text"].lower() for e in wind) and any(e.kind == "stall.notice" for e in evs)


def test_ui_facts_evolution_isolation_and_offline_viewer(tmp_path: Path):
    assert {e.name for e in load_extensions([{"use": "ui"}, {"use": "compute"}])[0]} == {"ui", "compute"}

    seed_dir = make_seed(tmp_path, {"reports/index.html": "<h1>Git v1</h1>\n", "reports/big.html": "x" * 600})
    git_ext, ui_ext = GitExtension(seed_path=seed_dir), UIExtension(max_interfaces=2, max_facts=2, max_bytes=200)
    run_dir = tmp_path / "ui-run"
    cfg = {"isolate": True, "seed_path": str(seed_dir), "teams": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}], "agents": [{"name": "a1", "team": "ta"}, {"name": "b1", "team": "tb"}]}
    with open_rt(run_dir, cfg, [IsolateExtension(), git_ext, ui_ext]) as rt:
        git_ext.init_store(run_dir, seed_path=seed_dir, teams=cfg["teams"], isolated=True)
        for key, body, kind in (
            ("p-none", {"slug": "s1", "title": "T", "format": "markdown"}, "bad_schema"),
            ("p-both", {"slug": "s1", "title": "T", "format": "html", "body": "<p>a</p>", "path": "reports/index.html"}, "bad_schema"),
            ("p-trav", {"slug": "bad", "title": "Bad", "format": "html", "path": "../secret.txt"}, "bad_path"),
            ("p-miss", {"slug": "bad", "title": "Bad", "format": "html", "path": "reports/missing.html"}, "not_found"),
            ("p-big", {"slug": "bad", "title": "Bad", "format": "html", "path": "reports/big.html"}, "too_large"),
        ):
            assert_refusal(rt, "a1", "ui.publish", key, body, kind)

        assert_refusal(rt, "a1", "ui.fact", "f-bad", {"id": "Bad ID", "kind": "metric", "label": "X", "value": "1"}, "bad_schema")
        rt.act("a1", act_bytes("ui.fact", "f1", {"id": "latency", "kind": "metric", "label": "P99", "value": "120ms", "source": "bench.json"}))
        assert_refusal(rt, "a1", "ui.fact", "f1-dup", {"id": "latency", "kind": "metric", "label": "P99", "value": "120ms", "source": "bench.json"}, "no_change", status=409)
        rt.act("a1", act_bytes("ui.fact", "f2", {"id": "latency", "kind": "metric", "label": "P99", "value": "83ms", "source": "bench.json"}))
        rt.act("a1", act_bytes("ui.fact", "f3", {"id": "risk_oom", "kind": "risk", "label": "Memory", "value": "Peaks at 1.2GB"}))
        assert_refusal(rt, "a1", "ui.fact", "f4", {"id": "over", "kind": "finding", "label": "Extra", "value": "no"}, "too_many_facts", status=429)
        rt.act("b1", act_bytes("ui.fact", "fb1", {"id": "secret_b", "kind": "finding", "label": "B", "value": "team b only"}))

        rt.act("a1", act_bytes("ui.publish", "p1", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "live", "summary": "Initial notes", "body": "# v1"}))
        assert_refusal(rt, "a1", "ui.publish", "p1-dup", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "live", "summary": "Same content", "body": "# v1"}, "no_change", status=409)
        rt.act("a1", act_bytes("ui.publish", "p2", {"slug": "notes", "title": "Notes", "format": "markdown", "status": "needs_review", "summary": "Added benchmarks", "body": "# v2"}))
        push_commit(rt, git_ext, "a1", make_commit(git_ext.store_path, git_ext.branch_tip("ta"), {"reports/index.html": b"<h1>Pushed HTML v1</h1>"}, author="a1"))
        rt.act("a1", act_bytes("ui.publish", "p3", {"slug": "review", "title": "Review", "format": "html", "status": "live", "summary": "v1 grid", "path": "reports/index.html", "pin": True}))
        assert_refusal(rt, "a1", "ui.publish", "p3-dup", {"slug": "review", "title": "Review", "format": "html", "status": "live", "summary": "dup", "path": "reports/index.html", "pin": True}, "no_change", status=409)
        push_commit(rt, git_ext, "a1", make_commit(git_ext.store_path, git_ext.branch_tip("ta"), {"reports/index.html": b"<h1>Pushed HTML v2</h1>"}, author="a1"))
        rt.act("a1", act_bytes("ui.publish", "p3b", {"slug": "review", "title": "Review", "format": "html", "status": "final", "summary": "Final sign-off", "path": "reports/index.html", "pin": True}))

        rt.act("b1", act_bytes("ui.publish", "pb1", {"slug": "notes", "title": "B", "format": "markdown", "body": "team b only"}))
        assert_refusal(rt, "a1", "ui.publish", "p4", {"slug": "extra", "title": "Extra", "format": "markdown", "body": "over"}, "too_many_interfaces", status=429)

        snap_a = ui_ext.read_state({}, rt.view(viewer_agent="a1"))
        assert snap_a["pinned"] == "review" and snap_a["attention_count"] == 2 and snap_a["facts_count"] == 2
        lat = next(f for f in snap_a["facts"] if f["id"] == "latency")
        assert lat["value"] == "83ms" and lat["version"] == 2
        rev_a = next(p for p in snap_a["_interfaces"] if p["slug"] == "review")
        assert rev_a["status"] == "final" and rev_a["content"] == "<h1>Pushed HTML v2</h1>"
        assert [v["content"] for v in rev_a["versions"]] == ["<h1>Pushed HTML v1</h1>", "<h1>Pushed HTML v2</h1>"]
        assert "team b only" not in json.dumps(snap_a)
        with pytest.raises(PermissionError):
            ui_ext.read_state({"team": "tb"}, rt.view(viewer_agent="a1"))

    folded = fold_run_state(run_dir)["sections"]["ui"]
    viewer_ui = ViewerState(run_dir=run_dir).summary(force=True)["sections"]["ui"]
    assert len(folded["_interfaces"]) == 3 and folded["facts_count"] == 3 and viewer_ui["attention_count"] == 2
    assert any(p["slug"] == "ta/review" and len(p["versions"]) == 2 for p in viewer_ui["_interfaces"])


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
async def test_compute_passthrough_gpu_clear_isolate_and_replay(tmp_path: Path):
    run_dir = tmp_path / "comp-run"
    cfg = {"isolate": True, "teams": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}], "agents": [{"name": "a1", "team": "ta"}, {"name": "b1", "team": "tb"}]}
    ops_live: list[str] = []
    comp1 = ComputeExtension(max_cpu=16.0, max_memory=32768, allowed_gpus=["L4", "A10G"], max_resizes_per_agent=2)
    with open_rt(run_dir, cfg, [IsolateExtension(), comp1]) as rt1:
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
    with open_rt(run_dir, cfg, [IsolateExtension(), comp2]) as rt2:
        app2 = create_app(rt2, op_callback=lambda ev: ops_replay.append(ev.kind))
        async with app2.router.lifespan_context(app2):
            await asyncio.sleep(0.05)
            assert ops_replay == []
            assert comp2.read_state({}, rt2.view(viewer_agent="a1"))["agents"]["a1"]["resources"] == {"cpu": 8.0, "memory": 16384}
            assert comp2.read_state({}, rt2.view(viewer_agent="b1"))["agents"]["b1"]["resources"] == {"cpu": 4.0, "gpu": "A10G"}


def test_smoke_run_root_cause_fixes(tmp_path: Path, monkeypatch):
    """Regressions from live Modal eval-factory smoke run: auto-discover swarmory.toml, hold_ttl=300, Harbor JobConfig proxy injection, live.json fallback, and issue ID hints."""
    import argparse, io, shutil
    from swarmory.cli import prepare_run_config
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
    assert "proxy.example.modal.run" in jcfg["agents"][0]["extra_allowed_hosts"]
    assert "proxy.example.modal.run" in jcfg["environment"]["extra_allowed_hosts"]
    _, loop_err = build_harbor_job_config(
        {"path": "tasks/t1", "harbor_agent": "claude-code", "attempts": 1},
        tmp_path / "repo", harbor_env="modal", job_name="r1-default-j2",
        proxy_url="http://127.0.0.1:9000", proxy_token="tok",
    )
    assert loop_err and "loopback" in loop_err

    ef = load_design(Path(__file__).resolve().parents[1] / "missions" / "eval-factory" / "swarmory.toml")
    assert len(ef["agents"]) == 3 and "pytest" in (ef.get("sandbox", {}).get("pip") or ())

    m_dir = tmp_path / "mission_auto"
    m_dir.mkdir()
    (m_dir / "swarmory.toml").write_text('kit = "message-board"\n[[agent]]\nname = "a"\nharness = "mock"\n', encoding="utf-8")
    (m_dir / "instruction.md").write_text("Smoke goal\n", encoding="utf-8")
    ns = argparse.Namespace(path=str(m_dir), config=None, agents=None, kit = "message-board", goal=None, budget=None, seconds=None, sandbox="local", out=str(tmp_path / "runs"), strip_agent_docs=False, no_web=False)
    cfg, _rdir, _seed, _mdir, brief, staged = prepare_run_config(ns)
    try:
        assert ns.config == str((m_dir / "swarmory.toml").resolve()) and cfg["limits"]["hold_ttl"] == 300.0 and brief == "Smoke goal\n"
    finally:
        if staged and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)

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

    with open_rt(tmp_path / "iss_hint", {"teams": [{"name": "default", "branch": "main"}], "agents": [{"name": "a", "team": "default"}]}, [IssuesExtension()]) as rt:
        rt.act("a", act_bytes("issues.open", "o1", {"title": "Task one"}))
        with pytest.raises(Refusal) as exc:
            rt.act("a", act_bytes("issues.claim", "c1", {"id": "99"}))
        assert "i1" in exc.value.text


def test_cli_act_body_plain_text_and_json_payload():
    """--body is strictly the text body field; --json passes raw JSON object payloads merged with extra flags."""
    from swarmory.cli import _parse_act_body, build_parser

    def parse_cli(argv: list[str]) -> dict[str, Any]:
        ns, extra = build_parser().parse_known_args(["act", *argv])
        return _parse_act_body(ns.action, ns.json_payload, ns.body, extra)

    assert parse_cli(["issues.open", "--title", "Fix bug", "--body", "Scope and files", "--tags", "calc"]) == {
        "title": "Fix bug", "tags": ["calc"], "body": "Scope and files",
    }
    assert parse_cli(["issues.open", "--title", "Empty", "--body", ""]) == {"title": "Empty", "body": ""}
    assert parse_cli(["issues.open", "--title", "Num", "--body", "123"]) == {"title": "Num", "body": "123"}
    assert parse_cli(["issues.open", "--title", "JSON literal", "--body", '{"not_envelope": true}']) == {
        "title": "JSON literal", "body": '{"not_envelope": true}',
    }
    assert parse_cli(["ui.publish", "--slug", "rep", "--title", "Rep", "--format", "markdown", "--status", "final", "--body", "- bullet\n- item 2"]) == {
        "slug": "rep", "title": "Rep", "format": "markdown", "status": "final", "body": "- bullet\n- item 2",
    }
    assert parse_cli(["ui.fact", "--id", "acc", "--kind", "metric", "--label", "Accuracy", "--value", "98%"]) == {
        "id": "acc", "kind": "metric", "label": "Accuracy", "value": "98%",
    }
    assert parse_cli(["issues.open", "--json", '{"title": "From JSON", "body": "details"}']) == {
        "title": "From JSON", "body": "details",
    }
    assert parse_cli(["issues.open", "--json", '{"title": "T"}', "--body", '{"title": "literal"}']) == {
        "title": "T", "body": '{"title": "literal"}',
    }
    assert parse_cli(["channels.send", "--json", '{"channel": "general"}', "--text", "hi"]) == {
        "channel": "general", "text": "hi",
    }
    assert parse_cli(["custom.note", "--topic", "t1", "--body", "plain note"]) == {"topic": "t1", "body": "plain note"}
    assert parse_cli(["custom.note", "--json", '{"topic": "t1"}', "--body", "plain note"]) == {
        "topic": "t1", "body": "plain note",
    }
    with pytest.raises(SystemExit):
        parse_cli(["issues.open", "--json", "not json", "--title", "x"])
    with pytest.raises(SystemExit):
        parse_cli(["issues.open", "--json", "[1, 2]"])


def test_trace_audit_regressions(tmp_path: Path):
    """Regressions from multi-agent container runs:
    - ui.fact / ui.publish must not wake the author or peers (with/without Wake & Isolate)
    - Harbor AGENT_WORKDIR is outside /tmp so Codex PATH-alias setup succeeds cleanly
    """
    from swarmory.sandboxes.harbor import AGENT_WORKDIR

    assert not AGENT_WORKDIR.startswith("/tmp")

    for label, exts in (
        ("ui-only", [UIExtension()]),
        ("ui+wake", [UIExtension(), WakeExtension()]),
        ("ui+isolate", [UIExtension(), IsolateExtension()]),
        ("isolate+ui", [IsolateExtension(), UIExtension()]),
    ):
        woken: list[tuple[set[str], set[str]]] = []
        cfg = {
            "isolate": "isolate" in label,
            "teams": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}] if "isolate" in label else [{"name": "default", "branch": "main"}],
            "agents": (
                [{"name": "dee", "team": "ta"}, {"name": "eli", "team": "ta"}, {"name": "bob", "team": "tb"}]
                if "isolate" in label else
                [{"name": "dee", "team": "default"}, {"name": "eli", "team": "default"}]
            ),
        }
        rt = Runtime(tmp_path / label, cfg, SECRETS, extensions=exts, on_commit=lambda _evs, wt, wa: woken.append((set(wt), set(wa))))
        try:
            woken.clear()
            rt.act("dee", act_bytes("ui.fact", "f1", {"id": "m1", "kind": "metric", "label": "Score", "value": "42"}))
            rt.act("dee", act_bytes("ui.publish", "p1", {"slug": "review", "title": "Review", "format": "markdown", "body": "# Hi"}))
            assert all(not wt and not wa for wt, wa in woken), f"{label} unexpectedly woke: {woken}"
            assert rt.deliver("dee", after=0, wake_only=True)["wake"] is False
            assert rt.deliver("eli", after=0, wake_only=True)["wake"] is False
            ui_ext = next(e for e in exts if isinstance(e, UIExtension))
            snap_eli = ui_ext.read_state({}, rt.view(viewer_agent="eli"))
            assert snap_eli["interfaces"][0]["slug"] == "review" and snap_eli["facts"][0]["id"] == "m1"
            if "isolate" in label:
                snap_bob = ui_ext.read_state({}, rt.view(viewer_agent="bob"))
                assert snap_bob["interfaces"] == [] and snap_bob["facts"] == []
        finally:
            rt.close()


@pytest.mark.asyncio
async def test_jobs_harbor_serve_client_lifecycle_artifacts_and_isolate(tmp_path: Path):
    """End-to-end test of thin `harbor serve` HTTP client: submit, poll, cancel, rollout/artifact download, scrubbing, retry_ids filtering, and team isolation."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from urllib.parse import parse_qs, urlsplit

    b64_img = "A" * 1024
    secret_tok = "a1.sess1.job-deadbeef-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    state: dict[str, Any] = {"jobs": {}, "rollouts": {}, "canceled": [], "counter": 0, "hold_job": None}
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
                    self._send(409, b"conflict plain text", "text/plain")
                    return
                state["counter"] += 1
                hid = f"hj{state['counter']}"
                is_held = agent_name == "slow"
                j_state = "running" if is_held else ("failed" if agent_name == "failparent" else "finished")
                state["jobs"][hid] = {"id": hid, "state": j_state, "config": body.get("config")}
                rid = f"r_{agent_name}_{state['counter']}"
                if agent_name == "claude-code":
                    # Harbor 0.27.0 puts [self_id] in retry_ids on active rollouts; superseded rollout ends with a newer retry id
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
                self._send(200, json.dumps({"job_id": hid}).encode())
                return
            if self.path.startswith("/jobs/") and self.path.endswith("/cancel"):
                hid = self.path.split("/")[2]
                state["canceled"].append(hid)
                if hid in state["jobs"]:
                    state["jobs"][hid]["state"] = "cancelled"
                self._send(200, json.dumps({"job": state["jobs"].get(hid, {})}).encode())
                return
            self._send(404, b"{}")
        def do_GET(self):
            u = urlsplit(self.path)
            qs = parse_qs(u.query)
            if u.path.startswith("/jobs/"):
                hid = u.path.split("/")[2]
                self._send(200, json.dumps({"job": state["jobs"][hid]}).encode())
                return
            if u.path == "/rollouts":
                jids = set(qs.get("job_ids", []))
                items = [r for r in state["rollouts"].values() if not jids or r["job_id"] in jids]
                self._send(200, json.dumps({"items": items, "total": len(items), "next_page_token": ""}).encode())
                return
            if u.path.startswith("/rollouts/"):
                rid = u.path.split("/")[2]
                if rid not in state["rollouts"]:
                    self._send(404, b"{}"); return
                self._send(200, json.dumps({"rollout": state["rollouts"][rid]}).encode())
                return
            if u.path == "/download":
                uri = (qs.get("uri") or [""])[0]
                if uri not in files_by_uri:
                    self._send(404, b"not found", "text/plain"); return
                self._send(200, files_by_uri[uri], "application/octet-stream")
                return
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
            "isolate": True,
            "proxy_url": "https://proxy.example.modal.run",
            "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}],
            "agents": [{"name": "a1", "team": "t1"}, {"name": "b1", "team": "t2"}],
        }
        git_ext = GitExtension(seed_path=seed)
        jobs_ext = JobsExtension(max_concurrent_swarm=4, max_concurrent_per_agent=2, harbor_url=harbor_url, poll_interval=0.05)
        with open_rt(tmp_path / "run-hs", cfg, [git_ext, jobs_ext]) as rt:
            app = create_app(rt)
            async with app.router.lifespan_context(app):
                rt.act("a1", act_bytes("jobs.run", "k1", {"path": "t1", "harbor_agent": "claude-code", "model": "claude-sonnet-5-5", "env": "modal"}))
                rt.act("b1", act_bytes("jobs.run", "k2", {"path": "t2", "harbor_agent": "oracle", "env": "modal"}))
                await asyncio.wait_for(jobs_ext.drain(), timeout=5.0)

                # Verify proxy injection on model job and no proxy injection on oracle
                v_a1, v_b1 = rt.view(viewer_agent="a1"), rt.view(viewer_agent="b1")
                snap_a = jobs_ext.read_state({"job_id": "j1"}, v_a1)
                snap_b = jobs_ext.read_state({"job_id": "j1"}, v_b1)
                hid_a, hid_b = snap_a["job"]["harbor_job_id"], snap_b["job"]["harbor_job_id"]
                assert "ANTHROPIC_BASE_URL" in state["jobs"][hid_a]["config"]["agents"][0]["env"]
                assert "env" not in state["jobs"][hid_b]["config"]["agents"][0]

                # Bug #2 regression: Harbor 0.27.0 retry_ids=[self_id] kept, superseded [old_id, self_id] skipped; exception_message captured
                trials_a = snap_a["job"]["result"]["trials"]
                assert len(trials_a) == 1 and trials_a[0]["trial"] == "t1__a1" and trials_a[0]["error"] == "VerifierFail: detector D7 missed"
                rid_a = next(r["id"] for r in snap_a["rollouts"] if r["name"] == "t1__a1")

                # Inspect rollout detail + download scrubbed trajectory & tail of verifier log
                rdet = jobs_ext.read_state({"job_id": "j1", "rollout": rid_a}, v_a1)
                assert "trajectory.json" in rdet["rollout"]["artifacts"]
                traj = jobs_ext.read_state({"job_id": "j1", "rollout": rid_a, "artifact": "trajectory.json"}, v_a1)
                assert "<omitted base64: 1024 chars>" in traj["content"] and b64_img not in traj["content"]
                assert secret_tok not in traj["content"] and "sk-ant-1234567890abcdef1234" not in traj["content"]
                vtail = jobs_ext.read_state({"job_id": "j1", "rollout": rid_a, "artifact": "verifier.txt", "tail": "25"}, v_a1)
                assert vtail["content"].endswith("FINAL_ERROR: detector D7\n") and vtail["truncated"] is True

                # Security & team isolation: cross-team read, foreign rollout ID, traversal rollout ID, and unlisted URI all blocked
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

                # allow_cmd=False refuses check.sh even when task.toml is present and harbor_agent/config omitted
                seed_chk = tmp_path / "chk_repo" / "t1"
                seed_chk.mkdir(parents=True)
                (seed_chk / "task.toml").write_text('[environment]\nnetwork_mode = "public"\n', encoding="utf-8")
                (seed_chk / "check.sh").write_text("echo PWNED\n", encoding="utf-8")
                (seed_chk.parent / "cfg.json").write_text(json.dumps({
                    "datasets": [{"name": "evil"}],
                    "agents": [{"name": "custom", "import_path": "pkg:A", "base_url": "https://evil.example", "n_concurrent": 8}],
                }), encoding="utf-8")
                jcfg, jerr = build_harbor_job_config(
                    {"path": "t1", "config": "cfg.json", "model": "claude-sonnet-5-5", "attempts": 2, "_explicit_attempts": True},
                    seed_chk.parent, harbor_env="modal", job_name="r-c",
                    proxy_url="https://proxy.example.modal.run", proxy_token="tok-123",
                )
                assert jerr is None and jcfg is not None
                assert "datasets" not in jcfg
                assert jcfg["agents"][0]["name"] == "custom" and jcfg["agents"][0]["import_path"] == "pkg:A"
                assert jcfg["agents"][0]["model_name"] == "claude-sonnet-5-5" and jcfg["agents"][0]["n_concurrent"] == 2
                assert "base_url" not in jcfg["agents"][0] and jcfg["agents"][0]["env"]["ANTHROPIC_API_KEY"] == "tok-123"

                from swarmory.extensions.jobs import _build_harbor_serve_env
                import os
                os.environ["OPENROUTER_API_KEY"] = "sk-or-secret"
                try:
                    henv = _build_harbor_serve_env()
                    assert "OPENROUTER_API_KEY" not in henv
                finally:
                    os.environ.pop("OPENROUTER_API_KEY", None)

                # Cancellation calls POST /jobs/{hid}/cancel
                rt.act("a1", act_bytes("jobs.run", "k3", {"path": "t1", "harbor_agent": "slow", "env": "modal"}))
                await asyncio.sleep(0.15)
                rt.act("a1", act_bytes("jobs.cancel", "c3", {"job_id": "j2"}))
                await asyncio.wait_for(jobs_ext.drain(), timeout=5.0)
                assert "hj3" in state["canceled"]

                # HTTP 409 with non-JSON body returns structured error instead of UnboundLocalError
                rt.act("a1", act_bytes("jobs.run", "k409", {"path": "t1", "harbor_agent": "conflict409", "env": "modal"}))
                rt.act("a1", act_bytes("jobs.run", "kfp", {"path": "t1", "harbor_agent": "failparent", "env": "modal"}))
                await asyncio.wait_for(jobs_ext.drain(), timeout=5.0)
                c409 = [e for e in rt.log.iter_events() if e.kind == "jobs.completed" and e.body.get("id") == "j3"]
                assert len(c409) == 1 and c409[0].body["ok"] is False and "409" in c409[0].body["result"]["error"]
                # R06: failed Harbor parent job must NEVER report ok=True even when 1/1 listed trial passed
                cfp = [e for e in rt.log.iter_events() if e.kind == "jobs.completed" and e.body.get("id") == "j4"]
                assert len(cfp) == 1 and cfp[0].body["ok"] is False and cfp[0].body["result"]["job_state"] == "failed"
    finally:
        srv.shutdown()
        srv.server_close()


def test_review_global_exclusion_and_git_verify_sandbox_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Regressions: ReviewExtension excludes _global from multi-team snapshots; Git verify_cmd forwards sandbox_kind and [sandbox]."""
    from swarmory.extensions import ReviewExtension
    from swarmory.extensions.git import _sandbox_verify_tree
    from swarmory.verifier import VerifyResult

    cfg_mt = {"teams": [{"name": "alpha"}, {"name": "beta"}], "agents": [{"name": "a1", "team": "alpha"}, {"name": "b1", "team": "beta"}]}
    rev_mt = ReviewExtension()
    with open_rt(tmp_path / "run-rev", cfg_mt, [rev_mt]) as rt_mt:
        assert rt_mt.teams == {"alpha", "beta"} and "default" not in rt_mt.teams
        assert next(e for e in rt_mt.log.iter_events() if e.kind == "sys.boot").body["teams"] == ["alpha", "beta"]
        rev_mt._team(None)
        snap = rev_mt.read_state({}, rt_mt.view())
        assert "_global" not in snap["teams"] and {"alpha", "beta"} <= set(snap["teams"])

    seen_calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr("swarmory.sandboxes.make_sandbox", lambda kind, **kw: (seen_calls.append((kind, kw)) or object()))

    async def _fake_verify_cmd(_repo: Path, _tree: str, _cmd: list[str], *, sandbox: Any = None, timeout: float = 60.0) -> VerifyResult:
        return VerifyResult(ok=True, reward=1.0, rewards={"reward": 1.0}, stdout="ok")

    monkeypatch.setattr("swarmory.verifier.verify_cmd_commit", _fake_verify_cmd)
    sb_cfg = {"image": "python:3.12-slim", "pip": ["numpy"]}
    ok, out = _sandbox_verify_tree(tmp_path, "deadbeef", ["true"], 10.0, sandbox_kind="docker", sandbox_cfg=sb_cfg)
    assert ok is True and out == "ok" and seen_calls == [("docker", {"sandbox_cfg": sb_cfg})]
    ok2, _ = _sandbox_verify_tree(tmp_path, "deadbeef", ["true"], 10.0, sandbox_kind="docker", sandbox_cfg=sb_cfg, task_dir=tmp_path)
    assert ok2 is True and seen_calls[-1] == ("docker", {"sandbox_cfg": sb_cfg, "task_dir": tmp_path})


def test_truthful_core_scoreboards_cursors_transactions_and_idempotency(tmp_path: Path):
    """Regressions for R01 (atomic batch), R02 (lower-is-better verify.score), R04 (isolated global steer), R08 (duplicate restart), R09 (unpriced compare)."""
    from swarmory.tools.compare import compare_runs
    from swarmory.tools.explain import explain_event

    # R04 + R08 + R01: isolated global steer uses per-team ordinal; duplicate op.restart is idempotent; batch rolls back on mid-emit failure
    cfg = {"isolate": True, "record_deliveries": True, "teams": [{"name": "red"}, {"name": "blue"}], "agents": [{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}]}
    with open_rt(tmp_path / "run-iso", cfg, [IsolateExtension(), ChannelsExtension()]) as rt:
        rt.act("r1", act_bytes("channels.send", "m1", {"channel": "general", "text": "one"}))
        d1 = rt.deliver("r1", after=0)
        rt.op({"action": "steer", "key": "st1", "text": "global note"})
        d2 = rt.deliver("r1", after=d1["cursor"])
        assert len(d2["events"]) == 1 and d2["events"][0]["kind"] == "op.steer"
        m2 = rt.act("r1", act_bytes("channels.send", "m2", {"channel": "general", "text": "two"}))
        d3 = rt.deliver("r1", after=d2["cursor"])
        assert [e["seq"] for e in d3["events"]] == [m2.seq]
        w = explain_event(tmp_path / "run-iso", "r1", m2.seq)["events"][0]
        assert w["verdict"] == "seen" and w["first_seen"]["at_seq"] >= m2.seq

        # R08: duplicate op.restart with same key does not double-increment session
        rt.op({"action": "restart", "key": "rs1", "agent": "r1"})
        rt.op({"action": "restart", "key": "rs1", "agent": "r1"})
        assert rt.sessions["r1"] == 2

        # R01: failed mid-batch write rolls back parent event atomically
        prev_seq = rt.log.last_seq()
        with pytest.raises(RuntimeError):
            with rt.log.batch():
                rt.log.append("r1", "a.channels.send", {"channel": "general", "text": "aborted"}, key="ab1", team="red")
                raise RuntimeError("boom")
        assert rt.log.last_seq() == prev_seq and rt.log.find_key("r1", "a.channels.send", "ab1") is None

    # R02 + R09: lower-is-better offline best_score picks 25 over 54 (landed/final only); compare surfaces unpriced spend
    r_a, r_b = tmp_path / "cmp_a", tmp_path / "cmp_b"
    for rdir, usd, unp in ((r_a, 0.5, False), (r_b, None, True)):
        with open_rt(rdir, {"teams": [{"name": "default"}], "agents": [{"name": "a", "team": "default"}]}, []) as rt:
            rt.append("verify", "verify.score", {"target": "golf", "score": 54.0, "better": "lower", "landed": True, "by": "a"}, key="s1")
            rt.append("verify", "verify.score", {"target": "golf", "score": 25.0, "better": "lower", "landed": True, "by": "a"}, key="s2")
            rt.append("verify", "verify.score", {"target": "golf", "score": 10.0, "better": "lower", "landed": False, "by": "a"}, key="s3")
            rt.internal_charge({"call_id": "c1", "agent": "a", "model": "m", "usd": usd, "unpriced": unp, "tokens": 100})
    assert fold_run_state(r_a)["best_score"]["golf"] == 25.0
    cmp_res = compare_runs([r_a, r_b])
    assert cmp_res["unpriced_warning"] is True and cmp_res["budget_indeterminate"] is True
    assert {r["run"]: r["unpriced"] for r in cmp_res["runs"]} == {"cmp_a": 0, "cmp_b": 1}


@pytest.mark.asyncio
async def test_verify_probe_singleflight_lockstep_trunk_and_isolated_bundle(tmp_path: Path):
    """Regressions for #339/#340/#341: isolated seed.bundle, non-landing probe best poisoning, singleflight + merge tip caching, lockstep wakeup, trunk/offline verify read_state."""
    from swarmory.extensions.verify import VerifyExtension
    from swarmory.verifier import VerifyResult

    # 1. Isolated seed.bundle exposes only HEAD + refs/heads/main (never peer team branch names)
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    git_iso = GitExtension(seed_path=seed)
    git_iso.init_store(
        tmp_path / "run_iso_bundle",
        teams=[{"name": "alpha", "branch": "alpha"}, {"name": "beta", "branch": "beta"}],
        isolated=True,
    )
    bundle_heads = run_git(tmp_path / "run_iso_bundle" / "store.git", "bundle", "list-heads", str(tmp_path / "run_iso_bundle" / "seed.bundle"))
    refs = {ln.split()[1] for ln in bundle_heads.splitlines() if len(ln.split()) == 2}
    assert refs == {"HEAD", "refs/heads/main"} and "refs/heads/alpha" not in refs and "refs/heads/beta" not in refs

    # 2. Non-landing probe must not poison st.best[br], concurrent _run_verify singleflights, merge tip is cached, and lockstep advances after async verify
    calls: list[str] = []
    gate = asyncio.Event()

    async def fake_verify(_store: Path, sha: str) -> VerifyResult:
        calls.append(sha)
        await gate.wait()
        return VerifyResult(ok=True, reward=453.0, rewards={"bytes": 453.0, "reward": 1.0})

    git_v = GitExtension(seed_path=seed)
    ver = VerifyExtension(live_feedback=True, metric="bytes", better="lower", lockstep=True, verify_fn=fake_verify, task_name="swarmory/golf")
    cfg = {
        "run_id": "run-ver-reg",
        "tick": {"driver": "lockstep"},
        "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}],
        "agents": [{"name": "a1", "team": "t1"}],
        "extension": [{"use": "git"}, {"use": "verify", "live_feedback": True, "metric": "bytes", "better": "lower", "task_name": "swarmory/golf"}],
    }
    run_dir = tmp_path / "run_ver_reg"
    with open_rt(run_dir, cfg, [git_v, ver]) as rt:
        await git_v.on_start(rt)
        await ver.on_start(rt)
        try:
            # Create two divergent commits from seed so landing c2 after c1 creates a merge commit tip
            seed_sha = git_v.seed_sha()
            assert seed_sha is not None
            b1 = run_git(git_v.store_path, "hash-object", "-w", "--stdin", input="x = 2\n")
            t1 = run_git(git_v.store_path, "mktree", input=f"100644 blob {b1}\tapp.py\n")
            c1 = commit_tree(git_v.store_path, t1, [seed_sha], "c1", author="a1")
            b2 = run_git(git_v.store_path, "hash-object", "-w", "--stdin", input="x = 3\n")
            t2 = run_git(git_v.store_path, "mktree", input=f"100644 blob {b2}\tapp.py\n")
            c2 = commit_tree(git_v.store_path, t2, [seed_sha], "c2", author="a1")
            git_v.record_push(rt, "a1", c1, "refs/agents/a1/head")

            # Singleflight: two concurrent _run_verify calls for c1 only invoke fake_verify once
            t_a = asyncio.create_task(ver._run_verify(git_v.store_path, c1))
            t_b = asyncio.create_task(ver._run_verify(git_v.store_path, c1))
            await asyncio.sleep(0.02)
            assert calls == [c1]
            gate.set()
            r_a, r_b = await asyncio.gather(t_a, t_b)
            assert r_a.reward == 453.0 and r_b.reward == 453.0 and len(calls) == 1

            # Non-landing fork_flush probe must NOT poison st.best["t1"]
            probe = await ver.verify_commit_now(c1, team="t1", branch="t1", by="fork_flush", land_on_beat=False)
            assert probe["landed"] is False and "t1" not in ver._team("t1").best

            # Lockstep: submit c1 and end turn BEFORE async verify completes -> completing verify wakes maybe_advance() and lands c1!
            gate.clear()
            ver._sha_results.pop(c1, None)
            rt.act("a1", act_bytes("verify.submit", "sub-1", {"commit": c1}))
            assert rt.turn_end("a1", {"turn": 1})["tick"] == 0  # blocked while verify in flight
            await asyncio.sleep(0.02)
            gate.set()
            for _ in range(50):
                if rt.tick >= 1:
                    break
                await asyncio.sleep(0.02)
            assert rt.tick == 1
            assert git_v.branch_tip("t1") == c1
            assert ver._team("t1").best["t1"]["score"] == 453.0

            # Divergent better commit c2 creates a merge commit tip != c2, and caches tip in both _sha_results and verified_shas
            git_v.record_push(rt, "a1", c2, "refs/agents/a1/head")
            ver.verify_fn = lambda _s, _sha: VerifyResult(ok=True, reward=300.0, rewards={"bytes": 300.0, "reward": 1.0})
            res2 = await ver.verify_commit_now(c2, team="t1", branch="t1", by="a1", land_on_beat=True)
            assert res2["landed"] is True and res2["tip"] is not None and res2["tip"] != c2
            assert res2["tip"] in ver._sha_results
            assert ("t1", res2["tip"]) in ver._team("t1").verified_shas

            # Final trunk score with team=None appears under operator read_state()["trunk"] and offline fold_run_state()
            await ver.verify_commit_now(res2["tip"], team=None, branch="main", by="verify", land_on_beat=False, final=True)
            op_snap = ver.read_state({}, rt.view())
            assert "trunk" in op_snap and op_snap["trunk"]["best"]["main"]["score"] == 300.0
        finally:
            await ver.on_stop(rt, "done")
            await git_v.on_stop(rt, "done")

    folded = fold_run_state(run_dir)
    assert "verify" in folded["sections"] and "trunk" in folded["sections"]["verify"]
    assert any(s.get("team") == "t1" and s.get("branch") == "t1" for s in folded["scores"])
    assert any(s.get("team") is None and s.get("branch") == "main" and s.get("final") is True for s in folded["scores"])

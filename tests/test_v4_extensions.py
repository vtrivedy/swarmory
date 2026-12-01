from __future__ import annotations

import asyncio, contextlib, json, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

import httpx, pytest, uvicorn

from swarmory.config import load_design
from swarmory.core import Act, Refusal, Runtime
from swarmory.extensions import (
    ChannelsExtension, ComputeExtension, EmbargoExtension, GitRepoExtension,
    IssuesExtension, JobsExtension, PagesExtension,
    StaggerExtension, StallExtension, WakeExtension, WinddownExtension,
)
from swarmory.extensions.git_repo import build_tree, commit_tree, ls_tree_entries, run_git
from swarmory.extensions.jobs import default_job_runner, parse_harbor_results, validate_harbor_task_dir
from swarmory.reader import fold_run_state
from swarmory.registry import load_extensions
from swarmory.server import create_app
from swarmory.viewer.server import ViewerState

SECRETS = {"secret": "test-hmac-secret-v4-ext", "op": "op-tok", "view": "view-tok", "gateway": "gw-tok"}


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
    rt: Runtime, seat: str, action: str, key: str, body: dict[str, Any], kind: str | None = None, *, status: int | None = None, to: str | None = None
) -> Refusal:
    with pytest.raises(Refusal) as exc:
        rt.act(seat, act_bytes(action, key, body, to=to))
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


def push_commit(rt: Runtime, git_ext: GitRepoExtension, seat: str, sha: str) -> None:
    ref = f"refs/seats/{seat}/head"
    run_git(git_ext.store_path, "update-ref", ref, sha)
    git_ext.record_push(rt, seat, sha, ref, nbytes=128)


def make_seed(tmp_path: Path, files: dict[str, str], name: str = "seed") -> Path:
    seed = tmp_path / name
    for rel, content in files.items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return seed


def base_cfg(seats: list[str] | list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": s} if isinstance(s, str) else s for s in seats], **extra}


@pytest.mark.asyncio
async def test_chat_kit_channels_and_issues_without_git(tmp_path: Path):
    design = load_design({"kit": "chat", "group": [{"name": "all", "branch": "main"}], "seat": [{"name": "alice"}, {"name": "bob"}, {"name": "carol"}], "budget": {"usd": 10.0, "ticks": 10}})
    with open_rt(tmp_path / "chat-run", design, load_extensions(design["extension"])[0]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert not (rt.folder / "store.git").exists() and not (rt.folder / "mission.toml").exists()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ah, bh = {"Authorization": f"Bearer {rt.seat_token('alice')}"}, {"Authorization": f"Bearer {rt.seat_token('bob')}"}
                assert (await client.post("/act", headers=ah, content=act_bytes("channels.send", "k1", {"text": "FYI"}))).json()["woke_count"] == 0
                assert (await client.post("/act", headers=ah, content=act_bytes("channels.send", "k2", {"channel": "general", "text": "ping @bob"}))).json()["woke_count"] == 1
                assert (await client.post("/act", headers=ah, content=act_bytes("channels.send", "k3", {"channel": "general", "text": "@all sync"}))).json()["woke_count"] == 2
                assert (await client.post("/act", headers=ah, content=act_bytes("issues.open", "k4", {"title": "Draft", "tags": ["w"]}))).status_code == 200
                assert (await client.post("/act", headers=bh, content=act_bytes("issues.claim_next", "k5", {"tags": ["w"]}))).status_code == 200
                assert (await client.get("/view/issues", headers=bh)).json()["counts"]["claimed"] == 1
                sections = (await client.get("/view/brief", headers=ah)).json()["sections"]
                assert {"channels", "issues"}.issubset(sections) and "git_repo" not in sections and "judge" not in sections


def test_channels_threads_custom_history_and_dm_privacy(tmp_path: Path):
    ch_ext = ChannelsExtension(history_limit=5)
    with open_rt(tmp_path / "ch-run", base_cfg(["alice", "bob", "carol"]), [ch_ext]) as rt:
        assert rt.woke_count(rt.act("alice", act_bytes("channels.send", "m1", {"channel": "general", "text": "start", "thread_id": "t-1"})).seq) == 0
        assert rt.woke_count(rt.act("bob", act_bytes("channels.send", "m2", {"channel": "general", "text": "reply", "thread_id": "t-1"})).seq) == 1

        rt.act("alice", act_bytes("channels.create", "c1", {"name": "eng", "about": "Eng"}))
        assert_refusal(rt, "carol", "channels.send", "bad", {"channel": "eng", "text": "nope"}, "not_member")
        assert_refusal(rt, "alice", "channels.send", "bad-th", {"channel": "eng", "text": "x", "thread_id": "t-1"})

        for i in range(8):
            rt.act("alice", act_bytes("channels.send", f"eng-{i}", {"channel": "eng", "text": f"msg {i}"}))
        rt.act("carol", act_bytes("channels.join", "j1", {"channel": "eng"}))
        snap = ch_ext.snapshot({"channel": "eng"}, rt.view(viewer_seat="carol"))
        assert snap["found"] is True and snap["total_messages"] == 8 and [m["text"] for m in snap["messages"]] == [f"msg {i}" for i in range(3, 8)]

        e_dm = rt.act("alice", act_bytes("channels.send", "dm-1", {"text": "secret dm", "thread_id": "dm-th"}, to="bob"))
        assert rt.woke_count(e_dm.seq) == 1
        assert any(ev["body"].get("text") == "secret dm" for ev in rt.deliver("bob", after=0, limit=100)["events"])
        assert not any(ev["body"].get("text") == "secret dm" for ev in rt.deliver("carol", after=0, limit=100)["events"])
        assert ch_ext.snapshot({"thread_id": "dm-th"}, rt.view(viewer_seat="carol"))["found"] is False
        assert "secret dm" not in json.dumps(ch_ext.snapshot({}, rt.view(viewer_seat="carol")))


def test_issues_concurrency_dag_and_leases(tmp_path: Path):
    seats = [{"name": f"worker-{i}", "group": "all"} for i in range(25)]
    issues_ext = IssuesExtension(lease_seconds=0.06)
    with open_rt(tmp_path / "issues-run", base_cfg(seats), [issues_ext]) as rt:
        for i in range(8):
            rt.act("worker-0", act_bytes("issues.open", f"o-{i}", {"title": f"Task {i}", "tags": ["core"], "priority": i}))
        rt.act("worker-0", act_bytes("issues.open", "o-dep", {"title": "Final", "tags": ["core"], "needs": ["i1", "i2"]}))
        assert_refusal(rt, "worker-0", "issues.claim", "c-blk", {"id": "i9"}, "blocked")

        def race(idx: int) -> tuple[str | None, str | None]:
            try:
                ev = rt.act(f"worker-{idx}", act_bytes("issues.claim_next", f"r-{idx}", {"tags": ["core"]}))
                return issues_ext.claimed_issue_for_seq(ev.seq, "all"), None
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
        rt.op({"action": "remove", "key": "rm-w2", "seat": "worker-2"})
        iss9 = next(i for i in issues_ext.snapshot({}, rt.view())["issues"] if i["id"] == "i9")
        assert iss9["assignee"] is None and iss9["ready"] is True


@pytest.mark.asyncio
async def test_team_kit_git_land_conflict_review_and_guards(tmp_path: Path):
    seed_dir = make_seed(tmp_path, {"README.md": "hello\n", "shared.txt": "line1\nline2\n"})
    design = load_design({"kit": "team", "group": [{"name": "all", "branch": "main"}], "seat": [{"name": "alice"}, {"name": "bob"}]})
    design["seed_path"] = str(seed_dir)
    exts = load_extensions(design["extension"])[0]
    git_ext, review_ext = next(e for e in exts if e.name == "git_repo"), next(e for e in exts if e.name == "review")

    with open_rt(tmp_path / "team-run", design, exts) as rt:
        async def land_new(seat: str, parent: str, updates: dict[str, bytes], key: str, *, mode: str = "100644") -> str:
            sha = make_commit(git_ext.store_path, parent, updates, mode=mode, author=seat)
            push_commit(rt, git_ext, seat, sha)
            rt.act(seat, act_bytes("git.land", key, {"commit": sha}))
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
            git_url = f"http://alice:{rt.seat_token('alice')}@127.0.0.1:{port}/git"
            assert (await asyncio.to_thread(subprocess.run, ["git", "clone", "-q", git_url, str(work)], capture_output=True)).returncode == 0
            (work / "alice.txt").write_text("from alice\n", encoding="utf-8")
            gcfg = ["git", "-C", str(work), "-c", "user.name=alice", "-c", "user.email=alice@swarmory"]
            subprocess.run([*gcfg, "add", "alice.txt"], check=True)
            subprocess.run([*gcfg, "commit", "-q", "-m", "add alice"], check=True)
            sha_a = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

            for ref, ok in (("HEAD:refs/heads/main", False), ("HEAD:refs/seats/bob/head", False), ("HEAD:refs/seats/alice/head", True)):
                rc = (await asyncio.to_thread(subprocess.run, ["git", "-C", str(work), "push", "-q", "origin", ref], capture_output=True)).returncode
                assert (rc == 0) is ok
            assert git_ext.has_push("alice", sha_a, group="all")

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

            review_ext.require_review = True
            sha_r1 = make_commit(git_ext.store_path, sha_c1, {"rev.txt": b"v1\n"}, author="alice")
            push_commit(rt, git_ext, "alice", sha_r1)
            assert_refusal(rt, "alice", "git.land", "l-r0", {}, "review_required", status=403)
            assert_refusal(rt, "alice", "review.approve", "self", {"commit": sha_r1, "verdict": "approve", "text": "lgtm"}, "self_review")
            rt.act("bob", act_bytes("review.approve", "rc", {"commit": sha_r1, "verdict": "request_changes", "text": "fix"}))
            assert_refusal(rt, "alice", "git.land", "l-r1", {"commit": sha_r1}, "changes_requested")

            rt.act("bob", act_bytes("review.approve", "ok", {"commit": sha_r1, "verdict": "approve", "text": "ok"}))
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
    chk = default_job_runner({"id": "j0", "path": "t", "attempts": 1}, wdir, timeout=10.0)
    assert chk["ok"] is True and "ak-secret" not in json.dumps(chk)

    hout = tmp_path / "hout" / "t1"
    hout.mkdir(parents=True)
    for reward, expected in ((0.0, False), (1.0, True)):
        (hout / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": reward}}}), encoding="utf-8")
        assert parse_harbor_results(tmp_path / "hout")[0]["ok"] is expected

    started, release, loop_ref, seen = asyncio.Event(), asyncio.Event(), {}, []

    def runner(job: dict[str, Any], workdir: Path, _timeout: float) -> dict[str, Any]:
        seen.append((job["by"], (workdir / "t" / "ver.txt").read_text(encoding="utf-8").strip()))
        if not release.is_set():
            loop_ref["loop"].call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop_ref["loop"]).result(timeout=5.0)
        return {"ok": True, "passed": 1, "total": 1}

    seed_dir, run_dir = make_seed(tmp_path, {"t/ver.txt": "main\n"}), tmp_path / "jobs-run"
    cfg = base_cfg(["alice", "bob", "carol"], seed_path=str(seed_dir))
    git1, jobs1 = GitRepoExtension(seed_path=seed_dir), JobsExtension(max_concurrent_swarm=2, max_concurrent_per_seat=1, runner_fn=runner)
    with open_rt(run_dir, cfg, [git1, jobs1]) as rt1:
        app1 = create_app(rt1)
        async with app1.router.lifespan_context(app1):
            loop_ref["loop"] = asyncio.get_running_loop()
            assert_refusal(rt1, "alice", "jobs.run", "bad-cmd", {"path": "t", "cmd": ["env"]}, status=403)
            push_commit(rt1, git1, "alice", make_commit(git1.store_path, git1.branch_tip("main"), {"t/ver.txt": b"alice-pin\n"}, author="alice"))

            rt1.act("alice", act_bytes("jobs.run", "j1", {"path": "t", "agent": "oracle"}))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert_refusal(rt1, "alice", "jobs.run", "j2", {"path": "t", "agent": "oracle"}, "too_many_jobs", status=429)

            rt1.act("bob", act_bytes("jobs.run", "j3", {"path": "t", "agent": "oracle"}))
            assert_refusal(rt1, "carol", "jobs.run", "j4", {"path": "t", "agent": "oracle"}, "too_many_jobs")

            release.set()
            await jobs1.drain()
            assert ("alice", "alice-pin") in seen and ("bob", "main") in seen
            done = [e for e in rt1.log.iter_events() if e.kind == "jobs.completed"]
            assert len(done) == 2 and all(e.body["ok"] is True for e in done) and rt1.deliver("carol", after=done[0].seq - 1)["wake"] is False

    replayed: list[str] = []
    jobs2 = JobsExtension(runner_fn=lambda j, _w, _t: (replayed.append(j["id"]) or {"ok": True, "passed": 1, "total": 1}))
    with open_rt(run_dir, cfg, [GitRepoExtension(seed_path=seed_dir), jobs2]) as rt2:
        app2 = create_app(rt2)
        async with app2.router.lifespan_context(app2):
            await jobs2.drain()
            assert replayed == []

    jobs_c = JobsExtension(allow_cmd=True)
    with open_rt(tmp_path / "jobs-cancel", base_cfg(["alice"], seed_path=str(seed_dir)), [GitRepoExtension(seed_path=seed_dir), jobs_c]) as rt_c:
        app_c = create_app(rt_c)
        async with app_c.router.lifespan_context(app_c):
            t0 = time.monotonic()
            rt_c.act("alice", act_bytes("jobs.run", "slow", {"path": "t", "cmd": [sys.executable, "-c", "import time; time.sleep(30)"]}))
            await asyncio.sleep(0.15)
            rt_c.act("alice", act_bytes("jobs.cancel", "can", {"job_id": "j1"}))
            await asyncio.wait_for(jobs_c.drain(), timeout=3.0)
            assert (time.monotonic() - t0) < 3.0 and jobs_c.snapshot({}, rt_c.view())["jobs"][0]["status"] == "canceled"


@pytest.mark.asyncio
async def test_eval_kit_judge_embargo_sutva_holdout_and_replay(tmp_path: Path):
    seed_dir = make_seed(tmp_path, {"sol.py": "VALUE = 1\n", "frozen.txt": "keep\n"})
    design = load_design({
        "kit": "eval", "tick": {"driver": "lockstep", "period": 30},
        "group": [{"name": "group_a", "branch": "group_a"}, {"name": "group_b", "branch": "group_b"}],
        "seat": [{"name": "a1", "group": "group_a"}, {"name": "a2", "group": "group_a"}, {"name": "b1", "group": "group_b"}],
    })
    design["seed_path"] = str(seed_dir)
    design["mission"] = {"frozen": ["frozen.txt"], "target": [{"id": "t1", "better": "higher", "metric": "fraction", "paths": ["sol.py"], "landing": "replace"}]}
    exts = [ChannelsExtension(), IssuesExtension(), *load_extensions(design["extension"])[0]]
    git_ext, judge_ext, emb_ext = (next(e for e in exts if e.name == n) for n in ("git_repo", "judge", "embargo"))
    judge_ext.grader_fn = lambda _c, store, sha, _t, _sz, _s: {"ok": True, "score": float(int(run_git(store, "show", f"{sha}:sol.py").split("=")[1].strip()))}
    judge_ext.holdout_k = 3

    run_dir = tmp_path / "eval-run"
    with open_rt(run_dir, design, exts) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            assert git_ext.embargo_active is True and (rt.folder / "views" / "group_a.git").is_dir() and (rt.folder / "views" / "group_b.git").is_dir()
            rt.act("a1", act_bytes("issues.open", "oa1", {"title": "A plan"}))
            rt.act("b1", act_bytes("issues.open", "ob1", {"title": "B plan"}))
            rt.act("a1", act_bytes("channels.send", "ca1", {"channel": "general", "text": "A secret"}))
            rt.act("b1", act_bytes("channels.send", "cb1", {"channel": "general", "text": "B secret"}))

            assert assert_refusal(rt, "a1", "channels.send", "x1", {"text": "leak"}, to="b1").kind == assert_refusal(rt, "a1", "channels.send", "x2", {"text": "leak"}, to="no_such_seat").kind
            assert emb_ext.validate(Act("a1", "channels.send", "a.channels.send", "k", "b1", None, "group_a", {"text": "x"}), rt.view(viewer_seat="a1")).kind == "embargoed"

            view_a = rt.view(viewer_seat="a1")
            for ext in exts:
                dumped = json.dumps(ext.snapshot({}, view_a))
                assert "B secret" not in dumped and "B plan" not in dumped
                with pytest.raises(PermissionError):
                    ext.snapshot({"group": "group_b"}, view_a)
            with pytest.raises(PermissionError):
                view_a.ext_state("judge", group="group_b")

            deliv_a = rt.deliver("a2", after=0, limit=100)
            assert all(e["group"] == "group_a" for e in deliv_a["events"]) and "B secret" not in json.dumps(deliv_a)

            sha_a = make_commit(git_ext.store_path, git_ext.branch_tip("group_a"), {"sol.py": b"VALUE = 42\n"}, author="a1")
            sha_b = make_commit(git_ext.store_path, git_ext.branch_tip("group_b"), {"sol.py": b"VALUE = 99\n"}, author="b1")
            push_commit(rt, git_ext, "a1", sha_a)
            push_commit(rt, git_ext, "b1", sha_b)
            rt.act("a1", act_bytes("judge.submit", "sa", {"target": "t1", "commit": sha_a}))
            rt.act("b1", act_bytes("judge.submit", "sb", {"target": "t1", "commit": sha_b}))
            await judge_ext.drain()
            assert judge_ext.before_tick(rt) is True and git_ext.branch_tip("group_a") == sha_a and git_ext.branch_tip("group_b") == sha_b
            assert run_git(git_ext.group_view_path("group_a"), "cat-file", "-e", sha_b, check=False) is None
            assert run_git(git_ext.group_view_path("group_b"), "cat-file", "-e", sha_a, check=False) is None
            assert judge_ext.snapshot({}, view_a)["standing"]["group_a:t1"]["score"] == 42.0

        cur_a = rt.deliver("a1", after=0)["cursor"]
        sealed = {e.group: e.body for e in rt.log.iter_events() if e.kind == "judge.sealed"}
        assert sealed["group_a"]["scores"] == [42.0, 42.0, 42.0] and sealed["group_b"]["scores"] == [99.0, 99.0, 99.0]
        snap_before = {e.name: e.snapshot({}, rt.view()) for e in exts if e.name in ("channels", "issues")}

    exts2 = [ChannelsExtension(), IssuesExtension(), *load_extensions(design["extension"])[0]]
    emb2, judge2 = next(e for e in exts2 if e.name == "embargo"), next(e for e in exts2 if e.name == "judge")
    with open_rt(run_dir, design, exts2) as rt2:
        assert emb2.visible_count("group_a") == cur_a
        assert next(e for e in exts2 if e.name == "channels").snapshot({}, rt2.view()) == snap_before["channels"]
        assert next(e for e in exts2 if e.name == "issues").snapshot({}, rt2.view()) == snap_before["issues"]
        assert judge2.snapshot({}, rt2.view(viewer_seat="a1"))["standing"]["group_a:t1"]["score"] == 42.0
        assert judge2.snapshot({}, rt2.view(viewer_seat="b1"))["standing"]["group_b:t1"]["score"] == 99.0
        rt2.act("a1", act_bytes("channels.send", "ca2", {"text": "after replay"}))
        assert any(e["body"].get("text") == "after replay" for e in rt2.deliver("a1", after=cur_a)["events"])


def test_embargo_share_every_and_share_only(tmp_path: Path):
    cfg = {"embargo": True, "groups": [{"name": "ta", "branch": "ta"}, {"name": "tb", "branch": "tb"}], "seats": [{"name": "a1", "group": "ta"}, {"name": "b1", "group": "tb"}]}
    with open_rt(tmp_path / "share", cfg, [EmbargoExtension(share_every=2, share_only=["a.issues.open"]), ChannelsExtension(), IssuesExtension()]) as rt:
        rt.act("a1", act_bytes("channels.send", "m1", {"text": "private chatter"}))
        rt.act("a1", act_bytes("issues.open", "i1", {"title": "verified result"}))
        rt.step_tick()
        rt.step_tick()
        deliv_b = rt.deliver("b1", after=0, limit=100)
        releases = [e for e in deliv_b["events"] if e["kind"] == "embargo.release"]
        assert len(releases) == 1 and releases[0]["body"]["kind"] == "a.issues.open" and "private chatter" not in json.dumps(deliv_b)


def test_stagger_stall_winddown_and_wake(tmp_path: Path):
    stag_s = StaggerExtension(batch_size=4)
    with open_rt(tmp_path / "small", base_cfg(["s1", "s2"]), [stag_s]) as rt_s:
        assert stag_s.snapshot({}, rt_s.view())["dormant"] is True and stag_s.wake("s2", 1, rt_s.view(viewer_seat="s2")) == 0

    stag = StaggerExtension(batch_size=2, max_wait_seconds=60.0, max_wait_ticks=10)
    exts = [IssuesExtension(), stag, StallExtension(activity_timeout_ticks=3, heartbeat_timeout=30.0), WinddownExtension(wall_seconds_left=30.0, ticks_left=2, budget_frac=0.9), WakeExtension(max_wakes=5)]
    with open_rt(tmp_path / "policy", base_cfg(["s0", "s1", "s2", "s3"], seconds=20.0, budget={"usd": 10.0, "ticks": 5}), exts) as rt:
        assert stag.wake("s0", 1, rt.view(viewer_seat="s0")) == 0 and stag.wake("s2", 1, rt.view(viewer_seat="s2")) == 1
        rt.act("s0", act_bytes("issues.open", "o1", {"title": "Work"}))
        assert stag.wake("s2", 1, rt.view(viewer_seat="s2")) == 0

        assert rt.woke_count(rt.act("s1", act_bytes("issues.claim", "c1", {"id": "i1"})).seq) == 0
        e_cmt = rt.act("s1", act_bytes("issues.comment", "cm1", {"id": "i1", "text": "ping"}))
        assert rt.woke_count(e_cmt.seq) == 1 and rt.deliver("s0", after=e_cmt.seq - 1)["wake"] is True and rt.deliver("s2", after=e_cmt.seq - 1)["wake"] is False
        e_conf = rt.append("git_repo", "git.conflict", {"branch": "main", "commit": "a" * 40, "by": "s0", "reason": "conflict"}, key="cf1", group="all")
        assert rt.woke_count(e_conf.seq) == 1 and rt.deliver("s0", after=e_conf.seq - 1)["wake"] is True and rt.deliver("s1", after=e_conf.seq - 1)["wake"] is False

        rt.internal_charge({"call_id": "c1", "seat": "s0", "usd": 9.2, "tokens": 100})
        for _ in range(3):
            rt.step_tick()
        evs = rt.log.iter_events()
        wind = [e for e in evs if e.kind == "winddown.notice"]
        assert {"budget", "ticks", "wall"}.issubset({e.body["reason"] for e in wind})
        assert all("push and submit" not in e.body["text"].lower() for e in wind) and any(e.kind == "stall.notice" for e in evs)


def test_pages_inline_git_sutva_and_offline_viewer(tmp_path: Path):
    assert {e.name for e in load_extensions([{"use": "pages"}, {"use": "compute"}])[0]} == {"pages", "compute"}

    seed_dir = make_seed(tmp_path, {"reports/index.html": "<h1>Git</h1>\n", "reports/big.html": "x" * 600})
    git_ext, pages_ext = GitRepoExtension(seed_path=seed_dir), PagesExtension(max_pages=2, max_page_bytes=200)
    run_dir = tmp_path / "pages-run"
    cfg = {"embargo": True, "seed_path": str(seed_dir), "groups": [{"name": "ga", "branch": "ga"}, {"name": "gb", "branch": "gb"}], "seats": [{"name": "a1", "group": "ga"}, {"name": "b1", "group": "gb"}]}
    with open_rt(run_dir, cfg, [EmbargoExtension(), git_ext, pages_ext]) as rt:
        git_ext.init_store(run_dir, seed_path=seed_dir, groups=cfg["groups"], embargo_active=True)
        for key, body, kind in (
            ("p-none", {"slug": "s1", "title": "T", "format": "markdown"}, "bad_schema"),
            ("p-both", {"slug": "s1", "title": "T", "format": "html", "body": "<p>a</p>", "path": "reports/index.html"}, "bad_schema"),
            ("p-trav", {"slug": "bad", "title": "Bad", "format": "html", "path": "../secret.txt"}, "bad_path"),
            ("p-miss", {"slug": "bad", "title": "Bad", "format": "html", "path": "reports/missing.html"}, "not_found"),
            ("p-big", {"slug": "bad", "title": "Bad", "format": "html", "path": "reports/big.html"}, "too_large"),
        ):
            assert_refusal(rt, "a1", "pages.publish", key, body, kind)

        rt.act("a1", act_bytes("pages.publish", "p1", {"slug": "notes", "title": "v1", "format": "markdown", "body": "# v1"}))
        rt.act("a1", act_bytes("pages.publish", "p2", {"slug": "notes", "title": "v2", "format": "markdown", "body": "# v2"}))
        push_commit(rt, git_ext, "a1", make_commit(git_ext.store_path, git_ext.branch_tip("ga"), {"reports/index.html": b"<h1>Pushed HTML</h1>"}, author="a1"))

        rt.act("b1", act_bytes("pages.publish", "pb1", {"slug": "notes", "title": "B", "format": "markdown", "body": "group b only"}))
        rt.act("a1", act_bytes("pages.publish", "p3", {"slug": "dash", "title": "Dash", "format": "html", "path": "reports/index.html", "pin": True}))
        assert_refusal(rt, "a1", "pages.publish", "p4", {"slug": "extra", "title": "Extra", "format": "markdown", "body": "over"}, "too_many_pages", status=429)

        snap_a = pages_ext.snapshot({}, rt.view(viewer_seat="a1"))
        assert snap_a["pinned"] == "dash" and snap_a["_html"] == "<h1>Pushed HTML</h1>"
        assert next(p for p in snap_a["_pages"] if p["slug"] == "notes")["version"] == 2 and "group b only" not in json.dumps(snap_a)
        with pytest.raises(PermissionError):
            pages_ext.snapshot({"group": "gb"}, rt.view(viewer_seat="a1"))

    folded = fold_run_state(run_dir)["sections"]["pages"]
    viewer_pages = ViewerState(run_dir=run_dir).summary(force=True)["sections"]["pages"]
    assert len(folded["_pages"]) == 3 and viewer_pages["_html"] == "<h1>Pushed HTML</h1>" and len(viewer_pages["_pages"]) == 3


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
async def test_compute_passthrough_gpu_clear_embargo_and_replay(tmp_path: Path):
    run_dir = tmp_path / "comp-run"
    cfg = {"embargo": True, "groups": [{"name": "ga", "branch": "ga"}, {"name": "gb", "branch": "gb"}], "seats": [{"name": "a1", "group": "ga"}, {"name": "b1", "group": "gb"}]}
    ops_live: list[str] = []
    comp1 = ComputeExtension(max_cpu=16.0, max_memory=32768, allowed_gpus=["L4", "A10G"], max_resizes_per_seat=2)
    with open_rt(run_dir, cfg, [EmbargoExtension(), comp1]) as rt1:
        app1 = create_app(rt1, op_callback=lambda ev: ops_live.append(ev.kind))
        async with app1.router.lifespan_context(app1):
            rt1.act("a1", act_bytes("compute.resize", "r1", {"cpu": 8.0, "memory": 16384, "gpu": "L4", "reason": "train"}))
            rt1.act("a1", act_bytes("compute.resize", "r2", {"gpu": "none"}))
            assert_refusal(rt1, "a1", "compute.resize", "r3", {"cpu": 4.0}, "too_many_resizes", status=429)

            rt1.act("b1", act_bytes("compute.resize", "rb1", {"cpu": 4.0, "gpu": "A10G"}))
            await asyncio.sleep(0.05)
            snap_a = comp1.snapshot({}, rt1.view(viewer_seat="a1"))
            assert snap_a["seats"]["a1"]["resources"] == {"cpu": 8.0, "memory": 16384} and snap_a["seats"]["a1"]["resizes"] == 2 and "b1" not in snap_a["seats"]
            with pytest.raises(PermissionError):
                comp1.snapshot({"group": "gb"}, rt1.view(viewer_seat="a1"))
            assert ops_live.count("op.restart") == 3

    ops_replay: list[str] = []
    comp2 = ComputeExtension(max_cpu=16.0, max_memory=32768, allowed_gpus=["L4", "A10G"], max_resizes_per_seat=2)
    with open_rt(run_dir, cfg, [EmbargoExtension(), comp2]) as rt2:
        app2 = create_app(rt2, op_callback=lambda ev: ops_replay.append(ev.kind))
        async with app2.router.lifespan_context(app2):
            await asyncio.sleep(0.05)
            assert ops_replay == []
            assert comp2.snapshot({}, rt2.view(viewer_seat="a1"))["seats"]["a1"]["resources"] == {"cpu": 8.0, "memory": 16384}
            assert comp2.snapshot({}, rt2.view(viewer_seat="b1"))["seats"]["b1"]["resources"] == {"cpu": 4.0, "gpu": "A10G"}


def test_smoke_run_root_cause_fixes(tmp_path: Path, monkeypatch):
    """Regressions from live Modal eval-factory smoke run: auto-discover design.toml, hold_ttl=300, Harbor error tail, live.json fallback, and issue ID hints."""
    import argparse, io, shutil
    from swarmory.cli import prepare_run_config
    from swarmory.config import Limits
    from swarmory.extensions.jobs import _build_harbor_env, _summarize_harbor_error
    from swarmory.reader import iter_sqlite_events

    assert Limits().hold_ttl == 300.0
    jenv = _build_harbor_env(tmp_path, job_key="job-proxy-tok", harbor_env="modal")
    assert jenv["SWARMORY_JOB_KEY"] == "job-proxy-tok" and jenv["ANTHROPIC_API_KEY"] == "job-proxy-tok" and jenv["OPENAI_API_KEY"] == "job-proxy-tok" and jenv["GEMINI_API_KEY"] == "job-proxy-tok"
    ef = load_design(Path(__file__).resolve().parents[1] / "missions" / "eval-factory" / "design.toml")
    assert len(ef["seats"]) == 3 and "pytest" in (ef.get("sandbox", {}).get("pip") or ())

    m_dir = tmp_path / "mission_auto"
    m_dir.mkdir()
    (m_dir / "design.toml").write_text('kit = "team"\n[[seat]]\nname = "a"\nharness = "mock"\n', encoding="utf-8")
    (m_dir / "BRIEF.md").write_text("Smoke goal\n", encoding="utf-8")
    ns = argparse.Namespace(path=str(m_dir), mission=None, design=None, team=None, kit="team", goal=None, budget=None, seconds=None, sandbox="local", out=str(tmp_path / "runs"), keep_agent_docs=False)
    cfg, _rdir, _seed, _mdir, brief, staged = prepare_run_config(ns)
    try:
        assert ns.design == str((m_dir / "design.toml").resolve()) and cfg["limits"]["hold_ttl"] == 300.0 and brief == "Smoke goal\n"
    finally:
        if staged and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)

    rich_err = "\x1b[31m╭─── Traceback ───╮\x1b[0m\n" + "\n".join(f"│ {i:3d} │ filler_{i} = 'x'*40 │" for i in range(40)) + "\n╰─────────────────╯\nValidationError: task.toml invalid field\n"
    summary = _summarize_harbor_error(rich_err)
    assert "ValidationError: task.toml" in summary and "\x1b[" not in summary

    live_dir = tmp_path / "live_modal_run"
    live_dir.mkdir()
    (live_dir / "live.json").write_text(json.dumps({"url": "https://example.modal.run", "view_token": "vt-1"}), encoding="utf-8")

    class _Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _fake_urlopen(req, timeout=15.0):
        assert req.headers.get("Authorization") == "Bearer vt-1"
        return _Resp(json.dumps({"last_seq": 1, "events": [{"seq": 1, "ts": 100.0, "tick": 0, "by": "core", "kind": "sys.boot", "body": {"run_id": "r-live", "seats": []}}]}).encode())

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    evs, last_seq = iter_sqlite_events(live_dir)
    assert last_seq == 1 and len(evs) == 1 and evs[0].kind == "sys.boot"

    with open_rt(tmp_path / "iss_hint", {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "a", "group": "all"}]}, [IssuesExtension()]) as rt:
        rt.act("a", act_bytes("issues.open", "o1", {"title": "Task one"}))
        with pytest.raises(Refusal) as exc:
            rt.act("a", act_bytes("issues.claim", "c1", {"id": "99"}))
        assert "i1" in exc.value.text


def test_cli_act_body_plain_text_and_json_envelope():
    """Regression for #14 item 2: --body works as plain text on issues.open/pages.publish and keeps JSON envelope compatibility."""
    from swarmory.cli import _parse_act_body, build_parser

    def parse_cli(argv: list[str]) -> dict[str, Any]:
        ns, extra = build_parser().parse_known_args(["act", *argv])
        return _parse_act_body(ns.action, ns.json_body, ns.body, extra)

    assert parse_cli(["issues.open", "--title", "Fix bug", "--body", "Scope and files", "--tags", "calc"]) == {
        "title": "Fix bug", "tags": ["calc"], "body": "Scope and files",
    }
    assert parse_cli(["issues.open", "--title", "Empty", "--body", ""]) == {"title": "Empty", "body": ""}
    assert parse_cli(["issues.open", "--title", "Num", "--body", "123"]) == {"title": "Num", "body": "123"}
    assert parse_cli(["issues.open", "--title", "JSON literal", "--body", '{"not_envelope": true}']) == {
        "title": "JSON literal", "body": '{"not_envelope": true}',
    }
    assert parse_cli(["pages.publish", "--slug", "rep", "--title", "Rep", "--format", "markdown", "--body", "- bullet\n- item 2"]) == {
        "slug": "rep", "title": "Rep", "format": "markdown", "body": "- bullet\n- item 2",
    }
    assert parse_cli(["issues.open", "--body", '{"title": "From JSON", "body": "details"}']) == {
        "title": "From JSON", "body": "details",
    }
    assert parse_cli(["issues.open", "--json-body", '{"title": "T"}', "--body", '{"title": "literal"}']) == {
        "title": "T", "body": '{"title": "literal"}',
    }
    assert parse_cli(["channels.send", "--body", '{"text": "hello"}']) == {"text": "hello"}
    assert parse_cli(["channels.send", "--json-body", '{"channel": "general"}', "--text", "hi"]) == {
        "channel": "general", "text": "hi",
    }
    assert parse_cli(["custom.note", "--topic", "t1", "--body", "plain note"]) == {"topic": "t1", "body": "plain note"}
    assert parse_cli(["custom.note", "--json-body", '{"topic": "t1"}', "--body", "plain note"]) == {
        "topic": "t1", "body": "plain note",
    }
    assert parse_cli(["custom.note", "--body", '{"topic": "t1", "x": 2}']) == {"topic": "t1", "x": 2}
    with pytest.raises(SystemExit):
        parse_cli(["channels.send", "--body", "not json"])
    with pytest.raises(SystemExit):
        parse_cli(["channels.send", "--json-body", '{"channel": "general"}', "--body", '{"text": "hi"}'])
    with pytest.raises(SystemExit):
        parse_cli(["issues.open", "--json-body", "not json", "--title", "x"])


def test_trace_audit_regressions(tmp_path: Path):
    """Regressions from 5-agent Modal run:
    - pages.publish / pages.published must not wake the author or peers (with/without Wake & Embargo)
    - parse_harbor_results preserves multi-line Docker/Modal build error tail, strips ANSI/Rich borders, and never clips tail for long exception names
    - Modal SEAT_WORKDIR is outside /tmp so Codex PATH-alias setup succeeds cleanly
    """
    from swarmory.extensions.jobs import _format_trial_error
    from swarmory.sandboxes.modal import SEAT_WORKDIR

    assert not SEAT_WORKDIR.startswith("/tmp")

    # 1. Pages never wake author or peers (standalone, with Wake, and with Embargo in both orders)
    for label, exts in (
        ("pages-only", [PagesExtension()]),
        ("pages+wake", [PagesExtension(), WakeExtension()]),
        ("pages+embargo", [PagesExtension(), EmbargoExtension()]),
        ("embargo+pages", [EmbargoExtension(), PagesExtension()]),
    ):
        woken: list[tuple[set[str], set[str]]] = []
        cfg = {
            "embargo": "embargo" in label,
            "groups": [{"name": "ga", "branch": "ga"}, {"name": "gb", "branch": "gb"}] if "embargo" in label else [{"name": "all", "branch": "main"}],
            "seats": (
                [{"name": "dee", "group": "ga"}, {"name": "eli", "group": "ga"}, {"name": "bob", "group": "gb"}]
                if "embargo" in label else
                [{"name": "dee", "group": "all"}, {"name": "eli", "group": "all"}]
            ),
        }
        rt = Runtime(tmp_path / label, cfg, SECRETS, extensions=exts, on_commit=lambda _evs, wt, ws: woken.append((set(wt), set(ws))))
        try:
            woken.clear()
            rt.act("dee", act_bytes("pages.publish", "p1", {"slug": "dash", "title": "Dash", "format": "markdown", "body": "# Hi"}))
            assert all(not wt and not ws for wt, ws in woken), f"{label} unexpectedly woke: {woken}"
            assert rt.deliver("dee", after=0, wake_only=True)["wake"] is False
            assert rt.deliver("eli", after=0, wake_only=True)["wake"] is False
            pages_ext = next(e for e in exts if isinstance(e, PagesExtension))
            assert pages_ext.snapshot({}, rt.view(viewer_seat="eli"))["pages"][0]["slug"] == "dash"
            if "embargo" in label:
                assert pages_ext.snapshot({}, rt.view(viewer_seat="bob"))["pages"] == []
        finally:
            rt.close()

    # 2. Multi-line Harbor exception_message keeps both opening summary and failing tail without clipping end
    trial_dir = tmp_path / "harbor_out" / "circuit-switch-01__abc"
    trial_dir.mkdir(parents=True)
    multiline_err = (
        "docker compose up failed: " + ("x" * 130) + "\n"
        + "\n".join(f"#{i} building layer step {i} ..." for i in range(2, 25))
        + "\n#25 ERROR: No matching distribution found for uvicorn==0.34.0\n"
    )
    (trial_dir / "result.json").write_text(json.dumps({
        "verifier_result": None,
        "exception_info": {"exception_type": "EnvironmentStartError", "exception_message": multiline_err},
    }), encoding="utf-8")
    [tr] = parse_harbor_results(tmp_path / "harbor_out")
    assert tr["ok"] is False
    assert tr["error"].startswith("EnvironmentStartError: docker compose up failed:")
    assert tr["error"].endswith("No matching distribution found for uvicorn==0.34.0")

    # Edge cases: None/empty, Rich box borders, ANSI escapes
    assert _format_trial_error(None, "ignored") is None
    assert _format_trial_error("RuntimeError", "") == "RuntimeError"
    rich_msg = "\x1b[31m╭───────────────╮\x1b[0m\n│ \x1b[31mBuild failed\x1b[0m │\n│ Step 2 error │\n╰───────────────╯"
    formatted = _format_trial_error("RuntimeError", rich_msg)
    assert formatted == "RuntimeError: Build failed\nStep 2 error" and "\x1b[" not in formatted and "╭" not in formatted


@pytest.mark.asyncio
async def test_jobs_dedicated_executor_does_not_starve_default_to_thread(tmp_path: Path):
    """Regression: concurrent Harbor jobs must not saturate asyncio's default ThreadPoolExecutor (which serves /api/status, /api/events, git, and backups)."""
    import threading

    started, release = threading.Event(), threading.Event()
    running_n, lock = [0], threading.Lock()
    n_jobs = 8

    def slow_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
        with lock:
            running_n[0] += 1
            if running_n[0] >= n_jobs:
                started.set()
        release.wait(timeout=5.0)
        return {"ok": True, "passed": 1, "total": 1}

    jobs_ext = JobsExtension(max_concurrent_swarm=n_jobs, max_concurrent_per_seat=n_jobs, runner_fn=slow_runner)
    with open_rt(tmp_path / "exec-iso", {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "a", "group": "all"}]}, [jobs_ext]) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            for i in range(n_jobs):
                rt.act("a", act_bytes("jobs.run", f"j{i}", {"path": "t1", "agent": "oracle"}))
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 3.0), timeout=4.0)
            # Even with all n_jobs threads busy in JobsExtension, asyncio.to_thread() responds immediately!
            assert await asyncio.wait_for(asyncio.to_thread(lambda: "fast"), timeout=1.0) == "fast"
            release.set()
            await jobs_ext.drain()


def test_harbor_trial_artifacts_scrub_bounds_and_security(tmp_path: Path):
    """save_harbor_artifacts scrubs base64 images & secrets, skips binaries/symlinks, enforces bounds, and read_job_artifact blocks traversal."""
    from swarmory.extensions.jobs import list_job_artifacts, read_job_artifact, save_harbor_artifacts

    job_out = tmp_path / "harbor_out" / "j1"
    t1 = job_out / "foldpunch-01__abc1234"
    (t1 / "verifier").mkdir(parents=True)
    (t1 / "agent").mkdir(parents=True)
    (t1 / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": 0.0}}, "exception_info": None}), encoding="utf-8")
    (t1 / "verifier" / "test-stdout.txt").write_text("HEADER\n" + ("x" * 6000) + "\nFINAL_MISMATCH: detector D7\n", encoding="utf-8")
    b64_blob = "A" * 1200
    secret_key = "ada.sess1.job-deadbeef-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    (t1 / "agent" / "trajectory.json").write_text(json.dumps({
        "steps": [
            {"tool": "view", "data": b64_blob, "uri": f"data:image/png;base64,{b64_blob}"},
            {"note": f"key={secret_key} other=sk-ant-1234567890abcdef1234 modal=ak-1234567890abcdef1234 Authorization: Bearer tok_secret_999"},
        ]
    }), encoding="utf-8")
    (t1 / "agent" / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    secret_outside = tmp_path / "outside.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")
    (t1 / "verifier" / "leak.txt").symlink_to(secret_outside)

    art_dir = tmp_path / "saved" / "j1"
    assert save_harbor_artifacts(job_out, art_dir, job_key=secret_key, max_file_bytes=2048, max_job_bytes=8192) is True

    listing = list_job_artifacts(art_dir)
    assert list(listing.keys()) == ["foldpunch-01__abc1234"]
    names = {f["file"] for f in listing["foldpunch-01__abc1234"]}
    assert {"result.json", "verifier/test-stdout.txt", "agent/trajectory.json"} <= names
    assert "agent/preview.png" not in names
    assert "verifier/leak.txt" not in names

    # Base64 images and secrets (Swarmory job token, Anthropic, Modal, Bearer header) scrubbed
    traj = read_job_artifact(art_dir, trial=None, rel_file="agent/trajectory.json")
    assert traj["trial"] == "foldpunch-01__abc1234"
    assert "<omitted base64: 1200 chars>" in traj["content"]
    assert b64_blob not in traj["content"]
    for leaked in (secret_key, "sk-ant-1234567890abcdef1234", "ak-1234567890abcdef1234", "tok_secret_999"):
        assert leaked not in traj["content"]
    assert "[REDACTED]" in traj["content"]

    # Per-file truncation keeps head AND tail, --tail reads end cleanly, offset past EOF clamps cleanly
    vout = read_job_artifact(art_dir, trial=None, rel_file="verifier/test-stdout.txt")
    assert "HEADER" in vout["content"]
    assert "FINAL_MISMATCH: detector D7" in vout["content"]
    assert "[truncated" in vout["content"]
    vtail = read_job_artifact(art_dir, trial=None, rel_file="verifier/test-stdout.txt", tail=40)
    assert vtail["content"].endswith("FINAL_MISMATCH: detector D7\n")
    assert vtail["truncated"] is True
    past_eof = read_job_artifact(art_dir, trial=None, rel_file="result.json", offset=999999)
    assert past_eof["content"] == "" and past_eof["offset"] == past_eof["size"]

    # Traversal, invalid trial names, and invalid limit/offset rejected
    with pytest.raises((Refusal, ValueError)):
        read_job_artifact(art_dir, trial=None, rel_file="../../outside.txt")
    with pytest.raises(Refusal):
        read_job_artifact(art_dir, trial="../saved", rel_file="result.json")
    with pytest.raises(Refusal):
        read_job_artifact(art_dir, trial=None, rel_file="result.json", limit=0)


@pytest.mark.asyncio
async def test_jobs_snapshot_artifacts_embargo_and_backup(tmp_path: Path):
    """JobsExtension persists trial artifacts per group, serves them via snapshot(job_id/trial/file), enforces embargo, and backs them up."""
    from swarmory.extensions.jobs import save_harbor_artifacts

    def fake_runner(job: dict[str, Any], workdir: Path, timeout: float) -> dict[str, Any]:
        harbor_out = workdir.parent / "fake_harbor"
        tdir = harbor_out / f"task__{job['by']}"
        (tdir / "verifier").mkdir(parents=True)
        (tdir / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": 0.0}}}), encoding="utf-8")
        (tdir / "verifier" / "test-stdout.txt").write_text(f"failure diagnostic for {job['by']}\n", encoding="utf-8")
        saved = save_harbor_artifacts(harbor_out, Path(job["_artifacts_dir"]))
        return {"ok": False, "passed": 0, "total": 1, "has_artifacts": saved, "trials": [{"trial": tdir.name, "reward": 0.0, "ok": False, "error": None}]}

    cfg = {
        "embargo": True,
        "groups": [{"name": "g1", "branch": "g1"}, {"name": "g2", "branch": "g2"}],
        "seats": [{"name": "a1", "group": "g1"}, {"name": "b1", "group": "g2"}],
    }
    jobs_ext = JobsExtension(max_concurrent_swarm=4, max_concurrent_per_seat=2, runner_fn=fake_runner)
    bdir = tmp_path / "backup"
    with open_rt(tmp_path / "run-art", cfg, [jobs_ext]) as rt:
        app = create_app(rt, backup_dir=bdir)
        async with app.router.lifespan_context(app):
            rt.act("a1", act_bytes("jobs.run", "k1", {"path": "t1", "agent": "oracle"}))
            rt.act("b1", act_bytes("jobs.run", "k2", {"path": "t2", "agent": "oracle"}))
            await jobs_ext.drain()

            v_a1 = rt.view(viewer_seat="a1")
            v_b1 = rt.view(viewer_seat="b1")
            snap_a = jobs_ext.snapshot({"job_id": "j1"}, v_a1)
            assert snap_a["group"] == "g1" and "task__a1" in snap_a["artifacts"]
            content_a = jobs_ext.snapshot({"job_id": "j1", "file": "verifier/test-stdout.txt"}, v_a1)
            assert "failure diagnostic for a1" in content_a["content"]

            # Embargo: b1 reading j1 sees ONLY g2's j1, and requesting group="g1" raises PermissionError
            with pytest.raises(PermissionError):
                jobs_ext.snapshot({"job_id": "j1", "group": "g1", "file": "verifier/test-stdout.txt"}, v_b1)
            content_b = jobs_ext.snapshot({"job_id": "j1", "file": "verifier/test-stdout.txt"}, v_b1)
            assert content_b["group"] == "g2"
            assert "failure diagnostic for b1" in content_b["content"]
            assert "a1" not in content_b["content"]

            # Backup copies jobs/<group>/<jid> cleanly
            app.state.server_runtime.backup_now()
            assert (bdir / "jobs" / "g1" / "j1" / "task__a1" / "verifier" / "test-stdout.txt").is_file()
            assert (bdir / "jobs" / "g2" / "j1" / "task__b1" / "verifier" / "test-stdout.txt").is_file()

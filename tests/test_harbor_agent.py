"""Unit tests for Swarmory's Harbor adapter, async SyncWorkdirExtension, RunView isolation, room batching, and team prompting."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from swarmory.cli import BUILTIN_ACTION_SCHEMAS
from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.core.event_log import Event
from swarmory.extensions import BUILTIN_EXTENSIONS, IsolateExtension
from swarmory.extensions.git import GitExtension, build_tree, commit_tree, run_git
from swarmory.extensions.newsroom.room import _GIT_ROOM_CACHE, _git_room_state
from swarmory.extensions.sync_workdir import SyncWorkdirExtension
from swarmory.guide import generate_guide
from swarmory.harbor_agent import SwarmoryAgent, build_local_swarm_toml
from swarmory.launcher import AsyncLauncher
from swarmory.registry import instantiate_builtin_extension, load_extensions
from swarmory.sandboxes.local import LocalSandbox


def _secrets() -> dict[str, str]:
    return {"secret": "s", "op": "o", "view": "v", "proxy": "p"}


def _make_commit(store: Path, parent: str, files: dict[str, bytes], msg: str, author: str = "alice") -> str:
    entries = {}
    for p, data in files.items():
        raw = run_git(store, "hash-object", "-w", "--stdin", input=data, text=False)
        sha = (raw.decode() if isinstance(raw, bytes) else str(raw)).strip()
        entries[p] = ("100644", sha, len(data))
    return commit_tree(store, build_tree(store, entries), [parent], msg, author=author)


@pytest.mark.asyncio
async def test_sync_workdir_extension_async_land_and_stop_fallback(tmp_path: Path):
    from swarmory.server import create_app

    target_app = tmp_path / "app"
    target_app.mkdir()
    (target_app / "keep.txt").write_text("seed\n", encoding="utf-8")
    (target_app / "obsolete.txt").write_text("old\n", encoding="utf-8")

    git_ext = GitExtension(seed_path=target_app)
    sync_ext = SyncWorkdirExtension(target_dir=str(target_app))
    cfg = {
        "teams": [{"name": "default", "branch": "main"}],
        "agents": [{"name": "alice", "team": "default"}],
    }
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext, sync_ext])) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            store = git_ext.store_path
            seed_sha = str(run_git(store, "rev-parse", "refs/seed"))
            c1 = _make_commit(store, seed_sha, {"keep.txt": b"seed\n", "cracker.py": b"print('v1')\n"}, "add cracker")
            run_git(store, "update-ref", "refs/agents/alice/head", c1)
            git_ext.record_push(rt, "alice", c1, "refs/agents/alice/head", nbytes=64)

            rt.act("alice", json.dumps({"action": "git.land", "key": "land-1", "body": {"commit": c1, "branch": "main"}}).encode())
            for _ in range(40):
                if (target_app / "cracker.py").is_file():
                    break
                await asyncio.sleep(0.05)
            assert (target_app / "cracker.py").read_text(encoding="utf-8") == "print('v1')\n"
            assert not (target_app / "obsolete.txt").exists()
            assert (target_app / "keep.txt").read_text(encoding="utf-8") == "seed\n"

            guide = sync_ext.guide_section({"name": "alice"}, rt.view(viewer_agent="alice")) or ""
            assert str(target_app) in guide and "git.land" in guide

    # Unlanded work falls back to latest pushed agent head on stop.
    target_app2 = tmp_path / "app2"
    target_app2.mkdir()
    (target_app2 / "seed.txt").write_text("ok\n", encoding="utf-8")
    git_ext2 = GitExtension(seed_path=target_app2)
    sync_ext2 = SyncWorkdirExtension(target_dir=str(target_app2))
    with closing(Runtime(tmp_path / "run2", cfg, _secrets(), extensions=[git_ext2, sync_ext2])) as rt2:
        await git_ext2.on_start(rt2)
        await sync_ext2.on_start(rt2)
        store2 = git_ext2.store_path
        seed2 = str(run_git(store2, "rev-parse", "refs/seed"))
        c2 = _make_commit(store2, seed2, {"seed.txt": b"ok\n", "out.py": b"print('fallback')\n"}, "unlanded")
        run_git(store2, "update-ref", "refs/agents/alice/head", c2)
        await sync_ext2.on_stop(rt2, "timeout")
        assert (target_app2 / "out.py").read_text(encoding="utf-8") == "print('fallback')\n"


def test_sync_workdir_apply_event_is_noop_during_replay(tmp_path: Path):
    """Offline replay of git.landed must never write or delete files on disk."""
    target_app = tmp_path / "untouched"
    target_app.mkdir()
    (target_app / "keep.txt").write_text("original\n", encoding="utf-8")

    sync_ext = SyncWorkdirExtension(target_dir=str(target_app))
    ev = Event(seq=5, ts=1.0, tick=1, by="ext:git", to=None, team="default", kind="git.landed", body={"branch": "main", "tip": "deadbeef" * 5}, key=None, on=None)
    sync_ext.apply_event(ev)
    assert list(p.name for p in target_app.iterdir()) == ["keep.txt"]
    assert (target_app / "keep.txt").read_text(encoding="utf-8") == "original\n"


def test_build_local_swarm_toml_uses_builtin_sync_workdir(tmp_path: Path):
    for use_git in (True, False):
        raw = build_local_swarm_toml(
            model="claude-haiku-4-5",
            harness="claude-code",
            count=4,
            kit="message-board",
            use_git=use_git,
            workdir="/app",
            allow_dms=False,
            midturn_inbox=True,
            no_web=True,
        )
        p = tmp_path / f"sw_{use_git}.toml"
        p.write_text(raw, encoding="utf-8")
        design = load_design(p, kits_dir=KITS_DIR)
        assert len(design["agents"]) == 4
        assert design["no_web"] is True and design["midturn_inbox"] is True
        ext_names = [e["use"] for e in design["extension"]]
        if use_git:
            assert "sync_workdir" in ext_names
            assert "git" in ext_names
            exts, _ = load_extensions(design["extension"])
            assert any(getattr(e, "name", "") == "sync_workdir" for e in exts)
        else:
            assert "git" not in ext_names
            assert "sync_workdir" not in ext_names


def test_swarmory_agent_populate_context_post_run_reads_local_logs(tmp_path: Path):
    from harbor.agents.base import AgentContext

    logs_dir = tmp_path / "logs"
    run_dir = logs_dir / "swarmory" / "run-abc123"
    cfg = {
        "run_id": "run-abc123",
        "teams": [{"name": "default", "branch": "main"}],
        "agents": [{"name": "alice", "team": "default", "model": "claude-haiku-4-5", "harness": "claude-code"}],
    }
    with closing(Runtime(run_dir, cfg, _secrets(), extensions=[])) as rt:
        rt.internal_charge({"agent": "alice", "usd": 3.75, "tokens": 98765, "call_id": "ch-1"})
        rt.end("completed")

    ag = SwarmoryAgent(logs_dir=logs_dir, model_name="anthropic/claude-haiku-4-5", count="4", seconds="600", budget="8.5")
    ctx = AgentContext()
    ag.populate_context_post_run(ctx)
    assert ctx.cost_usd == pytest.approx(3.75)
    assert ctx.n_input_tokens == 98765
    assert (ctx.metadata or {})["swarmory"]["run_id"] == "run-abc123"
    assert (ctx.metadata or {})["swarmory"]["ended"] is True


def test_local_sandbox_git_false_sets_swarmory_workdir(tmp_path: Path):
    seed_app = tmp_path / "app"
    seed_app.mkdir()
    (seed_app / "data.txt").write_text("hello\n", encoding="utf-8")
    cfg = {
        "run_id": "run-nogit",
        "seed_path": str(seed_app),
        "teams": [{"name": "default", "branch": "main"}],
        "agents": [{"name": "alice", "team": "default", "harness": "mock", "model": "mock"}],
    }
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[])) as rt:
        launcher = AsyncLauncher(rt, LocalSandbox(), server_url="http://127.0.0.1:1", proxy_url="http://127.0.0.1:2")
        spec = launcher.build_agent_spec(cfg["agents"][0])
        assert spec["env"]["SWARMORY_WORKDIR"] == str(seed_app.resolve())


def test_team_first_prompt_and_no_dm_wording(tmp_path: Path):
    from swarmory.worker import AgentWorker

    guide = generate_guide(
        {"name": "linus", "team": "default", "model": "claude-haiku-4-5"},
        extensions=[BUILTIN_EXTENSIONS["channels"](allow_dms=False)],
        actions=BUILTIN_EXTENSIONS["channels"](allow_dms=False).actions,
        agents=[
            {"name": "linus", "team": "default", "model": "claude-haiku-4-5"},
            {"name": "wren", "team": "default", "model": "claude-haiku-4-5"},
        ],
    )
    assert "## Team Workflow" in guide
    assert "a DM" not in guide
    assert "No private DMs" in guide

    wdir = tmp_path / "agent"
    wdir.mkdir()
    (wdir / "guide.md").write_text(guide, encoding="utf-8")
    (wdir / "instruction.md").write_text("Write /app/cracker.py to solve the puzzle.\n", encoding="utf-8")

    class _FakeClient:
        url = "http://127.0.0.1:1"
        agent = "linus"
        team = "default"
        def state_overview(self) -> dict[str, Any]: return {}
        def fetch_text(self, path: str, timeout: float = 30.0) -> str: return ""

    worker = AgentWorker(
        env={
            "SWARMORY_HARNESS": "mock",
            "SWARMORY_DIR": str(wdir),
            "SWARMORY_AGENT": "linus",
            "SWARMORY_TEAM": "default",
            "SWARMORY_SERVER_URL": "http://127.0.0.1:1",
        },
        client=_FakeClient(),  # type: ignore[arg-type]
    )
    prompt = worker._build_first_prompt("", "")
    assert prompt.index("## Team Workflow") < prompt.index("## Task Brief")
    assert prompt.index("## Task Brief") < prompt.index("Write /app/cracker.py")


def test_runview_agent_role_enforces_team_isolation(tmp_path: Path):
    cfg = {
        "isolated": True,
        "teams": [{"name": "alpha", "branch": "alpha"}, {"name": "beta", "branch": "beta"}],
        "agents": [
            {"name": "a1", "team": "alpha", "role": "editor"},
            {"name": "b1", "team": "beta", "role": "reporter"},
        ],
    }
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[IsolateExtension()])) as rt:
        v_alpha = rt.view(viewer_agent="a1")
        assert v_alpha.agent_role("a1") == "editor"
        with pytest.raises(PermissionError):
            v_alpha.agent_role("b1")


def test_instantiate_builtin_extension_keeps_valid_kwargs_and_drops_unknown():
    cls = BUILTIN_EXTENSIONS["newsroom"]
    inst = instantiate_builtin_extension(cls, {"use": "newsroom", "editor": "chief", "reporters": ["r1"], "unknown_key": 123})
    assert inst.editor == "chief"
    assert inst.reporters == ("r1",)


@pytest.mark.asyncio
async def test_git_room_state_batches_blobs_and_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seed = tmp_path / "seed"
    seed.mkdir()
    for i in range(25):
        (seed / f"f{i:02d}.py").write_text(f"x = {i}\ny = {i + 1}\n", encoding="utf-8")

    git_ext = GitExtension(seed_path=seed)
    cfg = {"teams": [{"name": "default", "branch": "main"}], "agents": [{"name": "alice", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext])) as rt:
        await git_ext.on_start(rt)
        store = git_ext.store_path

    _GIT_ROOM_CACHE.clear()
    calls: list[list[str]] = []
    real_run = subprocess.run

    def _counting_run(cmd: list[str], *a: Any, **kw: Any) -> Any:
        calls.append(list(cmd))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr("swarmory.extensions.newsroom.room.subprocess.run", _counting_run)

    state1 = _git_room_state(store)
    first_call_count = len(calls)
    assert len(state1["trunk"]["files"]) == 25
    assert all(f["lines"] == 2 for f in state1["trunk"]["files"])
    # Batched: constant small number of git calls (for-each-ref, ls-tree, cat-file --batch, log), NOT 25+.
    assert first_call_count <= 5

    # Second call with unchanged refs only checks for-each-ref (1 subprocess) and hits cache (returning a copy).
    calls.clear()
    state2 = _git_room_state(store)
    assert len(calls) == 1
    assert state2 == state1
    assert state2 is not state1
    state2["trunk"]["files"].clear()
    state3 = _git_room_state(store)
    assert len(state3["trunk"]["files"]) == 25


def test_cli_builtin_action_schemas_match_builtin_extensions():
    """Every action declared by a built-in extension must appear in cli.BUILTIN_ACTION_SCHEMAS with matching field names."""
    expected: dict[str, set[str]] = {}
    for ename, cls in BUILTIN_EXTENSIONS.items():
        if ename == "verify":
            inst = cls(live_feedback=True)
        else:
            inst = cls()
        for raw_verb, fields in (getattr(inst, "actions", None) or {}).items():
            verb = raw_verb if "." in raw_verb else f"{ename}.{raw_verb}"
            expected[verb] = set(fields.keys())

    for verb, field_names in expected.items():
        assert verb in BUILTIN_ACTION_SCHEMAS, f"missing {verb!r} in cli.BUILTIN_ACTION_SCHEMAS"
        assert set(BUILTIN_ACTION_SCHEMAS[verb].keys()) == field_names, (
            f"schema drift for {verb!r}: cli={set(BUILTIN_ACTION_SCHEMAS[verb])} vs ext={field_names}"
        )


@pytest.mark.asyncio
async def test_sync_workdir_multi_land_revert_delete_and_dir_to_file_swap(tmp_path: Path):
    """Multi-land delta sync must diff from last synced commit, prune empty dirs, and survive dir->file swaps."""
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "keep.txt").write_text("seed\n", encoding="utf-8")

    live_dir = tmp_path / "live_app"
    shutil.copytree(seed, live_dir)

    git_ext = GitExtension(seed_path=seed)
    sync_ext = SyncWorkdirExtension(target_dir=str(live_dir), branch="main")
    cfg = {"agents": [{"name": "a1", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext, sync_ext])) as rt:
        await git_ext.on_start(rt)
        await sync_ext.on_start(rt)
        store = git_ext.store_path

        # Land 1: modify keep.txt, add temp.txt and sub/nested.txt
        seed_sha = str(run_git(store, "rev-parse", "refs/seed"))
        c1 = _make_commit(store, seed_sha, {"keep.txt": b"modified-in-c1\n", "temp.txt": b"ephemeral\n", "sub/nested.txt": b"nested\n"}, "c1")
        run_git(store, "update-ref", "refs/heads/main", c1)
        rt.append("ext:git", "git.landed", {"branch": "main", "tip": c1, "by": "a1"}, key="land-1", team="default")

        # Wait for land 1 to sync
        for _ in range(50):
            if (live_dir / "temp.txt").is_file():
                break
            await asyncio.sleep(0.02)
        assert (live_dir / "keep.txt").read_text(encoding="utf-8") == "modified-in-c1\n"
        assert (live_dir / "sub" / "nested.txt").is_file()

        # Land 2: revert keep.txt to seed, delete temp.txt, replace dir sub/ with regular file sub
        c2 = _make_commit(store, c1, {"keep.txt": b"seed\n", "sub": b"now-a-file\n"}, "c2")
        run_git(store, "update-ref", "refs/heads/main", c2)
        rt.append("ext:git", "git.landed", {"branch": "main", "tip": c2, "by": "a1"}, key="land-2", team="default")

        await sync_ext.on_stop(rt, "completed")
        await git_ext.on_stop(rt, "completed")

    assert (live_dir / "keep.txt").read_text(encoding="utf-8") == "seed\n"
    assert not (live_dir / "temp.txt").exists()
    assert (live_dir / "sub").is_file()
    assert (live_dir / "sub").read_text(encoding="utf-8") == "now-a-file\n"


def test_sync_workdir_symlink_deletion_preserves_target(tmp_path: Path):
    """Deleting committed symlinks must unlink the symlinks themselves without touching their targets."""
    from swarmory.extensions.sync_workdir import sync_commit_to_dir

    store = tmp_path / "store.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(store)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(store), str(work)], check=True)
    (work / "important.txt").write_text("keep-me\n", encoding="utf-8")
    (work / "keepdir").mkdir()
    (work / "keepdir" / "inside.txt").write_text("keep-dir\n", encoding="utf-8")
    os.symlink("important.txt", work / "link_to_file")
    os.symlink("keepdir", work / "link_to_dir")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=a", "-c", "user.email=a@t", "commit", "-q", "-m", "seed"], check=True)
    seed_sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)
    subprocess.run(["git", "--git-dir", str(store), "update-ref", "refs/seed", seed_sha], check=True)

    target = tmp_path / "target"
    shutil.copytree(work, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))

    (work / "link_to_file").unlink()
    (work / "link_to_dir").unlink()
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=a", "-c", "user.email=a@t", "commit", "-q", "-m", "rm-links"], check=True)
    c2 = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)

    sync_commit_to_dir(store, c2, target, base_ref="refs/seed")
    assert not (target / "link_to_file").is_symlink() and not (target / "link_to_file").exists()
    assert not (target / "link_to_dir").is_symlink() and not (target / "link_to_dir").exists()
    assert (target / "important.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert (target / "keepdir" / "inside.txt").read_text(encoding="utf-8") == "keep-dir\n"


@pytest.mark.asyncio
async def test_sync_workdir_on_stop_drains_inflight_git_land(tmp_path: Path):
    """sync_workdir.on_stop runs before git.on_stop in reversed order; it must drain in-flight lands first."""
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "base.txt").write_text("v0\n", encoding="utf-8")
    live_dir = tmp_path / "live_app"
    shutil.copytree(seed, live_dir)

    git_ext = GitExtension(seed_path=seed, verify_cmd="python3 -c 'import time; time.sleep(0.25)'")
    sync_ext = SyncWorkdirExtension(target_dir=str(live_dir), branch="main")
    cfg = {"agents": [{"name": "a1", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext, sync_ext])) as rt:
        await git_ext.on_start(rt)
        await sync_ext.on_start(rt)
        store = git_ext.store_path

        seed_sha = str(run_git(store, "rev-parse", "refs/seed"))
        sha = _make_commit(store, seed_sha, {"base.txt": b"v0\n", "late.txt": b"landed-during-shutdown\n"}, "late")
        run_git(store, "update-ref", "refs/agents/a1/head", sha)
        git_ext.record_push(rt, "a1", sha, "refs/agents/a1/head", nbytes=64)

        rt.act("a1", json.dumps({"action": "git.land", "key": "l1", "body": {"branch": "main", "commit": sha}}).encode())
        # Immediately stop in server.py's reversed order: sync_workdir BEFORE git!
        await sync_ext.on_stop(rt, "completed")
        await git_ext.on_stop(rt, "completed")

    assert (live_dir / "late.txt").read_text(encoding="utf-8") == "landed-during-shutdown\n"


def test_populate_context_post_run_mtime_corrupt_and_token_usage(tmp_path: Path):
    """populate_context_post_run picks newest mtime (not alphabetical hex), splits token usage, and survives corrupt sqlite."""
    from harbor.agents.base import AgentContext
    from swarmory.harbor_agent import SwarmoryAgent

    logs_dir = tmp_path / "logs"
    # Older run with alphabetically LARGER hex name
    old_run = logs_dir / "swarmory" / "run-ffffffff"
    cfg = {"agents": [{"name": "worker-1", "team": "default"}]}
    with closing(Runtime(old_run, cfg, _secrets())) as rt:
        rt.internal_charge({"call_id": "old", "agent": "worker-1", "usd": 9.99, "tokens": 9999})

    # Newer run with alphabetically SMALLER hex name and detailed usage breakdown
    new_run = logs_dir / "swarmory" / "run-00000001"
    with closing(Runtime(new_run, cfg, _secrets())) as rt:
        rt.internal_charge({
            "call_id": "new1",
            "agent": "worker-1",
            "usd": 0.42,
            "usage": {"input": 1000, "cached": 400, "written": 200, "written_1h": 50, "output": 350},
        })

    os.utime(old_run / "events.sqlite", (1000.0, 1000.0))
    os.utime(new_run / "events.sqlite", (2000.0, 2000.0))

    agent = SwarmoryAgent(logs_dir=logs_dir, model_name="anthropic/claude-haiku-4-5")
    ctx = AgentContext()
    agent.populate_context_post_run(ctx)
    assert ctx.cost_usd == pytest.approx(0.42)
    assert ctx.n_input_tokens == 1650  # 1000 + 400 + 200 + 50
    assert ctx.n_cache_tokens == 400
    assert ctx.n_output_tokens == 350
    assert ctx.metadata["swarmory"]["run_id"] == "run-00000001"

    # Corrupted newest sqlite must not crash Harbor's _sync_agent_output
    bad_logs = tmp_path / "bad_logs"
    bad_run = bad_logs / "swarmory" / "run-bad12345"
    bad_run.mkdir(parents=True)
    (bad_run / "events.sqlite").write_bytes(b"not a valid sqlite file")
    bad_agent = SwarmoryAgent(logs_dir=bad_logs, model_name="anthropic/claude-haiku-4-5")
    bad_ctx = AgentContext()
    bad_agent.populate_context_post_run(bad_ctx)
    assert bad_ctx.cost_usd is None


def test_container_bootstrap_and_shell_portability(tmp_path: Path):
    """Bootstrap covers apt/dnf/apk including bash, nodejs, and pip; POSIX sh fallback preserves exit codes."""
    from swarmory.sandboxes.harbor import container_bootstrap_cmd

    cmd_cc = container_bootstrap_cmd("claude-code", server_deps=True)
    assert "apk add --no-cache bash git ca-certificates curl procps python3 py3-pip" in cmd_cc
    assert "dnf install -y bash git ca-certificates curl procps-ng python3 python3-pip" in cmd_cc
    assert "python3-pip" in cmd_cc
    assert "apk add --no-cache nodejs npm" in cmd_cc
    assert "rpm.nodesource.com/setup_22.x" in cmd_cc

    # Verify both bash -c and POSIX sh fallback propagate non-zero exit codes across `| tee`
    log_file = tmp_path / "out.log"
    sh_cmd = (
        f"rcf=$(mktemp); "
        f"(sh -c 'echo boom; exit 42' 2>&1; printf '%s' $? > \"$rcf\") | tee {log_file}; "
        f"rc=$(cat \"$rcf\"); rm -f \"$rcf\"; exit \"$rc\""
    )
    proc = subprocess.run(["sh", "-c", sh_cmd], capture_output=True, text=True)
    assert proc.returncode == 42
    assert "boom" in log_file.read_text(encoding="utf-8")


def test_modal_extension_epilogue_seconds_defaults_and_override():
    from swarmory.sandboxes.modal_cloud import _extension_epilogue_seconds

    assert _extension_epilogue_seconds({"use": "newsroom"}) == 300.0
    assert _extension_epilogue_seconds({"use": "newsroom", "epilogue_seconds": 0}) == 0.0
    assert _extension_epilogue_seconds({"use": "newsroom", "epilogue_seconds": 45}) == 45.0
    assert _extension_epilogue_seconds({"use": "channels"}) == 0.0


def test_guide_team_workflow_omits_general_without_channels():
    from swarmory.guide import generate_guide

    agents = [
        {"name": "w1", "team": "default", "role": "worker"},
        {"name": "w2", "team": "default", "role": "worker"},
    ]
    guide = generate_guide(agents[0], extensions=[], actions={}, design={}, agents=agents)
    assert "## Team Workflow" in guide
    assert "#general" not in guide


def test_runview_iter_events_isolation_hardening(tmp_path: Path):
    """RunView.iter_events must enforce team, internal-kind, private-score, and intra-team privacy boundaries."""
    from swarmory.extensions.channels import ChannelsExtension
    from swarmory.extensions.isolate import IsolateExtension
    from swarmory.extensions.verify import VerifyExtension

    cfg = {
        "agents": [
            {"name": "a1", "team": "teamA"},
            {"name": "a2", "team": "teamA"},
            {"name": "a3", "team": "teamA"},
            {"name": "b1", "team": "teamB"},
        ]
    }
    exts = [IsolateExtension(), GitExtension(), ChannelsExtension(allow_dms=True), VerifyExtension(live_feedback=False)]
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=exts)) as rt:
        # Team A public message
        rt.act("a1", json.dumps({"action": "channels.send", "key": "k1", "body": {"channel": "general", "text": "hello-A"}}).encode())
        # Team B public message
        rt.act("b1", json.dumps({"action": "channels.send", "key": "k2", "body": {"channel": "general", "text": "SECRET_B"}}).encode())
        # Adversarial events: team=None by b1, team=teamB by a1, op.budget for teamB, private verify.score
        rt.append("b1", "custom.leak1", {"msg": "SECRET_NONE_TEAM"}, key="l1", to="all", team=None)
        rt.append("a1", "custom.leak2", {"msg": "SECRET_CROSS_TEAM"}, key="l2", team="teamB")
        rt.append("op", "op.budget", {"scope": "team/teamB", "limits": {"usd": 12.0}}, key="l3", team=None)
        rt.append("ext:verify", "verify.score", {"score": 0.99, "private": True}, key="l4", team="teamA")
        # Intra-team private events targeting a2 (must NOT leak to viewer_agent=a1)
        rt.append("op", "op.steer", {"text": "PRIVATE_STEER_A2"}, key="l5", to="a2", team="teamA")
        rt.act("a3", json.dumps({"action": "channels.send", "key": "k3", "to": "a2", "body": {"text": "PRIVATE_DM_A3_A2"}}).encode())

        evs_a1 = rt.view(viewer_agent="a1").iter_events(after=0, limit=100)
        blob_a1 = json.dumps([e.to_dict() for e in evs_a1])
        assert "hello-A" in blob_a1
        for forbidden in ("SECRET_B", "SECRET_NONE_TEAM", "SECRET_CROSS_TEAM", "team/teamB", "0.99", "PRIVATE_STEER_A2", "PRIVATE_DM_A3_A2"):
            assert forbidden not in blob_a1
        assert all(e.kind not in ("sys.boot", "op.budget", "verify.score") for e in evs_a1)

        # Flood Team B with events and verify limit=1 for a1 still returns Team A's event
        for i in range(5):
            rt.act("b1", json.dumps({"action": "channels.send", "key": f"kb{i}", "body": {"channel": "general", "text": f"spamB-{i}"}}).encode())
        evs_a1_lim = rt.view(viewer_agent="a1").iter_events(after=0, limit=1)
        assert len(evs_a1_lim) == 1 and evs_a1_lim[0].body.get("text") == "hello-A"


def test_git_room_state_special_filenames_binary_dedup_and_nonblob(tmp_path: Path):
    """_git_room_state handles UTF-8/quote/tab paths, case-insensitive binary exts, NUL bytes, dup SHAs, and non-blob batch queries."""
    from swarmory.extensions.newsroom.room import _GIT_ROOM_CACHE, _batch_blob_line_counts, _git_room_state

    store = tmp_path / "store.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(store)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(store), str(work)], check=True)
    (work / "café_résumé.txt").write_text("l1\nl2\n", encoding="utf-8")
    (work / 'quote"file.txt').write_text("one\ntwo\nthree", encoding="utf-8")
    (work / "tab\tfile.txt").write_text("single\n", encoding="utf-8")
    # Same content across uppercase .PNG, lowercase .png, and a text file to test duplicate blob SHA handling
    shared_payload = b"line1\nline2\nline3\n"
    (work / "IMG_UPPER.PNG").write_bytes(shared_payload)
    (work / "img.png").write_bytes(shared_payload)
    (work / "shared.txt").write_bytes(shared_payload)
    (work / "raw_binary.dat").write_bytes(b"\x89PNG\r\n\x00\x01\nline2\n")

    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=a", "-c", "user.email=a@t", "commit", "-q", "-m", "init"], check=True)
    c1 = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True)

    # Also test unmerged agent branch with special filename
    (work / "café_branch.txt").write_text("branch\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=a1", "-c", "user.email=a1@t", "commit", "-q", "-m", "br"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/agents/a1/head"], check=True)

    _GIT_ROOM_CACHE.clear()
    st = _git_room_state(store)
    by_path = {f["path"]: f for f in st["trunk"]["files"]}
    assert "café_résumé.txt" in by_path and by_path["café_résumé.txt"]["lines"] == 2
    assert 'quote"file.txt' in by_path and by_path['quote"file.txt']["lines"] == 3
    assert "tab\tfile.txt" in by_path and by_path["tab\tfile.txt"]["lines"] == 1
    assert by_path["shared.txt"]["lines"] == 3
    assert by_path["IMG_UPPER.PNG"]["lines"] is None
    assert by_path["img.png"]["lines"] is None
    assert by_path["raw_binary.dat"]["lines"] is None
    assert "café_résumé.txt" in st["trunk"]["recent_commits"][0]["files"]
    assert "tab\tfile.txt" in st["trunk"]["recent_commits"][0]["files"]
    assert st["branches"][0]["changed_files"] == ["café_branch.txt"]

    # Non-blob SHA before a valid blob SHA must not desync _batch_blob_line_counts
    blob_sha = subprocess.run(["git", "--git-dir", str(store), "rev-parse", f"{c1}:shared.txt"], capture_output=True, text=True, check=True).stdout.strip()
    counts = _batch_blob_line_counts(store, [c1, blob_sha])
    assert counts == {blob_sha: 3}


@pytest.mark.asyncio
async def test_newsroom_isolation_and_async_inbox_context(tmp_path: Path):
    """Under IsolateExtension, Newsroom read_state and async_inbox_context must not leak Team B notes, editions, or branches."""
    from swarmory.extensions.isolate import IsolateExtension
    from swarmory.extensions.newsroom import NewsroomExtension

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")

    git_ext = GitExtension(seed_path=seed)
    nr = NewsroomExtension()
    cfg = {
        "teams": [{"name": "teamA"}, {"name": "teamB"}],
        "agents": [
            {"name": "edA", "team": "teamA", "role": "editor", "read_only": True},
            {"name": "wA", "team": "teamA", "role": "worker"},
            {"name": "edB", "team": "teamB", "role": "editor", "read_only": True},
            {"name": "wB", "team": "teamB", "role": "worker"},
        ],
    }
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[IsolateExtension(), git_ext, nr])) as rt:
        await git_ext.on_start(rt)
        store = git_ext.store_path

        # Push an unmerged branch for wB containing a secret filename
        seed_sha = str(run_git(store, "rev-parse", "refs/seed"))
        sha_b = _make_commit(store, seed_sha, {"app.py": b"x = 1\n", "teamB_secret.py": b"SECRET = 1\n"}, "secretB")
        run_git(store, "update-ref", "refs/agents/wB/head", sha_b)

        # Both teams record notes, facts, and publish the same slug "overview"
        rt.act("wA", json.dumps({"action": "newsroom.note", "key": "na", "body": {"beat": "core", "what": "TEAM_A_WORK", "why": "ok", "proof": "tests"}}).encode())
        rt.act("wB", json.dumps({"action": "newsroom.note", "key": "nb", "body": {"beat": "core", "what": "TEAM_B_SECRET_WORK", "why": "ok", "proof": "tests"}}).encode())
        rt.act("edA", json.dumps({"action": "newsroom.publish", "key": "pa", "body": {"slug": "overview", "title": "Team A", "format": "markdown", "scope": "global", "body": "# Team A"}}).encode())
        rt.act("edB", json.dumps({"action": "newsroom.publish", "key": "pb", "body": {"slug": "overview", "title": "Team B", "format": "markdown", "scope": "global", "body": "# Team B Secret"}}).encode())

        view_a = rt.view(viewer_agent="edA")
        st_a = nr.read_state({}, view_a)
        assert [n["what"] for n in st_a["notes"]] == ["TEAM_A_WORK"]
        assert [p["title"] for p in st_a["interfaces"]] == ["Team A"]

        md_a = await nr.async_inbox_context("edA", view_a)
        assert md_a is not None
        assert "TEAM_A_WORK" in md_a
        for forbidden in ("TEAM_B_SECRET_WORK", "Team B", "teamB_secret.py", "wB"):
            assert forbidden not in md_a

        # Even if refs/heads/teamA does not exist while refs/heads/teamB has secret commits,
        # _git_room_state must never fall back to Team B's trunk branch when allowed_agents is scoped.
        run_git(store, "update-ref", "refs/heads/teamB", sha_b)
        run_git(store, "update-ref", "-d", "refs/heads/teamA")
        _GIT_ROOM_CACHE.clear()
        scoped_git = _git_room_state(store, default_branch="teamA", allowed_agents=frozenset({"edA", "wA"}))
        assert scoped_git["trunk"]["branch"] == "teamA"
        assert scoped_git["trunk"]["files"] == []
        assert scoped_git["trunk"]["recent_commits"] == []
        assert scoped_git["branches"] == []
        await git_ext.on_stop(rt, "completed")


def test_instantiate_builtin_extension_object_init_and_channels_before(tmp_path: Path):
    """instantiate_builtin_extension handles classes inheriting object.__init__; channels --before parses signed ints cleanly."""
    from swarmory.extensions.channels import ChannelsExtension
    from swarmory.registry import instantiate_builtin_extension

    class PlainExt:
        name = "plain"

    inst = instantiate_builtin_extension(PlainExt, {"use": "plain", "unknown_opt": 123}, store_path=None)
    assert isinstance(inst, PlainExt)

    ch = ChannelsExtension()
    cfg = {"agents": [{"name": "a1", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[ch])) as rt:
        rt.act("a1", json.dumps({"action": "channels.send", "key": "m1", "body": {"channel": "general", "text": "hello"}}).encode())
        snap_neg = ch.read_state({"channel": "general", "before": -5}, rt.view(viewer_agent="a1"))
        assert snap_neg["messages"] == []
        with pytest.raises(ValueError):
            ch.read_state({"channel": "general", "before": "not-an-int"}, rt.view(viewer_agent="a1"))

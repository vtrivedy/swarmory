"""Unit tests for Swarmory's Harbor adapter, async SyncWorkdirExtension, RunView isolation, room batching, and team prompting."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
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

    # Second call with unchanged refs only checks for-each-ref (1 subprocess) and hits cache.
    calls.clear()
    state2 = _git_room_state(store)
    assert len(calls) == 1
    assert state2 is state1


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

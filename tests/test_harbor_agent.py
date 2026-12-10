"""Unit tests for Swarmory's Harbor BaseAgent adapter and live WORKDIR sync."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
from typing import Any

import pytest

from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.extensions.git import GitExtension, build_tree, commit_tree, run_git
from swarmory.harbor_agent import (
    SwarmoryAgent,
    SyncWorkdirExtension,
    build_local_swarm_toml,
    sync_commit_to_dir,
)
from swarmory.registry import load_extensions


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
async def test_sync_workdir_extension_syncs_on_land_and_falls_back_on_stop(tmp_path: Path):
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
            # 1. Agent pushes and lands -> SyncWorkdirExtension immediately updates target_app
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

            # Guide explains isolated clone vs /app sync
            guide = sync_ext.guide_section({"name": "alice"}, rt.view(viewer_agent="alice")) or ""
            assert str(target_app) in guide and "git.land" in guide

    # 2. If nobody lands onto main, on_stop falls back to the latest pushed agent head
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


def test_build_local_swarm_toml_loads_cleanly_for_both_git_modes(tmp_path: Path):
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
            assert any("SyncWorkdirExtension" in u for u in ext_names)
            assert "git" in ext_names
        else:
            assert "git" not in ext_names


def test_swarmory_agent_init_and_sync_without_harbor_import(tmp_path: Path):
    ag = SwarmoryAgent(
        logs_dir=tmp_path / "logs",
        model_name="anthropic/claude-haiku-4-5",
        count="4",
        seconds="600",
        budget="8.5",
        git="true",
        allow_dms="false",
        midturn_inbox="true",
    )
    assert ag.name() == "swarmory"
    assert ag._model == "claude-haiku-4-5"
    assert ag._harness == "claude-code"
    assert ag._count == 4 and ag._seconds == 600 and ag._budget == 8.5
    assert ag._use_git is True and ag._allow_dms is False and ag._midturn_inbox is True


@pytest.mark.asyncio
async def test_populate_from_container_parses_spend_and_tokens(tmp_path: Path):
    from types import SimpleNamespace
    from harbor.agents.base import AgentContext

    ag = SwarmoryAgent(logs_dir=tmp_path / "logs", model_name="anthropic/claude-haiku-4-5")
    captured: list[str] = []

    class _FakeEnv:
        async def exec(self, cmd: str, **kw: Any) -> Any:
            captured.append(cmd)
            return SimpleNamespace(
                return_code=0,
                stdout='{"run_id": "run-abc", "tick": 12, "ended": true, "spent": {"usd": 4.12, "tokens": 123456}}\n',
            )

    ctx = AgentContext()
    await ag._populate_from_container(_FakeEnv(), ctx)
    assert captured and "python3 -c" in captured[0]
    assert ctx.cost_usd == pytest.approx(4.12)
    assert ctx.n_input_tokens == 123456
    assert (ctx.metadata or {})["swarmory"]["run_id"] == "run-abc"

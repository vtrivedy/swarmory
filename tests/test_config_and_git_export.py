"""Tests for flat plugins=[...] config, Git.export_dir LIFO finalization, and structured Harbor designs."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
from typing import Any

import pytest

from swarmory.config import KITS_DIR, load_design, parse_agents_spec
from swarmory.core import BaseExtension, Runtime
from swarmory.extensions.git import Git
from swarmory.gitutil import build_tree, commit_tree, run_git
from swarmory.harbor_agent import SwarmoryAgent
from swarmory.run import RunOptions, prepare_run_config
from swarmory.server import create_app


def _secrets() -> dict[str, str]:
    return {"secret": "s" * 32, "op": "o", "view": "v", "proxy": "p"}


def _commit(store: Path, parent: str, files: dict[str, bytes], msg: str, author: str = "alice") -> str:
    entries = {}
    for p, data in files.items():
        raw = run_git(store, "hash-object", "-w", "--stdin", input=data, text=False)
        sha = (raw.decode() if isinstance(raw, bytes) else str(raw)).strip()
        entries[p] = ("100644", sha, len(data))
    return commit_tree(store, build_tree(store, entries), [parent], msg, author=author)


def test_flat_plugins_config_aliases_and_defaults() -> None:
    d1 = load_design({
        "plugins": ["board", "tasks", "git"],
        "agent": [{"name": "alice", "harness": "mock", "model": "mock"}],
    }, kits_dir=KITS_DIR)
    names1 = [e["use"] for e in d1["extension"]]
    assert names1 == ["message-board", "board", "task-board", "git"]
    mb = next(e for e in d1["extension"] if e["use"] == "message-board")
    assert mb["allow_dms"] is True and mb["channels"] is False

    # Star topology inline override merges into message-board without duplicate.
    d2 = load_design({
        "delivery": "pull",
        "plugins": [
            {"use": "message-board", "topology": "star", "hub": "lead"},
            "board",
        ],
        "agent": [
            {"name": "lead", "harness": "mock", "model": "mock"},
            {"name": "w1", "harness": "mock", "model": "mock"},
        ],
    }, kits_dir=KITS_DIR)
    mbs = [e for e in d2["extension"] if e["use"] == "message-board"]
    assert len(mbs) == 1
    assert mbs[0]["topology"] == "star"
    assert mbs[0]["hub"] == "lead"
    assert mbs[0]["wake_on_message"] is False

    # Disabling message-board via plugins works cleanly.
    d3 = load_design({
        "plugins": [{"use": "message-board", "enabled": False}, "board"],
        "agent": [{"name": "solo", "harness": "mock", "model": "mock"}],
    }, kits_dir=KITS_DIR)
    assert [e["use"] for e in d3["extension"]] == ["board"]
    assert "message-board" in d3["disabled_extensions"]


def test_run_options_plugins_and_delivery(tmp_path: Path) -> None:
    prep = prepare_run_config(RunOptions(
        agents="mock:mock=2",
        plugins="board,git",
        delivery="turn_boundary",
        stop_when_idle=True,
        out=str(tmp_path / "runs"),
    ))
    ext_names = [e["use"] for e in prep.config["extension"]]
    assert ext_names == ["message-board", "board", "git"]
    assert prep.config["delivery"] == "turn_boundary"
    assert prep.config["midturn_inbox"] is False
    assert prep.config["stop_when_idle"] is True


@pytest.mark.asyncio
async def test_git_export_dir_runs_after_dependent_extension_on_stop(tmp_path: Path) -> None:
    """LIFO stop order: dependent extension promotes winning team branch to main BEFORE Git exports main."""
    target_app = tmp_path / "app"
    target_app.mkdir()
    (target_app / "answer.txt").write_text("seed\n", encoding="utf-8")

    class PromoterExt(BaseExtension):
        name = "promoter"
        needs = ("git",)

        async def on_stop(self, rt: Any, reason: str) -> None:
            from swarmory.core import unwrap_runtime
            sync_rt = unwrap_runtime(rt)
            git = sync_rt.ext("git")
            tip = git.branch_tip("t1")
            assert tip is not None
            run_git(git.store_path, "update-ref", "refs/heads/main", tip)

    git_ext = Git(seed_path=target_app, default_branch="main", export_dir=target_app)
    promo = PromoterExt()
    cfg = {
        "teams": [{"name": "t1", "branch": "t1"}, {"name": "t2", "branch": "t2"}],
        "agents": [
            {"name": "a1", "team": "t1"},
            {"name": "a2", "team": "t2"},
        ],
    }
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext, promo])) as rt:
        app = create_app(rt)
        async with app.router.lifespan_context(app):
            seed_sha = git_ext.seed_sha()
            assert seed_sha is not None
            c1 = _commit(git_ext.store_path, seed_sha, {"answer.txt": b"promoted-winner\n"}, "win", author="a1")
            run_git(git_ext.store_path, "update-ref", "refs/heads/t1", c1)
        # On lifespan exit, PromoterExt.on_stop promotes t1 -> main, then Git.on_stop exports main -> target_app!
        assert (target_app / "answer.txt").read_text(encoding="utf-8") == "promoted-winner\n"
        ev_kinds = [e.kind for e in rt.log.iter_events()]
        assert "git.exported" in ev_kinds


def test_swarmory_agent_structured_design_json_and_plugins(tmp_path: Path) -> None:
    ag = SwarmoryAgent(
        logs_dir=tmp_path / "logs",
        agents="claude-code:claude-opus-5-5=1,codex:gpt-6.1-terra=2",
        plugins="board,git",
        delivery="turn_boundary",
        stop_when_idle=True,
    )
    raw = ag._build_design_dict(workdir="/app", include_export=True)
    norm = load_design(raw, kits_dir=KITS_DIR)
    assert [e["use"] for e in norm["extension"]] == ["message-board", "board", "git"]
    git_entry = next(e for e in norm["extension"] if e["use"] == "git")
    assert git_entry["export_dir"] == "/app"
    assert git_entry["fallback_to_agent_head"] is True
    assert norm["stop_when_idle"] is True
    assert norm["delivery"] == "turn_boundary"
    assert len(norm["agents"]) == 3

    # Custom JSON config also loads cleanly and attaches git.export_dir without TOML string manipulation.
    cfg_json = tmp_path / "custom.json"
    cfg_json.write_text(json.dumps({
        "plugins": ["board", "git"],
        "agent": [{"name": "a1", "harness": "mock", "model": "mock"}],
    }), encoding="utf-8")
    ag2 = SwarmoryAgent(logs_dir=tmp_path / "logs2", config_path=str(cfg_json), stop_when_idle=True)
    raw2 = ag2._build_design_dict(workdir="/workspace", include_export=True)
    norm2 = load_design(raw2, kits_dir=KITS_DIR)
    git2 = next(e for e in norm2["extension"] if e["use"] == "git")
    assert git2["export_dir"] == "/workspace"
    assert norm2["stop_when_idle"] is True

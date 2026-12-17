"""Unit tests for Swarmory's Harbor SwarmoryAgent adapter, pure SyncWorkdirExtension, container bootstrap, verifier_dir prep, and team prompting."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace
import time
from typing import Any

import pytest

from swarmory.cli import build_parser
from swarmory.run import RunOptions, prepare_run_config
from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.core.event_log import Event
from swarmory.extensions import BUILTIN_EXTENSIONS
from swarmory.extensions.message_board import MessageBoard
from swarmory.extensions.sync_workdir import SyncWorkdirExtension, sync_commit_to_dir
from swarmory.gitutil import build_tree, commit_tree, run_git
from swarmory.guide import generate_guide
from swarmory.harbor_agent import SwarmoryAgent, build_local_swarm_toml
from swarmory.launcher import AsyncLauncher
from swarmory.registry import load_extensions
from swarmory.sandboxes.local import LocalSandbox
from swarmory.extensions.git import Git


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
async def test_sync_workdir_extension_async_merge_and_stop_fallback(tmp_path: Path):
    from swarmory.server import create_app

    target_app = tmp_path / "app"
    target_app.mkdir()
    (target_app / "keep.txt").write_text("seed\n", encoding="utf-8")
    (target_app / "obsolete.txt").write_text("old\n", encoding="utf-8")

    git_ext = Git(seed_path=target_app)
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

            rt.act("alice", json.dumps({"action": "git.merge", "key": "merge-1", "body": {"commit": c1, "branch": "main"}}).encode())
            for _ in range(40):
                if (target_app / "cracker.py").is_file():
                    break
                await asyncio.sleep(0.05)
            assert (target_app / "cracker.py").read_text(encoding="utf-8") == "print('v1')\n"
            assert not (target_app / "obsolete.txt").exists()
            assert (target_app / "keep.txt").read_text(encoding="utf-8") == "seed\n"

            guide = sync_ext.guide_md({"name": "alice"}, rt.view(viewer_agent="alice"))
            assert str(target_app) in guide and "sync into" in guide

    # Unmerged work falls back to latest pushed agent head on stop.
    target_app2 = tmp_path / "app2"
    target_app2.mkdir()
    (target_app2 / "seed.txt").write_text("ok\n", encoding="utf-8")
    git_ext2 = Git(seed_path=target_app2)
    sync_ext2 = SyncWorkdirExtension(target_dir=str(target_app2), fallback_to_agent_head=True)
    with closing(Runtime(tmp_path / "run2", cfg, _secrets(), extensions=[git_ext2, sync_ext2])) as rt2:
        rt2.bind_service_loop(asyncio.get_running_loop())
        await git_ext2.on_start(rt2)
        await sync_ext2.on_start(rt2)
        store2 = git_ext2.store_path
        seed2 = str(run_git(store2, "rev-parse", "refs/seed"))
        c2 = _make_commit(store2, seed2, {"seed.txt": b"ok\n", "out.py": b"print('fallback')\n"}, "unmerged")
        run_git(store2, "update-ref", "refs/agents/alice/head", c2)
        git_ext2.record_push(rt2, "alice", c2, "refs/agents/alice/head")
        await sync_ext2.on_stop(rt2, "timeout")
        await git_ext2.on_stop(rt2, "timeout")
        assert (target_app2 / "out.py").read_text(encoding="utf-8") == "print('fallback')\n"


def test_sync_workdir_apply_event_is_noop_during_replay(tmp_path: Path):
    """Offline replay of git.merged must never write or delete files on disk."""
    target_app = tmp_path / "untouched"
    target_app.mkdir()
    (target_app / "keep.txt").write_text("original\n", encoding="utf-8")

    sync_ext = SyncWorkdirExtension(target_dir=str(target_app))
    ev = Event(seq=5, ts=1.0, tick=1, by="git", kind="git.merged", key="", on=None, to=None, team="default", body={"branch": "main", "tip": "deadbeef" * 5}, meta={})
    sync_ext.apply_event(ev)
    assert [p.name for p in target_app.iterdir()] == ["keep.txt"]
    assert (target_app / "keep.txt").read_text(encoding="utf-8") == "original\n"


def test_build_local_swarm_toml_uses_builtin_sync_workdir(tmp_path: Path):
    for use_git in (True, False):
        raw = build_local_swarm_toml(
            model="claude-haiku-4-5",
            harness="claude-code",
            count=4,
            kit="team",
            use_git=use_git,
            workdir="/app",
            allow_dms=False,
            midturn_inbox=True,
            no_web=True,
        )
        assert 'use = "ui"' not in raw
        p = tmp_path / f"sw_{use_git}.toml"
        p.write_text(raw, encoding="utf-8")
        design = load_design(p, kits_dir=KITS_DIR)
        assert len(design["agents"]) == 4
        assert design["no_web"] is True and design["midturn_inbox"] is True
        ext_names = [e["use"] for e in design["extension"]]
        if use_git:
            assert {"git", "sync_workdir"} <= set(ext_names)
            assert not design.get("sandbox", {}).get("shared_workdir")
            exts, _ = load_extensions(design["extension"])
            assert any(getattr(e, "name", "") == "sync_workdir" for e in exts)
        else:
            assert design["sandbox"]["shared_workdir"]
            assert set(ext_names) == {"message-board"}
    with_tasks = load_design(tomllib.loads(build_local_swarm_toml(
        model="claude-haiku-4-5", harness="claude-code", count=2, kit="team",
        use_git=False, workdir="/app", allow_dms=True, midturn_inbox=True, no_web=True, tasks=True,
    )), kits_dir=KITS_DIR)
    assert {e["use"] for e in with_tasks["extension"]} == {"message-board", "task-board"}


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


def test_swarmory_agent_resolve_credentials_codex_and_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in ("CLAUDE_FORCE_OAUTH", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_AUTH_JSON", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"tokens":{"access_token":"codex-tok","account_id":"acct-1"}}', encoding="utf-8")
    monkeypatch.setenv("CODEX_AUTH_JSON", str(auth_file))

    ag_codex = SwarmoryAgent(logs_dir=tmp_path / "l1", model_name="openai/gpt-5.4")
    env_out, use_sub = ag_codex._resolve_credentials()
    assert use_sub is True
    assert '"access_token":"codex-tok"' in env_out["CODEX_AUTH_JSON"]

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    # Unrelated CODEX_AUTH_JSON on host must NOT flip claude-code into --subscription mode when ANTHROPIC_API_KEY is set.
    ag_claude_api = SwarmoryAgent(logs_dir=tmp_path / "l1b", model_name="anthropic/claude-haiku-4-5")
    env_api, sub_api = ag_claude_api._resolve_credentials()
    assert sub_api is False and env_api == {"ANTHROPIC_API_KEY": "sk-ant-test"}

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-test")
    ag_claude_sub = SwarmoryAgent(logs_dir=tmp_path / "l2", model_name="anthropic/claude-haiku-4-5", subscription="true")
    env_sub, sub_flag = ag_claude_sub._resolve_credentials()
    assert sub_flag is True and env_sub["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test" and "ANTHROPIC_API_KEY" not in env_sub

    # Unrelated CLAUDE_CODE_OAUTH_TOKEN / CODEX_AUTH_JSON must NOT flip agy + GEMINI_API_KEY into --subscription mode.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    ag_agy = SwarmoryAgent(logs_dir=tmp_path / "l3", model_name="google/gemini-2.5-pro")
    env_agy, sub_agy = ag_agy._resolve_credentials()
    assert sub_agy is False and env_agy == {"GEMINI_API_KEY": "gem-test-key"}

    # Unrelated CLAUDE_CODE_OAUTH_TOKEN must NOT flip codex + OPENAI_API_KEY into --subscription mode.
    monkeypatch.delenv("CODEX_AUTH_JSON", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-test")
    ag_codex_api = SwarmoryAgent(logs_dir=tmp_path / "l4", model_name="openai/gpt-5.4")
    env_oai, sub_oai = ag_codex_api._resolve_credentials()
    assert sub_oai is False and env_oai == {"OPENAI_API_KEY": "sk-oai-test"}
    with pytest.raises(ValueError, match="CODEX_AUTH_JSON"):
        SwarmoryAgent(logs_dir=tmp_path, harness="codex", subscription=True)._resolve_credentials()
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        SwarmoryAgent(logs_dir=tmp_path, harness="claude-code", subscription=False)._resolve_credentials()

    config = tmp_path / "custom.toml"
    config.write_text('[[agent]]\nharness="codex"\n[[agent]]\nharness="agy"\n')
    mixed = SwarmoryAgent(logs_dir=tmp_path, config_path=str(config), subscription=False)
    assert mixed._resolve_credentials() == ({**env_oai, **env_agy}, False)
    assert SwarmoryAgent(logs_dir=tmp_path, harness="mock")._resolve_credentials() == ({}, False)


def test_only_explicit_shared_workdir_exposes_project_files(tmp_path: Path):
    seed_app = tmp_path / "app"
    seed_app.mkdir()
    (seed_app / "data.txt").write_text("hello\n", encoding="utf-8")
    (seed_app / "swarmory.toml").write_text(
        'kit = "team"\n\n[[extension]]\nuse = "git"\nenabled = false\n\n[[agent]]\nharness = "mock"\nmodel = "mock"\n',
        encoding="utf-8",
    )
    parser = build_parser()
    cfg, *_ = prepare_run_config(RunOptions.from_cli(parser.parse_args(["run", str(seed_app), "--out", str(tmp_path / "runs")])))
    assert cfg["seed_path"] == str(seed_app.resolve())

    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[])) as rt:
        launcher = AsyncLauncher(rt, LocalSandbox(), server_url="http://127.0.0.1:1", proxy_url="http://127.0.0.1:2")
        spec = launcher.build_agent_spec(cfg["agents"][0])
        assert "SWARMORY_WORKDIR" not in spec["env"]
        assert spec["env"]["SWARMORY_HAS_GIT"] == "0"

    with (seed_app / "swarmory.toml").open("a") as f:
        f.write("\n[sandbox]\nshared_workdir = true\n")
    shared_cfg = prepare_run_config(RunOptions(path=str(seed_app), out=str(tmp_path / "runs"))).config
    assert shared_cfg["project_dir"] == str(seed_app.resolve()) and "seed_path" not in shared_cfg
    with closing(Runtime(tmp_path / "run-sh", shared_cfg, _secrets(), extensions=[])) as rt_sh:
        launcher_sh = AsyncLauncher(rt_sh, LocalSandbox(), server_url="http://127.0.0.1:1", proxy_url="http://127.0.0.1:2")
        spec_sh = launcher_sh.build_agent_spec(shared_cfg["agents"][0])
        assert spec_sh["env"]["SWARMORY_WORKDIR"] == str(seed_app.resolve())
        assert spec_sh["env"]["SWARMORY_HAS_GIT"] == "0" and spec_sh["cwd"] == str(seed_app.resolve())


def test_team_first_prompt_and_no_dm_wording(tmp_path: Path):
    from swarmory.worker import AgentWorker

    guide = generate_guide(
        {"name": "linus", "team": "default", "model": "claude-haiku-4-5"},
        extensions=[BUILTIN_EXTENSIONS["message-board"](allow_dms=False)],
        agents=[
            {"name": "linus", "team": "default", "model": "claude-haiku-4-5"},
            {"name": "wren", "team": "default", "model": "claude-haiku-4-5"},
        ],
    )
    assert "## Team Workflow" not in guide
    assert "## Swarmory Tools" in guide
    assert "DM a peer" not in guide
    assert "DMs are disabled" in guide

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
    assert prompt.index("## Swarmory Tools") < prompt.index("## Task Brief")
    assert prompt.index("## Task Brief") < prompt.index("Write /app/cracker.py")
    assert "## Current Swarm State" not in prompt


@pytest.mark.asyncio
async def test_sync_workdir_multi_merge_revert_delete_and_dir_to_file_swap(tmp_path: Path):
    """Multi-merge delta sync must diff from last synced commit, prune empty dirs, and survive dir->file swaps."""
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "keep.txt").write_text("seed\n", encoding="utf-8")

    live_dir = tmp_path / "live_app"
    shutil.copytree(seed, live_dir)

    git_ext = Git(seed_path=seed)
    sync_ext = SyncWorkdirExtension(target_dir=str(live_dir), branch="main")
    cfg = {"agents": [{"name": "a1", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext, sync_ext])) as rt:
        rt.bind_service_loop(asyncio.get_running_loop())
        await git_ext.on_start(rt)
        await sync_ext.on_start(rt)
        store = git_ext.store_path

        # Merge 1: modify keep.txt, add temp.txt and sub/nested.txt
        seed_sha = str(run_git(store, "rev-parse", "refs/seed"))
        c1 = _make_commit(store, seed_sha, {"keep.txt": b"modified-in-c1\n", "temp.txt": b"ephemeral\n", "sub/nested.txt": b"nested\n"}, "c1")
        run_git(store, "update-ref", "refs/heads/main", c1)
        rt.append("git", "git.merged", {"branch": "main", "tip": c1, "by": "a1"}, key="merge-1", team="default")

        # Wait for merge 1 to sync via on_commit
        for _ in range(50):
            if (live_dir / "temp.txt").is_file():
                break
            await asyncio.sleep(0.02)
        assert (live_dir / "keep.txt").read_text(encoding="utf-8") == "modified-in-c1\n"
        assert (live_dir / "sub" / "nested.txt").is_file()

        # Merge 2: revert keep.txt to seed, delete temp.txt, replace dir sub/ with regular file sub
        c2 = _make_commit(store, c1, {"keep.txt": b"seed\n", "sub": b"now-a-file\n"}, "c2")
        run_git(store, "update-ref", "refs/heads/main", c2)
        rt.append("git", "git.merged", {"branch": "main", "tip": c2, "by": "a1"}, key="merge-2", team="default")

        await sync_ext.on_stop(rt, "completed")
        await git_ext.on_stop(rt, "completed")

    assert (live_dir / "keep.txt").read_text(encoding="utf-8") == "seed\n"
    assert not (live_dir / "temp.txt").exists()
    assert (live_dir / "sub").is_file()
    assert (live_dir / "sub").read_text(encoding="utf-8") == "now-a-file\n"


def test_sync_workdir_symlink_deletion_preserves_target(tmp_path: Path):
    """Deleting committed symlinks must unlink the symlinks themselves without touching their targets."""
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
async def test_sync_workdir_on_stop_drains_inflight_git_merge(tmp_path: Path):
    """sync_workdir.on_stop runs before git.on_stop in reversed order; it must drain in-flight merges first."""
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "base.txt").write_text("v0\n", encoding="utf-8")
    live_dir = tmp_path / "live_app"
    shutil.copytree(seed, live_dir)

    git_ext = Git(seed_path=seed, verify_cmd=["python3", "-c", "import time; time.sleep(0.25)"])
    sync_ext = SyncWorkdirExtension(target_dir=str(live_dir), branch="main")
    cfg = {"agents": [{"name": "a1", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[git_ext, sync_ext])) as rt:
        rt.bind_service_loop(asyncio.get_running_loop())
        await git_ext.on_start(rt)
        await sync_ext.on_start(rt)
        store = git_ext.store_path

        seed_sha = str(run_git(store, "rev-parse", "refs/seed"))
        sha = _make_commit(store, seed_sha, {"base.txt": b"v0\n", "late.txt": b"merged-during-shutdown\n"}, "late")
        run_git(store, "update-ref", "refs/agents/a1/head", sha)
        git_ext.record_push(rt, "a1", sha, "refs/agents/a1/head", nbytes=64)

        rt.act("a1", json.dumps({"action": "git.merge", "key": "l1", "body": {"branch": "main", "commit": sha}}).encode())
        # Immediately stop in server.py's reversed order: sync_workdir BEFORE git.
        await sync_ext.on_stop(rt, "completed")
        await git_ext.on_stop(rt, "completed")

    assert (live_dir / "late.txt").read_text(encoding="utf-8") == "merged-during-shutdown\n"


def test_harbor_context_matches_explicit_id_and_refuses_ambiguous_logs(tmp_path: Path):
    from harbor.agents.base import AgentContext

    logs_dir = tmp_path / "logs"
    old_run = logs_dir / "swarmory" / "run-ffffffff"
    cfg = {"agents": [{"name": "worker-1", "team": "default"}]}
    with closing(Runtime(old_run, cfg, _secrets())) as rt:
        rt.internal_charge({"call_id": "old", "agent": "worker-1", "usd": 9.99, "tokens": 9999})

    new_run = logs_dir / "swarmory" / "run-00000001"
    with closing(Runtime(new_run, cfg, _secrets())) as rt:
        rt.internal_charge({
            "call_id": "new1",
            "agent": "worker-1",
            "usd": 0.42,
            "usage": {"input": 1000, "cached": 400, "written": 200, "written_1h": 50, "output": 350},
        })

    os.utime(old_run / "events.sqlite", (3000.0, 3000.0))
    os.utime(new_run / "events.sqlite", (2000.0, 2000.0))

    agent = SwarmoryAgent(logs_dir=logs_dir, model_name="anthropic/claude-haiku-4-5")
    ctx = AgentContext()
    agent.populate_context_post_run(ctx)
    assert ctx.cost_usd is None
    ctx.metadata = {"swarmory": {"run_id": "run-00000001"}}
    agent.populate_context_post_run(ctx)
    assert ctx.cost_usd == pytest.approx(0.42)
    assert ctx.n_input_tokens == 1650
    assert ctx.n_cache_tokens == 400
    assert ctx.n_output_tokens == 350
    assert ctx.metadata["swarmory"]["run_id"] == "run-00000001"

    bad_logs = tmp_path / "bad_logs"
    bad_run = bad_logs / "swarmory" / "run-bad12345"
    bad_run.mkdir(parents=True)
    (bad_run / "events.sqlite").write_bytes(b"not a valid sqlite file")
    bad_agent = SwarmoryAgent(logs_dir=bad_logs, model_name="anthropic/claude-haiku-4-5")
    bad_ctx = AgentContext()
    bad_agent.populate_context_post_run(bad_ctx)
    assert bad_ctx.cost_usd is None


def test_container_bootstrap():
    from swarmory.sandboxes.harbor import container_bootstrap_cmd

    cmd_cc = container_bootstrap_cmd("claude-code", server_deps=True)
    assert "apk add --no-cache bash git ca-certificates curl procps python3 py3-pip" in cmd_cc
    assert "dnf install -y bash git ca-certificates curl procps-ng python3 python3-pip" in cmd_cc
    assert "python3-pip" in cmd_cc
    assert "apk add --no-cache nodejs npm" in cmd_cc
    assert "rpm.nodesource.com/setup_22.x" in cmd_cc


def test_guide_team_workflow_omits_general_without_channels():
    agents = [
        {"name": "w1", "team": "default", "role": "worker"},
        {"name": "w2", "team": "default", "role": "worker"},
    ]
    guide = generate_guide(agents[0], extensions=[], design={}, agents=agents)
    assert "## Swarmory Tools" in guide and "## Team Workflow" not in guide
    assert "#general" not in guide


def test_channels_before_signed_and_invalid_ints(tmp_path: Path):
    ch = MessageBoard()
    cfg = {"agents": [{"name": "a1", "team": "default"}]}
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[ch])) as rt:
        rt.act("a1", json.dumps({"action": "message-board.send", "key": "m1", "body": {"channel": "general", "text": "hello"}}).encode())
        snap_neg = ch.read_state({"channel": "general", "before": -5}, rt.view(viewer_agent="a1"))
        assert snap_neg["messages"] == []
        with pytest.raises(ValueError):
            ch.read_state({"channel": "general", "before": "not-an-int"}, rt.view(viewer_agent="a1"))


@pytest.mark.asyncio
async def test_verify_commit_prepares_verifier_dir_for_non_root_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """verify_commit creates and chmods verifier_dir before switching env.default_user to a non-root verifier user."""
    from types import SimpleNamespace
    from swarmory.verifier import verify_commit

    task_dir = tmp_path / "task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "instruction.md").write_text("Solve the task.\n", encoding="utf-8")
    (task_dir / "environment" / "Dockerfile").write_text("FROM python:3.12-slim\nWORKDIR /app\n", encoding="utf-8")
    (task_dir / "tests" / "test.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (task_dir / "task.toml").write_text(
        'schema_version = "1.4"\n[task]\nname = "t/nonroot"\n[verifier]\nuser = "tester"\n',
        encoding="utf-8",
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    git_ext = Git(seed_path=seed)
    store_root = tmp_path / "store"
    seed_sha = git_ext.init_store(store_root)
    c1 = _make_commit(git_ext.store_path, seed_sha, {"app.py": b"x = 2\n"}, "update")

    events_seen: list[tuple[str, Any]] = []

    class _FakeEnv:
        os = None
        def __init__(self) -> None:
            self._default_user: Any = None
        @property
        def default_user(self) -> Any:
            return self._default_user
        @default_user.setter
        def default_user(self, val: Any) -> None:
            self._default_user = val
            events_seen.append(("default_user", val))
        async def start(self, force_build: bool = False) -> None:
            events_seen.append(("start", force_build))
        async def ensure_dirs(self, dirs: list[str], chmod: bool = False) -> None:
            events_seen.append(("ensure_dirs", (list(dirs), chmod)))
        async def exec(self, cmd: str, **kw: Any) -> Any:
            return SimpleNamespace(return_code=0, stdout="/app\n", stderr="")
        async def upload_dir(self, src: Path, dst: str) -> None:
            pass
        async def stop(self, delete: bool = True) -> None:
            pass

    class _FakeVerifier:
        def __init__(self, **kw: Any) -> None:
            pass
        async def verify(self) -> Any:
            return SimpleNamespace(rewards={"reward": 1.0})

    monkeypatch.setattr("harbor.verifier.verifier.Verifier", _FakeVerifier)
    res = await verify_commit(task_dir, git_ext.store_path, c1, env_factory=lambda **kw: _FakeEnv())
    assert res.ok is True and res.reward == 1.0
    kinds = [k for k, _ in events_seen]
    assert kinds.index("ensure_dirs") < kinds.index("default_user")
    ensured_dirs, ensured_chmod = dict(events_seen)["ensure_dirs"]
    assert ensured_chmod is True and ensured_dirs == ["/logs/verifier"]


@pytest.mark.asyncio
async def test_launcher_deadline_starts_after_waves_and_pads_container_deadline(tmp_path: Path):
    class _SlowSandbox(LocalSandbox):
        kind = "docker"
        async def start(self, spec: dict[str, Any]) -> str:
            await asyncio.sleep(0.15)
            return "fake-1"
        async def stop(self, sid: str) -> None:
            pass
        def poll_exit(self, sid: str) -> int | None:
            return None
        async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
            return []

    cfg = {
        "run_id": "run-pad",
        "teams": [{"name": "default", "branch": "main"}],
        "agents": [{"name": "alice", "team": "default", "harness": "mock", "model": "mock"}],
    }
    with closing(Runtime(tmp_path / "run", cfg, _secrets(), extensions=[])) as rt:
        sb = _SlowSandbox()
        launcher = AsyncLauncher(rt, sb, server_url="http://127.0.0.1:1", proxy_url="http://127.0.0.1:2", run_timeout_seconds=100.0, reconcile_interval=0.05)
        now = time.time()
        spec = launcher.build_agent_spec(cfg["agents"][0])
        # Non-local sandbox adds 180s boot_pad to agent container deadline
        assert float(spec["env"]["SWARMORY_DEADLINE"]) >= now + 275.0

        t0 = time.monotonic()
        await launcher.run(timeout_seconds=0.12)
        elapsed = time.monotonic() - t0
        # 0.15s wave startup + 0.12s timeout must exceed 0.24s (wave boot did not eat run timeout)
        assert elapsed >= 0.24


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 7])
async def test_harbor_launch_runs_the_structured_child_and_propagates_exit(tmp_path, monkeypatch, exit_code):
    from harbor.agents.base import AgentContext
    from swarmory import harbor_agent

    logs, app = tmp_path / "logs", tmp_path / "test repo's root"
    out = logs / "swarmory"
    app.mkdir()
    out.mkdir(parents=True)
    monkeypatch.setattr(harbor_agent, "_REMOTE_OUT_DIR", str(out))
    monkeypatch.setattr(harbor_agent, "_REMOTE_TASK_DIR", str(tmp_path / "task files"))
    monkeypatch.setattr(harbor_agent, "CODE_DIR", str(Path(__file__).resolve().parents[1]))
    config = tmp_path / "swarmory.toml"
    config.write_text('[[agent]]\nname="ada"\ncmd=' + json.dumps(["{python}", "-c", f"raise SystemExit({exit_code})"]))

    class Env:
        async def upload_dir(self, src, dst):
            shutil.copytree(src, dst)

        async def exec(self, command, timeout_sec, env=None, user=None):
            if command == "pwd":
                return SimpleNamespace(stdout=str(app))
            if command.startswith("chmod "):
                return SimpleNamespace(return_code=0, stdout="", stderr="")
            env = {"PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}", "HOME": str(tmp_path),
                   "PYTHONPATH": env["PYTHONPATH"]}
            res = await asyncio.to_thread(subprocess.run, ["sh", "-c", command], timeout=30, env=env, cwd=app,
                                          text=True, capture_output=True)
            return SimpleNamespace(return_code=res.returncode, stdout=res.stdout, stderr=res.stderr)

    ctx = AgentContext(metadata={"task": "retained"})
    agent = SwarmoryAgent(logs_dir=logs, config_path=str(config), harness="mock", model_name="mock", budget="none")
    if exit_code:
        with pytest.raises(RuntimeError, match=r"failed \(rc=1\)"):
            await agent.run("harbor test", Env(), ctx)
    else:
        await agent.run("harbor test", Env(), ctx)
    run_id = ctx.metadata["swarmory"]["run_id"]
    assert ctx.metadata["task"] == "retained"
    assert (out / run_id / "instruction.md").read_text() == "harbor test\n"
    assert run_id in (out / f"{run_id}.log").read_text()
    agent.populate_context_post_run(ctx)
    assert ctx.metadata["swarmory"]["end_reason"] == ("failed" if exit_code else "completed")


def test_swarmory_agent_multi_model_agents_spec_and_auto_sync_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarmory.harbor_agent import _ensure_sync_workdir_toml

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    ag = SwarmoryAgent(
        logs_dir=tmp_path / "logs",
        agents="claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2",
        subscription=False,
    )
    assert ag._harnesses == ("agy", "claude-code")
    env_out, use_sub = ag._resolve_credentials()
    assert use_sub is False and env_out == {"ANTHROPIC_API_KEY": "sk-ant-test", "GEMINI_API_KEY": "gem-test"}

    toml_text = build_local_swarm_toml(
        model="unused", harness="claude-code", count=1, kit="team", use_git=True,
        workdir="/app", allow_dms=False, midturn_inbox=True, no_web=True,
        agents_spec="claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2",
    )
    design = load_design(tomllib.loads(toml_text), kits_dir=KITS_DIR)
    assert len(design["agents"]) == 4
    assert {a["harness"] for a in design["agents"]} == {"claude-code", "agy"}
    assert any(e["use"] == "sync_workdir" for e in design["extension"])

    with pytest.raises(ValueError, match="either agents or config_path"):
        SwarmoryAgent(logs_dir=tmp_path / "logs", agents="mock:mock=2", config_path=str(tmp_path / "x.toml"))

    custom_git = 'kit = "team"\n[[agent]]\nharness = "mock"\nmodel = "mock"\n'
    patched = _ensure_sync_workdir_toml(custom_git, workdir="/workspace")
    patched_design = load_design(tomllib.loads(patched), kits_dir=KITS_DIR)
    sync_ext = next(e for e in patched_design["extension"] if e["use"] == "sync_workdir")
    assert sync_ext["target_dir"] == "/workspace" and sync_ext["fallback_to_agent_head"] is True

    # Already disabled or no git: untouched
    no_git = 'kit = "team"\n[[extension]]\nuse = "git"\nenabled = false\n[[agent]]\nharness = "mock"\n'
    assert _ensure_sync_workdir_toml(no_git, workdir="/app") == no_git


def test_stage_pure_python_server_deps_and_bootstrap_skip(tmp_path: Path):
    from swarmory.harbor_agent import _stage_swarmory_package
    from swarmory.sandboxes.harbor import container_bootstrap_cmd

    staged = _stage_swarmory_package(tmp_path / "pkg", include_server_deps=True)
    assert (staged / "swarmory" / "run.py").is_file()
    for mod in ("starlette", "uvicorn", "httpx", "anyio", "h11", "httpcore"):
        assert (staged / mod).is_dir(), f"missing staged pure-python dep {mod}"

    cmd_nogit = container_bootstrap_cmd("mock", server_deps=False, need_git=False)
    assert "command -v bash >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1" in cmd_nogit
    assert "starlette" not in cmd_nogit


@pytest.mark.asyncio
async def test_harbor_sandbox_attached_existing_env_does_not_delete_env(tmp_path: Path):
    from swarmory.sandboxes.harbor import HarborSandbox

    gate = asyncio.Event()
    calls: list[str] = []
    stopped = False

    class _AttachedEnv:
        async def start(self, force_build: bool = False) -> None:
            raise AssertionError("existing_env must not be started by HarborSandbox")

        async def stop(self, delete: bool = True) -> None:
            nonlocal stopped
            stopped = True

        async def upload_dir(self, src: Path | str, dst: str) -> None:
            calls.append(f"upload:{dst}")

        async def exec(self, command: str, cwd: str | None = None, env: dict[str, str] | None = None, timeout_sec: int | None = None, user: str | None = None) -> Any:
            calls.append(command)
            if "exec python3 -m swarmory.worker" in command:
                await gate.wait()
            return SimpleNamespace(return_code=0, stdout="", stderr="")

    env = _AttachedEnv()
    sb = HarborSandbox("docker", existing_env=env, existing_workdir="/app")
    assert sb.container_mode == "shared-container"
    sid = await sb.start({
        "cmd": ["python3", "-m", "swarmory.worker"],
        "env": {"SWARMORY_AGENT": "ada", "SWARMORY_HAS_GIT": "1"},
        "net": ["127.0.0.1"],
        "tags": {"run": "r1", "role": "agent", "agent": "ada"},
    })
    await asyncio.sleep(0.02)
    assert any(c.startswith("upload:/opt/swarmory/swarmory") for c in calls)
    await sb.aclose()
    assert not stopped
    assert sid not in sb._sessions


def test_swarmory_agent_three_state_budget_and_default_record_llm(tmp_path: Path):
    ag_default = SwarmoryAgent(logs_dir=tmp_path, model_name="anthropic/claude-opus-5-5")
    assert ag_default._record_llm is True
    assert ag_default._effective_budget_for_options(use_sub=True, toml_text='kit = "team"\n') == "none"
    assert ag_default._effective_budget_for_options(use_sub=False, toml_text='kit = "team"\n') == 10.0
    assert ag_default._effective_budget_for_options(use_sub=False, toml_text='[budget]\nusd = 4.5\n') is None

    ag_explicit_cap = SwarmoryAgent(logs_dir=tmp_path, model_name="anthropic/claude-opus-5-5", budget="25", record_llm="false")
    assert ag_explicit_cap._record_llm is False
    assert ag_explicit_cap._effective_budget_for_options(use_sub=True, toml_text='[budget]\nusd = 4.5\n') == 25.0

    ag_explicit_none = SwarmoryAgent(logs_dir=tmp_path, model_name="anthropic/claude-opus-5-5", budget="none")
    assert ag_explicit_none._effective_budget_for_options(use_sub=False, toml_text='[budget]\nusd = 4.5\n') == "none"

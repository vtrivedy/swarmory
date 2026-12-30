"""Tests for unified inspect_run/CLI inspect, no-Git diff handling, local-in-container verify, and 1-container runner."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace
from typing import Any

import pytest

from swarmory.cli import main as cli_main
from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.extensions.git import Git
from swarmory.extensions.message_board import MessageBoard
from swarmory.extensions.task_board import TaskBoard
from swarmory.extensions.verify import VerifyExtension
from swarmory.gitutil import build_tree, commit_tree, run_git
from swarmory.mcp import SwarmoryMCPServer
from swarmory.reader import fold_run_state, inspect_run
from swarmory.registry import load_object
from swarmory.sandboxes.harbor import _exportable_design_dict, run_single_container_swarm
from swarmory.verifier import verify_commit

REPO_ROOT = Path(__file__).resolve().parents[1]
BoardExtension, _ = load_object(str(REPO_ROOT / "examples" / "extensions" / "board.py") + ":BoardExtension")


def _secrets() -> dict[str, str]:
    return {"secret": "s" * 32, "op": "o", "view": "v", "proxy": "p"}


def test_inspect_run_json_safe_llm_completeness_and_no_git_diff(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dir = tmp_path / "run-000000000002"
    cfg = {
        "run_id": "run-000000000002",
        "teams": [{"name": "default"}],
        "agents": [
            {"name": "alice", "team": "default", "harness": "claude-code", "model": "claude-opus-5-5"},
            {"name": "bob", "team": "default", "harness": "codex", "model": "gpt-6.1-terra"},
        ],
    }
    with closing(Runtime(run_dir, cfg, _secrets(), extensions=[MessageBoard(allow_dms=True), BoardExtension(), TaskBoard()])) as rt:
        rt.act("alice", json.dumps({"action": "message-board.send", "key": "m1", "body": {"text": "hello team"}}).encode())
        rt.act("bob", json.dumps({"action": "board.publish", "key": "b1", "body": {"topic": "bench", "summary": "ok", "metrics": "ms=12"}}).encode())
        t1 = rt.act("alice", json.dumps({"action": "task-board.open", "key": "t1", "body": {"title": "fix bug"}}).encode())
        tid = t1.meta["result"]["id"]
        rt.act("bob", json.dumps({"action": "task-board.claim", "key": "tc1", "body": {"id": tid}}).encode())
        rt.act("bob", json.dumps({"action": "task-board.close", "key": "tcl1", "body": {"id": tid, "note": "done"}}).encode())
        rt.internal_charge({"agent": "alice", "call_id": "c1", "usd": 0.12, "tokens": 500})
        rt.internal_charge({"agent": "bob", "call_id": "c2", "usd": 0.08, "tokens": 400})
        rt.end("idle")

    # Write real harness trace ("kind": "tool") and 1 recorded call for alice + 1 for bob.
    (run_dir / "traces").mkdir(parents=True)
    (run_dir / "traces" / "alice.jsonl").write_text('{"kind":"tool","name":"bash"}\n{"kind":"text","text":"hi"}\n', encoding="utf-8")
    (run_dir / "llm_calls").mkdir(parents=True)
    (run_dir / "llm_calls" / "alice.jsonl").write_text('{"call_id":"c1"}\n{"call_id":"c1-extra"}\n', encoding="utf-8")
    # Missing bob's c2 must mark complete=False even though total recorded (2) >= total charged (2)!
    ins_missing = inspect_run(run_dir)
    assert ins_missing["llm_calls"]["complete"] is False
    assert ins_missing["llm_calls"]["per_agent"]["bob"]["complete"] is False

    (run_dir / "llm_calls" / "bob.jsonl").write_text('{"call_id":"c2"}\n', encoding="utf-8")

    # fold_run_state must be JSON-serializable (no Python set in active_speakers).
    folded = fold_run_state(run_dir)
    assert isinstance(folded["active_speakers"], list)
    json.dumps(folded)

    ins = inspect_run(run_dir)
    assert ins["run_id"] == "run-000000000002"
    assert ins["end_reason"] == "idle"
    assert ins["has_git"] is False
    assert ins["messages"]["total"] == 1
    assert ins["messages"]["active_speakers"] == ["alice"]
    assert ins["board"]["entries"] == 1
    assert ins["board"]["topics"] == ["bench"]
    assert ins["tasks"] == {"total": 1, "open": 0, "claimed": 0, "done": 1}
    assert ins["agents"]["alice"]["tool_calls"] == 1
    assert ins["llm_calls"]["complete"] is True
    assert ins["agents"]["alice"]["messages_sent"] == 1

    # CLI `swarmory inspect --json` works cleanly.
    assert cli_main(["inspect", str(run_dir), "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["llm_calls"]["complete"] is True

    # CLI `swarmory diff` & MCP `swarmory_inspect(what='diff')` on a valid no-Git run exit cleanly; invalid path errors.
    assert cli_main(["diff", str(run_dir)]) == 0
    assert "no git repository" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli_main(["diff", str(tmp_path / "does-not-exist")])
    srv = SwarmoryMCPServer()
    try:
        diff_res = srv.call_tool("swarmory_inspect", {"run": str(run_dir), "what": "diff"})
        assert diff_res["has_git"] is False and diff_res["diff"] == ""
        with pytest.raises(FileNotFoundError):
            srv.call_tool("swarmory_inspect", {"run": str(tmp_path / "does-not-exist"), "what": "diff"})
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_verify_local_in_container_avoids_docker_in_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWARMORY_IN_CONTAINER", "1")
    vext = VerifyExtension(task_dir=tmp_path)
    assert vext._effective_verifier_env() == "local"

    # Build a minimal Harbor task with tests/test.sh and verify a commit locally.
    task_dir = tmp_path / "task"
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "task.toml").write_text("[task]\nname = 'local-test'\n", encoding="utf-8")
    (task_dir / "tests" / "test.sh").write_text(
        "#!/bin/bash\n"
        "if grep -q 'solved' answer.txt; then\n"
        "  echo '1.0' > \"$VERIFIER_LOG_DIR/reward.txt\"\n"
        "  exit 0\n"
        "fi\n"
        "echo '0.0' > \"$VERIFIER_LOG_DIR/reward.txt\"\n"
        "exit 1\n",
        encoding="utf-8",
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "answer.txt").write_text("unsolved\n", encoding="utf-8")
    git_ext = Git(seed_path=seed)
    git_ext.init_store(tmp_path / "run", seed_path=seed)
    seed_sha = git_ext.seed_sha()
    assert seed_sha is not None
    raw_blob = run_git(git_ext.store_path, "hash-object", "-w", "--stdin", input=b"solved\n", text=False)
    blob_sha = (raw_blob.decode() if isinstance(raw_blob, bytes) else str(raw_blob)).strip()
    c_win = commit_tree(git_ext.store_path, build_tree(git_ext.store_path, {"answer.txt": ("100644", blob_sha, 7)}), [seed_sha], "solve")

    # Without SWARMORY_IN_CONTAINER=1 (and without allow_host_local=True), local verification is refused.
    monkeypatch.delenv("SWARMORY_IN_CONTAINER", raising=False)
    refused = await verify_commit(task_dir, git_ext.store_path, c_win, env_kind="local")
    assert refused.ok is False and refused.error is not None and "SWARMORY_IN_CONTAINER" in refused.error

    # With allow_host_local=True, runs with allowlisted env (no host secrets) and reads reward.txt strictly.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-must-not-leak")
    res = await verify_commit(task_dir, git_ext.store_path, c_win, env_kind="local", allow_host_local=True)
    assert res.error is None
    assert res.ok is True
    assert res.reward == pytest.approx(1.0)

    # Missing reward file on exit 0 must NOT fabricate reward=1.0!
    (task_dir / "tests" / "test.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    no_rew = await verify_commit(task_dir, git_ext.store_path, c_win, env_kind="local", allow_host_local=True)
    assert no_rew.ok is False and no_rew.reward is None and no_rew.error is not None


@pytest.mark.asyncio
async def test_single_container_swarm_boots_exactly_one_container_and_exports(tmp_path: Path) -> None:
    created: list[Any] = []

    class _FakeEnv:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw
            self.started = False
            self.deleted = False
            self.uploaded: dict[str, Path] = {}
            self.execs: list[tuple[str, dict[str, str] | None]] = []
            created.append(self)

        async def start(self, force_build: bool = False) -> None:
            self.started = True

        async def stop(self, delete: bool = True) -> None:
            self.deleted = bool(delete)

        async def upload_dir(self, src: Path, dst: str) -> None:
            snap = tmp_path / "uploads" / dst.strip("/").replace("/", "_")
            if snap.exists():
                import shutil
                shutil.rmtree(snap)
            import shutil
            shutil.copytree(src, snap)
            self.uploaded[dst] = snap

        async def exec(self, cmd: str, env: dict[str, str] | None = None, **_kw: Any) -> Any:
            self.execs.append((cmd, env))
            if "pwd" == cmd.strip():
                return SimpleNamespace(return_code=0, stdout="/app\n", stderr="")
            return SimpleNamespace(return_code=0, stdout="run ok\n", stderr="")

        async def download_file(self, remote: str, local: Path) -> None:
            # Write a valid tar.gz containing a synthetic config.json to prove extraction.
            with tarfile.open(local, "w:gz") as tf:
                f = tmp_path / "exported_marker.txt"
                f.write_text("from-single-container\n", encoding="utf-8")
                tf.add(f, arcname="exported_marker.txt")

    class _FakeFactory:
        @staticmethod
        def create_environment(**kw: Any) -> _FakeEnv:
            return _FakeEnv(**kw)

    design = load_design({
        "plugins": ["task-board"],
        "stop_when_idle": True,
        "agent": [{"name": "alice", "harness": "mock", "model": "mock"}],
    }, kits_dir=KITS_DIR)
    exp_d = _exportable_design_dict(design, rewritten_exts=list(design["extension"]))
    assert load_design(exp_d, kits_dir=KITS_DIR)["stop_when_idle"] is True

    run_dir = tmp_path / "runs" / "run-000000000099"
    res = await run_single_container_swarm(
        {**design, "run_id": "run-000000000099"},
        run_dir=run_dir,
        sandbox_kind="modal",
        brief_text="Say hi.",
        seconds=60,
        env_factory=_FakeEnv,
    )
    assert len(created) == 1
    env = created[0]
    assert env.started is True and env.deleted is True
    assert res["containers"] == 1 and res["exit_code"] == 0
    assert (run_dir / "exported_marker.txt").read_text(encoding="utf-8") == "from-single-container\n"
    # Verify SWARMORY_IN_CONTAINER=1 was passed to python3 -m swarmory.run.
    run_calls = [(c, e) for c, e in env.execs if "python3 -m swarmory.run" in c]
    assert len(run_calls) == 1
    assert (run_calls[0][1] or {}).get("SWARMORY_IN_CONTAINER") == "1"
    # Verify uploaded design.json passes strict load_design.
    task_upload = env.uploaded["/tmp/swarmory-task/run-000000000099"]
    loaded_up = load_design(task_upload / "design.json", kits_dir=KITS_DIR)
    assert loaded_up["stop_when_idle"] is True

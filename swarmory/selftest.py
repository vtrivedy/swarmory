"""Zero-credential offline self-test suite (`swarmory check`)."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from typing import Any

from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.registry import compute_config_hash, load_extension, load_extensions
from swarmory.server import create_app


async def run_checks() -> dict[str, Any]:
    """Verify message-board kit (git.land + ui), no-git chat mode, and isolated multi-team mode (isolate + no_web + external ext)."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="swarmory-check-") as td:
        root = Path(td)
        sec = {
            "secret": secrets.token_hex(32), "op": secrets.token_hex(16),
            "view": secrets.token_hex(16), "proxy": secrets.token_hex(16),
        }

        # 1. Default kit with git disabled (chat-only mode: no store.git, no task.toml)
        chat_design = load_design({
            "kit": "message-board",
            "extension": [{"use": "git", "enabled": False}],
            "team": [{"name": "default", "branch": "main"}],
            "agent": [{"name": "alice", "team": "default"}, {"name": "bob", "team": "default"}],
        }, kits_dir=KITS_DIR)
        chat_exts, chat_hashes = load_extensions(chat_design["extension"])
        chat_dir = root / "chat_run"
        rt_chat = Runtime(chat_dir, {**chat_design, "run_id": "check-chat", "config_hash": compute_config_hash(chat_design, chat_hashes)}, sec, extensions=chat_exts)
        try:
            assert not (chat_dir / "store.git").exists()
            rt_chat.act("alice", json.dumps({"action": "channels.send", "key": "c1", "body": {"channel": "general", "text": "hello @bob"}}).encode())
            rt_chat.act("alice", json.dumps({"action": "issues.open", "key": "i1", "body": {"title": "draft outline"}}).encode())
            rt_chat.act("bob", json.dumps({"action": "issues.claim_next", "key": "i2", "body": {}}).encode())
            rt_chat.act("alice", json.dumps({"action": "ui.fact", "key": "f1", "body": {"id": "scope", "kind": "finding", "label": "Outline", "value": "3 sections"}}).encode())
            rt_chat.act("alice", json.dumps({"action": "ui.publish", "key": "p1", "body": {"slug": "review", "title": "Review", "format": "markdown", "status": "final", "summary": "Initial outline ready", "body": "# Hi", "pin": True}}).encode())
            assert rt_chat.exts.by_name["issues"].read_state({}, rt_chat.view())["counts"]["claimed"] == 1
            ui_snap = rt_chat.exts.by_name["ui"].read_state({}, rt_chat.view())
            assert ui_snap["pinned"] == "review" and ui_snap["attention_count"] == 1 and ui_snap["facts_count"] == 1
            results.append({"name": "default_no_git_ui", "ok": True, "events": rt_chat.log.last_seq()})
        finally:
            rt_chat.close()

        # 2. Default kit + opt-in review: review.submit + git.land advances main without verifier
        seed_dir = root / "seed_repo"
        seed_dir.mkdir()
        (seed_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        default_design = load_design({
            "kit": "message-board",
            "extension": [{"use": "review", "require_review": False}],
            "team": [{"name": "default", "branch": "main"}],
            "agent": [{"name": "dev1", "team": "default"}, {"name": "dev2", "team": "default"}],
        }, kits_dir=KITS_DIR)
        code_exts, code_hashes = load_extensions([
            ({**e, "seed_path": str(seed_dir)} if e.get("use") == "git" else e)
            for e in default_design["extension"]
        ])
        code_dir = root / "code_run"
        rt_code = Runtime(code_dir, {**default_design, "run_id": "check-default", "config_hash": compute_config_hash(default_design, code_hashes)}, sec, extensions=code_exts)
        app_code = create_app(rt_code)
        try:
            async with app_code.router.lifespan_context(app_code):
                git_ext = rt_code.exts.by_name["git"]
                seed_tip = git_ext.branch_tip("main")
                work = root / "work_dev1"
                subprocess.run(["git", "clone", str(code_dir / "store.git"), str(work)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(work), "config", "user.email", "dev1@test"], check=True)
                subprocess.run(["git", "-C", str(work), "config", "user.name", "dev1"], check=True)
                (work / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
                subprocess.run(["git", "-C", str(work), "commit", "-m", "update value"], check=True, capture_output=True)
                sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
                subprocess.run(
                    ["git", "-C", str(work), "push", "origin", "HEAD:refs/agents/dev1/head"],
                    check=True, capture_output=True, env={**os.environ, "REMOTE_USER": "dev1", "SWARMORY_AGENT": "dev1"},
                )
                git_ext.record_push(rt_code, "dev1", sha, "refs/agents/dev1/head", 128)
                rt_code.act("dev2", json.dumps({"action": "review.submit", "key": "rev-1", "body": {"commit": sha, "verdict": "approve", "text": "lgtm"}}).encode())
                rt_code.act("dev1", json.dumps({"action": "git.land", "key": "land-1", "body": {"commit": sha, "branch": "main"}}).encode())
                for _ in range(100):
                    if git_ext.branch_tip("main") != seed_tip:
                        break
                    await asyncio.sleep(0.02)
                new_tip = git_ext.branch_tip("main")
                assert new_tip and new_tip != seed_tip
                diff_txt = subprocess.run(["git", "--git-dir", str(code_dir / "store.git"), "diff", "refs/seed..refs/heads/main"], capture_output=True, text=True, check=True).stdout
                assert "VALUE = 2" in diff_txt
                results.append({"name": "default_git_land_review", "ok": True, "landed": new_tip[:8]})
        finally:
            rt_code.close()

        # 3. Isolated multi-team benchmark mode: no_web + isolate + external .py extension
        eval_cfg = load_design({
            "kit": "message-board",
            "isolate": True,
            "no_web": True,
            "team": [{"name": "red"}, {"name": "blue"}],
            "agent": [{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}],
        }, kits_dir=KITS_DIR)
        assert eval_cfg["no_web"] is True and eval_cfg["proxy_policy"].get("no_hosted_tools") is True
        assert any(e.get("use") == "isolate" for e in eval_cfg["extension"])
        ext_file = root / "s3_ext.py"
        ext_file.write_text(
            "from swarmory.core import BaseExtension, EmittedEvent\n"
            "class S3Ext(BaseExtension):\n"
            "    name = 's3'\n"
            "    team_scoped = True\n"
            "    actions = {'s3.submit': {'val': ('float', 0.0, 1.0)}}\n"
            "    def __init__(self, target=0.5):\n"
            "        self.target, self.by_team = float(target), {}\n"
            "    def apply_event(self, ev):\n"
            "        if ev.kind == 's3.score': self.by_team.setdefault(ev.team or 'default', []).append(ev.body['score'])\n"
            "    def react(self, ev, view):\n"
            "        if ev.kind == 'a.s3.submit':\n"
            "            return [EmittedEvent(kind='s3.score', body={'agent': ev.by, 'score': round(1.0 - abs(ev.body['val'] - self.target), 4)}, team=ev.team)]\n"
            "        return []\n",
            encoding="utf-8",
        )
        s3_ext, _ = load_extension({"use": "./s3_ext.py:S3Ext", "target": 0.8}, base_dir=root)
        iso_ext, _ = load_extension({"use": "isolate"})
        rt_eval = Runtime(
            root / "eval_run",
            {"run_id": "check-eval", "isolate": True, "teams": [{"name": "red"}, {"name": "blue"}],
             "agents": [{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}]},
            sec,
            extensions=[iso_ext, s3_ext],
        )
        try:
            rt_eval.act("r1", json.dumps({"action": "s3.submit", "key": "s1", "body": {"val": 0.8}}).encode())
            rt_eval.act("b1", json.dumps({"action": "s3.submit", "key": "s2", "body": {"val": 0.3}}).encode())
            assert rt_eval.view(viewer_agent="r1").ext_state("s3") == [1.0]
            assert rt_eval.view(viewer_agent="b1").ext_state("s3") == [0.5]
            results.append({"name": "eval_isolation_no_web_external_ext", "ok": True, "scores": {"red": 1.0, "blue": 0.5}})
        finally:
            rt_eval.close()

    return {"ok": all(r["ok"] for r in results), "checks": results}

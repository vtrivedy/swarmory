"""Zero-credential offline self-test suite (`swarmory try`)."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from typing import Any

from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.registry import compute_cid, load_extension, load_extensions
from swarmory.server import create_app


async def run_try_checks() -> dict[str, Any]:
    """Verify chat (no git/mission), team (git.land w/o judge), and eval (embargo + external .py ext)."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="swarmory-try-") as td:
        root = Path(td)
        sec = {
            "secret": secrets.token_hex(32), "op": secrets.token_hex(16),
            "view": secrets.token_hex(16), "gateway": secrets.token_hex(16),
        }

        # 1. Chat kit: NO store.git, NO mission.toml
        chat_design = load_design({
            "kit": "chat",
            "group": [{"name": "all", "branch": "main"}],
            "seat": [{"name": "alice", "group": "all"}, {"name": "bob", "group": "all"}],
        }, kits_dir=KITS_DIR)
        chat_exts, chat_hashes = load_extensions(chat_design["extension"])
        chat_dir = root / "chat_run"
        rt_chat = Runtime(chat_dir, {**chat_design, "run_id": "try-chat", "cid": compute_cid(chat_design, chat_hashes)}, sec, extensions=chat_exts)
        try:
            assert not (chat_dir / "store.git").exists()
            rt_chat.act("alice", json.dumps({"action": "channels.send", "key": "c1", "body": {"channel": "general", "text": "hello @bob"}}).encode())
            rt_chat.act("alice", json.dumps({"action": "issues.open", "key": "i1", "body": {"title": "draft outline"}}).encode())
            rt_chat.act("bob", json.dumps({"action": "issues.claim_next", "key": "i2", "body": {}}).encode())
            assert rt_chat.exts.by_name["issues"].snapshot({}, rt_chat.view())["counts"]["claimed"] == 1
            results.append({"name": "chat_no_git", "ok": True, "events": rt_chat.log.last_seq()})
        finally:
            rt_chat.close()

        # 2. Team kit: git.land advances main with NO judge
        seed_dir = root / "seed_repo"
        seed_dir.mkdir()
        (seed_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        team_design = load_design({
            "kit": "team",
            "group": [{"name": "all", "branch": "main"}],
            "seat": [{"name": "dev1", "group": "all"}, {"name": "dev2", "group": "all"}],
        }, kits_dir=KITS_DIR)
        team_exts, team_hashes = load_extensions([
            ({**e, "seed_path": str(seed_dir)} if e.get("use") == "git_repo" else e)
            for e in team_design["extension"]
        ])
        team_dir = root / "team_run"
        rt_team = Runtime(team_dir, {**team_design, "run_id": "try-team", "cid": compute_cid(team_design, team_hashes)}, sec, extensions=team_exts)
        app_team = create_app(rt_team)
        try:
            async with app_team.router.lifespan_context(app_team):
                git_ext = rt_team.exts.by_name["git_repo"]
                seed_tip = git_ext.branch_tip("main")
                work = root / "work_dev1"
                subprocess.run(["git", "clone", str(team_dir / "store.git"), str(work)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(work), "config", "user.email", "dev1@test"], check=True)
                subprocess.run(["git", "-C", str(work), "config", "user.name", "dev1"], check=True)
                (work / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
                subprocess.run(["git", "-C", str(work), "commit", "-m", "update value"], check=True, capture_output=True)
                sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
                subprocess.run(
                    ["git", "-C", str(work), "push", "origin", "HEAD:refs/seats/dev1/head"],
                    check=True, capture_output=True, env={**os.environ, "REMOTE_USER": "dev1", "SWARMORY_SEAT": "dev1"},
                )
                git_ext.record_push(rt_team, "dev1", sha, "refs/seats/dev1/head", 128)
                rt_team.act("dev1", json.dumps({"action": "git.land", "key": "land-1", "body": {"commit": sha, "branch": "main"}}).encode())
                for _ in range(100):
                    if git_ext.branch_tip("main") != seed_tip:
                        break
                    await asyncio.sleep(0.02)
                new_tip = git_ext.branch_tip("main")
                assert new_tip and new_tip != seed_tip
                diff_txt = subprocess.run(["git", "--git-dir", str(team_dir / "store.git"), "diff", "refs/seed..refs/heads/main"], capture_output=True, text=True, check=True).stdout
                assert "VALUE = 2" in diff_txt
                results.append({"name": "team_git_land_no_judge", "ok": True, "landed": new_tip[:8]})
        finally:
            rt_team.close()

        # 3. Eval embargo SUTVA + external .py non-coding extension
        ext_file = root / "s3_ext.py"
        ext_file.write_text(
            "from swarmory.core import BaseExtension, EmittedEvent\n"
            "class S3Ext(BaseExtension):\n"
            "    name = 's3'\n"
            "    group_scoped = True\n"
            "    actions = {'s3.submit': {'val': ('float', 0.0, 1.0)}}\n"
            "    def __init__(self, target=0.5):\n"
            "        self.target, self.by_group = float(target), {}\n"
            "    def on_event(self, ev):\n"
            "        if ev.kind == 's3.score': self.by_group.setdefault(ev.group or 'all', []).append(ev.body['score'])\n"
            "    def emit(self, ev, view):\n"
            "        if ev.kind == 'a.s3.submit':\n"
            "            return [EmittedEvent(kind='s3.score', body={'seat': ev.by, 'score': round(1.0 - abs(ev.body['val'] - self.target), 4)}, group=ev.group)]\n"
            "        return []\n",
            encoding="utf-8",
        )
        s3_ext, _ = load_extension({"use": "./s3_ext.py:S3Ext", "target": 0.8}, base_dir=root)
        emb_ext, _ = load_extension({"use": "embargo"})
        rt_eval = Runtime(
            root / "eval_run",
            {"run_id": "try-eval", "embargo": True, "groups": [{"name": "red"}, {"name": "blue"}],
             "seats": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}]},
            sec,
            extensions=[emb_ext, s3_ext],
        )
        try:
            rt_eval.act("r1", json.dumps({"action": "s3.submit", "key": "s1", "body": {"val": 0.8}}).encode())
            rt_eval.act("b1", json.dumps({"action": "s3.submit", "key": "s2", "body": {"val": 0.3}}).encode())
            assert rt_eval.view(viewer_seat="r1").ext_state("s3") == [1.0]
            assert rt_eval.view(viewer_seat="b1").ext_state("s3") == [0.5]
            results.append({"name": "eval_embargo_external_ext", "ok": True, "scores": {"red": 1.0, "blue": 0.5}})
        finally:
            rt_eval.close()

    digest = hashlib.sha256(json.dumps([r["name"] for r in results]).encode()).hexdigest()[:16]
    return {"ok": all(r["ok"] for r in results), "checks": results, "digest": digest}

"""Zero-credential offline self-test suite (`swarmory check`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from typing import Any

import httpx

from swarmory.cli import _parse_act_body
from swarmory.config import KITS_DIR, load_design
from swarmory.core import Runtime
from swarmory.proxy.server import InProcessMeter, ProxyServer
from swarmory.reader import fold_run_state
from swarmory.registry import compute_config_hash, load_extension, load_extensions
from swarmory.server import create_app


async def run_checks() -> dict[str, Any]:
    """Verify built-ins, co-located InProcessMeter proxy, custom external extension replay, and act schema coercion."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="swarmory-check-") as td:
        root = Path(td)
        sec = {
            "secret": secrets.token_hex(32), "op": secrets.token_hex(16),
            "view": secrets.token_hex(16), "proxy": secrets.token_hex(16),
        }

        # 1. Default team kit with Git disabled + optional task-board enabled
        chat_design = load_design({
            "kit": "team",
            "extension": [{"use": "git", "enabled": False}, {"use": "task-board"}],
            "team": [{"name": "default", "branch": "main"}],
            "agent": [{"name": "alice", "team": "default"}, {"name": "bob", "team": "default"}],
        }, kits_dir=KITS_DIR)
        chat_exts, chat_hashes = load_extensions(chat_design["extension"])
        chat_dir = root / "chat_run"
        rt_chat = Runtime(chat_dir, {**chat_design, "run_id": "check-chat", "config_hash": compute_config_hash(chat_design, chat_hashes)}, sec, extensions=chat_exts)
        try:
            assert not (chat_dir / "store.git").exists()
            rt_chat.act("alice", json.dumps({"action": "message-board.send", "key": "c1", "body": {"channel": "general", "text": "hello @bob"}}).encode())
            rt_chat.act("alice", json.dumps({"action": "task-board.open", "key": "i1", "body": {"title": "draft outline"}}).encode())
            rt_chat.act("bob", json.dumps({"action": "task-board.claim_next", "key": "i2", "body": {}}).encode())
            assert rt_chat.exts.by_name["task-board"].read_state({}, rt_chat.view())["counts"]["claimed"] == 1
            results.append({"name": "builtins_no_git", "ok": True, "events": rt_chat.log.last_seq()})
        finally:
            rt_chat.close()

        # 2. Built-in git + review + co-located InProcessMeter proxy on one Starlette app
        seed_dir = root / "seed_repo"
        seed_dir.mkdir()
        (seed_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        default_design = load_design({
            "kit": "team",
            "no_web": True,
            "extension": [{"use": "git", "seed_path": str(seed_dir)}, {"use": "review", "require_review": False}],
            "team": [{"name": "default", "branch": "main"}],
            "agent": [
                {"name": "dev1", "team": "default", "model": "claude-sonnet-4-6"},
                {"name": "dev2", "team": "default", "model": "claude-sonnet-4-6"},
            ],
        }, kits_dir=KITS_DIR)
        code_exts, code_hashes = load_extensions(default_design["extension"])
        code_dir = root / "code_run"
        rt_code = Runtime(code_dir, {**default_design, "run_id": "check-default", "config_hash": compute_config_hash(default_design, code_hashes)}, sec, extensions=code_exts)

        def _fake_upstream(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            assert not any(t.get("type", "").startswith("web_search") for t in (body.get("tools") or []))
            return httpx.Response(
                200,
                json={"id": "msg_check", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 100, "output_tokens": 50}},
            )

        proxy = ProxyServer(
            meter=InProcessMeter(rt_code),
            default_run="check-default",
            env={"ANTHROPIC_API_KEY": "sk-ant-selftest"},
            upstream_transport=httpx.MockTransport(_fake_upstream),
        )
        app_code = create_app(rt_code, proxy=proxy)
        try:
            async with app_code.router.lifespan_context(app_code):
                git_ext = rt_code.ext("git")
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
                rt_code.act("dev1", json.dumps({"action": "git.merge", "key": "merge-1", "body": {"commit": sha, "branch": "main"}}).encode())
                await rt_code.flush_commits()
                new_tip = git_ext.branch_tip("main")
                assert new_tip and new_tip != seed_tip
                diff_txt = subprocess.run(["git", "--git-dir", str(code_dir / "store.git"), "diff", "refs/seed..refs/heads/main"], capture_output=True, text=True, check=True).stdout
                assert "VALUE = 2" in diff_txt

                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_code), base_url="http://test") as hc:
                    resp = await hc.post(
                        "/anthropic/v1/messages",
                        headers={"x-api-key": rt_code.proxy_token("dev1")},
                        json={"model": "claude-sonnet-4-6", "max_tokens": 32, "tools": [{"type": "web_search_20250305", "name": "web_search"}], "messages": [{"role": "user", "content": "hi"}]},
                    )
                    assert resp.status_code == 200
                    assert rt_code.budgets.spent_of("agent/dev1", "tokens") == 150
                results.append({"name": "git_review_and_inprocess_proxy", "ok": True, "merged": new_tip[:8]})
        finally:
            rt_code.close()

        # 3. Multi-team isolation + custom ./ext.py + GET /schemas coercion + live & offline replay
        ext_file = root / "custom_ext.py"
        ext_file.write_text(
            "from swarmory.core import BaseExtension, EmittedEvent\n"
            "class CustomExt(BaseExtension):\n"
            "    name = 'custom'\n"
            "    team_scoped = True\n"
            "    actions = {'custom.submit': {'code': ('str', 32), 'flag': ('bool',), 'tags': ('list', ('str', 32), 8)}}\n"
            "    def __init__(self):\n"
            "        self.by_team = {}\n"
            "    def state_for(self, team):\n"
            "        return list(self.by_team.get(team or 'default', []))\n"
            "    def apply_event(self, ev):\n"
            "        if ev.kind == 'a.custom.submit':\n"
            "            self.by_team.setdefault(ev.team or 'default', []).append(ev.body)\n"
            "    def read_state(self, params, view):\n"
            "        if view.viewer_team:\n"
            "            return {'items': list(self.by_team.get(view.viewer_team, []))}\n"
            "        return {'teams': {t: {'items': list(v)} for t, v in sorted(self.by_team.items())}}\n",
            encoding="utf-8",
        )
        custom_ext, _ = load_extension({"use": "./custom_ext.py:CustomExt"}, base_dir=root)
        eval_dir = root / "eval_run"
        eval_cfg = {
            "run_id": "check-custom",
            "no_web": True,
            "teams": [{"name": "red"}, {"name": "blue"}],
            "agents": [{"name": "r1", "team": "red"}, {"name": "b1", "team": "blue"}],
            "extension": [{"use": f"{ext_file}:CustomExt"}],
        }
        rt_eval = Runtime(eval_dir, eval_cfg, sec, extensions=[custom_ext])
        app_eval = create_app(rt_eval)
        try:
            async with app_eval.router.lifespan_context(app_eval):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_eval), base_url="http://test") as hc:
                    schemas = (await hc.get("/schemas", headers={"Authorization": f"Bearer {rt_eval.agent_token('r1')}"})).json()
                    assert "custom.submit" in schemas
                    body_r = _parse_act_body("custom.submit", None, None, ["--code", "123", "--flag", "true", "--tags", "a,b"], schemas=schemas)
                    assert body_r == {"code": "123", "flag": True, "tags": ["a", "b"]}
                    r_act = await hc.post("/act", headers={"Authorization": f"Bearer {rt_eval.agent_token('r1')}"}, json={"action": "custom.submit", "key": "k1", "body": body_r})
                    assert r_act.status_code == 200
                    b_act = await hc.post("/act", headers={"Authorization": f"Bearer {rt_eval.agent_token('b1')}"}, json={"action": "custom.submit", "key": "k2", "body": {"code": "456", "flag": False, "tags": ["z"]}})
                    assert b_act.status_code == 200
                assert rt_eval.view(viewer_agent="r1").ext_state("custom") == [{"code": "123", "flag": True, "tags": ["a", "b"]}]
                assert rt_eval.view(viewer_agent="b1").ext_state("custom") == [{"code": "456", "flag": False, "tags": ["z"]}]
        finally:
            rt_eval.close()
        (eval_dir / "config.json").write_text(json.dumps(eval_cfg), encoding="utf-8")
        off_untrusted = fold_run_state(eval_dir, trust_extensions=False)
        off_trusted = fold_run_state(eval_dir, trust_extensions=True)
        assert off_untrusted["sections"]["custom"]["count"] == 2
        assert off_trusted["sections"]["custom"]["teams"]["red"]["items"] == [{"code": "123", "flag": True, "tags": ["a", "b"]}]
        results.append({"name": "custom_ext_schemas_and_replay", "ok": True})

    return {"ok": all(r["ok"] for r in results), "checks": results}

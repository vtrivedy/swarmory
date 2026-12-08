"""Tests for minimal core extension hooks and the standalone opt-in Newsroom extension."""
from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from swarmory.config import load_design
from swarmory.core import BaseExtension, Runtime
from swarmory.core.auth import Refusal
from swarmory.extensions import BUILTIN_EXTENSIONS, GitExtension, JobsExtension
from swarmory.extensions.channels import ChannelsExtension
from swarmory.extensions.issues import IssuesExtension
from swarmory.extensions.newsroom import NewsroomExtension
from swarmory.extensions.newsroom.room import build_room_snapshot, format_room_markdown
from swarmory.extensions.newsroom.spec import SPEC_CATALOG, validate_ui_spec
from swarmory.guide import generate_guide
from swarmory.launcher import AsyncLauncher
from swarmory.reader import fold_run_state
from swarmory.server import create_app
from swarmory.viewer.server import ViewerState, create_viewer_app

_SECRETS = {"secret": "test-secret", "op": "test-op", "proxy": "test-proxy", "view": "test-view"}


@contextlib.contextmanager
def _open_rt(run_dir: Path, cfg: dict[str, Any], exts: list[Any]):
    rt = Runtime(run_dir, cfg, _SECRETS, exts)
    try:
        yield rt
    finally:
        rt.close()


def _act_bytes(action: str, key: str, body: dict[str, Any], *, to: str | None = None) -> bytes:
    payload: dict[str, Any] = {"action": action, "key": key, "body": body}
    if to is not None:
        payload["to"] = to
    return json.dumps(payload).encode("utf-8")


def _sample_spec() -> dict[str, Any]:
    return {
        "version": 1,
        "root": "page",
        "elements": {
            "page": {"type": "Stack", "props": {"gap": 16}, "children": ["hero", "kpis", "map", "cmp", "ws", "tbl", "fc", "md", "note"]},
            "hero": {
                "type": "Headline",
                "props": {
                    "problem": "Evaluate two approaches.",
                    "title": "Approach A passed all checks; Approach B is unverified.",
                    "thesis": "Read both diffs and verified outputs.",
                    "status": "partial",
                    "where_to_look": [{"label": "Workstream A", "slug": "beat-a", "why": "Landed and verified"}],
                },
            },
            "kpis": {
                "type": "KPIStrip",
                "props": {
                    "items": [
                        {"label": "Landed", "value": "1/2", "provenance": "on_main", "detail": "main updated"},
                        {"label": "Checks", "value": "10/10", "provenance": "verified"},
                    ]
                },
            },
            "map": {"type": "HtmlWidget", "props": {"title": "Map", "height": 220, "html": "<svg viewBox='0 0 200 80'></svg>"}},
            "cmp": {
                "type": "Comparison",
                "props": {
                    "title": "Side by side",
                    "columns": ["A", "B"],
                    "rows": [{"label": "Status", "values": ["Landed", "Branch only"], "highlight": 0}],
                },
            },
            "ws": {
                "type": "WorkstreamGrid",
                "props": {
                    "items": [
                        {"slug": "beat-a", "title": "Workstream A", "status": "done", "summary": "Completed", "metric": "10/10"},
                    ]
                },
            },
            "tbl": {
                "type": "DataTable",
                "props": {"title": "Runs", "columns": ["id", "score"], "rows": [{"id": "r1", "score": 1.0}]},
            },
            "fc": {"type": "FileCard", "props": {"title": "README", "path": "README.md"}},
            "md": {"type": "Markdown", "props": {"text": "## Notes\nVerified locally."}},
            "note": {"type": "Callout", "props": {"tone": "warn", "title": "Caveat", "text": "Workstream B unmerged."}},
        },
    }


def test_core_default_kits_exclude_newsroom_and_generic_hooks_work(tmp_path: Path):
    design = load_design({"kit": "message-board", "agent": [{"name": "ada", "harness": "mock"}]})
    ext_names = {e["use"] for e in design["extension"]}
    assert "newsroom" not in ext_names

    class CustomExt(BaseExtension):
        name = "custom"

        def guide_section(self, agent, view):
            return f"## Custom Guidance for {agent['name']}"

        def inbox_context(self, agent, view):
            return f"## Live Context\nHello {agent}"

        def room_summary(self, view):
            return {"title": "Custom Metrics", "summary": "All green", "lines": ["metric=100%"]}

    cfg = {"agents": [{"name": "ada", "team": "default", "read_only": True}]}
    with _open_rt(tmp_path, cfg, [CustomExt()]) as rt:
        guide = generate_guide(cfg["agents"][0], extensions=rt.exts.list, view=rt.view(viewer_agent="ada"))
        assert "## Custom Guidance for ada" in guide

        async def _check_deliver() -> None:
            app = create_app(rt)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as cli:
                r = await cli.get("/deliver", params={"after": 0, "wait": 0}, headers={"Authorization": f"Bearer {rt.agent_token('ada')}"})
                assert r.status_code == 200
                data = r.json()
                assert "## Live Context\nHello ada" in data.get("context", "")

        asyncio.run(_check_deliver())


def test_read_only_agent_cannot_land_or_push_git(tmp_path: Path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    git_ext = GitExtension()
    cfg = {
        "seed_path": str(seed),
        "agents": [
            {"name": "ada", "team": "default"},
            {"name": "obs", "team": "default", "read_only": True},
        ],
    }
    with _open_rt(tmp_path / "run", cfg, [git_ext]) as rt:
        git_ext.init_store(rt.folder, seed_path=seed, teams=[{"name": "default", "branch": "main"}])
        with pytest.raises(Refusal) as exc:
            rt.act("obs", _act_bytes("git.land", "k1", {"commit": "HEAD"}))
        assert exc.value.kind == "unauthorized_action"
        assert exc.value.status == 403


def test_newsroom_spec_validator_10_components_and_limits():
    assert set(SPEC_CATALOG) == {
        "Stack", "Headline", "KPIStrip", "HtmlWidget", "Comparison",
        "WorkstreamGrid", "DataTable", "FileCard", "Markdown", "Callout",
    }
    assert validate_ui_spec(_sample_spec()) is None

    for removed in ("Chart", "Timeline", "Tabs", "Collapsible", "Grid", "DiffCard", "Unknown"):
        bad = {"version": 1, "root": "r", "elements": {"r": {"type": removed, "props": {}}}}
        assert validate_ui_spec(bad) is not None

    bad_table = {"version": 1, "root": "t", "elements": {"t": {"type": "DataTable", "props": {"schema": "x@1"}}}}
    assert validate_ui_spec(bad_table) is not None

    cyc = {
        "version": 1,
        "root": "a",
        "elements": {
            "a": {"type": "Stack", "children": ["b"]},
            "b": {"type": "Stack", "children": ["a"]},
        },
    }
    assert validate_ui_spec(cyc) is not None


def test_newsroom_extension_publish_isolation_guide_inbox_and_offline_replay(tmp_path: Path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "README.md").write_text("# Demo\nHello world.\n", encoding="utf-8")

    nr = NewsroomExtension(editor="editor", cooldown_ticks=2)
    jobs_ext = JobsExtension()
    git_ext = GitExtension()
    ch_ext = ChannelsExtension()
    iss_ext = IssuesExtension()
    cfg = {
        "run_id": "run-nr-test",
        "seed_path": str(seed),
        "extension": [{"use": "newsroom", "editor": "editor"}, {"use": "jobs"}, {"use": "git"}, {"use": "channels"}, {"use": "issues"}],
        "agents": [
            {"name": "ada", "team": "default", "role": "builder"},
            {"name": "editor", "team": "default", "role": "editor", "read_only": True},
        ],
    }
    run_dir = tmp_path / "run"
    with _open_rt(run_dir, cfg, [nr, jobs_ext, git_ext, ch_ext, iss_ext]) as rt:
        git_ext.init_store(run_dir, seed_path=seed, teams=[{"name": "default", "branch": "main"}])
        (run_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (run_dir / "instruction.md").write_text("# Demo Mission\nBuild two things.\n", encoding="utf-8")

        # Non-editor cannot publish global edition; editor cannot open/claim/close issues
        with pytest.raises(Refusal) as exc:
            rt.act("ada", _act_bytes("newsroom.publish", "p0", {
                "slug": "overview", "title": "Hi", "format": "markdown", "scope": "global", "body": "no",
            }))
        assert exc.value.kind == "editor_only"
        with pytest.raises(Refusal) as exc_iss:
            rt.act("editor", _act_bytes("issues.open", "i-ed", {"title": "Duplicate"}))
        assert exc_iss.value.kind == "unauthorized_action"

        # Editor publishes global spec + local beat + fact
        rt.act("editor", _act_bytes("newsroom.fact", "f1", {
            "id": "m1", "kind": "metric", "label": "Pass rate", "value": "10/10",
        }))
        rt.act("editor", _act_bytes("newsroom.publish", "p1", {
            "slug": "overview", "title": "Opening Review", "format": "spec", "scope": "global",
            "status": "live", "summary": "Initial state", "body": json.dumps(_sample_spec()), "pin": True,
        }))
        rt.act("editor", _act_bytes("newsroom.publish", "p2", {
            "slug": "beat-a", "title": "Workstream A", "format": "markdown", "scope": "local",
            "beat": "beat-a", "status": "final", "summary": "Landed", "body": "## Workstream A\nAll green.",
        }))

        # Guide sections: editor gets Newsroom playbook, worker gets short collaboration note, zero domain leaks
        ed_guide = generate_guide(cfg["agents"][1], extensions=rt.exts.list, view=rt.view(viewer_agent="editor"))
        wk_guide = generate_guide(cfg["agents"][0], extensions=rt.exts.list, view=rt.view(viewer_agent="ada"))
        assert "newsroom.publish" in ed_guide and "HtmlWidget" in ed_guide and "WorkstreamGrid" in ed_guide
        assert "harbor" not in ed_guide.lower() or "jobs.run" in ed_guide.lower()
        assert "parcel" not in ed_guide.lower() and "decoy" not in ed_guide.lower()
        assert "@editor" in wk_guide

        # Inbox context: editor gets Live Room Snapshot, worker gets None
        assert "## Live Room Snapshot" in (nr.inbox_context("editor", rt.view(viewer_agent="editor")) or "")
        assert nr.inbox_context("ada", rt.view(viewer_agent="ada")) is None

        # Live viewer routes (/ext/newsroom/app.html, /ext/newsroom/room, /ext/newsroom/state, /api/file)
        async def _check_live_viewer() -> None:
            app = create_app(rt)
            view_hdr = {"Authorization": f"Bearer {rt.view_token}"}
            op_hdr = {"Authorization": f"Bearer {rt.op_token}"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as cli:
                r_app = await cli.get("/ext/newsroom/app.html")
                assert r_app.status_code == 200 and "text/html" in r_app.headers["content-type"]

                r_room = await cli.get("/ext/newsroom/room", headers=view_hdr)
                assert r_room.status_code == 200
                room = r_room.json()
                assert any(f["path"] == "README.md" for f in room["trunk"]["files"])

                r_state = await cli.get("/ext/newsroom/state", headers=view_hdr)
                assert r_state.status_code == 200
                st_data = r_state.json()
                assert st_data["_ui_url"] == "/ext/newsroom/app.html"
                assert st_data["_tab_label"] == "Review"
                assert st_data["_tab_primary"] is True
                assert len(st_data["_interfaces"]) == 2

                r_meta_v = await cli.get("/api/meta", headers=view_hdr)
                r_meta_o = await cli.get("/api/meta", headers=op_hdr)
                assert r_meta_v.json()["can_steer"] is False
                assert r_meta_o.json()["can_steer"] is True

        asyncio.run(_check_live_viewer())

    # Offline replay + offline viewer routes
    folded = fold_run_state(run_dir)
    assert "newsroom" in folded["sections"]
    assert folded["sections"]["newsroom"]["_ui_url"] == "/ext/newsroom/app.html"
    assert len(folded["sections"]["newsroom"]["_interfaces"]) == 2

    vs = ViewerState(run_dir=run_dir)
    try:
        async def _check_offline_viewer() -> None:
            app = create_viewer_app(vs)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as cli:
                r_app = await cli.get("/ext/newsroom/app.html")
                assert r_app.status_code == 200
                r_room = await cli.get("/ext/newsroom/room")
                assert r_room.status_code == 200
                r_file = await cli.get("/api/file", params={"path": "README.md"})
                assert r_file.status_code == 200 and "Hello world." in r_file.json()["content"]

        asyncio.run(_check_offline_viewer())
    finally:
        vs.close()


def test_newsroom_epilogue_stops_workers_and_exits_early_on_final(tmp_path: Path):
    class FakeSandbox:
        kind = "local"

        def __init__(self) -> None:
            self.stopped: list[str] = []

        async def start(self, spec: dict[str, Any]) -> str:
            return f"sb-{spec['tags']['agent']}"

        async def stop(self, sid: str) -> None:
            self.stopped.append(sid)

        async def list_live(self, _tags: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            return []

    nr = NewsroomExtension(editor="editor", epilogue_seconds=10.0)
    cfg = {
        "agents": [
            {"name": "ada", "team": "default", "harness": "mock", "role": "builder"},
            {"name": "editor", "team": "default", "harness": "mock", "role": "editor", "read_only": True},
        ],
    }
    with _open_rt(tmp_path, cfg, [nr]) as rt:
        sb = FakeSandbox()
        launcher = AsyncLauncher(rt, sb, server_url="http://127.0.0.1:9", run_timeout_seconds=100.0)
        launcher.sandbox_ids = {"ada": "sb-ada", "editor": "sb-editor"}

        # Verify deadline padding for epilogue agent
        spec_w = launcher.build_agent_spec(cfg["agents"][0])
        spec_e = launcher.build_agent_spec(cfg["agents"][1])
        assert float(spec_e["env"]["SWARMORY_DEADLINE"]) > float(spec_w["env"]["SWARMORY_DEADLINE"]) + 50.0

        async def _run() -> float:
            async def _sim_editor() -> None:
                await asyncio.sleep(0.15)
                assert "sb-ada" in sb.stopped and "sb-editor" not in sb.stopped
                rt.act("editor", _act_bytes("newsroom.publish", "p-final", {
                    "slug": "overview", "title": "Final", "format": "spec", "scope": "global",
                    "status": "final", "body": json.dumps(_sample_spec()), "pin": True,
                }))
                rt.turn_end("editor", {"turn": 1, "status": "ok"})

            t0 = time.monotonic()
            task = asyncio.create_task(_sim_editor())
            await launcher._run_extension_epilogues()
            await task
            return time.monotonic() - t0

        elapsed = asyncio.run(_run())
        assert elapsed < 3.0
        evs = rt.log.iter_events(after=0)
        assert any(e.kind == "newsroom.final_edition" for e in evs)
        assert any(e.kind == "newsroom.published" and e.body.get("status") == "final" for e in evs)


def test_jobs_extension_room_summary_flows_into_newsroom_room(tmp_path: Path):
    jobs_ext = JobsExtension()
    nr = NewsroomExtension(editor="editor")
    cfg = {"agents": [{"name": "ada", "team": "default"}, {"name": "editor", "team": "default", "role": "editor"}]}
    with _open_rt(tmp_path, cfg, [jobs_ext, nr]) as rt:
        rt.act("ada", _act_bytes("jobs.run", "jr1", {"path": "tasks/t1", "harbor_agent": "oracle", "attempts": 1}))
        rt.append("jobs", "jobs.completed", {"id": "j1", "status": "done", "result": {"ok": True, "passed": 1, "total": 1, "mean_reward": 1.0}}, team="default")
        summary = jobs_ext.room_summary(rt.view())
        assert summary is not None and summary["passed"] == 1 and summary["total"] == 1
        md = nr.inbox_context("editor", rt.view(viewer_agent="editor")) or ""
        assert "Verification / Harbor Jobs" in md and "tasks/t1" in md and "oracle=PASS(j1" in md

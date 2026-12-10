"""Tests for minimal core extension hooks and the standalone opt-in Newsroom extension."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

import swarmory.extensions.newsroom as newsroom_mod
from swarmory.config import load_design
from swarmory.core import BaseExtension, Runtime
from swarmory.core.auth import Refusal
from swarmory.extensions import GitExtension, JobsExtension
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
            "page": {
                "type": "Stack",
                "props": {"gap": 16},
                "children": ["hero", "metrics", "kpis", "diag", "map", "cmp", "ws", "wsg", "tbl", "ev_inline", "fc", "md", "note"],
            },
            "hero": {
                "type": "Headline",
                "props": {
                    "problem": "Evaluate two approaches.",
                    "title": "Approach A passed all checks; Approach B is unverified.",
                    "thesis": "Read both outputs and verified results.",
                    "status": "partial",
                    "exceptions": ["Track B has no final run yet."],
                    "where_to_look": [{"label": "Workstream A", "slug": "beat-a", "why": "Verified output"}],
                },
            },
            "metrics": {
                "type": "MetricStrip",
                "props": {
                    "items": [
                        {"label": "Checks", "value": "10/10", "delta": "+2", "flag": "ok", "status": "pass", "provenance": "verified", "detail": "All passing"},
                    ]
                },
            },
            "kpis": {
                "type": "KPIStrip",
                "props": {
                    "items": [
                        {"label": "Landed", "value": "1/2", "provenance": "on_main", "detail": "main updated"},
                    ]
                },
            },
            "diag": {
                "type": "Diagram",
                "props": {
                    "title": "System Flow",
                    "takeaway": "Input feeds solver and verifier.",
                    "direction": "LR",
                    "nodes": [
                        {"id": "in", "label": "Input", "tone": "neutral"},
                        {"id": "solve", "label": "Solver", "sublabel": "v2", "tone": "ok"},
                    ],
                    "edges": [{"from": "in", "to": "solve", "label": "parses"}],
                },
            },
            "map": {"type": "HtmlWidget", "props": {"title": "Map", "height": 220, "html": "<svg viewBox='0 0 200 80'></svg>"}},
            "cmp": {
                "type": "Comparison",
                "props": {
                    "title": "Side by side",
                    "columns": ["A", "B"],
                    "rows": [{"label": "Status", "values": ["Verified", "Rejected"], "highlight": 0}],
                },
            },
            "ws": {
                "type": "WorkstreamList",
                "props": {
                    "title": "Tracks",
                    "items": [
                        {
                            "slug": "beat-a",
                            "title": "Workstream A",
                            "status": "done",
                            "summary": "Completed",
                            "metric": "10/10",
                            "rejected": ["Greedy parser timed out"],
                        },
                    ],
                },
            },
            "wsg": {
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
            "ev_inline": {
                "type": "Evidence",
                "props": {"title": "Verifier log", "takeaway": "All assertions green", "content": "10 passed in 0.4s", "language": "text"},
            },
            "fc": {"type": "FileCard", "props": {"title": "README", "path": "README.md"}},
            "md": {"type": "Markdown", "props": {"text": "## Notes\nVerified locally."}},
            "note": {"type": "Callout", "props": {"tone": "warn", "title": "Caveat", "text": "Workstream B incomplete."}},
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


def test_newsroom_spec_validator_catalog_and_limits():
    assert set(SPEC_CATALOG) == {
        "Stack", "Headline",
        "MetricStrip", "KPIStrip",
        "BarChart",
        "Diagram",
        "Comparison",
        "Evidence", "FileCard",
        "WorkstreamList", "WorkstreamGrid",
        "DataTable", "Markdown", "Callout", "HtmlWidget",
    }
    assert validate_ui_spec(_sample_spec()) is None

    # Evidence accepts inline content without git path, and refuses when both are missing
    ev_ok = {"root": "e", "elements": {"e": {"type": "Evidence", "props": {"content": "score=0.95", "language": "text"}}}}
    assert validate_ui_spec(ev_ok) is None
    ev_bad = {"root": "e", "elements": {"e": {"type": "Evidence", "props": {"title": "Empty"}}}}
    assert validate_ui_spec(ev_bad) is not None

    # Diagram validates direction, max 10 nodes, max 20 edges, and edge node IDs
    too_many_nodes = {
        "root": "d",
        "elements": {"d": {"type": "Diagram", "props": {"nodes": [{"id": f"n{i}", "label": f"N{i}"} for i in range(11)]}}},
    }
    assert validate_ui_spec(too_many_nodes) is not None
    bad_edge = {
        "root": "d",
        "elements": {"d": {"type": "Diagram", "props": {"nodes": [{"id": "a", "label": "A"}], "edges": [{"from": "a", "to": "missing"}]}}},
    }
    assert validate_ui_spec(bad_edge) is not None
    bad_dir = {
        "root": "d",
        "elements": {"d": {"type": "Diagram", "props": {"direction": "RL", "nodes": [{"id": "a", "label": "A"}]}}},
    }
    assert validate_ui_spec(bad_dir) is not None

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

        # Guide sections: editor gets Newsroom playbook, worker gets receipt habit, zero domain leaks
        ed_guide = generate_guide(cfg["agents"][1], extensions=rt.exts.list, view=rt.view(viewer_agent="editor"))
        wk_guide = generate_guide(cfg["agents"][0], extensions=rt.exts.list, view=rt.view(viewer_agent="ada"))
        assert "newsroom.publish" in ed_guide and "Diagram" in ed_guide and "WorkstreamList" in ed_guide and "MetricStrip" in ed_guide
        assert "parcel" not in ed_guide.lower() and "decoy" not in ed_guide.lower()
        assert "@editor" in wk_guide and "newsroom.note" in wk_guide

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
                assert room["has_git"] is True
                assert any(f["path"] == "README.md" for f in room["trunk"]["files"])

                r_state = await cli.get("/ext/newsroom/state", headers=view_hdr)
                assert r_state.status_code == 200
                st_data = r_state.json()
                assert st_data["_ui_url"] == "/ext/newsroom/app.html"
                assert st_data["_tab_label"] == "Review"
                assert st_data["_tab_primary"] is True
                assert st_data["reporters"] == []
                assert st_data["notes"] == []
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


def test_newsroom_reporters_permissions_waking_inbox_and_guides(tmp_path: Path):
    nr = NewsroomExtension(editor="editor", reporters=("rep-a",), cooldown_ticks=3)
    ch_ext = ChannelsExtension()
    iss_ext = IssuesExtension()
    cfg = {
        "agents": [
            {"name": "ada", "team": "default", "role": "builder"},
            {"name": "rep-a", "team": "default", "role": "worker", "read_only": True},
            {"name": "rep-b", "team": "default", "role": "reporter", "read_only": True},
            {"name": "editor", "team": "default", "role": "editor", "read_only": True},
        ],
    }
    with _open_rt(tmp_path, cfg, [nr, ch_ext, iss_ext]) as rt:
        # Role recognition: rep-a by name, rep-b by role
        view = rt.view()
        assert nr._is_reporter("rep-a", view) and nr._is_reporter("rep-b", view)
        assert not nr._is_reporter("ada", view) and not nr._is_reporter("editor", view)
        assert nr._is_editorial("rep-a", view) and nr._is_editorial("editor", view)
        assert nr.epilogue_agents(rt) == {"editor"}

        # Worker opens real issues so IssuesExtension doesn't preempt with not_found;
        # reporter can comment, but cannot open, claim, claim_next, close, reopen, or release
        rt.act("ada", _act_bytes("issues.open", "i-open-1", {"title": "Real task 1"}))
        rt.act("ada", _act_bytes("issues.open", "i-open-2", {"title": "Real task 2"}))
        open_ids = [i["id"] for i in iss_ext.read_state({}, rt.view())["issues"]]
        id1, id2 = open_ids[0], open_ids[1]
        rt.act("ada", _act_bytes("issues.claim", "i-cl-2", {"id": id2}))
        rt.act("ada", _act_bytes("issues.close", "i-cls-2", {"id": id2, "note": "done"}))
        rt.act("rep-b", _act_bytes("issues.comment", "i-cmt", {"id": id1, "text": "Checking progress"}))

        from swarmory.core.extensions import Act

        for action, body in (
            ("issues.open", {"title": "Nope"}),
            ("issues.claim", {"id": id1}),
            ("issues.claim_next", {}),
            ("issues.close", {"id": id1}),
            ("issues.reopen", {"id": id2}),
        ):
            with pytest.raises(Refusal) as exc:
                rt.act("rep-b", _act_bytes(action, f"k-{action}", body))
            assert exc.value.kind == "unauthorized_action"
            assert exc.value.status == 403

        rel_ref = nr.check_action(
            Act(by="rep-b", action="issues.release", kind="a.issues.release", key="k-rel", to=None, on=None, team="default", body={"id": id1}),
            rt.view(viewer_agent="rep-b"),
        )
        assert rel_ref is not None and rel_ref.kind == "unauthorized_action" and rel_ref.status == 403

        # Reporter cannot publish global edition, CAN publish local beat, fact, and note
        with pytest.raises(Refusal) as exc_g:
            rt.act("rep-a", _act_bytes("newsroom.publish", "p-glob", {
                "slug": "overview", "title": "Global", "format": "markdown", "scope": "global", "body": "no",
            }))
        assert exc_g.value.kind == "editor_only"

        rt.act("rep-a", _act_bytes("newsroom.fact", "rf1", {
            "id": "bench-p95", "kind": "metric", "label": "p95 latency", "value": "18ms", "beat": "perf",
        }))
        rt.act("rep-a", _act_bytes("newsroom.note", "rn1", {
            "beat": "perf", "status": "done", "what": "Verified p95 log", "why": "Check claim", "proof": "bench.log:18ms",
        }))
        rt.act("rep-b", _act_bytes("newsroom.publish", "rp1", {
            "slug": "beat-perf", "title": "Performance Beat", "format": "markdown", "scope": "local",
            "beat": "perf", "status": "live", "summary": "p95 verified at 18ms", "body": "## Perf\nVerified 18ms.",
        }))

        # Local beat publish wakes editor (and not rep-b or ada)
        pub_ev = [e for e in rt.log.iter_events(after=0) if e.kind == "newsroom.published"][-1]
        wake_topics, wake_agents = rt._wake_targets[pub_ev.seq]
        assert wake_topics == set()
        assert wake_agents == {"editor"}

        # Worker note wakes both reporters and editor (not ada)
        rt.act("ada", _act_bytes("newsroom.note", "wn1", {
            "beat": "perf", "status": "rejected", "what": "Tried thread pool",
            "why": "Reduce parse latency", "proof": "bench showed 2x overhead", "caveat": "GIL bound",
        }))
        note_ev = [e for e in rt.log.iter_events(after=0) if e.kind == "newsroom.note_recorded"][-1]
        n_topics, n_agents = rt._wake_targets[note_ev.seq]
        assert n_topics == set()
        assert n_agents == {"editor", "rep-a", "rep-b"}

        # Cooldown throttling applies to both editor and reporter after turn > 0, bypassed on DM or @mention
        rt.tick = 10
        rt.turns["rep-a"] = 1
        rt.turns["editor"] = 1
        rt.turn_end("rep-a", {"turn": 1, "status": "ok"})
        rt.turn_end("editor", {"turn": 1, "status": "ok"})
        rt.tick = 11
        assert nr.wake_at("rep-a", 1, rt.view()) == 13
        assert nr.wake_at("editor", 1, rt.view()) == 13

        # Explicit @mention wakes reporter immediately, editor stays on cooldown
        rt.act("ada", _act_bytes("channels.send", "m1", {"channel": "general", "text": "Hey @rep-a check this log"}))
        assert nr.wake_at("rep-a", 1, rt.view()) == 11
        assert nr.wake_at("editor", 1, rt.view()) == 13

        # Explicit @mention wakes editor immediately
        rt.act("rep-a", _act_bytes("channels.send", "m2", {"channel": "general", "text": "@editor Beat is ready"}))
        assert nr.wake_at("editor", 1, rt.view()) == 11

        # Inbox context returned for both editor and reporters, None for worker
        rep_ctx = nr.inbox_context("rep-a", rt.view(viewer_agent="rep-a")) or ""
        ed_ctx = nr.inbox_context("editor", rt.view(viewer_agent="editor")) or ""
        assert "## Live Room Snapshot" in rep_ctx and "### Local Beats" in rep_ctx and "### Worker Notes & Receipts" in rep_ctx
        assert "## Live Room Snapshot" in ed_ctx and "beat-perf" in ed_ctx
        assert nr.inbox_context("ada", rt.view(viewer_agent="ada")) is None

        # Tailored guides for all 3 roles
        wk_guide = generate_guide(cfg["agents"][0], extensions=rt.exts.list, view=rt.view(viewer_agent="ada"))
        rep_guide = generate_guide(cfg["agents"][2], extensions=rt.exts.list, view=rt.view(viewer_agent="rep-b"))
        ed_guide = generate_guide(cfg["agents"][3], extensions=rt.exts.list, view=rt.view(viewer_agent="editor"))
        assert "newsroom.note" in wk_guide and "@rep-a" in wk_guide and "@editor" in wk_guide
        assert "Newsroom Reporter" in rep_guide and "--scope local" in rep_guide and "rejected" in rep_guide
        assert "Newsroom Editor" in ed_guide and "Diagram" in ed_guide and "@rep-a" in ed_guide

        # State exposes reporters and notes
        st = nr.read_state({}, rt.view())
        assert st["reporters"] == ["rep-a", "rep-b"]
        assert len(st["notes"]) == 2
        assert st["notes"][-1]["status"] == "rejected"


def test_newsroom_note_receipts_and_no_git_room_snapshot(tmp_path: Path):
    nr = NewsroomExtension(editor="editor", reporters=("scout",))
    jobs_ext = JobsExtension()
    cfg = {
        "extension": [{"use": "newsroom", "editor": "editor", "reporters": ["scout"]}, {"use": "jobs"}],
        "agents": [
            {"name": "ada", "team": "default", "role": "researcher"},
            {"name": "scout", "team": "default", "role": "reporter", "read_only": True},
            {"name": "editor", "team": "default", "role": "editor", "read_only": True},
        ],
    }
    run_dir = tmp_path / "nogit-run"
    with _open_rt(run_dir, cfg, [nr, jobs_ext]) as rt:
        (run_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

        # Invalid beat slug is refused
        with pytest.raises(Refusal) as exc:
            rt.act("ada", _act_bytes("newsroom.note", "n-bad", {
                "beat": "BAD SLUG!", "what": "x", "why": "y", "proof": "z",
            }))
        assert exc.value.kind == "bad_schema"

        rt.act("ada", _act_bytes("newsroom.note", "n1", {
            "beat": "retrieval", "status": "rejected",
            "what": "BM25 alone missed synonyms", "why": "Check lexical baseline",
            "proof": "recall@10 = 0.42 on dev set", "caveat": "No query expansion",
        }))
        rt.act("ada", _act_bytes("newsroom.note", "n2", {
            "beat": "retrieval", "status": "done",
            "what": "Hybrid BM25 + dense rerank", "why": "Recover semantic matches",
            "proof": "recall@10 = 0.89 on dev set",
        }))
        rt.act("scout", _act_bytes("newsroom.publish", "lb1", {
            "slug": "beat-retrieval", "title": "Retrieval Findings", "format": "spec", "scope": "local",
            "beat": "retrieval", "status": "live", "summary": "Hybrid beats BM25 0.89 vs 0.42",
            "body": json.dumps({
                "root": "ev",
                "elements": {"ev": {"type": "Evidence", "props": {"title": "Eval output", "content": "recall@10: 0.89"}}},
            }),
        }))
        rt.act("ada", _act_bytes("jobs.run", "jr1", {"path": "eval/retrieval", "harbor_agent": "oracle", "attempts": 1}))
        rt.append("jobs", "jobs.completed", {"id": "j1", "status": "done", "result": {"ok": True, "passed": 1, "total": 1, "mean_reward": 1.0}}, team="default")

        evs = [e.to_dict() for e in rt.log.iter_events(after=0)]
        summary = {
            "tick": rt.tick,
            "last_seq": rt.log.last_seq(),
            "ended": False,
            "agents": [{"name": n, "role": i["role"], "state": "waiting", "turn": 1} for n, i in rt.agents.items()],
            "sections": {"newsroom": nr.read_state({}, rt.view()), "jobs": jobs_ext.read_state({}, rt.view())},
        }
        snap = build_room_snapshot(run_dir, summary, evs, ext_summaries={"jobs": jobs_ext.room_summary(rt.view())})
        assert snap["has_git"] is False
        assert snap["counts"]["notes"] == 2
        assert snap["counts"]["rejected_notes"] == 1
        assert snap["counts"]["local_beats"] == 1

        md = format_room_markdown(snap)
        assert "### Worker Notes & Receipts" in md
        assert "BM25 alone missed synonyms" in md and "rejected" in md and "No query expansion" in md
        assert "### Local Beats" in md and "beat-retrieval" in md
        assert "Verification / Harbor Jobs" in md
        # Zero git chatter in a no-git swarm
        for forbidden in ("Trunk", "Active Worker Branches", "Recent Trunk Commits", "Files Actually on", "Unmerged", "no files on main"):
            assert forbidden not in md

    # Offline replay preserves notes and reporters
    folded = fold_run_state(run_dir)
    nr_sec = folded["sections"]["newsroom"]
    assert nr_sec["reporters"] == ["scout"]
    assert len(nr_sec["notes"]) == 2
    assert nr_sec["notes"][0]["status"] == "rejected"


def test_newsroom_assets_serving_and_path_traversal_protection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_pkg = tmp_path / "nr_pkg"
    assets = fake_pkg / "dist" / "assets"
    assets.mkdir(parents=True)
    (fake_pkg / "review.html").write_text("<html>fallback</html>", encoding="utf-8")
    (fake_pkg / "dist" / "index.html").write_text("<html>vite-dist</html>", encoding="utf-8")
    (assets / "index.js").write_text("console.log('ok');", encoding="utf-8")
    (assets / "index.css").write_text("body { color: #111; }", encoding="utf-8")
    (assets / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
    secret_outside = tmp_path / "secret.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")
    (assets / "escape.js").symlink_to(secret_outside)

    monkeypatch.setattr(newsroom_mod, "__file__", str(fake_pkg / "__init__.py"))

    nr = NewsroomExtension(editor="editor")
    cfg = {"agents": [{"name": "editor", "team": "default", "role": "editor"}]}
    with _open_rt(tmp_path / "run", cfg, [nr]) as rt:
        async def _check() -> None:
            app = create_app(rt)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as cli:
                # Serves dist/index.html when present
                r_app = await cli.get("/ext/newsroom/app.html")
                assert r_app.status_code == 200 and "vite-dist" in r_app.text

                # Serves static assets with proper media types
                r_js = await cli.get("/ext/newsroom/assets/index.js")
                assert r_js.status_code == 200 and "javascript" in r_js.headers["content-type"] and "ok" in r_js.text
                r_css = await cli.get("/ext/newsroom/assets/index.css")
                assert r_css.status_code == 200 and "text/css" in r_css.headers["content-type"]
                r_svg = await cli.get("/ext/newsroom/assets/logo.svg")
                assert r_svg.status_code == 200 and "image/svg+xml" in r_svg.headers["content-type"]

                # Rejects path traversal, encoded traversal, symlinks outside assets, and missing files
                for bad in (
                    "/ext/newsroom/assets/%2e%2e/index.html",
                    "/ext/newsroom/assets/%2e%2e/%2e%2e/review.html",
                    "/ext/newsroom/assets/sub/%2e%2e/%2e%2e/index.html",
                    "/ext/newsroom/assets/escape.js",
                    "/ext/newsroom/assets/missing.js",
                ):
                    rb = await cli.get(bad)
                    assert rb.status_code in (400, 404), f"{bad} returned {rb.status_code}"
                    assert "TOP_SECRET" not in rb.text

                # Falls back to review.html when dist/index.html is removed
                (fake_pkg / "dist" / "index.html").unlink()
                r_fb = await cli.get("/ext/newsroom/app.html")
                assert r_fb.status_code == 200 and "fallback" in r_fb.text

        asyncio.run(_check())


def test_newsroom_epilogue_stops_workers_and_reporters_and_exits_early_on_final(tmp_path: Path):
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

    nr = NewsroomExtension(editor="editor", reporters=("scout",), epilogue_seconds=10.0)
    cfg = {
        "agents": [
            {"name": "ada", "team": "default", "harness": "mock", "role": "builder"},
            {"name": "scout", "team": "default", "harness": "mock", "role": "reporter", "read_only": True},
            {"name": "editor", "team": "default", "harness": "mock", "role": "editor", "read_only": True},
        ],
    }
    with _open_rt(tmp_path, cfg, [nr]) as rt:
        sb = FakeSandbox()
        launcher = AsyncLauncher(rt, sb, server_url="http://127.0.0.1:9", run_timeout_seconds=100.0)
        launcher.sandbox_ids = {"ada": "sb-ada", "scout": "sb-scout", "editor": "sb-editor"}

        # Verify deadline padding is only for epilogue agent (editor)
        spec_w = launcher.build_agent_spec(cfg["agents"][0])
        spec_r = launcher.build_agent_spec(cfg["agents"][1])
        spec_e = launcher.build_agent_spec(cfg["agents"][2])
        assert float(spec_e["env"]["SWARMORY_DEADLINE"]) > float(spec_w["env"]["SWARMORY_DEADLINE"]) + 50.0
        assert float(spec_e["env"]["SWARMORY_DEADLINE"]) > float(spec_r["env"]["SWARMORY_DEADLINE"]) + 50.0

        async def _run() -> float:
            async def _sim_editor() -> None:
                await asyncio.sleep(0.15)
                assert "sb-ada" in sb.stopped and "sb-scout" in sb.stopped and "sb-editor" not in sb.stopped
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


def test_barchart_callout_comparison_and_readability_audit(tmp_path: Path):
    from swarmory.extensions.newsroom.spec import audit_front_page_spec

    clean_spec = {
        "version": 1,
        "root": "page",
        "elements": {
            "page": {"type": "Stack", "props": {"gap": 20}, "children": ["hero", "metrics", "chart", "cmp", "risks"]},
            "hero": {
                "type": "Headline",
                "props": {
                    "problem": "Compare three trace engines on speed and disk.",
                    "title": "Trigram wins speed; Columnar wins disk",
                    "thesis": "All three passed 16 of 16 checks. Trigram is 3x faster at p99, while Columnar is 9x smaller on disk.",
                },
            },
            "metrics": {
                "type": "MetricStrip",
                "props": {
                    "items": [
                        {"label": "Exactness", "value": "3 / 3"},
                        {"label": "Fastest p99", "value": "10.7 ms"},
                        {"label": "Smallest disk", "value": "3.8 MB"},
                    ]
                },
            },
            "chart": {
                "type": "BarChart",
                "props": {
                    "title": "Latency and disk size",
                    "takeaway": "Trigram leads latency; Columnar leads disk.",
                    "panels": [
                        {
                            "title": "Warm p99",
                            "unit": "ms",
                            "lower_is_better": True,
                            "items": [
                                {"label": "Trigram", "value": 10.7, "highlight": True},
                                {"label": "SQLite", "value": 25.0},
                            ],
                        },
                        {
                            "title": "Disk size",
                            "unit": "MB",
                            "lower_is_better": True,
                            "items": [
                                {"label": "Columnar", "value": 3.8, "highlight": True, "note": "drops tokens"},
                                {"label": "Trigram", "value": 35.7},
                            ],
                        },
                    ],
                },
            },
            "cmp": {
                "type": "Comparison",
                "props": {
                    "title": "Head-to-head",
                    "columns": ["Trigram", "Columnar", "SQLite"],
                    "rows": [
                        {"label": "Warm p99", "values": ["10.7 ms", "34 ms", "25 ms"], "highlight": 0},
                        {"label": "Build time", "values": ["3.0 s", "1.8 s", "3.0 s"], "highlight": [0, 2]},
                    ],
                },
            },
            "risks": {
                "type": "Callout",
                "props": {
                    "tone": "warn",
                    "title": "Key caveats",
                    "items": ["Memory is unranked due to runner overhead.", "Columnar omits token counts."],
                },
            },
        },
    }
    assert validate_ui_spec(clean_spec) is None
    assert audit_front_page_spec(clean_spec) == []

    # Invalid BarChart & Comparison highlight bounds
    bad_bar = {"root": "b", "elements": {"b": {"type": "BarChart", "props": {"items": [{"label": "A", "value": "fast"}]}}}}
    assert "numeric value" in (validate_ui_spec(bad_bar) or "")
    bad_cmp = {
        "root": "c",
        "elements": {
            "c": {"type": "Comparison", "props": {"columns": ["A", "B"], "rows": [{"label": "x", "values": [1, 2], "highlight": 5}]}}
        },
    }
    assert "highlight" in (validate_ui_spec(bad_cmp) or "")

    # Dense front page triggers actionable editorial warnings in Editor's inbox
    dense_spec = {
        "root": "p",
        "elements": {
            "p": {"type": "Stack", "children": ["h", "m", "e"]},
            "h": {"type": "Headline", "props": {"title": "One two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen", "thesis": " ".join(["word"] * 60) + " at f60094c0."}},
            "m": {"type": "MetricStrip", "props": {"items": [{"label": f"M{i}", "value": "0.39 to 0.47 / 10.7 to 12.9 ms"} for i in range(5)]}},
            "e": {"type": "Evidence", "props": {"content": "def foo(): pass"}},
        },
    }
    assert validate_ui_spec(dense_spec) is None
    warns = audit_front_page_spec(dense_spec)
    assert any("Headline thesis" in w for w in warns)
    assert any("commit hashes" in w for w in warns)
    assert any("MetricStrip" in w for w in warns)
    assert any("BarChart" in w for w in warns)
    assert any("Evidence" in w for w in warns)

    nr = NewsroomExtension(editor="editor")
    cfg = {"agents": [{"name": "ada", "team": "default"}, {"name": "editor", "team": "default", "role": "editor"}]}
    with _open_rt(tmp_path, cfg, [nr]) as rt:
        rt.act("editor", _act_bytes("newsroom.publish", "p-dense", {
            "slug": "overview", "title": "Dense", "format": "spec", "scope": "global",
            "body": json.dumps(dense_spec), "pin": True,
        }))
        md = nr.inbox_context("editor", rt.view(viewer_agent="editor")) or ""
        assert "Front-Page Readability Check" in md and "Move raw code/file `Evidence`" in md


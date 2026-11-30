"""Behavioral tests for PagesExtension, offline reader fold, and safe viewer `_html`/`_markdown`/`_pages` pipe."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swarmory.core import Refusal, Runtime
from swarmory.extensions.embargo import EmbargoExtension
from swarmory.extensions.git_repo import GitRepoExtension, build_tree, commit_tree, ls_tree_entries, run_git
from swarmory.extensions.pages import PagesExtension, read_page_content
from swarmory.reader import fold_run_state
from swarmory.viewer.server import VIEW_HTML_PATH, ViewerState

SECRETS = {
    "secret": "test-hmac-secret-v4-pages",
    "op": "op-secret-token",
    "view": "view-secret-token",
    "gateway": "gw-secret-token",
}


def _act_bytes(action: str, key: str, body: dict[str, Any]) -> bytes:
    return json.dumps({"action": action, "key": key, "body": body}).encode("utf-8")


def _make_commit_in_bare(
    store_path: Path,
    parent_sha: str,
    updates: dict[str, bytes],
    *,
    author: str = "alice",
    message: str = "edit",
) -> str:
    entries = {p: (m, s, sz) for m, s, sz, p in ls_tree_entries(store_path, f"{parent_sha}^{{tree}}")}
    for path, content in updates.items():
        blob = run_git(store_path, "hash-object", "-w", "--stdin", input=content, text=False).decode().strip()
        entries[path] = ("100644", blob, len(content))
    tree = build_tree(store_path, entries)
    return commit_tree(store_path, tree, [parent_sha], message, author=author)


def _push_commit_as_seat(rt: Runtime, git_ext: GitRepoExtension, seat: str, sha: str) -> None:
    ref = f"refs/seats/{seat}/head"
    run_git(git_ext.store_path, "update-ref", ref, sha)
    git_ext.record_push(rt, seat, sha, ref, nbytes=128)


def _base_config(
    seats: list[dict[str, Any]] | None = None,
    groups: list[dict[str, Any]] | None = None,
    *,
    embargo: bool = False,
) -> dict[str, Any]:
    return {
        "run_id": "pages-test",
        "groups": groups or [{"name": "all", "branch": "main"}],
        "seats": seats or [{"name": "alice", "group": "all"}, {"name": "bob", "group": "all"}],
        "budget": {"usd": 5.0},
        "embargo": embargo,
    }


# ---------------------------------------------------------------------------
# 1. Inline pages, versioning, pinning, compact snapshots, and schema guards
# ---------------------------------------------------------------------------


def test_inline_pages_versioning_pinning_and_validation(tmp_path: Path):
    pages_ext = PagesExtension(max_pages=2, max_page_bytes=4096)
    rt = Runtime(tmp_path / "run-inline", _base_config(), SECRETS, extensions=[pages_ext])
    try:
        # Publish first page (markdown) -> auto-pinned as version 1
        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k1",
                {
                    "slug": "overview",
                    "title": "Architecture Overview",
                    "format": "markdown",
                    "body": "# Hello\nInitial summary.",
                    "summary": "First cut",
                },
            ),
        )
        snap = pages_ext.snapshot({}, rt.view())
        assert snap["count"] == 1
        assert snap["pinned"] == "overview"
        assert snap["_markdown"] == "# Hello\nInitial summary."
        assert "_html" not in snap
        assert len(snap["_pages"]) == 1
        assert snap["_pages"][0]["version"] == 1
        assert snap["_pages"][0]["by"] == "alice"
        assert snap["pages"][0]["summary"] == "First cut"

        # Republish same slug -> version increments to 2, count stays 1
        rt.act(
            "bob",
            _act_bytes(
                "pages.publish",
                "k2",
                {
                    "slug": "overview",
                    "title": "Architecture Overview v2",
                    "format": "markdown",
                    "body": "# Hello v2\nUpdated summary.",
                },
            ),
        )
        snap2 = pages_ext.snapshot({}, rt.view())
        assert snap2["count"] == 1
        assert snap2["pages"][0]["version"] == 2
        assert snap2["pages"][0]["by"] == "bob"
        assert snap2["_markdown"] == "# Hello v2\nUpdated summary."

        # Publish second page (html) without pin -> overview stays pinned
        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k3",
                {
                    "slug": "demo-app",
                    "title": "Interactive Demo",
                    "format": "html",
                    "body": "<h1>Demo v1</h1>",
                    "pin": False,
                },
            ),
        )
        snap3 = pages_ext.snapshot({}, rt.view())
        assert snap3["count"] == 2
        assert snap3["pinned"] == "overview"
        assert [p["slug"] for p in snap3["_pages"]] == ["overview", "demo-app"]
        assert "_markdown" in snap3 and "_html" not in snap3

        # Pin second page -> active switches to demo-app and exposes _html, pinned first
        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k4",
                {
                    "slug": "demo-app",
                    "title": "Interactive Demo v2",
                    "format": "html",
                    "body": "<h1>Demo v2</h1><script>console.log(1)</script>",
                    "pin": True,
                },
            ),
        )
        snap4 = pages_ext.snapshot({}, rt.view())
        assert snap4["count"] == 2
        assert snap4["pinned"] == "demo-app"
        assert [p["slug"] for p in snap4["_pages"]] == ["demo-app", "overview"]
        assert snap4["_pages"][0]["version"] == 2
        assert snap4["_html"] == "<h1>Demo v2</h1><script>console.log(1)</script>"
        assert "_markdown" not in snap4

        # Compact snapshot omits content blobs and pipe keys
        compact = pages_ext.snapshot({"compact": True}, rt.view())
        assert compact["count"] == 2
        assert compact["pinned"] == "demo-app"
        assert "_pages" not in compact and "_html" not in compact and "_markdown" not in compact
        assert all("content" not in p and "body" not in p for p in compact["pages"])

        # max_pages=2 blocks a 3rd new slug (429), while updating an existing slug still succeeds
        with pytest.raises(Refusal) as exc_cap:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k5",
                    {"slug": "third-page", "title": "Too Many", "format": "markdown", "body": "nope"},
                ),
            )
        assert exc_cap.value.kind == "too_many_pages"
        assert exc_cap.value.status == 429

        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k6",
                {"slug": "overview", "title": "Overview v3", "format": "markdown", "body": "still allowed at cap"},
            ),
        )
        assert next(p["version"] for p in pages_ext.snapshot({}, rt.view())["pages"] if p["slug"] == "overview") == 3

        # XOR validation: neither body nor path -> bad_schema
        with pytest.raises(Refusal) as exc_neither:
            rt.act(
                "alice",
                _act_bytes("pages.publish", "k7", {"slug": "overview", "title": "Empty", "format": "markdown"}),
            )
        assert exc_neither.value.kind == "bad_schema"

        # XOR validation: both body and path -> bad_schema
        with pytest.raises(Refusal) as exc_both:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k8",
                    {"slug": "overview", "title": "Both", "format": "html", "body": "<p>x</p>", "path": "a.html"},
                ),
            )
        assert exc_both.value.kind == "bad_schema"

        # Path without git_repo -> no_git_repo
        with pytest.raises(Refusal) as exc_nogit:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k9",
                    {"slug": "overview", "title": "No Git", "format": "html", "path": "index.html"},
                ),
            )
        assert exc_nogit.value.kind == "no_git_repo"

        # Invalid slugs rejected
        for idx, bad_slug in enumerate(("BadCaps", "-leading", "_under", "a/b", "has space", "")):
            with pytest.raises(Refusal) as exc_slug:
                rt.act(
                    "alice",
                    _act_bytes(
                        "pages.publish",
                        f"kbad{idx}",
                        {"slug": bad_slug, "title": "Bad", "format": "markdown", "body": "x"},
                    ),
                )
            assert exc_slug.value.kind == "bad_schema"
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 2. Git-backed pages, path traversal, missing/oversized/binary/unpushed guards
# ---------------------------------------------------------------------------


def test_git_backed_pages_and_guards(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "README.md").write_text("# Seed Readme\n", encoding="utf-8")

    git_ext = GitRepoExtension(seed_path=seed_dir)
    pages_ext = PagesExtension(max_pages=8, max_page_bytes=256)
    run_dir = tmp_path / "run-git"
    rt = Runtime(run_dir, _base_config(), SECRETS, extensions=[git_ext, pages_ext])
    try:
        seed_sha = git_ext.init_store(run_dir, seed_path=seed_dir, groups=[{"name": "all", "branch": "main"}])

        # Fallback to branch tip / seed when seat hasn't pushed yet
        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k-seed",
                {"slug": "seed-readme", "title": "Seed Readme", "format": "markdown", "path": "README.md"},
            ),
        )
        snap_seed = pages_ext.snapshot({}, rt.view())
        assert snap_seed["_markdown"] == "# Seed Readme\n"
        assert snap_seed["pages"][0]["commit"] == seed_sha

        # Alice commits an HTML report, an oversized file, and a non-UTF-8 binary file
        html_bytes = b"<!doctype html><html><body><h1>Benchmark Chart</h1></body></html>"
        big_bytes = b"x" * 400
        bin_bytes = b"\xff\xfe\x00\x80not-utf8"
        sha1 = _make_commit_in_bare(
            git_ext.store_path,
            seed_sha,
            {
                "reports/bench.html": html_bytes,
                "reports/huge.html": big_bytes,
                "reports/bin.dat": bin_bytes,
            },
            author="alice",
            message="add reports",
        )
        _push_commit_as_seat(rt, git_ext, "alice", sha1)

        # Publish git-backed HTML page with explicit commit
        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k-html",
                {
                    "slug": "bench",
                    "title": "Benchmark Report",
                    "format": "html",
                    "path": "reports/bench.html",
                    "commit": sha1,
                    "pin": True,
                },
            ),
        )
        snap = pages_ext.snapshot({}, rt.view())
        assert snap["pinned"] == "bench"
        assert snap["_html"] == html_bytes.decode("utf-8")
        assert snap["pages"][0]["path"] == "reports/bench.html"
        assert snap["pages"][0]["commit"] == sha1

        # Reject path traversal
        for idx, bad_path in enumerate(("../etc/passwd", "/etc/passwd", "reports/../bench.html", ".git/HEAD")):
            with pytest.raises(Refusal) as exc_p:
                rt.act(
                    "alice",
                    _act_bytes(
                        "pages.publish",
                        f"ktrav{idx}",
                        {"slug": "trav", "title": "Bad Path", "format": "html", "path": bad_path, "commit": sha1},
                    ),
                )
            assert exc_p.value.kind == "bad_path"

        # Reject missing file (404)
        with pytest.raises(Refusal) as exc_miss:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k-miss",
                    {"slug": "miss", "title": "Missing", "format": "html", "path": "reports/nope.html", "commit": sha1},
                ),
            )
        assert exc_miss.value.kind == "not_found"
        assert exc_miss.value.status == 404

        # Reject directory tree path (404)
        with pytest.raises(Refusal) as exc_dir:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k-dir",
                    {"slug": "dirpage", "title": "Dir", "format": "html", "path": "reports", "commit": sha1},
                ),
            )
        assert exc_dir.value.kind == "not_found"
        assert exc_dir.value.status == 404

        # Reject oversized file > max_page_bytes (413)
        with pytest.raises(Refusal) as exc_big:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k-big",
                    {"slug": "huge", "title": "Huge", "format": "html", "path": "reports/huge.html", "commit": sha1},
                ),
            )
        assert exc_big.value.kind == "too_large"
        assert exc_big.value.status == 413

        # Reject non-UTF-8 file (bad_schema)
        with pytest.raises(Refusal) as exc_bin:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k-bin",
                    {"slug": "binpage", "title": "Binary", "format": "html", "path": "reports/bin.dat", "commit": sha1},
                ),
            )
        assert exc_bin.value.kind == "bad_schema"

        # Reject unpushed commit
        with pytest.raises(Refusal) as exc_unpushed:
            rt.act(
                "alice",
                _act_bytes(
                    "pages.publish",
                    "k-unpushed",
                    {
                        "slug": "unpushed",
                        "title": "Unpushed",
                        "format": "html",
                        "path": "reports/bench.html",
                        "commit": "deadbeef" * 5,
                    },
                ),
            )
        assert exc_unpushed.value.kind == "not_pushed"

        # Helper read_page_content works directly on git-backed page dict
        assert read_page_content(snap["pages"][0], git_ext.store_path, max_bytes=256) == html_bytes.decode("utf-8")
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 3. SUTVA isolation under embargo=True
# ---------------------------------------------------------------------------


def test_pages_sutva_isolation_under_embargo(tmp_path: Path):
    cfg = _base_config(
        groups=[{"name": "alpha", "branch": "alpha"}, {"name": "beta", "branch": "beta"}],
        seats=[{"name": "a1", "group": "alpha"}, {"name": "b1", "group": "beta"}],
        embargo=True,
    )
    pages_ext = PagesExtension()
    rt = Runtime(tmp_path / "run-embargo", cfg, SECRETS, extensions=[EmbargoExtension(), pages_ext])
    try:
        rt.act(
            "a1",
            _act_bytes(
                "pages.publish",
                "ka1",
                {"slug": "report", "title": "Alpha Report", "format": "markdown", "body": "Alpha secret findings"},
            ),
        )
        rt.act(
            "b1",
            _act_bytes(
                "pages.publish",
                "kb1",
                {"slug": "report", "title": "Beta Report", "format": "html", "body": "<p>Beta secret findings</p>"},
            ),
        )

        # Group alpha seat only sees alpha's page
        sa = pages_ext.snapshot({}, rt.view(viewer_seat="a1"))
        assert sa["group"] == "alpha"
        assert sa["count"] == 1
        assert sa["_markdown"] == "Alpha secret findings"
        assert "Beta" not in json.dumps(sa)

        # Group beta seat only sees beta's page
        sb = pages_ext.snapshot({}, rt.view(viewer_seat="b1"))
        assert sb["group"] == "beta"
        assert sb["count"] == 1
        assert sb["_html"] == "<p>Beta secret findings</p>"
        assert "Alpha" not in json.dumps(sb)

        # Cross-group snapshot read raises PermissionError
        with pytest.raises(PermissionError):
            pages_ext.snapshot({"group": "beta"}, rt.view(viewer_seat="a1"))

        # Operator / viewer unscoped snapshot sees both groups cleanly
        s_all = pages_ext.snapshot({}, rt.view())
        assert s_all["count"] == 2
        assert set(s_all["groups"].keys()) == {"alpha", "beta"}
        assert len(s_all["_pages"]) == 2
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 4. Deterministic SQLite replay + offline fold_run_state + ViewerState.summary
# ---------------------------------------------------------------------------


def test_deterministic_replay_and_offline_viewer_fold(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "index.html").write_text("<h1>Seed Dashboard</h1>", encoding="utf-8")

    run_dir = tmp_path / "run-replay"
    git_ext = GitRepoExtension(seed_path=seed_dir)
    pages_ext = PagesExtension()
    rt = Runtime(run_dir, _base_config(), SECRETS, extensions=[git_ext, pages_ext])
    try:
        seed_sha = git_ext.init_store(run_dir, seed_path=seed_dir, groups=[{"name": "all", "branch": "main"}])
        sha1 = _make_commit_in_bare(
            git_ext.store_path,
            seed_sha,
            {"ui/review.html": b"<h2>Committed Review UI</h2>"},
            author="alice",
        )
        _push_commit_as_seat(rt, git_ext, "alice", sha1)

        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k1",
                {"slug": "notes", "title": "Notes", "format": "markdown", "body": "**Key note**"},
            ),
        )
        rt.act(
            "alice",
            _act_bytes(
                "pages.publish",
                "k2",
                {
                    "slug": "review-ui",
                    "title": "Review UI",
                    "format": "html",
                    "path": "ui/review.html",
                    "commit": sha1,
                    "pin": True,
                    "summary": "Interactive review page",
                },
            ),
        )
        live_snap = pages_ext.snapshot({}, rt.view())
        live_vs = ViewerState(runtime=rt, cache_ttl=0.0)
        live_summary_pages = live_vs.summary(force=True)["sections"]["pages"]
        assert live_summary_pages == live_snap
    finally:
        rt.close()

    # 1. Fresh Runtime replay from SQLite restores identical snapshot (lazily resolves store_path)
    git_replay = GitRepoExtension(seed_path=seed_dir)
    pages_replay = PagesExtension()
    rt2 = Runtime(run_dir, _base_config(), SECRETS, extensions=[git_replay, pages_replay])
    try:
        git_replay.init_store(run_dir, seed_path=seed_dir, groups=[{"name": "all", "branch": "main"}])
        replay_snap = pages_replay.snapshot({}, rt2.view())
        assert replay_snap == live_snap
    finally:
        rt2.close()

    # 2. Offline fold_run_state() produces identical rich pages section (not overwritten by ext_activity)
    folded = fold_run_state(run_dir)
    assert "pages" in folded["sections"]
    offline_pages = folded["sections"]["pages"]
    assert offline_pages == live_snap
    assert offline_pages["_html"] == "<h2>Committed Review UI</h2>"
    assert [p["slug"] for p in offline_pages["_pages"]] == ["review-ui", "notes"]
    assert offline_pages["_pages"][1]["content"] == "**Key note**"

    # 3. Offline ViewerState.summary() exposes `_pages` and `_html`
    offline_vs = ViewerState(run_dir=run_dir, cache_ttl=0.0)
    try:
        summary = offline_vs.summary(force=True)
        assert summary["mode"] == "offline"
        assert summary["sections"]["pages"]["_html"] == "<h2>Committed Review UI</h2>"
        assert len(summary["sections"]["pages"]["_pages"]) == 2
    finally:
        offline_vs.close()


def test_offline_fold_omits_pages_section_when_no_pages_published(tmp_path: Path):
    run_dir = tmp_path / "run-empty-pages"
    rt = Runtime(run_dir, _base_config(), SECRETS, extensions=[PagesExtension()])
    rt.close()

    folded = fold_run_state(run_dir)
    assert "pages" not in folded["sections"]


# ---------------------------------------------------------------------------
# 5. Viewer HTML sandbox & CSP safety contract
# ---------------------------------------------------------------------------


def test_viewer_html_uses_sandboxed_srcdoc_iframe_and_strict_csp():
    html = VIEW_HTML_PATH.read_text(encoding="utf-8")
    assert 'sandbox="allow-scripts"' in html
    assert "allow-same-origin" not in html
    assert 'referrerpolicy="no-referrer"' in html
    assert "default-src 'none'" in html
    assert ".srcdoc =" in html
    assert "snap._pages" in html
    assert "snap._html" in html
    assert "snap._markdown" in html
    assert 'k.startsWith("_")' in html
    assert "extPageSlug" in html

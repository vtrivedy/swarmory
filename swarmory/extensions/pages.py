"""Pages extension: agent-owned HTML/Markdown review pages with inline or git-backed content and SUTVA isolation."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.view import scope_group
from swarmory.paths import check_path

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def _git_env() -> dict[str, str]:
    return {**os.environ, **GIT_ENV}


def _read_git_blob_checked(
    store_path: Path,
    commit: str,
    path: str,
    max_bytes: int,
) -> tuple[str | None, Refusal | None]:
    spec = f"{commit}:{path}"
    env = _git_env()
    p_type = subprocess.run(
        ["git", "--git-dir", str(store_path), "cat-file", "-t", spec],
        capture_output=True,
        text=True,
        env=env,
    )
    if p_type.returncode != 0 or p_type.stdout.strip() != "blob":
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)

    p_size = subprocess.run(
        ["git", "--git-dir", str(store_path), "cat-file", "-s", spec],
        capture_output=True,
        text=True,
        env=env,
    )
    if p_size.returncode != 0 or not p_size.stdout.strip().isdigit():
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)
    size = int(p_size.stdout.strip())
    if size > max_bytes:
        return None, Refusal("too_large", f"page {path!r} ({size} bytes) exceeds max_page_bytes ({max_bytes})", 413)

    p_show = subprocess.run(
        ["git", "--git-dir", str(store_path), "show", spec],
        capture_output=True,
        text=False,
        env=env,
    )
    if p_show.returncode != 0:
        return None, Refusal("not_found", f"path {path!r} not found at {commit[:12]}", 404)
    raw = p_show.stdout
    if len(raw) > max_bytes:
        return None, Refusal("too_large", f"page {path!r} ({len(raw)} bytes) exceeds max_page_bytes ({max_bytes})", 413)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, Refusal("bad_schema", f"page {path!r} must be valid UTF-8")


def read_page_content(
    page: dict[str, Any],
    store_path: Path | None,
    max_bytes: int = 262144,
) -> str:
    """Return inline page body or read `<commit>:<path>` from `store_path`."""
    if page.get("body"):
        return str(page["body"])
    path, commit = page.get("path"), page.get("commit")
    if path and commit and store_path is not None:
        sp = Path(store_path)
        if sp.is_dir():
            text, err = _read_git_blob_checked(sp, str(commit), str(path), int(max_bytes))
            if err is None and text is not None:
                return text
    return ""


class _GroupPages:
    def __init__(self) -> None:
        self.pages: dict[str, dict[str, Any]] = {}
        self.pinned: str | None = None


class PagesExtension(BaseExtension):
    """Agent-owned review pages (HTML/Markdown) backed by inline body or committed git blobs."""

    name = "pages"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(
        self,
        max_pages: int = 32,
        max_page_bytes: int = 262144,
        store_path: str | Path | None = None,
    ) -> None:
        self.max_pages = max(1, int(max_pages))
        self.max_page_bytes = max(1, int(max_page_bytes))
        self._store_path: Path | None = Path(store_path) if store_path else None
        self._groups: dict[str, _GroupPages] = {}
        self.actions = {
            "pages.publish": {
                "slug": ("str", 64),
                "title": ("str", 120),
                "format": ("enum", ("html", "markdown")),
                "body": ("opt", ("str", 4096)),
                "path": ("opt", ("str", 256)),
                "commit": ("opt", ("str", 40)),
                "summary": ("opt", ("str", 300)),
                "pin": ("opt", ("bool",)),
            }
        }

    def _grp(self, group: str | None) -> _GroupPages:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupPages()
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupPages:
        return self._grp(group)

    def _resolve_commit(
        self,
        seat: str,
        raw_commit: str | None,
        group: str | None,
        git_ext: Any,
    ) -> tuple[str | None, str | None]:
        c = (raw_commit or "").strip()
        if c:
            sha, err = git_ext.resolve_seat_commit(seat, c, group=group)
            if sha is not None:
                return sha, None
            tip = git_ext.branch_tip(git_ext.group_branch(group))
            seed = git_ext.seed_sha()
            cl = c.lower()
            for cand in (tip, seed):
                if cand and (cand == cl or (len(cl) >= 7 and cand.startswith(cl))):
                    return cand, None
            return None, err or "not_pushed"
        sha, _ = git_ext.resolve_seat_commit(seat, None, group=group)
        if sha is not None:
            return sha, None
        fallback = git_ext.branch_tip(git_ext.group_branch(group)) or git_ext.seed_sha()
        if fallback is not None:
            return fallback, None
        return None, "not_pushed"

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        if act.kind != "a.pages.publish":
            return None
        body = act.body
        slug = body["slug"]
        if not SLUG_RE.match(slug):
            return Refusal("bad_schema", f"invalid page slug {slug!r}; use lowercase [a-z0-9][a-z0-9_-]*")

        has_body = bool(body.get("body"))
        has_path = bool(body.get("path"))
        if has_body == has_path:
            return Refusal("bad_schema", "provide exactly one of body or path")

        st = self._grp(act.group)
        if slug not in st.pages and len(st.pages) >= self.max_pages:
            return Refusal("too_many_pages", f"group reached max pages ({self.max_pages})", 429)

        if has_path:
            if not view.has_ext("git_repo"):
                return Refusal("no_git_repo", "path requires git_repo extension")
            try:
                check_path(body["path"])
            except Refusal as ref:
                return ref
            git_ext = view.ext("git_repo")
            if getattr(git_ext, "_store_path", None) is None or not git_ext.store_path.is_dir():
                return Refusal("no_git_repo", "git_repo store is not initialized")
            sha, err = self._resolve_commit(act.by, body.get("commit"), act.group, git_ext)
            if sha is None:
                raw_c = str(body.get("commit") or "")
                if err == "bad_schema":
                    return Refusal("bad_schema", "commit must be a 7-40 char hex SHA or HEAD")
                if err == "ambiguous":
                    return Refusal("bad_schema", f"short commit {raw_c!r} is ambiguous; pass full 40-char SHA")
                return Refusal("not_pushed", f"commit {raw_c[:12] or 'HEAD'} was not pushed by seat {act.by!r}")
            _, blob_err = _read_git_blob_checked(git_ext.store_path, sha, body["path"], self.max_page_bytes)
            if blob_err is not None:
                return blob_err
        return None

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind != "a.pages.publish":
            return []
        body = ev.body
        commit: str | None = None
        if view.has_ext("git_repo"):
            git_ext = view.ext("git_repo")
            if getattr(git_ext, "_store_path", None) is not None:
                self._store_path = git_ext.store_path
            if body.get("path"):
                commit, _ = self._resolve_commit(ev.by, body.get("commit"), ev.group, git_ext)
        elif body.get("path"):
            commit = body.get("commit")
        return [
            EmittedEvent(
                kind="pages.published",
                key=f"page:{ev.seq}",
                group=ev.group,
                on=ev.seq,
                body={
                    "slug": body["slug"],
                    "title": body["title"],
                    "format": body["format"],
                    "body": body.get("body"),
                    "path": body.get("path"),
                    "commit": commit,
                    "summary": body.get("summary"),
                    "pin": body.get("pin"),
                    "by": ev.by,
                },
            )
        ]

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind in ("a.pages.publish", "pages.published"):
            return RouteDirective(wake_topics=(), suppress_wake=True)
        return None

    def on_event(self, ev: Event) -> None:
        if ev.kind != "pages.published":
            return
        b = ev.body
        slug = b.get("slug")
        if not slug:
            return
        st = self._grp(ev.group)
        prev = st.pages.get(slug)
        version = int(prev["version"]) + 1 if prev is not None else 1
        st.pages[slug] = {
            "slug": slug,
            "title": b.get("title") or slug,
            "format": b.get("format") or "markdown",
            "body": b.get("body"),
            "path": b.get("path"),
            "commit": b.get("commit"),
            "summary": b.get("summary"),
            "version": version,
            "seq": ev.seq,
            "ts": ev.ts,
            "by": b.get("by") or ev.by,
        }
        if b.get("pin") is True or st.pinned is None:
            st.pinned = slug

    def _ordered_pages(self, st: _GroupPages) -> list[dict[str, Any]]:
        return sorted(
            st.pages.values(),
            key=lambda p: (0 if p["slug"] == st.pinned else 1, -int(p["seq"]), p["slug"]),
        )

    def _snapshot_group(self, grp: str, store_path: Path | None, compact: bool) -> dict[str, Any]:
        st = self._grp(grp)
        ordered = self._ordered_pages(st)
        active_slug = st.pinned if st.pinned in st.pages else (ordered[0]["slug"] if ordered else None)
        meta_pages = [
            {
                "slug": p["slug"],
                "title": p["title"],
                "format": p["format"],
                "version": p["version"],
                "by": p["by"],
                "seq": p["seq"],
                "summary": p.get("summary"),
                "path": p.get("path"),
                "commit": p.get("commit"),
            }
            for p in ordered
        ]
        if compact:
            return {
                "group": grp,
                "count": len(meta_pages),
                "pinned": active_slug,
                "pages": meta_pages,
            }
        full_pages: list[dict[str, Any]] = []
        active_entry: dict[str, Any] | None = None
        for p in ordered:
            content = read_page_content(p, store_path, self.max_page_bytes)
            entry = {
                "slug": p["slug"],
                "title": p["title"],
                "format": p["format"],
                "version": p["version"],
                "by": p["by"],
                "seq": p["seq"],
                "summary": p.get("summary"),
                "content": content,
            }
            full_pages.append(entry)
            if p["slug"] == active_slug:
                active_entry = entry
        out: dict[str, Any] = {
            "group": grp,
            "count": len(meta_pages),
            "pinned": active_slug,
            "pages": meta_pages,
            "_pages": full_pages,
        }
        if active_entry is not None:
            if active_entry["format"] == "html":
                out["_html"] = active_entry["content"]
            else:
                out["_markdown"] = active_entry["content"]
        return out

    def build_snapshot(
        self,
        *,
        group: str | None = None,
        known_groups: set[str] | None = None,
        compact: bool = False,
        store_path: Path | None = None,
    ) -> dict[str, Any]:
        eff_store = store_path if store_path is not None else self._store_path
        target_group = group
        populated = sorted(g for g, st in self._groups.items() if g != "_global" and st.pages)
        all_groups = sorted(g for g in (set(self._groups) | set(known_groups or ())) if g != "_global")
        if target_group is None:
            if len(populated) == 1:
                target_group = populated[0]
            elif not populated:
                if "_global" in self._groups and self._groups["_global"].pages:
                    target_group = "_global"
                elif len(all_groups) == 1:
                    target_group = all_groups[0]
        if target_group is not None:
            return self._snapshot_group(target_group, eff_store, compact)
        if not populated:
            base: dict[str, Any] = {"count": 0, "pinned": None, "pages": []}
            if not compact:
                base["_pages"] = []
            return base

        by_group = {g: self._snapshot_group(g, eff_store, compact) for g in populated}
        combined_meta: list[dict[str, Any]] = []
        combined_full: list[dict[str, Any]] = []
        pinned_candidates: list[tuple[int, str, dict[str, Any]]] = []
        for g in populated:
            gs = by_group[g]
            for pm in gs["pages"]:
                combined_meta.append({"group": g, **pm})
            if not compact:
                for pf in gs.get("_pages") or ():
                    scoped_slug = f"{g}/{pf['slug']}"
                    entry = {**pf, "slug": scoped_slug, "group": g}
                    combined_full.append(entry)
                    if pf["slug"] == gs.get("pinned"):
                        pinned_candidates.append((int(pf["seq"]), scoped_slug, entry))
        combined_meta.sort(key=lambda p: (-int(p["seq"]), p["group"], p["slug"]))
        if compact:
            top_pinned = combined_meta[0]["slug"] if combined_meta else None
            return {
                "count": len(combined_meta),
                "pinned": top_pinned,
                "pages": combined_meta,
                "groups": by_group,
            }
        pinned_candidates.sort(key=lambda item: (-item[0], item[1]))
        active_entry = pinned_candidates[0][2] if pinned_candidates else (combined_full[0] if combined_full else None)
        active_slug = active_entry["slug"] if active_entry is not None else None
        combined_full.sort(key=lambda p: (0 if p["slug"] == active_slug else 1, -int(p["seq"]), p["slug"]))
        out: dict[str, Any] = {
            "count": len(combined_meta),
            "pinned": active_slug,
            "pages": combined_meta,
            "_pages": combined_full,
            "groups": by_group,
        }
        if active_entry is not None:
            if active_entry["format"] == "html":
                out["_html"] = active_entry["content"]
            else:
                out["_markdown"] = active_entry["content"]
        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        store_path = self._store_path
        if store_path is None and view.has_ext("git_repo"):
            git_ext = view.ext("git_repo")
            if getattr(git_ext, "_store_path", None) is not None:
                store_path = git_ext.store_path
                self._store_path = store_path
        return self.build_snapshot(
            group=target_group,
            known_groups=set(view.groups),
            compact=compact,
            store_path=store_path,
        )

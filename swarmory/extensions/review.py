"""Review extension: O(1)-folded peer commit/branch review gating `a.git.land` via standard `validate()`."""
from __future__ import annotations

import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RunView
from swarmory.extensions.view import GroupScopedExtension

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
VERDICTS = ("approve", "request_changes", "comment")


class _GroupReviews:
    def __init__(self) -> None:
        self.commit_authors: dict[str, str] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.reviews: dict[str, dict[str, dict[str, Any]]] = {}
        self.approvers: dict[str, set[str]] = {}
        self.change_requesters: dict[str, set[str]] = {}


class ReviewExtension(GroupScopedExtension[_GroupReviews]):
    """Peer commit/branch review that gates `a.git.land` via `validate()` when `require_review=True`."""

    name = "review"
    needs: tuple[str, ...] = ()

    def __init__(self, require_review: bool = False, min_approvals: int = 1, max_bytes: int = 2048) -> None:
        super().__init__(_GroupReviews)
        self.require_review = bool(require_review)
        self.min_approvals = max(1, int(min_approvals))
        self.max_bytes = int(max_bytes)
        self.actions = {
            "review.ask": {"commit": ("str", 40), "branch": ("opt", ("str", 64)), "note": ("opt", ("str", self.max_bytes))},
            "review.approve": {"commit": ("str", 40), "verdict": ("enum", VERDICTS), "text": ("str", self.max_bytes)},
        }

    def commit_author(self, commit: str, group: str | None) -> str | None:
        return self._grp(group).commit_authors.get(commit)

    def on_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._grp(ev.group), ev.body
        if kind == "git.push":
            sha, seat = body.get("sha"), body.get("seat") or ev.by
            if sha and seat:
                st.commit_authors.setdefault(sha, seat)
        elif kind == "a.review.ask":
            commit = body["commit"]
            st.commit_authors.setdefault(commit, ev.by)
            st.requests[commit] = {
                "commit": commit, "branch": body.get("branch") or "main",
                "by": ev.by, "note": body.get("note") or "", "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
            }
        elif kind == "a.review.approve":
            commit, verdict = body["commit"], body["verdict"]
            st.reviews.setdefault(commit, {})[ev.by] = {
                "by": ev.by, "verdict": verdict, "text": body["text"], "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
            }
            approvers = st.approvers.setdefault(commit, set())
            requesters = st.change_requesters.setdefault(commit, set())
            if verdict == "approve":
                approvers.add(ev.by)
                requesters.discard(ev.by)
            elif verdict == "request_changes":
                requesters.add(ev.by)
                approvers.discard(ev.by)

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        kind, st = act.kind, self._grp(act.group)
        if kind in ("a.review.ask", "a.review.approve"):
            commit = act.body["commit"]
            if not SHA_RE.match(commit):
                return Refusal("bad_schema", "commit must be a 40-char lowercase hex SHA")
            if kind == "a.review.approve":
                author = st.commit_authors.get(commit)
                if author is None and (git_ext := view.ext("git_repo")) is not None:
                    author = git_ext.author_of_commit(commit, act.group)
                if author == act.by:
                    return Refusal("self_review", "cannot review your own commit", 403)
            return None

        if kind == "a.git.land" and self.require_review:
            raw_commit = act.body.get("commit")
            commit = raw_commit or ""
            if (git_ext := view.ext("git_repo")) is not None:
                resolved, _err = git_ext.resolve_seat_commit(act.by, raw_commit, group=act.group)
                if resolved is None:
                    return None
                commit = resolved
            if not commit:
                return Refusal("bad_schema", "commit is required for review gate")
            if requesters := st.change_requesters.get(commit):
                return Refusal("changes_requested", f"commit {commit[:12]} has changes requested by {', '.join(sorted(requesters))}", 403)
            peer_approvers = {s for s in st.approvers.get(commit, ()) if s != act.by}
            if len(peer_approvers) < self.min_approvals:
                return Refusal("review_required", f"commit {commit[:12]} needs {self.min_approvals} peer approval(s) before landing (has {len(peer_approvers)})", 403)
        return None

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group, groups = self._snapshot_groups(params, view)
        compact = bool(params.get("compact"))
        if target_group is not None:
            return self._snapshot_group(target_group, compact)
        return {"require_review": self.require_review, "min_approvals": self.min_approvals, "groups": {g: self._snapshot_group(g, compact) for g in groups}}

    def _snapshot_group(self, grp: str, compact: bool) -> dict[str, Any]:
        st = self._grp(grp)
        items: list[dict[str, Any]] = []
        for sha in sorted(set(st.requests) | set(st.reviews)):
            approvers = sorted(st.approvers.get(sha, ()))
            requesters = sorted(st.change_requesters.get(sha, ()))
            entry: dict[str, Any] = {
                "commit": sha, "author": st.commit_authors.get(sha),
                "approvals": len(approvers), "approved": len(approvers) >= self.min_approvals and not requesters,
                "changes_requested_by": requesters,
            }
            if not compact:
                entry.update(request=st.requests.get(sha), approvers=approvers, reviews=list(st.reviews.get(sha, {}).values()))
            items.append(entry)
        return {"group": grp, "require_review": self.require_review, "min_approvals": self.min_approvals, "items": items[:20] if compact else items}

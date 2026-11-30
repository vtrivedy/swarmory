"""Review extension: O(1)-folded peer commit/branch review gating `a.git.land` via standard `validate()`."""
from __future__ import annotations

import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RunView
from swarmory.extensions.view import scope_group

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
VERDICTS = ("approve", "request_changes", "comment")


class _GroupReviews:
    def __init__(self) -> None:
        self.commit_authors: dict[str, str] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.reviews: dict[str, dict[str, dict[str, Any]]] = {}
        self.approvers: dict[str, set[str]] = {}
        self.change_requesters: dict[str, set[str]] = {}


class ReviewExtension(BaseExtension):
    """Peer commit/branch review that gates `a.git.land` via `validate()` when `require_review=True`."""

    name = "review"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(
        self,
        require_review: bool = False,
        min_approvals: int = 1,
        max_bytes: int = 2048,
    ) -> None:
        self.require_review = bool(require_review)
        self.min_approvals = max(1, int(min_approvals))
        self.max_bytes = int(max_bytes)
        self._groups: dict[str, _GroupReviews] = {}
        self.actions = {
            "review.ask": {
                "commit": ("str", 40),
                "branch": ("opt", ("str", 64)),
                "note": ("opt", ("str", self.max_bytes)),
            },
            "review.approve": {
                "commit": ("str", 40),
                "verdict": ("enum", VERDICTS),
                "text": ("str", self.max_bytes),
            },
        }

    def _grp(self, group: str | None) -> _GroupReviews:
        key = group or "_global"
        st = self._groups.get(key)
        if st is None:
            st = _GroupReviews()
            self._groups[key] = st
        return st

    def state_for(self, group: str | None) -> _GroupReviews:
        return self._grp(group)

    def commit_author(self, commit: str, group: str | None) -> str | None:
        return self._grp(group).commit_authors.get(commit)

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        st = self._grp(ev.group)
        body = ev.body

        if kind == "git.push":
            sha = body.get("sha")
            seat = body.get("seat") or ev.by
            if sha and seat:
                st.commit_authors.setdefault(sha, seat)
            return

        if kind == "a.review.ask":
            commit = body["commit"]
            st.commit_authors.setdefault(commit, ev.by)
            st.requests[commit] = {
                "commit": commit,
                "branch": body.get("branch") or "main",
                "by": ev.by,
                "note": body.get("note") or "",
                "seq": ev.seq,
                "ts": ev.ts,
                "tick": ev.tick,
            }
            return

        if kind == "a.review.approve":
            commit = body["commit"]
            verdict = body["verdict"]
            by_commit = st.reviews.setdefault(commit, {})
            by_commit[ev.by] = {
                "by": ev.by,
                "verdict": verdict,
                "text": body["text"],
                "seq": ev.seq,
                "ts": ev.ts,
                "tick": ev.tick,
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
        kind = act.kind
        st = self._grp(act.group)

        if kind == "a.review.ask":
            commit = act.body["commit"]
            if not SHA_RE.match(commit):
                return Refusal("bad_schema", "commit must be a 40-char lowercase hex SHA")
            return None

        if kind == "a.review.approve":
            commit = act.body["commit"]
            if not SHA_RE.match(commit):
                return Refusal("bad_schema", "commit must be a 40-char lowercase hex SHA")
            author = st.commit_authors.get(commit)
            if author is None and view.has_ext("git_repo"):
                git_ext = view.ext("git_repo")
                if git_ext is not None and hasattr(git_ext, "author_of_commit"):
                    author = git_ext.author_of_commit(commit, act.group)
            if author is not None and author == act.by:
                return Refusal("self_review", "cannot review your own commit", 403)
            return None

        if kind == "a.git.land" and self.require_review:
            raw_commit = act.body.get("commit")
            commit = raw_commit or ""
            if view.has_ext("git_repo"):
                git_ext = view.ext("git_repo")
                if git_ext is not None and hasattr(git_ext, "resolve_seat_commit"):
                    resolved, _err = git_ext.resolve_seat_commit(act.by, raw_commit, group=act.group)
                    if resolved is None:
                        return None
                    commit = resolved
            if not commit:
                return Refusal("bad_schema", "commit is required for review gate")
            requesters = st.change_requesters.get(commit, set())
            if requesters:
                return Refusal(
                    "changes_requested",
                    f"commit {commit[:12]} has changes requested by {', '.join(sorted(requesters))}",
                    403,
                )
            peer_approvers = {s for s in st.approvers.get(commit, set()) if s != act.by}
            if len(peer_approvers) < self.min_approvals:
                return Refusal(
                    "review_required",
                    f"commit {commit[:12]} needs {self.min_approvals} peer approval(s) before landing (has {len(peer_approvers)})",
                    403,
                )
        return None

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))

        if target_group is None:
            groups = sorted(set(self._groups) | set(view.groups))
            if len(groups) == 1:
                target_group = groups[0]

        if target_group is not None:
            return self._snapshot_group(target_group, compact)

        return {
            "require_review": self.require_review,
            "min_approvals": self.min_approvals,
            "groups": {
                grp: self._snapshot_group(grp, compact)
                for grp in sorted(set(self._groups) | set(view.groups))
            },
        }

    def _snapshot_group(self, grp: str, compact: bool) -> dict[str, Any]:
        st = self._grp(grp)
        commits = sorted(set(st.requests) | set(st.reviews))
        items: list[dict[str, Any]] = []
        for sha in commits:
            approvers = sorted(st.approvers.get(sha, set()))
            requesters = sorted(st.change_requesters.get(sha, set()))
            approved = len(approvers) >= self.min_approvals and not requesters
            req = st.requests.get(sha)
            entry: dict[str, Any] = {
                "commit": sha,
                "author": st.commit_authors.get(sha),
                "approvals": len(approvers),
                "approved": approved,
                "changes_requested_by": requesters,
            }
            if not compact:
                entry["request"] = req
                entry["approvers"] = approvers
                entry["reviews"] = list(st.reviews.get(sha, {}).values())
            items.append(entry)
        return {
            "group": grp,
            "require_review": self.require_review,
            "min_approvals": self.min_approvals,
            "items": items[:20] if compact else items,
        }

"""Review extension: O(1)-folded peer commit review gating `a.git.land` via standard `check_action()`."""
from __future__ import annotations

import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RouteDirective, RunView
from swarmory.extensions.view import TeamScopedExtension, agents_in_team, unwrap_runtime

SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
VERDICTS = ("approve", "request_changes", "comment")
_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)


class _TeamReviews:
    def __init__(self) -> None:
        self.requests: dict[str, dict[str, Any]] = {}
        self.reviews: dict[str, dict[str, dict[str, Any]]] = {}
        self.approvers: dict[str, set[str]] = {}
        self.change_requesters: dict[str, set[str]] = {}


class ReviewExtension(TeamScopedExtension[_TeamReviews]):
    """Peer commit/branch review that gates `a.git.land` via `check_action()` when `require_review=True`."""

    name = "review"
    needs: tuple[str, ...] = ()

    def __init__(self, require_review: bool = False, min_approvals: int = 1, max_bytes: int = 2048) -> None:
        super().__init__(_TeamReviews)
        self.require_review = bool(require_review)
        self.min_approvals = max(1, int(min_approvals))
        self.max_bytes = int(max_bytes)
        self.actions = {
            "review.ask": {"commit": ("str", 40), "branch": ("opt", ("str", 64)), "note": ("opt", ("str", self.max_bytes))},
            "review.submit": {"commit": ("str", 40), "verdict": ("enum", VERDICTS), "text": ("str", self.max_bytes)},
        }

    def apply_event(self, ev: Event) -> None:
        kind, st, body = ev.kind, self._team(ev.team), ev.body
        if kind == "a.review.ask":
            commit = body["commit"]
            st.requests[commit] = {
                "commit": commit, "branch": ev.result.get("branch") or body.get("branch") or "main",
                "by": ev.by, "note": body.get("note") or "", "seq": ev.seq, "ts": ev.ts, "tick": ev.tick,
            }
        elif kind == "a.review.submit":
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

    async def on_start(self, rt: Any) -> None:
        ws = getattr(unwrap_runtime(rt), "workspace", None)
        if ws is None or getattr(ws, "mode", None) != "git":
            raise RuntimeError("review extension requires [workspace] mode = 'git'")

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        kind, st = act.kind, self._team(act.team)
        ws = view.workspace if getattr(view.workspace, "mode", None) == "git" else None
        if kind in ("a.review.ask", "a.review.submit"):
            commit = act.body["commit"]
            if not SHA_RE.match(commit):
                return Refusal("bad_schema", "commit must be a 40-char lowercase hex SHA")
            author = ws.author_of_commit(commit, act.team) if ws is not None else None
            if author is None:
                return Refusal("not_pushed", "review requires an observed team push", 409)
            if kind == "a.review.submit" and author == act.by:
                return Refusal("self_review", "cannot review your own commit", 403)
            if ws is not None:
                branch = ws.team_branch(act.team)
                if act.body.get("branch") and act.body["branch"] != branch:
                    return Refusal("cross_team_blocked", "review must target the team branch", 403)
                act.result.update(commit=commit, branch=branch)
            return None

        if kind == "a.git.land" and self.require_review:
            commit = act.result.get("commit")
            if not commit:
                return Refusal("bad_schema", "commit is required for review gate")
            if requesters := st.change_requesters.get(commit):
                return Refusal("changes_requested", f"commit {commit[:12]} has changes requested by {', '.join(sorted(requesters))}", 403)
            author = ws.author_of_commit(commit, act.team) if ws is not None else None
            peer_approvers = st.approvers.get(commit, set()) - {act.by, author}
            if len(peer_approvers) < self.min_approvals:
                return Refusal("review_required", f"commit {commit[:12]} needs {self.min_approvals} peer approval(s) before landing (has {len(peer_approvers)})", 403)
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind == "a.review.ask":
            author = view.workspace.author_of_commit(ev.body["commit"], ev.team)
            peers = tuple(a for a in agents_in_team(view, ev.team)
                          if a != author and a != ev.by and view.can_act(a, "review.submit"))
            return RouteDirective(wake_topics=(), wake_agents=peers) if peers else _SILENT
        if ev.kind == "a.review.submit":
            author = view.workspace.author_of_commit(ev.body["commit"], ev.team)
            team_agents = set(agents_in_team(view, ev.team))
            if author and author != ev.by and author in team_agents:
                return RouteDirective(wake_topics=(), wake_agents=(author,))
            return _SILENT
        return None

    def wake_pending(self, ev: Event, view: RunView) -> bool:
        if ev.kind != "a.review.ask":
            return True
        reviews = self._team(ev.team).reviews.get(ev.body["commit"], {})
        return reviews.get(view.viewer_agent, {}).get("seq", 0) < ev.seq

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        allowed = set(agent["actions"]) if agent.get("actions") is not None else None
        has = lambda v: allowed is None or v in allowed
        lines = [
            "## Peer Review",
            "",
            "- Inspect review requests and verdicts: `swarmory read review`.",
            "- Fetch teammate commits before reviewing: `git fetch origin` (`origin/agents/<name>/head`).",
        ]
        if has("review.ask"):
            lines.append('- Request review: `swarmory act review.ask --commit <40-char-sha> [--branch main] [--note "What to check"]`')
        if has("review.submit"):
            lines.append('- Submit verdict: `swarmory act review.submit --commit <40-char-sha> --verdict approve|request_changes|comment --text "Review notes"`')
        return "\n".join(lines)

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        items = state.get("items") or []
        if not items:
            return None
        approved = sum(1 for i in items if i.get("approved"))
        return f"review: {len(items)} commit(s), {approved} approved"

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        if target_team is not None:
            return self._snapshot_team(target_team, compact, view.workspace)
        return {"require_review": self.require_review, "min_approvals": self.min_approvals, "teams": {t: self._snapshot_team(t, compact, view.workspace) for t in teams}}

    def _snapshot_team(self, team: str, compact: bool, workspace: Any) -> dict[str, Any]:
        st = self._team(team)
        items: list[dict[str, Any]] = []
        for sha in sorted(set(st.requests) | set(st.reviews)):
            approvers = sorted(st.approvers.get(sha, ()))
            requesters = sorted(st.change_requesters.get(sha, ()))
            entry: dict[str, Any] = {
                "commit": sha, "author": workspace.author_of_commit(sha, team),
                "approvals": len(approvers), "approved": len(approvers) >= self.min_approvals and not requesters,
                "changes_requested_by": requesters,
            }
            if not compact:
                entry.update(request=st.requests.get(sha), approvers=approvers, reviews=list(st.reviews.get(sha, {}).values()))
            items.append(entry)
        return {"team": team, "require_review": self.require_review, "min_approvals": self.min_approvals, "items": items[:20] if compact else items}

"""Wake extension: O(1) targeted wakes (thread replies, @mentions, channel topics, unblocked issues) + cadence pacing."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, Event, RouteDirective, RunView
from swarmory.extensions.view import group_seats, scope_group

_QUIET_KINDS = frozenset({
    "git.push", "a.git.land", "a.judge.submit", "a.jobs.run", "a.jobs.cancel", "jobs.started",
    "a.pages.publish", "pages.published",
    "a.issues.claim", "a.issues.claim_next", "a.issues.close", "a.issues.release", "a.issues.reopen",
})
_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)


class WakeExtension(BaseExtension):
    """Targeted wake routing for thread replies, @mentions, channel topics, unblocked issues, and cadence pacing."""

    name = "wake"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(
        self,
        settle: int = 0,
        min_gap: int = 0,
        max_wakes: int = 0,
        wake_topics: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.settle = max(0, int(settle))
        self.min_gap = max(0, int(min_gap))
        self.max_wakes = max(0, int(max_wakes))
        self.wake_topics = frozenset(wake_topics)
        self._last_turn_tick: dict[str, int] = {}
        self._last_event_tick_by_group: dict[str, int] = {}

    def on_event(self, ev: Event) -> None:
        if ev.kind == "sys.turn.end":
            if seat := (ev.body.get("seat") or ev.by):
                self._last_turn_tick[seat] = ev.tick
        elif ev.kind.startswith("a.") and ev.by:
            self._last_turn_tick[ev.by] = ev.tick
        if ev.group is not None and not ev.kind.startswith("sys."):
            self._last_event_tick_by_group[ev.group] = ev.tick

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        kind, grp = ev.kind, ev.group
        if kind in _QUIET_KINDS:
            return _SILENT
        if kind in ("issues.unblocked", "issues.lease_expired"):
            return RouteDirective(wake_topics=(f"group:{grp}",) if grp else ("all",))

        seats_in_grp = group_seats(view, grp)

        if kind == "a.issues.comment":
            if (iss_ext := view.ext("issues")) is not None and (iss := iss_ext.state_for(grp).issues.get(ev.body.get("id", ""))):
                targets = tuple(sorted({s for s in (iss.get("author"), iss.get("assignee")) if s and s != ev.by and s in seats_in_grp}))
                if targets:
                    return RouteDirective(wake_topics=(), wake_seats=targets)
            return _SILENT

        if kind == "a.review.ask":
            peers = tuple(s for s in seats_in_grp if s != ev.by)
            return RouteDirective(wake_topics=(), wake_seats=peers) if peers else _SILENT

        if kind == "a.review.approve":
            if (rev_ext := view.ext("review")) is not None:
                author = rev_ext.commit_author(ev.body.get("commit", ""), grp)
                if author and author != ev.by and author in seats_in_grp:
                    return RouteDirective(wake_topics=(), wake_seats=(author,))
            return _SILENT

        if kind in ("git.landed", "git.conflict", "judge.score"):
            author = ev.body.get("by")
            return RouteDirective(wake_topics=(), wake_seats=(author,)) if (author and author in seats_in_grp) else _SILENT

        if kind == "a.channels.send" and self.wake_topics:
            cname = ev.body.get("channel") or "general"
            if cname in self.wake_topics and (ch_ext := view.ext("channels")) is not None:
                members = ch_ext._members_of(ch_ext.state_for(grp), cname, seats_in_grp)
                if targets := tuple(sorted(s for s in members if s != ev.by)):
                    return RouteDirective(wake_topics=(), wake_seats=targets, suppress_wake=False)
        return None

    def wake(self, seat: str, pending_count: int, view: RunView) -> int | None:
        if self.max_wakes and view.turn(seat) >= self.max_wakes:
            return None
        base = view.tick
        if self.min_gap > 0 and (last_tick := self._last_turn_tick.get(seat)) is not None:
            base = max(base, last_tick + self.min_gap)
        if self.settle > 0 and pending_count > 0:
            base = max(base, self._last_event_tick_by_group.get(view.group(seat), view.tick) + self.settle)
        return base

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        return {
            "group": scope_group(view, params.get("group")),
            "settle": self.settle,
            "min_gap": self.min_gap,
            "max_wakes": self.max_wakes,
            "wake_topics": sorted(self.wake_topics),
        }

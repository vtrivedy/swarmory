"""Wake extension: O(1) targeted wakes (thread replies, @mentions, channel topics, unblocked issues) + cadence pacing."""
from __future__ import annotations

from typing import Any

from swarmory.core.extensions import BaseExtension, Event, RouteDirective, RunView
from swarmory.extensions.view import group_seats, scope_group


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
            seat = ev.body.get("seat") or ev.by
            if seat:
                self._last_turn_tick[seat] = ev.tick
        elif ev.kind.startswith("a.") and ev.by:
            self._last_turn_tick[ev.by] = ev.tick
        if ev.group is not None and not ev.kind.startswith("sys."):
            self._last_event_tick_by_group[ev.group] = ev.tick

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        kind = ev.kind
        grp = ev.group
        seats_in_grp = group_seats(view, grp)

        if kind in ("issues.unblocked", "issues.lease_expired"):
            if grp:
                return RouteDirective(wake_topics=(f"group:{grp}",))
            return RouteDirective(wake_topics=("all",))

        if kind in ("git.push", "a.git.land", "a.judge.submit", "a.jobs.run", "a.jobs.cancel", "jobs.started",
                    "a.pages.publish", "pages.published",
                    "a.issues.claim", "a.issues.claim_next", "a.issues.close", "a.issues.release", "a.issues.reopen"):
            return RouteDirective(wake_topics=(), suppress_wake=True)

        if kind == "a.issues.comment":
            if view.has_ext("issues"):
                iss_ext = view.ext("issues")
                if iss_ext is not None and hasattr(iss_ext, "state_for"):
                    st = iss_ext.state_for(grp)
                    iss = st.issues.get(ev.body.get("id", ""))
                    if iss is not None:
                        targets = [
                            s for s in (iss.get("author"), iss.get("assignee"))
                            if s and s != ev.by and s in seats_in_grp
                        ]
                        if targets:
                            return RouteDirective(wake_topics=(), wake_seats=tuple(sorted(set(targets))))
            return RouteDirective(wake_topics=(), suppress_wake=True)

        if kind == "a.review.ask":
            peers = tuple(s for s in seats_in_grp if s != ev.by)
            if peers:
                return RouteDirective(wake_topics=(), wake_seats=peers)
            return RouteDirective(wake_topics=(), suppress_wake=True)

        if kind == "a.review.approve":
            if view.has_ext("review"):
                rev_ext = view.ext("review")
                if rev_ext is not None and hasattr(rev_ext, "commit_author"):
                    author = rev_ext.commit_author(ev.body.get("commit", ""), grp)
                    if author and author != ev.by and author in seats_in_grp:
                        return RouteDirective(wake_topics=(), wake_seats=(author,))
            return RouteDirective(wake_topics=(), suppress_wake=True)

        if kind in ("git.landed", "git.conflict", "judge.score"):
            author = ev.body.get("by")
            if author and author in seats_in_grp:
                return RouteDirective(wake_topics=(), wake_seats=(author,))
            return RouteDirective(wake_topics=(), suppress_wake=True)

        # Configured channel topics that always wake members
        if kind == "a.channels.send" and self.wake_topics:
            cname = ev.body.get("channel") or "general"
            if cname in self.wake_topics:
                if view.has_ext("channels"):
                    ch_ext = view.ext("channels")
                    if ch_ext is not None and hasattr(ch_ext, "state_for"):
                        st = ch_ext.state_for(grp)
                        members = ch_ext._members_of(st, cname, seats_in_grp)
                        targets = tuple(sorted(s for s in members if s != ev.by))
                        if targets:
                            return RouteDirective(wake_topics=(), wake_seats=targets, suppress_wake=False)
        return None

    def wake(self, seat: str, pending_count: int, view: RunView) -> int | None:
        turns = view.turn(seat)
        if self.max_wakes and turns >= self.max_wakes:
            return None
        base = view.tick
        last_tick = self._last_turn_tick.get(seat)
        if last_tick is not None and self.min_gap > 0:
            base = max(base, last_tick + self.min_gap)
        if self.settle > 0 and pending_count > 0:
            grp = view.group(seat)
            newest = self._last_event_tick_by_group.get(grp, view.tick)
            base = max(base, newest + self.settle)
        return base

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        return {
            "group": target_group,
            "settle": self.settle,
            "min_gap": self.min_gap,
            "max_wakes": self.max_wakes,
            "wake_topics": sorted(self.wake_topics),
        }

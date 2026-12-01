"""Embargo extension: cross-group SUTVA wall, contiguous per-group visible IDs, and per-group git_repo isolation."""
from __future__ import annotations

import heapq
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import INTERNAL_KINDS, Act, BaseExtension, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.view import scope_group


class EmbargoExtension(BaseExtension):
    """Cross-group SUTVA isolation wall with contiguous per-group visible sequence IDs."""

    name = "embargo"
    needs: tuple[str, ...] = ()
    group_scoped = False
    seat_routing = True

    def __init__(
        self,
        every: int = 0,
        exempt_kinds: tuple[str, ...] | list[str] = (),
        share_every: int | None = None,
        share_only: tuple[str, ...] | list[str] = (),
        always_shared: tuple[str, ...] | list[str] = (),
    ) -> None:
        interval = every if share_every is None else share_every
        self.every = max(0, int(interval))
        self.share_only = frozenset(share_only)
        self.exempt_kinds = frozenset(exempt_kinds) | frozenset(always_shared)
        self._visible_seq_by_group: dict[str, int] = {}
        self._seq_to_vseq: dict[int, int] = {}
        self._seq_to_group_vseq: dict[tuple[int, str], int] = {}
        self._known_groups: set[str] = set()
        self._released_keys: set[str] = set()
        self._delayed_heap: list[tuple[int, int, str, dict[str, Any]]] = []

    def group_visible_seq(self, seq: int, group: str) -> int:
        if (seq, group) in self._seq_to_group_vseq:
            return self._seq_to_group_vseq[(seq, group)]
        v = self.next_visible_seq(group)
        self._seq_to_group_vseq[(seq, group)] = v
        return v

    def next_visible_seq(self, group: str) -> int:
        nxt = self._visible_seq_by_group.get(group, 0) + 1
        self._visible_seq_by_group[group] = nxt
        return nxt

    def visible_count(self, group: str) -> int:
        return self._visible_seq_by_group.get(group, 0)

    def on_event(self, ev: Event) -> None:
        if ev.kind == "sys.boot":
            self._known_groups.update(ev.body.get("groups") or ())
            return
        if ev.kind == "op.add":
            if grp := (ev.body.get("seat") or {}).get("group"):
                self._known_groups.add(grp)
            return
        if ev.kind == "embargo.release":
            self._released_keys.add(ev.key)
        if ev.kind in INTERNAL_KINDS or ev.kind in self.exempt_kinds:
            return
        if ev.group is None:
            for g in sorted(self._known_groups):
                self._seq_to_group_vseq[(ev.seq, g)] = self.next_visible_seq(g)
            return
        grp = ev.group
        self._known_groups.add(grp)
        vseq = self.next_visible_seq(grp)
        self._seq_to_vseq[ev.seq] = vseq
        if (
            self.every > 0
            and not ev.kind.startswith("sys.")
            and ev.kind != "embargo.release"
            and (not self.share_only or ev.kind in self.share_only)
        ):
            release_tick = (ev.tick // self.every + 1) * self.every
            for peer_grp in sorted(self._known_groups):
                if peer_grp == grp:
                    continue
                heapq.heappush(
                    self._delayed_heap,
                    (
                        release_tick,
                        ev.seq,
                        peer_grp,
                        {
                            "from_group": grp,
                            "kind": ev.kind,
                            "by": ev.by,
                            "tick": ev.tick,
                            "body": dict(ev.body),
                        },
                    ),
                )

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        # Block any cross-group addressing under embargo (view.seats is strictly scoped to viewer_group)
        to = act.to
        if to is not None and to not in ("all", act.group) and to not in view.seats:
            return Refusal("embargoed", "cross-group addressing is blocked under embargo", 403)
        return None

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.group is None or ev.kind in self.exempt_kinds:
            return None

        grp = ev.group
        vseq = self._seq_to_vseq.get(ev.seq)
        if vseq is None:
            vseq = self.next_visible_seq(grp)

        # Strictly confine immediate delivery to ev.group (preserve finer intra-group topics from channels)
        if ev.kind == "a.channels.send" and view.has_ext("channels"):
            return RouteDirective(visible_seq=vseq)
        if ev.to is not None and ev.to in view.seats and view.group(ev.to) == grp:
            topics = tuple(dict.fromkeys((f"seat:{ev.by}", f"seat:{ev.to}")))
        else:
            topics = (f"group:{grp}",)
        return RouteDirective(topics=topics, visible_seq=vseq)

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if self.every <= 0 or ev.kind != "sys.tick":
            return []
        out: list[EmittedEvent] = []
        while self._delayed_heap and self._delayed_heap[0][0] <= ev.tick:
            release_tick, src_seq, target_grp, payload = heapq.heappop(self._delayed_heap)
            rkey = f"release:{target_grp}:{src_seq}"
            if rkey in self._released_keys:
                continue
            out.append(
                EmittedEvent(
                    kind="embargo.release",
                    key=rkey,
                    to=target_grp,
                    group=target_grp,
                    body=payload,
                )
            )
        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        if target_group is not None:
            return {
                "active": True,
                "every": self.every,
                "group": target_group,
                "visible_count": self._visible_seq_by_group.get(target_group, 0),
            }
        return {
            "active": True,
            "every": self.every,
            "visible_counts": dict(self._visible_seq_by_group),
        }

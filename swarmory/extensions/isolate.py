"""Isolate extension: cross-team isolation wall, contiguous per-team sequence IDs, and per-team git isolation."""
from __future__ import annotations

import heapq
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import INTERNAL_KINDS, Act, BaseExtension, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.view import scope_team


class IsolateExtension(BaseExtension):
    """Cross-team isolation wall with contiguous per-team sequence IDs and optional scheduled sharing."""

    name = "isolate"
    needs: tuple[str, ...] = ()
    team_scoped = False
    enables_isolation = True

    def __init__(
        self,
        share_every: int = 0,
        share_only: tuple[str, ...] | list[str] = (),
        always_shared: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.share_every = max(0, int(share_every))
        self.share_only = frozenset(share_only)
        self.always_shared = frozenset(always_shared)
        self._team_seq_by_team: dict[str, int] = {}
        self._seq_to_team_seq: dict[int, int] = {}
        self._seq_to_team_pair_seq: dict[tuple[int, str], int] = {}
        self._known_teams: set[str] = set()
        self._shared_keys: set[str] = set()
        self._delayed_heap: list[tuple[int, int, str, dict[str, Any]]] = []

    def team_seq_for(self, seq: int, team: str) -> int:
        if (seq, team) in self._seq_to_team_pair_seq:
            return self._seq_to_team_pair_seq[(seq, team)]
        tseq = self.next_team_seq(team)
        self._seq_to_team_pair_seq[(seq, team)] = tseq
        return tseq

    def next_team_seq(self, team: str) -> int:
        nxt = self._team_seq_by_team.get(team, 0) + 1
        self._team_seq_by_team[team] = nxt
        return nxt

    def visible_count(self, team: str) -> int:
        return self._team_seq_by_team.get(team, 0)

    def apply_event(self, ev: Event) -> None:
        if ev.kind == "sys.boot":
            self._known_teams.update(ev.body.get("teams") or ())
            return
        if ev.kind == "op.add":
            if team := (ev.body.get("agent") or {}).get("team"):
                self._known_teams.add(team)
            return
        if ev.kind == "isolate.share":
            self._shared_keys.add(ev.key)
        if ev.kind in INTERNAL_KINDS or ev.kind in self.always_shared:
            return
        if ev.kind == "verify.score" and ev.body.get("private"):
            return
        if ev.kind in ("fork_flush.selected", "fork_flush.promoted"):
            return
        if ev.team is None:
            for t in sorted(self._known_teams):
                self._seq_to_team_pair_seq[(ev.seq, t)] = self.next_team_seq(t)
            return
        team = ev.team
        self._known_teams.add(team)
        tseq = self.next_team_seq(team)
        self._seq_to_team_seq[ev.seq] = tseq
        if (
            self.share_every > 0
            and not ev.kind.startswith("sys.")
            and ev.kind != "isolate.share"
            and (not self.share_only or ev.kind in self.share_only)
        ):
            share_tick = (ev.tick // self.share_every + 1) * self.share_every
            for peer_team in sorted(self._known_teams):
                if peer_team == team:
                    continue
                heapq.heappush(
                    self._delayed_heap,
                    (
                        share_tick,
                        ev.seq,
                        peer_team,
                        {
                            "from_team": team,
                            "kind": ev.kind,
                            "by": ev.by,
                            "tick": ev.tick,
                            "body": dict(ev.body),
                        },
                    ),
                )

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        # Block any cross-team addressing under isolation (view.agents is strictly scoped to viewer_team)
        to = act.to
        if to is not None and to not in ("all", act.team) and to not in view.agents:
            return Refusal("cross_team_blocked", "cross-team addressing is blocked under team isolation", 403)
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind in self.always_shared:
            return None
        if ev.kind == "verify.score" and (ev.body.get("private") or ((vext := view.ext("verify")) is not None and not getattr(vext, "live_feedback", False))):
            return None
        if ev.kind in ("fork_flush.selected", "fork_flush.promoted"):
            return None
        if ev.team is None:
            if ev.to is not None and ev.to in view.agents:
                topic = f"agent:{ev.to}"
                return RouteDirective(topics=(topic,), topic_seqs={topic: self.team_seq_for(ev.seq, view.team(ev.to))})
            if ev.to is not None and ev.to in view.teams:
                topic = f"team:{ev.to}"
                return RouteDirective(topics=(topic,), topic_seqs={topic: self.team_seq_for(ev.seq, ev.to)})
            topics = tuple(f"team:{t}" for t in sorted(view.teams))
            return RouteDirective(topics=topics, topic_seqs={f"team:{t}": self.team_seq_for(ev.seq, t) for t in sorted(view.teams)})

        team = ev.team
        tseq = self._seq_to_team_seq.get(ev.seq)
        if tseq is None:
            tseq = self.next_team_seq(team)

        # Strictly confine immediate delivery to ev.team (preserve finer intra-team topics from channels)
        if ev.kind == "a.channels.send" and view.has_ext("channels"):
            return RouteDirective(team_seq=tseq)
        if ev.to is not None and ev.to in view.agents and view.team(ev.to) == team:
            topics = tuple(dict.fromkeys((f"agent:{ev.by}", f"agent:{ev.to}")))
        else:
            topics = (f"team:{team}",)
        return RouteDirective(topics=topics, team_seq=tseq)

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if self.share_every <= 0 or ev.kind != "sys.tick":
            return []
        out: list[EmittedEvent] = []
        while self._delayed_heap and self._delayed_heap[0][0] <= ev.tick:
            _share_tick, src_seq, target_team, payload = heapq.heappop(self._delayed_heap)
            skey = f"share:{target_team}:{src_seq}"
            if skey in self._shared_keys:
                continue
            out.append(
                EmittedEvent(
                    kind="isolate.share",
                    key=skey,
                    to=target_team,
                    team=target_team,
                    body=payload,
                )
            )
        return out

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team = scope_team(view, params.get("team"))
        if target_team is not None:
            return {
                "active": True,
                "share_every": self.share_every,
                "team": target_team,
                "visible_count": self._team_seq_by_team.get(target_team, 0),
            }
        return {
            "active": True,
            "share_every": self.share_every,
            "visible_counts": dict(self._team_seq_by_team),
        }

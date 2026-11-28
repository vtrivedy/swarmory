"""Issues extension: O(1) leased claims (300s TTL auto-expire), atomic claim_next, needs DAG, tags, /view/issues snapshot."""
from __future__ import annotations

from collections import defaultdict
import heapq
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, EmittedEvent, Event, RunView
from swarmory.extensions.view import scope_group

RESOLUTIONS = ("done", "wontfix", "duplicate")
REMOVE_EVENT_KINDS = frozenset({"op.remove", "sys.seat.removed", "sys.seat.remove"})


class _GroupIssues:
    def __init__(self) -> None:
        self.counter: int = 0
        self.issues: dict[str, dict[str, Any]] = {}
        self.dependents: dict[str, set[str]] = defaultdict(set)
        self.unmet_count: dict[str, int] = {}
        self.ready_set: set[str] = set()
        self.seat_claims: dict[str, set[str]] = defaultdict(set)
        self.lease_heap: list[tuple[float, str, int]] = []
        self.claim_next_by_seq: dict[int, str] = {}
        self.unblocked_by_seq: dict[int, list[str]] = {}
        self.expired_by_seq: dict[int, list[tuple[str, str]]] = {}

    def effective_lease_until(self, issue: dict[str, Any]) -> float | None:
        if issue["assignee"] is None:
            return None
        return issue["lease_until"]

    def is_lease_expired(self, issue: dict[str, Any], now: float) -> bool:
        if issue["assignee"] is None:
            return False
        until = issue["lease_until"]
        return until is not None and now >= until

    def _iter_expired_heap(self, now: float) -> list[str]:
        """Traverse binary min-heap branches with until <= now without skipping valid sibling subtrees."""
        heap = self.lease_heap
        n = len(heap)
        if not n or heap[0][0] > now:
            return []
        expired_ids: list[str] = []
        seen: set[str] = set()
        stack = [0]
        while stack:
            idx = stack.pop()
            until, iid, gen = heap[idx]
            if until > now:
                continue
            iss = self.issues.get(iid)
            if (
                iid not in seen
                and iss is not None
                and iss["lease_gen"] == gen
                and iss["status"] == "open"
                and self.unmet_count.get(iid, 0) == 0
            ):
                seen.add(iid)
                expired_ids.append(iid)
            left = 2 * idx + 1
            if left < n:
                stack.append(left)
            right = left + 1
            if right < n:
                stack.append(right)
        return expired_ids

    def expire_leases(self, now: float) -> list[tuple[str, str]]:
        """Pop all expired leases up to `now` in O(k log n) where k = expired count."""
        expired: list[tuple[str, str]] = []
        while self.lease_heap and self.lease_heap[0][0] <= now:
            until, iid, gen = heapq.heappop(self.lease_heap)
            iss = self.issues.get(iid)
            if iss is None or iss["lease_gen"] != gen or iss["assignee"] is None:
                continue
            prev = iss["assignee"]
            self.seat_claims[prev].discard(iid)
            iss["assignee"] = None
            iss["lease_until"] = None
            iss["lease_gen"] += 1
            if iss["status"] == "open" and self.unmet_count.get(iid, 0) == 0:
                self.ready_set.add(iid)
            expired.append((iid, prev))
        return expired

    def release_seat(self, seat: str) -> list[str]:
        """Release all issues currently leased by `seat`."""
        held = list(self.seat_claims.pop(seat, ()))
        released: list[str] = []
        for iid in held:
            iss = self.issues.get(iid)
            if iss is None or iss["assignee"] != seat:
                continue
            iss["assignee"] = None
            iss["lease_until"] = None
            iss["lease_gen"] += 1
            if iss["status"] == "open" and self.unmet_count.get(iid, 0) == 0:
                self.ready_set.add(iid)
            released.append(iid)
        return released

    def renew_seat(self, seat: str, now: float) -> None:
        """Renew active leases held by `seat` upon heartbeat."""
        for iid in list(self.seat_claims.get(seat, ())):
            iss = self.issues.get(iid)
            if iss is None or iss["assignee"] != seat or iss["status"] != "open":
                continue
            if self.is_lease_expired(iss, now):
                continue
            ttl = iss["lease_ttl"]
            iss["lease_until"] = now + ttl
            iss["lease_gen"] += 1
            heapq.heappush(self.lease_heap, (iss["lease_until"], iid, iss["lease_gen"]))

    def assign_lease(self, iid: str, seat: str, now: float, ttl: float) -> None:
        iss = self.issues[iid]
        prev = iss["assignee"]
        if prev and prev != seat:
            self.seat_claims[prev].discard(iid)
        iss["assignee"] = seat
        iss["claimed_at"] = now
        iss["lease_ttl"] = ttl
        iss["lease_until"] = now + ttl
        iss["lease_gen"] += 1
        self.ready_set.discard(iid)
        self.seat_claims[seat].add(iid)
        heapq.heappush(self.lease_heap, (iss["lease_until"], iid, iss["lease_gen"]))

    def pick_next_ready(self, tags: tuple[str, ...], now: float) -> str | None:
        """Pick highest-priority (highest priority int, lowest seq, lowest id) ready issue matching tags."""
        req_tags = set(tags)
        candidates: list[tuple[int, int, str]] = []
        candidate_ids = set(self.ready_set) | set(self._iter_expired_heap(now))
        for iid in candidate_ids:
            iss = self.issues.get(iid)
            if iss is None or iss["status"] != "open" or self.unmet_count.get(iid, 0) != 0:
                continue
            if iss["assignee"] is not None and not self.is_lease_expired(iss, now):
                continue
            if req_tags and not req_tags.issubset(iss["tags"]):
                continue
            candidates.append((-int(iss["priority"]), int(iss["seq"]), iid))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][2]

    def ready_count(self, now: float | None = None) -> int:
        if now is None:
            return len(self.ready_set)
        extra = sum(1 for iid in self._iter_expired_heap(now) if iid not in self.ready_set)
        return len(self.ready_set) + extra


class IssuesExtension(BaseExtension):
    """Leased issue tracker with 300s auto-expiring leases, atomic claim_next, needs DAG, and tags."""

    name = "issues"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(self, lease_seconds: float = 300.0, max_bytes: int = 4096) -> None:
        self.lease_seconds = float(lease_seconds)
        self.max_bytes = int(max_bytes)
        self._groups: dict[str, _GroupIssues] = {}
        self.verbs = {
            "issues.open": {
                "title": ("str", 200),
                "body": ("opt", ("str", self.max_bytes)),
                "tags": ("opt", ("list", ("str", 32), 16)),
                "needs": ("opt", ("list", ("str", 64), 32)),
                "priority": ("opt", ("int", 0, 100)),
            },
            "issues.claim": {
                "id": ("str", 64),
                "lease_seconds": ("opt", ("int", 10, 3600)),
            },
            "issues.claim_next": {
                "tags": ("opt", ("list", ("str", 32), 16)),
                "lease_seconds": ("opt", ("int", 10, 3600)),
            },
            "issues.release": {
                "id": ("str", 64),
                "note": ("opt", ("str", 1024)),
            },
            "issues.comment": {
                "id": ("str", 64),
                "text": ("str", self.max_bytes),
            },
            "issues.close": {
                "id": ("str", 64),
                "note": ("opt", ("str", 1024)),
                "resolution": ("opt", ("enum", RESOLUTIONS)),
            },
            "issues.reopen": {
                "id": ("str", 64),
                "note": ("opt", ("str", 1024)),
            },
        }

    def _grp(self, group: str | None) -> _GroupIssues:
        key = group or "_global"
        st = self._groups.get(key)
        if st is None:
            st = _GroupIssues()
            self._groups[key] = st
        return st

    def state_for(self, group: str | None) -> _GroupIssues:
        return self._grp(group)

    def ready_count(self, group: str | None, now: float | None = None) -> int:
        return self._grp(group).ready_count(now)

    def claimed_issue_for_seq(self, seq: int, group: str | None = None) -> str | None:
        if group is not None:
            return self._grp(group).claim_next_by_seq.get(seq)
        for st in self._groups.values():
            if seq in st.claim_next_by_seq:
                return st.claim_next_by_seq[seq]
        return None

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        now = ev.ts

        # Periodic & heartbeat lease maintenance across groups
        if kind == "sys.tick":
            for st in self._groups.values():
                expired = st.expire_leases(now)
                if expired:
                    st.expired_by_seq[ev.seq] = expired
            return

        if kind in ("sys.heartbeat", "sys.turn.end"):
            seat = ev.body.get("seat") or ev.by
            if ev.group is not None:
                st = self._grp(ev.group)
                expired = st.expire_leases(now)
                if expired:
                    st.expired_by_seq[ev.seq] = expired
                if seat:
                    st.renew_seat(seat, now)
            else:
                for st in self._groups.values():
                    expired = st.expire_leases(now)
                    if expired:
                        st.expired_by_seq[ev.seq] = expired
                    if seat and seat in st.seat_claims:
                        st.renew_seat(seat, now)
            return

        if kind in REMOVE_EVENT_KINDS:
            removed_seat = ev.body.get("seat") or ev.body.get("name") or ev.to
            if removed_seat:
                for st in self._groups.values():
                    released = st.release_seat(removed_seat)
                    if released:
                        st.expired_by_seq[ev.seq] = [(iid, removed_seat) for iid in released]
            return

        if not kind.startswith("a.issues."):
            if kind.startswith("a.") and ev.by and ev.group is not None:
                st = self._grp(ev.group)
                expired = st.expire_leases(now)
                if expired:
                    st.expired_by_seq[ev.seq] = expired
                st.renew_seat(ev.by, now)
            return

        st = self._grp(ev.group)
        expired = st.expire_leases(now)
        if expired:
            st.expired_by_seq[ev.seq] = expired
        if ev.by:
            st.renew_seat(ev.by, now)

        body = ev.body
        by = ev.by

        if kind == "a.issues.open":
            st.counter += 1
            iid = f"i{st.counter}"
            needs = list(dict.fromkeys(body.get("needs") or ()))
            tags = list(dict.fromkeys(body.get("tags") or ()))
            unmet = 0
            for dep in needs:
                if dep in st.issues:
                    st.dependents[dep].add(iid)
                    if st.issues[dep]["status"] != "closed":
                        unmet += 1
            st.unmet_count[iid] = unmet
            st.issues[iid] = {
                "id": iid,
                "seq": ev.seq,
                "ts": ev.ts,
                "tick": ev.tick,
                "title": body["title"],
                "body": body.get("body") or "",
                "tags": tags,
                "needs": needs,
                "priority": int(body.get("priority") or 0),
                "status": "open",
                "resolution": None,
                "author": by,
                "assignee": None,
                "lease_until": None,
                "lease_ttl": self.lease_seconds,
                "lease_gen": 0,
                "comments": [],
            }
            if unmet == 0:
                st.ready_set.add(iid)

        elif kind == "a.issues.claim":
            iid = body["id"]
            if iid in st.issues:
                ttl = float(body.get("lease_seconds") or self.lease_seconds)
                st.assign_lease(iid, by, now, ttl)

        elif kind == "a.issues.claim_next":
            tags = tuple(body.get("tags") or ())
            iid = st.pick_next_ready(tags, now)
            if iid is not None:
                ttl = float(body.get("lease_seconds") or self.lease_seconds)
                st.assign_lease(iid, by, now, ttl)
                st.claim_next_by_seq[ev.seq] = iid

        elif kind == "a.issues.release":
            iid = body["id"]
            iss = st.issues.get(iid)
            if iss is not None and iss["assignee"] is not None:
                prev = iss["assignee"]
                st.seat_claims[prev].discard(iid)
                iss["assignee"] = None
                iss["lease_until"] = None
                iss["lease_gen"] += 1
                if iss["status"] == "open" and st.unmet_count.get(iid, 0) == 0:
                    st.ready_set.add(iid)
                if body.get("note"):
                    iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": f"[release] {body['note']}"})

        elif kind == "a.issues.comment":
            iid = body["id"]
            iss = st.issues.get(iid)
            if iss is not None:
                iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": body["text"]})

        elif kind == "a.issues.close":
            iid = body["id"]
            iss = st.issues.get(iid)
            if iss is not None and iss["status"] != "closed":
                iss["status"] = "closed"
                iss["resolution"] = body.get("resolution") or "done"
                if iss["assignee"] is not None:
                    st.seat_claims[iss["assignee"]].discard(iid)
                    iss["assignee"] = None
                    iss["lease_until"] = None
                    iss["lease_gen"] += 1
                st.ready_set.discard(iid)
                if body.get("note"):
                    iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": f"[close] {body['note']}"})
                unblocked: list[str] = []
                for child in sorted(st.dependents.get(iid, ())):
                    cur = max(0, st.unmet_count.get(child, 0) - 1)
                    st.unmet_count[child] = cur
                    c_iss = st.issues.get(child)
                    if cur == 0 and c_iss is not None and c_iss["status"] == "open":
                        if c_iss["assignee"] is None:
                            st.ready_set.add(child)
                        unblocked.append(child)
                if unblocked:
                    st.unblocked_by_seq[ev.seq] = unblocked

        elif kind == "a.issues.reopen":
            iid = body["id"]
            iss = st.issues.get(iid)
            if iss is not None and iss["status"] == "closed":
                iss["status"] = "open"
                iss["resolution"] = None
                if st.unmet_count.get(iid, 0) == 0 and iss["assignee"] is None:
                    st.ready_set.add(iid)
                if body.get("note"):
                    iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": f"[reopen] {body['note']}"})
                for child in st.dependents.get(iid, ()):
                    st.unmet_count[child] = st.unmet_count.get(child, 0) + 1
                    st.ready_set.discard(child)

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        kind = act.kind
        if not kind.startswith("a.issues."):
            return None
        st = self._grp(act.group)
        body = act.body

        if kind == "a.issues.open":
            for dep in body.get("needs") or ():
                if dep not in st.issues:
                    return Refusal("not_found", f"unknown dependency issue {dep!r}", 404)
            return None

        if kind == "a.issues.claim_next":
            tags = tuple(body.get("tags") or ())
            if st.pick_next_ready(tags, view.now) is None:
                return Refusal("no_ready_issue", "no ready unclaimed issue available", 404)
            return None

        iid = body["id"]
        iss = st.issues.get(iid)
        if iss is None:
            return Refusal("not_found", f"unknown issue {iid!r}", 404)

        if kind == "a.issues.claim":
            if iss["status"] != "open":
                return Refusal("bad_state", f"issue {iid} is {iss['status']}", 409)
            if st.unmet_count.get(iid, 0) > 0:
                unmet = [d for d in iss["needs"] if st.issues[d]["status"] != "closed"]
                return Refusal("blocked", f"issue {iid} is blocked by {', '.join(unmet)}", 409)
            if iss["assignee"] not in (None, act.by) and not st.is_lease_expired(iss, view.now):
                return Refusal("already_claimed", f"issue {iid} is leased by {iss['assignee']}", 409)
            return None

        if kind == "a.issues.release":
            if iss["assignee"] is None:
                return Refusal("bad_state", f"issue {iid} is not claimed", 409)
            if iss["assignee"] != act.by and act.by != "operator":
                return Refusal("unauthorized_verb", f"only {iss['assignee']} may release {iid}", 403)
            return None

        if kind == "a.issues.close":
            if iss["status"] == "closed":
                return Refusal("bad_state", f"issue {iid} is already closed", 409)
            return None

        if kind == "a.issues.reopen":
            if iss["status"] != "closed":
                return Refusal("bad_state", f"issue {iid} is not closed", 409)
            return None

        return None

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        out: list[EmittedEvent] = []
        if ev.kind == "a.issues.claim_next":
            st = self._grp(ev.group)
            iid = st.claim_next_by_seq.get(ev.seq)
            if iid and iid in st.issues:
                iss = st.issues[iid]
                out.append(
                    EmittedEvent(
                        kind="issues.claimed",
                        key=f"claim_next:{ev.seq}",
                        to=ev.by,
                        group=ev.group,
                        on=ev.seq,
                        body={
                            "id": iid,
                            "title": iss["title"],
                            "assignee": ev.by,
                            "lease_until": iss["lease_until"],
                            "tags": list(iss["tags"]),
                        },
                    )
                )
        elif ev.kind == "a.issues.close":
            st = self._grp(ev.group)
            unblocked = st.unblocked_by_seq.pop(ev.seq, None)
            if unblocked:
                out.append(
                    EmittedEvent(
                        kind="issues.unblocked",
                        key=f"unblocked:{ev.seq}",
                        to=ev.group or "all",
                        group=ev.group,
                        on=ev.seq,
                        body={"by_issue": ev.body["id"], "unblocked": unblocked},
                    )
                )

        # Emit lease expiration notices recorded during this event
        groups_to_check = [(ev.group or "_global", self._grp(ev.group))] if ev.group else list(self._groups.items())
        for grp_key, st in groups_to_check:
            expired = st.expired_by_seq.pop(ev.seq, None)
            if not expired:
                continue
            grp_val = None if grp_key == "_global" else grp_key
            for iid, prev in expired:
                out.append(
                    EmittedEvent(
                        kind="issues.lease_expired",
                        key=f"expired:{ev.seq}:{iid}",
                        to=grp_val or "all",
                        group=grp_val,
                        on=ev.seq,
                        body={"id": iid, "previous_assignee": prev},
                    )
                )
        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        status_filter = params.get("status")
        tag_filter = params.get("tag")
        assignee_filter = params.get("assignee")
        ready_only = bool(params.get("ready_only"))

        if target_group is None:
            groups = sorted(set(self._groups) | set(view.groups))
            if len(groups) == 1:
                target_group = groups[0]

        if target_group is not None:
            return self._snapshot_group(
                target_group, view, compact, status_filter, tag_filter, assignee_filter, ready_only
            )

        return {
            "groups": {
                grp: self._snapshot_group(
                    grp, view, compact, status_filter, tag_filter, assignee_filter, ready_only
                )
                for grp in sorted(set(self._groups) | set(view.groups))
            }
        }

    def _snapshot_group(
        self,
        grp: str,
        view: RunView,
        compact: bool,
        status_filter: str | None,
        tag_filter: str | None,
        assignee_filter: str | None,
        ready_only: bool,
    ) -> dict[str, Any]:
        st = self._grp(grp)
        now = view.now
        open_n = 0
        claimed_n = 0
        closed_n = 0
        blocked_n = 0
        ready_n = 0
        items: list[dict[str, Any]] = []

        for iid, iss in st.issues.items():
            unmet = st.unmet_count.get(iid, 0)
            eff_until = st.effective_lease_until(iss)
            expired = st.is_lease_expired(iss, now)
            eff_assignee = None if expired else iss["assignee"]
            is_ready = iss["status"] == "open" and unmet == 0 and eff_assignee is None
            if iss["status"] == "closed":
                closed_n += 1
            else:
                open_n += 1
                if unmet > 0:
                    blocked_n += 1
                elif eff_assignee is not None:
                    claimed_n += 1
                else:
                    ready_n += 1

            if status_filter and iss["status"] != status_filter:
                continue
            if tag_filter and tag_filter not in iss["tags"]:
                continue
            if assignee_filter and eff_assignee != assignee_filter:
                continue
            if ready_only and not is_ready:
                continue

            if compact:
                items.append(
                    {
                        "id": iid,
                        "title": iss["title"],
                        "status": iss["status"],
                        "assignee": eff_assignee,
                        "ready": is_ready,
                        "priority": iss["priority"],
                        "tags": list(iss["tags"]),
                    }
                )
            else:
                items.append(
                    {
                        "id": iid,
                        "seq": iss["seq"],
                        "tick": iss["tick"],
                        "title": iss["title"],
                        "body": iss["body"],
                        "status": iss["status"],
                        "resolution": iss["resolution"],
                        "author": iss["author"],
                        "assignee": eff_assignee,
                        "lease_until": None if expired else eff_until,
                        "priority": iss["priority"],
                        "tags": list(iss["tags"]),
                        "needs": list(iss["needs"]),
                        "unmet_needs": unmet,
                        "ready": is_ready,
                        "comments": list(iss["comments"]),
                    }
                )

        if compact:
            items = items[:20]

        return {
            "group": grp,
            "counts": {
                "total": len(st.issues),
                "open": open_n,
                "ready": ready_n,
                "claimed": claimed_n,
                "blocked": blocked_n,
                "closed": closed_n,
            },
            "issues": items,
        }

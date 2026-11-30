"""Issues extension: O(1) leased claims (300s TTL auto-expire), atomic claim_next, needs DAG, tags, /view/issues."""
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

    def is_lease_expired(self, issue: dict[str, Any], now: float) -> bool:
        return issue["assignee"] is not None and issue["lease_until"] is not None and now >= issue["lease_until"]

    def _iter_expired_heap(self, now: float) -> list[str]:
        """Traverse binary min-heap branches with until <= now without skipping valid sibling subtrees."""
        heap, n = self.lease_heap, len(self.lease_heap)
        if not n or heap[0][0] > now:
            return []
        out, seen, stack = [], set(), [0]
        while stack:
            idx = stack.pop()
            until, iid, gen = heap[idx]
            if until > now:
                continue
            iss = self.issues.get(iid)
            if iid not in seen and iss is not None and iss["lease_gen"] == gen and iss["status"] == "open" and self.unmet_count.get(iid, 0) == 0:
                seen.add(iid)
                out.append(iid)
            left = 2 * idx + 1
            if left < n:
                stack.append(left)
            if left + 1 < n:
                stack.append(left + 1)
        return out

    def _clear_assignee(self, iid: str) -> str | None:
        iss = self.issues.get(iid)
        if iss is None or iss["assignee"] is None:
            return None
        prev = iss["assignee"]
        self.seat_claims[prev].discard(iid)
        iss["assignee"], iss["lease_until"] = None, None
        iss["lease_gen"] += 1
        if iss["status"] == "open" and self.unmet_count.get(iid, 0) == 0:
            self.ready_set.add(iid)
        return prev

    def expire_leases(self, now: float) -> list[tuple[str, str]]:
        expired: list[tuple[str, str]] = []
        while self.lease_heap and self.lease_heap[0][0] <= now:
            _, iid, gen = heapq.heappop(self.lease_heap)
            iss = self.issues.get(iid)
            if iss is not None and iss["lease_gen"] == gen and iss["assignee"] is not None:
                if prev := self._clear_assignee(iid):
                    expired.append((iid, prev))
        return expired

    def release_seat(self, seat: str) -> list[str]:
        return [iid for iid in list(self.seat_claims.pop(seat, ())) if self._clear_assignee(iid) is not None]

    def renew_seat(self, seat: str, now: float) -> None:
        for iid in list(self.seat_claims.get(seat, ())):
            iss = self.issues.get(iid)
            if iss is None or iss["assignee"] != seat or iss["status"] != "open" or self.is_lease_expired(iss, now):
                continue
            iss["lease_until"] = now + iss["lease_ttl"]
            iss["lease_gen"] += 1
            heapq.heappush(self.lease_heap, (iss["lease_until"], iid, iss["lease_gen"]))

    def assign_lease(self, iid: str, seat: str, now: float, ttl: float) -> None:
        iss = self.issues[iid]
        if iss["assignee"] and iss["assignee"] != seat:
            self.seat_claims[iss["assignee"]].discard(iid)
        iss.update(assignee=seat, claimed_at=now, lease_ttl=ttl, lease_until=now + ttl, lease_gen=iss["lease_gen"] + 1)
        self.ready_set.discard(iid)
        self.seat_claims[seat].add(iid)
        heapq.heappush(self.lease_heap, (iss["lease_until"], iid, iss["lease_gen"]))

    def pick_next_ready(self, tags: tuple[str, ...], now: float) -> str | None:
        req = set(tags)
        cands = []
        for iid in set(self.ready_set) | set(self._iter_expired_heap(now)):
            iss = self.issues.get(iid)
            if iss is None or iss["status"] != "open" or self.unmet_count.get(iid, 0) != 0:
                continue
            if iss["assignee"] is not None and not self.is_lease_expired(iss, now):
                continue
            if req and not req.issubset(iss["tags"]):
                continue
            cands.append((-int(iss["priority"]), int(iss["seq"]), iid))
        return min(cands)[2] if cands else None

    def ready_count(self, now: float | None = None) -> int:
        if now is None:
            return len(self.ready_set)
        return len(self.ready_set) + sum(1 for iid in self._iter_expired_heap(now) if iid not in self.ready_set)


class IssuesExtension(BaseExtension):
    """Leased issue tracker with 300s auto-expiring leases, atomic claim_next, needs DAG, and tags."""

    name = "issues"
    needs: tuple[str, ...] = ()
    group_scoped = True

    def __init__(self, lease_seconds: float = 300.0, max_bytes: int = 4096) -> None:
        self.lease_seconds = float(lease_seconds)
        self.max_bytes = int(max_bytes)
        self._groups: dict[str, _GroupIssues] = {}
        self.actions = {
            "issues.open": {"title": ("str", 200), "body": ("opt", ("str", self.max_bytes)), "tags": ("opt", ("list", ("str", 32), 16)), "needs": ("opt", ("list", ("str", 64), 32)), "priority": ("opt", ("int", 0, 100))},
            "issues.claim": {"id": ("str", 64), "lease_seconds": ("opt", ("int", 10, 3600))},
            "issues.claim_next": {"tags": ("opt", ("list", ("str", 32), 16)), "lease_seconds": ("opt", ("int", 10, 3600))},
            "issues.release": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
            "issues.comment": {"id": ("str", 64), "text": ("str", self.max_bytes)},
            "issues.close": {"id": ("str", 64), "note": ("opt", ("str", 1024)), "resolution": ("opt", ("enum", RESOLUTIONS))},
            "issues.reopen": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
        }

    def _grp(self, group: str | None) -> _GroupIssues:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupIssues()
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupIssues:
        return self._grp(group)

    def ready_count(self, group: str | None, now: float | None = None) -> int:
        return self._grp(group).ready_count(now)

    def claimed_issue_for_seq(self, seq: int, group: str | None = None) -> str | None:
        states = [self._grp(group)] if group is not None else list(self._groups.values())
        for st in states:
            if seq in st.claim_next_by_seq:
                return st.claim_next_by_seq[seq]
        return None

    def _sweep_and_renew(self, st: _GroupIssues, ev: Event, seat: str | None) -> None:
        if exp := st.expire_leases(ev.ts):
            st.expired_by_seq[ev.seq] = exp
        if seat:
            st.renew_seat(seat, ev.ts)

    def _sync_heartbeats(self, st: _GroupIssues, view: RunView) -> None:
        for seat, iids in list(st.seat_claims.items()):
            if not iids:
                continue
            try:
                hb = view.last_heartbeat(seat)
            except (KeyError, PermissionError):
                continue
            if hb is None:
                continue
            for iid in list(iids):
                iss = st.issues.get(iid)
                if iss is None or iss["assignee"] != seat or iss["status"] != "open":
                    continue
                new_until = hb + iss["lease_ttl"]
                if new_until > (iss["lease_until"] or 0.0):
                    iss["lease_until"] = new_until
                    iss["lease_gen"] += 1
                    heapq.heappush(st.lease_heap, (new_until, iid, iss["lease_gen"]))

    def on_event(self, ev: Event) -> None:
        kind, now = ev.kind, ev.ts
        if kind == "sys.tick":
            return
        if kind == "issues.lease_expired":
            st = self._grp(ev.group)
            iid, prev = ev.body.get("id"), ev.body.get("previous_assignee")
            if iid and (iss := st.issues.get(iid)) and (prev is None or iss["assignee"] == prev):
                st._clear_assignee(iid)
            return
        if kind in ("sys.heartbeat", "sys.turn.end"):
            seat = ev.body.get("seat") or ev.by
            targets = [self._grp(ev.group)] if ev.group is not None else list(self._groups.values())
            for st in targets:
                self._sweep_and_renew(st, ev, seat if (ev.group is not None or (seat and seat in st.seat_claims)) else None)
            return
        if kind in REMOVE_EVENT_KINDS:
            removed = ev.body.get("seat") or ev.body.get("name") or ev.to
            if removed:
                for st in self._groups.values():
                    if rel := st.release_seat(removed):
                        st.expired_by_seq[ev.seq] = [(iid, removed) for iid in rel]
            return
        if not kind.startswith("a.issues."):
            if kind.startswith("a.") and ev.by and ev.group is not None:
                self._sweep_and_renew(self._grp(ev.group), ev, ev.by)
            return

        st, body, by = self._grp(ev.group), ev.body, ev.by
        self._sweep_and_renew(st, ev, by)

        if kind == "a.issues.open":
            st.counter += 1
            iid = f"i{st.counter}"
            needs, tags = list(dict.fromkeys(body.get("needs") or ())), list(dict.fromkeys(body.get("tags") or ()))
            unmet = 0
            for dep in needs:
                if dep in st.issues:
                    st.dependents[dep].add(iid)
                    unmet += int(st.issues[dep]["status"] != "closed")
            st.unmet_count[iid] = unmet
            st.issues[iid] = {
                "id": iid, "seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "title": body["title"],
                "body": body.get("body") or "", "tags": tags, "needs": needs, "priority": int(body.get("priority") or 0),
                "status": "open", "resolution": None, "author": by, "assignee": None,
                "lease_until": None, "lease_ttl": self.lease_seconds, "lease_gen": 0, "comments": [],
            }
            if unmet == 0:
                st.ready_set.add(iid)
        elif kind == "a.issues.claim" and body["id"] in st.issues:
            st.assign_lease(body["id"], by, now, float(body.get("lease_seconds") or self.lease_seconds))
        elif kind == "a.issues.claim_next":
            if iid := st.pick_next_ready(tuple(body.get("tags") or ()), now):
                st.assign_lease(iid, by, now, float(body.get("lease_seconds") or self.lease_seconds))
                st.claim_next_by_seq[ev.seq] = iid
        elif kind == "a.issues.release" and (iss := st.issues.get(body["id"])):
            st._clear_assignee(body["id"])
            if body.get("note"):
                iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": f"[release] {body['note']}"})
        elif kind == "a.issues.comment" and (iss := st.issues.get(body["id"])):
            iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": body["text"]})
        elif kind == "a.issues.close" and (iss := st.issues.get(body["id"])) and iss["status"] != "closed":
            iid = body["id"]
            iss["status"], iss["resolution"] = "closed", body.get("resolution") or "done"
            st._clear_assignee(iid)
            st.ready_set.discard(iid)
            if body.get("note"):
                iss["comments"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "text": f"[close] {body['note']}"})
            unblocked = []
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
        elif kind == "a.issues.reopen" and (iss := st.issues.get(body["id"])) and iss["status"] == "closed":
            iid = body["id"]
            iss["status"], iss["resolution"] = "open", None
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
        st, body = self._grp(act.group), act.body
        self._sync_heartbeats(st, view)
        if kind == "a.issues.open":
            for dep in body.get("needs") or ():
                if dep not in st.issues:
                    return Refusal("not_found", f"unknown dependency issue {dep!r}", 404)
            return None
        if kind == "a.issues.claim_next":
            return None if st.pick_next_ready(tuple(body.get("tags") or ()), view.now) else Refusal("no_ready_issue", "no ready unclaimed issue available", 404)
        iid, iss = body["id"], st.issues.get(body["id"])
        if iss is None:
            known = sorted(st.issues)[-10:]
            hint = f" (known: {', '.join(known)}; run `swarmory read issues`)" if known else " (no issues open yet)"
            return Refusal("not_found", f"unknown issue {iid!r}{hint}", 404)
        if kind == "a.issues.claim":
            if iss["status"] != "open":
                return Refusal("bad_state", f"issue {iid} is {iss['status']}", 409)
            if st.unmet_count.get(iid, 0) > 0:
                unmet = [d for d in iss["needs"] if st.issues[d]["status"] != "closed"]
                return Refusal("blocked", f"issue {iid} is blocked by {', '.join(unmet)}", 409)
            if iss["assignee"] not in (None, act.by) and not st.is_lease_expired(iss, view.now):
                return Refusal("already_claimed", f"issue {iid} is leased by {iss['assignee']}", 409)
        elif kind == "a.issues.release":
            if iss["assignee"] is None:
                return Refusal("bad_state", f"issue {iid} is not claimed", 409)
            if iss["assignee"] != act.by and act.by != "operator":
                return Refusal("unauthorized_action", f"only {iss['assignee']} may release {iid}", 403)
        elif kind == "a.issues.close" and iss["status"] == "closed":
            return Refusal("bad_state", f"issue {iid} is already closed", 409)
        elif kind == "a.issues.reopen" and iss["status"] != "closed":
            return Refusal("bad_state", f"issue {iid} is not closed", 409)
        return None

    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        out: list[EmittedEvent] = []
        if ev.kind == "a.issues.claim_next":
            st = self._grp(ev.group)
            if (iid := st.claim_next_by_seq.get(ev.seq)) and iid in st.issues:
                iss = st.issues[iid]
                out.append(EmittedEvent(kind="issues.claimed", key=f"claim_next:{ev.seq}", to=ev.by, group=ev.group, on=ev.seq, body={"id": iid, "title": iss["title"], "assignee": ev.by, "lease_until": iss["lease_until"], "tags": list(iss["tags"])}))
        elif ev.kind == "a.issues.close":
            if unblocked := self._grp(ev.group).unblocked_by_seq.pop(ev.seq, None):
                out.append(EmittedEvent(kind="issues.unblocked", key=f"unblocked:{ev.seq}", to=ev.group or "all", group=ev.group, on=ev.seq, body={"by_issue": ev.body["id"], "unblocked": unblocked}))
        if ev.kind == "sys.tick":
            for grp_key, st in list(self._groups.items()):
                self._sync_heartbeats(st, view)
                if exp := st.expire_leases(ev.ts):
                    gv = None if grp_key == "_global" else grp_key
                    for iid, prev in exp:
                        out.append(EmittedEvent(kind="issues.lease_expired", key=f"expired:{ev.seq}:{iid}", to=gv or "all", group=gv, on=ev.seq, body={"id": iid, "previous_assignee": prev}))
            return out
        groups = [(ev.group or "_global", self._grp(ev.group))] if ev.group else list(self._groups.items())
        for grp_key, st in groups:
            if expired := st.expired_by_seq.pop(ev.seq, None):
                gv = None if grp_key == "_global" else grp_key
                for iid, prev in expired:
                    out.append(EmittedEvent(kind="issues.lease_expired", key=f"expired:{ev.seq}:{iid}", to=gv or "all", group=gv, on=ev.seq, body={"id": iid, "previous_assignee": prev}))
        return out

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]
        if target_group is not None:
            self._sync_heartbeats(self._grp(target_group), view)
            return self._snapshot_group(target_group, view.now, compact, params)
        out_groups: dict[str, Any] = {}
        for g in sorted(set(self._groups) | set(view.groups)):
            if g != "_global":
                self._sync_heartbeats(self._grp(g), view)
                out_groups[g] = self._snapshot_group(g, view.now, compact, params)
        return {"groups": out_groups}

    def _snapshot_group(self, grp: str, now: float, compact: bool, params: dict[str, Any]) -> dict[str, Any]:
        st = self._grp(grp)
        counts = {"total": len(st.issues), "open": 0, "ready": 0, "claimed": 0, "blocked": 0, "closed": 0}
        items: list[dict[str, Any]] = []
        s_flt, t_flt, a_flt, r_only = params.get("status"), params.get("tag"), params.get("assignee"), bool(params.get("ready_only"))
        for iid, iss in st.issues.items():
            unmet = st.unmet_count.get(iid, 0)
            expired = st.is_lease_expired(iss, now)
            eff_assignee = None if expired else iss["assignee"]
            is_ready = iss["status"] == "open" and unmet == 0 and eff_assignee is None
            if iss["status"] == "closed":
                counts["closed"] += 1
            else:
                counts["open"] += 1
                counts["blocked" if unmet > 0 else ("claimed" if eff_assignee else "ready")] += 1
            if (s_flt and iss["status"] != s_flt) or (t_flt and t_flt not in iss["tags"]) or (a_flt and eff_assignee != a_flt) or (r_only and not is_ready):
                continue
            entry = {"id": iid, "title": iss["title"], "status": iss["status"], "assignee": eff_assignee, "ready": is_ready, "priority": iss["priority"], "tags": list(iss["tags"])}
            if not compact:
                entry.update(seq=iss["seq"], tick=iss["tick"], body=iss["body"], resolution=iss["resolution"], author=iss["author"], lease_until=None if expired else iss["lease_until"], needs=list(iss["needs"]), unmet_needs=unmet, comments=list(iss["comments"]))
            items.append(entry)
        return {"group": grp, "counts": counts, "issues": items[:20] if compact else items}

"""Issues extension: pure event-sourced log-time leased claims, atomic claim_next, needs DAG, and tags."""
from __future__ import annotations

from collections import defaultdict
import heapq
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.view import TeamScopedExtension, agents_in_team

RESOLUTIONS = ("done", "wontfix", "duplicate")
_QUIET_ISSUE_KINDS = frozenset({
    "a.issues.claim",
    "a.issues.claim_next",
    "a.issues.close",
    "a.issues.release",
    "a.issues.reopen",
})
_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)


class _TeamIssues:
    def __init__(self) -> None:
        self.counter: int = 0
        self.issues: dict[str, dict[str, Any]] = {}
        self.dependents: dict[str, set[str]] = defaultdict(set)
        self.unmet_count: dict[str, int] = {}
        self.ready_set: set[str] = set()
        self.agent_claims: dict[str, set[str]] = defaultdict(set)
        self.lease_heap: list[tuple[float, str, int]] = []
        self.claim_next_by_seq: dict[int, str] = {}
        self.unblocked_by_seq: dict[int, list[str]] = {}
        self.expired_by_seq: dict[int, list[tuple[str, str]]] = {}

    def is_lease_expired(self, issue: dict[str, Any], now: float) -> bool:
        return issue["assignee"] is not None and issue["lease_until"] is not None and now >= issue["lease_until"]

    def _push_lease(self, iid: str, iss: dict[str, Any], until: float) -> None:
        iss["lease_until"] = until
        iss["lease_gen"] += 1
        heapq.heappush(self.lease_heap, (until, iid, iss["lease_gen"]))

    def _iter_expired_heap(self, now: float) -> list[str]:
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
        self.agent_claims[prev].discard(iid)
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

    def release_agent(self, agent: str) -> list[str]:
        return [iid for iid in list(self.agent_claims.pop(agent, ())) if self._clear_assignee(iid) is not None]

    def renew_agent(self, agent: str, now: float) -> None:
        for iid in list(self.agent_claims.get(agent, ())):
            iss = self.issues.get(iid)
            if iss is not None and iss["assignee"] == agent and iss["status"] == "open" and not self.is_lease_expired(iss, now):
                self._push_lease(iid, iss, now + iss["lease_ttl"])

    def assign_lease(self, iid: str, agent: str, now: float, ttl: float) -> None:
        iss = self.issues[iid]
        if iss["assignee"] and iss["assignee"] != agent:
            self.agent_claims[iss["assignee"]].discard(iid)
        iss.update(assignee=agent, claimed_at=now, lease_ttl=ttl)
        self.ready_set.discard(iid)
        self.agent_claims[agent].add(iid)
        self._push_lease(iid, iss, now + ttl)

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


class IssuesExtension(TeamScopedExtension[_TeamIssues]):
    """Leased issue tracker with pure event-sourced log-time leases, atomic claim_next, needs DAG, and tags."""

    name = "issues"
    needs: tuple[str, ...] = ()

    def __init__(self, lease_seconds: float = 300.0, max_bytes: int = 4096) -> None:
        super().__init__(_TeamIssues)
        self.lease_seconds = float(lease_seconds)
        self.max_bytes = int(max_bytes)
        self.actions = {
            "issues.open": {"title": ("str", 200), "body": ("opt", ("str", self.max_bytes)), "tags": ("opt", ("list", ("str", 32), 16)), "needs": ("opt", ("list", ("str", 64), 32)), "priority": ("opt", ("int", 0, 100))},
            "issues.claim": {"id": ("str", 64), "lease_seconds": ("opt", ("int", 10, 3600))},
            "issues.claim_next": {"tags": ("opt", ("list", ("str", 32), 16)), "lease_seconds": ("opt", ("int", 10, 3600))},
            "issues.release": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
            "issues.comment": {"id": ("str", 64), "text": ("str", self.max_bytes)},
            "issues.close": {"id": ("str", 64), "note": ("opt", ("str", 1024)), "resolution": ("opt", ("enum", RESOLUTIONS))},
            "issues.reopen": {"id": ("str", 64), "note": ("opt", ("str", 1024))},
        }

    def ready_count(self, team: str | None, now: float | None = None) -> int:
        return self._team(team).ready_count(now)

    def claimed_issue_for_seq(self, seq: int, team: str | None = None) -> str | None:
        for st in self._team_states(team):
            if seq in st.claim_next_by_seq:
                return st.claim_next_by_seq[seq]
        return None

    def _sweep_and_renew(self, st: _TeamIssues, ev: Event, agent: str | None) -> None:
        if exp := st.expire_leases(ev.ts):
            st.expired_by_seq[ev.seq] = exp
        if agent:
            st.renew_agent(agent, ev.ts)

    def apply_event(self, ev: Event) -> None:
        kind, now = ev.kind, ev.ts
        if kind == "sys.tick":
            for st in self._teams.values():
                if exp := st.expire_leases(now):
                    st.expired_by_seq[ev.seq] = exp
            return
        if kind == "issues.lease_expired":
            st = self._team(ev.team)
            iid, prev = ev.body.get("id"), ev.body.get("previous_assignee")
            if iid and (iss := st.issues.get(iid)) and (prev is None or iss["assignee"] == prev):
                st._clear_assignee(iid)
            return
        if kind == "sys.turn.end":
            agent = ev.body.get("agent") or ev.by
            for st in self._team_states(ev.team):
                self._sweep_and_renew(st, ev, agent if (ev.team is not None or (agent and agent in st.agent_claims)) else None)
            return
        if kind == "op.remove":
            if removed := (ev.body.get("agent") or ev.body.get("name") or ev.to):
                for st in self._teams.values():
                    if rel := st.release_agent(removed):
                        st.expired_by_seq[ev.seq] = [(iid, removed) for iid in rel]
            return
        if not kind.startswith("a.issues."):
            if kind.startswith("a.") and ev.by and ev.team is not None:
                self._sweep_and_renew(self._team(ev.team), ev, ev.by)
            return

        st, body, by = self._team(ev.team), ev.body, ev.by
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

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        kind = act.kind
        if not kind.startswith("a.issues."):
            return None
        st, body = self._team(act.team), act.body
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
            if iss["assignee"] != act.by:
                return Refusal("unauthorized_action", f"only {iss['assignee']} may release {iid}", 403)
        elif kind == "a.issues.close" and iss["status"] == "closed":
            return Refusal("bad_state", f"issue {iid} is already closed", 409)
        elif kind == "a.issues.reopen" and iss["status"] != "closed":
            return Refusal("bad_state", f"issue {iid} is not closed", 409)
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        kind, team = ev.kind, ev.team
        if kind in _QUIET_ISSUE_KINDS:
            return _SILENT
        if kind in ("issues.unblocked", "issues.lease_expired"):
            return RouteDirective(wake_topics=(f"team:{team}",) if team else ("all",))
        if kind == "a.issues.comment":
            st = self._team(team)
            if iss := st.issues.get(ev.body.get("id", "")):
                team_agents = set(agents_in_team(view, team))
                targets = tuple(sorted({a for a in (iss.get("author"), iss.get("assignee")) if a and a != ev.by and a in team_agents}))
                if targets:
                    return RouteDirective(wake_topics=(), wake_agents=targets)
            return _SILENT
        return None

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        out: list[EmittedEvent] = []
        if ev.kind == "a.issues.claim_next":
            st = self._team(ev.team)
            if (iid := st.claim_next_by_seq.get(ev.seq)) and iid in st.issues:
                iss = st.issues[iid]
                out.append(EmittedEvent(kind="issues.claimed", key=f"claim_next:{ev.seq}", to=ev.by, team=ev.team, on=ev.seq, body={"id": iid, "title": iss["title"], "assignee": ev.by, "lease_until": iss["lease_until"], "tags": list(iss["tags"])}))
        elif ev.kind == "a.issues.close":
            if unblocked := self._team(ev.team).unblocked_by_seq.pop(ev.seq, None):
                out.append(EmittedEvent(kind="issues.unblocked", key=f"unblocked:{ev.seq}", to=ev.team or "all", team=ev.team, on=ev.seq, body={"by_issue": ev.body["id"], "unblocked": unblocked}))

        teams = [(ev.team or "_global", self._team(ev.team))] if (ev.team and ev.kind != "sys.tick") else list(self._teams.items())
        for team_key, st in teams:
            if expired := st.expired_by_seq.pop(ev.seq, None):
                tv = None if team_key == "_global" else team_key
                for iid, prev in expired:
                    out.append(EmittedEvent(kind="issues.lease_expired", key=f"expired:{ev.seq}:{iid}", to=tv or "all", team=tv, on=ev.seq, body={"id": iid, "previous_assignee": prev}))
        return out

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        allowed = set(agent["actions"]) if agent.get("actions") is not None else None
        has = lambda v: allowed is None or v in allowed
        lines = [
            "## Issues",
            "",
            "- Inspect open, claimed, blocked, and closed issues: `swarmory read issues`.",
            "- Claim an issue before editing shared files so teammates do not duplicate work. Leases renew automatically as you act or finish turns.",
        ]
        if has("issues.open"):
            lines.append('- Open: `swarmory act issues.open --title "Short title" --body "Scope and files" [--tags tag1,tag2] [--needs i1] [--priority 10]`')
        if claim_parts := [p for v, p in (("issues.claim", "`swarmory act issues.claim --id i1`"), ("issues.claim_next", "`swarmory act issues.claim_next [--tags tag1]`")) if has(v)]:
            lines.append(f"- Claim: {' or '.join(claim_parts)}")
        if has("issues.comment"):
            lines.append('- Comment: `swarmory act issues.comment --id i1 --text "Update or commit SHA"`')
        if has("issues.close"):
            lines.append('- Close: `swarmory act issues.close --id i1 [--resolution done|wontfix|duplicate] [--note "Summary"]`')
        if handoff_parts := [p for v, p in (("issues.release", '`swarmory act issues.release --id i1 [--note "Reason"]`'), ("issues.reopen", '`swarmory act issues.reopen --id i1 [--note "Reason"]`')) if has(v)]:
            lines.append(f"- Handoff or reopen: {', '.join(handoff_parts)}")
        return "\n".join(lines)

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        c = state.get("counts") or {}
        if not c.get("total"):
            return None
        return f"issues: {c.get('ready', 0)} ready, {c.get('claimed', 0)} claimed, {c.get('blocked', 0)} blocked, {c.get('closed', 0)} closed"

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        if target_team is not None:
            return self._snapshot_team(target_team, view.now, compact, params)
        return {"teams": {t: self._snapshot_team(t, view.now, compact, params) for t in teams}}

    def _snapshot_team(self, team: str, now: float, compact: bool, params: dict[str, Any]) -> dict[str, Any]:
        st = self._team(team)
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
        return {"team": team, "counts": counts, "issues": items[:20] if compact else items}

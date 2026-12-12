"""Issues extension: pure event-sourced log-time leased claims, atomic claim_next, needs DAG, and tags."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, EmittedEvent, Event, RouteDirective, RunView
from swarmory.extensions.view import TeamScopedExtension, agents_in_team

RESOLUTIONS = ("done", "wontfix", "duplicate")
_QUIET_ISSUE_KINDS = frozenset({
    "issues.claimed",
    "a.issues.claim",
    "a.issues.claim_next",
    "a.issues.close",
})
_SILENT = RouteDirective(wake_topics=(), suppress_wake=True)
_READY_KINDS = frozenset({
    "a.issues.open", "a.issues.release", "a.issues.reopen", "issues.unblocked", "issues.lease_expired",
})


class _TeamIssues:
    def __init__(self) -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.dependents: dict[str, set[str]] = defaultdict(set)
        self.unmet_count: dict[str, int] = {}
        self.ready_set: set[str] = set()
        self.agent_claims: dict[str, set[str]] = defaultdict(set)

    def is_lease_expired(self, issue: dict[str, Any], now: float) -> bool:
        return issue["assignee"] is not None and issue["lease_until"] is not None and now >= issue["lease_until"]

    def expired(self, now: float) -> list[str]:
        return sorted(iid for claims in self.agent_claims.values() for iid in claims
                      if self.is_lease_expired(self.issues[iid], now))

    def _clear_assignee(self, iid: str) -> str | None:
        iss = self.issues.get(iid)
        if iss is None or iss["assignee"] is None:
            return None
        prev = iss["assignee"]
        self.agent_claims[prev].discard(iid)
        iss["assignee"], iss["lease_until"] = None, None
        if iss["status"] == "open" and self.unmet_count.get(iid, 0) == 0:
            self.ready_set.add(iid)
        return prev

    def renew_agent(self, agent: str, now: float) -> None:
        for iid in self.agent_claims.get(agent, ()):
            issue = self.issues[iid]
            if not self.is_lease_expired(issue, now):
                issue["lease_until"] = now + issue["lease_ttl"]

    def assign_lease(self, iid: str, agent: str, now: float, ttl: float) -> None:
        iss = self.issues[iid]
        if iss["assignee"]:
            self.agent_claims[iss["assignee"]].discard(iid)
        iss.update(assignee=agent, claimed_at=now, lease_ttl=ttl, lease_until=now + ttl)
        self.ready_set.discard(iid)
        self.agent_claims[agent].add(iid)

    def pick_next_ready(self, tags: tuple[str, ...], now: float) -> str | None:
        req = set(tags)
        cands = []
        for iid in self.ready_set.union(self.expired(now)):
            iss = self.issues.get(iid)
            if iss is None or iss["status"] != "open" or self.unmet_count.get(iid, 0) != 0:
                continue
            if iss["assignee"] is not None and not self.is_lease_expired(iss, now):
                continue
            if req and not req.issubset(iss["tags"]):
                continue
            cands.append((-int(iss["priority"]), int(iss["seq"]), iid))
        return min(cands)[2] if cands else None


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

    def apply_event(self, ev: Event) -> None:
        kind, now = ev.kind, ev.ts
        # Expiry notices are informational. A claim can replace a timed-out
        # lease before the next tick, even when the same agent claims it.
        if kind == "sys.tick":
            for st in self._teams.values():
                for iid in st.expired(now):
                    st._clear_assignee(iid)
            return
        if kind == "op.remove":
            for st in self._team_states(ev.team):
                for iid in list(st.agent_claims.pop(ev.body["agent"], ())):
                    st._clear_assignee(iid)
            return
        if kind == "sys.turn.end":
            for st in self._team_states(ev.team):
                st.renew_agent(ev.body["agent"], now)
            return
        if not kind.startswith("a."):
            return

        st, body, by = self._team(ev.team), ev.body, ev.by
        st.renew_agent(by, now)
        if kind == "a.issues.open":
            iid = ev.result.get("id") or f"i{len(st.issues) + 1}"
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
                "lease_until": None, "lease_ttl": self.lease_seconds, "comments": [],
            }
            if unmet == 0:
                st.ready_set.add(iid)
        elif kind in ("a.issues.claim", "a.issues.claim_next"):
            iid = ev.result.get("id") or body.get("id")
            if not iid:  # Logs written before action results were recorded.
                iid = st.pick_next_ready(tuple(body.get("tags") or ()), now)
            if iid in st.issues:
                ttl = ev.result.get("lease_seconds") or body.get("lease_seconds") or self.lease_seconds
                st.assign_lease(iid, by, now, float(ttl))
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
            for child in sorted(st.dependents.get(iid, ())):
                cur = max(0, st.unmet_count.get(child, 0) - 1)
                st.unmet_count[child] = cur
                c_iss = st.issues.get(child)
                if cur == 0 and c_iss is not None and c_iss["status"] == "open":
                    if c_iss["assignee"] is None:
                        st.ready_set.add(child)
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
            act.result["id"] = f"i{len(st.issues) + 1}"
            return None
        iid = body.get("id")
        if kind == "a.issues.claim_next":
            iid = st.pick_next_ready(tuple(body.get("tags") or ()), view.now)
            if not iid:
                return Refusal("no_ready_issue", "no ready unclaimed issue available", 404)
        iss = st.issues.get(iid)
        if iss is None:
            known = sorted(st.issues)[-10:]
            hint = f" (known: {', '.join(known)}; run `swarmory read issues`)" if known else " (no issues open yet)"
            return Refusal("not_found", f"unknown issue {iid!r}{hint}", 404)
        if kind in ("a.issues.claim", "a.issues.claim_next"):
            if iss["status"] != "open":
                return Refusal("bad_state", f"issue {iid} is {iss['status']}", 409)
            if st.unmet_count.get(iid, 0) > 0:
                unmet = [d for d in iss["needs"] if st.issues[d]["status"] != "closed"]
                return Refusal("blocked", f"issue {iid} is blocked by {', '.join(unmet)}", 409)
            if iss["assignee"] not in (None, act.by) and not st.is_lease_expired(iss, view.now):
                return Refusal("already_claimed", f"issue {iid} is leased by {iss['assignee']}", 409)
            ttl = float(body.get("lease_seconds") or self.lease_seconds)
            act.result.update(id=iid, title=iss["title"], assignee=act.by, tags=list(iss["tags"]),
                              lease_seconds=ttl, lease_until=view.now + ttl)
        elif kind == "a.issues.release":
            if iss["assignee"] is None or st.is_lease_expired(iss, view.now):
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
        if kind in _READY_KINDS:
            st = self._team(team)
            if kind == "a.issues.open" and any(st.issues[dep]["status"] == "open" for dep in (ev.body.get("needs") or ())):
                return _SILENT
            if kind in ("a.issues.release", "a.issues.reopen") and st.unmet_count.get(ev.body["id"], 0):
                return _SILENT
            eligible = tuple(a for a in agents_in_team(view, team)
                             if view.can_act(a, "issues.claim") or view.can_act(a, "issues.claim_next"))
            return RouteDirective(wake_topics=(), wake_agents=eligible)
        if kind == "a.issues.comment":
            st = self._team(team)
            if iss := st.issues.get(ev.body.get("id", "")):
                team_agents = set(agents_in_team(view, team))
                targets = tuple(sorted({a for a in (iss.get("author"), iss.get("assignee")) if a and a != ev.by and a in team_agents}))
                if targets:
                    return RouteDirective(wake_topics=(), wake_agents=targets)
            return _SILENT
        return None

    def wake_pending(self, ev: Event, view: RunView) -> bool:
        if ev.kind not in _READY_KINDS:
            return True
        ready = self._team(ev.team).ready_set
        if ev.kind == "issues.unblocked":
            return not ready.isdisjoint(ev.body["unblocked"])
        if ev.kind == "issues.lease_expired":
            return any(item["id"] in ready for item in ev.body.get("expired", [ev.body]))
        return (ev.result.get("id") or ev.body.get("id")) in ready

    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]:
        if ev.kind == "a.issues.claim_next" and ev.result:
            return [EmittedEvent("issues.claimed", ev.result, to=ev.by)]
        if ev.kind == "a.issues.close":
            st, iid = self._team(ev.team), ev.body["id"]
            unblocked = sorted(child for child in st.dependents.get(iid, ())
                               if st.unmet_count[child] == 1 and st.issues[child]["status"] == "open")
            if unblocked:
                return [EmittedEvent("issues.unblocked", {"by_issue": iid, "unblocked": unblocked}, to=ev.team)]
        if ev.kind not in ("sys.tick", "op.remove"):
            return []

        out: list[EmittedEvent] = []
        for team, st in sorted(self._teams.items()):
            if ev.team and team != ev.team:
                continue
            ids = st.expired(ev.ts) if ev.kind == "sys.tick" else sorted(st.agent_claims.get(ev.body["agent"], ()))
            if ids:
                expired = [{"id": iid, "previous_assignee": st.issues[iid]["assignee"]} for iid in ids]
                # One wake per team even when an entire queue expires together.
                body = expired[0] if len(expired) == 1 else {"expired": expired}
                out.append(EmittedEvent("issues.lease_expired", body, to=team, team=team))
        return out

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        allowed = set(agent["actions"]) if agent.get("actions") is not None else None
        has = lambda v: allowed is None or v in allowed
        lines = [
            "## Issues",
            "",
            "- Inspect open, claimed, blocked, and closed issues: `swarmory read issues`.",
        ]
        if has("issues.claim") or has("issues.claim_next"):
            lines.append("- Claim overlapping work before editing the same files. Leases renew as you act or finish turns.")
        if has("issues.open"):
            lines.append('- Open: `swarmory act issues.open --title "Short title" --body "Scope and files" [--tags tag1,tag2] [--needs i1] [--priority 10]`')
        if claim_parts := [p for v, p in (("issues.claim", "`swarmory act issues.claim --id i1`"), ("issues.claim_next", "`swarmory act issues.claim_next [--tags tag1]`")) if has(v)]:
            lines.append(f"- Claim: {' or '.join(claim_parts)}. Use result.id and result.lease_until from the receipt.")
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

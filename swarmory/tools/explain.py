"""Event visibility & refusal debugger (`swarmory explain`) using global seq cursors."""
from pathlib import Path
from typing import Any

from swarmory.core import teams_of
from swarmory.reader import iter_sqlite_events, read_event_topics


def explain_event(run_dir: Path, agent: str, seq: int | None = None) -> dict[str, Any]:
    """Explain why `agent` saw, missed, or was refused on event `seq` (or all routed events if `seq` is None)."""
    run = Path(run_dir).resolve()
    events, _ = iter_sqlite_events(run)
    topics_by_seq = read_event_topics(run)
    agent_team: dict[str, tuple[str, ...]] = {}
    cursors: list[tuple[int, int, str]] = []
    refusals: list[dict[str, Any]] = []

    for ev in events:
        k, b, m = ev.kind, ev.body, ev.meta
        if k == "sys.boot":
            for a in b.get("agents") or ():
                agent_team[a["name"]] = teams_of(a)
        elif k == "op.add":
            agent_team[b["agent"]["name"]] = teams_of(b["agent"])
        elif k == "sys.refusal" and (b.get("agent") == agent or ev.to == agent):
            refusals.append({"seq": ev.seq, "action": b.get("action"), "kind": b.get("kind"), "text": b.get("text")})
        elif k == "sys.deliver" and b.get("agent") == agent:
            cursors.append((ev.seq, int(b.get("cursor", 0)), "sys.deliver"))
        if (ev.by == agent or (k == "sys.turn.end" and b.get("agent") == agent)) and "seen_cursor" in m:
            try:
                cursors.append((ev.seq, int(m["seen_cursor"]), k))
            except (TypeError, ValueError):
                pass

    mine = agent_team.get(agent, ("default",))
    all_teams = sorted(set().union(*agent_team.values()) or {"default"})
    my_topics = {"all", *(f"team:{t}" for t in mine), f"agent:{agent}"}
    seen_up_to = max((c for _, c, _ in cursors), default=0)

    out: list[dict[str, Any]] = []
    for ev in events:
        if seq is not None and ev.seq != seq:
            continue
        ev_topics = topics_by_seq.get(ev.seq, [])
        if seq is None and not ev_topics:
            continue
        matched = [t for t in ev_topics if t in my_topics]
        first_seen = None
        if not ev_topics:
            verdict, reason = "internal", "internal or not routed"
        elif not matched:
            verdict, reason = "hidden", f"routed only to {ev_topics}"
        else:
            first_seen = next(({"at_seq": a, "seen_cursor": c, "via": src} for a, c, src in cursors if a >= ev.seq and c >= ev.seq), None)
            if first_seen is not None:
                verdict, reason = "seen", f"confirmed by seen_cursor={first_seen['seen_cursor']} at seq {first_seen['at_seq']}"
            elif seen_up_to > 0:
                verdict, reason = "unread", f"seq={ev.seq} > seen_up_to={seen_up_to}"
            else:
                verdict, reason = "unread", f"routed to {matched} at seq={ev.seq} (no delivery checkpoint yet)"
        out.append({
            "seq": ev.seq, "tick": ev.tick, "by": ev.by, "kind": ev.kind, "to": ev.to,
            "verdict": verdict, "matched_topics": matched,
            "first_seen": first_seen, "reason": reason,
        })

    return {
        "run": run.name, "agent": agent, "team": mine[0], "teams": all_teams,
        "seen_up_to": seen_up_to, "checkpoints": len(cursors), "refusals": refusals, "events": out,
    }

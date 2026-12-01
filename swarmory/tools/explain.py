"""Event visibility & refusal debugger (`swarmory explain`) using seen_cursor checkpoints."""
from pathlib import Path
from typing import Any

from swarmory.reader import is_isolated, iter_sqlite_events, load_run_config, read_event_topics


def explain_event(run_dir: Path, agent: str, seq: int | None = None) -> dict[str, Any]:
    """Explain why `agent` saw, missed, or was refused on event `seq` (or all routed events if `seq` is None)."""
    run = Path(run_dir).resolve()
    cfg = load_run_config(run)
    events, _ = iter_sqlite_events(run)
    topics_by_seq = read_event_topics(run)
    agent_team: dict[str, str] = {}
    cursors: list[tuple[int, int, str]] = []
    refusals: list[dict[str, Any]] = []

    for ev in events:
        k, b, m = ev.kind, ev.body, ev.meta
        if k == "sys.boot":
            for a in b.get("agents") or ():
                agent_team[a["name"]] = a.get("team", "default")
        elif k == "op.add":
            agent_team[b["agent"]["name"]] = b["agent"].get("team", "default")
        elif k == "sys.refusal" and (b.get("agent") == agent or ev.to == agent):
            refusals.append({"seq": ev.seq, "action": b.get("action"), "kind": b.get("kind"), "text": b.get("text")})
        elif k == "sys.deliver" and b.get("agent") == agent:
            cursors.append((ev.seq, int(b.get("cursor", 0)), "sys.deliver"))
        if (ev.by == agent or (k == "sys.turn.end" and b.get("agent") == agent)) and "seen_cursor" in m:
            try:
                cursors.append((ev.seq, int(m["seen_cursor"]), k))
            except (TypeError, ValueError):
                pass

    team = agent_team.get(agent, "default")
    all_teams = sorted(set(agent_team.values()) or {"default"})
    all_topics = {t for ts in topics_by_seq.values() for t, _ in ts}
    if cfg:
        isolated = is_isolated(cfg)
    else:
        team_topics = {t for t in all_topics if t.startswith("team:")}
        isolated = len(team_topics) > 1 and "all" not in all_topics
    my_topics = {f"team:{team}", f"agent:{agent}"} | (set() if isolated else {"all"})
    seen_up_to = max((c for _, c, _ in cursors), default=0)

    out: list[dict[str, Any]] = []
    for ev in events:
        if seq is not None and ev.seq != seq:
            continue
        ev_topics = topics_by_seq.get(ev.seq, [])
        if seq is None and not ev_topics:
            continue
        matched = [(t, v) for t, v in ev_topics if t in my_topics]
        first_seen = None
        if not ev_topics:
            verdict, tseq, reason = "internal", None, "internal or not routed"
        elif not matched:
            verdict, tseq, reason = "hidden", None, f"routed only to {[t for t, _ in ev_topics]}"
        else:
            tseq = min(v for _, v in matched)
            first_seen = next(({"at_seq": a, "seen_cursor": c, "via": src} for a, c, src in cursors if a >= ev.seq and c >= tseq), None)
            if first_seen is not None:
                verdict, reason = "seen", f"confirmed by seen_cursor={first_seen['seen_cursor']} at seq {first_seen['at_seq']}"
            elif seen_up_to > 0:
                verdict, reason = "unread", f"team_seq={tseq} > seen_up_to={seen_up_to}"
            else:
                verdict, reason = "unread", f"routed to {[t for t, _ in matched]} at team_seq={tseq} (no delivery checkpoint yet)"
        out.append({
            "seq": ev.seq, "tick": ev.tick, "by": ev.by, "kind": ev.kind, "to": ev.to,
            "verdict": verdict, "team_seq": tseq, "matched_topics": [t for t, _ in matched],
            "first_seen": first_seen, "reason": reason,
        })

    return {
        "run": run.name, "agent": agent, "team": team, "teams": all_teams, "isolated": isolated,
        "seen_up_to": seen_up_to, "checkpoints": len(cursors), "refusals": refusals, "events": out,
    }

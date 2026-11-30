"""Causal visibility & refusal debugger (`swarmory why`) using O(1) seen_cursor watermarks."""
from pathlib import Path
from typing import Any

from swarmory.reader import iter_sqlite_events, load_run_config, read_event_topics


def why_event(run_dir: Path, seat: str, seq: int | None = None) -> dict[str, Any]:
    """Explain why `seat` saw, missed, or was refused on event `seq` (or all routed events if `seq` is None)."""
    run = Path(run_dir).resolve()
    cfg = load_run_config(run)
    events, _ = iter_sqlite_events(run)
    topics_by_seq = read_event_topics(run)
    seat_group: dict[str, str] = {}
    cursors: list[tuple[int, int, str]] = []
    refusals: list[dict[str, Any]] = []

    for ev in events:
        k, b, m = ev.kind, ev.body, ev.meta
        if k == "sys.boot":
            for s in b.get("seats") or ():
                seat_group[s["name"]] = s.get("group", "all")
        elif k == "op.add":
            seat_group[b["seat"]["name"]] = b["seat"].get("group", "all")
        elif k == "sys.refusal" and (b.get("seat") == seat or ev.to == seat):
            refusals.append({"seq": ev.seq, "action": b.get("action"), "kind": b.get("kind"), "text": b.get("text")})
        elif k == "sys.deliver" and b.get("seat") == seat:
            cursors.append((ev.seq, int(b.get("cursor", 0)), "sys.deliver"))
        if (ev.by == seat or (k == "sys.turn.end" and b.get("seat") == seat)) and "seen_cursor" in m:
            try:
                cursors.append((ev.seq, int(m["seen_cursor"]), k))
            except (TypeError, ValueError):
                pass

    grp = seat_group.get(seat, "all")
    all_groups = sorted(set(seat_group.values()) or {"all"})
    all_topics = {t for ts in topics_by_seq.values() for t, _ in ts}
    ext_uses = {e.get("use") for e in (cfg.get("extension") or []) if isinstance(e, dict)}
    if cfg:
        embargoed = bool(cfg.get("embargo")) or ("embargo" in ext_uses)
    else:
        group_topics = {t for t in all_topics if t.startswith("group:")}
        embargoed = len(group_topics) > 1 and "all" not in all_topics
    my_topics = {f"group:{grp}", f"seat:{seat}"} | (set() if embargoed else {"all"})
    max_seen = max((c for _, c, _ in cursors), default=0)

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
            verdict, vseq, reason = "not_routed", None, "internal or dropped by route()"
        elif not matched:
            verdict, vseq, reason = "hidden_by_topic", None, f"routed only to {[t for t, _ in ev_topics]}"
        else:
            vseq = min(v for _, v in matched)
            first_seen = next(({"at_seq": a, "seen_cursor": c, "via": src} for a, c, src in cursors if c >= vseq), None)
            if first_seen is not None:
                verdict, reason = "seen", f"proven by watermark seen_cursor={first_seen['seen_cursor']} at seq {first_seen['at_seq']}"
            elif max_seen > 0:
                verdict, reason = "unseen_yet", f"visible_seq={vseq} > max_seen_cursor={max_seen}"
            else:
                verdict, reason = "visible_unconfirmed", f"routed to {[t for t, _ in matched]} at visible_seq={vseq}"
        out.append({
            "seq": ev.seq, "tick": ev.tick, "by": ev.by, "kind": ev.kind, "to": ev.to,
            "verdict": verdict, "visible_seq": vseq, "matched_topics": [t for t, _ in matched],
            "first_seen": first_seen, "reason": reason,
        })

    return {
        "run": run.name, "seat": seat, "group": grp, "groups": all_groups, "embargo": embargoed,
        "max_seen_cursor": max_seen, "watermarks": len(cursors), "refusals": refusals, "events": out,
    }

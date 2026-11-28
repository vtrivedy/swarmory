"""Causal visibility & refusal debugger (`swarmory why`) using O(1) seen_cursor watermarks."""
import json
from pathlib import Path
import sqlite3
from typing import Any


def _load_db_state(run_dir: Path) -> tuple[list[dict[str, Any]], dict[int, list[tuple[str, int]]]]:
    db = Path(run_dir) / "events.sqlite"
    if not db.is_file():
        raise FileNotFoundError(f"missing {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        events = [
            {
                "seq": r[0], "ts": r[1], "tick": r[2], "by": r[3], "kind": r[4], "key": r[5],
                "on": r[6], "to": r[7], "group": r[8], "body": json.loads(r[9]), "meta": json.loads(r[10]),
            }
            for r in conn.execute(
                "SELECT seq,ts,tick,by,kind,key,on_seq,to_seat,group_name,body_json,meta_json FROM events ORDER BY seq ASC"
            )
        ]
        topics_by_seq: dict[int, list[tuple[str, int]]] = {}
        for topic, vseq, eseq in conn.execute("SELECT topic, visible_seq, event_seq FROM event_topics"):
            topics_by_seq.setdefault(int(eseq), []).append((str(topic), int(vseq)))
        return events, topics_by_seq
    finally:
        conn.close()


def why_event(run_dir: Path, seat: str, seq: int | None = None) -> dict[str, Any]:
    """Explain why `seat` saw, missed, or was refused on event `seq` (or all routed events if `seq` is None)."""
    run = Path(run_dir).resolve()
    events, topics_by_seq = _load_db_state(run)
    seat_group: dict[str, str] = {}
    embargoed = False
    cursors: list[tuple[int, int, str]] = []  # (at_seq, seen_cursor, source_kind)
    refusals: list[dict[str, Any]] = []
    for ev in events:
        k, b, m = ev["kind"], ev["body"], ev["meta"]
        if k == "sys.boot":
            for s in b.get("seats") or ():
                seat_group[s["name"]] = s.get("group", "all")
        elif k == "op.add":
            s = b["seat"]
            seat_group[s["name"]] = s.get("group", "all")
        elif k == "sys.refusal" and (b.get("seat") == seat or ev["to"] == seat):
            refusals.append({"seq": ev["seq"], "verb": b.get("verb"), "kind": b.get("kind"), "text": b.get("text")})
        elif k == "sys.deliver" and b.get("seat") == seat:
            cursors.append((ev["seq"], int(b.get("cursor", 0)), "sys.deliver"))
        if (ev["by"] == seat or (k == "sys.turn.end" and b.get("seat") == seat)) and "seen_cursor" in m:
            try:
                cursors.append((ev["seq"], int(m["seen_cursor"]), k))
            except (TypeError, ValueError):
                pass

    grp = seat_group.get(seat, "all")
    all_topics = {t for ts in topics_by_seq.values() for t, _ in ts}
    if all_topics and "all" not in all_topics and any(t.startswith("group:") for t in all_topics):
        embargoed = True
    my_topics = {f"group:{grp}", f"seat:{seat}"} | (set() if embargoed else {"all"})
    max_seen = max((c for _, c, _ in cursors), default=0)

    out: list[dict[str, Any]] = []
    for ev in events:
        if seq is not None and ev["seq"] != seq:
            continue
        ev_topics = topics_by_seq.get(ev["seq"], [])
        if seq is None and not ev_topics:
            continue
        matched = [(t, v) for t, v in ev_topics if t in my_topics]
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
                "seq": ev["seq"], "tick": ev["tick"], "by": ev["by"], "kind": ev["kind"], "to": ev["to"],
                "verdict": verdict, "visible_seq": vseq, "matched_topics": [t for t, _ in matched],
                "first_seen": first_seen, "reason": reason,
            })
            continue
        out.append({
            "seq": ev["seq"], "tick": ev["tick"], "by": ev["by"], "kind": ev["kind"], "to": ev["to"],
            "verdict": verdict, "visible_seq": vseq, "matched_topics": [], "first_seen": None, "reason": reason,
        })

    return {
        "run": run.name,
        "seat": seat,
        "group": grp,
        "max_seen_cursor": max_seen,
        "watermarks": len(cursors),
        "refusals": refusals,
        "events": out,
    }

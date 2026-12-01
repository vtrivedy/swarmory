"""Unified read-only SQLite event reader & offline state folder shared by CLI, Viewer, and Tools."""
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
import urllib.request

from swarmory.client import read_live_meta
from swarmory.core.event_log import Event


def _fetch_live_events(run_dir: Path, *, after: int = 0, limit: int | None = None) -> tuple[list[Event], int]:
    """Fetch events from a live remote server described by `live.json` (e.g. Modal run before final export)."""
    meta = read_live_meta(run_dir)
    base = str(meta.get("url") or meta.get("server_url") or "").rstrip("/")
    tok = str(meta.get("view_token") or meta.get("op_token") or "")
    if not base or not tok:
        raise FileNotFoundError(f"live.json in {run_dir} missing url or view_token")
    hdrs = {"Authorization": f"Bearer {tok}"}
    out: list[Event] = []
    cursor, last = int(after), int(after)
    while True:
        page_sz = 1000 if limit is None else min(1000, max(1, int(limit) - len(out)))
        req = urllib.request.Request(f"{base}/api/events?after={cursor}&limit={page_sz}", headers=hdrs)
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        batch = data.get("events") or []
        last = max(last, int(data.get("last_seq") or 0))
        for raw in batch:
            seq = int(raw["seq"])
            out.append(Event(
                seq=seq, ts=float(raw.get("ts") or 0.0), tick=int(raw.get("tick") or 0),
                by=str(raw.get("by") or ""), kind=str(raw.get("kind") or ""), key=raw.get("key"),
                on=raw.get("on"), to=raw.get("to"), group=raw.get("group"),
                body=dict(raw.get("body") or {}), meta=dict(raw.get("meta") or {}),
            ))
            cursor = max(cursor, seq)
        if not batch or cursor >= last or (limit is not None and len(out) >= int(limit)):
            break
    return out, last


def load_run_config(run_dir: Path) -> dict[str, Any]:
    if (f := Path(run_dir) / "config.json").is_file():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {}


def has_event_source(run_dir: Path) -> bool:
    """True when `run_dir` has a local `events.sqlite` or a `live.json` remote pointer."""
    run = Path(run_dir)
    return (run / "events.sqlite").is_file() or (run / "live.json").is_file()


def is_embargoed(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("embargo")) or any(
        isinstance(e, dict) and e.get("use") == "embargo" for e in (cfg.get("extension") or ())
    )


def effective_seat_state(info: dict[str, Any], now: float) -> tuple[str, float]:
    """Compute live/offline `(state, paused_wait_s)` for a folded seat record."""
    wait = max(0.0, float(info.get("paused_until") or 0.0) - now)
    state = "paused" if (wait > 0.0 and info["state"] != "removed") else info["state"]
    return state, round(wait, 1)


def connect_sqlite_ro(db: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open SQLite read-only, falling back to `immutable=1` when the parent directory is read-only (WAL -shm)."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, check_same_thread=check_same_thread)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn.close()
        return sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, check_same_thread=check_same_thread)


def iter_sqlite_events(run_dir: Path, *, after: int = 0, limit: int | None = None) -> tuple[list[Event], int]:
    run = Path(run_dir)
    db = run / "events.sqlite"
    if not db.is_file():
        if (run / "live.json").is_file():
            return _fetch_live_events(run, after=after, limit=limit)
        raise FileNotFoundError(f"missing {db}")
    conn = connect_sqlite_ro(db)
    try:
        sql = "SELECT seq,ts,tick,by,kind,key,on_seq,to_seat,group_name,body_json,meta_json FROM events WHERE seq>? ORDER BY seq ASC" + ("" if limit is None else " LIMIT ?")
        rows = conn.execute(sql, (int(after),) if limit is None else (int(after), int(limit))).fetchall()
        last = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
    finally:
        conn.close()
    return [Event(*r[:9], json.loads(r[9]), json.loads(r[10])) for r in rows], last


def read_event_topics(run_dir: Path) -> dict[int, list[tuple[str, int]]]:
    db = Path(run_dir) / "events.sqlite"
    if not db.is_file():
        raise FileNotFoundError(f"missing {db}")
    out: dict[int, list[tuple[str, int]]] = {}
    conn = connect_sqlite_ro(db)
    try:
        for topic, vseq, eseq in conn.execute("SELECT topic, visible_seq, event_seq FROM event_topics"):
            out.setdefault(int(eseq), []).append((str(topic), int(vseq)))
    finally:
        conn.close()
    return out


class _OfflineRunView:
    """Minimal read-only RunView adapter for offline extension `.snapshot()` calls."""

    viewer_seat: str | None = None
    viewer_group: str | None = None

    def __init__(self, seats: dict[str, dict[str, Any]], groups: set[str], *, now: float, embargoed: bool, heartbeats: dict[str, float], exts: dict[str, Any]) -> None:
        self._seats, self.seats, self.groups = seats, tuple(sorted(seats)), tuple(sorted(groups))
        self.now, self.is_embargoed, self._heartbeats, self._exts = now, embargoed, heartbeats, exts

    def group(self, seat: str) -> str: return str(self._seats[seat].get("group", "all"))
    def last_heartbeat(self, seat: str) -> float | None: return self._heartbeats.get(seat)
    def has_ext(self, name: str) -> bool: return name in self._exts
    def ext(self, name: str) -> Any: return self._exts.get(name)


def fold_run_state(run_dir: Path, *, max_usd: float | None = None) -> dict[str, Any]:
    """Single offline replay pass producing seats, spend, main_pulse, channels, issues, pages, and scores."""
    from swarmory.extensions.channels import ChannelsExtension
    from swarmory.extensions.issues import IssuesExtension
    from swarmory.extensions.pages import PagesExtension

    run = Path(run_dir).resolve()
    cfg = load_run_config(run)
    events, last_seq = iter_sqlite_events(run)
    ext_cfgs = {e["use"]: e for e in (cfg.get("extension") or ()) if isinstance(e, dict) and e.get("use")}
    ch_cfg, iss_cfg, pages_cfg = ext_cfgs.get("channels", {}), ext_cfgs.get("issues", {}), ext_cfgs.get("pages", {})
    channels_ext = ChannelsExtension(
        history_limit=int(ch_cfg.get("history_limit", 50)),
        general_wakes_all=bool(ch_cfg.get("general_wakes_all", False)),
    )
    issues_ext = IssuesExtension(lease_seconds=float(iss_cfg.get("lease_seconds", 300.0)))
    store_dir = run / "store.git"
    pages_ext = PagesExtension(
        max_pages=int(pages_cfg.get("max_pages", 32)),
        max_page_bytes=int(pages_cfg.get("max_page_bytes", 262144)),
        store_path=store_dir if store_dir.is_dir() else None,
    )
    fold_exts: dict[str, Any] = {"channels": channels_ext, "issues": issues_ext, "pages": pages_ext}
    seats: dict[str, dict[str, Any]] = {}
    groups: set[str] = {g["name"] for g in (cfg.get("groups") or ()) if isinstance(g, dict) and g.get("name")}
    heartbeats: dict[str, float] = {}
    limits: dict[str, dict[str, float]] = {"run": {k: float(v) for k, v in (cfg.get("budget") or {}).items() if isinstance(v, (int, float))}}
    spent, tips = {"usd": 0.0, "tokens": 0, "unpriced": 0}, {}
    tick, ended, end_why, run_id, cid = 0, False, None, cfg.get("run_id") or run.name, cfg.get("cid", "")
    lands = pushes = conflicts = messages = broadcasts = turns = 0
    speakers, scores, best_score, cutoff_seq, last_ts = set(), [], {}, None, None
    target_better = {t["id"]: t.get("better") for t in ((cfg.get("mission") or {}).get("target") or ()) if isinstance(t, dict) and t.get("id")}
    ext_activity: dict[str, dict[str, Any]] = {}
    _BUILTIN_NS = frozenset({"sys", "op", "meter", "channels", "issues", "pages", "git", "git_repo"})

    def _add_seat(s: dict[str, Any], ts: float) -> None:
        grp = s.get("group", "all")
        groups.add(grp)
        seats[s["name"]] = {"name": s["name"], "group": grp, "model": s.get("model", ""), "harness": s.get("harness", ""),
                            "state": "waiting", "turn": 0, "usd": 0.0, "tokens": 0, "unpriced": 0, "paused_until": 0.0, "last_error": None, "last_act_ts": ts}

    def _touch(sn: str, ts: float, *, clear_error: bool = True) -> None:
        seats[sn]["last_act_ts"] = ts
        if clear_error and seats[sn]["paused_until"] <= ts:
            seats[sn]["last_error"] = None

    for ev in events:
        kind, b = ev.kind, ev.body
        tick = max(tick, ev.tick)
        if kind == "meter.charge" and not b.get("aborted"):
            raw_usd = b.get("usd")
            is_unpriced = bool(b.get("unpriced")) or raw_usd is None
            usd_val = 0.0 if raw_usd is None else float(raw_usd)
            nxt = spent["usd"] + usd_val
            if max_usd is not None and nxt > max_usd:
                cutoff_seq = ev.seq
                break
            spent["usd"], toks = round(nxt, 6), int(b.get("tokens") or 0)
            spent["tokens"] += toks
            if is_unpriced:
                spent["unpriced"] += 1
            if (sn := b.get("seat")) in seats:
                seats[sn]["usd"] = round(seats[sn]["usd"] + usd_val, 6)
                seats[sn]["tokens"] += toks
                if is_unpriced:
                    seats[sn]["unpriced"] += 1
                _touch(sn, ev.ts, clear_error=False)
        elif kind == "sys.boot":
            run_id, cid = b.get("run_id") or run_id, b.get("cid") or cid
            groups.update(b.get("groups") or ())
            for s in b.get("seats") or (): _add_seat(s, ev.ts)
        elif kind == "sys.heartbeat":
            if sn := (b.get("seat") or ev.by):
                heartbeats[sn] = ev.ts
        elif kind == "op.add": _add_seat(b["seat"], ev.ts)
        elif kind == "op.remove" and b.get("seat") in seats: seats[b["seat"]]["state"] = "removed"
        elif kind == "op.budget": limits.setdefault(b["node"], {}).update({k: float(v) for k, v in (b.get("limits") or {}).items()})
        elif kind == "sys.turn.end":
            turns += 1
            if (sn := b.get("seat")) in seats:
                seats[sn]["turn"] = max(seats[sn]["turn"], int(b.get("turn", 0)))
                _touch(sn, ev.ts, clear_error=(b.get("status", "ok") == "ok"))
        elif kind == "sys.refusal" and b.get("seat") in seats: seats[b["seat"]]["last_error"] = f"{b.get('kind')}: {b.get('text')}"
        elif kind == "sys.end": ended, end_why = True, b.get("why", "completed")
        elif kind == "meter.pause":
            until, tgt = float(b.get("until_wall") or 0.0), b.get("seat")
            for sn, info in seats.items():
                if tgt is None or sn == tgt:
                    info["paused_until"], info["last_error"] = max(info["paused_until"], until), f"paused ({b.get('reason', 'upstream')})"
        elif kind == "git.push": pushes += 1
        elif kind == "git.landed":
            lands += 1
            if b.get("branch") and b.get("tip"): tips[b["branch"]] = b["tip"]
        elif kind == "git.conflict": conflicts += 1
        elif kind == "a.channels.send":
            messages += 1
            speakers.add(ev.by)
            if ev.by in seats:
                _touch(ev.by, ev.ts)
            if ev.to in (None, "all") and not b.get("to") and b.get("channel", "general") == "general": broadcasts += 1
        elif kind.startswith("a.") and ev.by in seats:
            speakers.add(ev.by)
            _touch(ev.by, ev.ts)
        if kind in ("judge.score", "judge.verdict") and b.get("landed"):
            lands += 1
            if b.get("tip"):
                tips[b.get("line") or b.get("branch") or "main"] = b["tip"]
        if (kind.endswith(".score") or kind == "sys.score") and isinstance(val := b.get("score"), (int, float)) and not isinstance(val, bool):
            tid = str(b.get("target") or kind)
            better = b.get("better") or target_better.get(tid)
            landed = bool(b.get("landed", True))
            scores.append({"seq": ev.seq, "tick": ev.tick, "kind": kind, "target": tid, "score": float(val), "better": better, "by": b.get("by") or b.get("seat") or ev.by, "landed": landed})
            if landed:
                best_score[tid] = float(val) if tid not in best_score else (min if better == "lower" else max)(best_score[tid], float(val))
        # Track custom / extra extension namespaces for offline viewer auto-rendering
        ns = (kind.split(".", 2)[1] if kind.startswith("a.") and "." in kind[2:] else kind.split(".", 1)[0])
        if ns and ns not in _BUILTIN_NS:
            rec = ext_activity.setdefault(ns, {"count": 0, "kinds": {}, "by_seat": {}, "recent": []})
            rec["count"] += 1
            rec["kinds"][kind] = rec["kinds"].get(kind, 0) + 1
            if ev.by in seats:
                rec["by_seat"][ev.by] = rec["by_seat"].get(ev.by, 0) + 1
            rec["recent"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "to": ev.to, "kind": kind, "body": b})
            if len(rec["recent"]) > 50:
                del rec["recent"][:-50]
        last_ts = ev.ts
        for ext in fold_exts.values():
            ext.on_event(ev)

    view = _OfflineRunView(
        seats,
        groups,
        now=last_ts if last_ts is not None else time.time(),
        embargoed=is_embargoed(cfg),
        heartbeats=heartbeats,
        exts=fold_exts,
    )
    sections: dict[str, Any] = {
        "channels": channels_ext.snapshot({}, view),
        "issues": issues_ext.snapshot({}, view),
        "git_repo": {"tips": tips, "total_lands": lands, "total_pushes": pushes, "conflicts": conflicts},
        **ext_activity,
    }
    pages_snap = pages_ext.snapshot({}, view)
    if pages_snap.get("count", 0) > 0:
        sections["pages"] = pages_snap
    return {
        "run_id": run_id, "cid": cid, "tick": tick, "ended": ended, "end_why": end_why, "last_seq": last_seq,
        "embargo": is_embargoed(cfg), "has_git": store_dir.is_dir(),
        "spent": spent, "limits": limits, "budget_usd": limits.get("run", {}).get("usd"), "seats": seats,
        "turns": turns, "messages": messages, "broadcasts": broadcasts, "active_speakers": speakers,
        "scores": scores, "best_score": best_score, "cutoff_seq": cutoff_seq,
        "main_pulse": {"tips": tips, "lands": lands, "pushes": pushes, "conflicts": conflicts},
        "sections": sections,
    }

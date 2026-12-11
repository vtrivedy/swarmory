"""Unified read-only SQLite event reader & offline replay via `Runtime(..., read_only=True)`."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any
import urllib.request

from swarmory.client import read_live_meta
from swarmory.core.event_log import Event
from swarmory.core.runtime import Runtime
from swarmory.registry import get_extensions_registry, load_extension

_CORE_NS = frozenset({"sys", "op", "budget"})


def _event_from_dict(raw: dict[str, Any]) -> Event:
    return Event(
        seq=int(raw["seq"]), ts=float(raw.get("ts") or 0.0), tick=int(raw.get("tick") or 0),
        by=str(raw.get("by") or ""), kind=str(raw.get("kind") or ""), key=raw.get("key") or "",
        on=raw.get("on"), to=raw.get("to"), team=raw.get("team"),
        body=dict(raw.get("body") or {}), meta=dict(raw.get("meta") or {}),
    )


def _read_jsonl_events(jsonl_path: Path, *, after: int = 0, limit: int | None = None) -> tuple[list[Event], int]:
    out: list[Event] = []
    last = 0
    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            ev = _event_from_dict(json.loads(s))
            last = max(last, ev.seq)
            if ev.seq > after and (limit is None or len(out) < int(limit)):
                out.append(ev)
    return out, last


def _fetch_live_events(run_dir: Path, *, after: int = 0, limit: int | None = None) -> tuple[list[Event], int]:
    """Fetch events from a live remote server described by `live.json`."""
    meta = read_live_meta(run_dir)
    base = str(meta.get("server_url") or "").rstrip("/")
    tok = str(meta.get("view_token") or meta.get("op_token") or "")
    if not base or not tok:
        raise FileNotFoundError(f"live.json in {run_dir} missing server_url or view_token")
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
            ev = _event_from_dict(raw)
            out.append(ev)
            cursor = max(cursor, ev.seq)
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


def has_local_events(run_dir: Path) -> bool:
    """True when `run_dir` has a local `events.sqlite` or `events.jsonl` file."""
    run = Path(run_dir)
    return (run / "events.sqlite").is_file() or (run / "events.jsonl").is_file()


def has_event_source(run_dir: Path) -> bool:
    """True when `run_dir` has a local event log or a `live.json` remote pointer."""
    run = Path(run_dir)
    return has_local_events(run) or (run / "live.json").is_file()


def effective_agent_state(info: dict[str, Any], now: float) -> tuple[str, float]:
    """Compute live/offline `(state, paused_wait_s)` for a folded agent record."""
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
        if (jl := run / "events.jsonl").is_file():
            return _read_jsonl_events(jl, after=after, limit=limit)
        if (run / "live.json").is_file():
            return _fetch_live_events(run, after=after, limit=limit)
        raise FileNotFoundError(f"missing {db}")
    conn = connect_sqlite_ro(db)
    try:
        sql = "SELECT seq,ts,tick,by,kind,key,on_seq,to_agent,team,body_json,meta_json FROM events WHERE seq>? ORDER BY seq ASC" + ("" if limit is None else " LIMIT ?")
        rows = conn.execute(sql, (int(after),) if limit is None else (int(after), int(limit))).fetchall()
        last = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
    finally:
        conn.close()
    return [Event(*r[:9], json.loads(r[9]), json.loads(r[10])) for r in rows], last


def read_event_topics(run_dir: Path) -> dict[int, list[str]]:
    """Return `{event_seq: [topic, ...]}` from `event_topics` (works on both 2-col and legacy 3-col schemas)."""
    db = Path(run_dir) / "events.sqlite"
    if not db.is_file():
        raise FileNotFoundError(f"missing {db}")
    out: dict[int, list[str]] = {}
    conn = connect_sqlite_ro(db)
    try:
        for topic, eseq in conn.execute("SELECT topic, event_seq FROM event_topics ORDER BY event_seq ASC, topic ASC"):
            out.setdefault(int(eseq), []).append(str(topic))
    finally:
        conn.close()
    return out


def _event_ns(kind: str) -> str:
    return kind.split(".", 2)[1] if kind.startswith("a.") and "." in kind[2:] else kind.split(".", 1)[0]


def _load_offline_extensions(
    run: Path,
    cfg: dict[str, Any],
    events: list[Event],
    *,
    trust_extensions: bool,
) -> list[Any]:
    reg = get_extensions_registry()
    entries = list(cfg.get("extension") or ())
    loaded: list[Any] = []
    loaded_names: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("use"):
            continue
        try:
            inst, _ = load_extension(entry, base_dir=run, registry=reg, trust_external=trust_extensions)
        except (PermissionError, KeyError, FileNotFoundError, ImportError, ValueError, TypeError):
            continue
        ename = getattr(inst, "name", "")
        if ename and ename not in loaded_names:
            loaded.append(inst)
            loaded_names.add(ename)

    # If no config.json listed extensions, infer built-in extensions present in the log (respecting needs).
    if not entries:
        seen_ns = {_event_ns(ev.kind) for ev in events}
        to_add = [ns for ns in ("channels", "issues", "git", "verify", "review") if ns in seen_ns and ns in reg and ns not in loaded_names]
        # Include dependencies (e.g. verify/review need git)
        for ns in list(to_add):
            for dep in getattr(reg[ns], "needs", ()) or ():
                if dep in reg and dep not in loaded_names and dep not in to_add:
                    to_add.append(dep)
        for ns in to_add:
            try:
                inst, _ = load_extension({"use": ns}, base_dir=run, registry=reg, trust_external=False)
                loaded.append(inst)
                loaded_names.add(inst.name)
            except Exception:
                pass
    return loaded


def fold_run_state(
    run_dir: Path,
    *,
    max_usd: float | None = None,
    trust_extensions: bool = False,
) -> dict[str, Any]:
    """Unified offline replay via `Runtime(..., read_only=True)` + `load_extensions` (with untrusted fallback)."""
    run = Path(run_dir).resolve()
    cfg = load_run_config(run)
    has_db = (run / "events.sqlite").is_file()
    events, last_seq = iter_sqlite_events(run)
    exts = _load_offline_extensions(run, cfg, events, trust_extensions=trust_extensions)

    # Filter out any extension whose `needs` couldn't be satisfied (e.g. untrusted dep).
    avail = {getattr(e, "name", "") for e in exts}
    valid_exts = [e for e in exts if all(dep in avail for dep in (getattr(e, "needs", ()) or ()))]

    rt = Runtime(
        run,
        cfg,
        extensions=valid_exts,
        read_only=True,
        max_usd=max_usd,
        events=(None if has_db else events),
    )
    try:
        loaded_names = set(rt.exts.by_name)
        cutoff = rt.cutoff_seq
        replayed = [ev for ev in events if cutoff is None or ev.seq < cutoff]

        # Summarize generic metrics (communication, scores, errors, untrusted extension namespaces)
        agents_out: dict[str, dict[str, Any]] = {}
        for aname, info in rt.agents.items():
            agents_out[aname] = {
                "name": aname,
                "team": info.get("team", "default"),
                "model": info.get("model", ""),
                "harness": info.get("harness", ""),
                "state": rt.agent_states.get(aname, "waiting"),
                "turn": rt.turns.get(aname, 0),
                "usd": rt.budgets.spent_of(f"agent/{aname}", "usd"),
                "tokens": int(rt.budgets.spent_of(f"agent/{aname}", "tokens")),
                "unpriced": int(rt.budgets.unpriced.get(f"agent/{aname}", 0)),
                "paused_until": float(max(rt.budgets.pauses.get(None, 0.0), rt.budgets.pauses.get(aname, 0.0))),
                "last_error": None,
                "last_act_ts": rt.started_at,
            }

        tips: dict[str, str] = {}
        lands = pushes = conflicts = messages = broadcasts = turns = 0
        speakers: set[str] = set()
        scores: list[dict[str, Any]] = []
        best_score: dict[str, float] = {}
        ext_activity: dict[str, dict[str, Any]] = {}
        run_id = cfg.get("run_id") or run.name
        config_hash = cfg.get("config_hash", "")

        for ev in replayed:
            kind, b = ev.kind, ev.body
            if kind == "sys.boot":
                run_id = b.get("run_id") or run_id
                config_hash = b.get("config_hash") or config_hash
            elif kind == "sys.turn.end":
                turns += 1
                if (an := b.get("agent")) in agents_out:
                    agents_out[an]["last_act_ts"] = ev.ts
                    if b.get("status", "ok") == "ok" and agents_out[an]["paused_until"] <= ev.ts:
                        agents_out[an]["last_error"] = None
            elif kind == "sys.refusal" and b.get("agent") in agents_out:
                agents_out[b["agent"]]["last_error"] = f"{b.get('kind')}: {b.get('text')}"
            elif kind == "budget.pause":
                tgt = b.get("agent")
                err_txt = f"paused ({b.get('reason', 'upstream')})"
                for an, ainfo in agents_out.items():
                    if tgt is None or an == tgt:
                        ainfo["last_error"] = err_txt
            elif kind == "budget.charge" and not b.get("aborted") and (an := b.get("agent")) in agents_out:
                agents_out[an]["last_act_ts"] = ev.ts
            elif kind == "git.push":
                pushes += 1
            elif kind == "git.landed":
                lands += 1
                if b.get("branch") and b.get("tip"):
                    tips[b["branch"]] = b["tip"]
            elif kind == "git.conflict":
                conflicts += 1
            elif kind == "a.channels.send":
                messages += 1
                speakers.add(ev.by)
                if ev.by in agents_out:
                    agents_out[ev.by]["last_act_ts"] = ev.ts
                if ev.to in (None, "all") and not b.get("to") and b.get("channel", "general") == "general":
                    broadcasts += 1
            elif kind.startswith("a.") and ev.by in agents_out:
                speakers.add(ev.by)
                agents_out[ev.by]["last_act_ts"] = ev.ts

            if kind.endswith(".score") and isinstance(val := b.get("score"), (int, float)) and not isinstance(val, bool):
                tid = str(b.get("target") or kind)
                better = b.get("better")
                landed = bool(b.get("landed", True))
                is_final = bool(b.get("final", False))
                scores.append({
                    "seq": ev.seq, "tick": ev.tick, "kind": kind, "target": tid, "score": float(val),
                    "better": better, "by": b.get("by") or b.get("agent") or ev.by,
                    "team": ev.team, "branch": b.get("branch"), "landed": landed, "final": is_final,
                })
                if landed or is_final:
                    best_score[tid] = float(val) if tid not in best_score else (min if better == "lower" else max)(best_score[tid], float(val))

            ns = _event_ns(kind)
            if ns and ns not in _CORE_NS and ns not in loaded_names:
                rec = ext_activity.setdefault(ns, {"count": 0, "kinds": {}, "by_agent": {}, "recent": []})
                rec["count"] += 1
                rec["kinds"][kind] = rec["kinds"].get(kind, 0) + 1
                if ev.by in agents_out:
                    rec["by_agent"][ev.by] = rec["by_agent"].get(ev.by, 0) + 1
                rec["recent"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "to": ev.to, "kind": kind, "body": b})
                if len(rec["recent"]) > 50:
                    del rec["recent"][:-50]

        view = rt.view(now=rt.last_event_ts if rt.last_event_ts is not None else time.time())
        sections: dict[str, Any] = {}
        for ext in rt.exts.list:
            if (fn := getattr(ext, "read_state", None)) and (snap := fn({}, view)):
                sections[ext.name] = snap
        sections.update(ext_activity)
        if "git" not in sections and (tips or lands or pushes or conflicts):
            sections["git"] = {"tips": tips, "total_lands": lands, "total_pushes": pushes, "conflicts": conflicts}

        spent = {
            "usd": rt.budgets.spent_of("run", "usd"),
            "tokens": int(rt.budgets.spent_of("run", "tokens")),
            "unpriced": int(rt.budgets.unpriced.get("run", 0)),
        }
        limits = {k: dict(v) for k, v in rt.budgets.limits.items()}
        return {
            "run_id": run_id,
            "config_hash": config_hash,
            "tick": rt.tick,
            "ended": rt.ended,
            "end_reason": rt.end_reason,
            "last_seq": last_seq,
            "isolated": rt.isolated,
            "has_git": (run / "store.git").is_dir(),
            "spent": spent,
            "limits": limits,
            "budget_usd": limits.get("run", {}).get("usd"),
            "agents": agents_out,
            "turns": turns,
            "messages": messages,
            "broadcasts": broadcasts,
            "active_speakers": speakers,
            "scores": scores,
            "best_score": best_score,
            "cutoff_seq": cutoff,
            "git_summary": {"tips": tips, "lands": lands, "pushes": pushes, "conflicts": conflicts},
            "sections": sections,
        }
    finally:
        rt.close()

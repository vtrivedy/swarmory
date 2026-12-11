"""Unified read-only SQLite event reader & offline state folder shared by CLI, Viewer, and Tools."""
import contextlib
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
            seq = int(raw["seq"])
            out.append(Event(
                seq=seq, ts=float(raw.get("ts") or 0.0), tick=int(raw.get("tick") or 0),
                by=str(raw.get("by") or ""), kind=str(raw.get("kind") or ""), key=raw.get("key"),
                on=raw.get("on"), to=raw.get("to"), team=raw.get("team"),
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


def is_isolated(cfg: dict[str, Any]) -> bool:
    return bool(cfg.get("isolate")) or any(
        isinstance(e, dict) and e.get("use") == "isolate" for e in (cfg.get("extension") or ())
    )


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


def read_event_topics(run_dir: Path) -> dict[int, list[tuple[str, int]]]:
    db = Path(run_dir) / "events.sqlite"
    if not db.is_file():
        raise FileNotFoundError(f"missing {db}")
    out: dict[int, list[tuple[str, int]]] = {}
    conn = connect_sqlite_ro(db)
    try:
        for topic, tseq, eseq in conn.execute("SELECT topic, team_seq, event_seq FROM event_topics"):
            out.setdefault(int(eseq), []).append((str(topic), int(tseq)))
    finally:
        conn.close()
    return out


class _OfflineRunView:
    """Minimal read-only RunView adapter for offline extension `.read_state()` calls."""

    viewer_agent: str | None = None
    viewer_team: str | None = None

    def __init__(self, agents: dict[str, dict[str, Any]], teams: set[str], *, now: float, isolated: bool, heartbeats: dict[str, float], exts: dict[str, Any], folder: Path | None = None) -> None:
        self._agents, self.agents, self.teams = agents, tuple(sorted(agents)), tuple(sorted(teams))
        self.now, self.is_isolated, self._heartbeats, self._exts = now, isolated, heartbeats, exts
        self.folder = folder
        self.ext_names: tuple[str, ...] = tuple(exts.keys())

    def team(self, agent: str) -> str: return str(self._agents[agent].get("team", "default"))
    def agent_role(self, agent: str) -> str: return str((self._agents.get(agent) or {}).get("role") or "")
    def last_heartbeat(self, agent: str) -> float | None: return self._heartbeats.get(agent)
    def has_ext(self, name: str) -> bool: return name in self._exts
    def ext(self, name: str) -> Any: return self._exts.get(name)
    def locked(self) -> Any: return contextlib.nullcontext()


def fold_run_state(run_dir: Path, *, max_usd: float | None = None) -> dict[str, Any]:
    """Single offline replay pass producing agents, spend, git_summary, channels, issues, ui, and scores."""
    from swarmory.extensions.channels import ChannelsExtension
    from swarmory.extensions.fork_flush import ForkFlushExtension
    from swarmory.extensions.issues import IssuesExtension
    from swarmory.extensions.ui import UIExtension
    from swarmory.extensions.verify import VerifyExtension

    run = Path(run_dir).resolve()
    cfg = load_run_config(run)
    events, last_seq = iter_sqlite_events(run)
    ext_cfgs = {e["use"]: e for e in (cfg.get("extension") or ()) if isinstance(e, dict) and e.get("use")}
    ch_cfg, iss_cfg, ui_cfg, ff_cfg, ver_cfg = (
        ext_cfgs.get("channels", {}), ext_cfgs.get("issues", {}), ext_cfgs.get("ui", {}),
        ext_cfgs.get("fork_flush"), ext_cfgs.get("verify"),
    )
    channels_ext = ChannelsExtension(
        history_limit=int(ch_cfg.get("history_limit", 50)),
        general_wakes_all=bool(ch_cfg.get("general_wakes_all", False)),
        allow_dms=bool(ch_cfg.get("allow_dms", False)),
    )
    issues_ext = IssuesExtension(lease_seconds=float(iss_cfg.get("lease_seconds", 300.0)))
    store_dir = run / "store.git"
    ui_ext = UIExtension(
        max_interfaces=int(ui_cfg.get("max_interfaces", 32)),
        max_facts=int(ui_cfg.get("max_facts", 128)),
        max_bytes=int(ui_cfg.get("max_bytes", 262144)),
        store_path=store_dir if store_dir.is_dir() else None,
    )
    fold_exts: dict[str, Any] = {"channels": channels_ext, "issues": issues_ext, "ui": ui_ext}
    ver_kw = {k: v for k, v in (ver_cfg or {}).items() if k in ("live_feedback", "metric", "better", "min_improvement", "task_name")}
    verify_ext = VerifyExtension(**ver_kw)
    fold_exts["verify"] = verify_ext
    ff_ext: ForkFlushExtension | None = None
    if ff_cfg is not None:
        ff_kw = {k: v for k, v in ff_cfg.items() if k in ("triggers", "branch_frac", "fanout_frac", "fork", "flush", "selector", "judge_model", "rubric", "trunk")}
        ff_ext = ForkFlushExtension(**ff_kw)
        fold_exts["fork_flush"] = ff_ext
    extra_replay_exts: list[Any] = []
    from swarmory.extensions import BUILTIN_EXTENSIONS
    from swarmory.registry import instantiate_builtin_extension
    for ename, ecfg in ext_cfgs.items():
        if ename in fold_exts:
            continue
        cls = BUILTIN_EXTENSIONS.get(ename)
        if cls is not None and getattr(cls, "offline_replay", False):
            inst = instantiate_builtin_extension(cls, ecfg, store_path=store_dir if store_dir.is_dir() else None)
            fold_exts[ename] = inst
            extra_replay_exts.append(inst)
    agents: dict[str, dict[str, Any]] = {}
    teams: set[str] = {t["name"] for t in (cfg.get("teams") or ()) if isinstance(t, dict) and t.get("name")}
    heartbeats: dict[str, float] = {}
    limits: dict[str, dict[str, float]] = {"run": {k: float(v) for k, v in (cfg.get("budget") or {}).items() if isinstance(v, (int, float))}}
    spent, tips = {"usd": 0.0, "tokens": 0, "unpriced": 0}, {}
    token_usage = {"input": 0, "cached": 0, "written": 0, "written_1h": 0, "output": 0}
    tick, ended, end_reason, run_id, config_hash = 0, False, None, cfg.get("run_id") or run.name, cfg.get("config_hash", "")
    lands = pushes = conflicts = messages = broadcasts = turns = 0
    speakers, scores, best_score, cutoff_seq, last_ts = set(), [], {}, None, None
    ext_activity: dict[str, dict[str, Any]] = {}
    _BUILTIN_NS = frozenset({"sys", "op", "budget", "channels", "issues", "ui", "git", "verify"})

    def _add_agent(a: dict[str, Any], ts: float) -> None:
        tm = a.get("team", "default")
        teams.add(tm)
        agents[a["name"]] = {"name": a["name"], "team": tm, "role": a.get("role"), "model": a.get("model", ""), "harness": a.get("harness", ""),
                             "state": "waiting", "turn": 0, "usd": 0.0, "tokens": 0, "unpriced": 0, "paused_until": 0.0, "last_error": None, "last_act_ts": ts}

    def _touch(an: str, ts: float, *, clear_error: bool = True) -> None:
        agents[an]["last_act_ts"] = ts
        if clear_error and agents[an]["paused_until"] <= ts:
            agents[an]["last_error"] = None

    for ev in events:
        kind, b = ev.kind, ev.body
        tick = max(tick, ev.tick)
        if kind == "budget.charge" and not b.get("aborted"):
            raw_usd = b.get("usd")
            is_unpriced = bool(b.get("unpriced")) or raw_usd is None
            usd_val = 0.0 if raw_usd is None else float(raw_usd)
            nxt = spent["usd"] + usd_val
            if max_usd is not None and nxt > max_usd:
                cutoff_seq = ev.seq
                break
            spent["usd"], toks = round(nxt, 6), int(b.get("tokens") or 0)
            spent["tokens"] += toks
            if isinstance(u := b.get("usage"), dict):
                for uk in token_usage:
                    if isinstance(uval := u.get(uk), (int, float)) and not isinstance(uval, bool):
                        token_usage[uk] += int(uval)
            if is_unpriced:
                spent["unpriced"] += 1
            if (an := b.get("agent")) in agents:
                agents[an]["usd"] = round(agents[an]["usd"] + usd_val, 6)
                agents[an]["tokens"] += toks
                if is_unpriced:
                    agents[an]["unpriced"] += 1
                _touch(an, ev.ts, clear_error=False)
        elif kind == "sys.boot":
            run_id, config_hash = b.get("run_id") or run_id, b.get("config_hash") or config_hash
            teams.update(b.get("teams") or ())
            for a in b.get("agents") or (): _add_agent(a, ev.ts)
        elif kind == "sys.heartbeat":
            if an := (b.get("agent") or ev.by):
                heartbeats[an] = ev.ts
        elif kind == "op.add": _add_agent(b["agent"], ev.ts)
        elif kind == "op.remove" and b.get("agent") in agents: agents[b["agent"]]["state"] = "removed"
        elif kind == "op.budget": limits.setdefault(b["scope"], {}).update({k: float(v) for k, v in (b.get("limits") or {}).items()})
        elif kind == "sys.turn.end":
            turns += 1
            if (an := b.get("agent")) in agents:
                agents[an]["turn"] = max(agents[an]["turn"], int(b.get("turn", 0)))
                _touch(an, ev.ts, clear_error=(b.get("status", "ok") == "ok"))
        elif kind == "sys.refusal" and b.get("agent") in agents: agents[b["agent"]]["last_error"] = f"{b.get('kind')}: {b.get('text')}"
        elif kind == "sys.end": ended, end_reason = True, b.get("reason", "completed")
        elif kind == "budget.pause":
            until, tgt = float(b.get("until_wall") or 0.0), b.get("agent")
            for an, info in agents.items():
                if tgt is None or an == tgt:
                    info["paused_until"], info["last_error"] = max(info["paused_until"], until), f"paused ({b.get('reason', 'upstream')})"
        elif kind == "git.push": pushes += 1
        elif kind == "git.landed":
            lands += 1
            if b.get("branch") and b.get("tip"): tips[b["branch"]] = b["tip"]
        elif kind == "fork_flush.promoted":
            if b.get("trunk") and b.get("sha"): tips[b["trunk"]] = b["sha"]
        elif kind == "git.conflict": conflicts += 1
        elif kind == "a.channels.send":
            messages += 1
            speakers.add(ev.by)
            if ev.by in agents:
                _touch(ev.by, ev.ts)
            if ev.to in (None, "all") and not b.get("to") and b.get("channel", "general") == "general": broadcasts += 1
        elif kind.startswith("a.") and ev.by in agents:
            speakers.add(ev.by)
            _touch(ev.by, ev.ts)
        if kind == "verify.score" and b.get("landed") and not b.get("final"):
            lands += 1
            if b.get("tip"):
                tips[b.get("branch") or "main"] = b["tip"]
        if kind.endswith(".score") and isinstance(val := b.get("score"), (int, float)) and not isinstance(val, bool):
            tid = str(b.get("target") or kind)
            better = b.get("better")
            landed = bool(b.get("landed", True))
            is_final = bool(b.get("final", False))
            scores.append({"seq": ev.seq, "tick": ev.tick, "kind": kind, "target": tid, "score": float(val), "better": better, "by": b.get("by") or b.get("agent") or ev.by, "team": ev.team, "branch": b.get("branch"), "landed": landed, "final": is_final})
            if landed or is_final:
                best_score[tid] = float(val) if tid not in best_score else (min if better == "lower" else max)(best_score[tid], float(val))
        # Track custom / extra extension namespaces for offline viewer auto-rendering
        ns = (kind.split(".", 2)[1] if kind.startswith("a.") and "." in kind[2:] else kind.split(".", 1)[0])
        if ns and ns not in _BUILTIN_NS:
            rec = ext_activity.setdefault(ns, {"count": 0, "kinds": {}, "by_agent": {}, "recent": []})
            rec["count"] += 1
            rec["kinds"][kind] = rec["kinds"].get(kind, 0) + 1
            if ev.by in agents:
                rec["by_agent"][ev.by] = rec["by_agent"].get(ev.by, 0) + 1
            rec["recent"].append({"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "to": ev.to, "kind": kind, "body": b})
            if len(rec["recent"]) > 50:
                del rec["recent"][:-50]
        last_ts = ev.ts
        for ext in fold_exts.values():
            ext.apply_event(ev)

    view = _OfflineRunView(
        agents,
        teams,
        now=last_ts if last_ts is not None else time.time(),
        isolated=is_isolated(cfg),
        heartbeats=heartbeats,
        exts=fold_exts,
        folder=run,
    )
    sections: dict[str, Any] = {
        "channels": channels_ext.read_state({}, view),
        "issues": issues_ext.read_state({}, view),
        "git": {"tips": tips, "total_lands": lands, "total_pushes": pushes, "conflicts": conflicts},
        **ext_activity,
    }
    ui_snap = ui_ext.read_state({}, view)
    if ui_snap.get("count", 0) > 0 or ui_snap.get("facts_count", 0) > 0:
        sections["ui"] = ui_snap
    if ver_cfg is not None or verify_ext._teams:
        sections["verify"] = verify_ext.read_state({}, view)
    if ff_ext is not None:
        sections["fork_flush"] = ff_ext.read_state({}, view)
    for ext in extra_replay_exts:
        if snap := ext.read_state({}, view):
            sections[ext.name] = snap
    return {
        "run_id": run_id, "config_hash": config_hash, "tick": tick, "ended": ended, "end_reason": end_reason, "last_seq": last_seq,
        "isolated": is_isolated(cfg), "has_git": store_dir.is_dir(),
        "spent": spent, "token_usage": token_usage, "limits": limits, "budget_usd": limits.get("run", {}).get("usd"), "agents": agents,
        "turns": turns, "messages": messages, "broadcasts": broadcasts, "active_speakers": speakers,
        "scores": scores, "best_score": best_score, "cutoff_seq": cutoff_seq,
        "git_summary": {"tips": tips, "lands": lands, "pushes": pushes, "conflicts": conflicts},
        "sections": sections,
    }

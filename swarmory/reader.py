"""Unified read-only SQLite/JSONL/live event reader & single-pass offline replay via `Runtime(..., read_only=True)`."""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
import json
from pathlib import Path
import time
from typing import Any
import urllib.request

from swarmory.client import read_live_meta
from swarmory.core.event_log import Event, EventLog, connect_sqlite_ro, topics_for_range
from swarmory.core.extensions import BaseExtension
from swarmory.core.runtime import Runtime
from swarmory.registry import get_extensions_registry, load_extension

_CORE_NS = frozenset({"sys", "op", "budget", "git"})


def _fetch_live_events(run_dir: Path, *, after: int = 0, limit: int | None = None) -> tuple[list[Event], int]:
    meta = read_live_meta(run_dir)
    base, tok = str(meta.get("server_url") or "").rstrip("/"), str(meta.get("view_token") or meta.get("op_token") or "")
    if not base or not tok:
        raise FileNotFoundError(f"live.json in {run_dir} missing server_url or view_token")
    hdrs, out, cursor, last = {"Authorization": f"Bearer {tok}"}, [], int(after), 0
    while True:
        page_sz = 1000 if limit is None else min(1000, max(1, int(limit) - len(out)))
        with urllib.request.urlopen(urllib.request.Request(f"{base}/api/events?after={cursor}&limit={page_sz}", headers=hdrs), timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        batch = data.get("events") or []
        last = max(last, int(data.get("last_seq") or 0))
        out.extend(Event.from_dict(raw) for raw in batch)
        cursor = max((ev.seq for ev in out[-len(batch):]), default=cursor) if batch else cursor
        if not batch or cursor >= last or (limit is not None and len(out) >= int(limit)):
            return out, last


def load_run_config(run_dir: Path) -> dict[str, Any]:
    try:
        return json.loads((Path(run_dir) / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def has_local_events(run_dir: Path) -> bool:
    return (Path(run_dir) / "events.sqlite").is_file() or (Path(run_dir) / "events.jsonl").is_file()


def has_event_source(run_dir: Path) -> bool:
    return has_local_events(run_dir) or (Path(run_dir) / "live.json").is_file()


def effective_agent_state(info: dict[str, Any], now: float) -> tuple[str, float]:
    wait = max(0.0, float(info.get("paused_until") or 0.0) - now)
    return ("paused" if (wait > 0.0 and info["state"] in ("waiting", "working")) else info["state"]), round(wait, 1)


def iter_sqlite_events(run_dir: Path, *, after: int = 0, limit: int | None = None) -> tuple[list[Event], int]:
    run, db = Path(run_dir), Path(run_dir) / "events.sqlite"
    if not db.is_file():
        if (jl := run / "events.jsonl").is_file():
            out, last = [], 0
            with jl.open(encoding="utf-8", errors="replace") as stream:
                for s in filter(str.strip, stream):
                    ev = Event.from_dict(json.loads(s))
                    last = max(last, ev.seq)
                    if ev.seq > after and (limit is None or len(out) < int(limit)):
                        out.append(ev)
            return out, last
        if (run / "live.json").is_file():
            return _fetch_live_events(run, after=after, limit=limit)
        raise FileNotFoundError(f"missing {db}")
    with closing(connect_sqlite_ro(db)) as conn:
        conn.execute("BEGIN")  # Page and head must describe the same SQLite snapshot.
        sql = "SELECT seq,ts,tick,by,kind,key,on_seq,to_agent,team,body_json,meta_json FROM events WHERE seq>? ORDER BY seq ASC" + ("" if limit is None else " LIMIT ?")
        rows = conn.execute(sql, (int(after),) if limit is None else (int(after), int(limit))).fetchall()
        last = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
    return [Event(*r[:9], json.loads(r[9]), json.loads(r[10])) for r in rows], last


def ref_events(run_dir: Path, *, include_pushes: bool = False) -> list[Event]:
    """Return only committed ref movements, including when a run was interrupted."""
    kinds = ("git.landed", "git.reset") + (("git.push",) if include_pushes else ())
    db = Path(run_dir) / "events.sqlite"
    if db.is_file():
        with closing(EventLog(db, read_only=True)) as log:
            return log.iter_events(kinds=kinds)
    return [e for e in iter_sqlite_events(run_dir)[0] if e.kind in kinds]


def read_event_topics(run_dir: Path, start: int = 1, end: int = 2**63 - 1) -> dict[int, list[str]]:
    db = Path(run_dir) / "events.sqlite"
    if db.is_file():
        with closing(connect_sqlite_ro(db)) as conn:
            return topics_for_range(conn, start, end)
    if (jl := Path(run_dir) / "events.jsonl").is_file():
        with jl.open(encoding="utf-8") as stream:
            return {row["seq"]: row["topics"] for row in map(json.loads, filter(str.strip, stream))
                    if start <= row["seq"] <= end and row.get("topics")}
    return {}


def _event_ns(kind: str) -> str:
    return kind.split(".", 2)[1] if kind.startswith("a.") and "." in kind[2:] else kind.split(".", 1)[0]


def _load_offline_extensions(run: Path, cfg: dict[str, Any], events: list[Event], *, trust_extensions: bool) -> list[Any]:
    reg, entries, loaded, seen = get_extensions_registry(), list(cfg.get("extension") or ()), [], set()
    if not entries:
        seen_ns = {_event_ns(ev.kind) for ev in events}
        to_add = [ns for ns in ("channels", "issues", "verify", "review") if ns in seen_ns and ns in reg]
        for ns in list(to_add):
            to_add.extend(dep for dep in (getattr(reg[ns], "needs", ()) or ()) if dep in reg and dep not in to_add)
        entries = [{"use": ns} for ns in to_add]
    for entry in entries:
        if isinstance(entry, dict) and entry.get("use"):
            try:
                inst, _ = load_extension(entry, base_dir=run, registry=reg, trust_external=trust_extensions)
            except (PermissionError, KeyError, FileNotFoundError, ImportError, ValueError, TypeError):
                continue
            if (ename := getattr(inst, "name", "")) and ename not in seen:
                loaded.append(inst)
                seen.add(ename)
    while True:
        avail = {getattr(e, "name", "") for e in loaded}
        nxt = [e for e in loaded if all(dep in avail for dep in (getattr(e, "needs", ()) or ()))]
        if len(nxt) == len(loaded):
            return loaded
        loaded = nxt


class _MetricsFold(BaseExtension):
    """Single-pass replay observer collecting run metrics and untrusted extension activity inside Runtime."""

    name = "_metrics"

    def __init__(self, run_id: str, config_hash: str, loaded_names: set[str]) -> None:
        self.run_id, self.config_hash, self.loaded_names = run_id, config_hash, loaded_names
        self.agents, self.speakers, self.counts = set(), set(), Counter()
        self.last_error, self.last_act_ts, self.paused_until, self.tips = {}, {}, {}, {}
        self.scores, self.best_score, self.ext_activity = [], {}, {}
        self.token_usage = {"input": 0, "cached": 0, "written": 0, "written_1h": 0, "output": 0}

    def apply_event(self, ev: Event) -> None:
        kind, b = ev.kind, ev.body
        if kind == "sys.boot":
            self.run_id, self.config_hash = b.get("run_id") or self.run_id, b.get("config_hash") or self.config_hash
            self.agents.update(a["name"] for a in (b.get("agents") or ()) if isinstance(a, dict) and a.get("name"))
        elif kind == "op.add" and isinstance(ag := b.get("agent"), dict) and ag.get("name"):
            self.agents.add(ag["name"])
        elif kind == "sys.turn.end":
            self.counts["turns"] += 1
            if (an := b.get("agent")) in self.agents:
                self.last_act_ts[an] = ev.ts
                if b.get("status", "ok") == "ok" and max(self.paused_until.get(None, 0.0), self.paused_until.get(an, 0.0)) <= ev.ts:
                    self.last_error[an] = None
        elif kind == "sys.refusal" and (an := b.get("agent")) in self.agents:
            self.last_error[an] = f"{b.get('kind')}: {b.get('text')}"
        elif kind == "budget.pause":
            tgt, err = b.get("agent"), f"paused ({b.get('reason', 'upstream')})"
            self.paused_until[tgt] = max(self.paused_until.get(tgt, 0.0), float(b.get("until_wall", 0.0)))
            for an in (self.agents if tgt is None else ([tgt] if tgt in self.agents else ())):
                self.last_error[an] = err
        elif kind == "budget.charge" and not b.get("aborted"):
            if isinstance(u := b.get("usage"), dict):
                for uk in self.token_usage:
                    if isinstance(uval := u.get(uk), (int, float)) and not isinstance(uval, bool):
                        self.token_usage[uk] += int(uval)
            if (an := b.get("agent")) in self.agents:
                self.last_act_ts[an] = ev.ts
        elif kind in ("git.push", "git.landed", "git.conflict", "git.reset"):
            self.counts[kind] += 1
            if kind in ("git.landed", "git.reset") and b.get("branch") and b.get("tip"):
                self.tips[b["branch"]] = b["tip"]
        elif kind.startswith("a."):
            if ev.by in self.agents:
                self.last_act_ts[ev.by] = ev.ts
            if kind == "a.channels.send":
                self.counts["messages"] += 1
                self.speakers.add(ev.by)
                if ev.to in (None, "all") and b.get("channel", "general") == "general":
                    self.counts["broadcasts"] += 1

        if kind.endswith(".score") and isinstance(val := b.get("score"), (int, float)) and not isinstance(val, bool):
            tid, better, landed, is_final = str(b.get("target") or kind), b.get("better"), bool(b.get("landed", True)), bool(b.get("final", False))
            self.scores.append({"seq": ev.seq, "tick": ev.tick, "kind": kind, "target": tid, "score": float(val), "better": better, "by": b.get("by") or b.get("agent") or ev.by, "team": ev.team, "branch": b.get("branch"), "landed": landed, "final": is_final})
            if landed or is_final:
                self.best_score[tid] = float(val) if tid not in self.best_score else (min if better == "lower" else max)(self.best_score[tid], float(val))

        ns = _event_ns(kind)
        if ns and ns not in _CORE_NS and ns not in self.loaded_names:
            rec = self.ext_activity.setdefault(ns, {"count": 0, "kinds": {}, "by_agent": {}, "recent": []})
            rec["count"] += 1
            rec["kinds"][kind] = rec["kinds"].get(kind, 0) + 1
            if ev.by in self.agents:
                rec["by_agent"][ev.by] = rec["by_agent"].get(ev.by, 0) + 1
            rec["recent"] = (rec["recent"] + [{"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": ev.by, "to": ev.to, "kind": kind, "body": b}])[-50:]


@contextmanager
def replay(run_dir: Path, *, max_usd: float | None = None, trust_extensions: bool = False):
    """Reconstruct a view without starting services or importing untrusted code."""
    run, cfg = Path(run_dir).resolve(), load_run_config(run_dir)
    events, last_seq = iter_sqlite_events(run)
    valid_exts = _load_offline_extensions(run, cfg, events, trust_extensions=trust_extensions)
    m = _MetricsFold(cfg.get("run_id") or run.name, cfg.get("config_hash", ""), {getattr(e, "name", "") for e in valid_exts})
    with Runtime(run, cfg, extensions=[*valid_exts, m], read_only=True, max_usd=max_usd, events=events) as rt:
        yield rt, m, last_seq


def fold_run_state(run_dir: Path, *, max_usd: float | None = None, trust_extensions: bool = False) -> dict[str, Any]:
    with replay(run_dir, max_usd=max_usd, trust_extensions=trust_extensions) as (rt, m, last_seq):
        run = rt.folder
        agents_out = {
            an: {
                "name": an, "team": info.get("team", "default"), "model": info.get("model", ""), "harness": info.get("harness", ""),
                "state": rt.agent_states.get(an, "waiting"), "turn": rt.turns.get(an, 0),
                "usd": rt.budgets.spent_of(f"agent/{an}", "usd"), "tokens": int(rt.budgets.spent_of(f"agent/{an}", "tokens")),
                "unpriced": int(rt.budgets.unpriced.get(f"agent/{an}", 0)),
                "paused_until": float(max(rt.budgets.pauses.get(None, 0.0), rt.budgets.pauses.get(an, 0.0))),
                "last_error": m.last_error.get(an), "last_act_ts": m.last_act_ts.get(an, rt.started_at),
            } for an, info in rt.agents.items()
        }
        view = rt.view(now=rt.last_event_ts if rt.last_event_ts is not None else time.time())
        sections = {ext.name: snap for ext in rt.exts.list if ext is not m and (fn := getattr(ext, "read_state", None)) and (snap := fn({}, view))}
        if rt.workspace is not None and rt.workspace.mode == "git" and (ws_snap := rt.workspace.read_state({}, view)):
            sections["git"] = ws_snap
        sections.update(m.ext_activity)
        git_summary = {"tips": m.tips, "lands": m.counts["git.landed"], "pushes": m.counts["git.push"], "conflicts": m.counts["git.conflict"]}
        if "git" not in sections and any(git_summary.values()):
            sections["git"] = {"tips": m.tips, "total_lands": git_summary["lands"], "total_pushes": git_summary["pushes"], "conflicts": git_summary["conflicts"]}
        limits = {k: dict(v) for k, v in rt.budgets.limits.items()}
        accounting = rt.budgets.accounting()
        accounting["spent"].update(tokens=int(accounting["spent"].get("tokens", 0)), unpriced=accounting["unpriced"])
        return {
            "run_id": m.run_id, "config_hash": m.config_hash, "tick": rt.tick, "ended": rt.ended, "end_reason": rt.end_reason,
            "worker_exits": rt.worker_exits, "finalized": rt.finalized, "failed": rt.failed,
            "service_errors": rt.service_errors, "unsettled_calls": rt.unsettled_calls,
            "last_seq": last_seq, "teams": sorted(rt.teams), "has_git": (run / "store.git").is_dir(),
            **accounting,
            "token_usage": dict(m.token_usage),
            "limits": limits, "budget_usd": limits.get("run", {}).get("usd"), "agents": agents_out, "git_summary": git_summary, "sections": sections,
            "turns": m.counts["turns"], "messages": m.counts["messages"], "broadcasts": m.counts["broadcasts"], "active_speakers": m.speakers,
            "scores": m.scores, "best_score": m.best_score, "cutoff_seq": rt.cutoff_seq,
        }


def coordinator_present(run_dir: Path) -> bool:
    # The writer lock also covers an embedded Runtime with no HTTP endpoint.
    import fcntl

    try:
        with (run_dir / "server.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    except OSError:
        return bool(read_live_meta(run_dir))


def build_status_report(run_dir: Path, *, trust_extensions: bool = False) -> dict[str, Any]:
    f, now = fold_run_state(run_dir, trust_extensions=trust_extensions), time.time()
    agents, gs = f["agents"], f["git_summary"]
    agent_views = {a: (i, *effective_agent_state(i, now)) for a, i in sorted(agents.items())}
    paused = [a for a, (_i, st, _w) in agent_views.items() if st == "paused"]
    errs = [a for a, (i, st, _w) in agent_views.items() if i["last_error"] and st != "removed"]
    if not f["finalized"] and not coordinator_present(run_dir):
        status, summary = "offline", ["no live coordinator or final run record"]
    elif f["ended"] and not f["finalized"]:
        status, summary = "stopping", [f"stopping ({f['end_reason']})"]
    elif f["ended"]: status, summary = ("failed" if f["failed"] else "ended"), [f"run ended ({f['end_reason']})"]
    elif paused: status, summary = "paused", [f"{len(paused)} agent(s) paused on upstream backoff"]
    elif errs: status, summary = "degraded", [f"{len(errs)} agent(s) reported refusals/errors"]
    else: status, summary = "healthy", [f"{sum(st != 'removed' for _i, st, _w in agent_views.values())} active agent(s)"]
    for name, ev in f["worker_exits"].items():
        if ev["exit_code"] != 0 and not ev["retry"]:
            summary.append(f"{name} exited {ev['exit_code']} after {ev['attempt']} attempt(s)")
    summary.extend(f["service_errors"])
    if f["incomplete"]: summary.append(f"{f['incomplete']} incomplete call(s)")
    if f["unsettled_calls"]: summary.append(f"{f['unsettled_calls']} unsettled call(s)")
    if gs["lands"]: summary.append(f"{gs['lands']} landed commit(s)")
    if gs["conflicts"]: summary.append(f"{gs['conflicts']} merge conflict(s)")
    if f.get("best_score"): summary.append("scores: " + ", ".join(f"{k}={v}" for k, v in sorted(f["best_score"].items())))
    return {
        "run_id": f["run_id"], "status": status, "summary": summary, "tick": f["tick"], "ended": f["ended"],
        "end_reason": f["end_reason"], "last_seq": f["last_seq"], "spent": f["spent"], "budget_usd": f["budget_usd"],
        "worker_exits": f["worker_exits"], "finalized": f["finalized"], "failed": f["failed"],
        "subscription_usage": f["subscription_usage"], "over_budget": f["over_budget"],
        "incomplete": f["incomplete"], "service_errors": f["service_errors"], "unsettled_calls": f["unsettled_calls"],
        "git_summary": gs, "scores": f.get("scores") or [], "best_score": f.get("best_score") or {},
        "agents": {a: {"team": i["team"], "model": i["model"], "state": st, "turn": i["turn"], "usd": i["usd"], "tokens": i["tokens"],
                       "unpriced": i.get("unpriced", 0), "paused_wait_s": wait_s, "last_error": i["last_error"]}
                   for a, (i, st, wait_s) in agent_views.items()},
    }


def format_usage(status: dict[str, Any]) -> str:
    if not status.get("spent"):
        return "usage unavailable"
    spent = status["spent"]
    sub = status.get("subscription_usage") or {}
    fields = [f"estimated_usd=${spent.get('usd', 0):.4f}", f"tokens={int(spent.get('tokens', 0))}"]
    if sub.get("calls"):
        fields.append(f"subscription_calls={sub['calls']} (included at ${sub['estimated_usd']:.4f} equivalent)")
    if status.get("over_budget"):
        fields.append(f"over_budget={json.dumps(status['over_budget'], sort_keys=True)}")
    for field in ("unpriced", "incomplete", "unsettled_calls"):
        if count := status.get(field, spent.get(field)):
            fields.append(f"{field}={count}")
    return " ".join(fields)

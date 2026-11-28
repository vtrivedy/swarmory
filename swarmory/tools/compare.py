"""Equal-budget run comparison & communication metrics (`swarmory compare`)."""
import json
from pathlib import Path
import sqlite3
from typing import Any


def run_metrics(run_dir: Path, *, max_usd: float | None = None) -> dict[str, Any]:
    """Compute equal-budget outcomes (`*.score`), spend, lands, and communication metrics for a run."""
    run = Path(run_dir).resolve()
    db = run / "events.sqlite"
    if not db.is_file():
        raise FileNotFoundError(f"missing {db}")

    seats: set[str] = set()
    active_speakers: set[str] = set()
    usd, tokens = 0.0, 0
    messages, broadcasts, lands, conflicts, turns = 0, 0, 0, 0, 0
    scores: list[dict[str, Any]] = []
    best_by_target: dict[str, float] = {}
    cutoff_seq: int | None = None

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for seq, ts, tick, by, kind, to_seat, grp, bjson in conn.execute(
            "SELECT seq, ts, tick, by, kind, to_seat, group_name, body_json FROM events ORDER BY seq ASC"
        ):
            b = json.loads(bjson)
            if kind == "sys.boot":
                for s in b.get("seats") or ():
                    seats.add(s["name"])
            elif kind == "op.add":
                seats.add(b["seat"]["name"])
            elif kind == "meter.charge" and not b.get("aborted"):
                next_usd = usd + float(b.get("usd") or 0.0)
                if max_usd is not None and next_usd > max_usd:
                    cutoff_seq = seq
                    break
                usd = next_usd
                tokens += int(b.get("tokens") or 0)
            elif kind == "sys.turn.end":
                turns += 1
            elif kind == "git.landed":
                lands += 1
            elif kind == "git.conflict":
                conflicts += 1
            elif kind == "a.channels.send":
                messages += 1
                active_speakers.add(by)
                if to_seat in (None, "all") and not b.get("to") and b.get("channel", "general") == "general":
                    broadcasts += 1
            elif kind.startswith("a.") and by in seats:
                active_speakers.add(by)
            elif kind.endswith(".score") or kind == "sys.score":
                val = b.get("score")
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    tid = str(b.get("target") or kind)
                    scores.append({"seq": seq, "tick": tick, "kind": kind, "target": tid, "score": float(val), "by": b.get("by") or b.get("seat") or by, "landed": bool(b.get("landed", True))})
                    better = b.get("better", "higher")
                    if tid not in best_by_target:
                        best_by_target[tid] = float(val)
                    elif better == "lower":
                        best_by_target[tid] = min(best_by_target[tid], float(val))
                    else:
                        best_by_target[tid] = max(best_by_target[tid], float(val))
    finally:
        conn.close()

    n_seats = len(seats)
    silent_frac = round((n_seats - len(active_speakers & seats)) / n_seats, 4) if n_seats else 0.0
    return {
        "run": run.name,
        "path": str(run),
        "seats": n_seats,
        "usd": round(usd, 6),
        "tokens": tokens,
        "turns": turns,
        "messages": messages,
        "broadcasts": broadcasts,
        "silent_seat_frac": silent_frac,
        "lands": lands,
        "conflicts": conflicts,
        "scores": scores,
        "best_score": best_by_target,
        "cutoff_seq": cutoff_seq,
    }


def compare_runs(run_dirs: list[Path], *, equal_budget: bool = True, budget_usd: float | None = None) -> dict[str, Any]:
    """Compare two or more runs at an equal USD budget (auto-capped to the smallest run's spend if equal_budget=True)."""
    paths = [Path(p) for p in run_dirs]
    if not paths:
        return {"budget_usd": None, "runs": []}
    raw = [run_metrics(p) for p in paths]
    cap = budget_usd
    if cap is None and equal_budget and len(raw) > 1:
        spends = [r["usd"] for r in raw if r["usd"] > 0]
        if spends:
            cap = min(spends)
    evaluated = [run_metrics(p, max_usd=cap) for p in paths] if cap is not None else raw
    return {"budget_usd": cap, "runs": evaluated}

"""Equal-budget run comparison & communication metrics (`swarmory compare`)."""
from pathlib import Path
from typing import Any

from swarmory.reader import fold_run_state


def run_metrics(run_dir: Path, *, max_usd: float | None = None) -> dict[str, Any]:
    """Compute equal-budget outcomes (`*.score`), spend, lands, and communication metrics for a run."""
    run = Path(run_dir).resolve()
    f = fold_run_state(run, max_usd=max_usd)
    seats = set(f["seats"])
    n_seats = len(seats)
    silent_frac = round((n_seats - len(f["active_speakers"] & seats)) / n_seats, 4) if n_seats else 0.0
    mp = f["main_pulse"]
    return {
        "run": run.name, "path": str(run), "seats": n_seats,
        "usd": f["spent"]["usd"], "tokens": f["spent"]["tokens"], "turns": f["turns"],
        "messages": f["messages"], "broadcasts": f["broadcasts"], "silent_seat_frac": silent_frac,
        "lands": mp["lands"], "conflicts": mp["conflicts"],
        "scores": f["scores"], "best_score": f["best_score"], "cutoff_seq": f["cutoff_seq"],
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

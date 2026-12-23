"""Equal-budget run comparison & communication metrics (`swarmory compare`)."""
from pathlib import Path
from typing import Any

from swarmory.reader import fold_run_state, load_run_config


def run_metrics(run_dir: Path, *, max_usd: float | None = None, trust_extensions: bool = False) -> dict[str, Any]:
    """Compute equal-budget outcomes (`*.score`), spend, merges, and communication metrics for a run."""
    run = Path(run_dir).resolve()
    f = fold_run_state(run, max_usd=max_usd, trust_extensions=trust_extensions)
    agents = set(f["agents"])
    n_agents = len(agents)
    silent_rate = round((n_agents - len(f["active_speakers"] & agents)) / n_agents, 4) if n_agents else 0.0
    gs = f["git_summary"]
    return {
        "run": run.name, "path": str(run), "kit": load_run_config(run).get("kit"), "agents": n_agents,
        "usd": f["spent"]["usd"], "tokens": f["spent"]["tokens"], "unpriced": f["spent"]["unpriced"], "turns": f["turns"],
        "messages": f["messages"], "broadcasts": f["broadcasts"], "silent_agent_rate": silent_rate,
        "merges": gs["merges"], "failed_merges": gs["failed_merges"],
        "scores": f["scores"], "best_score": f["best_score"], "cutoff_seq": f["cutoff_seq"],
    }


def compare_runs(
    run_dirs: list[Path],
    *,
    equal_budget: bool = True,
    budget_usd: float | None = None,
    trust_extensions: bool = False,
) -> dict[str, Any]:
    """Compare two or more runs at an equal USD budget (auto-capped to the smallest run's spend if equal_budget=True)."""
    paths = [Path(p) for p in run_dirs]
    if not paths:
        return {"budget_usd": None, "unpriced_warning": False, "budget_indeterminate": False, "runs": []}
    raw = [run_metrics(p, trust_extensions=trust_extensions) for p in paths]
    cap = budget_usd
    if cap is None and equal_budget and len(raw) > 1:
        spends = [r["usd"] for r in raw if r["usd"] > 0]
        if spends:
            cap = min(spends)
    evaluated = [run_metrics(p, max_usd=cap, trust_extensions=trust_extensions) for p in paths] if cap is not None else raw
    has_unpriced = any(r["unpriced"] > 0 for r in evaluated)
    indeterminate = bool(equal_budget and has_unpriced and (cap is not None or any(r["usd"] == 0 and r["unpriced"] > 0 for r in evaluated)))
    return {"budget_usd": cap, "unpriced_warning": has_unpriced, "budget_indeterminate": indeterminate, "runs": evaluated}

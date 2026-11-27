"""Research on the client: runs are folders, a result row is a pure function of a run's export, and an experiment is
a file whose launcher starts only the replicates its run store is missing."""
import ast
import hashlib
import json
import math
import random
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PRICES = {"scripted": {"in": 3e-6, "out": 15e-6}}


SWARMORY_DIR = Path(__file__).resolve().parent


def _trusted_ast_paths() -> list[Path]:
    return [
        *sorted((SWARMORY_DIR / "kernel").glob("*.py")),
        SWARMORY_DIR / "pricing.py",
        SWARMORY_DIR / "guide.py",
        SWARMORY_DIR / "runner.py",
        SWARMORY_DIR / "backends" / "local.py",
        SWARMORY_DIR / "plugins" / "view.py",
        SWARMORY_DIR / "git_hook.py",
    ]


def condition(mission: Path, design_dir: Path, design: dict, budget: dict, seconds: float) -> str:
    h = hashlib.sha256()
    for root in (mission, design_dir):
        for f in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            h.update(str(f.relative_to(root)).encode() + b"\0" + f.read_bytes())
    for p in _trusted_ast_paths():
        if p.is_file():
            h.update(str(p.relative_to(SWARMORY_DIR)).encode() + b"\0"
                     + ast.dump(ast.parse(p.read_text()), include_attributes=False).encode())
    norm = dict(design)
    if "kit" in norm or "kits" in norm:
        from swarmory.plugins import KITS_DIR
        from swarmory.spec import expand_kits
        norm["plugin"] = expand_kits(norm, KITS_DIR)
        norm.pop("kit", None)
        norm.pop("kits", None)
    from swarmory.guide import generate_guide
    from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
    from swarmory.spec import expand_seats, load_mission
    try:
        resolved_d, _ = load_plugins(norm, registry=REGISTRY, kits_dir=KITS_DIR)
        r_acts, r_plugins = resolved_d.get("acts") or {}, resolved_d.get("plugin") or []
    except Exception:
        r_acts, r_plugins = norm.get("acts") or {}, norm.get("plugin") or []
    if r_plugins:
        norm["plugin"] = sorted(r_plugins, key=lambda p: (p.get("use", ""), json.dumps(p, sort_keys=True)))
    mission_d = load_mission(mission) if (mission / "mission.toml").is_file() else {"target": []}
    g_hashes = {
        s["name"]: hashlib.sha256(generate_guide(s, mission_d, r_acts, norm.get("plugin") or [], REGISTRY).encode()).hexdigest()
        for s in expand_seats(norm)
    }
    h.update(json.dumps([norm, r_acts, budget, seconds, g_hashes], sort_keys=True).encode())
    return h.hexdigest()[:12]


def prepare(folder: Path, mission: Path, design_dir: Path, design: dict = None, budget: dict = None,
            seed: int = 0, seconds: float = 120, replicate: int = 0, checkers: int = 8,
            state_dir: Path = None, acts: dict = None, box_kind: str = "process", limits: dict = None,
            prices: dict = None) -> Path:
    design = design or tomllib.loads((design_dir / "design.toml").read_text())
    budget = budget or {}
    cid = condition(mission, design_dir, design, budget, seconds)
    folder.mkdir(parents=True, exist_ok=True)
    for src, dst in ((mission, "mission"), (design_dir, "design")):
        if not (folder / dst).exists():
            shutil.copytree(src, folder / dst, ignore=shutil.ignore_patterns("__pycache__"))
    boot = {"run_id": secrets.token_hex(8), "cid": cid, "replicate": replicate, "seed": seed, "design": design,
            "budget": budget, "seconds": seconds, "prices": PRICES if prices is None else prices, "checkers": checkers,
            "box_kind": box_kind, "isolation": box_kind, "sealed": box_kind != "process"}
    if state_dir is not None:
        boot["state_dir"] = str(state_dir)
    if acts is not None:
        boot["acts"] = acts
    if limits is not None:
        boot["limits"] = limits
    from swarmory.guide import write_guides
    from swarmory.plugins import REGISTRY, load_plugins
    from swarmory.spec import expand_seats, load_mission
    mission_d = load_mission(mission) if (mission / "mission.toml").is_file() else {"target": []}
    try:
        resolved_d, _ = load_plugins(design)
        r_acts = acts if acts is not None else resolved_d.get("acts", {})
        r_design = resolved_d
    except Exception:
        r_acts, r_design = acts or {}, design
    write_guides(folder, mission_d, r_design, r_acts, expand_seats(r_design), REGISTRY)
    (folder / "boot.json").write_text(json.dumps(boot, indent=1))
    return folder


def start(folder: Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "swarmory.launcher", str(folder)],
                            cwd=Path(__file__).resolve().parents[1], stdout=(folder / "kernel.log").open("a"),
                            stderr=subprocess.STDOUT)


def run(folder: Path, timeout: float = 600) -> Path:
    start(folder).wait(timeout)
    return folder


def events(folder: Path) -> list:
    path = folder / "log.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def ended(folder: Path) -> bool:
    return any(e["kind"] == "sys.end" for e in events(folder))


def kernel_state(k) -> dict:
    j = k.judge
    return {
        "attempts": {i: [a["by"], a["target"], a["commit"], a["line"], a.get("expect")] for i, a in j.attempts.items()},
        "verdicts": {i: [v["state"], v["score"], v["landed"], v.get("tip"), v.get("why")] for i, v in j.verdicts.items()},
        "standing": {f"{l}/{t}": s for (l, t), s in j.standing.items()},
        "spent": k.meter.totals(),
        "sealed": {f"{l}/{t}": [s["ok"], s["scores"]] for (l, t), s in j.sealed.items()},
        "boxes": sorted(k.boxes),
        "lines": {l: k.store.tip(l) for l in k.lines},
    }


def replay(folder: Path) -> dict:
    """Folds a copy of a run's export from nothing and returns the kernel's state."""
    from swarmory.kernel.kernel import Kernel
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "run"
        shutil.copytree(folder, copy, ignore=shutil.ignore_patterns("boxes", "views", "server.lock", "internal.sock"))
        k = Kernel(copy)
        try:
            return kernel_state(k)
        finally:
            k.close()


def calibration(evs: list) -> dict:
    verdicts = {e["body"]["submit_seq"]: e["body"] for e in evs if e["kind"] == "judge.verdict"}
    pairs = [(e["body"]["expect"], verdicts[e["seq"]]["score"]) for e in evs if e["kind"] == "a.submit"
             and e["body"].get("expect") is not None and verdicts.get(e["seq"], {}).get("score") is not None]
    if not pairs:
        return {"n": 0}
    return {"n": len(pairs), "mae": round(statistics.mean(abs(x - y) for x, y in pairs), 3),
            "exact": round(sum(x == y for x, y in pairs) / len(pairs), 3)}


def row(folder: Path) -> dict:
    """One result row per run, the same columns for every run."""
    evs, boot = events(folder), json.loads((folder / "boot.json").read_text())
    attempts = [e for e in evs if e["kind"] == "a.submit" and e["by"] != "judge"]
    verdicts = {e["body"]["submit_seq"]: e["body"] for e in evs if e["kind"] == "judge.verdict"}
    sealed = [e["body"] for e in evs if e["kind"] == "judge.sealed"]
    end = next((e["body"] for e in evs if e["kind"] == "sys.end"), None)
    best = min(sealed, key=lambda s: statistics.mean(s["scores"]) if all(s["ok"]) else math.inf, default=None)
    sealed_score = statistics.mean(best["scores"]) if best and all(best["ok"]) else None
    landed = [(verdicts[a["seq"]].get("spent", {}).get("usd", 0), verdicts[a["seq"]]["score"]) for a in attempts
              if verdicts.get(a["seq"], {}).get("landed")]
    fault = any(e["kind"] == "sys.fault" for e in evs)
    cost_unknown = any(
        e["kind"] == "meter.charge" and not e["body"].get("aborted")
        and (e["body"].get("usd") is None or e["body"].get("incomplete"))
        for e in evs
    )
    exclude = [x for x, flag in (("fault", fault), ("cost_unknown", cost_unknown)) if flag]
    return {
        "run": folder.name, "cid": boot["cid"], "replicate": boot["replicate"], "seed": boot["seed"],
        "outcome": {"gate": best["gate"] if best else None, "sealed": sealed_score,
                    "sealed_ok": bool(best and all(best["ok"])), "k": len(best["scores"]) if best else 0,
                    "gap": None if sealed_score is None else round(best["gate"] - sealed_score, 3)},
        "cost": end["spent"] if end else None,
        "attempts": len(attempts), "landed": len(landed),
        "refused": sum(verdicts.get(a["seq"], {}).get("state") == "refused" for a in attempts),
        "curve": landed, "forecast": calibration(evs),
        "exclude": exclude,
        "flags": {"sealed": boot["sealed"], "isolation": boot["isolation"], "ended": end is not None,
                  "fault": fault, "cost_unknown": cost_unknown},
    }


def best_of_k(values: list, k: int, better: str = "lower") -> float:
    """Exact expected best of k draws without replacement from the pool (2611.09798 Eq. 1)."""
    v = sorted(-x for x in values) if better == "lower" else sorted(values)
    n = len(v)
    e = sum(v[i - 1] * math.comb(i - 1, k - 1) for i in range(k, n + 1)) / math.comb(n, k)
    return -e if better == "lower" else e


def versus(team: list, solo: list, k: int, better: str = "lower", n: int = 2000, seed: int = 0) -> dict:
    """team mean minus the expected best of k solo runs, with a bootstrap interval over both pools."""
    rng = random.Random(seed)
    point = statistics.mean(team) - best_of_k(solo, k, better)
    draws = sorted(statistics.mean(rng.choices(team, k=len(team))) - best_of_k(rng.choices(solo, k=len(solo)), k,
                                                                              better) for _ in range(n))
    return {"delta": round(point, 3), "interval": [round(draws[int(n * 0.025)], 3), round(draws[int(n * 0.975)], 3)],
            "k": k, "p_team_better": round(sum((d < 0) if better == "lower" else (d > 0) for d in draws) / n, 3)}


def plan(path: Path) -> list:
    """Every (arm, replicate, folder) the experiment needs, from the file alone."""
    exp, root = tomllib.loads(path.read_text()), path.parent
    out = []
    for arm, spec in exp["arms"].items():
        design_dir = (root / spec["design"]).resolve()
        design = {**tomllib.loads((design_dir / "design.toml").read_text()),
                  **{k: v for k, v in spec.items() if k not in ("design", "replicates")}}
        mission = (root / exp["mission"]).resolve()
        cid = condition(mission, design_dir, design, exp.get("budget", {}), exp.get("seconds", 120))
        for r in range(spec.get("replicates", 1)):
            folder = root / "runs" / path.stem / cid / str(r)
            seed = int(hashlib.sha256(f"{cid}/{r}".encode()).hexdigest()[:8], 16)
            out.append({"arm": arm, "replicate": r, "folder": folder, "seed": seed, "mission": mission,
                        "design_dir": design_dir, "design": design, "budget": exp.get("budget", {}),
                        "seconds": exp.get("seconds", 120)})
    return out


def ask(path: Path, go: bool = False, parallel: int = 4) -> dict:
    """Launches the replicates the run store is missing (with go), then reports every finished run by arm."""
    todo = [p for p in plan(path) if not ended(p["folder"])]
    if go and todo:
        def launch(p):
            shutil.rmtree(p["folder"], ignore_errors=True)
            run(prepare(p["folder"], p["mission"], p["design_dir"], p["design"], p["budget"], p["seed"],
                        p["seconds"], p["replicate"], checkers=2))
        with ThreadPoolExecutor(parallel) as pool:
            list(pool.map(launch, todo))
    rows = {}
    for p in plan(path):
        if ended(p["folder"]):
            rows.setdefault(p["arm"], []).append(row(p["folder"]))
    return {"missing": 0 if go else len(todo), "rows": rows, "at": time.time()}

"""Research harness: tightened cid & provenance, pure-fold Row, multi-mission paired statistics,
unbiased equal-spend versus, calibrate, SUTVA-checked assign, interleaved resuming ask, and status verdict."""
import ast
import hashlib
import json
import math
import platform
import random
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from swarmory.pricing import BUCKETS

PRICES = {"scripted": {"in": 3e-6, "out": 15e-6}}
SWARMORY_DIR = Path(__file__).resolve().parent
EXCLUDE_FLAGS = ("sealed_sd", "cost_unknown", "outcome_unknown", "log_gap", "steered", "fault")
CAVEAT_FLAGS = ("gate_custom", "dirty", "session_restarted")
PROVENANCE_KEYS = ("harness_cli", "observed_models", "worker_ast", "driver_ast", "trusted_ast")
_GIT_CACHE: dict[str, dict] = {}
_CLI_VER_CACHE: dict[str, str | None] = {}
_T_CRIT_95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306,
              9: 2.262, 10: 2.228, 12: 2.179, 15: 2.131, 20: 2.086, 30: 2.042, 60: 2.000}


def _t_crit(df: int) -> float:
    if df <= 0:
        return 1.96
    for k in sorted(_T_CRIT_95):
        if df <= k:
            return _T_CRIT_95[k]
    return 1.96


def _ast_hash(path: Path) -> str:
    return hashlib.sha256(ast.dump(ast.parse(path.read_text()), include_attributes=False).encode()).hexdigest()[:16]


def _core_ast_paths() -> list[Path]:
    return sorted((SWARMORY_DIR / "kernel").glob("*.py"))


def _trusted_only_ast_paths() -> list[Path]:
    return [
        SWARMORY_DIR / "gateway.py",
        SWARMORY_DIR / "gateway_routes.py",
        SWARMORY_DIR / "front.py",
        SWARMORY_DIR / "launcher.py",
        SWARMORY_DIR / "pricing.py",
        SWARMORY_DIR / "guide.py",
        SWARMORY_DIR / "runner.py",
        SWARMORY_DIR / "backends" / "__init__.py",
        SWARMORY_DIR / "backends" / "local.py",
        SWARMORY_DIR / "backends" / "modal.py",
        SWARMORY_DIR / "plugins" / "view.py",
        SWARMORY_DIR / "git_hook.py",
    ]


def _trusted_ast_paths() -> list[Path]:
    return [*_core_ast_paths(), *_trusted_only_ast_paths()]


def _hash_paths_ast(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in paths:
        if p.is_file():
            h.update(str(p.relative_to(SWARMORY_DIR)).encode() + b"\0"
                     + ast.dump(ast.parse(p.read_text()), include_attributes=False).encode())
    return h.hexdigest()[:16]


def _git_info() -> dict:
    root = str(SWARMORY_DIR.parent)
    if root in _GIT_CACHE:
        return dict(_GIT_CACHE[root])
    sha, dirty = None, False
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            sha = r.stdout.strip()
        s = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, timeout=2)
        if s.returncode == 0:
            dirty = bool(s.stdout.strip())
    except Exception:
        pass
    _GIT_CACHE[root] = {"git_sha": sha, "dirty": dirty}
    return dict(_GIT_CACHE[root])


def _cli_version(cli: str) -> str | None:
    if cli in _CLI_VER_CACHE:
        return _CLI_VER_CACHE[cli]
    ver = None
    if shutil.which(cli):
        try:
            r = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=1.5)
            if r.returncode == 0:
                ver = (r.stdout.strip() or r.stderr.strip()).splitlines()[0][:80]
        except Exception:
            pass
    _CLI_VER_CACHE[cli] = ver
    return ver


def collect_provenance(design: dict, seats: list[dict] = None) -> dict:
    from swarmory.harness import get_harness
    from swarmory.spec import expand_seats
    seats = expand_seats(design) if seats is None else seats
    g = _git_info()
    driver_ast, harness_cli = {}, {}
    for s in seats:
        hname = s.get("harness")
        if not hname:
            continue
        hmod = hname.replace("-", "_")
        mod_files = [SWARMORY_DIR / "harness" / f"{hmod}.py"]
        if hmod == "deepagents":
            mod_files.append(SWARMORY_DIR / "harness" / "deepagents_session.py")
        existing = [p for p in mod_files if p.is_file()]
        if existing:
            driver_ast[s["name"]] = _ast_hash(existing[0]) if len(existing) == 1 else _hash_paths_ast(existing)
        if hname not in harness_cli:
            try:
                cli = get_harness(hname).cli
                harness_cli[hname] = _cli_version(cli) if cli else None
            except Exception:
                harness_cli[hname] = None
    worker_p = SWARMORY_DIR / "worker.py"
    return {
        "git_sha": g["git_sha"],
        "dirty": g["dirty"],
        "trusted_ast": _hash_paths_ast(_trusted_only_ast_paths()),
        "worker_ast": _ast_hash(worker_p) if worker_p.is_file() else None,
        "driver_ast": driver_ast,
        "harness_cli": harness_cli,
        "python": platform.python_version(),
    }


def _resolve_design(design: dict):
    from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
    from swarmory.spec import expand_kits, norm_acts
    norm = dict(design)
    norm.pop("max_checkers", None)
    norm.pop("checkers", None)
    if "kit" in norm or "kits" in norm:
        norm["plugin"] = expand_kits(norm, KITS_DIR)
        norm.pop("kit", None)
        norm.pop("kits", None)
    try:
        resolved_d, _ = load_plugins(norm, registry=REGISTRY, kits_dir=KITS_DIR)
        r_acts, r_plugins = norm_acts(resolved_d.get("acts") or {}), resolved_d.get("plugin") or []
    except Exception:
        r_acts, r_plugins = norm_acts(norm.get("acts") or {}), norm.get("plugin") or []
    if r_plugins:
        norm["plugin"] = sorted(r_plugins, key=lambda p: (p.get("use", ""), json.dumps(p, sort_keys=True)))
    return norm, r_acts


def _usd_budget_active(budget: dict, design: dict) -> bool:
    if budget and budget.get("usd") is not None:
        return True
    for key in ("group", "cell", "seat"):
        for item in design.get(key) or ():
            if (item.get("budget") or {}).get("usd") is not None:
                return True
    return False


def _canonical_acts(acts: dict) -> dict:
    def enc(s):
        if isinstance(s, (tuple, list)):
            return [enc(x) for x in s]
        return s
    return {v: {f: enc(sp) for f, sp in sorted(fields.items())} for v, fields in sorted(acts.items())}


def condition(mission: Path, design_dir: Path, design: dict, budget: dict, seconds: float, *,
              box_kind: str = "process", limits: dict = None, prices: dict = None, acts: dict = None) -> str:
    """Identity-only condition hash (excludes git_sha, dirty, max_checkers, and unused price rows)."""
    from swarmory.guide import generate_guide
    from swarmory.plugins import REGISTRY
    from swarmory.pricing import default_prices
    from swarmory.spec import expand_seats, load_limits, load_mission, norm_acts

    h = hashlib.sha256()
    for root in (mission, design_dir):
        for f in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            if root == design_dir and f == design_dir / "design.toml":
                continue
            h.update(str(f.relative_to(root)).encode() + b"\0" + f.read_bytes())
    norm, r_acts = _resolve_design(design)
    if acts is not None:
        r_acts = norm_acts(acts)
    plugin_paths = [
        SWARMORY_DIR / "plugins" / f"{p['use']}.py"
        for p in (norm.get("plugin") or ())
        if isinstance(p, dict) and p.get("use")
    ]
    ast_paths = [*_trusted_ast_paths(), *sorted(set(plugin_paths))]
    for p in ast_paths:
        if p.is_file():
            h.update(str(p.relative_to(SWARMORY_DIR)).encode() + b"\0"
                     + ast.dump(ast.parse(p.read_text()), include_attributes=False).encode())

    mission_d = load_mission(mission) if (mission / "mission.toml").is_file() else {"target": []}
    seats = expand_seats(norm)
    g_hashes = {
        s["name"]: hashlib.sha256(generate_guide(s, mission_d, r_acts, norm.get("plugin") or [], REGISTRY).encode()).hexdigest()
        for s in seats
    }
    seat_ids = [{"name": s["name"], "group": s["cell"], "line": s["line"],
                 "harness": s.get("harness"), "model": s.get("model"), "verbs": s.get("verbs")} for s in seats]
    lim_dict = load_limits(limits if limits is not None else norm.get("limits")).to_dict()
    tick_cfg = norm.get("tick", {"driver": "wall", "period": 30})

    active_models = sorted({s["model"] for s in seats if s.get("model")})
    price_map = {**PRICES, **default_prices(active_models)} if prices is None else prices
    active_prices = {}
    if _usd_budget_active(budget or {}, norm) and price_map:
        models_for_price = active_models
        if not models_for_price and any(s.get("cmd") for s in seats):
            models_for_price = ["scripted"]
        active_prices = {m: price_map[m] for m in models_for_price if m in price_map}

    h.update(json.dumps([
        norm, _canonical_acts(r_acts), budget or {}, seconds, box_kind,
        lim_dict, tick_cfg, seat_ids, g_hashes, active_prices,
    ], sort_keys=True).encode())
    return h.hexdigest()[:12]


def prepare(folder: Path, mission: Path, design_dir: Path, design: dict = None, budget: dict = None,
            seed: int = 0, seconds: float = 120, replicate: int = 0, checkers: int = 8,
            state_dir: Path = None, acts: dict = None, box_kind: str = "process", limits: dict = None,
            prices: dict = None, max_checkers: int = None, assign: dict = None,
            provenance: dict = None, mission_name: str = None) -> Path:
    from swarmory.guide import write_guides
    from swarmory.plugins import REGISTRY, load_plugins
    from swarmory.pricing import default_prices, model_meta_for
    from swarmory.spec import expand_seats, load_limits, load_mission

    design = design or tomllib.loads((design_dir / "design.toml").read_text())
    budget = budget or {}
    raw_models = [s.get("model") for s in expand_seats(design) if s.get("model")]
    price_map = {**PRICES, **default_prices(raw_models)} if prices is None else prices
    lim_dict = load_limits(limits if limits is not None else design.get("limits")).to_dict()
    cid = condition(mission, design_dir, design, budget, seconds, box_kind=box_kind, limits=lim_dict,
                    prices=price_map, acts=acts)
    folder.mkdir(parents=True, exist_ok=True)
    for src, dst in ((mission, "mission"), (design_dir, "design")):
        if not (folder / dst).exists():
            shutil.copytree(src, folder / dst, ignore=shutil.ignore_patterns("__pycache__"))
    mission_d = load_mission(mission) if (mission / "mission.toml").is_file() else {"target": []}
    try:
        resolved_d, _ = load_plugins(design)
        r_acts = acts if acts is not None else resolved_d.get("acts", {})
        r_design = resolved_d
    except Exception:
        r_acts, r_design = acts or {}, design
    seats = expand_seats(r_design)
    write_guides(folder, mission_d, r_design, r_acts, seats, REGISTRY)
    mc = checkers if max_checkers is None else max_checkers
    boot = {
        "run_id": secrets.token_hex(8), "cid": cid, "replicate": replicate, "seed": seed,
        "mission": mission_name or mission.name, "design": design, "budget": budget, "seconds": seconds,
        "prices": price_map, "model_meta": model_meta_for(raw_models), "checkers": mc, "max_checkers": mc,
        "box_kind": box_kind, "isolation": box_kind, "sealed": box_kind != "process",
        "limits": lim_dict,
        "provenance": collect_provenance(r_design, seats) if provenance is None else provenance,
    }
    if state_dir is not None:
        boot["state_dir"] = str(state_dir)
    if acts is not None:
        boot["acts"] = acts
    if assign is not None:
        boot["assign"] = assign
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
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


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
    from swarmory.launcher import replay_live_ops
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "run"
        shutil.copytree(folder, copy, ignore=shutil.ignore_patterns("boxes", "views", "traces", "server.lock", "internal.sock"))
        k = Kernel(copy)
        try:
            replay_live_ops(k)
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


def _agg_scores(vals: list[float | None], aggregate: str, better: str) -> float | None:
    if not vals:
        return None
    if aggregate == "pass_all":
        return 1.0 if all(v is not None and v > 0 for v in vals) else 0.0
    if any(v is None for v in vals):
        return None
    nums = [float(v) for v in vals]
    if aggregate == "worst":
        return max(nums) if better == "lower" else min(nums)
    return statistics.mean(nums)


def _score_rank(score: float | None, better: str) -> float:
    if score is None:
        return math.inf
    return float(score) if better == "lower" else -float(score)


def _auc_step(curve: list[tuple[float, float]], total_usd: float | None, seed_score: float | None = None) -> float | None:
    if total_usd is None or total_usd <= 0:
        return None
    pts = [(max(0.0, float(x)), float(y)) for x, y in curve if x is not None and y is not None]
    if not pts and seed_score is None:
        return None
    if seed_score is not None and (not pts or pts[0][0] > 0.0):
        pts.insert(0, (0.0, float(seed_score)))
    if not pts:
        return None
    pts.sort(key=lambda xy: xy[0])
    area = 0.0
    for i, (x, y) in enumerate(pts):
        nxt = pts[i + 1][0] if i + 1 < len(pts) else float(total_usd)
        if nxt > x:
            area += (min(nxt, float(total_usd)) - x) * y
    return round(area / float(total_usd), 4)


def _cross_agent_parent_rate(folder: Path, attempts: list[dict], verdicts: dict) -> float | None:
    if not attempts:
        return None
    store = folder / "store.git"
    if not store.exists():
        return None
    author_of = {}
    for a in attempts:
        sha = a["body"].get("commit")
        if sha:
            author_of.setdefault(sha, a["by"])
        v = verdicts.get(a["seq"])
        if v and v.get("tip"):
            author_of.setdefault(v["tip"], a["by"])
    cross, checked = 0, 0
    for a in attempts:
        sha = a["body"].get("commit")
        if not sha:
            continue
        r = subprocess.run(["git", "--git-dir", str(store), "rev-list", "--parents", "-n", "1", sha],
                           capture_output=True, text=True)
        if r.returncode != 0:
            continue
        checked += 1
        parents = r.stdout.strip().split()[1:]
        if any(author_of.get(p) not in (None, a["by"]) for p in parents):
            cross += 1
    return round(cross / checked, 4) if checked else None


def _compute_comms(evs: list[dict], seat_groups: dict[str, str]) -> tuple[dict[str, int], dict]:
    by_seq = {e["seq"]: e for e in evs}
    tick_wall = {e["body"]["n"]: e["body"]["wall"] for e in evs if e["kind"] == "sys.tick" and "wall" in e["body"]}
    seats = set(seat_groups)
    group_members = defaultdict(list)
    for s, g in seat_groups.items():
        group_members[g].append(s)

    acts = [e for e in evs if e["kind"].startswith("a.") and e["kind"] not in ("a.submit", "a.push")]
    acts_by_kind = dict(sorted(Counter(e["kind"] for e in acts).items()))
    edges = Counter()
    addressed_reqs = []

    for f in acts:
        src = f["by"]
        to = f.get("to")
        if to in seats and to != src:
            edges[f"{src}->{to}"] += 1
            addressed_reqs.append((f, to))
        elif to in group_members:
            for dst in group_members[to]:
                if dst != src:
                    edges[f"{src}->{dst}"] += 1
        elif f.get("on") is not None and f["on"] in by_seq:
            parent = by_seq[f["on"]]
            dst = parent["by"]
            if dst in seats and dst != src:
                edges[f"{src}->{dst}"] += 1

    lat_ticks, lat_s, unanswered = [], [], 0
    for f, dst in addressed_reqs:
        reply = next(
            (r for r in acts if r["seq"] > f["seq"] and r["by"] == dst
             and (r.get("on") == f["seq"] or r.get("to") in (f["by"], f.get("group"), "all", None))),
            None,
        )
        if reply is None:
            unanswered += 1
        else:
            lat_ticks.append(reply["tick"] - f["tick"])
            if f["tick"] in tick_wall and reply["tick"] in tick_wall:
                lat_s.append(max(0.0, tick_wall[reply["tick"]] - tick_wall[f["tick"]]))

    # Also capture explicit Fact.on reply latency for non-seat-addressed facts
    seen_pairs = {(f["seq"], dst) for f, dst in addressed_reqs}
    for r in acts:
        if r.get("on") is not None and r["on"] in by_seq:
            p = by_seq[r["on"]]
            if p["kind"].startswith("a.") and p["by"] != r["by"] and (p["seq"], r["by"]) not in seen_pairs:
                seen_pairs.add((p["seq"], r["by"]))
                lat_ticks.append(r["tick"] - p["tick"])
                if p["tick"] in tick_wall and r["tick"] in tick_wall:
                    lat_s.append(max(0.0, tick_wall[r["tick"]] - tick_wall[p["tick"]]))

    comms = {
        "posts": acts_by_kind.get("a.board.post", 0),
        "acts_by_kind": acts_by_kind,
        "latency_ticks_median": round(statistics.median(lat_ticks), 3) if lat_ticks else None,
        "latency_s_median": round(statistics.median(lat_s), 3) if lat_s else None,
        "unanswered": unanswered,
        "edges": dict(sorted(edges.items())),
    }
    return acts_by_kind, comms


def row(folder: Path) -> dict:
    """One pure-fold result row per run with two-tier flags, gate-selected multi-line outcome, and comms."""
    evs = events(folder)
    boot = json.loads((folder / "boot.json").read_text())
    mpath = folder / "mission" / "mission.toml"
    mission = tomllib.loads(mpath.read_text()) if mpath.is_file() else {"target": []}
    targets = {t["id"]: t for t in mission.get("target", ())}
    aggregate = mission.get("aggregate", "mean")
    sys_boot = next((e["body"] for e in evs if e["kind"] == "sys.boot"), {})
    limits = sys_boot.get("limits") or boot.get("limits") or {}

    attempts = [e for e in evs if e["kind"] == "a.submit" and e["by"] != "judge"]
    verdicts = {e["body"]["submit_seq"]: e["body"] for e in evs if e["kind"] == "judge.verdict"}
    sealed_list = [e["body"] for e in evs if e["kind"] == "judge.sealed"]
    sealed_map = {(s["line"], s["target"]): s for s in sealed_list}
    end = next((e["body"] for e in evs if e["kind"] == "sys.end"), None)

    standing = {}
    seed_scores = {}
    for e in evs:
        if e["kind"] == "judge.verdict":
            b = e["body"]
            if b.get("landed"):
                standing[(b["line"], b["target"])] = b
                if b.get("attempt", "").startswith("judge-"):
                    seed_scores[(b["line"], b["target"])] = b.get("score")

    # Determine primary better direction
    t_list = list(targets.values())
    if aggregate == "pass_all":
        primary_better = "higher"
    elif t_list and t_list[0].get("better"):
        primary_better = t_list[0]["better"]
    else:
        primary_better = "lower" if any(t.get("better") == "lower" for t in t_list) else "higher"

    lines = sorted(
        set(sys_boot.get("lines") or ())
        | {l for l, _ in standing}
        | {l for l, _ in sealed_map}
    )
    target_ids = list(targets) or sorted({t for _, t in standing} | {t for _, t in sealed_map})

    per_line = {}
    for line in lines:
        g_vals, s_vals, s_oks, ks = [], [], [], []
        t_detail = {}
        for tid in target_ids:
            t_spec = targets.get(tid, {})
            st = standing.get((line, tid))
            sl = sealed_map.get((line, tid))
            g_sc = sl["gate"] if sl and sl.get("gate") is not None else (st.get("score") if st else None)
            if g_sc is None and t_spec.get("metric") == "pass":
                g_sc = 0.0
            sl_scores = sl.get("scores", []) if sl else []
            sl_ok = bool(sl and all(sl.get("ok", [])) and sl_scores and all(x is not None for x in sl_scores))
            s_sc = statistics.mean(sl_scores) if sl_ok else None
            g_vals.append(g_sc)
            s_vals.append(s_sc)
            s_oks.append(sl_ok)
            if sl_scores:
                ks.append(len(sl_scores))
            t_detail[tid] = {"gate": g_sc, "sealed": s_sc, "sealed_ok": sl_ok}
        line_gate = _agg_scores(g_vals, aggregate, primary_better)
        line_sealed = _agg_scores(s_vals, aggregate, primary_better)
        per_line[line] = {
            "gate": line_gate, "sealed": line_sealed,
            "sealed_ok": bool(s_oks and all(s_oks)), "k": max(ks, default=0), "targets": t_detail,
        }

    # Pick winning line strictly by standing gate score (seeded tie-break) -> zero holdout winner's curse!
    seed_val = boot.get("seed", 0)
    win_line = None
    if per_line:
        win_line = min(
            per_line,
            key=lambda l: (
                _score_rank(per_line[l]["gate"], primary_better),
                hashlib.sha256(f"{seed_val}:{l}".encode()).hexdigest(),
            ),
        )
    win = per_line.get(win_line, {}) if win_line else {}
    win_gate, win_sealed = win.get("gate"), win.get("sealed")

    # Two-tier flags
    tol = float(limits.get("sealed_sd_tol", 0.0))
    sealed_sd = False
    for s in sealed_list:
        vals = [float(x) for x in s.get("scores", ()) if x is not None]
        if len(vals) >= 2 and statistics.stdev(vals) > tol:
            sealed_sd = True
    fault = any(e["kind"] == "sys.fault" for e in evs) or (end is not None and end.get("why") == "fault")
    steered = any(e["kind"] in ("op.steer", "op.hire", "op.fire", "op.budget") for e in evs)
    log_gap = any(e["kind"] == "sys.gap" for e in evs)
    charges = [e for e in evs if e["kind"] == "meter.charge" and not e["body"].get("aborted")]
    cost_unknown = any(e["body"].get("usd") is None or bool(e["body"].get("incomplete")) for e in charges)
    outcome_unknown = (
        any(v.get("state") == "unscored" for v in verdicts.values())
        or any((not all(s.get("ok", ()))) or not s.get("scores") or any(sc is None for sc in s.get("scores", ()))
               for s in sealed_list)
    )
    gate_custom = any(t.get("runner") == "command" for t in targets.values()) or bool(boot.get("gate_custom"))
    dirty = bool((boot.get("provenance") or {}).get("dirty", False))
    restarted = sum(1 for e in evs if e["kind"] == "sys.session" and e["body"].get("state") == "restarted")
    resumed = sum(1 for e in evs if e["kind"] == "sys.session" and e["body"].get("state") == "resumed")
    session_restarted = restarted > 0

    exclude = sorted([k for k, v in (
        ("sealed_sd", sealed_sd), ("cost_unknown", cost_unknown), ("outcome_unknown", outcome_unknown),
        ("log_gap", log_gap), ("steered", steered), ("fault", fault),
    ) if v])
    caveat = sorted([k for k, v in (
        ("gate_custom", gate_custom), ("dirty", dirty), ("session_restarted", session_restarted),
    ) if v])

    # Cost vector
    toks = {b: sum(int(e["body"].get(b, 0)) for e in charges) for b in BUCKETS}
    total_tokens = sum(toks.values())
    if cost_unknown:
        usd = None
    elif charges:
        usd = round(sum(float(e["body"]["usd"]) for e in charges), 8)
    elif end and end.get("spent") is not None:
        usd = end["spent"].get("usd")
    else:
        usd = 0.0
    checks = sum(1 for e in evs if e["kind"] == "meter.check")
    turns = sum(1 for e in evs if e["kind"] == "sys.deliver" and e["body"].get("trigger") == "turn")
    walls = [e["body"]["wall"] for e in evs if e["kind"] == "sys.tick" and e["body"].get("wall") is not None]
    if len(walls) >= 2:
        minutes = round(max(0.0, (max(walls) - min(walls)) / 60.0), 4)
    else:
        minutes = round(sum(int(e["body"].get("ms", 0)) for e in charges) / 60000.0, 4)

    # Seat metadata, guide size, verb count, comms
    boot_seats = [s for s in (sys_boot.get("seats") or ()) if s.get("name") != "judge"]
    seat_groups = {s["name"]: s.get("cell", "all") for s in boot_seats}
    boot_acts = sys_boot.get("acts") or boot.get("acts") or {}
    guide_chars, verb_count = {}, {}
    gdir = folder / "guides"
    for s in boot_seats:
        sname = s["name"]
        gp = gdir / f"{sname}.md"
        if gp.is_file():
            guide_chars[sname] = len(gp.read_text())
        allowed = s.get("verbs")
        verb_count[sname] = len([v for v in boot_acts if allowed is None or v in allowed])

    acts_by_kind, comms = _compute_comms(evs, seat_groups)

    # Refusals by closed kind (door sys.refusal + judge verdicts with state=="refused")
    ref_counts = Counter()
    for e in evs:
        if e["kind"] == "sys.refusal":
            for rk in e["body"].get("kinds", ()):
                ref_counts[rk] += 1
        elif e["kind"] == "judge.verdict" and e["body"].get("state") == "refused":
            ref_counts[e["body"].get("kind") or "refused"] += 1

    landed = [
        (verdicts[a["seq"]].get("spent", {}).get("usd", 0.0), verdicts[a["seq"]]["score"])
        for a in attempts
        if verdicts.get(a["seq"], {}).get("landed")
    ]
    unlanded_conflicts = sum(1 for a in attempts if verdicts.get(a["seq"], {}).get("unlanded_paths"))
    unlanded_rate = round(unlanded_conflicts / len(attempts), 4) if attempts else 0.0
    max_tick = max((e["tick"] for e in evs), default=0)
    denom = max_tick * len(seat_groups)
    idle_fraction = round(max(0.0, 1.0 - min(1.0, turns / denom)), 4) if denom > 0 else 0.0
    seed_sc = seed_scores.get((win_line, target_ids[0])) if win_line and target_ids else None
    auc_usd = _auc_step(landed, usd, seed_sc)
    cross_rate = _cross_agent_parent_rate(folder, attempts, verdicts)
    tokens_per_record = round(total_tokens / len(landed), 2) if landed else None

    observed_models = sorted({e["body"]["model"] for e in charges if e["body"].get("model")})
    prov = {**(boot.get("provenance") or {}), "observed_models": observed_models, "box_kind": boot.get("box_kind", "process")}

    return {
        "run": folder.name, "cid": boot["cid"], "mission": boot.get("mission") or mission.get("name") or folder.parent.name,
        "replicate": boot.get("replicate", 0), "seed": seed_val,
        "outcome": {
            "gate": win_gate, "sealed": win_sealed, "sealed_ok": bool(win.get("sealed_ok")),
            "k": win.get("k", 0), "gap": None if (win_gate is None or win_sealed is None) else round(win_gate - win_sealed, 3),
            "winning_line": win_line, "per_line": per_line, "better": primary_better, "aggregate": aggregate,
        },
        "cost": {"usd": usd, "tokens": toks, "total_tokens": total_tokens, "checks": checks, "turns": turns, "minutes": minutes},
        "comms": comms, "acts_by_kind": acts_by_kind,
        "guide_chars": guide_chars, "verb_count": verb_count,
        "attempts": len(attempts), "landed": len(landed),
        "refused": sum(verdicts.get(a["seq"], {}).get("state") == "refused" for a in attempts),
        "refusals": dict(sorted(ref_counts.items())),
        "curve": landed, "auc_usd": auc_usd, "cross_agent_parent_rate": cross_rate,
        "idle_fraction": idle_fraction, "unlanded_rate": unlanded_rate, "tokens_per_record": tokens_per_record,
        "sessions": {"restarted": restarted, "resumed": resumed},
        "forecast": calibration(evs), "provenance": prov,
        "exclude": exclude, "caveat": caveat,
        "flags": {
            "exclude": exclude, "caveat": caveat,
            "sealed": bool(boot.get("sealed", False)), "isolation": boot.get("box_kind", boot.get("isolation", "process")),
            "ended": end is not None, "fault": fault, "cost_unknown": cost_unknown,
        },
    }


def _best_of_k_int(v: list[float], k: int, better: str) -> float:
    n = len(v)
    e = sum(v[i - 1] * math.comb(i - 1, k - 1) for i in range(k, n + 1)) / math.comb(n, k)
    return -e if better == "lower" else e


def best_of_k(values: list[float], k: float, better: str = "lower") -> float:
    """Exact expected best of k draws without replacement, with linear interpolation for fractional k."""
    if not values:
        raise ValueError("best_of_k requires non-empty values")
    if k < 1:
        raise ValueError("k must be >= 1")
    v = sorted(-float(x) for x in values) if better == "lower" else sorted(float(x) for x in values)
    kf = min(float(k), float(len(v)))
    lo, hi = math.floor(kf), math.ceil(kf)
    if lo == hi:
        return _best_of_k_int(v, lo, better)
    frac = kf - lo
    return (1.0 - frac) * _best_of_k_int(v, lo, better) + frac * _best_of_k_int(v, hi, better)


def _jackknife_best_of_k_var(values: list[float], k: float, better: str) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    if n <= math.ceil(k):
        return statistics.variance(values) / n
    loo = [best_of_k(values[:i] + values[i + 1:], k, better) for i in range(n)]
    mean_loo = statistics.mean(loo)
    return ((n - 1) / n) * sum((x - mean_loo) ** 2 for x in loo)


def _perm_test_best_of_k(team: list[float], solo: list[float], k: float, better: str, n_perm: int, seed: int) -> tuple[float, float]:
    rng = random.Random(seed)
    obs = statistics.mean(team) - best_of_k(solo, k, better)
    pool = list(team) + list(solo)
    nt = len(team)
    better_hits, two_sided = 0, 0
    for _ in range(n_perm):
        rng.shuffle(pool)
        d = statistics.mean(pool[:nt]) - best_of_k(pool[nt:], k, better)
        if (d <= obs) if better == "lower" else (d >= obs):
            better_hits += 1
        if abs(d) >= abs(obs) - 1e-12:
            two_sided += 1
    p_one = (better_hits + 1) / (n_perm + 1)
    p_two = (two_sided + 1) / (n_perm + 1)
    return round(1.0 - p_one if (obs > 0 if better == "lower" else obs < 0) else p_one, 4), round(p_two, 4)


def _contrast_stats(team: list[float], solo: list[float], k: float, better: str, n_perm: int, seed: int) -> dict:
    k_eff = min(float(k), float(len(solo)))
    point = statistics.mean(team) - best_of_k(solo, k_eff, better)
    var_t = statistics.variance(team) / len(team) if len(team) >= 2 else 0.0
    var_s = _jackknife_best_of_k_var(solo, k_eff, better)
    se = math.sqrt(max(0.0, var_t + var_s))
    df = max(1, min(len(team), len(solo)) - 1)
    tc = _t_crit(df)
    _, p_two = _perm_test_best_of_k(team, solo, k_eff, better, n_perm, seed)
    if se > 0:
        z = (-point / se) if better == "lower" else (point / se)
        prob_better = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    else:
        prob_better = 1.0 if ((point < 0) if better == "lower" else (point > 0)) else (0.0 if point != 0 else 0.5)
    return {
        "delta": round(point, 4), "se": round(se, 4),
        "interval": [round(point - tc * se, 4), round(point + tc * se, 4)],
        "k": round(float(k), 4), "k_effective": round(k_eff, 4),
        "p_value": p_two, "p_team_better": round(prob_better, 4),
        "n_team": len(team), "n_solo": len(solo),
    }


def _paired_mission_contrast(t_by_m: dict, s_by_m: dict, shared: list[str], k_fixed: float | None,
                             better: str, n: int, seed: int) -> tuple[dict, int]:
    deltas, per_mission, clamped_cnt = [], {}, 0
    k_effs = []
    for m in shared:
        tm_vals = [x[0] for x in t_by_m[m]]
        sm_vals = [x[0] for x in s_by_m[m]]
        tm_sp = [x[1] for x in t_by_m[m] if x[1] is not None]
        sm_sp = [x[1] for x in s_by_m[m] if x[1] is not None and x[1] > 0]
        km = k_fixed if k_fixed is not None else (
            max(1.0, statistics.mean(tm_sp) / statistics.mean(sm_sp)) if (tm_sp and sm_sp) else 1.0
        )
        km_eff = min(float(km), float(len(sm_vals)))
        if km > len(sm_vals):
            clamped_cnt += 1
        k_effs.append(km_eff)
        dm = statistics.mean(tm_vals) - best_of_k(sm_vals, km_eff, better)
        deltas.append(dm)
        per_mission[m] = {"delta": round(dm, 4), "k": round(km, 4), "k_effective": round(km_eff, 4),
                          "n_team": len(tm_vals), "n_solo": len(sm_vals)}
    M = len(deltas)
    est = statistics.mean(deltas)
    se = statistics.stdev(deltas) / math.sqrt(M) if M >= 2 else 0.0
    rng = random.Random(seed)
    boots = sorted(statistics.mean(rng.choices(deltas, k=M)) for _ in range(n))
    ci = [round(boots[int(n * 0.025)], 4), round(boots[int(n * 0.975)], 4)]
    hits = sum(1 for _ in range(n) if abs(statistics.mean(rng.choice((-1, 1)) * d for d in deltas)) >= abs(est) - 1e-12)
    p_val = round((hits + 1) / (n + 1), 4)
    prob_better = round(sum((b < 0) if better == "lower" else (b > 0) for b in boots) / n, 4)
    return {
        "delta": round(est, 4), "se": round(se, 4), "interval": ci,
        "k": round(statistics.mean([v["k"] for v in per_mission.values()]), 4),
        "k_effective": round(statistics.mean(k_effs), 4),
        "p_value": p_val, "p_team_better": prob_better, "paired": True, "n_missions": M, "per_mission": per_mission,
    }, clamped_cnt


def _row_score(r: dict, outcome_key: str = "sealed") -> float | None:
    o = r.get("outcome") or {}
    return o.get(outcome_key) if o.get(outcome_key) is not None else o.get("gate")


def _row_spend(r: dict, spend: str) -> float | None:
    c = r.get("cost") or {}
    if spend == "tokens":
        return float(c.get("total_tokens", 0))
    return None if c.get("usd") is None else float(c["usd"])


def _check_mixed_provenance(arm_rows: dict[str, list[dict]]) -> dict:
    within, across = {}, {}
    all_rows = [r for rs in arm_rows.values() for r in rs]
    for key in PROVENANCE_KEYS:
        for aname, rs in arm_rows.items():
            vals = {json.dumps((r.get("provenance") or {}).get(key), sort_keys=True) for r in rs}
            if len(vals) > 1:
                within.setdefault(key, []).append(aname)
        all_vals = {json.dumps((r.get("provenance") or {}).get(key), sort_keys=True) for r in all_rows}
        if len(all_vals) > 1:
            across[key] = len(all_vals)
    return {"within": within, "across": across, "mixed": bool(within or across)}


def versus(team: list, solo: list, k: float = None, better: str = "lower", n: int = 2000, seed: int = 0, *,
           claim: str = "effect", solo_depth: list = None, spend: str = "usd", outcome_key: str = "sealed",
           question: str = "") -> dict:
    """Compare team against equal-spend solo baselines (width best-of-k + depth Solo-at-B) with unbiased CIs."""
    if not team or not solo:
        raise ValueError("versus requires non-empty team and solo inputs")
    if isinstance(team[0], (int, float)):
        kf = 1.0 if k is None else float(k)
        return _contrast_stats([float(x) for x in team], [float(x) for x in solo], kf, better, n, seed)

    arm_inputs = {"team": list(team), "solo": list(solo)}
    if solo_depth:
        arm_inputs["solo_depth"] = list(solo_depth)

    included, excluded, caveats = {}, [], Counter()
    for aname, rs in arm_inputs.items():
        inc = []
        for r in rs:
            ex = list(r.get("exclude") or (r.get("flags") or {}).get("exclude") or ())
            if ex:
                excluded.append((r.get("run", aname), ex))
                continue
            if claim == "soundness":
                box_kind = (r.get("provenance") or {}).get("box_kind") or (r.get("flags") or {}).get("isolation")
                is_sealed = bool((r.get("flags") or {}).get("sealed", False))
                cavs = set(r.get("caveat") or (r.get("flags") or {}).get("caveat") or ())
                if not is_sealed or box_kind == "process":
                    raise ValueError(f"soundness claim refused: unsealed box_kind={box_kind!r} on {r.get('run')}")
                if "gate_custom" in cavs:
                    raise ValueError(f"soundness claim refused: gate_custom row {r.get('run')}")
            for c in (r.get("caveat") or (r.get("flags") or {}).get("caveat") or ()):
                caveats[c] += 1
            inc.append(r)
        included[aname] = inc

    t_rows, s_rows = included["team"], included["solo"]
    if not t_rows or not s_rows:
        raise ValueError("no included rows left after applying exclude flags")

    mp = _check_mixed_provenance(included)
    if mp["mixed"]:
        caveats["mixed_provenance"] = len(set(mp["within"]) | set(mp["across"]))

    if k is None:
        t_sp = [x for r in t_rows if (x := _row_spend(r, spend)) is not None]
        s_sp = [x for r in s_rows if (x := _row_spend(r, spend)) is not None and x > 0]
        k_val = max(1.0, statistics.mean(t_sp) / statistics.mean(s_sp)) if (t_sp and s_sp) else 1.0
    else:
        k_val = float(k)

    # Check for multi-mission paired contrast
    t_by_m, s_by_m = defaultdict(list), defaultdict(list)
    for r in t_rows:
        if (sc := _row_score(r, outcome_key)) is not None:
            t_by_m[r.get("mission", "default")].append((sc, _row_spend(r, spend)))
    for r in s_rows:
        if (sc := _row_score(r, outcome_key)) is not None:
            s_by_m[r.get("mission", "default")].append((sc, _row_spend(r, spend)))
    shared_missions = sorted(set(t_by_m) & set(s_by_m))

    if len(shared_missions) > 1:
        width, clamped = _paired_mission_contrast(t_by_m, s_by_m, shared_missions, k, better, n, seed)
        width["k"] = round(k_val, 4)
        if clamped or k_val > len(s_rows):
            caveats["insufficient_solo_for_k"] = max(clamped, 1)
    else:
        t_scores = [sc for r in t_rows if (sc := _row_score(r, outcome_key)) is not None]
        s_scores = [sc for r in s_rows if (sc := _row_score(r, outcome_key)) is not None]
        if k_val > len(s_scores):
            caveats["insufficient_solo_for_k"] = 1
        width = {**_contrast_stats(t_scores, s_scores, k_val, better, n, seed), "paired": False, "n_missions": len(shared_missions)}

    # Depth baseline: Solo-at-B (if provided, else k=1 solo mean contrast); pair by mission when multi-mission
    depth_rows = included.get("solo_depth") or s_rows
    d_by_m = defaultdict(list)
    for r in depth_rows:
        if (sc := _row_score(r, outcome_key)) is not None:
            d_by_m[r.get("mission", "default")].append((sc, _row_spend(r, spend)))
    shared_depth = sorted(set(t_by_m) & set(d_by_m))
    if len(shared_depth) > 1:
        depth, _ = _paired_mission_contrast(t_by_m, d_by_m, shared_depth, 1.0, better, n, seed + 17)
    else:
        t_scores_all = [sc for r in t_rows if (sc := _row_score(r, outcome_key)) is not None]
        d_scores_all = [sc for r in depth_rows if (sc := _row_score(r, outcome_key)) is not None]
        depth = {**_contrast_stats(t_scores_all, d_scores_all, 1.0, better, n, seed + 17), "paired": False, "n_missions": len(shared_depth)}
    depth["baseline"] = "solo_depth" if solo_depth else "solo_mean"

    return {
        "question": question, "claim": claim, "spend_scalar": spend, "better": better,
        "k": width["k"], "k_effective": width["k_effective"], "delta": width["delta"], "estimate": width["delta"],
        "se": width["se"], "interval": width["interval"], "ci": width["interval"], "p_value": width["p_value"],
        "p_team_better": width["p_team_better"], "paired": width["paired"], "n_missions": width["n_missions"],
        "n": {"team": len(t_rows), "solo": len(s_rows), **({"solo_depth": len(included["solo_depth"])} if solo_depth else {})},
        "width_contrast": width, "depth_contrast": depth,
        "caveats": dict(sorted(caveats.items())), "mixed_provenance": mp, "excluded": excluded,
    }


def calibrate(rows_or_scores: list, outcome_key: str = "sealed", ns: tuple[int, ...] = (5, 10, 20)) -> dict:
    """Estimate run SD and two-sample / mission-paired Minimum Detectable Effect (80% power, alpha=0.05)."""
    if not rows_or_scores:
        raise ValueError("calibrate requires at least 2 observations")
    by_mission = defaultdict(list)
    if isinstance(rows_or_scores[0], (int, float)):
        vals = [float(x) for x in rows_or_scores]
    else:
        vals = []
        for r in rows_or_scores:
            if r.get("exclude") or (r.get("flags") or {}).get("exclude"):
                continue
            sc = _row_score(r, outcome_key)
            if sc is not None:
                vals.append(float(sc))
                by_mission[r.get("mission", "default")].append(float(sc))
    if len(vals) < 2:
        raise ValueError("calibrate requires at least 2 non-excluded observations")
    sd = statistics.stdev(vals)
    z_sum = 2.8016  # z_0.975 (1.96) + z_0.80 (0.8416)
    mde = {n: round((_t_crit(2 * n - 2) + 0.8416) * sd * math.sqrt(2.0 / n), 4) for n in ns}
    out = {"n_obs": len(vals), "mean": round(statistics.mean(vals), 4), "sd": round(sd, 4), "mde": mde}
    multi = [vs for vs in by_mission.values() if len(vs) >= 2]
    if len(by_mission) >= 2 and multi:
        ss_w = sum(sum((x - statistics.mean(vs)) ** 2 for x in vs) for vs in multi)
        df_w = sum(len(vs) - 1 for vs in multi)
        sd_w = math.sqrt(ss_w / df_w) if df_w > 0 else 0.0
        m_means = [statistics.mean(vs) for vs in by_mission.values()]
        sd_b = statistics.stdev(m_means) if len(m_means) >= 2 else 0.0
        out["sd_within"] = round(sd_w, 4)
        out["sd_between"] = round(sd_b, 4)
        out["paired_mde"] = {m: round(z_sum * sd_w * math.sqrt(2.0 / m), 4) for m in ns}
    return out


def assign(units: list[str], arms: list[str], seed: int = 0, design: dict = None,
           weights: list[float] = None) -> dict:
    """Seeded per-unit randomization logged with exact propensities; enforces SUTVA isolation on design."""
    if not units or not arms:
        raise ValueError("assign requires non-empty units and arms")
    if weights is None:
        probs = [1.0 / len(arms)] * len(arms)
    else:
        if len(weights) != len(arms) or any(w <= 0 for w in weights):
            raise ValueError("weights must be positive and match arms length")
        tot = sum(weights)
        probs = [w / tot for w in weights]

    if design is not None:
        if design.get("allow_shared_line"):
            raise ValueError("SUTVA violation: allow_shared_line=True breaks within-run unit isolation")
        groups = design.get("group") or design.get("cell") or []
        line_of = {g["name"]: g.get("line", g["name"]) for g in groups}
        unit_lines = [line_of.get(u, "main") for u in units]
        if len(unit_lines) != len(set(unit_lines)):
            raise ValueError("SUTVA violation: assigned units share a line")
        norm_d, _ = _resolve_design(design)
        plugins = norm_d.get("plugin") or ()
        plugin_names = {pl.get("use") for pl in plugins if isinstance(pl, dict)}
        comms_plugins = plugin_names & {"board", "vote", "review", "lease", "comms"}
        if len(units) > 1 and comms_plugins and "embargo" not in plugin_names:
            raise ValueError(f"SUTVA violation: peer-comms plugins {sorted(comms_plugins)} require embargo for isolation")
        for pl in plugins:
            if pl.get("use") == "embargo" and pl.get("exempt_kinds"):
                raise ValueError("SUTVA violation: embargo exempt_kinds breaks cross-unit isolation")

    assigned = {}
    for u in sorted(units):
        draw = int.from_bytes(hashlib.sha256(f"assign:{seed}:{u}".encode()).digest()[:8], "big") / (1 << 64)
        cum = 0.0
        chosen_idx = len(arms) - 1
        for i, p in enumerate(probs):
            cum += p
            if draw < cum:
                chosen_idx = i
                break
        assigned[u] = {"arm": arms[chosen_idx], "propensity": round(probs[chosen_idx], 6)}
    return {"units": assigned, "arms": list(arms), "seed": seed}


def analyze_assign(assignment: dict, outcomes: dict[str, float], treat: str = None, control: str = None,
                   better: str = "lower", n_perm: int = 2000, seed: int = 0) -> dict:
    """Hajek IPW estimator + randomization inference over logged propensities."""
    units_map = assignment["units"]
    arms = assignment["arms"]
    treat = treat or arms[0]
    control = control or arms[-1]

    def hajek(arm_name: str, mapping: dict) -> float:
        num, den = 0.0, 0.0
        for u, info in mapping.items():
            if info["arm"] == arm_name and u in outcomes:
                w = 1.0 / float(info["propensity"])
                num += outcomes[u] * w
                den += w
        if den == 0:
            raise ValueError(f"no observed outcomes for arm {arm_name!r}")
        return num / den

    mu_t, mu_c = hajek(treat, units_map), hajek(control, units_map)
    ate = mu_t - mu_c

    # Randomization inference: shuffle arm labels across observed units preserving arm counts
    obs_units = [u for u in sorted(units_map) if u in outcomes]
    labels = [units_map[u] for u in obs_units]
    rng = random.Random(seed)
    extreme = 0
    for _ in range(n_perm):
        shuffled = rng.sample(labels, len(labels))
        perm_map = dict(zip(obs_units, shuffled))
        d = hajek(treat, perm_map) - hajek(control, perm_map)
        if abs(d) >= abs(ate) - 1e-12:
            extreme += 1
    return {
        "treat": treat, "control": control,
        "ipw_means": {treat: round(mu_t, 4), control: round(mu_c, 4)},
        "ate": round(ate, 4), "p_value": round((extreme + 1) / (n_perm + 1), 4),
        "n_units": len(obs_units), "better": better,
    }


def plan(path: Path) -> list[dict]:
    """Block-interleaved experiment plan supporting single `mission` or multi-mission `missions`."""
    from swarmory.spec import load_experiment
    exp = load_experiment(path)
    root = path.parent
    raw_missions = exp.get("missions") or [exp["mission"]]
    missions = [(root / m).resolve() for m in raw_missions]
    base_spec = exp.get("base")
    base_design = tomllib.loads((root / base_spec / "design.toml").read_text()) if isinstance(base_spec, str) else {}
    arm_names = list(exp["arms"])
    arm_cfgs = {}
    max_reps = 0
    for arm, spec in exp["arms"].items():
        design_dir = (root / spec.get("design", base_spec)).resolve()
        d_raw = {**base_design, **tomllib.loads((design_dir / "design.toml").read_text()),
                 **{k: v for k, v in spec.items() if k not in ("design", "replicates", "budget", "seconds", "box_kind")}}
        reps = int(spec.get("replicates", exp.get("replicates", 1)))
        max_reps = max(max_reps, reps)
        arm_cfgs[arm] = {
            "design_dir": design_dir, "design": d_raw, "replicates": reps,
            "budget": spec.get("budget", exp.get("budget", {})),
            "seconds": spec.get("seconds", exp.get("seconds", 120)),
            "box_kind": spec.get("box_kind", "process"),
        }

    # Block-interleave arms across (replicate, mission, arm) to balance temporal drift
    out = []
    for r in range(max_reps):
        for mi, mission in enumerate(missions):
            order = arm_names[r % len(arm_names):] + arm_names[:r % len(arm_names)]
            for arm in order:
                cfg = arm_cfgs[arm]
                if r >= cfg["replicates"]:
                    continue
                cid = condition(mission, cfg["design_dir"], cfg["design"], cfg["budget"], cfg["seconds"],
                                box_kind=cfg["box_kind"], limits=cfg["design"].get("limits"))
                folder = root / "runs" / path.stem / mission.name / cid / str(r)
                seed = int(hashlib.sha256(f"{cid}/{r}".encode()).hexdigest()[:8], 16)
                out.append({
                    "arm": arm, "mission": mission, "mission_name": mission.name, "replicate": r,
                    "folder": folder, "seed": seed, "cid": cid, **cfg,
                })
    return out


def plan_diff(path: Path) -> dict:
    """Resolved design, plugin, enabled-verb, and guide-hash diff across arms."""
    from swarmory.guide import generate_guide
    from swarmory.plugins import REGISTRY
    from swarmory.spec import expand_seats, load_mission

    items = plan(path)
    seen = {}
    for p in items:
        if p["arm"] not in seen:
            norm, acts = _resolve_design(p["design"])
            mission_d = load_mission(p["mission"]) if (p["mission"] / "mission.toml").is_file() else {"target": []}
            seats = expand_seats(norm)
            guides = {
                s["name"]: {
                    "chars": len(txt := generate_guide(s, mission_d, acts, norm.get("plugin") or [], REGISTRY)),
                    "hash": hashlib.sha256(txt.encode()).hexdigest()[:12],
                }
                for s in seats
            }
            seen[p["arm"]] = {
                "cid": p["cid"], "plugins": [pl.get("use") for pl in norm.get("plugin") or ()],
                "verbs": sorted(acts), "verb_count": len(acts), "guides": guides, "budget": p["budget"],
            }
    arm_list = list(seen)
    ref = seen[arm_list[0]] if arm_list else {}
    diffs = {}
    for a in arm_list:
        cur = seen[a]
        diffs[a] = {
            **cur,
            "verbs_added": sorted(set(cur["verbs"]) - set(ref.get("verbs", ()))),
            "verbs_removed": sorted(set(ref.get("verbs", ())) - set(cur["verbs"])),
            "plugins_changed": cur["plugins"] != ref.get("plugins"),
        }
    return diffs


def ask(path: Path, go: bool = False, parallel: int = 4, checkers: int = 2) -> dict:
    """Block-interleaved launcher: resumes unfinished replicates (never deletes!) and reports rows + arm diffs."""
    items = plan(path)
    diffs = plan_diff(path)
    todo = [p for p in items if not ended(p["folder"])]
    resumed = [str(p["folder"]) for p in todo if (p["folder"] / "boot.json").is_file()]
    if go and todo:
        def launch(p):
            if not (p["folder"] / "boot.json").is_file():
                prepare(p["folder"], p["mission"], p["design_dir"], p["design"], p["budget"], p["seed"],
                        p["seconds"], p["replicate"], checkers=p.get("checkers", checkers),
                        box_kind=p["box_kind"], mission_name=p["mission_name"])
            run(p["folder"])
        if parallel <= 1:
            for p in todo:
                launch(p)
        else:
            with ThreadPoolExecutor(parallel) as pool:
                list(pool.map(launch, todo))
    rows = {}
    for p in items:
        if ended(p["folder"]):
            rows.setdefault(p["arm"], []).append(row(p["folder"]))
    return {
        "missing": 0 if go else len(todo), "resumed": resumed, "order": [(p["arm"], p["mission_name"], p["replicate"]) for p in items],
        "diffs": diffs, "rows": rows, "at": time.time(),
    }


def status(folder: Path, stale_ticks: int = 5) -> dict:
    """Pure fold run-health verdict: ok | degraded | failing with explicit reasons."""
    evs = events(folder)
    boot = json.loads((folder / "boot.json").read_text()) if (folder / "boot.json").is_file() else {}
    mpath = folder / "mission" / "mission.toml"
    mission = tomllib.loads(mpath.read_text()) if mpath.is_file() else {"target": []}
    attempts = [e for e in evs if e["kind"] == "a.submit" and e["by"] != "judge"]
    verdicts = {e["body"]["submit_seq"]: e["body"] for e in evs if e["kind"] == "judge.verdict"}
    sealed_keys = {(e["body"]["line"], e["body"]["target"]) for e in evs if e["kind"] == "judge.sealed"}
    end = next((e["body"] for e in evs if e["kind"] == "sys.end"), None)
    cur_tick = max((e["tick"] for e in evs), default=0)

    failing, degraded = [], []
    faults = [e for e in evs if e["kind"] == "sys.fault"]
    if faults or (end and end.get("why") == "fault"):
        failing.append("hook_fault")
    if any(e["kind"] == "sys.gap" for e in evs):
        failing.append("log_gap")
    if any(v.get("state") in ("unscored", "error") for v in verdicts.values()):
        failing.append("judge_box_failed")

    pending = [a for a in attempts if a["seq"] not in verdicts]
    if pending:
        if any(cur_tick - a["tick"] >= stale_ticks for a in pending) and end is None:
            failing.append(f"stalled_checks:{len(pending)}")
        else:
            degraded.append(f"pending_attempts:{len(pending)}")

    restarted = sum(1 for e in evs if e["kind"] == "sys.session" and e["body"].get("state") == "restarted")
    if restarted:
        degraded.append(f"session_restarted:{restarted}")
    if any(e["kind"] == "meter.charge" and not e["body"].get("aborted")
           and (e["body"].get("usd") is None or e["body"].get("incomplete")) for e in evs):
        degraded.append("cost_unknown")
    now = time.time()
    if any(e["kind"] == "meter.pause" and float(e["body"].get("until_wall", 0)) > now for e in evs) and end is None:
        degraded.append("meter_paused")

    # Claimed/landed record not yet confirmed on sealed holdout
    landed_keys = {(v["line"], v["target"]) for v in verdicts.values() if v.get("landed")}
    holdout_targets = {t["id"] for t in mission.get("target", ()) if (folder / "mission" / "private" / f"{t['id']}.holdout.jsonl").exists()}
    unsealed_records = [k for k in landed_keys if k[1] in holdout_targets and k not in sealed_keys]
    if unsealed_records:
        degraded.append(f"record_unsealed:{len(unsealed_records)}")

    if failing:
        verdict, reasons = "failing", failing + degraded
    elif degraded:
        verdict, reasons = "degraded", degraded
    else:
        verdict, reasons = "ok", []
    return {
        "verdict": verdict, "reasons": reasons, "ended": end is not None, "tick": cur_tick,
        "attempts": len(attempts), "pending_attempts": len(pending),
        "restarted_sessions": restarted, "faults": len(faults), "cid": boot.get("cid"),
    }

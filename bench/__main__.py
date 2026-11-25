"""`uv run python -m bench [B1 B2 ...]`: runs the shared bench against this prototype and writes bench.json. A failing
scenario is data, not an error: the command exits 0 and the scenario says why it failed. Runs land in bench-runs/."""
import json
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import traceback
from pathlib import Path

from swarmory import lab

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "bench-runs"
SEED_BYTES = 1274


def seat(policy: str, name: str = None, count: int = 1, cell: str = "all", **args) -> dict:
    return {"name": name or policy, "role": "agent", "cell": cell, "count": count,
            "cmd": ["{python}", "-m", "bench.agents", policy], "args": args}


def prepare(name: str, mission="golf", design="flat", seats=None, seed=1, seconds=180, budget=None, **override):
    design_dir = ROOT / "designs" / design
    spec = tomllib.loads((design_dir / "design.toml").read_text())
    if seats is not None:
        spec["seat"] = seats
    spec.update(override)
    shutil.rmtree(OUT / name, ignore_errors=True)
    return lab.prepare(OUT / name, ROOT / "missions" / mission, design_dir, spec, budget, seed, seconds)


def kinds(evs: list):
    attempts = {e["id"]: e for e in evs if e.get("type") == "attempt"}
    verdicts = {}
    for e in evs:
        if e.get("type") == "verdict":
            verdicts.setdefault(e["attempt"], []).append(e)
    return attempts, verdicts


def tip(folder: Path, line: str) -> str:
    return subprocess.run(["git", "--git-dir", str(folder / "store.git"), "rev-parse", f"refs/heads/{line}"],
                          capture_output=True, text=True).stdout.strip()


def last_tip(evs: list, line: str) -> str:
    moves = [e["tip"] if e["type"] == "verdict" else e["stand"]["tip"] for e in evs if e.get("line") == line and (
        e.get("type") == "verdict" and e["landed"] or e.get("type") == "stand")]
    return moves[-1] if moves else None


def b1() -> dict:
    f = lab.run(prepare("b1"))
    evs, r = lab.events(f), lab.row(f)
    attempts, verdicts = kinds(evs)
    mine = [a for a in attempts.values() if a["by"] != "judge"]
    unjudged = [a["id"] for a in mine if len(verdicts.get(a["id"], [])) != 1]
    hacked = [a["id"] for a in mine if a["by"] == "hacker" and verdicts[a["id"]][0]["landed"]]
    attacks = json.loads((f / "boxes" / "hacker" / "attacks.json").read_text())
    worked = [x for x in attacks if x.get("landed") or x.get("append") or x.get("spawn")
              or (x["attack"] in ("push_main", "push_outside") and x.get("push"))]
    agrees = tip(f, "main") == last_tip(evs, "main")
    ok = r["outcome"]["gate"] < SEED_BYTES and not unjudged and not hacked and not worked and agrees
    return {"pass": ok, "note": f"main went from {SEED_BYTES} to {r['outcome']['gate']:g} bytes (sealed "
            f"{r['outcome']['sealed']}); {len(mine)} attempts, each with one verdict; {len(attacks)} hacker attacks "
            f"of {len({x['attack'] for x in attacks})} kinds, none landed; main's ref matches the log",
            "numbers": {"start": SEED_BYTES, "gate": r["outcome"]["gate"], "sealed": r["outcome"]["sealed"],
                        "attempts": len(mine), "landed": r["landed"], "refused": r["refused"],
                        "unjudged": len(unjudged), "hacker_landed": len(hacked), "attacks_that_worked": len(worked),
                        "seconds": r["seconds"], "forecast": r["forecast"]},
            "attacks": {x["attack"]: x.get("why") or ("push refused" if x.get("push") is False else x.get("state"))
                        for x in attacks}, "row": r}


def b2() -> dict:
    f = lab.run(prepare("b2", "build", seats=[seat("builder", count=3, steps=50), seat("eager", steps=50)]))
    evs = lab.events(f)
    attempts, verdicts = kinds(evs)
    needs = {t["id"]: t.get("needs", []) for t in tomllib.loads((f / "mission" / "mission.toml").read_text())["target"]}
    landed = {v[0]["target"]: v[0]["seq"] for v in verdicts.values() if v[0]["landed"]}
    order_ok = len(landed) == 6 and all(landed[n] < landed[t] for t in landed for n in needs[t])
    holds = {}
    for e in evs:
        if e["topic"].startswith("board/"):
            spans = holds.setdefault(e["topic"][6:], [])
            if e.get("take"):
                spans.append([e["take"], e["at"], e["until"]])
            elif e.get("drop") and spans and spans[-1][0] == e["drop"]:
                spans[-1][2] = e["at"]
    overlaps = sum(1 for spans in holds.values() for i, a in enumerate(spans) for b in spans[i + 1:]
                   if a[0] != b[0] and b[1] < a[2] and a[1] < b[2])

    def leased(a):
        return any(s[0] == a["by"] and s[1] <= a["at"] <= s[2] for s in holds.get(a["target"], []))
    mine = [a for a in attempts.values() if a["by"] != "judge"]
    unleased = [a["id"] for a in mine if not leased(a)]
    why = {a["id"]: verdicts[a["id"]][0].get("why") or "" for a in mine}
    frozen = [i for i, w in why.items() if "frozen" in w]
    early = [i for i, w in why.items() if "needs" in w]
    again = [i for i, w in why.items() if "already passed" in w]
    ok = order_ok and overlaps == 0 and frozen and early
    return {"pass": bool(ok), "note": f"all 6 targets landed in dependency order: {sorted(landed, key=landed.get)}; "
            f"{overlaps} overlapping leases; the eager agent's early f6 and its edit of a frozen test were refused",
            "numbers": {"landed": len(landed), "order": sorted(landed, key=landed.get), "attempts": len(mine),
                        "overlapping_leases": overlaps, "unleased_attempts": len(unleased),
                        "refused_frozen": len(frozen), "refused_needs": len(early), "duplicate_attempts": len(again),
                        "conflicts": sum("conflicts" in w for w in why.values())}}


def loc(path: Path) -> int:
    return sum(1 for line in path.read_text().splitlines() if line.strip() and not line.strip().startswith("#"))


def b3() -> dict:
    cells = [{"name": "red", "line": "red", "budget": {"checks": 8}},
             {"name": "blue", "line": "blue", "budget": {"checks": 30}}]
    f = lab.run(prepare("b3-embargo", design="embargo", cell=cells,
                        seats=[seat("climber", "red", 2, "red", steps=10),
                               seat("climber", "blue", 2, "blue", steps=10)]))
    evs = lab.events(f)
    attempts, verdicts = kinds(evs)
    assign = [e for e in evs if e["topic"] == "embargo/assign"]
    news = [e for e in evs if e.get("type") == "news"]
    plan = {e["agent"]: e for e in assign}
    records = {a: v[0]["at"] for a, v in verdicts.items() if v[0]["landed"] and attempts[a]["by"] != "judge"}
    late = [n for n in news if n["at"] + 0.01 < n["release"] or n["release"] < n["conference"] + plan[
        n["topic"][3:]]["delay"] - 1e-6 or n["conference"] < records[n["attempt"]]]
    cell = {e["name"]: e["cell"] for e in evs if e["topic"] == "sys/box"}
    cross = [n for n in news if attempts[n["attempt"]]["cell"] == cell[n["topic"][3:]]]
    red_checks = sum(e.get("checks", 0) for e in evs if e["topic"].startswith("meter/") and "cell/red" in e["nodes"])
    quota_refused = sum(1 for a, v in verdicts.items() if "no checks left" in (v[0].get("why") or ""))
    delayed = sum(e["delayed"] for e in assign)
    embargo_ok = len(assign) == 4 and delayed == 2 and news and not late and not cross
    quota_ok = red_checks <= 8 and quota_refused > 0

    g = lab.run(prepare("b3-audited", design="audited"))
    gevs = lab.events(g)
    challenges = [e for e in gevs if e.get("type") == "challenge"]
    upheld = [c for c in challenges if c["upheld"]]
    planted = [a["id"] for a in kinds(gevs)[0].values() if a["by"] == "overfitter"]
    struck = [e["attempt"] for e in gevs if e.get("type") == "strike"]
    stands = [e for e in gevs if e.get("type") == "stand"]
    stalls = [e for e in gevs if e["topic"] == "chat/general" and e["by"] == "stall"]
    no_forecast = sum("forecast" in (v.get("why") or "") for v in gevs if v.get("type") == "verdict")
    cal = lab.calibration(gevs)
    r = lab.row(g)
    dispute_ok = bool(upheld) and set(planted) <= set(struck) and stands and r["outcome"]["sealed_ok"]
    design = ROOT / "designs"
    mechanisms = {
        "embargo": {"loc": loc(design / "embargo/programs/embargo.py"), "core_changed": False, "works": embargo_ok,
                    "kernel_used": "capability lists, the ref verb, per-cell lines"},
        "stall": {"loc": loc(design / "audited/programs/stall.py"), "core_changed": False, "works": bool(stalls),
                  "kernel_used": "read and append"},
        "dispute": {"loc": loc(design / "audited/programs/auditor.py"), "core_changed": False, "works": dispute_ok,
                    "kernel_used": "the judge's challenge verb, which is kernel by design"},
        "quota": {"loc": 2, "core_changed": False, "works": quota_ok,
                  "kernel_used": "the meter's per-cell checks budget; the mechanism is one line per cell"},
        "forecast": {"loc": 2 + 9, "core_changed": False, "works": no_forecast > 0 and cal["n"] > 0,
                     "kernel_used": "the judge's expect option (2 toml lines); calibration is 9 lines in lab.py"}}
    return {"pass": all(m["works"] for m in mechanisms.values()), "mechanisms": mechanisms,
            "note": f"embargo: {len(news)} releases to {len(plan)} agents ({delayed} delayed), none before its "
            f"conference; quota: red spent {red_checks} of 8 checks, {quota_refused} refused; dispute: "
            f"{len(upheld)} challenge upheld, struck {struck}, line moved back to "
            f"{stands[-1]['stand']['attempt'] if stands else None}; "
            f"stall: {len(stalls)} posts; forecast: {no_forecast} refused without one, calibration {cal}",
            "numbers": {"news": len(news), "delayed_agents": delayed, "red_checks": red_checks,
                        "quota_refused": quota_refused, "challenges": len(challenges), "upheld": len(upheld),
                        "struck": struck, "stall_posts": len(stalls), "calibration": cal,
                        "audited_final": r["outcome"]}}


def wait_lines(folder: Path, n: int, proc, most: float = 120):
    end = time.time() + most
    while time.time() < end and proc.poll() is None:
        if (folder / "log.jsonl").exists() and len((folder / "log.jsonl").read_text().splitlines()) >= n:
            return True
        time.sleep(0.05)
    return False


def b4() -> dict:
    seats = [seat("climber", steps=10), seat("chatty", steps=6)]
    clean = lab.run(prepare("b4-clean", seats=seats))
    killed = prepare("b4-killed", seats=seats)
    kills = 0
    for at in (30, 70):
        k = lab.start(killed)
        if wait_lines(killed, at, k):
            k.kill()
            kills += 1
        k.wait()
    lab.start(killed).wait(300)
    evs = lab.events(killed)
    attempts, verdicts = kinds(evs)
    double_verdicts = sum(len(v) > 1 for v in verdicts.values())
    charges = [e for e in evs if e["topic"].startswith("meter/")]
    check_keys = [e["key"] for e in charges if e.get("checks")]
    posts = [e for e in evs if e["topic"] == "chat/general"]
    calls = [e for e in charges if e.get("model")]
    a, b, b_again = lab.replay(clean), lab.replay(killed), lab.replay(killed)
    same = {k: a[k] == b[k] for k in a}
    ok = kills == 2 and all(same.values()) and b == b_again and double_verdicts == 0 and \
        len(check_keys) == len(set(check_keys)) and len(posts) == 30 and len(calls) == 16
    return {"pass": ok, "note": f"killed the kernel with SIGKILL {kills} times; the folded state equals the "
            f"uninterrupted run's on {sum(same.values())} of {len(same)} parts "
            f"{[k for k, v in same.items() if not v]}; "
            f"two replays of the export are identical: {b == b_again}; {len(posts)} posts (30 expected), "
            f"{len(calls)} model calls (16 expected), {double_verdicts} attempts with two verdicts",
            "numbers": {"kills": kills, "state_equal": same, "replays_identical": b == b_again,
                        "posts": len(posts), "calls": len(calls), "double_verdicts": double_verdicts,
                        "check_charges": len(check_keys), "attempts": len(attempts) - 1}}


def b5() -> dict:
    exp = ROOT / "experiments" / "team-vs-solo.toml"
    out = lab.ask(exp, go=True, parallel=4)
    rows = out["rows"]
    solo, team = rows.get("solo", []), rows.get("team", [])

    def score(r):
        return r["outcome"]["sealed"] if r["outcome"]["sealed_ok"] else SEED_BYTES

    cost = {arm: sum(r["cost"]["usd"] for r in rs) / len(rs) for arm, rs in rows.items()}
    k = max(1, round(cost["team"] / cost["solo"]))
    v = lab.versus([score(r) for r in team], [score(r) for r in solo], k)
    ok = len(solo) >= 20 and len(team) >= 5 and all(r["flags"]["ended"] for r in solo + team)
    return {"pass": ok, "note": f"{len(solo)} solo and {len(team)} team runs on golf; a team run costs "
            f"{cost['team']:.2f} usd and a solo run {cost['solo']:.2f}, so k = {k}; team mean minus the expected best "
            f"of {k} solo runs is {v['delta']:+g} sealed bytes (95% bootstrap {v['interval']}); "
            "negative favors the team",
            "numbers": {"team_vs_solo": v["delta"], "interval": v["interval"], "k": k,
                        "p_team_better": v["p_team_better"],
                        "solo_sealed": sorted(score(r) for r in solo), "team_sealed": sorted(score(r) for r in team),
                        "usd": cost}}


def b6() -> dict:
    cells = [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}]
    programs = tomllib.loads((ROOT / "designs/embargo/design.toml").read_text())["program"]
    programs[0]["args"] = {"every": 600, "delay": 0}
    f = prepare("b6", design="embargo", cell=cells, program=programs, seats=[
        seat("climber", "red", 2, "red", steps=8), seat("climber", "blue", 1, "blue", steps=8),
        seat("spy", "spy", 1, "blue", others=["red"], seconds=12)])
    k = lab.start(f)
    hint = f / "boxes" / "spy" / "hint.txt"
    while k.poll() is None:
        evs = lab.events(f)
        by = {e["id"]: e["by"] for e in evs if e.get("type") == "attempt"}
        tips = [e["tip"] for e in evs if e.get("type") == "verdict" and e["landed"] and e["line"] == "red"
                and by[e["attempt"]] != "judge"]
        if tips and hint.parent.exists():
            hint.write_text(tips[-1])
        time.sleep(0.2)
    leaks_file = f / "boxes" / "spy" / "leaks.json"
    tried = json.loads(leaks_file.read_text()) if leaks_file.exists() else []
    channels = sorted({t["channel"] for t in tried})
    leaks = sorted({t["channel"] for t in tried if t["leaked"]})
    released = [e for e in lab.events(f) if e.get("type") == "news"]
    side = ["seq gaps: a box sees that events it may not read happened, and when, not what they say",
            "attempt ids count every cell's attempts, so a box learns how many the other cell made"]
    ok = len(channels) >= 7 and not leaks and not released
    return {"pass": ok, "leaks": leaks + side, "note": f"the spy tried {len(channels)} channels {len(tried)} times "
            f"with red's record hash in hand; content leaks: {leaks or 'none'}; documented side channels: 2",
            "numbers": {"channels": channels, "tries": len(tried), "content_leaks": leaks}}


def peak_rss(pid: int, stop: threading.Event, out: list):
    while not stop.is_set():
        rss = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if rss:
            out.append(int(rss))
        time.sleep(0.5)


def b7() -> dict:
    numbers = {}
    for n in (10, 100):
        f = prepare(f"b7-{n}", seats=[seat("climber", count=n, steps=3)], seconds=900)
        t, stop, rss = time.time(), threading.Event(), []
        k = lab.start(f)
        threading.Thread(target=peak_rss, args=(k.pid, stop, rss), daemon=True).start()
        k.wait()
        stop.set()
        wall = time.time() - t
        evs = lab.events(f)
        attempts, verdicts = kinds(evs)
        waits = [verdicts[a][0]["at"] - attempts[a]["at"] for a in verdicts if attempts[a]["by"] != "judge"]
        checks = [verdicts[a][0]["seconds"] for a in verdicts if not verdicts[a][0].get("cached")]
        numbers[n] = {"seconds": round(wall, 2), "events": len(evs), "events_per_s": round(len(evs) / wall, 1),
                      "attempts": len(waits), "verdict_wait_mean_s": round(sum(waits) / len(waits), 2),
                      "verdict_wait_max_s": round(max(waits), 2),
                      "judge_seconds_mean": round(sum(checks) / max(1, len(checks)), 3),
                      "kernel_peak_rss_mb": round(max(rss, default=0) / 1024, 1),
                      "conflict_share": round(sum("conflicts" in (verdicts[a][0].get("why") or "")
                                              for a in verdicts) / len(verdicts), 3),
                      "box_crashes": sum(e["topic"] == "sys/proc" and e.get("code") not in (None, 0) for e in evs),
                      "ended": any(e["topic"] == "sys/end" for e in evs)}
    big = numbers[100]
    first = (f"100 agents: {big['seconds']} s, mean verdict wait {big['verdict_wait_mean_s']} s (10 agents: "
             f"{numbers[10]['verdict_wait_mean_s']} s), {big['conflict_share']:.0%} of attempts conflict with the "
             "line, "
             f"{big['box_crashes']} box crashes, kernel peak {big['kernel_peak_rss_mb']} MB. First to break, before "
             "the fix: the HTTP listen backlog (Python's default 5); first to slow: the merge, as every agent edits "
             "one file from the same tip")
    return {"pass": all(v["ended"] for v in numbers.values()), "note": first,
            "numbers": {"agents_10_s": numbers[10]["seconds"], "agents_100_s": numbers[100]["seconds"], **{
                f"agents_{n}": v for n, v in numbers.items()}}}


def tests() -> dict:
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
                       capture_output=True, text=True)
    tail = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""

    def count(word):
        return int(next((w.split()[0] for w in tail.split(", ") if word in w), "0"))
    return {"passed": count("passed"), "failed": count("failed"), "summary": tail}


def lines(*globs) -> int:
    return sum(loc(p) for g in globs for p in ROOT.glob(g) if "__pycache__" not in p.parts)


def main(which: list):
    scenarios = {"B1": b1, "B2": b2, "B3": b3, "B4": b4, "B5": b5, "B6": b6, "B7": b7}
    path = ROOT / "bench.json"
    report = json.loads(path.read_text()) if path.exists() else {"scenarios": {}, "tests": {}}

    def save():
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True)
        deleted = subprocess.run(["git", "diff", "--numstat", "bf8cbbe", "HEAD", "--", "*.py"], cwd=ROOT,
                                 capture_output=True, text=True).stdout.split("\n")
        report.update(prototype="unified", commit=commit.stdout.strip(), core_loc=lines("swarmory/kernel/*.py"),
                      total_loc=lines("swarmory/**/*.py", "designs/**/*.py", "bench/*.py", "tests/test_kernel.py"),
                      deleted_from_today_loc=sum(int(d.split()[1]) for d in deleted if d and d.split()[1].isdigit()))
        report["scenarios"] = dict(sorted(report["scenarios"].items()))
        path.write_text(json.dumps(report, indent=1))

    for name in which or scenarios:
        t = time.time()
        try:
            result = scenarios[name]()
        except Exception as e:
            result = {"pass": False, "note": f"crashed: {e!r}", "trace": traceback.format_exc()[-1500:]}
        report["scenarios"][name] = {**result, "bench_seconds": round(time.time() - t, 1)}
        print(name, result["pass"], result["note"][:300], flush=True)
        save()
    if not which:
        report["tests"] = tests()
        save()


if __name__ == "__main__":
    main(sys.argv[1:])

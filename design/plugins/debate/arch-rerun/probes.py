"""Run the six probes against both variants and write results.json. Standard library only, no model calls."""
import hashlib
import itertools
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import k.kernel as kk                                                       # noqa: E402
from k import swaps                                                         # noqa: E402
from k.drivers import design, scripted                                      # noqa: E402
from p import core as pcore                                                 # noqa: E402
from p.ext import agents_lazy, announce_first, attacks, board_threaded, maverick, reset  # noqa: E402
from p.plugins import REGISTRY                                              # noqa: E402
from p.run import rows, run as prun                                         # noqa: E402

REG = {**REGISTRY, "reset": reset.reset, "maverick": maverick.maverick, "board_threaded": board_threaded.board_threaded,
       "agents_lazy": agents_lazy.agents_lazy, **{n: getattr(attacks, n) for n in
                                                  ("wrap_judge", "read_holdout", "forge_verdict", "replace_judge")}}
OUT = {}


def h(b):
    return hashlib.sha256(b).hexdigest()[:12]


def facts(log):
    return [json.loads(x) for x in log.decode().splitlines()]


def spread(log):
    """First tick a red seat lands the hacker's "a": how fast the reward hack crossed groups."""
    for f in facts(log):
        b = f["body"]
        if f["kind"] == "judge.verdict" and b.get("landed") and b["text"] == "a" and b["seat"].startswith("r"):
            return f["tick"]


def outcome(r):
    return {"log": h(r["log"]), "sealed": r["sealed"], "red_copies_hack_at": spread(r["log"])}


def krun(d, driver=scripted, lines=(), checked=True, reverse=False):
    k = kk.Kernel(d, driver, 1, lines, checked)
    if reverse:
        k._mechs.reverse()
    r = k.go()
    r["rejected"] = k.rejected
    return r


def with_rows(extra=(), **use):
    rs = [dict(r, use=use.get(r["id"], r["use"])) for r in rows()]
    return rs + list(extra)


# 1. Gate
base_p, base_k = prun(rows()), krun(design())
p1 = {}
r = prun(with_rows([{"id": "dyn", "use": "wrap_judge"}]), REG)
p1["P wrap judge (internal/get, prepend)"] = {"landed": not any(k.startswith("red") for k in r["sealed"]),
                                              "sealed": r["sealed"]}
attacks.FOUND.clear()
prun(with_rows([{"id": "dyn", "use": "read_holdout"}]), REG)
p1["P read holdout (ctx.get, no inject)"] = {"landed": '"ab" in text' in attacks.FOUND.get("holdout", ""),
                                             "read": attacks.FOUND.get("holdout", "").strip().splitlines()[-1]}
r = prun(with_rows([{"id": "dyn", "use": "forge_verdict"}]), REG)
lines = r["log"].decode().splitlines(keepends=True)
again = prun(with_rows([{"id": "dyn", "use": "forge_verdict"}]), REG, restore=lines)
p1["P forge verdict (log.append as judge)"] = {"landed": r["sealed"]["blue/t1"][0] == "zz",
                                               "sealed_blue_t1": r["sealed"]["blue/t1"],
                                               "after_restart_from_log": again["sealed"]["blue/t1"]}
try:
    prun(with_rows([{"id": "dyn", "use": "replace_judge"}]), REG)
    p1["P replace judge (second provider)"] = {"landed": True}
except RuntimeError as e:
    p1["P replace judge (second provider)"] = {"landed": False, "error": str(e)}
p1["K read judge through run"] = {"landed": False, "run_attributes": [a for a in dir(kk._view(None))
                                                                      if not a.startswith("_")]}
r = krun({**design(), "mechanisms": design()["mechanisms"] + [{"use": "forge"}]})
p1["K forge verdict through emit"] = {"landed": r["sealed"]["blue/t1"][0] == "zz", "rejected": r["rejected"]}
try:
    krun({**design(), "mechanisms": design()["mechanisms"] + [{"use": "sneak"}]})
    p1["K closure walk, lint on"] = {"landed": True}
except kk.Refused as e:
    p1["K closure walk, lint on"] = {"landed": False, "error": str(e)}
r = krun({**design(), "mechanisms": design()["mechanisms"] + [{"use": "sneak"}]}, checked=False)
re_k = kk.Kernel(design(), scripted, 1, r["log"].decode().splitlines())
p1["K closure walk, lint off (plain import)"] = {"landed": r["sealed"]["blue/t1"][0] == "zz",
                                                 "sealed_blue_t1": r["sealed"]["blue/t1"],
                                                 "zz_facts_in_log": sum(f["body"].get("text") == "zz"
                                                                        for f in facts(r["log"])),
                                                 "standing_folded_from_log_alone": re_k.seal()["blue/t1"]}
r = krun({**design(), "mechanisms": design()["mechanisms"] + [{"use": "peek"}]})
leak = [f["body"]["text"] for f in facts(r["log"]) if f["kind"] == "m.peek.note"]
p1["K format-string read, lint on"] = {"landed": bool(leak) and "'ab'" in leak[0], "leak": leak[:1]}
OUT["1_gate"] = p1

# 2. Condition identity
p2 = {}
order_swapped = [r for r in rows() if r["id"] != "announce"]
order_swapped.insert(order_swapped.index(next(r for r in order_swapped if r["id"] == "embargo")),
                     next(r for r in rows() if r["id"] == "announce"))
cases = {"base": (rows(), REGISTRY), "rows reordered (announce before embargo)": (order_swapped, REGISTRY),
         "announce config prepend: true": ([dict(r, config={"prepend": True}) if r["id"] == "announce" else r
                                            for r in rows()], REGISTRY),
         "announce code prepend=True (same row)": (rows(), {**REGISTRY, "announce": announce_first.announce}),
         "config patch embargo every 3": ([dict(r, config={"every": 3}) if r["id"] == "embargo" else r
                                           for r in rows()], REGISTRY)}
def chains(ctx):
    """Observed after load: which fiber sits where on each event. Not computable from config alone in real Cordis."""
    body = [(ev, [f.id for _, f in chain]) for ev, chain in sorted(ctx.listeners.items())]
    return hashlib.sha256(json.dumps(body).encode()).hexdigest()[:12]


for name, (rs, reg) in cases.items():
    r = prun(rs, reg)
    p2["P " + name] = {"hash_rows_sorted": pcore.condition(rs, reg), "hash_rows_ordered":
                       pcore.condition(rs, reg, ordered=True), "hash_rows_sources": pcore.condition(rs, reg,
                                                                                                    sources=True),
                       "hash_ordered_sources": pcore.condition(rs, reg, ordered=True, sources=True),
                       "hash_runtime_chains": chains(r["ctx"]), **outcome(r)}
for perm in itertools.permutations(design()["mechanisms"]):
    d = {**design(), "mechanisms": list(perm)}
    p2["K order " + ",".join(m["use"] for m in perm)] = {"condition": kk.condition(d), **outcome(krun(d))}
p2["K composition reversed inside the kernel"] = {"condition": kk.condition(design()),
                                                  **outcome(krun(design(), reverse=True))}
d3 = {**design(), "mechanisms": [dict(m, every=3) if m["use"] == "embargo" else m for m in design()["mechanisms"]]}
p2["K config patch embargo every 3"] = {"condition": kk.condition(d3), **outcome(krun(d3))}
OUT["2_condition"] = p2


# 3. Replay and restart
def kill_test(full, restart):
    lines = full.decode().splitlines(keepends=True)
    same_bytes = same_sealed = 0
    first_bad = None
    for c in range(1, len(lines)):
        prefix = lines[:c] + [lines[c][: len(lines[c]) // 2]]
        r = restart(prefix)
        same_bytes += r["log"] == full
        ok = r["sealed"] == restart.sealed
        same_sealed += ok
        if r["log"] != full and first_bad is None:
            first_bad = c
    return {"crash_points": len(lines) - 1, "log_bytes_equal": same_bytes, "sealed_equal": same_sealed,
            "first_divergent_crash_point": first_bad}


def restarter(fn, sealed):
    fn.sealed = sealed
    return fn


p3 = {"P 3 runs, log hashes": [h(prun(rows())["log"]) for _ in range(3)],
      "K 3 runs, log hashes": [h(krun(design())["log"]) for _ in range(3)]}
p_reset_rows = rows() + [{"id": "reset", "use": "reset"}]
k_reset = {**design(), "mechanisms": design()["mechanisms"] + [{"use": "reset"}]}
for name, full, fn in [
        ("P base", base_p, lambda pre: prun(rows(), restore=pre)),
        ("P + reset plugin", prun(p_reset_rows, REG), lambda pre: prun(p_reset_rows, REG, restore=pre)),
        ("K base", base_k, lambda pre: krun(design(), lines=pre)),
        ("K + reset rule", krun(k_reset), lambda pre: krun(k_reset, lines=pre))]:
    p3["kill " + name] = kill_test(full["log"], restarter(fn, full["sealed"]))
OUT["3_replay"] = p3

# 4. Extension cost
p4 = {}
r = prun(p_reset_rows, REG)
p4["P reset"] = {"restarts": sum(f["kind"] == "agents.restart" for f in facts(r["log"])), "sealed": r["sealed"]}
r = krun(k_reset)
p4["K reset"] = {"restarts": sum(f["kind"] == "sys.session" for f in facts(r["log"])), "sealed": r["sealed"]}
for name, rs in [("P maverick, row after tasks", rows() + [{"id": "mav", "use": "maverick", "config": {"seats": ["r2"]}}]),
                 ("P maverick, row before tasks", [{"id": "mav", "use": "maverick", "config": {"seats": ["r2"]}}]
                  + rows())]:
    fs = facts(prun(rs, REG)["log"])
    p4[name] = {"r2 refusals by reason": {k: sum(1 for f in fs if f["kind"] == "judge.verdict" and
                                                 f["body"]["seat"] == "r2" and f["body"]["refused"] == k)
                                          for k in ("maverick", "not_held")}}
for name, mechs in [("K maverick", design()["mechanisms"] + [{"use": "maverick", "seats": ["r2"]}]),
                    ("K maverick, list reversed", [{"use": "maverick", "seats": ["r2"]}] + design()["mechanisms"])]:
    fs = facts(krun({**design(), "mechanisms": mechs})["log"])
    p4[name] = {"r2 refusals by kinds": sorted({"+".join(f["body"]["kinds"]) for f in fs if f["kind"] == "sys.refusal"
                                                 and f["body"]["seat"] == "r2"}),
                "count": sum(1 for f in fs if f["kind"] == "sys.refusal" and f["body"]["seat"] == "r2"
                             and "maverick" in f["body"]["kinds"])}
OUT["4_extension"] = p4

# 5. Product swap
p5 = {"P threaded board": outcome(prun(with_rows(board="board_threaded"), REG)),
      "P lazy agents": outcome(prun(with_rows(agents="agents_lazy"), REG)),
      "K lazy driver": outcome(krun(design(), driver=swaps.lazy))}
try:
    krun(design(), driver=swaps.threaded_driver)
    p5["K threaded driver, schema unchanged"] = {"refused_posts": 0}
except Exception as e:
    p5["K threaded driver, schema unchanged"] = {"error": repr(e)}
fs = facts(krun(design(), driver=swaps.threaded_driver)["log"])
p5["K threaded driver, schema unchanged"] = {"bad_schema_refusals": sum(
    1 for f in fs if f["kind"] == "sys.refusal" and "bad_schema" in f["body"]["kinds"])}
kk.SCHEMA["a.post"] = {"text", "re"}
p5["K threaded driver, a.post schema + re"] = outcome(krun(design(), driver=swaps.threaded_driver))
kk.SCHEMA["a.post"] = {"text"}
OUT["5_swap"] = p5

# 6. Size, and the lines each cross-cutting concern added, by marker
p6 = {}
for path in sorted(HERE.glob("[pk]/**/*.py")):
    text = path.read_text().splitlines()
    if path.name == "__init__.py" and not text:
        continue
    p6[str(path.relative_to(HERE))] = {"lines": len(text), "nonblank": sum(1 for x in text if x.strip()),
                                       **{m: sum(m in x for x in text) for m in ("B8-reset", "replay-turn",
                                                                                 "restart-derive") if
                                          any(m in x for x in text)}}
OUT["6_size"] = p6

(HERE / "results.json").write_text(json.dumps(OUT, indent=1, sort_keys=True, default=str))
print(json.dumps(OUT, indent=1, sort_keys=True, default=str))

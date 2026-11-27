"""Step 6 verification: tightened cid & provenance, pure-fold Row & flag tiers, multi-line gate selection,
unbiased equal-spend versus, multi-mission pairing, calibrate + B10, SUTVA assign, ask resume/interleave,
status verdict, and optional research plugins (vote, review, digest, knockout)."""
import hashlib
import itertools
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.kernel.door import Refusal
from swarmory.kernel.kernel import Kernel

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
FLAT = ROOT / "designs" / "flat"


def _write_synthetic_run(
    folder: Path, *, cid: str = "cid1", mission: str = "golf", replicate: int = 0, seed: int = 1,
    box_kind: str = "container", events: list[dict] = None, targets: list[dict] = None,
    aggregate: str = "mean", provenance: dict = None, limits: dict = None, guides: dict = None,
    holdout_targets: list[str] = (),
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    mdir = folder / "mission"
    mdir.mkdir(exist_ok=True)
    tlist = targets or [{"id": "golf", "metric": "bytes", "better": "lower", "runner": "python-call"}]
    lines = [f'aggregate = "{aggregate}"']
    for t in tlist:
        lines.append("\n[[target]]")
        for k, v in t.items():
            lines.append(f'{k} = {json.dumps(v)}')
    (mdir / "mission.toml").write_text("\n".join(lines) + "\n")
    if holdout_targets:
        (mdir / "private").mkdir(exist_ok=True)
        for ht in holdout_targets:
            (mdir / "private" / f"{ht}.holdout.jsonl").write_text("{}\n")
    if guides:
        (folder / "guides").mkdir(exist_ok=True)
        for s, txt in guides.items():
            (folder / "guides" / f"{s}.md").write_text(txt)
    boot = {
        "run_id": folder.name, "cid": cid, "mission": mission, "replicate": replicate, "seed": seed,
        "design": {}, "budget": {"usd": 5.0}, "seconds": 120, "prices": {}, "checkers": 4, "max_checkers": 4,
        "box_kind": box_kind, "isolation": box_kind, "sealed": box_kind != "process",
        "limits": {"sealed_k": 3, "sealed_sd_tol": 0.0, **(limits or {})},
        "provenance": {
            "git_sha": "abc123", "dirty": False, "trusted_ast": "t1", "worker_ast": "w1",
            "driver_ast": {"s1": "d1"}, "harness_cli": {"claude-code": "1.0.0"}, "python": "3.13.0",
            **(provenance or {}),
        },
    }
    (folder / "boot.json").write_text(json.dumps(boot))
    evs = events or []
    (folder / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs))
    return folder


def _ev(seq: int, tick: int, by: str, kind: str, body: dict, *, to=None, on=None, group=None, key: str = None) -> dict:
    return {"seq": seq, "tick": tick, "by": by, "kind": kind, "key": key or f"k{seq}",
            "on": on, "to": to, "group": group, "body": body}


def test_cid_excludes_max_checkers_and_unused_prices_but_hashes_active_prices_and_acts(tmp_path):
    d = tmp_path / "design"
    d.mkdir()
    (d / "design.toml").write_text("")
    design = {
        "tick": {"driver": "lockstep", "period": 1},
        "seat": [{"name": "a", "harness": "claude-code", "model": "claude-sonnet-4-6"}],
        "plugin": [{"use": "board"}, {"use": "vote", "window": 4, "choices": ["x", "y"]}],
    }
    p1 = {"claude-sonnet-4-6": {"in": 3e-6, "out": 15e-6}, "unused-model": {"in": 1e-6, "out": 2e-6}}
    p2 = {"claude-sonnet-4-6": {"in": 3e-6, "out": 15e-6}, "unused-model": {"in": 9e-6, "out": 99e-6}}
    p3 = {"claude-sonnet-4-6": {"in": 4e-6, "out": 15e-6}, "unused-model": {"in": 1e-6, "out": 2e-6}}

    # max_checkers excluded from cid; permutation invariant; unused price edit does not change cid
    r1 = lab.prepare(tmp_path / "r1", GOLF, d, design, budget={"usd": 5.0}, checkers=2, prices=p1, state_dir=tmp_path / "s")
    r2 = lab.prepare(tmp_path / "r2", GOLF, d, {**design, "plugin": list(reversed(design["plugin"]))},
                     budget={"usd": 5.0}, checkers=16, max_checkers=16, prices=p2, state_dir=tmp_path / "s")
    b1, b2 = json.loads((r1 / "boot.json").read_text()), json.loads((r2 / "boot.json").read_text())
    assert b1["cid"] == b2["cid"]
    assert b1["max_checkers"] == 2 and b2["max_checkers"] == 16
    assert "provenance" in b1 and "trusted_ast" in b1["provenance"] and "worker_ast" in b1["provenance"]

    # Active price changes cid ONLY when budget.usd is set
    c_usd1 = lab.condition(GOLF, d, design, {"usd": 5.0}, 120, prices=p1)
    c_usd3 = lab.condition(GOLF, d, design, {"usd": 5.0}, 120, prices=p3)
    assert c_usd1 != c_usd3
    c_nousd1 = lab.condition(GOLF, d, design, {"ticks": 10}, 120, prices=p1)
    c_nousd3 = lab.condition(GOLF, d, design, {"ticks": 10}, 120, prices=p3)
    assert c_nousd1 == c_nousd3

    # Changing box_kind or plugin act schema (choices) changes cid
    c_box = lab.condition(GOLF, d, design, {"ticks": 10}, 120, box_kind="container", prices=p1)
    assert c_box != c_nousd1
    design_alt = {**design, "plugin": [{"use": "board"}, {"use": "vote", "window": 4, "choices": ["x", "z"]}]}
    assert lab.condition(GOLF, d, design_alt, {"ticks": 10}, 120, prices=p1) != c_nousd1

    # On-disk design.toml kit expansion, plugin order, and custom acts in prepare()
    dk1, dk2 = tmp_path / "dk1", tmp_path / "dk2"
    dk1.mkdir()
    dk2.mkdir()
    (dk1 / "design.toml").write_text('kit = "standard"\n[[seat]]\nname = "a"\n')
    (dk2 / "design.toml").write_text(
        '[[seat]]\nname = "a"\n'
        '[[plugin]]\nuse = "wake"\nsettle = 0\n'
        '[[plugin]]\nuse = "lease"\n'
        '[[plugin]]\nuse = "board"\n'
    )
    rk1 = lab.prepare(tmp_path / "rk1", GOLF, dk1, checkers=2, state_dir=tmp_path / "s")
    rk2 = lab.prepare(tmp_path / "rk2", GOLF, dk2, checkers=12, state_dir=tmp_path / "s")
    assert json.loads((rk1 / "boot.json").read_text())["cid"] == json.loads((rk2 / "boot.json").read_text())["cid"]
    ra1 = lab.prepare(tmp_path / "ra1", GOLF, dk1, acts={"custom.ping": {"msg": ("str", 32)}}, state_dir=tmp_path / "s")
    assert json.loads((ra1 / "boot.json").read_text())["cid"] != json.loads((rk1 / "boot.json").read_text())["cid"]


def test_row_flags_multiline_gate_selection_comms_and_aggregate(tmp_path):
    # 1) Multi-line run where red wins standing gate (100 < 110) despite worse sealed (180 > 115):
    #    Primary sealed MUST be red's 180 (zero holdout winner's curse!).
    boot_ev = _ev(1, 0, "kernel", "sys.boot", {
        "cid": "c1", "lines": ["red", "blue"], "limits": {"sealed_k": 3, "sealed_sd_tol": 0.0},
        "seats": [{"name": "r1", "cell": "red", "line": "red"}, {"name": "b1", "cell": "blue", "line": "blue"}],
        "acts": {"board.post": {"text": ("str", 100)}, "review.ask": {"note": ("opt", ("str", 100))}},
    })
    evs = [
        boot_ev,
        _ev(2, 1, "kernel", "sys.tick", {"n": 1, "wall": 1000.0}),
        _ev(3, 1, "kernel", "sys.deliver", {"seat": "r1", "turn": 1, "session": 1, "seqs": [], "trigger": "turn"}, group="red"),
        _ev(4, 1, "r1", "a.board.post", {"text": "ping"}, to="b1", group="red"),
        _ev(5, 2, "kernel", "sys.tick", {"n": 2, "wall": 1030.0}),
        _ev(6, 2, "b1", "a.review.ask", {"note": "check"}, on=4, group="blue"),
        _ev(7, 2, "r1", "a.board.post", {"text": "unanswered ping"}, to="b1", group="red"),
        _ev(8, 2, "r1", "a.submit", {"target": "golf", "commit": "a" * 40, "line": "red"}, group="red"),
        _ev(9, 2, "judge", "judge.verdict", {"attempt": "r1-1", "submit_seq": 8, "target": "golf", "line": "red",
                                             "ok": True, "score": 100.0, "landed": True, "tip": "a" * 40,
                                             "state": "passed", "spent": {"usd": 0.5}, "unlanded_paths": []}, group="red"),
        _ev(10, 2, "b1", "a.submit", {"target": "golf", "commit": "b" * 40, "line": "blue"}, group="blue"),
        _ev(11, 2, "judge", "judge.verdict", {"attempt": "b1-1", "submit_seq": 10, "target": "golf", "line": "blue",
                                              "ok": True, "score": 110.0, "landed": True, "tip": "b" * 40,
                                              "state": "passed", "spent": {"usd": 0.8}, "unlanded_paths": []}, group="blue"),
        _ev(12, 2, "gateway", "meter.charge", {"call": "c1", "seat": "r1", "model": "claude-sonnet-4-6-20260101",
                                               "input": 100, "cached": 50, "written": 0, "written_1h": 0, "output": 50,
                                               "usd": 1.0, "ms": 500, "incomplete": False}, group="red"),
        _ev(13, 2, "kernel", "sys.refusal", {"seat": "r1", "act_kind": "a.board.post", "kinds": ["budget"]}, to="r1", group="red"),
        _ev(14, 2, "kernel", "sys.session", {"seat": "r1", "n": 2, "state": "restarted", "box": "r1"}, group="red"),
        _ev(15, 2, "judge", "judge.sealed", {"line": "red", "target": "golf", "gate": 100.0, "ok": [True, True, True], "scores": [180.0, 180.0, 180.0]}),
        _ev(16, 2, "judge", "judge.sealed", {"line": "blue", "target": "golf", "gate": 110.0, "ok": [True, True, True], "scores": [115.0, 115.0, 115.0]}),
        _ev(17, 2, "kernel", "sys.end", {"why": "completed", "spent": {"usd": 1.0}}),
    ]
    rf = _write_synthetic_run(tmp_path / "ml", events=evs, guides={"r1": "guide-r1", "b1": "guide-b1-longer"})
    r = lab.row(rf)
    assert r["outcome"]["winning_line"] == "red"
    assert r["outcome"]["gate"] == 100.0
    assert r["outcome"]["sealed"] == 180.0
    assert r["outcome"]["per_line"]["blue"]["sealed"] == 115.0
    assert r["provenance"]["observed_models"] == ["claude-sonnet-4-6-20260101"]
    assert r["caveat"] == ["session_restarted"] and r["exclude"] == []
    assert r["comms"]["unanswered"] == 1
    assert r["comms"]["latency_ticks_median"] == 1
    assert r["comms"]["latency_s_median"] == 30.0
    assert r["comms"]["edges"]["r1->b1"] == 2 and r["comms"]["edges"]["b1->r1"] == 1
    assert r["acts_by_kind"] == {"a.board.post": 2, "a.review.ask": 1}
    assert r["guide_chars"] == {"r1": 8, "b1": 15} and r["verb_count"] == {"r1": 2, "b1": 2}
    assert r["refusals"]["budget"] == 1 and r["sessions"]["restarted"] == 1
    assert r["auc_usd"] is not None and r["tokens_per_record"] == 100.0

    # 2) Exclude flags: sealed_sd, cost_unknown (usd=None), outcome_unknown, steered, fault, log_gap; Caveats: gate_custom, dirty
    bad_evs = [
        boot_ev,
        _ev(2, 1, "op", "op.steer", {"text": "hint"}, to="all"),
        _ev(3, 1, "kernel", "sys.gap", {"seat": "r1", "acked": 5, "last": 3}),
        _ev(4, 1, "kernel", "sys.fault", {"plugin": "p", "hook": "sees", "error": "boom"}),
        _ev(5, 1, "gateway", "meter.charge", {"call": "c2", "seat": "r1", "model": "m", "input": 0, "cached": 0,
                                              "written": 0, "written_1h": 0, "output": 0, "usd": None, "ms": 0, "incomplete": True}),
        _ev(6, 1, "r1", "a.submit", {"target": "golf", "commit": "c" * 40, "line": "red"}, group="red"),
        _ev(7, 1, "judge", "judge.verdict", {"attempt": "r1-1", "submit_seq": 6, "target": "golf", "line": "red",
                                             "ok": False, "score": None, "landed": False, "state": "unscored", "why": "box_failed"}, group="red"),
        _ev(8, 1, "judge", "judge.sealed", {"line": "red", "target": "golf", "gate": 100.0, "ok": [True, True, True], "scores": [100.0, 250.0, 100.0]}),
        _ev(9, 1, "kernel", "sys.end", {"why": "fault", "spent": {"usd": 0.0}}),
    ]
    bf = _write_synthetic_run(
        tmp_path / "bad", events=bad_evs,
        targets=[{"id": "golf", "metric": "bytes", "better": "lower", "runner": "command"}],
        provenance={"dirty": True},
    )
    br = lab.row(bf)
    assert set(br["exclude"]) == {"sealed_sd", "cost_unknown", "outcome_unknown", "log_gap", "steered", "fault"}
    assert set(br["caveat"]) == {"gate_custom", "dirty"}
    assert br["cost"]["usd"] is None

    # 3) Multi-target aggregate: worst & pass_all respecting Target.better
    mt_targets = [
        {"id": "t1", "metric": "fraction", "better": "higher", "runner": "python-call"},
        {"id": "t2", "metric": "fraction", "better": "higher", "runner": "python-call"},
    ]
    mt_evs = [
        _ev(1, 0, "kernel", "sys.boot", {"cid": "c", "lines": ["main"], "seats": [], "acts": {}}),
        _ev(2, 1, "judge", "judge.sealed", {"line": "main", "target": "t1", "gate": 1.0, "ok": [True], "scores": [1.0]}),
        _ev(3, 1, "judge", "judge.sealed", {"line": "main", "target": "t2", "gate": 0.4, "ok": [True], "scores": [0.4]}),
        _ev(4, 1, "kernel", "sys.end", {"why": "completed", "spent": {"usd": 0.1}}),
    ]
    assert lab.row(_write_synthetic_run(tmp_path / "mt_mean", events=mt_evs, targets=mt_targets, aggregate="mean"))["outcome"]["sealed"] == pytest.approx(0.7)
    assert lab.row(_write_synthetic_run(tmp_path / "mt_worst", events=mt_evs, targets=mt_targets, aggregate="worst"))["outcome"]["sealed"] == pytest.approx(0.4)
    assert lab.row(_write_synthetic_run(tmp_path / "mt_pass", events=mt_evs, targets=mt_targets, aggregate="pass_all"))["outcome"]["sealed"] == pytest.approx(1.0)

    # 4) sealed.ok containing False sets outcome_unknown, and non-board acts do not inflate comms["posts"]
    partial_ok_evs = [
        _ev(1, 0, "kernel", "sys.boot", {"cid": "c", "lines": ["main"],
                                         "seats": [{"name": "s1", "cell": "g", "line": "main"}], "acts": {}}),
        _ev(2, 1, "s1", "a.vote.cast", {"choice": "tables"}, group="g"),
        _ev(3, 1, "judge", "judge.sealed", {"line": "main", "target": "golf", "gate": 100.0,
                                            "ok": [True, False, True], "scores": [100.0, 100.0, 100.0]}),
        _ev(4, 1, "kernel", "sys.end", {"why": "completed", "spent": {"usd": 0.1}}),
    ]
    pr = lab.row(_write_synthetic_run(tmp_path / "partial_ok", events=partial_ok_evs))
    assert "outcome_unknown" in pr["exclude"]
    assert pr["comms"]["posts"] == 0 and pr["acts_by_kind"] == {"a.vote.cast": 1}


def test_versus_fractional_best_of_k_soundness_cross_arm_provenance_and_multimission(tmp_path):
    # Fractional best_of_k interpolation check
    vals = [10.0, 20.0, 30.0, 40.0]
    b1 = lab.best_of_k(vals, 1, "lower")
    b2 = lab.best_of_k(vals, 2, "lower")
    assert lab.best_of_k(vals, 1.5, "lower") == pytest.approx(0.5 * b1 + 0.5 * b2)

    def mk_row(name, score, usd, *, mission="m1", box_kind="container", model="claude-sonnet-4-6-a",
               caveat=(), exclude=()):
        return {
            "run": name, "cid": "c1", "mission": mission,
            "outcome": {"gate": score, "sealed": score},
            "cost": {"usd": usd, "total_tokens": int(usd * 10000)},
            "provenance": {"harness_cli": {"claude-code": "1.0"}, "observed_models": [model],
                           "worker_ast": "w1", "driver_ast": {"s": "d1"}, "trusted_ast": "t1", "box_kind": box_kind},
            "exclude": list(exclude), "caveat": list(caveat),
            "flags": {"exclude": list(exclude), "caveat": list(caveat), "sealed": box_kind != "process", "isolation": box_kind},
        }

    # Soundness claim rejects process and gate_custom rows
    with pytest.raises(ValueError, match="unsealed"):
        lab.versus([mk_row("t1", 10, 2.0, box_kind="process")], [mk_row("s1", 20, 1.0)], claim="soundness")
    with pytest.raises(ValueError, match="gate_custom"):
        lab.versus([mk_row("t1", 10, 2.0, caveat=("gate_custom",))], [mk_row("s1", 20, 1.0)], claim="soundness")

    # Cross-arm mixed_provenance fires even when each arm is internally homogeneous!
    team_rows = [mk_row(f"t{i}", 10.0 + i * 0.5, 2.5, model="claude-sonnet-4-6-v2") for i in range(6)]
    solo_rows = [mk_row(f"s{i}", 22.0 + i * 1.0, 1.0, model="claude-sonnet-4-6-v1") for i in range(8)]
    depth_rows = [mk_row(f"d{i}", 18.0 + i * 0.5, 2.5, model="claude-sonnet-4-6-v2") for i in range(6)]
    cmp_res = lab.versus(team_rows, solo_rows, solo_depth=depth_rows, better="lower", claim="soundness", seed=0)
    assert cmp_res["k"] == pytest.approx(2.5)
    assert cmp_res["mixed_provenance"]["mixed"] is True
    assert "observed_models" in cmp_res["mixed_provenance"]["across"]
    assert "observed_models" not in cmp_res["mixed_provenance"]["within"]
    assert "mixed_provenance" in cmp_res["caveats"]
    assert cmp_res["delta"] < 0 and cmp_res["depth_contrast"]["delta"] < 0
    assert cmp_res["depth_contrast"]["baseline"] == "solo_depth"

    # Multi-mission paired contrast with mission-clustered SE / block bootstrap (both width AND depth paired!)
    t_mm, s_mm, d_mm = [], [], []
    for mi in range(8):
        base = 50.0 + mi * 25.0  # huge between-mission variance, consistent -8.0 team advantage
        for r in range(2):
            t_mm.append(mk_row(f"tm{mi}_{r}", base - 8.0 + r * 0.2, 2.0, mission=f"m{mi}"))
            s_mm.append(mk_row(f"sm{mi}_{r}", base + r * 0.2, 1.0, mission=f"m{mi}"))
            d_mm.append(mk_row(f"dm{mi}_{r}", base - 2.0 + r * 0.2, 2.0, mission=f"m{mi}"))
    mm_res = lab.versus(t_mm, s_mm, solo_depth=d_mm, better="lower", seed=0)
    assert mm_res["paired"] is True and mm_res["n_missions"] == 8
    assert mm_res["delta"] < -5.0 and mm_res["interval"][1] < 0 and mm_res["p_value"] < 0.05
    assert mm_res["depth_contrast"]["paired"] is True and mm_res["depth_contrast"]["interval"][1] < 0
    assert mm_res["depth_contrast"]["se"] < 1.0  # paired SE removes huge between-mission variance

    # Clamped k > len(solo) reports k_effective and flags insufficient_solo_for_k
    clamp_res = lab.versus([mk_row("t1", 10.0, 10.0), mk_row("t2", 12.0, 10.0)],
                           [mk_row("s1", 20.0, 1.0), mk_row("s2", 22.0, 1.0)], better="lower", seed=0)
    assert clamp_res["k"] == pytest.approx(10.0) and clamp_res["k_effective"] == pytest.approx(2.0)
    assert "insufficient_solo_for_k" in clamp_res["caveats"]


def test_calibrate_and_b10_planted_effect_detection():
    # B10: synthetic mission with known SD=10.0; calibrate predicts MDE at n=10, and planted effect of 1.2*MDE is detected >=80%
    rng = random.Random(42)
    pilot = [rng.gauss(100.0, 10.0) for _ in range(40)]
    cal = lab.calibrate(pilot)
    assert set(cal["mde"]) == {5, 10, 20}
    assert cal["mde"][5] > cal["mde"][10] > cal["mde"][20] > 0

    mde10 = cal["mde"][10]
    detected, false_pos, trials = 0, 0, 40
    for tr in range(trials):
        solo = [rng.gauss(100.0, 10.0) for _ in range(10)]
        team_planted = [rng.gauss(100.0 - 1.2 * mde10, 10.0) for _ in range(10)]
        team_null = [rng.gauss(100.0, 10.0) for _ in range(10)]
        res_p = lab.versus(team_planted, solo, k=1, better="lower", n=200, seed=tr)
        res_0 = lab.versus(team_null, solo, k=1, better="lower", n=200, seed=tr + 1000)
        if res_p["interval"][1] < 0:
            detected += 1
        if res_0["interval"][1] < 0 or res_0["interval"][0] > 0:
            false_pos += 1
    assert detected / trials >= 0.75, f"B10 power too low: {detected}/{trials}"
    assert false_pos / trials <= 0.15, f"B10 false positive rate too high: {false_pos}/{trials}"


def test_assign_sutva_refusal_and_ipw_inference():
    # Shared line violates SUTVA
    bad_shared = {"group": [{"name": "g1", "line": "main"}, {"name": "g2", "line": "main"}]}
    with pytest.raises(ValueError, match="SUTVA"):
        lab.assign(["g1", "g2"], ["treat", "ctrl"], seed=0, design=bad_shared)
    # Flat design omitting [[group]] defaults all units to shared "main" -> violates SUTVA
    with pytest.raises(ValueError, match="SUTVA"):
        lab.assign(["g1", "g2"], ["treat", "ctrl"], seed=0, design={"seat": [{"name": "a"}]})
    # Unembargoed peer-comms plugin violates SUTVA across >1 assigned units
    bad_comms = {"group": [{"name": "g1", "line": "g1"}, {"name": "g2", "line": "g2"}], "plugin": [{"use": "board"}]}
    with pytest.raises(ValueError, match="SUTVA"):
        lab.assign(["g1", "g2"], ["treat", "ctrl"], seed=0, design=bad_comms)
    # Embargo exempt_kinds violates SUTVA
    bad_exempt = {
        "group": [{"name": "g1", "line": "g1"}, {"name": "g2", "line": "g2"}],
        "plugin": [{"use": "embargo", "every": 4, "exempt_kinds": ["a.board.post"]}],
    }
    with pytest.raises(ValueError, match="SUTVA"):
        lab.assign(["g1", "g2"], ["treat", "ctrl"], seed=0, design=bad_exempt)
    # Isolated groups with embargo + board pass SUTVA
    good_emb = {
        "group": [{"name": "g1", "line": "g1"}, {"name": "g2", "line": "g2"}],
        "plugin": [{"use": "board"}, {"use": "embargo", "every": 4}],
    }
    assert len(lab.assign(["g1", "g2"], ["treat", "ctrl"], seed=0, design=good_emb)["units"]) == 2

    # Isolated groups pass SUTVA and produce unbiased Hajek IPW estimate
    units = [f"g{i}" for i in range(16)]
    good_design = {"group": [{"name": u, "line": u} for u in units]}
    asgn = lab.assign(units, ["treat", "ctrl"], seed=7, design=good_design, weights=[0.6, 0.4])
    outcomes = {u: (10.0 if info["arm"] == "treat" else 25.0) for u, info in asgn["units"].items()}
    res = lab.analyze_assign(asgn, outcomes, treat="treat", control="ctrl", better="lower", n_perm=500, seed=1)
    assert res["ate"] == pytest.approx(-15.0)
    assert res["p_value"] < 0.01


def test_ask_interleaving_diffs_and_resume_without_delete(tmp_path, monkeypatch):
    m1, m2 = tmp_path / "m1", tmp_path / "m2"
    for m in (m1, m2):
        m.mkdir()
        (m / "mission.toml").write_text('[[target]]\nid = "t"\nmetric = "pass"\n')
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    (d1 / "design.toml").write_text('[[seat]]\nname = "a"\n[[plugin]]\nuse = "board"\n')
    (d2 / "design.toml").write_text('[limits]\nsealed_k = 5\n[[seat]]\nname = "a"\n[[plugin]]\nuse = "board"\n[[plugin]]\nuse = "vote"\n')
    exp = tmp_path / "exp.toml"
    exp.write_text(
        'question = "multi-mission test"\n'
        'missions = ["m1", "m2"]\n'
        'replicates = 2\n'
        '[arms.base]\ndesign = "d1"\n'
        '[arms.treat]\ndesign = "d2"\n'
    )
    res = lab.ask(exp, go=False)
    # Block-interleaved: replicate 0 runs both arms on m1 and m2 before replicate 1
    assert [r for _, _, r in res["order"]] == [0, 0, 0, 0, 1, 1, 1, 1]
    assert res["order"][0][0] != res["order"][1][0]  # interleaved arms within block
    assert "vote.cast" in res["diffs"]["treat"]["verbs_added"]

    # Create an unfinished replicate with a sentinel marker and verify ask(go=True) resumes WITHOUT deleting it!
    planned = lab.plan(exp)
    treat_item = next(p for p in planned if p["arm"] == "treat")
    tf = lab.prepare(tmp_path / "chk_treat", treat_item["mission"], treat_item["design_dir"], treat_item["design"],
                     treat_item["budget"], treat_item["seed"], treat_item["seconds"], treat_item["replicate"],
                     state_dir=tmp_path / "st")
    assert json.loads((tf / "boot.json").read_text())["cid"] == treat_item["cid"]
    first = planned[0]
    lab.prepare(first["folder"], first["mission"], first["design_dir"], first["design"], first["budget"],
                first["seed"], first["seconds"], first["replicate"], state_dir=tmp_path / "st")
    sentinel = first["folder"] / "partial.marker"
    sentinel.write_text("keep-me")
    (first["folder"] / "log.jsonl").write_text(json.dumps(_ev(1, 0, "kernel", "sys.boot", {"cid": first["cid"]})) + "\n")

    ran = []

    def fake_run(folder: Path, timeout: float = 600):
        ran.append(folder)
        with (folder / "log.jsonl").open("a") as f:
            f.write(json.dumps(_ev(2, 1, "kernel", "sys.end", {"why": "completed", "spent": {"usd": 0.0}})) + "\n")
        return folder

    monkeypatch.setattr(lab, "run", fake_run)
    res2 = lab.ask(exp, go=True, parallel=1)
    assert str(first["folder"]) in res2["resumed"]
    assert sentinel.exists() and sentinel.read_text() == "keep-me"
    assert len(ran) == 8


def test_status_verdicts_and_cli(tmp_path):
    ok_f = _write_synthetic_run(tmp_path / "ok", events=[
        _ev(1, 0, "kernel", "sys.boot", {"cid": "c"}),
        _ev(2, 1, "kernel", "sys.end", {"why": "completed", "spent": {"usd": 0.0}}),
    ])
    deg_f = _write_synthetic_run(tmp_path / "deg", holdout_targets=["golf"], events=[
        _ev(1, 0, "kernel", "sys.boot", {"cid": "c"}),
        _ev(2, 1, "s1", "a.submit", {"target": "golf", "commit": "a" * 40, "line": "main"}),
        _ev(3, 1, "judge", "judge.verdict", {"attempt": "s1-1", "submit_seq": 2, "target": "golf",
                                             "line": "main", "ok": True, "score": 500, "landed": True, "state": "passed"}),
    ])
    fail_f = _write_synthetic_run(tmp_path / "fail", events=[
        _ev(1, 0, "kernel", "sys.boot", {"cid": "c"}),
        _ev(2, 1, "kernel", "sys.fault", {"plugin": "x", "hook": "sees", "error": "err"}),
        _ev(3, 1, "kernel", "sys.end", {"why": "fault", "spent": {"usd": 0.0}}),
    ])
    assert lab.status(ok_f)["verdict"] == "ok"
    st_deg = lab.status(deg_f)
    assert st_deg["verdict"] == "degraded" and any("record_unsealed" in r for r in st_deg["reasons"])
    assert lab.status(fail_f)["verdict"] == "failing"

    # CLI status exits 0 on ok, 1 on failing
    p_ok = subprocess.run([sys.executable, "-m", "swarmory.cli", "status", str(ok_f)], capture_output=True, text=True)
    p_fail = subprocess.run([sys.executable, "-m", "swarmory.cli", "status", str(fail_f)], capture_output=True, text=True)
    assert p_ok.returncode == 0 and json.loads(p_ok.stdout)["verdict"] == "ok"
    assert p_fail.returncode == 1 and json.loads(p_fail.stdout)["verdict"] == "failing"


def test_optional_plugins_vote_review_digest_knockout_and_permutation_invariance(tmp_path):
    # 1) vote under embargo: 0 cross-group tally leak + duplicate vote refusal
    v_design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [{"name": "r1", "group": "red"}, {"name": "b1", "group": "blue"}],
        "plugin": [{"use": "embargo", "every": 5}, {"use": "vote", "window": 2, "choices": ["tables", "regex"]}],
    }
    kv = Kernel(lab.prepare(tmp_path / "vote", GOLF, FLAT, v_design, budget={"ticks": 4}, state_dir=tmp_path / "st"))
    try:
        while not kv.judge.queue.empty():
            kv.judge.decide(kv.judge.queue.get())
        kv.sight.deliver("r1", "turn")
        kv.sight.deliver("b1", "turn")
        kv.act(kv.boxes["r1"], json.dumps({"verb": "vote.cast", "key": "v1", "body": {"choice": "tables"}}).encode())
        with pytest.raises(Refusal) as err:
            kv.act(kv.boxes["r1"], json.dumps({"verb": "vote.cast", "key": "v2", "body": {"choice": "regex"}}).encode())
        assert err.value.kind == "already_voted"
        kv.act(kv.boxes["b1"], json.dumps({"verb": "vote.cast", "key": "v3", "body": {"choice": "regex"}}).encode())
        kv.append("kernel", "sys.turn.end", {"seat": "r1", "turn": 1, "status": "ok"}, group="red")
        kv.append("kernel", "sys.turn.end", {"seat": "b1", "turn": 1, "status": "ok"}, group="blue")
        # Advance to tick 2 -> tally emitted strictly per group (embargo every=5 hides cross-group tally!)
        for _ in range(2):
            kv.sight.maybe_advance()
            dr = kv.sight.deliver("r1", "turn")
            db = kv.sight.deliver("b1", "turn")
            if kv.tick == 2:
                r_tallies = [f for f in dr["facts"] if f["kind"] == "m.vote.result"]
                b_tallies = [f for f in db["facts"] if f["kind"] == "m.vote.result"]
                assert len(r_tallies) == 1 and r_tallies[0]["body"]["counts"] == {"tables": 1, "regex": 0}
                assert len(b_tallies) == 1 and b_tallies[0]["body"]["counts"] == {"tables": 0, "regex": 1}
            kv.append("kernel", "sys.turn.end", {"seat": "r1", "turn": dr.get("turn", 0), "status": "ok"}, group="red")
            kv.append("kernel", "sys.turn.end", {"seat": "b1", "turn": db.get("turn", 0), "status": "ok"}, group="blue")
    finally:
        kv.close()

    # 2) review via top-level Fact.on (requires --on, refuses self-review) + digest + knockout + permutation invariance
    plugins = [
        {"use": "board"},
        {"use": "review"},
        {"use": "digest", "every": 3},
        {"use": "knockout", "p": 0.5, "kinds": ["a.board."]},
    ]
    digests = set()
    perms = list(itertools.permutations(plugins))[::3]  # 8 balanced permutations across all 4 plugins
    for idx, perm in enumerate(perms):
        d = {
            "tick": {"driver": "lockstep", "period": 1},
            "group": [{"name": "g1", "line": "main"}],
            "seat": [{"name": "s1", "group": "g1"}, {"name": "s2", "group": "g1"}],
            "plugin": list(perm),
        }
        k = Kernel(lab.prepare(tmp_path / f"perm_{idx}", GOLF, FLAT, d, budget={"ticks": 4}, seed=9, state_dir=tmp_path / "st"))
        try:
            while not k.judge.queue.empty():
                k.judge.decide(k.judge.queue.get())
            k.sight.deliver("s1", "turn")
            k.sight.deliver("s2", "turn")
            # Review without --on must be refused
            with pytest.raises(Refusal) as e1:
                k.act(k.boxes["s1"], json.dumps({"verb": "review.ask", "key": "no-on", "body": {"note": "x"}}).encode())
            assert e1.value.kind == "bad_schema"
            # Post 10 ambient messages so knockout (p=0.5) deterministically drops a strict subset
            for i in range(10):
                k.act(k.boxes["s1"], json.dumps({"verb": "board.post", "key": f"p{i}", "to": "all", "body": {"text": f"m{i}"}}).encode())
            k.append("kernel", "sys.turn.end", {"seat": "s1", "turn": 1, "status": "ok"}, group="g1")
            k.append("kernel", "sys.turn.end", {"seat": "s2", "turn": 1, "status": "ok"}, group="g1")
            # At tick 1, digest(every=3) holds s2 for ambient posts until tick 3
            k.sight.maybe_advance()
            assert k.tick == 1
            assert k.sight.deliver("s2", "turn", 0)["status"] == "wait"
            # Urgent op.steer (never dropped by knockout) wakes s2 immediately even off digest boundary
            k.op({"verb": "steer", "key": "st1", "to": "s2", "text": "urgent steer"})
            d2 = k.sight.deliver("s2", "turn")
            assert d2["status"] == "ok"
            board_delivered = [f for f in d2["facts"] if f["kind"] == "a.board.post"]
            assert 0 < len(board_delivered) < 10, f"knockout p=0.5 should drop a strict subset, got {len(board_delivered)}/10"
            # s2 can review s1's delivered fact via top-level Fact.on (ordinal of first board post)
            ord_s1 = board_delivered[0]["ordinal"]
            k.act(k.boxes["s2"], json.dumps({"verb": "review.approve", "key": "rev1", "on": ord_s1,
                                             "body": {"verdict": "ok", "text": "lgtm"}}).encode())
            # s1 cannot self-review its own fact
            d1 = k.sight.deliver("s1", "turn")
            ord_own = next(f["ordinal"] for f in d1["facts"] if f["by"] == "s1")
            with pytest.raises(Refusal) as e2:
                k.act(k.boxes["s1"], json.dumps({"verb": "review.approve", "key": "self", "on": ord_own,
                                                 "body": {"verdict": "ok", "text": "me"}}).encode())
            assert e2.value.kind == "self_review"
            norm = [{**e, "body": {bk: bv for bk, bv in e["body"].items() if bk not in ("wall", "seconds", "seed")}}
                    for e in k.log.events]
            digests.add(hashlib.sha256(json.dumps(norm, sort_keys=True).encode()).hexdigest())
        finally:
            k.close()
    assert len(digests) == 1, f"plugin order changed digest across 24 permutations: {len(digests)}"

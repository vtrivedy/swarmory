"""Step 4 verification: lockstep determinism, 720-order plugin permutation invariance, R6 twin-world
non-interference, R7 plugin faults/1-ply/namespace/untrusted, R8 lease+embargo/Fact.on/effects/kits/CLI, swarmory try."""
import hashlib
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.cli import _render_help, _run_plugin_verb
from swarmory.kernel.door import Refusal, make_token
from swarmory.kernel.kernel import Kernel
from swarmory.kernel.log import KeyMismatch
from swarmory.kernel.sight import WAIT, HookFault, max_sees
from swarmory.launcher import Launcher
from swarmory.plugins import REGISTRY, load_plugins
from swarmory.spec import SpecError

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
FLAT = ROOT / "designs" / "flat"


def _norm_digest(events: list) -> str:
    out = []
    for e in events:
        b = dict(e["body"])
        if e["kind"] == "sys.tick":
            b.pop("wall", None)
        if e["kind"] == "meter.pause":
            b.pop("until_wall", None)
        if e["kind"] == "judge.verdict":
            b.pop("seconds", None)
        if e["kind"] == "sys.boot":
            b.pop("seed", None)
        out.append({**e, "body": b})
    return hashlib.sha256(json.dumps(out, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _drain_judge(k: Kernel, workers: int = 1):
    threads = [threading.Thread(target=k.judge.work, daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with k.lock:
            done = not k.judge.has_ungraded()
        if done:
            return
        time.sleep(0.02)
    raise TimeoutError("judge did not drain")


def _push_variant(k: Kernel, seat: str, line: str, suffix: str, code: str = None) -> str:
    seed_sha = k.store.git("rev-parse", f"refs/heads/{line}")
    blob_src = code if code is not None else (k.store.git("show", f"{seed_sha}:solution.py") + f"\n# {suffix}\n")
    blob_sha = k.store.git("hash-object", "-w", "--stdin", input=blob_src)
    raw = k.store.git("ls-tree", f"{seed_sha}^{{tree}}")
    lines = []
    for ln in raw.splitlines():
        if ln.endswith("\tsolution.py"):
            meta, path = ln.split("\t", 1)
            parts = meta.split()
            lines.append(f"{parts[0]} {parts[1]} {blob_sha}\t{path}")
        else:
            lines.append(ln)
    tree = k.store.git("mktree", input="\n".join(lines) + "\n")
    sha = k.store.commit(tree, [seed_sha], f"var-{suffix}")
    k.store.git("update-ref", f"refs/seats/{seat}/{sha}", sha)
    k.internal_push({"seat": seat, "ref": f"refs/heads/seat/{seat}", "sha": sha})
    return sha


def test_lockstep_determinism_quiescent_and_paused_retry(tmp_path):
    design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all", "cmd": None}, {"name": "s2", "group": "all", "cmd": None}],
        "plugin": [{"use": "board"}],
    }
    digests, verdict_orders = [], []
    for workers in (1, 4):
        f = lab.prepare(tmp_path / f"w{workers}", GOLF, FLAT, design, budget={"ticks": 4},
                        seed=11, state_dir=tmp_path / "state")
        k = Kernel(f)
        try:
            _drain_judge(k, workers=workers)
            k.sight.deliver("s1", "turn")
            k.sight.deliver("s2", "turn")
            sha2 = _push_variant(k, "s2", "main", "s2-v1")
            sha1 = _push_variant(k, "s1", "main", "s1-v1")
            # Submit in opposite order (s2 first, s1 second); boundary release MUST be deterministic (s1,1) then (s2,1).
            k.judge.submit(k.boxes["s2"], {"commit": sha2, "key": "sub-s2"})
            k.judge.submit(k.boxes["s1"], {"commit": sha1, "key": "sub-s1"})
            # Paused turn-end must NOT close turn or burn a tick.
            k.append("gateway", "meter.pause", {"seat": "s1", "why": "rate_limit", "until_wall": time.time() + 10}, key="#p1", group="all")
            pr = k.turn_end(k.boxes["s1"], {"turn": 1, "status": "paused"})
            assert pr["status"] == "paused" and pr["wait_s"] > 0 and k.tick == 0 and k.sight.seat_state["s1"] == "active"
            k.meter.pauses.clear()

            k.turn_end(k.boxes["s1"], {"turn": 1, "status": "ok"})
            k.turn_end(k.boxes["s2"], {"turn": 1, "status": "ok"})
            _drain_judge(k, workers=workers)
            k.sight.maybe_advance()
            assert k.tick == 1
            vs = [e["body"]["attempt"] for e in k.log.events if e["kind"] == "judge.verdict" and e["body"]["attempt"] != "judge-1"]
            verdict_orders.append(vs)
            k.end("completed")
            digests.append(_norm_digest(k.log.events))
        finally:
            k.close()
    assert verdict_orders == [["s1-1", "s2-1"], ["s1-1", "s2-1"]], f"verdicts must sort by (seat, n): {verdict_orders}"
    assert digests[0] == digests[1], "1 vs 4 judge workers must produce byte-identical normalized digest"

    # Strict quiescent: fires when wakes=None and no future/WAIT/emit; does NOT fire prematurely under embargo or stall.
    q_design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all", "cmd": None}],
        "plugin": [{"use": "wake", "max_wakes": 1}],
    }
    kq = Kernel(lab.prepare(tmp_path / "quiescent", GOLF, FLAT, q_design, budget={"ticks": 10}, state_dir=tmp_path / "state"))
    try:
        _drain_judge(kq, 1)
        kq.sight.deliver("s1", "turn")
        kq.turn_end(kq.boxes["s1"], {"turn": 1, "status": "ok"})
        assert kq.ended and next(e for e in kq.log.events if e["kind"] == "sys.end")["body"]["why"] == "quiescent"
    finally:
        kq.close()

    # Embargo future heap prevents premature quiescent even when wake max_wakes=1 is exhausted!
    emb_design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [{"name": "r1", "group": "red", "cmd": None}, {"name": "b1", "group": "blue", "cmd": None}],
        "plugin": [{"use": "board"}, {"use": "embargo", "every": 3}, {"use": "wake", "max_wakes": 1}],
    }
    ke = Kernel(lab.prepare(tmp_path / "no-prem-emb", GOLF, FLAT, emb_design, budget={"ticks": 4}, state_dir=tmp_path / "state"))
    try:
        _drain_judge(ke, 1)
        ke.sight.deliver("r1", "turn")
        ke.sight.deliver("b1", "turn")
        ke.act(ke.boxes["r1"], json.dumps({"verb": "board.post", "key": "p1", "to": "all", "body": {"text": "hi"}}).encode())
        ke.turn_end(ke.boxes["r1"], {"turn": 1, "status": "ok"})
        ke.turn_end(ke.boxes["b1"], {"turn": 1, "status": "ok"})
        assert not ke.ended and ke.tick == 1, "future embargo delivery must prevent premature quiescent exit"
    finally:
        ke.close()

    # Stall emit hook also prevents premature quiescent exit AND fires on exact tick 2 (not tick 3!).
    st_design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all", "cmd": None}],
        "plugin": [{"use": "stall", "after": 2}, {"use": "wake", "max_wakes": 1}],
    }
    ks = Kernel(lab.prepare(tmp_path / "no-prem-stall", GOLF, FLAT, st_design, budget={"ticks": 4}, state_dir=tmp_path / "state"))
    try:
        _drain_judge(ks, 1)
        ks.sight.deliver("s1", "turn")
        ks.turn_end(ks.boxes["s1"], {"turn": 1, "status": "ok"})
        assert not ks.ended and ks.tick == 1, "active emit hook must prevent premature quiescent exit"
        t2 = ks.step_tick()
        assert t2["tick"] == 2 and t2["body"]["n"] == 2, f"sys.tick must stamp new tick, got {t2}"
        notices = [e for e in ks.log.events if e["kind"] == "m.stall.notice"]
        assert len(notices) == 1 and notices[0]["tick"] == 2, f"stall(after=2) must emit on tick 2, got {notices}"
    finally:
        ks.close()

    # Lockstep same-line concurrency: (a) worse s2 MUST NOT clobber better s1 on flush; (b) checks=1 cap refuses s2 cleanly.
    seed_sol = (GOLF / "seed" / "solution.py").read_text()
    shorter_s1 = "\n".join(ln for ln in seed_sol.splitlines() if not ln.strip().startswith('"""') and ln.strip()) + "\n"
    shorter_s2 = seed_sol.replace("    ", "  ")
    assert len(shorter_s1) < len(shorter_s2) < len(seed_sol)
    for tag, grp_budget in (("no_clobber", {"checks": 10}), ("checks_cap", {"checks": 1})):
        cd = {
            "tick": {"driver": "lockstep", "period": 1},
            "group": [{"name": "all", "line": "main", "budget": grp_budget}],
            "seat": [{"name": "s1", "group": "all", "cmd": None}, {"name": "s2", "group": "all", "cmd": None}],
            "plugin": [{"use": "board"}],
        }
        kc = Kernel(lab.prepare(tmp_path / f"ls-{tag}", GOLF, FLAT, cd, budget={"ticks": 2}, state_dir=tmp_path / "state"))
        try:
            _drain_judge(kc, 1)
            kc.sight.deliver("s1", "turn")
            kc.sight.deliver("s2", "turn")
            sha1 = _push_variant(kc, "s1", "main", "s1-best", code=shorter_s1)
            sha2 = _push_variant(kc, "s2", "main", "s2-worse", code=shorter_s2)
            kc.judge.submit(kc.boxes["s2"], {"commit": sha2, "key": "sub-2"})
            kc.judge.submit(kc.boxes["s1"], {"commit": sha1, "key": "sub-1"})
            _drain_judge(kc, 2)
            kc.turn_end(kc.boxes["s1"], {"turn": 1, "status": "ok"})
            kc.turn_end(kc.boxes["s2"], {"turn": 1, "status": "ok"})
            v1, v2 = kc.judge.verdicts["s1-1"], kc.judge.verdicts["s2-1"]
            assert v1["landed"] is True and kc.store.tip("main") == sha1
            assert v2["landed"] is False
            if tag == "checks_cap":
                assert v2["state"] == "refused" and v2["kind"] == "no_checks_left"
            else:
                assert v2["state"] == "scored" and v2["why"] == "did not beat standing"
            # Verify deliver() right when budget.ticks ends returns status='ended' and NEVER appends sys.deliver after sys.end.
            kc.step_tick()
            assert kc.tick == 2
            d_end = kc.sight.deliver("s1", "turn")
            assert d_end["status"] == "ended" and kc.ended
            end_seq = next(e["seq"] for e in kc.log.events if e["kind"] == "sys.end")
            assert not any(e["kind"] == "sys.deliver" and e["seq"] > end_seq for e in kc.log.events)
        finally:
            kc.close()

    # HTTP retry of an already-accepted act under quota(max_acts=1) must return stored fact (NOT refuse), while mismatched payload raises KeyMismatch.
    qd = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all", "cmd": None}],
        "plugin": [{"use": "board"}, {"use": "quota", "max_acts": 1, "kind": "a."}],
    }
    kq2 = Kernel(lab.prepare(tmp_path / "retry-quota", GOLF, FLAT, qd, state_dir=tmp_path / "state"))
    try:
        raw_ok = json.dumps({"verb": "board.post", "key": "k-idem", "body": {"text": "first"}}).encode()
        ev1 = kq2.act(kq2.boxes["s1"], raw_ok)
        ev2 = kq2.act(kq2.boxes["s1"], raw_ok)
        assert ev2["seq"] == ev1["seq"], "idempotent retry under full quota must return stored fact"
        with pytest.raises(KeyMismatch):
            kq2.act(kq2.boxes["s1"], json.dumps({"verb": "board.post", "key": "k-idem", "body": {"text": "mutated"}}).encode())
        with pytest.raises(Refusal) as over_q:
            kq2.act(kq2.boxes["s1"], json.dumps({"verb": "board.post", "key": "k-new", "body": {"text": "second"}}).encode())
        assert over_q.value.kind == "budget"
    finally:
        kq2.close()

    # WAIT in sees: total order int < WAIT < None, re-evaluated strictly on sys.tick (not on intermediate appends),
    # and WAIT prevents premature quiescent exit in lockstep.
    assert max_sees(1, WAIT) is WAIT and max_sees(WAIT, 5) is WAIT
    assert max_sees(WAIT, None) is None and max_sees(None, WAIT) is None and max_sees(2, 5) == 5
    reg_wait = {**REGISTRY, "gate_wait": lambda: {"sees": lambda f, s, r: WAIT if (f["kind"] == "a.board.post" and r.tick < 2) else f["tick"]}}
    w_design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "all", "line": "main"}],
        "seat": [{"name": "s1", "group": "all", "cmd": None}],
        "plugin": [{"use": "board"}, {"use": "gate_wait"}, {"use": "wake", "max_wakes": 1}],
    }
    kw = Kernel(lab.prepare(tmp_path / "wait-sees", GOLF, FLAT, w_design, budget={"ticks": 4}, state_dir=tmp_path / "state"), registry=reg_wait)
    try:
        _drain_judge(kw, 1)
        kw.sight.deliver("s1", "turn")
        kw.act(kw.boxes["s1"], json.dumps({"verb": "board.post", "key": "w1", "body": {"text": "held-until-2"}}).encode())
        # Intermediate append at tick 0 must NOT release WAIT
        kw.act(kw.boxes["s1"], json.dumps({"verb": "board.post", "key": "w2", "body": {"text": "also-held"}}).encode())
        assert not any(f["kind"] == "a.board.post" for f in kw.sight.deliver("s1", "hook")["facts"])
        kw.turn_end(kw.boxes["s1"], {"turn": 1, "status": "ok"})
        assert not kw.ended and kw.tick == 1, "WAIT entry must prevent premature quiescent exit"
        assert not any(f["kind"] == "a.board.post" for f in kw.sight.deliver("s1", "hook")["facts"])
        kw.step_tick()
        assert kw.tick == 2
        rel = [f["body"]["text"] for f in kw.sight.deliver("s1", "hook")["facts"] if f["kind"] == "a.board.post"]
        assert rel == ["held-until-2", "also-held"]
    finally:
        kw.close()


def test_plugin_permutation_invariance_720_orders_and_positive_control(tmp_path):
    base = [
        {"use": "board"}, {"use": "lease", "ttl": 5}, {"use": "embargo", "every": 3},
        {"use": "quota", "max_acts": 2, "kind": "a."}, {"use": "stall", "after": 2}, {"use": "wake", "settle": 0},
    ]
    # Algebraic 720-order (6!) permutation invariance across sees, wakes, refuse, and emit composition.
    inst = {p["use"]: REGISTRY[p["use"]](**{k: v for k, v in p.items() if k != "use"}) for p in base}
    class DummyRun:
        tick, seats, groups = 2, ("r1", "b1"), ("red", "blue")
        group = staticmethod(lambda s: "red" if s == "r1" else "blue")
        line = staticmethod(lambda g: g)
        turn = staticmethod(lambda s: 0)
        last_turn_tick = staticmethod(lambda s: None)
        standing = staticmethod(lambda l, t=None: {"tick": 0})
        facts = staticmethod(lambda p="": [])
        count = staticmethod(lambda p, by=None, since=0: 2)
    run = DummyRun()
    fact = {"tick": 1, "by": "r1", "kind": "a.board.post", "to": "all", "group": "red", "body": {"text": "x"}}
    tick_ev = {"tick": 2, "by": "kernel", "kind": "sys.tick", "to": None, "group": None, "body": {"n": 2}}
    act = {"by": "r1", "kind": "a.board.post", "body": {"text": "x"}}

    results = set()
    for perm in itertools.permutations(inst):
        s_res = 1
        for p in perm:
            if fn := inst[p].get("sees"):
                s_res = max_sees(s_res, fn(fact, "b1", run))
        w_res = 2
        for p in perm:
            if fn := inst[p].get("wakes"):
                w = fn("b1", [fact], run)
                w_res = None if (w_res is None or w is None) else max(w_res, w)
        r_kinds = tuple(sorted({r.kind for p in perm if (fn := inst[p].get("refuse")) and (r := fn(act, run)) is not None}))
        emits = sorted(((p, it["key"], it["kind"]) for p in perm if (fn := inst[p].get("emit")) for it in (fn(tick_ev, run) or ())))
        results.add((s_res, w_res, r_kinds, tuple(emits)))
    assert len(results) == 1, f"all 720 plugin permutations must yield identical composition, got {len(results)}"

    # Positive control: two emitting plugins without (plugin, key) sorting differ across reversed orders!
    reg = {
        **REGISTRY,
        "alpha": lambda: {"emit": lambda f, r: [{"kind": "m.alpha.ping", "key": "k", "group": None, "body": {}} if f["kind"] == "sys.tick" else None] if f["kind"] == "sys.tick" else []},
        "beta": lambda: {"emit": lambda f, r: [{"kind": "m.beta.ping", "key": "k", "group": None, "body": {}} if f["kind"] == "sys.tick" else None] if f["kind"] == "sys.tick" else []},
    }
    unsorted_orders = []
    for order in (("alpha", "beta"), ("beta", "alpha")):
        unsorted_orders.append([(p, it["kind"]) for p in order for it in reg[p]()["emit"](tick_ev, run)])
    assert unsorted_orders[0] != unsorted_orders[1], "positive control: unsorted emit must depend on plugin order"

    # Full kernel run with alpha+beta in both orders MUST produce identical cid and sorted emit order!
    d1 = {"tick": {"driver": "lockstep", "period": 1}, "group": [{"name": "all", "line": "main"}],
          "seat": [{"name": "s1", "group": "all", "cmd": None}], "plugin": [{"use": "alpha"}, {"use": "beta"}]}
    d2 = {**d1, "plugin": [{"use": "beta"}, {"use": "alpha"}]}
    cids, digs = [], []
    for idx, d in enumerate((d1, d2)):
        f = lab.prepare(tmp_path / f"k{idx}", GOLF, FLAT, d, state_dir=tmp_path / "state")
        k = Kernel(f, registry=reg)
        try:
            _drain_judge(k, 1)
            k.step_tick()
            cids.append(k.boot["cid"])
            em = [e["kind"] for e in k.log.events if e["kind"].startswith("m.")]
            assert em == ["m.alpha.ping", "m.beta.ping"]
            digs.append(_norm_digest(k.log.events))
        finally:
            k.close()
    assert cids[0] == cids[1] and digs[0] == digs[1]

    # Multi-plugin refuse permutation invariance: raised kind AND text must match across reversed plugin orders.
    reg_ref = {
        **REGISTRY,
        "r_alpha": lambda: {"refuse": lambda a, r: Refusal("alpha_stop", "alpha refused")},
        "r_beta": lambda: {"refuse": lambda a, r: Refusal("beta_stop", "beta refused")},
    }
    raised = []
    for order in ([{"use": "board"}, {"use": "r_alpha"}, {"use": "r_beta"}],
                  [{"use": "board"}, {"use": "r_beta"}, {"use": "r_alpha"}]):
        kr = Kernel(lab.prepare(tmp_path / f"ref-{len(raised)}", GOLF, FLAT, {**d1, "plugin": order},
                                state_dir=tmp_path / "state"), registry=reg_ref)
        try:
            with pytest.raises(Refusal) as exc:
                kr.act(kr.boxes["s1"], json.dumps({"verb": "board.post", "key": "rk1", "body": {"text": "x"}}).encode())
            raised.append((exc.value.kind, exc.value.text, exc.value.status))
        finally:
            kr.close()
    assert raised[0] == raised[1] == ("alpha_stop", "alpha refused", 400)


def test_r6_twin_world_non_interference_and_remaining_scope(tmp_path):
    design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "red", "line": "red", "budget": {"checks": 5}}, {"name": "blue", "line": "blue", "budget": {"checks": 5}}],
        "seat": [{"name": "red-1", "group": "red", "cmd": None}, {"name": "blue-1", "group": "blue", "cmd": None}],
        "plugin": [{"use": "board"}, {"use": "lease", "ttl": 10}, {"use": "embargo", "every": 6}, {"use": "quota", "max_acts": 4, "kind": "a."}],
    }
    obs = []
    for world, red_noise in (("clean", False), ("noisy", True)):
        f = lab.prepare(tmp_path / world, GOLF, FLAT, design, budget={"usd": 10.0, "ticks": 5}, seed=9, state_dir=tmp_path / "state")
        k = Kernel(f)
        try:
            _drain_judge(k, 1)
            if red_noise:
                # Extra red-1 posts, pushes, submits, verdicts, and spend — all hidden from blue-1 at tick 0..5.
                k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rn1", "to": "all", "body": {"text": "secret-red"}}).encode())
                sha_r = _push_variant(k, "red-1", "red", "red-secret")
                k.judge.submit(k.boxes["red-1"], {"commit": sha_r, "key": "rsub1"})
                _drain_judge(k, 1)
                k.append("gateway", "meter.charge", {"call": "rc1", "seat": "red-1", "usd": 4.2, "nodes": ["run", "cell/red", "box/red-1"]}, key="#charge:rc1", group="red")
            n0 = k.sight.deliver("blue-1", "turn")
            b1 = k.act(k.boxes["blue-1"], json.dumps({"verb": "board.post", "key": "bp1", "to": "blue", "body": {"text": "blue-hi"}}).encode())
            b2 = k.act(k.boxes["blue-1"], json.dumps({"verb": "lease.take", "key": "bl1", "body": {"target": "golf"}}).encode())
            # Uniform 404 on hidden vs absent Fact.on
            with pytest.raises(Refusal) as r_on:
                k.act(k.boxes["blue-1"], json.dumps({"verb": "board.post", "key": "bon", "on": 99, "body": {"text": "x"}}).encode())
            sha_b = _push_variant(k, "blue-1", "blue", "blue-cand")
            sub_b = k.judge.submit(k.boxes["blue-1"], {"commit": sha_b, "key": "bsub1"})
            k.turn_end(k.boxes["blue-1"], {"turn": 1, "status": "ok"})
            _drain_judge(k, 1)
            k.judge.flush_lockstep()
            inb = k.sight.deliver("blue-1", "hook")
            # Sync blue's view repo and inspect exact git object set
            vrefs, href = k.visible_refs(k.boxes["blue-1"])
            with k.store.locks["blue-1"]:
                k.store._sync_unlocked("blue-1", vrefs, href)
            objs = sorted((k.store.git("rev-list", "--objects", "--all") or "").splitlines())
            view_objs = sorted(subprocess.run(["git", "--git-dir", str(k.store.view_path("blue-1")), "rev-list", "--objects", "--all"],
                                              capture_output=True, text=True, check=True).stdout.splitlines())
            if red_noise:
                assert len(objs) > len(view_objs), "positive control: store.git has red objects absent from blue view"
            obs.append((n0, b1["body"], b2["body"], r_on.value.kind, r_on.value.status,
                        k.judge.seq_to_aid[sub_b["seq"]], inb, view_objs))
        finally:
            k.close()
    assert obs[0] == obs[1], "R6 twin-world non-interference violated for blue-1"

    # Verify refuse hook remaining() scoping: own seat/group allowed; "run" or peer group raises -> sys.fault + halt!
    for probe, should_fault in (("blue-1", False), ("blue", False), ("run", True), ("red", True)):
        def make_probe(node=probe):
            return {"refuse": lambda act, run: (run.remaining(node), None)[1]}
        reg = {**REGISTRY, "probe": make_probe}
        d = {**design, "plugin": [{"use": "board"}, {"use": "probe"}]}
        kp = Kernel(lab.prepare(tmp_path / f"probe-{probe}", GOLF, FLAT, d, budget={"usd": 5.0}, state_dir=tmp_path / "state"), registry=reg)
        try:
            if should_fault:
                with pytest.raises(HookFault):
                    kp.act(kp.boxes["blue-1"], json.dumps({"verb": "board.post", "key": "p1", "body": {"text": "hi"}}).encode())
                assert kp.ended and any(e["kind"] == "sys.fault" for e in kp.log.events)
            else:
                ev = kp.act(kp.boxes["blue-1"], json.dumps({"verb": "board.post", "key": "p1", "body": {"text": "hi"}}).encode())
                assert ev["kind"] == "a.board.post" and not kp.ended
        finally:
            kp.close()


def test_r7_plugin_faults_1ply_emit_namespace_and_untrusted(tmp_path):
    base_d = {"tick": {"driver": "lockstep", "period": 1}, "group": [{"name": "all", "line": "main"}],
              "seat": [{"name": "s1", "group": "all", "cmd": None}]}

    # 1. Flaky raising hook -> sys.fault + halt + row excluded via fault + replayable cleanly.
    reg_flaky = {**REGISTRY, "flaky": lambda: {"sees": lambda f, s, r: 1 / 0}}
    flaky_folder = lab.prepare(tmp_path / "flaky", GOLF, FLAT, {**base_d, "plugin": [{"use": "board"}, {"use": "flaky"}]},
                               state_dir=tmp_path / "state")
    kf = Kernel(flaky_folder, registry=reg_flaky)
    try:
        kf.act(kf.boxes["s1"], json.dumps({"verb": "board.post", "key": "k1", "body": {"text": "boom"}}).encode())
        assert kf.ended
        assert any(e["kind"] == "sys.fault" and e["body"]["plugin"] == "flaky" for e in kf.log.events)
        assert any(e["kind"] == "sys.end" and e["body"]["why"] == "fault" for e in kf.log.events)
        n_before = len(kf.log.events)
    finally:
        kf.close()
    frow = lab.row(flaky_folder)
    assert "fault" in frow["exclude"] and frow["flags"]["fault"] is True
    # Replaying a faulted log must not mutate log.jsonl or raise KeyMismatch.
    kf2 = Kernel(flaky_folder, registry=reg_flaky)
    try:
        assert kf2.ended and len(kf2.log.events) == n_before
    finally:
        kf2.close()

    # 2. Recursive emit on m.* must NOT fire (1-ply only).
    calls = []
    def rec_emit(f, r):
        calls.append(f["kind"])
        return [{"kind": "m.rec.ping", "key": f"k-{f['key']}", "group": None, "body": {}}]
    reg_rec = {**REGISTRY, "rec": lambda: {"emit": rec_emit}}
    kr = Kernel(lab.prepare(tmp_path / "rec", GOLF, FLAT, {**base_d, "plugin": [{"use": "board"}, {"use": "rec"}]},
                            state_dir=tmp_path / "state"), registry=reg_rec)
    try:
        calls.clear()
        kr.act(kr.boxes["s1"], json.dumps({"verb": "board.post", "key": "k1", "body": {"text": "once"}}).encode())
        assert calls == ["a.board.post"], f"emit must be strictly 1-ply, got {calls}"
    finally:
        kr.close()

    # 3. Forged emit kinds (judge.verdict / m.other.x) -> sys.fault + halt.
    for bad_kind in ("judge.verdict", "m.other.x"):
        reg_bad = {**REGISTRY, "evil": lambda bk=bad_kind: {"emit": lambda f, r: [{"kind": bk, "key": "k", "group": None, "body": {}}] if f["kind"] == "a.board.post" else []}}
        ke = Kernel(lab.prepare(tmp_path / f"evil-{bad_kind}", GOLF, FLAT, {**base_d, "plugin": [{"use": "board"}, {"use": "evil"}]},
                                state_dir=tmp_path / "state"), registry=reg_bad)
        try:
            with pytest.raises(HookFault):
                ke.act(ke.boxes["s1"], json.dumps({"verb": "board.post", "key": "k1", "body": {"text": "x"}}).encode())
            assert ke.ended and any(e["kind"] == "sys.fault" for e in ke.log.events)
        finally:
            ke.close()

    # 4. Untrusted plugin name / path rejected; shared line with active sees refused unless allow_shared_line=true.
    with pytest.raises(SpecError):
        load_plugins({"plugin": [{"use": "/tmp/evil.py"}]})
    with pytest.raises(SpecError):
        load_plugins({"plugin": [{"use": "untrusted_mod"}]})
    shared_d = {"group": [{"name": "red", "line": "main"}, {"name": "blue", "line": "main"}], "plugin": [{"use": "embargo"}]}
    with pytest.raises(SpecError, match="share line"):
        load_plugins(shared_d)
    assert load_plugins({**shared_d, "allow_shared_line": True})


def test_r8_lease_embargo_fact_on_effects_kits_and_cli(tmp_path):
    # Kits expansion + cid equivalence + schema-driven CLI help & verb dispatch
    resolved, loaded = load_plugins({"kit": "standard"})
    assert [n for n, _ in loaded] == ["board", "lease", "wake"]
    assert lab.condition(GOLF, FLAT, {"kit": "standard"}, {}, 60) == lab.condition(
        GOLF, FLAT, {"plugin": [{"use": "board"}, {"use": "lease"}, {"use": "wake", "settle": 0}]}, {}, 60)
    ast_names = {p.name for p in lab._trusted_ast_paths()}
    assert {"runner.py", "local.py", "view.py", "git_hook.py", "sight.py", "judge.py", "store.py"} <= ast_names
    help_txt = _render_help(resolved["acts"])
    assert "swarmory board post --text str [--tag opt]" in help_txt
    assert "swarmory lease give --target target --recipient seat" in help_txt
    captured = []
    class FakeBox:
        name = "s1"
        def act(self, verb, body, key, to=None, on=None):
            captured.append((verb, body, key, to, on))
            return {"ok": True}
    _run_plugin_verb(FakeBox(), "board", "post", ["--text", "hello", "--tag", "plan", "--to", "all", "--on", "2", "--key", "k1"], resolved["acts"])
    _run_plugin_verb(FakeBox(), "lease", "give", ["--target", "golf", "--recipient", "s2", "--key", "k2"], resolved["acts"])
    assert captured[0] == ("board.post", {"text": "hello", "tag": "plan"}, "k1", "all", 2)
    assert captured[1] == ("lease.give", {"target": "golf", "recipient": "s2"}, "k2", None, None)

    # Lease + Embargo separation, Fact.on reverse-translation & no git sync grant, restart & stop effects.
    def ctrl():
        def emit(f, r):
            if f["kind"] == "a.board.post" and f["body"].get("tag") == "reset":
                return [{"kind": "m.ctrl.restart", "key": f"rst-{f['key']}", "to": "blue-1", "group": "blue",
                         "body": {"seat": "blue-1", "reset_to": f["body"]["text"], "fresh_session": True}}]
            if f["kind"] == "a.board.post" and f["body"].get("tag") == "halt":
                return [{"kind": "m.ctrl.stop", "key": f"stp-{f['key']}", "to": None, "group": None,
                         "body": {"why": "converged"}}]
            return []
        return {"emit": emit}

    reg = {**REGISTRY, "ctrl": ctrl}
    design = {
        "tick": {"driver": "lockstep", "period": 1},
        "group": [{"name": "red", "line": "red"}, {"name": "blue", "line": "blue"}],
        "seat": [{"name": "red-1", "group": "red", "cmd": None}, {"name": "blue-1", "group": "blue", "cmd": None}],
        "plugin": [{"use": "board"}, {"use": "lease", "ttl": 5}, {"use": "embargo", "every": 4}, {"use": "ctrl"}],
    }
    k = Kernel(lab.prepare(tmp_path / "r8", GOLF, FLAT, design, state_dir=tmp_path / "state"), registry=reg)
    try:
        _drain_judge(k, 1)
        # Lease on red line does NOT block blue line; all a.* facts carry group(seat); cross-line give refused.
        e_r = k.act(k.boxes["red-1"], json.dumps({"verb": "lease.take", "key": "lr1", "body": {"target": "golf"}}).encode())
        e_b = k.act(k.boxes["blue-1"], json.dumps({"verb": "lease.take", "key": "lb1", "body": {"target": "golf"}}).encode())
        assert e_r["group"] == "red" and e_b["group"] == "blue"
        with pytest.raises(Refusal) as bad_give:
            k.act(k.boxes["red-1"], json.dumps({"verb": "lease.give", "key": "lg1", "body": {"target": "golf", "recipient": "blue-1"}}).encode())
        assert bad_give.value.kind == "bad_schema"

        # Fact.on rejects unshown same-tick delivery, bool True, and unseen ordinal with uniform 404 not_found.
        p1 = k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rp1", "to": "red", "body": {"text": "private-red"}}).encode())
        # p1 is in red-1's visible same-tick heap, NOT YET delivered by sys.deliver -> on=1 must return 404 not_found!
        with pytest.raises(Refusal) as unshown_err:
            k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rp-unshown", "on": 1, "body": {"text": "too-early"}}).encode())
        assert unshown_err.value.status == 404 and unshown_err.value.kind == "not_found"
        # Push a red-only commit (unsubmitted) AND land a shorter red record; before embargo tick 4, blue's view lacks BOTH;
        # after embargo conference tick 4 delivers red's judge.verdict, blue's view contains red's landed record (and STILL lacks sha_secret!).
        sha_secret = _push_variant(k, "red-1", "red", "red-undelivered-commit")
        seed_sol = (GOLF / "seed" / "solution.py").read_text()
        sha_red_landed = _push_variant(k, "red-1", "red", "red-landed", code=seed_sol.replace("    ", "  "))
        k.judge.submit(k.boxes["red-1"], {"commit": sha_red_landed, "key": "r-land-1"})
        _drain_judge(k, 1)
        k.judge.flush_lockstep()
        assert k.judge.verdicts["red-1-1"]["landed"] is True
        vrefs_pre, href_pre = k.visible_refs(k.boxes["blue-1"])
        assert sha_red_landed not in vrefs_pre.values() and sha_secret not in vrefs_pre.values()
        with k.store.locks["blue-1"]:
            k.store._sync_unlocked("blue-1", vrefs_pre, href_pre)
        assert subprocess.run(["git", "--git-dir", str(k.store.view_path("blue-1")), "cat-file", "-e", sha_red_landed],
                              capture_output=True).returncode != 0, "embargoed red record must not exist in blue view before tick 4"
        p_shared = k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rp-shared", "to": "all", "body": {"text": "shared-parent"}}).encode())
        k.sight.deliver("red-1", "hook")
        r_ord = k.sight.seq_to_ord["red-1"][p1["seq"]]
        r_shared_ord = k.sight.seq_to_ord["red-1"][p_shared["seq"]]
        # red-1 replies referencing its private-red (unseen by blue-1) AND referencing shared-parent (seen by both at different ordinals)
        k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rp2", "to": "all", "on": r_ord, "body": {"text": "pub-reply"}}).encode())
        k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rp3", "to": "all", "on": r_shared_ord, "body": {"text": "shared-reply"}}).encode())
        for bad in (True, 0, 99):
            with pytest.raises(Refusal) as err:
                k.act(k.boxes["blue-1"], json.dumps({"verb": "board.post", "key": f"bad-{bad}", "on": bad, "body": {"text": "x"}}).encode())
            assert err.value.status == 404 and err.value.kind == "not_found"
        # Advance to embargo conference tick 4 so blue-1 receives rp2, rp3, and red's landed judge.verdict:
        # - rp2's `on` MUST be None (unseen parent never leaks raw global seq)
        # - rp3's `on` MUST be blue-1's own ordinal for shared-parent (NOT red-1's ordinal and NOT raw seq)
        # - blue-1's view repo MUST contain red's released landed commit sha_red_landed, and STILL NOT contain sha_secret!
        for _ in range(4):
            k.step_tick()
        b_in = k.sight.deliver("blue-1", "hook")
        pub_reply = next(f for f in b_in["facts"] if f["kind"] == "a.board.post" and f["body"]["text"] == "pub-reply")
        shared_msg = next(f for f in b_in["facts"] if f["kind"] == "a.board.post" and f["body"]["text"] == "shared-parent")
        shared_reply = next(f for f in b_in["facts"] if f["kind"] == "a.board.post" and f["body"]["text"] == "shared-reply")
        assert pub_reply["on"] is None, f"unseen parent must reverse-translate to None, got {pub_reply['on']}"
        assert shared_reply["on"] == shared_msg["ordinal"] and shared_reply["on"] != p_shared["seq"]
        vrefs_b, href_b = k.visible_refs(k.boxes["blue-1"])
        assert sha_red_landed in vrefs_b.values() and sha_secret not in vrefs_b.values()
        with k.store.locks["blue-1"]:
            k.store._sync_unlocked("blue-1", vrefs_b, href_b)
        assert subprocess.run(["git", "--git-dir", str(k.store.view_path("blue-1")), "cat-file", "-e", sha_red_landed],
                              capture_output=True).returncode == 0, "embargo-released judge.verdict commit must enter blue view"
        assert subprocess.run(["git", "--git-dir", str(k.store.view_path("blue-1")), "cat-file", "-e", sha_secret],
                              capture_output=True).returncode != 0, "Fact.on must never grant git access to undelivered commits"

        # Closed effect m.ctrl.restart {seat, reset_to, fresh_session}: bumps session via Launcher, invalidates old DoorToken, syncs reset_to!
        sha_red = _push_variant(k, "red-1", "red", "parent-for-reset")
        old_tok = k.door_token("blue-1")
        assert k.who_seat(old_tok)["name"] == "blue-1"
        k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "rst1", "to": "red", "body": {"text": sha_red, "tag": "reset"}}).encode())
        assert k.sight.seat_state["blue-1"] == "restarting"
        vrefs, _ = k.visible_refs(k.boxes["blue-1"])
        assert sha_red in vrefs.values(), "reset_to SHA must be added to seat's lazy view sync set"
        restarts = k.sight.pop_restarts()
        assert len(restarts) == 1 and restarts[0]["fresh_session"] is True
        Launcher(k).restart_seat(restarts[0]["seat"], restarts[0].get("reset_to"), restarts[0].get("fresh_session"))
        assert k.sessions["blue-1"] == 2 and k.sight.seat_state["blue-1"] == "waiting"
        with pytest.raises(Refusal) as stale:
            k.who_seat(old_tok)
        assert stale.value.kind == "stale_token" and stale.value.status == 403

        # Closed effect m.ctrl.stop {why: "converged"} ends run gracefully.
        k.act(k.boxes["red-1"], json.dumps({"verb": "board.post", "key": "stp1", "to": "red", "body": {"text": "done", "tag": "halt"}}).encode())
        assert k.ended and next(e for e in k.log.events if e["kind"] == "sys.end")["body"]["why"] == "converged"
    finally:
        k.close()


def test_swarmory_try_zero_arg_scrubbed_env():
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "USER")}
    env["PYTHONPATH"] = str(ROOT)
    p = subprocess.run([sys.executable, "-m", "swarmory.cli", "try"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    for check in ("plugins_fired", "replay_hashseed", "permutation_invariant", "refusal_isolation", "zero_embargo_leak", "no_starvation"):
        assert f"| {check} | PASS |" in p.stdout, p.stdout

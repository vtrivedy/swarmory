"""Core Kernel: single pure fold over log.jsonl, domain endpoints, session fencing, and clean end."""
import json, math, threading, time, tomllib
from pathlib import Path
from swarmory.launcher import load_secrets
from swarmory.plugins import load_plugins
from swarmory.pricing import build_charge_body, stale_hold_items
from swarmory.spec import build_boot_batch, design_cell_of, design_lines, load_limits, norm_acts
from .door import ACT_KEY_RE, SHA_RE, Refusal, make_token, parse_act, verify_seat
from .judge import Judge
from .log import KeyMismatch, Log, payload_hash
from .meter import Meter, nodes
from .sight import HookFault, Sight
from .store import Store

MAX_INFLIGHT_HOLDS = 4
class Kernel:
    def __init__(self, folder: Path, registry: dict = None):
        self.folder, self.boot = folder, json.loads((folder / "boot.json").read_text())
        self.mission = tomllib.loads((folder / "mission" / "mission.toml").read_text())
        self.design, self.limits = self.boot["design"], load_limits(self.boot.get("limits"))
        self.lines, self.lock = design_lines(self.design), threading.RLock()
        self.tick, self.ended, self.folded, self.pending_stop = 0, False, 0, None
        self.boxes, self.sessions, self.exits = {}, {}, {}
        resolved, loaded = load_plugins(self.design, registry=registry)
        self.tick_cfg = self.design.get("tick", {"driver": "wall", "period": 30})
        self.tick_driver = self.tick_cfg.get("driver", "wall")
        self.acts = norm_acts(self.boot.get("acts") or resolved.get("acts") or {"board.post": {"text": ("str", 4096), "tag": ("opt", ("str", 32))}})
        self.store = Store(folder / "store.git", self.limits.max_push_bytes, self.limits.max_tree_bytes)
        self.judge, self.sight = Judge(self, self.mission, folder / "mission"), Sight(self, loaded)
        groups = self.design.get("group") or self.design.get("cell") or []
        self.meter = Meter(self.boot.get("prices", {}), {"run": self.boot.get("budget", {}), **{f"cell/{c['name']}": c.get("budget", {}) for c in groups}})
        sec = load_secrets(self.boot.get("run_id") or folder.name, Path(self.boot["state_dir"]) if self.boot.get("state_dir") else None)
        self.secret, self.op_token, self.view_token, self.gw_auth = sec["secret"].encode(), sec["op"], sec["view"], sec["gateway"]
        self.store.gw_auth, self.log = self.gw_auth, Log(folder / "log.jsonl")
        self._fold_new()
        seed = self.store.init(folder / "mission" / "seed", self.lines)
        if not self.log.events:
            self.append_batch(build_boot_batch(self.boot, self.design, self.limits, self.lines, self.acts, self.tick_cfg, seed))
            for line in self.lines:
                for t in (t for t in self.mission["target"] if t.get("better")):
                    self.judge.submit({**self.boxes["judge"], "line": line, "cell": design_cell_of(self.design, line)},
                                      {"target": t["id"], "commit": seed, "note": "seed", "key": f"#seed:{line}:{t['id']}"})
        for line, tip in {e["body"]["line"]: e["body"]["tip"] for e in self.log.events if e["kind"] == "judge.verdict" and e["body"].get("landed") and e["body"].get("tip")}.items():
            if self.store.tip(line) != tip: self.store.move(f"refs/heads/{line}", tip)
        for aid in self.judge.pending(): self.judge.queue.put(aid)
    def visible_refs(self, box: dict):
        return ({**({f"refs/heads/{box['line']}": tip} if (tip := self.store.tip(box["line"])) else {}),
                 **{f"refs/delivered/{s[:12]}": s for s in sorted(self.sight.synced_shas.get(box["name"], ()))}}, f"refs/heads/{box['line']}")
    def step_tick(self): return self.append("kernel", "sys.tick", {"n": self.tick + 1, "wall": round(time.time(), 3)}, key=f"#tick:{self.tick + 1}")
    def door_token(self, name: str): return make_token(self.secret, name, self.sessions[name], "door")
    def gw_token(self, name: str): return make_token(self.secret, name, self.sessions[name], "gw")
    def who_seat(self, token: str): return self.boxes[verify_seat(self.secret, token, "door", self.sessions)[0]]
    def close(self):
        with self.lock: self.log.close()
    def _fold_new(self):
        with self.lock:
            for ev in self.log.events[self.folded:]:
                self.apply(ev)
                self.folded = ev["seq"]
    def apply(self, ev: dict):
        kind, b = ev["kind"], ev["body"]
        if kind == "sys.boot":
            self.acts = norm_acts(b.get("acts") or {})
            for box in b["seats"]: self.boxes[box["name"]], self.meter.limits[f"box/{box['name']}"] = box, box.get("budget", {})
        elif kind == "sys.session": self.sessions[b["seat"]] = b["n"]
        elif kind == "sys.tick": self.tick = b["n"]
        elif kind == "sys.end": self.ended = True
        elif kind == "sys.proc" and b["event"] == "exit": self.exits.setdefault(b["box"], []).append(b["code"])
        elif kind in ("a.submit", "judge.verdict", "judge.sealed"): self.judge.apply(ev)
        elif kind.startswith("meter."): self.meter.apply(ev)
        try: self.sight.apply(ev)
        except HookFault: pass
    def fault(self, hf: HookFault):
        if self.ended: return
        self.ended = True
        if not any(e["kind"] == "sys.end" for e in self.log.events):
            self.log.append_batch([
                ("kernel", "sys.fault", {"plugin": hf.plugin, "hook": hf.hook, "error": hf.error}, f"#fault:{hf.plugin}:{hf.hook}", self.tick, None, None, None),
                ("kernel", "sys.end", {"why": "fault", "spent": self.meter.totals()}, "#end", self.tick, None, None, None)])
    def append(self, by: str, kind: str, body: dict, key: str = None, on: int = None, to: str = None, group: str = None):
        t = int(body["n"]) if kind == "sys.tick" else self.tick
        emitted = ([] if kind.startswith(("sys.boot", "sys.end", "sys.fault", "sys.deliver", "sys.proc", "sys.gap", "m."))
                   else self.sight.run_emit({"tick": t, "by": by, "kind": kind, "key": key, "on": on, "to": to, "group": group, "body": body}))
        evs = self.append_batch([(by, kind, body, key, t, on, to, group), *emitted])
        if self.pending_stop and not self.ended: self.end(self.pending_stop)
        return evs[0]
    def append_batch(self, items: list) -> list:
        evs = self.log.append_batch(items)
        self._fold_new()
        return evs
    def bump_session(self, seat: str, state: str = "restarted", reset_to: str = None, fresh_session: bool = False):
        n = self.sessions.get(seat, 0) + 1
        return self.append("kernel", "sys.session", {"seat": seat, "n": n, "state": state, "box": seat, "fresh_session": fresh_session, **({"reset_to": reset_to} if reset_to else {})},
                           key=f"#session:{seat}:{n}", group=self.boxes[seat]["cell"])
    def check_gap(self, box: dict, acked: int):
        if acked > (last := len(self.sight.shown.get(box["name"], ()))) and ("kernel", "sys.gap", key := f"#gap:{box['name']}:{last}") not in self.log.keys:
            return self.append("kernel", "sys.gap", {"seat": box["name"], "acked": acked, "last": last}, key=key, group=box["cell"])
    def charge_check(self, box: dict, submit_seq: int):
        with self.lock:
            self.meter.refuse(box, {"checks": 1})
            return self.append("judge", "meter.check", {"seat": box["name"], "submit_seq": submit_seq, "nodes": nodes(box), "checks": 1}, key=f"#check:{submit_seq}", group=box["cell"])
    def log_refusal(self, seat: str, act_kind: str, kinds: list, act_key: str):
        if type(act_key) is str and ACT_KEY_RE.match(act_key):
            try: self.append("kernel", "sys.refusal", {"seat": seat, "act_kind": act_kind, "kinds": sorted(kinds)}, key=f"#refusal:{seat}:{act_key}", to=seat, group=self.boxes[seat]["cell"])
            except KeyMismatch: pass
    def act(self, box: dict, raw: bytes) -> dict:
        gmap = self.sight.groups_by_seat
        ctx = {"seats": set(self.boxes), "targets": set(self.judge.targets), "groups": gmap,
               "audiences": set(self.boxes) | set(gmap.values()) | {"all"}, "max_act_bytes": self.limits.max_act_bytes, "max_str_bytes": self.limits.max_str_bytes}
        try: p = parse_act(raw, box["name"], box.get("verbs"), self.acts, self.sight.shown.get(box["name"], []), ctx)
        except Refusal as r:
            try: req = json.loads(raw or b"{}") if len(raw) <= self.limits.max_act_bytes else {}
            except ValueError: req = {}
            if type(req) is dict: self.log_refusal(box["name"], str(req.get("verb", "")), [r.kind], req.get("key"))
            raise
        if prev := self.log.keys.get((box["name"], p["kind"], p["key"])):
            if prev[1] != payload_hash(p["to"], p["on"], p["body"]): raise KeyMismatch("key mismatch")
            return prev[0]
        self.sight.enforce_refuse({**p, "by": box["name"]})
        return self.append(box["name"], p["kind"], p["body"], key=p["key"], on=p["on"], to=p["to"], group=p["group"])
    def op(self, req: dict) -> dict:
        verb, key = req.get("verb"), req.get("key")
        if verb not in ("steer", "stop") or type(key) is not str or not ACT_KEY_RE.match(key): raise Refusal("bad_schema", "op requires verb steer|stop and valid key")
        ev = self.append("op", f"op.{verb}", {"text": str(req.get("text", ""))} if verb == "steer" else {"why": str(req.get("why", "operator"))}, key=key, to=(req.get("to") if verb == "steer" else None))
        if verb == "stop" and not self.ended: self.end("stopped")
        return ev
    def turn_end(self, box: dict, req: dict) -> dict:
        seat, last_del = box["name"], self.sight.last_deliver_seq.get(box["name"], 0)
        no_ans = req.get("check_model") and self.meter.answered_seq.get(seat, 0) <= last_del
        saw_pause = no_ans and (self.meter.paused_seq.get(seat, 0) > last_del or self.meter.paused_seq.get(None, 0) > last_del)
        if req.get("status") == "paused" or self.meter.paused_wait(seat) > 0 or saw_pause:
            return {"status": "paused", "wait_s": round(max(1.0, self.meter.paused_wait(seat)), 3)}
        if no_ans: return {"status": "budget_spent" if self.meter.is_over(box) else "no_model_answer", "wait_s": 0}
        self.append("kernel", "sys.turn.end", {"seat": seat, "turn": req.get("turn", self.sight.turns[seat]), "status": req.get("status", "ok")}, group=box["cell"])
        self.sight.maybe_advance()
        return {"status": "ok", "tick": self.tick}
    def settle_holds(self, gw_pid=None, max_age: float = 900.0):
        if items := stale_hold_items(self.meter, self.boxes, self.tick, gw_pid, max_age): self.append_batch(items)
    def internal_boot(self, req: dict = None) -> dict:
        self.settle_holds(gw_pid=(req or {}).get("gw_pid"))
        return {**(self.log.events[0]["body"] if self.log.events else {}), "sealed": bool(self.boot.get("sealed"))}
    def internal_hold(self, req: dict) -> dict:
        seat, _ = verify_seat(self.secret, str(req.get("gw_token", "")), "gw", self.sessions)
        box = self.boxes[seat]
        if req.get("check_only"): return {"ok": True, "seat": seat, "model": box.get("model"), "sealed": bool(self.boot.get("sealed"))}
        call, est, asked = req.get("call"), req.get("est", 0), req.get("model")
        if type(call) is not str or not call or type(est) is bool or not isinstance(est, (int, float)) or not math.isfinite(est) or est < 0: raise Refusal("bad_schema", "hold requires non-empty call and finite non-negative est")
        if box.get("model") and asked != box["model"]: raise Refusal("model_mismatch", f"seat {seat} may only call {box['model']}", 403)
        with self.lock:
            self.settle_holds(max_age=900.0)
            if sum(1 for h in self.meter.holds.values() if h["seat"] == seat) >= MAX_INFLIGHT_HOLDS:
                raise Refusal("too_many_inflight", "too many concurrent model calls", 429)
            self.meter.refuse(box, {"usd": float(est)})
            ev = self.append("gateway", "meter.hold", {"call": call, "seat": seat, "est": float(est), "gw_pid": req.get("gw_pid"), "at": round(time.time(), 3), "model": asked or "", "nodes": nodes(box)}, key=f"#hold:{call}", group=box["cell"])
        return {**ev, "seat": seat, "model": box.get("model"), "sealed": bool(self.boot.get("sealed"))}
    def internal_charge(self, req: dict) -> dict:
        if prev := self.log.keys.get(("gateway", "meter.charge", f"#charge:{req['call']}")): return prev[0]
        box = self.boxes[req["seat"]]
        return self.append("gateway", "meter.charge", build_charge_body(self.meter, box, req, nodes(box)), key=f"#charge:{req['call']}", group=box["cell"])
    def internal_push(self, req: dict) -> dict:
        seat, ref, sha = req.get("seat"), req.get("ref"), req.get("sha")
        if seat not in self.boxes or ref != f"refs/heads/seat/{seat}" or type(sha) is not str or not SHA_RE.match(sha): raise Refusal("bad_schema", "invalid push report")
        return self.append(seat, "a.push", {"ref": ref, "sha": sha}, key=f"#push:{seat}:{sha}", group=self.boxes[seat]["cell"])
    def end(self, why: str = "completed"):
        if self.ended: return
        self.judge.flush_lockstep()
        self.judge.seal(self.limits.sealed_k)
        self.append("kernel", "sys.end", {"why": why, "spent": self.meter.totals()}, key="#end")
        with self.sight.cond: self.sight.cond.notify_all()

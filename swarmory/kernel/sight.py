"""Sight: wall/lockstep ticks, sees(int|WAIT|None), wakes, visible-scoped refuse, 1-ply emit, delivery & effects."""
import heapq, threading, time
from collections import defaultdict
from swarmory.plugins.view import RunView, render_facts
from .door import SHA_RE, Refusal
WAIT, DELIVERABLE = object(), ("a.", "judge.verdict", "op.steer", "m.", "sys.refusal")
max_sees = lambda a, b: None if (a is None or b is None) else (WAIT if (a is WAIT or b is WAIT) else max(a, b))
class HookFault(Exception):
    def __init__(self, plugin: str, hook: str, error: str):
        super().__init__(f"{plugin}.{hook}: {error}")
        self.plugin, self.hook, self.error = plugin, hook, error
class Sight:
    def __init__(self, kernel, plugins: list, hook_timeout: float = 2.0):
        self.k, self.plugins, self.hook_timeout = kernel, plugins, hook_timeout
        self.seats, self.groups, self.groups_by_seat, self.line_by_group = [], set(), {}, {}
        self.heaps, self.held, self.visible_at = defaultdict(list), defaultdict(list), defaultdict(list)
        self.shown, self.seq_to_ord = defaultdict(list), defaultdict(dict)
        self.turns, self.last_turn, self.last_deliver_seq, self.total_turns = defaultdict(int), {}, defaultdict(int), 0
        self.synced_shas, self.seat_state, self.restarts, self.cond = defaultdict(set), {}, [], threading.Condition()
    def _remaining(self, scoped_seat, node: str, axis: str = None):
        if scoped_seat is not None and node not in {scoped_seat, f"box/{scoped_seat}", (g := self.groups_by_seat[scoped_seat]), f"cell/{g}"}:
            raise PermissionError(f"refuse hook may not read remaining({node!r})")
        canon = f"box/{node}" if node in self.seats else (f"cell/{node}" if node in self.groups else node)
        return self.k.meter.remaining(canon, axis)
    def _view(self, seat: str = None, at_tick: int = None) -> RunView:
        tick = self.k.tick if at_tick is None else at_tick
        facts = list(self.k.log.events) if seat is None else [f for dt, f in self.visible_at[seat] if dt <= tick]
        return RunView(self, facts, lambda node, axis=None: self._remaining(seat, node, axis), scoped_seat=seat, tick=tick)
    def _fault(self, pname: str, hname: str, err: str):
        hf = HookFault(pname, hname, err)
        self.k.fault(hf)
        raise hf
    def _call(self, pname: str, hname: str, fn, *args):
        t0 = time.monotonic()
        try: res = fn(*args)
        except Exception as e: self._fault(pname, hname, str(e))
        if time.monotonic() - t0 > self.hook_timeout: self._fault(pname, hname, "hook timeout")
        return res
    def _route(self, seat: str, ev: dict, tick: int, view: RunView, hold_list: list):
        kind, to, grp = ev["kind"], ev["to"], self.groups_by_seat[seat]
        if not kind.startswith(DELIVERABLE) or (kind == "sys.refusal" and to != seat) or not (ev["by"] == seat or to in (None, "all", seat, grp)):
            return
        res = ev["tick"]
        for pname, decl in self.plugins:
            if fn := decl.get("sees"):
                r = self._call(pname, "sees", fn, ev, seat, view)
                if r is not None and r is not WAIT and type(r) is not int: self._fault(pname, "sees", f"invalid sees return {type(r).__name__}")
                if (res := max_sees(res, r)) is None: return
        if res is WAIT: hold_list.append(ev)
        else:
            dt = max(tick, res)
            self.visible_at[seat].append((dt, ev))
            heapq.heappush(self.heaps[seat], (dt, ev["seq"]))
    def _sync_sha(self, seat: str, sha):
        if type(sha) is str and SHA_RE.match(sha) and self.k.store.git("cat-file", "-e", f"{sha}^{{commit}}", check=False) is not None:
            self.synced_shas[seat].add(sha)
    def apply(self, ev: dict):
        kind, b = ev["kind"], ev["body"]
        if kind == "sys.boot":
            self.seats, self.groups = [s["name"] for s in b["seats"] if s["name"] != "judge"], {s["cell"] for s in b["seats"] if s["name"] != "judge"}
            self.groups_by_seat, self.line_by_group = {s["name"]: s["cell"] for s in b["seats"]}, {s["cell"]: s["line"] for s in b["seats"]}
            for s in self.seats: self.seat_state.setdefault(s, "waiting")
        elif kind == "sys.session":
            if b["seat"] in self.seats: self.seat_state[b["seat"]] = "waiting"
        elif kind == "sys.turn.end":
            if b.get("status") != "paused": self.seat_state[b["seat"]] = "waiting"
        elif kind == "sys.deliver":
            seat, evs = b["seat"], self.k.log.events
            self.turns[seat] = max(self.turns[seat], b["turn"])
            if b["trigger"] == "turn":
                self.last_turn[seat], self.last_deliver_seq[seat], self.total_turns, self.seat_state[seat] = ev["tick"], ev["seq"], self.total_turns + 1, "active"
            for seq in b["seqs"]:
                if seq not in self.seq_to_ord[seat]:
                    self.shown[seat].append(seq)
                    self.seq_to_ord[seat][seq] = len(self.shown[seat])
                    f = evs[seq - 1] if 1 <= seq <= len(evs) and evs[seq - 1]["seq"] == seq else None
                    if f and (f["kind"].startswith("m.") or f["kind"] == "judge.verdict"):
                        for fld in ("commit", "reset_to", "tip"): self._sync_sha(seat, f["body"].get(fld))
        else:
            view = self._view()
            if kind == "sys.tick":
                for seat in self.seats:
                    still = []
                    for f in self.held[seat]: self._route(seat, f, ev["tick"], view, still)
                    self.held[seat] = still
            else:
                if kind.startswith("m.") and kind.endswith(".restart") and b.get("seat") in self.seats:
                    self._sync_sha(b["seat"], b.get("reset_to"))
                    self.seat_state[b["seat"]] = "restarting"
                    self.restarts.append(dict(b))
                elif kind.startswith("m.") and kind.endswith(".stop") and not self.k.ended:
                    self.k.pending_stop = str(b.get("why", "mechanism"))
                for seat in self.seats: self._route(seat, ev, ev["tick"], view, self.held[seat])
            with self.cond: self.cond.notify_all()
    def enforce_refuse(self, act: dict):
        seat, view, refusals = act["by"], self._view(act["by"]), []
        for pname, decl in self.plugins:
            if (fn := decl.get("refuse")) and (r := self._call(pname, "refuse", fn, act, view)) is not None:
                refusals.append(r if isinstance(r, Refusal) else Refusal(r[0], r[1]))
        if refusals:
            refusals.sort(key=lambda r: (r.kind, r.text, r.status))
            if act.get("key"): self.k.log_refusal(seat, act["kind"], sorted({r.kind for r in refusals}), act["key"])
            raise Refusal(refusals[0].kind, refusals[0].text, refusals[0].status)
    def run_emit(self, trigger: dict) -> list:
        if trigger["kind"].startswith("m."): return []
        view, out, valid_groups = self._view(at_tick=trigger["tick"]), [], self.groups | {None}
        for pname, decl in self.plugins:
            if fn := decl.get("emit"):
                for item in (self._call(pname, "emit", fn, trigger, view) or ()):
                    ek = item.get("kind", "")
                    if not isinstance(ek, str) or not ek.startswith(f"m.{pname}."): self._fault(pname, "emit", f"disallowed emit kind {ek!r}")
                    if item.get("group") not in valid_groups or not isinstance(item.get("key"), str) or not item["key"]: self._fault(pname, "emit", "invalid emit group or key")
                    out.append((pname, item["key"], item))
        if len(out) > self.k.limits.max_emit_per_fact: self._fault("kernel", "emit", "exceeded max_emit_per_fact")
        out.sort(key=lambda x: (x[0], x[1]))
        return [(f"mech:{p}", it["kind"], dict(it.get("body") or {}), f"#m:{p}:{k}", trigger["tick"], "__TRIGGER__", it.get("to"), it.get("group")) for p, k, it in out]
    def _wake_tick(self, seat: str):
        pending = [f for dt, f in self.visible_at[seat] if dt <= self.k.tick and f["seq"] not in self.seq_to_ord[seat]]
        wt, view = self.k.tick + (1 if self.k.tick_driver == "lockstep" and self.last_turn.get(seat) == self.k.tick else 0), self._view()
        for pname, decl in self.plugins:
            if fn := decl.get("wakes"):
                w = self._call(pname, "wakes", fn, seat, pending, view)
                wt = None if (wt is None or w is None) else max(wt, w)
        return wt
    def _pop_due(self, seat: str) -> list[int]:
        h, out = self.heaps[seat], []
        while h and h[0][0] <= self.k.tick:
            if (seq := heapq.heappop(h)[1]) not in self.seq_to_ord[seat]: out.append(seq)
        return out
    def pop_restarts(self) -> list:
        out, self.restarts = list(self.restarts), []
        return out
    def deliver(self, seat: str, trigger: str = "turn", wait: float = 0) -> dict:
        end = time.monotonic() + min(float(wait), 30.0)
        while True:
            if self.k.ended: return {"tick": self.k.tick, "status": "ended", "facts": []}
            if pw := self.k.meter.paused_wait(seat): return {"tick": self.k.tick, "status": "paused", "wait_s": round(pw, 3), "facts": []}
            if self.seat_state.get(seat) == "restarting": return {"tick": self.k.tick, "status": "wait", "facts": []}
            if trigger == "turn":
                self.seat_state[seat] = "waiting"
                self.maybe_advance()
                if self.k.ended: return {"tick": self.k.tick, "status": "ended", "facts": []}
                ready = (wt := self._wake_tick(seat)) is not None and wt <= self.k.tick
                seqs, tn = (self._pop_due(seat), self.turns[seat] + 1) if ready else ([], self.turns[seat])
            else: seqs, tn, ready = self._pop_due(seat), self.turns[seat], False
            if trigger != "turn": ready = bool(seqs) or time.monotonic() >= end
            if ready:
                if trigger == "turn" or seqs:
                    key = f"#deliver:{seat}:{tn}:turn" if trigger == "turn" else f"#deliver:{seat}:{len(self.shown[seat])}:{seqs[-1]}:hook"
                    self.k.append("kernel", "sys.deliver", {"seat": seat, "turn": tn, "session": self.k.sessions[seat],
                                  "seqs": seqs, "trigger": trigger}, key=key, group=self.groups_by_seat[seat])
                facts = render_facts(self.k.log.events, self.seq_to_ord[seat], seat, self.groups_by_seat[seat], seqs)
                return {"tick": self.k.tick, "status": "ok", "facts": facts, **({"turn": tn} if trigger == "turn" else {})}
            if (left := end - time.monotonic()) <= 0: return {"tick": self.k.tick, "status": "wait", "facts": []}
            with self.cond: self.cond.wait(min(left, 0.25))
    def maybe_advance(self):
        if self.k.tick_driver != "lockstep" or self.k.ended or not self.seats: return
        with self.k.lock:
            if self.k.ended or self.k.log._closed or self.k.judge.has_ungraded() or any(self.seat_state.get(s) in ("active", "restarting") for s in self.seats): return
            self.k.judge.flush_lockstep()
            if self.k.pending_stop: return self.k.end(self.k.pending_stop)
            wakes = [self._wake_tick(s) for s in self.seats]
            can_wake = any(w is not None and w <= self.k.tick for w in wakes)
            has_future = (any(w is not None and w > self.k.tick for w in wakes)
                          or any(dt > self.k.tick for s in self.seats for dt, _ in self.heaps[s]) or any(self.held[s] for s in self.seats))
            if not can_wake and not has_future and not any("emit" in d for _, d in self.plugins): self.k.end("quiescent")
            elif (max_t := self.k.boot.get("budget", {}).get("ticks")) is not None and self.k.tick >= max_t: self.k.end("ticks")
            elif not can_wake: self.k.step_tick()

"""Pure synchronous Runtime wiring EventLog, auth, Budgets, and ExtensionHost."""
from collections import defaultdict
import hmac, math, threading, time
from pathlib import Path
from typing import Any, Callable
from .auth import ACT_KEY_RE, Refusal, make_token, parse_act, valid_seat_name, verify_token
from .budgets import Budgets, nodes_for
from .event_log import Event, EventLog, KeyMismatch, payload_hash
from .extensions import Act, ExtensionHost, RunView
NO_EMIT = frozenset({"sys.boot", "sys.session", "sys.end", "sys.fault", "sys.deliver", "sys.heartbeat", "sys.gap", "meter.hold", "meter.charge", "meter.pause"})
def _mprov(m: str) -> str:
    s = m.lower().strip()
    p = s.split("/", 1)[0] if "/" in s else ""
    return ("google" if p == "gemini" else p) if p in ("anthropic", "openai", "google", "gemini") else ("anthropic" if s.startswith("claude") else "openai" if s.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "codex")) else "google" if s.startswith("gemini") else "")
_model_ok = lambda cfg, asked: cfg == asked or cfg.split("/", 1)[-1] in (asked, asked.split("/", 1)[-1]) or (bool(_mprov(cfg)) and _mprov(cfg) == _mprov(asked))
class Runtime:
    def __init__(self, folder: Path, config: dict[str, Any], secrets: dict[str, str], extensions: list[Any] | None = None, *, on_commit: Callable[[list[Event], set[str], set[str]], None] | None = None, view_factory: Callable[..., Any] | None = None):
        self.folder, self.config, self.lock = Path(folder), dict(config), threading.RLock()
        self.secret, self.op_token, self.view_token, self.gw_auth = secrets["secret"].encode(), secrets["op"], secrets["view"], secrets["gateway"]
        self._on_commit, self._view_factory, self.exts = on_commit, (view_factory or RunView), ExtensionHost(extensions or [])
        self.embargoed, self.record_deliveries = bool(self.config.get("embargo") or "embargo" in self.exts.by_name), bool(self.config.get("record_deliveries", False))
        self.tick_cfg, lim = dict(self.config.get("tick") or {"driver": "wall", "period": 30}), (self.config.get("limits") or {})
        self.tick_driver, self.max_act_bytes, self.max_str_bytes, self.max_emit = self.tick_cfg.get("driver", "wall"), int(lim.get("max_act_bytes", 16384)), int(lim.get("max_str_bytes", 4096)), int(lim.get("max_emit_per_fact", 16))
        self.tick, self.ended, self.started_at = 0, False, time.time()
        self.seats, self.groups, self.sessions, self.seat_states, self.heartbeats, self._woke, self._wake_targets = {}, {g["name"] for g in (self.config.get("groups") or ())}, {}, {}, {}, {}, {}
        self.turns, self.last_turn_tick, self._turn_ans = defaultdict(int), {}, defaultdict(int)
        init_lim = {"run": dict(self.config.get("budget") or {}), **{f"group/{g['name']}": dict(g["budget"]) for g in (self.config.get("groups") or ()) if g.get("budget")}}
        self.budgets = Budgets(init_lim, hold_ttl=float(lim.get("hold_ttl", 300.0)), max_inflight=int(lim.get("max_inflight", 8)))
        self.log = EventLog(self.folder / "events.sqlite")
        self._replaying, need_topics = True, (self.log.last_seq() > 0 and not self.log.has_topics())
        for ev in self.log.iter_events():
            self._apply(ev)
            if need_topics: self._route_and_record(ev)
        self._replaying = False
        if self.log.last_seq() == 0: self._boot()
    def _boot(self) -> None:
        seats = [dict(s) for s in self.config.get("seats") or []]
        self.append("core", "sys.boot", {"run_id": self.config.get("run_id") or self.folder.name, "cid": self.config.get("cid", ""), "seed": self.config.get("seed", "0"), "seats": seats, "groups": sorted(self.groups | {s.get("group", "all") for s in seats} | {"all"}), "limits": self.config.get("limits") or {}, "tick": self.tick_cfg, "proxy_policy": self.config.get("proxy_policy") or {}, "prices": self.config.get("prices") or {}}, key="#boot")
        for s in seats: self.append("core", "sys.session", {"seat": s["name"], "n": 1, "state": "started"}, key=f"#session:{s['name']}:1", group=s.get("group", "all"))
    def seat_token(self, seat: str) -> str: return make_token(self.secret, seat, self.sessions[seat], "seat")
    def proxy_token(self, seat: str) -> str: return make_token(self.secret, seat, self.sessions[seat], "proxy")
    def job_proxy_token(self, seat: str, jid: str) -> str: return f"{seat}.{self.sessions.get(seat, 1)}.job-{jid.encode().hex()}-{make_token(self.secret, seat, self.sessions.get(seat, 1), f'job:{jid.encode().hex()}').rsplit('.', 1)[-1]}"
    def verify_seat_token(self, token: str) -> dict[str, Any]: return self.seats[verify_token(self.secret, token, "seat", self.sessions)[0]]
    def verify_proxy_token(self, token: str) -> dict[str, Any]: return self.seats[verify_token(self.secret, token, "proxy", self.sessions)[0]]
    def _verify_hold_token(self, token: str) -> tuple[dict[str, Any], bool]:
        p = token.rsplit(".", 2)
        if len(p) != 3 or not p[2].startswith("job-"): return self.verify_proxy_token(token), False
        s, n, t = p[0], p[1], p[2].split("-", 2)
        if len(t) == 3 and n.isdigit() and s in self.sessions and int(n) > 0 and int(n) == self.sessions[s] and hmac.compare_digest(t[2], make_token(self.secret, s, int(n), f"job:{t[1]}").rsplit(".", 1)[-1]): return self.seats[s], True
        raise Refusal("stale_token", "invalid or stale token", 403)
    def woke_count(self, seq: int) -> int: return self._woke.get(seq, 0)
    def view(self, viewer_seat: str | None = None, viewer_group: str | None = None, now: float | None = None) -> Any:
        return self._view_factory(self, viewer_seat=viewer_seat, viewer_group=(self.seats[viewer_seat]["group"] if viewer_group is None and viewer_seat is not None and self.embargoed else viewer_group), now=now)
    def _reg_seat(self, raw: dict[str, Any]) -> None:
        info = {**raw, "group": raw.get("group", "all")}
        if not valid_seat_name(info.get("name")): raise Refusal("bad_schema", f"invalid seat name {info.get('name')!r}")
        self.seats[info["name"]], _ = info, self.groups.add(info["group"])
        self.seat_states.setdefault(info["name"], "waiting")
        if info.get("budget"): self.budgets.update_limits(f"seat/{info['name']}", info["budget"])
    def _apply(self, ev: Event) -> None:
        kind, b = ev.kind, ev.body
        if kind == "sys.boot":
            self.started_at, _ = ev.ts, self.groups.update(b.get("groups") or ())
            for s in b.get("seats") or (): self._reg_seat(s)
        elif kind == "sys.session":
            self.sessions[b["seat"]] = int(b["n"])
            if b["seat"] in self.seats and self.seat_states.get(b["seat"]) != "removed": self.seat_states[b["seat"]] = "waiting"
        elif kind == "sys.tick": self.tick = int(b["n"])
        elif kind == "sys.turn.end":
            seat = b["seat"]
            self.turns[seat], self.last_turn_tick[seat], self._turn_ans[seat] = max(self.turns[seat] + 1, int(b.get("turn", self.turns[seat] + 1))), ev.tick, max(self._turn_ans[seat], self.budgets.answered_seq.get(seat, 0))
            if b.get("status") != "paused" and self.seat_states.get(seat) != "removed": self.seat_states[seat] = "waiting"
        elif kind == "sys.end": self.ended = True
        elif kind == "op.add": self._reg_seat(b["seat"])
        elif kind == "op.remove": self.seat_states[b["seat"]], self.sessions[b["seat"]] = "removed", 0
        elif kind == "op.budget": self.budgets.update_limits(b["node"], b["limits"])
        elif kind.startswith("meter."): self.budgets.apply(ev)
        self.exts.on_event(ev)
    def _route_and_record(self, ev: Event) -> tuple[set[str], set[str]]:
        topics, vseq, wt, ws = self.exts.route(ev, self.view(now=ev.ts), self.seats, self.groups)
        if topics:
            if self.embargoed and ev.group is None and (emb := self.exts.by_name.get("embargo")) and hasattr(emb, "group_visible_seq"):
                trows: list[tuple[str, int, int]] = []
                for t in topics:
                    if t == "all": trows.extend((f"group:{g}", emb.group_visible_seq(ev.seq, g), ev.seq) for g in sorted(self.groups))
                    elif t.startswith("group:"): trows.append((t, emb.group_visible_seq(ev.seq, t[6:]), ev.seq))
                    elif t.startswith("seat:") and (s := t[5:]) in self.seats: trows.append((t, emb.group_visible_seq(ev.seq, self.seats[s]["group"]), ev.seq))
                    else: trows.append((t, vseq, ev.seq))
                self.log.add_topics(trows)
            else:
                self.log.add_topics([(t, vseq, ev.seq) for t in topics])
        self._wake_targets[ev.seq], active = (set(wt), set(ws)), {s for s in self.seats if self.seat_states.get(s) != "removed" and s != ev.by}
        self._woke[ev.seq] = len(active if "all" in wt else ({s for s in active if f"group:{self.seats[s]['group']}" in wt or f"seat:{s}" in wt} | (ws & active)))
        if ev.kind in ("sys.end", "sys.tick", "op.stop", "op.budget"): wt.add("all")
        elif ev.kind in ("op.remove", "op.restart", "meter.pause"): (ws.add(ev.body["seat"]) if ev.body.get("seat") else wt.add("all"))
        return wt, ws
    def append(self, by: str, kind: str, body: dict[str, Any], *, key: str | None = None, on: int | None = None, to: str | None = None, group: str | None = None, meta: dict[str, Any] | None = None, _depth: int = 0) -> Event:
        committed, w_topics, w_seats, stop_why = [], set(), set(), None
        def _commit(e: Event) -> None:
            self._apply(e)
            wt, ws = self._route_and_record(e)
            committed.append(e), w_topics.update(wt), w_seats.update(ws)
        with self.lock, self.log.batch():
            ev, ins = self.log.append(by, kind, body, key=key, tick=(int(body["n"]) if kind == "sys.tick" else self.tick), on=on, to=to, group=group, meta=meta)
            if not ins: return ev
            _commit(ev)
            if _depth == 0 and kind not in NO_EMIT:
                for idx, (en, it) in enumerate(self.exts.emit(ev, self.view(now=ev.ts), self.max_emit)):
                    em, eins = self.log.append(f"ext:{en}", it.kind, it.body, key=(it.key or f"#emit:{en}:{ev.seq}:{idx}"), tick=self.tick, on=(ev.seq if it.on is None else it.on), to=it.to, group=(ev.group if it.group is None else it.group))
                    if eins:
                        _commit(em)
                        if (em.kind.endswith(".stop") or em.body.get("stop_run")) and not self.ended: stop_why = str(em.body.get("why", em.kind))
        if self._on_commit and not self._replaying: self._on_commit(committed, w_topics, w_seats)
        if stop_why and not self.ended: self.end(stop_why)
        return ev
    def act(self, seat: str, raw: bytes) -> Event:
        with self.lock:
            info, grp = self.seats[seat], self.seats[seat]["group"]
            vis_seats = {s for s, i in self.seats.items() if i["group"] == grp} if self.embargoed else set(self.seats)
            aud = vis_seats | ({grp, "all"} if self.embargoed else (set(self.groups) | {"all"}))
            p = parse_act(raw, seat, grp, info.get("actions"), self.exts.actions, vis_seats, aud, self.max_act_bytes, self.max_str_bytes)
            if prev := self.log.find_key(seat, p["kind"], p["key"]):
                if prev[1] != payload_hash(p["to"], p["on"], p["body"]): raise KeyMismatch("key mismatch")
                return prev[0]
            if ref := self.exts.validate(Act(seat, p["action"], p["kind"], p["key"], p["to"], p["on"], grp, p["body"], p["meta"]), self.view(viewer_seat=seat)):
                self.append("core", "sys.refusal", {"seat": seat, "action": p["action"], "kind": ref.kind, "text": ref.text}, key=f"#refusal:{seat}:{p['key']}", to=seat, group=grp)
                raise ref
            return self.append(seat, p["kind"], p["body"], key=p["key"], on=p["on"], to=p["to"], group=grp, meta=p["meta"])
    def deliver(self, seat: str, after: int = 0, limit: int = 50, *, wake_only: bool = False) -> dict[str, Any]:
        reply = lambda st, cur=after, evs=(), more=False, **kw: {"status": st, "tick": self.tick, "cursor": cur, "events": list(evs), "has_more": more, **kw}
        with self.lock:
            if self.ended: return reply("ended")
            if pw := self.budgets.paused_wait(seat): return reply("paused", wait_s=round(pw, 3))
            if self.seat_states.get(seat) == "removed": return reply("removed")
            grp = self.seats[seat]["group"]
            if self.budgets.is_over(seat, grp): return reply("budget_spent")
            evs, cursor, more = self.log.query_topics((f"group:{grp}", f"seat:{seat}") if self.embargoed else ("all", f"group:{grp}", f"seat:{seat}"), after=after, limit=limit)
            if (wt := self.exts.wake(seat, len(evs), self.view(viewer_seat=seat))) is None or wt > self.tick: return reply("wait", wake=False)
            wake = any(e.by != seat and ((t := self._wake_targets.get(e.seq)) is None or "all" in t[0] or f"group:{grp}" in t[0] or f"seat:{seat}" in t[0] or seat in t[1]) for e in evs)
            if wake_only and evs and not wake and not more: return reply("ok", after, (), False, wake=False)
            if self.record_deliveries and evs: self.append("core", "sys.deliver", {"seat": seat, "after": after, "cursor": cursor, "seqs": [e.seq for e in evs]}, key=f"#deliver:{seat}:{after}:{cursor}", group=grp)
            return reply("ok", cursor, [e.to_dict(include_meta=False) for e in evs], more, wake=wake)
    def heartbeat(self, seat: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.heartbeats[seat] = time.time()
        return {"ok": True, "tick": self.tick, "ended": self.ended, "wait_s": round(self.budgets.paused_wait(seat), 3)}
    def turn_end(self, seat: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req, grp = body or {}, self.seats[seat]["group"]
        if req.get("status") == "paused" or self.budgets.paused_wait(seat) > 0: return {"status": "paused", "wait_s": round(max(1.0, self.budgets.paused_wait(seat)), 3)}
        if req.get("check_model") and self.budgets.answered_seq.get(seat, 0) <= self._turn_ans.get(seat, 0): return {"status": "budget_spent" if self.budgets.is_over(seat, grp) else "no_model_answer", "wait_s": 0}
        tn = int(req.get("turn", self.turns[seat] + 1))
        self.append("core", "sys.turn.end", {"seat": seat, "turn": tn, "status": req.get("status", "ok")}, group=grp, meta={**dict(req.get("meta") or {}), **{k: req[k] for k in ("seen_cursor", "call_id") if k in req}})
        self.maybe_advance()
        return {"status": "ok", "tick": self.tick, "turn": tn}
    def op(self, req: dict[str, Any]) -> Event:
        action, key = req.get("action"), req.get("key")
        if action not in ("steer", "stop", "add", "remove", "restart", "budget") or type(key) is not str or not ACT_KEY_RE.match(key): raise Refusal("bad_schema", "invalid op action or key")
        with self.lock:
            if action == "steer":
                to = req.get("to")
                grp = self.seats[to]["group"] if to in self.seats else (to if to in self.groups else None)
                return self.append("op", "op.steer", {"text": str(req.get("text", ""))}, key=key, to=to, group=grp)
            if action == "stop":
                ev = self.append("op", "op.stop", {"why": str(req.get("why", "operator"))}, key=key)
                self.end(str(req.get("why", "operator")))
                return ev
            if action == "add":
                seat = {**dict(req.get("seat") or {}), "group": (req.get("seat") or {}).get("group", "all")}
                if prev := self.log.find_key("op", "op.add", key): return self.append("op", "op.add", {"seat": seat}, key=key, group=seat["group"])
                if not valid_seat_name(seat.get("name")) or seat["name"] in self.seats: raise Refusal("bad_schema", "add requires valid unique seat.name")
                ev = self.append("op", "op.add", {"seat": seat}, key=key, group=seat["group"])
                self.append("core", "sys.session", {"seat": seat["name"], "n": 1, "state": "added"}, key=f"#session:{seat['name']}:1", group=seat["group"])
                return ev
            if action in ("remove", "restart"):
                if (name := str(req.get("seat", ""))) not in self.seats: raise Refusal("bad_schema", f"unknown seat {name!r}")
                grp = self.seats[name]["group"]
                if action == "remove": return self.append("op", "op.remove", {"seat": name}, key=key, group=grp)
                rbody = {"seat": name, "reset_to": req.get("reset_to"), "fresh_session": bool(req.get("fresh_session"))}
                if self.log.find_key("op", "op.restart", key): return self.append("op", "op.restart", rbody, key=key, group=grp)
                n = self.sessions.get(name, 0) + 1
                ev = self.append("op", "op.restart", rbody, key=key, group=grp)
                self.append("core", "sys.session", {"seat": name, "n": n, "state": "restarted"}, key=f"#session:{name}:{n}", group=grp)
                return ev
            if not (node := str(req.get("node", ""))) or type(lims := req.get("limits")) is not dict: raise Refusal("bad_schema", "budget requires node and limits dict")
            return self.append("op", "op.budget", {"node": node, "limits": {k: float(v) for k, v in lims.items()}}, key=key)
    def internal_boot(self, req: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"run_id": self.config.get("run_id") or self.folder.name, "cid": self.config.get("cid", ""), "seats": list(self.seats.values()), "groups": sorted(self.groups), "prices": self.config.get("prices") or {}, "proxy_policy": self.config.get("proxy_policy") or {}, "proxy_services": self.config.get("proxy_service") or [], "limits": self.config.get("limits") or {}, "strict_budget": bool(self.config.get("strict_budget", False)), "sealed": bool(self.config.get("sealed", False))}
    def internal_hold(self, req: dict[str, Any]) -> dict[str, Any]:
        info, is_job = self._verify_hold_token(str(req.get("token") or req.get("proxy_token") or req.get("gw_token") or ""))
        seat, grp, pol = info["name"], info["group"], self.config.get("proxy_policy") or {}
        if req.get("check_only"): return {"ok": True, "seat": seat, "group": grp, "model": info.get("model"), "turn": self.turns[seat], "proxy_policy": pol}
        cid, est = req.get("call_id") or req.get("call"), (req.get("est_usd") if "est_usd" in req else req.get("est", 0.0))
        if type(cid) is not str or not cid or type(est) is bool or not isinstance(est, (int, float)) or not math.isfinite(est) or est < 0: raise Refusal("bad_schema", "hold requires call_id and finite non-negative est_usd")
        if not is_job and info.get("model") and req.get("model") and not _model_ok(info["model"], req["model"]): raise Refusal("model_mismatch", f"seat {seat} may only call {info['model']}", 403)
        with self.lock: self.budgets.place_hold(cid, seat, grp, float(est))
        return {"ok": True, "call_id": cid, "seat": seat, "group": grp, "model": info.get("model"), "turn": self.turns[seat], "est_usd": float(est), "proxy_policy": pol}
    def internal_charge(self, req: dict[str, Any]) -> dict[str, Any]:
        cid, seat = str(req.get("call_id") or req.get("call") or ""), str(req.get("seat") or "")
        if not cid or seat not in self.seats: raise Refusal("bad_schema", "charge requires call_id and valid seat")
        grp, usage = self.seats[seat]["group"], {**dict(req.get("usage") or {}), **{k: req[k] for k in ("input", "cached", "written", "written_1h", "output", "reasoning", "web_searches") if k in req}}
        toks = int(req["tokens"]) if req.get("tokens") is not None else sum(int(usage.get(k, 0)) for k in ("input", "cached", "written", "written_1h", "output"))
        unp = bool(req.get("unpriced") or ("usd" in req and req["usd"] is None))
        usd = None if unp else (float(req["usd"]) if req.get("usd") is not None else float(req.get("held_usd") or 0.0))
        ev = self.append("proxy", "meter.charge", {"call_id": cid, "seat": seat, "model": req.get("model", ""), "asked_model": req.get("asked_model", ""), "usd": usd, "unpriced": unp, **({"subscription": bool(req["subscription"])} if "subscription" in req else {}), "tokens": toks, "usage": usage, "nodes": list(nodes_for(seat, grp)), "aborted": bool(req.get("aborted", False)), "incomplete": bool(req.get("incomplete", False)), "ms": req.get("ms", 0), "axes": dict(req.get("axes") or {})}, key=f"#charge:{cid}", group=grp)
        return {"ok": True, "seq": ev.seq, "call_id": cid, "usd": usd, "unpriced": unp, "tokens": toks}
    def internal_pause(self, req: dict[str, Any]) -> dict[str, Any]:
        seat, until = req.get("seat"), (float(req["until_wall"]) if req.get("until_wall") is not None else time.time() + float(req.get("seconds", 30.0)))
        ev = self.append("proxy", "meter.pause", {"seat": seat, "until_wall": until, "reason": str(req.get("reason") or req.get("why") or "upstream_pause"), "release_call_id": req.get("release_call_id") or req.get("release_call")}, key=req.get("key"), group=self.seats[seat]["group"] if seat in self.seats else None)
        return {"ok": True, "seq": ev.seq, "seat": seat, "until_wall": until}
    def charge_axis(self, seat: str, axis: str, amount: float, *, key: str | None = None, detail: dict[str, Any] | None = None) -> Event:
        with self.lock:
            grp = self.seats[seat]["group"]
            self.budgets.check(seat, grp, axis, amount)
            return self.append("core", "meter.charge", {"seat": seat, "usd": 0.0, "tokens": 0, "axes": {axis: float(amount)}, "nodes": list(nodes_for(seat, grp)), **(detail or {})}, key=key, group=grp)
    def step_tick(self) -> Event: return self.append("core", "sys.tick", {"n": self.tick + 1, "wall": round(time.time(), 3)}, key=f"#tick:{self.tick + 1}")
    def maybe_advance(self) -> bool:
        if self.tick_driver != "lockstep" or self.ended or any((bt := getattr(e, "before_tick", None)) and not bt(self) for e in self.exts.list): return False
        with self.lock:
            if self.ended: return False
            if (mt := self.config.get("budget", {}).get("ticks")) is not None and self.tick >= mt: return bool(self.end("ticks") and False)
            return bool(self.step_tick())
    def end(self, why: str = "completed") -> Event | None:
        with self.lock: return None if self.ended else self.append("core", "sys.end", {"why": why, "spent": self.budgets.totals()}, key="#end")
    def backup_to(self, dest_path: Path) -> Path: return self.log.backup_to(dest_path)
    def close(self) -> None: self.log.close()
    def status(self) -> dict[str, Any]:
        return {"run_id": self.config.get("run_id") or self.folder.name, "tick": self.tick, "ended": self.ended, "last_seq": self.log.last_seq(), "spent": self.budgets.totals(), "unpriced": self.budgets.unpriced["run"], "seats": {s: {"group": i["group"], "state": self.seat_states.get(s, "waiting"), "turn": self.turns[s], "heartbeat": self.heartbeats.get(s)} for s, i in self.seats.items()}}

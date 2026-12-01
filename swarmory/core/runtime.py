"""Pure synchronous Runtime wiring EventLog, auth, Budgets, and ExtensionHost."""
from collections import defaultdict
import hmac, math, threading, time
from pathlib import Path
from typing import Any, Callable
from .auth import ACT_KEY_RE, Refusal, make_token, parse_act, valid_agent_name, verify_token
from .budgets import Budgets, scopes_for
from .event_log import Event, EventLog, KeyMismatch, payload_hash
from .extensions import Act, ExtensionHost, RunView

NO_EMIT = frozenset({"sys.boot", "sys.session", "sys.end", "sys.deliver", "sys.heartbeat", "budget.charge", "budget.pause"})

def _mprov(m: str) -> str:
    s = m.lower().strip()
    p = s.split("/", 1)[0] if "/" in s else ""
    return ("google" if p == "gemini" else p) if p in ("anthropic", "openai", "google", "gemini") else ("anthropic" if s.startswith("claude") else "openai" if s.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "codex")) else "google" if s.startswith("gemini") else "")

_model_ok = lambda cfg, asked: cfg == asked or cfg.split("/", 1)[-1] in (asked, asked.split("/", 1)[-1]) or (bool(_mprov(cfg)) and _mprov(cfg) == _mprov(asked))

class Runtime:
    def __init__(self, folder: Path, config: dict[str, Any], secrets: dict[str, str], extensions: list[Any] | None = None, *, on_commit: Callable[[list[Event], set[str], set[str]], None] | None = None, view_factory: Callable[..., Any] | None = None):
        self.folder, self.config, self.lock = Path(folder), dict(config), threading.RLock()
        self.secret, self.op_token, self.view_token, self.proxy_auth = secrets["secret"].encode(), secrets["op"], secrets["view"], secrets["proxy"]
        self._on_commit, self._view_factory, self.exts = on_commit, (view_factory or RunView), ExtensionHost(extensions or [])
        self.isolated, self.record_deliveries = bool(self.config.get("isolate") or "isolate" in self.exts.by_name), bool(self.config.get("record_deliveries", False))
        self.tick_cfg, lim = dict(self.config.get("tick") or {"driver": "timer", "interval_seconds": 30}), (self.config.get("limits") or {})
        self.tick_driver, self.max_act_bytes, self.max_str_bytes, self.max_emit = self.tick_cfg.get("driver", "timer"), int(lim.get("max_act_bytes", 16384)), int(lim.get("max_str_bytes", 4096)), int(lim.get("max_emits_per_event", 64))
        self.tick, self.ended, self.started_at = 0, False, time.time()
        self.agents, self.teams, self.sessions, self.agent_states, self.heartbeats, self._woke, self._wake_targets = {}, {t["name"] for t in (self.config.get("teams") or ())}, {}, {}, {}, {}, {}
        self.turns, self.last_turn_tick, self._turn_ans = defaultdict(int), {}, defaultdict(int)
        init_lim = {"run": dict(self.config.get("budget") or {}), **{f"team/{t['name']}": dict(t["budget"]) for t in (self.config.get("teams") or ()) if t.get("budget")}}
        self.budgets = Budgets(init_lim, hold_ttl=float(lim.get("hold_ttl", 300.0)), max_inflight=int(lim.get("max_inflight", 8)))
        self.log = EventLog(self.folder / "events.sqlite")
        self._replaying, need_topics = True, (self.log.last_seq() > 0 and not self.log.has_topics())
        for ev in self.log.iter_events():
            self._apply(ev)
            if need_topics: self._route_and_record(ev)
        self._replaying = False
        if self.log.last_seq() == 0: self._boot()
    def _boot(self) -> None:
        agents = [dict(a) for a in self.config.get("agents") or []]
        self.append("core", "sys.boot", {"run_id": self.config.get("run_id") or self.folder.name, "config_hash": self.config.get("config_hash", ""), "rng_seed": self.config.get("rng_seed", "0"), "agents": agents, "teams": sorted((self.teams | {a.get("team", "default") for a in agents}) or {"default"}), "limits": self.config.get("limits") or {}, "tick": self.tick_cfg, "proxy_policy": self.config.get("proxy_policy") or {}, "prices": self.config.get("prices") or {}}, key="#boot")
        for a in agents: self.append("core", "sys.session", {"agent": a["name"], "n": 1, "state": "started"}, key=f"#session:{a['name']}:1", team=a.get("team", "default"))
    def agent_token(self, agent: str) -> str: return make_token(self.secret, agent, self.sessions[agent], "agent")
    def proxy_token(self, agent: str) -> str: return make_token(self.secret, agent, self.sessions[agent], "proxy")
    def job_proxy_token(self, agent: str, jid: str) -> str: return f"{agent}.{self.sessions.get(agent, 1)}.job-{jid.encode().hex()}-{make_token(self.secret, agent, self.sessions.get(agent, 1), f'job:{jid.encode().hex()}').rsplit('.', 1)[-1]}"
    def verify_agent_token(self, token: str) -> dict[str, Any]: return self.agents[verify_token(self.secret, token, "agent", self.sessions)[0]]
    def verify_proxy_token(self, token: str) -> dict[str, Any]: return self.agents[verify_token(self.secret, token, "proxy", self.sessions)[0]]
    def _verify_hold_token(self, token: str) -> tuple[dict[str, Any], bool]:
        p = token.rsplit(".", 2)
        if len(p) != 3 or not p[2].startswith("job-"): return self.verify_proxy_token(token), False
        a, n, t = p[0], p[1], p[2].split("-", 2)
        if len(t) == 3 and n.isdigit() and a in self.sessions and int(n) > 0 and int(n) == self.sessions[a] and hmac.compare_digest(t[2], make_token(self.secret, a, int(n), f"job:{t[1]}").rsplit(".", 1)[-1]): return self.agents[a], True
        raise Refusal("stale_token", "invalid or stale token", 403)
    def woke_count(self, seq: int) -> int: return self._woke.get(seq, 0)
    def view(self, viewer_agent: str | None = None, viewer_team: str | None = None, now: float | None = None) -> Any:
        return self._view_factory(self, viewer_agent=viewer_agent, viewer_team=(self.agents[viewer_agent]["team"] if viewer_team is None and viewer_agent is not None and self.isolated else viewer_team), now=now)
    def _reg_agent(self, raw: dict[str, Any]) -> None:
        info = {**raw, "team": raw.get("team", "default")}
        if not valid_agent_name(info.get("name")): raise Refusal("bad_schema", f"invalid agent name {info.get('name')!r}")
        self.agents[info["name"]], _ = info, self.teams.add(info["team"])
        self.agent_states.setdefault(info["name"], "waiting")
        if info.get("budget"): self.budgets.update_limits(f"agent/{info['name']}", info["budget"])
    def _apply(self, ev: Event) -> None:
        kind, b = ev.kind, ev.body
        if kind == "sys.boot":
            self.started_at, _ = ev.ts, self.teams.update(b.get("teams") or ())
            for a in b.get("agents") or (): self._reg_agent(a)
        elif kind == "sys.session":
            self.sessions[b["agent"]] = int(b["n"])
            if b["agent"] in self.agents and self.agent_states.get(b["agent"]) != "removed": self.agent_states[b["agent"]] = "waiting"
        elif kind == "sys.tick": self.tick = int(b["n"])
        elif kind == "sys.turn.end":
            agent = b["agent"]
            self.turns[agent], self.last_turn_tick[agent], self._turn_ans[agent] = max(self.turns[agent] + 1, int(b.get("turn", self.turns[agent] + 1))), ev.tick, max(self._turn_ans[agent], self.budgets.answered_seq.get(agent, 0))
            if b.get("status") != "paused" and self.agent_states.get(agent) != "removed": self.agent_states[agent] = "waiting"
        elif kind == "sys.end": self.ended = True
        elif kind == "op.add": self._reg_agent(b["agent"])
        elif kind == "op.remove": self.agent_states[b["agent"]], self.sessions[b["agent"]] = "removed", 0
        elif kind == "op.budget": self.budgets.update_limits(b["scope"], b["limits"])
        elif kind.startswith("budget."): self.budgets.apply(ev)
        self.exts.on_event(ev)
    def _route_and_record(self, ev: Event) -> tuple[set[str], set[str]]:
        topics, tseq, wt, wa = self.exts.route(ev, self.view(now=ev.ts), self.agents, self.teams)
        if topics:
            if self.isolated and ev.team is None and (iso := self.exts.by_name.get("isolate")) and hasattr(iso, "team_seq_for"):
                trows: list[tuple[str, int, int]] = []
                for t in topics:
                    if t == "all": trows.extend((f"team:{tm}", iso.team_seq_for(ev.seq, tm), ev.seq) for tm in sorted(self.teams))
                    elif t.startswith("team:"): trows.append((t, iso.team_seq_for(ev.seq, t[5:]), ev.seq))
                    elif t.startswith("agent:") and (a := t[6:]) in self.agents: trows.append((t, iso.team_seq_for(ev.seq, self.agents[a]["team"]), ev.seq))
                    else: trows.append((t, tseq, ev.seq))
                self.log.add_topics(trows)
            else:
                self.log.add_topics([(t, tseq, ev.seq) for t in topics])
        self._wake_targets[ev.seq], active = (set(wt), set(wa)), {a for a in self.agents if self.agent_states.get(a) != "removed" and a != ev.by}
        self._woke[ev.seq] = len(active if "all" in wt else ({a for a in active if f"team:{self.agents[a]['team']}" in wt or f"agent:{a}" in wt} | (wa & active)))
        if ev.kind in ("sys.end", "sys.tick", "op.stop", "op.budget"): wt.add("all")
        elif ev.kind in ("op.remove", "op.restart", "budget.pause"): (wa.add(ev.body["agent"]) if ev.body.get("agent") else wt.add("all"))
        return wt, wa
    def append(self, by: str, kind: str, body: dict[str, Any], *, key: str | None = None, on: int | None = None, to: str | None = None, team: str | None = None, meta: dict[str, Any] | None = None, _depth: int = 0) -> Event:
        committed, w_topics, w_agents, stop_reason = [], set(), set(), None
        def _commit(e: Event) -> None:
            self._apply(e)
            wt, wa = self._route_and_record(e)
            committed.append(e), w_topics.update(wt), w_agents.update(wa)
        with self.lock, self.log.batch():
            ev, ins = self.log.append(by, kind, body, key=key, tick=(int(body["n"]) if kind == "sys.tick" else self.tick), on=on, to=to, team=team, meta=meta)
            if not ins: return ev
            _commit(ev)
            if _depth == 0 and kind not in NO_EMIT:
                for idx, (en, it) in enumerate(self.exts.emit(ev, self.view(now=ev.ts), self.max_emit)):
                    em, eins = self.log.append(f"ext:{en}", it.kind, it.body, key=(it.key or f"#emit:{en}:{ev.seq}:{idx}"), tick=self.tick, on=(ev.seq if it.on is None else it.on), to=it.to, team=(ev.team if it.team is None else it.team))
                    if eins:
                        _commit(em)
                        if (em.kind.endswith(".stop") or em.body.get("stop_run")) and not self.ended: stop_reason = str(em.body.get("reason", em.kind))
        if self._on_commit and not self._replaying: self._on_commit(committed, w_topics, w_agents)
        if stop_reason and not self.ended: self.end(stop_reason)
        return ev
    def act(self, agent: str, raw: bytes) -> Event:
        with self.lock:
            info, tm = self.agents[agent], self.agents[agent]["team"]
            vis_agents = {a for a, i in self.agents.items() if i["team"] == tm} if self.isolated else set(self.agents)
            aud = vis_agents | ({tm, "all"} if self.isolated else (set(self.teams) | {"all"}))
            p = parse_act(raw, agent, tm, info.get("actions"), self.exts.actions, vis_agents, aud, self.max_act_bytes, self.max_str_bytes)
            if prev := self.log.find_key(agent, p["kind"], p["key"]):
                if prev[1] != payload_hash(p["to"], p["on"], p["body"]): raise KeyMismatch("key mismatch")
                return prev[0]
            if ref := self.exts.validate(Act(agent, p["action"], p["kind"], p["key"], p["to"], p["on"], tm, p["body"], p["meta"]), self.view(viewer_agent=agent)):
                self.append("core", "sys.refusal", {"agent": agent, "action": p["action"], "kind": ref.kind, "text": ref.text}, key=f"#refusal:{agent}:{p['key']}", to=agent, team=tm)
                raise ref
            return self.append(agent, p["kind"], p["body"], key=p["key"], on=p["on"], to=p["to"], team=tm, meta=p["meta"])
    def deliver(self, agent: str, after: int = 0, limit: int = 50, *, wake_only: bool = False) -> dict[str, Any]:
        reply = lambda st, cur=after, evs=(), more=False, **kw: {"status": st, "tick": self.tick, "cursor": cur, "events": list(evs), "has_more": more, **kw}
        with self.lock:
            if self.ended: return reply("ended")
            if pw := self.budgets.paused_wait(agent): return reply("paused", wait_s=round(pw, 3))
            if self.agent_states.get(agent) == "removed": return reply("removed")
            tm = self.agents[agent]["team"]
            if self.budgets.is_over(agent, tm): return reply("budget_spent")
            evs, cursor, more = self.log.query_topics((f"team:{tm}", f"agent:{agent}") if self.isolated else ("all", f"team:{tm}", f"agent:{agent}"), after=after, limit=limit)
            if (wt := self.exts.wake(agent, len(evs), self.view(viewer_agent=agent))) is None or wt > self.tick: return reply("wait", wake=False)
            wake = any(e.by != agent and ((t := self._wake_targets.get(e.seq)) is None or "all" in t[0] or f"team:{tm}" in t[0] or f"agent:{agent}" in t[0] or agent in t[1]) for e in evs)
            if wake_only and evs and not wake and not more: return reply("ok", after, (), False, wake=False)
            if self.record_deliveries and evs: self.append("core", "sys.deliver", {"agent": agent, "after": after, "cursor": cursor, "seqs": [e.seq for e in evs]}, key=f"#deliver:{agent}:{after}:{cursor}", team=tm)
            return reply("ok", cursor, [e.to_dict(include_meta=False) for e in evs], more, wake=wake)
    def heartbeat(self, agent: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.heartbeats[agent] = time.time()
        return {"ok": True, "tick": self.tick, "ended": self.ended, "wait_s": round(self.budgets.paused_wait(agent), 3)}
    def turn_end(self, agent: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req, tm = body or {}, self.agents[agent]["team"]
        if req.get("status") == "paused" or self.budgets.paused_wait(agent) > 0: return {"status": "paused", "wait_s": round(max(1.0, self.budgets.paused_wait(agent)), 3)}
        if req.get("check_model") and self.budgets.answered_seq.get(agent, 0) <= self._turn_ans.get(agent, 0): return {"status": "budget_spent" if self.budgets.is_over(agent, tm) else "no_model_answer", "wait_s": 0}
        tn = int(req.get("turn", self.turns[agent] + 1))
        self.append("core", "sys.turn.end", {"agent": agent, "turn": tn, "status": req.get("status", "ok")}, team=tm, meta={**dict(req.get("meta") or {}), **{k: req[k] for k in ("seen_cursor", "call_id") if k in req}})
        self.maybe_advance()
        return {"status": "ok", "tick": self.tick, "turn": tn}
    def op(self, req: dict[str, Any]) -> Event:
        action, key = req.get("action"), req.get("key")
        if action not in ("steer", "stop", "add", "remove", "restart", "budget") or type(key) is not str or not ACT_KEY_RE.match(key): raise Refusal("bad_schema", "invalid op action or key")
        with self.lock:
            if action == "steer":
                to = req.get("to")
                tm = self.agents[to]["team"] if to in self.agents else (to if to in self.teams else None)
                return self.append("op", "op.steer", {"text": str(req.get("text", ""))}, key=key, to=to, team=tm)
            if action == "stop":
                reason = str(req.get("reason", "operator"))
                ev = self.append("op", "op.stop", {"reason": reason}, key=key)
                self.end(reason)
                return ev
            if action == "add":
                agent = {**dict(req.get("agent") or {}), "team": (req.get("agent") or {}).get("team", "default")}
                if self.log.find_key("op", "op.add", key): return self.append("op", "op.add", {"agent": agent}, key=key, team=agent["team"])
                if not valid_agent_name(agent.get("name")) or agent["name"] in self.agents: raise Refusal("bad_schema", "add requires valid unique agent.name")
                ev = self.append("op", "op.add", {"agent": agent}, key=key, team=agent["team"])
                self.append("core", "sys.session", {"agent": agent["name"], "n": 1, "state": "added"}, key=f"#session:{agent['name']}:1", team=agent["team"])
                return ev
            if action in ("remove", "restart"):
                if (name := str(req.get("agent", ""))) not in self.agents: raise Refusal("bad_schema", f"unknown agent {name!r}")
                tm = self.agents[name]["team"]
                if action == "remove": return self.append("op", "op.remove", {"agent": name}, key=key, team=tm)
                rbody = {"agent": name, "reset_to": req.get("reset_to"), "fresh_session": bool(req.get("fresh_session"))}
                if self.log.find_key("op", "op.restart", key): return self.append("op", "op.restart", rbody, key=key, team=tm)
                n = self.sessions.get(name, 0) + 1
                ev = self.append("op", "op.restart", rbody, key=key, team=tm)
                self.append("core", "sys.session", {"agent": name, "n": n, "state": "restarted"}, key=f"#session:{name}:{n}", team=tm)
                return ev
            if not (scope := str(req.get("scope", ""))) or type(lims := req.get("limits")) is not dict: raise Refusal("bad_schema", "budget requires scope and limits dict")
            return self.append("op", "op.budget", {"scope": scope, "limits": {k: float(v) for k, v in lims.items()}}, key=key)
    def internal_boot(self, req: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"run_id": self.config.get("run_id") or self.folder.name, "config_hash": self.config.get("config_hash", ""), "agents": list(self.agents.values()), "teams": sorted(self.teams), "prices": self.config.get("prices") or {}, "proxy_policy": self.config.get("proxy_policy") or {}, "proxy_services": self.config.get("proxy_service") or [], "limits": self.config.get("limits") or {}}
    def internal_hold(self, req: dict[str, Any]) -> dict[str, Any]:
        info, is_job = self._verify_hold_token(str(req.get("token") or req.get("proxy_token") or ""))
        agent, tm, pol = info["name"], info["team"], self.config.get("proxy_policy") or {}
        if req.get("check_only"): return {"ok": True, "agent": agent, "team": tm, "model": info.get("model"), "turn": self.turns[agent], "proxy_policy": pol}
        call_id, est = req.get("call_id"), req.get("est_usd", 0.0)
        if type(call_id) is not str or not call_id or type(est) is bool or not isinstance(est, (int, float)) or not math.isfinite(est) or est < 0: raise Refusal("bad_schema", "hold requires call_id and finite non-negative est_usd")
        if not is_job and info.get("model") and req.get("model") and not _model_ok(info["model"], req["model"]): raise Refusal("model_mismatch", f"agent {agent} may only call {info['model']}", 403)
        with self.lock: self.budgets.place_hold(call_id, agent, tm, float(est))
        return {"ok": True, "call_id": call_id, "agent": agent, "team": tm, "model": info.get("model"), "turn": self.turns[agent], "est_usd": float(est), "proxy_policy": pol}
    def internal_charge(self, req: dict[str, Any]) -> dict[str, Any]:
        call_id, agent = str(req.get("call_id") or ""), str(req.get("agent") or "")
        if not call_id or agent not in self.agents: raise Refusal("bad_schema", "charge requires call_id and valid agent")
        tm, usage = self.agents[agent]["team"], {**dict(req.get("usage") or {}), **{k: req[k] for k in ("input", "cached", "written", "written_1h", "output", "reasoning", "web_searches") if k in req}}
        toks = int(req["tokens"]) if req.get("tokens") is not None else sum(int(usage.get(k, 0)) for k in ("input", "cached", "written", "written_1h", "output"))
        unp = bool(req.get("unpriced") or ("usd" in req and req["usd"] is None))
        usd = None if unp else (float(req["usd"]) if req.get("usd") is not None else float(req.get("held_usd") or 0.0))
        ev = self.append("proxy", "budget.charge", {"call_id": call_id, "agent": agent, "model": req.get("model", ""), "asked_model": req.get("asked_model", ""), "usd": usd, "unpriced": unp, **({"subscription": bool(req["subscription"])} if "subscription" in req else {}), "tokens": toks, "usage": usage, "scopes": list(scopes_for(agent, tm)), "aborted": bool(req.get("aborted", False)), "incomplete": bool(req.get("incomplete", False)), "ms": req.get("ms", 0), "axes": dict(req.get("axes") or {})}, key=f"#charge:{call_id}", team=tm)
        return {"ok": True, "seq": ev.seq, "call_id": call_id, "usd": usd, "unpriced": unp, "tokens": toks}
    def internal_pause(self, req: dict[str, Any]) -> dict[str, Any]:
        agent, until = req.get("agent"), (float(req["until_wall"]) if req.get("until_wall") is not None else time.time() + float(req.get("seconds", 30.0)))
        ev = self.append("proxy", "budget.pause", {"agent": agent, "until_wall": until, "reason": str(req.get("reason") or "upstream_pause"), "release_call_id": req.get("release_call_id")}, key=req.get("key"), team=self.agents[agent]["team"] if agent in self.agents else None)
        return {"ok": True, "seq": ev.seq, "agent": agent, "until_wall": until}
    def charge_axis(self, agent: str, axis: str, amount: float, *, key: str | None = None, detail: dict[str, Any] | None = None) -> Event:
        with self.lock:
            tm = self.agents[agent]["team"]
            self.budgets.check(agent, tm, axis, amount)
            return self.append("core", "budget.charge", {"agent": agent, "usd": 0.0, "tokens": 0, "axes": {axis: float(amount)}, "scopes": list(scopes_for(agent, tm)), **(detail or {})}, key=key, team=tm)
    def step_tick(self) -> Event: return self.append("core", "sys.tick", {"n": self.tick + 1, "wall": round(time.time(), 3)}, key=f"#tick:{self.tick + 1}")
    def maybe_advance(self) -> bool:
        if self.tick_driver != "lockstep" or self.ended or any((bt := getattr(e, "before_tick", None)) and not bt(self) for e in self.exts.list): return False
        with self.lock:
            if self.ended: return False
            if (mt := self.config.get("budget", {}).get("ticks")) is not None and self.tick >= mt: return bool(self.end("ticks") and False)
            return bool(self.step_tick())
    def end(self, reason: str = "completed") -> Event | None:
        with self.lock: return None if self.ended else self.append("core", "sys.end", {"reason": reason, "spent": self.budgets.totals()}, key="#end")
    def backup_to(self, dest_path: Path) -> Path: return self.log.backup_to(dest_path)
    def close(self) -> None: self.log.close()
    def status(self) -> dict[str, Any]:
        return {"run_id": self.config.get("run_id") or self.folder.name, "tick": self.tick, "ended": self.ended, "last_seq": self.log.last_seq(), "spent": self.budgets.totals(), "unpriced": self.budgets.unpriced["run"], "agents": {a: {"team": i["team"], "state": self.agent_states.get(a, "waiting"), "turn": self.turns[a], "heartbeat": self.heartbeats.get(a)} for a, i in self.agents.items()}}

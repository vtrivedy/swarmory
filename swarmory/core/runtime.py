"""Pure synchronous Runtime wiring EventLog, auth, Budgets, and ExtensionHost."""
from __future__ import annotations

from collections import defaultdict
import hmac
import math
from pathlib import Path
import threading
import time
from typing import Any, Callable

from .auth import ACT_KEY_RE, Refusal, make_token, parse_act, valid_agent_name, verify_token
from .budgets import Budgets, scopes_for
from .event_log import Event, EventLog, KeyMismatch, payload_hash
from .extensions import Act, ExtensionHost, RunView

NO_REACT_KINDS = frozenset({
    "sys.boot",
    "sys.session",
    "sys.end",
    "sys.deliver",
    "sys.heartbeat",
    "budget.charge",
    "budget.pause",
})


def _model_provider(model: str) -> str:
    s = model.lower().strip()
    prefix = s.split("/", 1)[0] if "/" in s else ""
    if prefix in ("anthropic", "openai", "google", "gemini"):
        return "google" if prefix == "gemini" else prefix
    if s.startswith("claude"):
        return "anthropic"
    if s.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "codex")):
        return "openai"
    if s.startswith("gemini"):
        return "google"
    return ""


def _model_ok(configured: str, asked: str) -> bool:
    if configured == asked:
        return True
    bare_cfg = configured.split("/", 1)[-1]
    if bare_cfg in (asked, asked.split("/", 1)[-1]):
        return True
    prov = _model_provider(configured)
    return bool(prov) and prov == _model_provider(asked)


class Runtime:
    """Synchronous event-sourced run kernel: log, auth, budgets, and extension dispatch."""

    def __init__(
        self,
        folder: Path,
        config: dict[str, Any],
        secrets: dict[str, str],
        extensions: list[Any] | None = None,
        *,
        on_commit: Callable[[list[Event], set[str], set[str]], None] | None = None,
        view_factory: Callable[..., Any] | None = None,
    ):
        self.folder = Path(folder)
        self.config = dict(config)
        self.lock = threading.RLock()
        self.secret = secrets["secret"].encode()
        self.op_token = secrets["op"]
        self.view_token = secrets["view"]
        self.proxy_auth = secrets["proxy"]

        self._on_commit = on_commit
        self._view_factory = view_factory or RunView
        self.exts = ExtensionHost(extensions or [])
        self.isolated = bool(
            self.config.get("isolate") or any(getattr(e, "enables_isolation", False) for e in self.exts.list)
        )
        self.record_deliveries = bool(self.config.get("record_deliveries", False))

        self.tick_cfg = dict(self.config.get("tick") or {"driver": "timer", "interval_seconds": 30})
        self.tick_driver = self.tick_cfg.get("driver", "timer")
        limits = self.config.get("limits") or {}
        self.max_act_bytes = int(limits.get("max_act_bytes", 16384))
        self.max_str_bytes = int(limits.get("max_str_bytes", 4096))
        self.max_emit = int(limits.get("max_emits_per_event", 64))

        self.tick = 0
        self.ended = False
        self.started_at = time.time()
        self.agents: dict[str, dict[str, Any]] = {}
        self.teams: set[str] = {t["name"] for t in (self.config.get("teams") or ())}
        self.sessions: dict[str, int] = {}
        self.agent_states: dict[str, str] = {}
        self.heartbeats: dict[str, float] = {}
        self._woke: dict[int, int] = {}
        self._wake_targets: dict[int, tuple[set[str], set[str]]] = {}
        self.turns: dict[str, int] = defaultdict(int)
        self.active_turns: dict[str, int] = {}
        self.last_turn_tick: dict[str, int] = {}
        self._turn_ans: dict[str, int] = defaultdict(int)

        init_limits: dict[str, dict[str, float]] = {"run": dict(self.config.get("budget") or {})}
        for team_cfg in self.config.get("teams") or ():
            if team_cfg.get("budget"):
                init_limits[f"team/{team_cfg['name']}"] = dict(team_cfg["budget"])
        self.budgets = Budgets(
            init_limits,
            hold_ttl=float(limits.get("hold_ttl", 300.0)),
            max_inflight=int(limits.get("max_inflight", 8)),
        )

        self.log = EventLog(self.folder / "events.sqlite")
        self._replaying = True
        need_topics = self.log.last_seq() > 0 and not self.log.has_topics()
        for ev in self.log.iter_events():
            self._apply(ev)
            if need_topics:
                self._route_and_record(ev)
        self._replaying = False
        if self.log.last_seq() == 0:
            self._boot()

    def _boot(self) -> None:
        agents = [dict(a) for a in (self.config.get("agents") or [])]
        all_teams = sorted((self.teams | {a.get("team", "default") for a in agents}) or {"default"})
        self.append(
            "core",
            "sys.boot",
            {
                "run_id": self.config.get("run_id") or self.folder.name,
                "config_hash": self.config.get("config_hash", ""),
                "rng_seed": self.config.get("rng_seed", "0"),
                "agents": agents,
                "teams": all_teams,
                "limits": self.config.get("limits") or {},
                "tick": self.tick_cfg,
                "proxy_policy": self.config.get("proxy_policy") or {},
                "prices": self.config.get("prices") or {},
            },
            key="#boot",
        )
        for agent in agents:
            self.append(
                "core",
                "sys.session",
                {"agent": agent["name"], "n": 1, "state": "started"},
                key=f"#session:{agent['name']}:1",
                team=agent.get("team", "default"),
            )

    def agent_token(self, agent: str) -> str:
        return make_token(self.secret, agent, self.sessions[agent], "agent")

    def proxy_token(self, agent: str) -> str:
        return make_token(self.secret, agent, self.sessions[agent], "proxy")

    def job_proxy_token(self, agent: str, jid: str) -> str:
        session = self.sessions.get(agent, 1)
        jid_hex = jid.encode().hex()
        sig = make_token(self.secret, agent, session, f"job:{jid_hex}").rsplit(".", 1)[-1]
        return f"{agent}.{session}.job-{jid_hex}-{sig}"

    def verify_agent_token(self, token: str) -> dict[str, Any]:
        agent, _ = verify_token(self.secret, token, "agent", self.sessions)
        return self.agents[agent]

    def verify_proxy_token(self, token: str) -> dict[str, Any]:
        agent, _ = verify_token(self.secret, token, "proxy", self.sessions)
        return self.agents[agent]

    def _verify_hold_token(self, token: str) -> tuple[dict[str, Any], bool]:
        parts = token.rsplit(".", 2)
        if len(parts) != 3 or not parts[2].startswith("job-"):
            return self.verify_proxy_token(token), False
        agent, session_str, tail = parts
        job_parts = tail.split("-", 2)
        if len(job_parts) == 3 and session_str.isdigit() and agent in self.sessions:
            session = int(session_str)
            expected_sig = make_token(self.secret, agent, session, f"job:{job_parts[1]}").rsplit(".", 1)[-1]
            if session > 0 and session == self.sessions[agent] and hmac.compare_digest(job_parts[2], expected_sig):
                return self.agents[agent], True
        raise Refusal("stale_token", "invalid or stale token", 403)

    def woke_count(self, seq: int) -> int:
        return self._woke.get(seq, 0)

    def view(
        self,
        viewer_agent: str | None = None,
        viewer_team: str | None = None,
        now: float | None = None,
    ) -> Any:
        effective_team = viewer_team
        if effective_team is None and viewer_agent is not None and self.isolated:
            effective_team = self.agents[viewer_agent]["team"]
        return self._view_factory(self, viewer_agent=viewer_agent, viewer_team=effective_team, now=now)

    def _register_agent(self, raw: dict[str, Any]) -> None:
        info = {**raw, "team": raw.get("team", "default")}
        if not valid_agent_name(info.get("name")):
            raise Refusal("bad_schema", f"invalid agent name {info.get('name')!r}")
        self.agents[info["name"]] = info
        self.teams.add(info["team"])
        self.agent_states.setdefault(info["name"], "waiting")
        if info.get("budget"):
            self.budgets.update_limits(f"agent/{info['name']}", info["budget"])

    def _apply(self, ev: Event) -> None:
        kind, body = ev.kind, ev.body
        if kind == "sys.boot":
            self.started_at = ev.ts
            self.teams.update(body.get("teams") or ())
            for agent in body.get("agents") or ():
                self._register_agent(agent)
        elif kind == "sys.session":
            agent = body["agent"]
            self.sessions[agent] = int(body["n"])
            if agent in self.agents and self.agent_states.get(agent) != "removed":
                self.agent_states[agent] = "waiting"
        elif kind == "sys.tick":
            self.tick = int(body["n"])
        elif kind == "sys.turn.end":
            agent = body["agent"]
            self.turns[agent] = max(self.turns[agent] + 1, int(body.get("turn", self.turns[agent] + 1)))
            self.active_turns.pop(agent, None)
            self.last_turn_tick[agent] = ev.tick
            self._turn_ans[agent] = max(self._turn_ans[agent], self.budgets.answered_seq.get(agent, 0))
            if body.get("status") != "paused" and self.agent_states.get(agent) != "removed":
                self.agent_states[agent] = "waiting"
        elif kind == "sys.end":
            self.ended = True
            self.active_turns.clear()
            for a_name, a_st in list(self.agent_states.items()):
                if a_st == "working":
                    self.agent_states[a_name] = "waiting"
        elif kind == "op.add":
            self._register_agent(body["agent"])
        elif kind == "op.remove":
            self.agent_states[body["agent"]] = "removed"
            self.sessions[body["agent"]] = 0
        elif kind == "op.budget":
            self.budgets.update_limits(body["scope"], body["limits"])
        elif kind.startswith("budget."):
            self.budgets.apply(ev)

        self.exts.apply_event(ev)

    def _route_and_record(self, ev: Event) -> tuple[set[str], set[str]]:
        topics, team_seq, topic_seqs, wake_topics, wake_agents = self.exts.route_event(
            ev, self.view(now=ev.ts), self.agents, self.teams
        )
        if topics:
            rows = [(topic, topic_seqs.get(topic, team_seq), ev.seq) for topic in topics]
            self.log.add_topics(rows)

        self._wake_targets[ev.seq] = (set(wake_topics), set(wake_agents))
        active = {a for a in self.agents if self.agent_states.get(a) != "removed" and a != ev.by}
        if "all" in wake_topics:
            woken = active
        else:
            woken = {
                a for a in active
                if f"team:{self.agents[a]['team']}" in wake_topics or f"agent:{a}" in wake_topics
            } | (wake_agents & active)
        self._woke[ev.seq] = len(woken)

        if ev.kind in ("sys.end", "sys.tick", "op.stop", "op.budget"):
            wake_topics.add("all")
        elif ev.kind in ("op.remove", "op.restart", "budget.pause"):
            if target := ev.body.get("agent"):
                wake_agents.add(target)
            else:
                wake_topics.add("all")
        return wake_topics, wake_agents

    def append(
        self,
        by: str,
        kind: str,
        body: dict[str, Any],
        *,
        key: str | None = None,
        on: int | None = None,
        to: str | None = None,
        team: str | None = None,
        meta: dict[str, Any] | None = None,
        _depth: int = 0,
    ) -> Event:
        committed: list[Event] = []
        wake_topics: set[str] = set()
        wake_agents: set[str] = set()
        stop_reason: str | None = None

        def _commit(event: Event) -> None:
            self._apply(event)
            wt, wa = self._route_and_record(event)
            committed.append(event)
            wake_topics.update(wt)
            wake_agents.update(wa)

        with self.lock, self.log.batch():
            ev_tick = int(body["n"]) if kind == "sys.tick" else self.tick
            ev, inserted = self.log.append(by, kind, body, key=key, tick=ev_tick, on=on, to=to, team=team, meta=meta)
            if not inserted:
                return ev
            _commit(ev)

            if _depth == 0 and kind not in NO_REACT_KINDS:
                reactions = self.exts.react(ev, self.view(now=ev.ts), self.max_emit)
                for idx, (ext_name, item) in enumerate(reactions):
                    em, em_inserted = self.log.append(
                        f"ext:{ext_name}",
                        item.kind,
                        item.body,
                        key=item.key or f"#emit:{ext_name}:{ev.seq}:{idx}",
                        tick=self.tick,
                        on=ev.seq if item.on is None else item.on,
                        to=item.to,
                        team=ev.team if item.team is None else item.team,
                    )
                    if em_inserted:
                        _commit(em)
                        if (em.kind.endswith(".stop") or em.body.get("stop_run")) and not self.ended:
                            stop_reason = str(em.body.get("reason", em.kind))

        if self._on_commit and not self._replaying:
            self._on_commit(committed, wake_topics, wake_agents)
        if stop_reason and not self.ended:
            self.end(stop_reason)
        return ev

    def act(self, agent: str, raw: bytes) -> Event:
        with self.lock:
            info = self.agents[agent]
            team = info["team"]
            visible_agents = {a for a, i in self.agents.items() if i["team"] == team} if self.isolated else set(self.agents)
            audiences = visible_agents | ({team, "all"} if self.isolated else (set(self.teams) | {"all"}))
            parsed = parse_act(
                raw,
                agent,
                team,
                info.get("actions"),
                self.exts.actions,
                visible_agents,
                audiences,
                self.max_act_bytes,
                self.max_str_bytes,
            )
            prev = self.log.find_key(agent, parsed["kind"], parsed["key"])
            if prev is not None:
                if prev[1] != payload_hash(parsed["to"], parsed["on"], parsed["body"]):
                    raise KeyMismatch("key mismatch")
                return prev[0]

            action = Act(
                agent,
                parsed["action"],
                parsed["kind"],
                parsed["key"],
                parsed["to"],
                parsed["on"],
                team,
                parsed["body"],
                parsed["meta"],
            )
            refusal = self.exts.check_action(action, self.view(viewer_agent=agent))
            if refusal is not None:
                self.append(
                    "core",
                    "sys.refusal",
                    {"agent": agent, "action": parsed["action"], "kind": refusal.kind, "text": refusal.text},
                    key=f"#refusal:{agent}:{parsed['key']}",
                    to=agent,
                    team=team,
                )
                raise refusal

            return self.append(
                agent,
                parsed["kind"],
                parsed["body"],
                key=parsed["key"],
                on=parsed["on"],
                to=parsed["to"],
                team=team,
                meta=parsed["meta"],
            )

    def deliver(self, agent: str, after: int = 0, limit: int = 50, *, wake_only: bool = False) -> dict[str, Any]:
        def _reply(status: str, cur: int = after, evs: Any = (), more: bool = False, **extra: Any) -> dict[str, Any]:
            return {"status": status, "tick": self.tick, "cursor": cur, "events": list(evs), "has_more": more, **extra}

        with self.lock:
            if self.ended:
                return _reply("ended")
            if pause_wait := self.budgets.paused_wait(agent):
                return _reply("paused", wait_s=round(pause_wait, 3))
            if self.agent_states.get(agent) == "removed":
                return _reply("removed")
            team = self.agents[agent]["team"]
            if self.budgets.is_over(agent, team):
                return _reply("budget_spent")

            topics = (f"team:{team}", f"agent:{agent}") if self.isolated else ("all", f"team:{team}", f"agent:{agent}")
            events, cursor, has_more = self.log.query_topics(topics, after=after, limit=limit)

            wake_tick = self.exts.wake_at(agent, len(events), self.view(viewer_agent=agent))
            if wake_tick is None or wake_tick > self.tick:
                return _reply("wait", wake=False)

            should_wake = False
            for ev in events:
                if ev.by == agent:
                    continue
                targets = self._wake_targets.get(ev.seq)
                if targets is None:
                    should_wake = True
                    break
                wt, wa = targets
                if "all" in wt or f"team:{team}" in wt or f"agent:{agent}" in wt or agent in wa:
                    should_wake = True
                    break

            if wake_only and events and not should_wake and not has_more:
                return _reply("ok", after, (), False, wake=False)
            if self.record_deliveries and events:
                self.append(
                    "core",
                    "sys.deliver",
                    {"agent": agent, "after": after, "cursor": cursor, "seqs": [e.seq for e in events]},
                    key=f"#deliver:{agent}:{after}:{cursor}",
                    team=team,
                )
            return _reply("ok", cursor, [e.to_dict(include_meta=False) for e in events], has_more, wake=should_wake)

    def display_turn(self, agent: str) -> int:
        return max(self.turns.get(agent, 0), self.active_turns.get(agent, 0))

    def heartbeat(self, agent: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        with self.lock:
            self.heartbeats[agent] = time.time()
            if not self.ended and agent in self.agents and self.agent_states.get(agent) != "removed":
                st = req.get("state")
                if st in ("working", "waiting"):
                    self.agent_states[agent] = st
                if st == "working":
                    raw_t = req.get("turn")
                    t_num = int(raw_t) if isinstance(raw_t, int) and not isinstance(raw_t, bool) and raw_t > 0 else (self.turns[agent] + 1)
                    self.active_turns[agent] = max(self.active_turns.get(agent, 0), t_num)
                elif st == "waiting":
                    self.active_turns.pop(agent, None)
            return {
                "ok": True,
                "tick": self.tick,
                "ended": self.ended,
                "wait_s": round(self.budgets.paused_wait(agent), 3),
            }

    def turn_end(self, agent: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = body or {}
        with self.lock:
            team = self.agents[agent]["team"]
            if req.get("status") == "paused" or self.budgets.paused_wait(agent) > 0:
                return {"status": "paused", "wait_s": round(max(1.0, self.budgets.paused_wait(agent)), 3)}
            if req.get("check_model") and self.budgets.answered_seq.get(agent, 0) <= self._turn_ans.get(agent, 0):
                status = "budget_spent" if self.budgets.is_over(agent, team) else "no_model_answer"
                return {"status": status, "wait_s": 0}
            turn_num = int(req.get("turn", self.turns[agent] + 1))
            meta = dict(req.get("meta") or {})
            for extra_key in ("seen_cursor", "call_id"):
                if extra_key in req:
                    meta[extra_key] = req[extra_key]
            self.append(
                "core",
                "sys.turn.end",
                {"agent": agent, "turn": turn_num, "status": req.get("status", "ok")},
                team=team,
                meta=meta,
            )
        self.maybe_advance()
        with self.lock:
            return {"status": "ok", "tick": self.tick, "turn": turn_num}

    def op(self, req: dict[str, Any]) -> Event:
        action = req.get("action")
        key = req.get("key")
        valid_ops = ("steer", "stop", "add", "remove", "restart", "budget")
        if action not in valid_ops or type(key) is not str or not ACT_KEY_RE.match(key):
            raise Refusal("bad_schema", "invalid op action or key")

        with self.lock:
            if self.ended and action in ("add", "restart"):
                raise Refusal("run_ended", f"cannot {action} agent after run has ended", 409)
            if action == "steer":
                to = req.get("to")
                if to in self.agents:
                    team = self.agents[to]["team"]
                elif to in self.teams:
                    team = to
                else:
                    team = None
                return self.append("op", "op.steer", {"text": str(req.get("text", ""))}, key=key, to=to, team=team)

            if action == "stop":
                reason = str(req.get("reason", "operator"))
                ev = self.append("op", "op.stop", {"reason": reason}, key=key)
                self.end(reason)
                return ev

            if action == "add":
                raw_agent = dict(req.get("agent") or {})
                agent = {**raw_agent, "team": raw_agent.get("team", "default")}
                if self.log.find_key("op", "op.add", key):
                    return self.append("op", "op.add", {"agent": agent}, key=key, team=agent["team"])
                if not valid_agent_name(agent.get("name")) or agent["name"] in self.agents:
                    raise Refusal("bad_schema", "add requires valid unique agent.name")
                ev = self.append("op", "op.add", {"agent": agent}, key=key, team=agent["team"])
                self.append(
                    "core",
                    "sys.session",
                    {"agent": agent["name"], "n": 1, "state": "added"},
                    key=f"#session:{agent['name']}:1",
                    team=agent["team"],
                )
                return ev

            if action in ("remove", "restart"):
                name = str(req.get("agent", ""))
                if name not in self.agents:
                    raise Refusal("bad_schema", f"unknown agent {name!r}")
                team = self.agents[name]["team"]
                if action == "remove":
                    return self.append("op", "op.remove", {"agent": name}, key=key, team=team)
                rbody = {"agent": name, "reset_to": req.get("reset_to"), "fresh_session": bool(req.get("fresh_session"))}
                if self.log.find_key("op", "op.restart", key):
                    return self.append("op", "op.restart", rbody, key=key, team=team)
                next_session = self.sessions.get(name, 0) + 1
                ev = self.append("op", "op.restart", rbody, key=key, team=team)
                self.append(
                    "core",
                    "sys.session",
                    {"agent": name, "n": next_session, "state": "restarted"},
                    key=f"#session:{name}:{next_session}",
                    team=team,
                )
                return ev

            scope = str(req.get("scope", ""))
            limits = req.get("limits")
            if not scope or type(limits) is not dict:
                raise Refusal("bad_schema", "budget requires scope and limits dict")
            return self.append(
                "op",
                "op.budget",
                {"scope": scope, "limits": {k: float(v) for k, v in limits.items()}},
                key=key,
            )

    def internal_boot(self, req: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            return {
                "run_id": self.config.get("run_id") or self.folder.name,
                "config_hash": self.config.get("config_hash", ""),
                "agents": list(self.agents.values()),
                "teams": sorted(self.teams),
                "prices": self.config.get("prices") or {},
                "proxy_policy": self.config.get("proxy_policy") or {},
                "proxy_services": self.config.get("proxy_service") or [],
                "limits": self.config.get("limits") or {},
            }

    def internal_hold(self, req: dict[str, Any]) -> dict[str, Any]:
        info, is_job = self._verify_hold_token(str(req.get("token") or req.get("proxy_token") or ""))
        agent = info["name"]
        team = info["team"]
        policy = self.config.get("proxy_policy") or {}
        if req.get("check_only"):
            return {
                "ok": True,
                "agent": agent,
                "team": team,
                "model": info.get("model"),
                "turn": self.turns[agent],
                "proxy_policy": policy,
            }

        call_id = req.get("call_id")
        est = req.get("est_usd", 0.0)
        if type(call_id) is not str or not call_id or type(est) is bool or not isinstance(est, (int, float)) or not math.isfinite(est) or est < 0:
            raise Refusal("bad_schema", "hold requires call_id and finite non-negative est_usd")
        if not is_job and info.get("model") and req.get("model") and not _model_ok(info["model"], req["model"]):
            raise Refusal("model_mismatch", f"agent {agent} may only call {info['model']}", 403)

        with self.lock:
            self.budgets.place_hold(call_id, agent, team, float(est))
            if not self.ended and self.agent_states.get(agent) != "removed":
                self.agent_states[agent] = "working"
                self.active_turns[agent] = max(self.active_turns.get(agent, 0), self.turns[agent] + 1)
        return {
            "ok": True,
            "call_id": call_id,
            "agent": agent,
            "team": team,
            "model": info.get("model"),
            "turn": self.turns[agent],
            "est_usd": float(est),
            "proxy_policy": policy,
        }

    def internal_charge(self, req: dict[str, Any]) -> dict[str, Any]:
        call_id = str(req.get("call_id") or "")
        agent = str(req.get("agent") or "")
        if not call_id or agent not in self.agents:
            raise Refusal("bad_schema", "charge requires call_id and valid agent")

        team = self.agents[agent]["team"]
        usage = dict(req.get("usage") or {})
        for field_name in ("input", "cached", "written", "written_1h", "output", "reasoning", "web_searches"):
            if field_name in req:
                usage[field_name] = req[field_name]
        if req.get("tokens") is not None:
            tokens = int(req["tokens"])
        else:
            tokens = sum(int(usage.get(k, 0)) for k in ("input", "cached", "written", "written_1h", "output"))

        unpriced = bool(req.get("unpriced") or ("usd" in req and req["usd"] is None))
        if unpriced:
            usd = None
        elif req.get("usd") is not None:
            usd = float(req["usd"])
        else:
            usd = float(req.get("held_usd") or 0.0)

        body: dict[str, Any] = {
            "call_id": call_id,
            "agent": agent,
            "model": req.get("model", ""),
            "asked_model": req.get("asked_model", ""),
            "usd": usd,
            "unpriced": unpriced,
            "tokens": tokens,
            "usage": usage,
            "scopes": list(scopes_for(agent, team)),
            "aborted": bool(req.get("aborted", False)),
            "incomplete": bool(req.get("incomplete", False)),
            "ms": req.get("ms", 0),
            "axes": dict(req.get("axes") or {}),
        }
        if "subscription" in req:
            body["subscription"] = bool(req["subscription"])

        ev = self.append("proxy", "budget.charge", body, key=f"#charge:{call_id}", team=team)
        return {"ok": True, "seq": ev.seq, "call_id": call_id, "usd": usd, "unpriced": unpriced, "tokens": tokens}

    def internal_pause(self, req: dict[str, Any]) -> dict[str, Any]:
        agent = req.get("agent")
        until_wall = float(req["until_wall"]) if req.get("until_wall") is not None else time.time() + float(req.get("seconds", 30.0))
        team = self.agents[agent]["team"] if agent in self.agents else None
        ev = self.append(
            "proxy",
            "budget.pause",
            {
                "agent": agent,
                "until_wall": until_wall,
                "reason": str(req.get("reason") or "upstream_pause"),
                "release_call_id": req.get("release_call_id"),
            },
            key=req.get("key"),
            team=team,
        )
        return {"ok": True, "seq": ev.seq, "agent": agent, "until_wall": until_wall}

    def charge_axis(
        self,
        agent: str,
        axis: str,
        amount: float,
        *,
        key: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> Event:
        with self.lock:
            team = self.agents[agent]["team"]
            self.budgets.check(agent, team, axis, amount)
            body = {
                "agent": agent,
                "usd": 0.0,
                "tokens": 0,
                "axes": {axis: float(amount)},
                "scopes": list(scopes_for(agent, team)),
                **(detail or {}),
            }
            return self.append("core", "budget.charge", body, key=key, team=team)

    def step_tick(self) -> Event:
        with self.lock:
            return self.append("core", "sys.tick", {"n": self.tick + 1, "wall": round(time.time(), 3)}, key=f"#tick:{self.tick + 1}")

    def maybe_advance(self) -> bool:
        if self.tick_driver != "lockstep" or self.ended:
            return False
        for ext in self.exts.list:
            before_tick = getattr(ext, "before_tick", None)
            if before_tick is not None and not before_tick(self):
                return False
        with self.lock:
            if self.ended:
                return False
            max_ticks = self.config.get("budget", {}).get("ticks")
            if max_ticks is not None and self.tick >= max_ticks:
                self.end("ticks")
                return False
            self.step_tick()
            return True

    def end(self, reason: str = "completed") -> Event | None:
        with self.lock:
            if self.ended:
                return None
            return self.append("core", "sys.end", {"reason": reason, "spent": self.budgets.totals()}, key="#end")

    def backup_to(self, dest_path: Path) -> Path:
        return self.log.backup_to(dest_path)

    def close(self) -> None:
        self.log.close()

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "run_id": self.config.get("run_id") or self.folder.name,
                "tick": self.tick,
                "ended": self.ended,
                "last_seq": self.log.last_seq(),
                "spent": self.budgets.totals(),
                "unpriced": self.budgets.unpriced["run"],
                "agents": {
                    name: {
                        "team": info["team"],
                        "state": self.agent_states.get(name, "waiting"),
                        "turn": self.display_turn(name),
                        "heartbeat": self.heartbeats.get(name),
                    }
                    for name, info in self.agents.items()
                },
            }

"""Pure synchronous Runtime wiring EventLog, auth, Budgets, and ExtensionHost."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import hmac
import inspect
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any, Callable

from swarmory.models import is_model_snapshot, model_provider

from .auth import ACT_KEY_RE, Refusal, make_token, parse_act, valid_agent_name, verify_token
from .budgets import Budgets, scopes_for
from .event_log import Event, EventLog, KeyMismatch, payload_hash
from .extensions import Act, BaseExtension, ExtensionHost, RunView

logger = logging.getLogger(__name__)

NO_REACT_KINDS = frozenset({
    "sys.boot", "sys.session", "sys.worker_exit", "sys.stopping", "sys.end", "sys.deliver", "sys.heartbeat", "sys.winddown", "budget.charge", "budget.pause",
})


class _MemoryEventLog:
    """Minimal read-only EventLog stand-in when replaying pre-fetched events."""

    def __init__(self, events: list[Event]) -> None:
        self._events, self._by_seq, self._closed, self.read_only = list(events), {e.seq: e for e in events}, False, True

    def last_seq(self) -> int: return self._events[-1].seq if self._events else 0
    def has_topics(self) -> bool: return False
    def get(self, seq: int) -> Event | None: return self._by_seq.get(seq)
    def iter_events(self, after: int = 0, limit: int | None = None) -> list[Event]:
        out = [e for e in self._events if e.seq > after]
        return out[:limit] if limit is not None else out
    def close(self) -> None: self._closed = True


class Runtime:
    """Synchronous event-sourced run kernel: log, auth, budgets, and extension dispatch."""

    def __init__(
        self,
        folder: Path,
        config: dict[str, Any],
        secrets: dict[str, str] | None = None,
        extensions: list[Any] | None = None,
        *,
        on_commit: Callable[[list[Event], set[str], set[str]], None] | None = None,
        view_factory: Callable[..., Any] | None = None,
        read_only: bool = False,
        max_usd: float | None = None,
        events: list[Event] | None = None,
    ):
        self.folder = Path(folder)
        self.config = dict(config)
        self.read_only = bool(read_only)
        self.cutoff_seq: int | None = None
        self.last_event_ts: float | None = None
        self.lock = threading.RLock()
        sec = secrets or {}
        get_sec = (lambda k: sec[k]) if not self.read_only else (lambda k: str(sec.get(k, "")))
        self.secret, self.op_token, self.view_token, self.proxy_auth = get_sec("secret").encode(), get_sec("op"), get_sec("view"), get_sec("proxy")

        self._on_commit = on_commit
        self._service_loop: asyncio.AbstractEventLoop | None = None
        self._service_rt: Any = None
        self._commit_tasks: set[asyncio.Task[Any]] = set()
        self._pending_commits: int = 0
        self._idle_parked: dict[str, tuple[int, int]] = {}
        self._view_factory = view_factory or RunView
        self.exts = ExtensionHost(extensions or [])
        self.record_deliveries = bool(self.config.get("record_deliveries", False))

        self.tick_cfg = dict(self.config.get("tick") or {"driver": "timer", "interval_seconds": 30})
        self.tick_driver = "timer"
        limits = self.config.get("limits") or {}
        self.max_act_bytes = int(limits.get("max_act_bytes", 65536))
        self.max_str_bytes = int(limits.get("max_str_bytes", 16384))
        self.max_emit = int(limits.get("max_emits_per_event", 64))

        self.tick = 0
        self.ended = False
        self.end_reason: str | None = None
        self.finalized = False
        self.service_errors: list[str] = []
        self.unsettled_calls = 0
        self.started_at = time.time()
        self.agents: dict[str, dict[str, Any]] = {}
        self.teams: set[str] = {t["name"] for t in (self.config.get("teams") or ()) if isinstance(t, dict) and t.get("name")}
        self.sessions: dict[str, int] = {}
        self.session_options: dict[str, dict[str, Any]] = {}
        self.worker_exits: dict[str, dict[str, Any]] = {}
        self.validate_roster: Callable[[list[dict[str, Any]]], None] | None = None
        self.agent_states: dict[str, str] = {}
        self.heartbeats: dict[str, float] = {}
        self._fault: Exception | None = None
        self.turns: dict[str, int] = defaultdict(int)
        self.turn_cursors: dict[str, int] = defaultdict(int)
        self.active_turns: dict[str, int] = {}
        self.last_turn_tick: dict[str, int] = {}

        init_limits: dict[str, dict[str, float]] = {"run": dict(self.config.get("budget") or {})}
        for team_cfg in self.config.get("teams") or ():
            if isinstance(team_cfg, dict) and team_cfg.get("budget"):
                init_limits[f"team/{team_cfg['name']}"] = dict(team_cfg["budget"])
        self.budgets = Budgets(
            init_limits,
            hold_ttl=float(limits.get("hold_ttl", 300.0)),
            max_inflight=int(limits.get("max_inflight", 8)),
        )

        if self.read_only and events is not None:
            self.log = _MemoryEventLog(events)
            replay_events = list(events)
        else:
            self.log = EventLog(self.folder / "events.sqlite", read_only=self.read_only)
            replay_events = self.log.iter_events()
        try:
            self._restore(replay_events, max_usd)
            if not self.read_only and self.log.last_seq() == 0:
                self._boot()
        except BaseException:
            self.log.close()
            raise

    def _restore(self, replay_events: list[Event], max_usd: float | None) -> None:
        routed = self.log.last_seq() if self.read_only else self.log.last_routed()
        for ev in replay_events:
            if max_usd is not None and ev.kind == "budget.charge" and not ev.body.get("aborted"):
                raw_usd = ev.body.get("usd")
                usd_val = 0.0 if raw_usd is None else float(raw_usd)
                if self.budgets.spent["run"]["usd"] + usd_val > max_usd:
                    self.cutoff_seq = ev.seq
                    break
            if ev.seq > routed:
                self._route_and_record(ev, ev.seq)
            self._apply(ev)
            self.last_event_ts = ev.ts

    def ext(self, name: str) -> Any:
        return self.exts.by_name.get(name)

    def action_schemas(self, agent: str | None = None) -> dict[str, dict[str, Any]]:
        if agent is None:
            return self.exts.actions
        return self.exts.catalog.for_agent(self.agents[agent])

    def read_tools(self) -> list[dict[str, Any]]:
        return self.exts.read_tool_specs()

    def bind_service_loop(self, loop: asyncio.AbstractEventLoop | None, srt: Any = None) -> None:
        """Bind an asyncio loop so `ServiceExtension.on_commit(events, srt)` runs asynchronously after commits."""
        self._service_loop = loop
        if srt is not None or self._service_rt is None:
            self._service_rt = srt if srt is not None else self

    def _dispatch_ext_commits(self, events: list[Event]) -> None:
        loop = self._service_loop
        if not events or loop is None or loop.is_closed():
            return
        srt = self._service_rt if self._service_rt is not None else self
        callbacks = [fn for obj in self.exts.list if (fn := getattr(obj, "on_commit", None)) is not None]
        if not callbacks:
            return

        def _done(t: asyncio.Task[Any]) -> None:
            self._commit_tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                self.service_errors.append(f"on_commit: {type(t.exception()).__name__}")
                logger.exception("extension on_commit failed", exc_info=t.exception())

        def _invoke() -> None:
            try:
                for fn in callbacks:
                    try:
                        res = fn(events, srt)
                        if inspect.isawaitable(res):
                            task = loop.create_task(res)
                            self._commit_tasks.add(task)
                            task.add_done_callback(_done)
                    except Exception as exc:
                        self.service_errors.append(f"on_commit: {type(exc).__name__}")
                        logger.exception("extension on_commit failed")
            finally:
                with self.lock:
                    self._pending_commits = max(0, self._pending_commits - 1)

        with self.lock:
            self._pending_commits += 1
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _invoke()
        else:
            try:
                loop.call_soon_threadsafe(_invoke)
            except RuntimeError:
                with self.lock:
                    self._pending_commits = max(0, self._pending_commits - 1)

    async def flush_commits(self) -> None:
        """Wait through completion callbacks without giving a waiter ownership of the work."""
        await asyncio.sleep(0)  # Pick up commits dispatched from other threads.
        while self._pending_commits > 0 or self._commit_tasks:
            if self._commit_tasks:
                await asyncio.wait(tuple(self._commit_tasks))
            await asyncio.sleep(0)

    def _boot(self) -> None:
        agents = [dict(a) for a in (self.config.get("agents") or [])]
        all_teams = sorted((self.teams | {a.get("team", "default") for a in agents}) or {"default"})
        team_specs = {team["name"]: team for team in self.config.get("teams", ())}
        self.append(
            "core",
            "sys.boot",
            {
                "run_id": self.config.get("run_id") or self.folder.name,
                "config_hash": self.config.get("config_hash", ""),
                "rng_seed": self.config.get("rng_seed", "0"),
                "agents": agents,
                "teams": [team_specs.get(name, {"name": name}) for name in all_teams],
                "extensions": {
                    ext.name: {k: getattr(ext, k) for k in getattr(ext, "replay_fields", ())}
                    for ext in self.exts.list
                },
                "budgets": self.budgets.limits,
                "limits": self.config.get("limits") or {},
                "tick": self.tick_cfg,
                "no_web": bool(self.config.get("no_web", False)),
                "prices": self.config.get("prices") or {},
            },
            key="#boot",
        )

    def agent_token(self, agent: str) -> str:
        return make_token(self.secret, agent, self.sessions[agent], "agent")

    def proxy_token(self, agent: str) -> str:
        return make_token(self.secret, agent, self.sessions[agent], "proxy")

    def scoped_proxy_token(self, agent: str, scope: str) -> str:
        """Mint a session-fenced scoped proxy token for extensions (e.g. `job:j1`, `fork_flush:r1`)."""
        if not scope or type(scope) is not str:
            raise ValueError("scope must be a non-empty string")
        session = self.sessions[agent]
        scope_hex = scope.encode("utf-8").hex()
        sig = make_token(self.secret, agent, session, f"scope:{scope_hex}").rsplit(".", 1)[-1]
        return f"{agent}.{session}.sc-{scope_hex}-{sig}"

    def verify_agent_token(self, token: str) -> dict[str, Any]:
        agent, _ = verify_token(self.secret, token, "agent", self.sessions)
        return self.agents[agent]

    def verify_proxy_token(self, token: str) -> dict[str, Any]:
        agent, _ = verify_token(self.secret, token, "proxy", self.sessions)
        return self.agents[agent]

    def _verify_hold_token(self, token: str) -> tuple[dict[str, Any], str | None]:
        parts = token.rsplit(".", 2)
        if len(parts) != 3 or not parts[2].startswith("sc-"):
            return self.verify_proxy_token(token), None
        agent, session_str, tail = parts
        sc_parts = tail.split("-", 2)
        if len(sc_parts) == 3 and sc_parts[1] and session_str.isdigit() and agent in self.sessions:
            session = int(session_str)
            expected_sig = make_token(self.secret, agent, session, f"scope:{sc_parts[1]}").rsplit(".", 1)[-1]
            if session > 0 and session == self.sessions[agent] and hmac.compare_digest(sc_parts[2], expected_sig):
                try:
                    scope = bytes.fromhex(sc_parts[1]).decode("utf-8")
                except ValueError:
                    scope = sc_parts[1]
                return self.agents[agent], scope
        raise Refusal("stale_token", "invalid or stale token", 403)

    def woke_count(self, seq: int) -> int:
        return len(self.log.wake_targets([seq]).get(seq, ()))

    def view(
        self,
        viewer_agent: str | None = None,
        viewer_team: str | None = None,
        now: float | None = None,
    ) -> Any:
        if self._fault:
            raise RuntimeError("run projection failed, reopen the run") from self._fault
        effective_team = viewer_team
        if effective_team is None and viewer_agent is not None:
            effective_team = self.agents[viewer_agent]["team"]
        return self._view_factory(self, viewer_agent=viewer_agent, viewer_team=effective_team, now=now)

    def _register_agent(self, raw: dict[str, Any]) -> None:
        info = {**raw, "team": raw.get("team", "default")}
        if not valid_agent_name(info.get("name")):
            raise Refusal("bad_schema", f"invalid agent name {info.get('name')!r}")
        self.agents[info["name"]] = info
        self.teams.add(info["team"])
        self._set_session(info["name"], 1)
        if info.get("budget"):
            self.budgets.update_limits(f"agent/{info['name']}", info["budget"])

    def _set_session(self, name: str, generation: int, **options: Any) -> None:
        self.sessions[name] = generation
        self.session_options[name] = options
        self.agent_states[name] = "waiting" if generation else "removed"
        self.active_turns.pop(name, None)
        self._idle_parked.pop(name, None)
        self.heartbeats.pop(name, None)
        self.budgets.answered.discard(name)
        self.budgets.declined.pop(name, None)

    def _apply(self, ev: Event) -> None:
        kind, body = ev.kind, ev.body
        if kind == "sys.boot":
            self.config["run_id"] = body["run_id"]
            self.started_at = ev.ts
            if "budgets" in body:
                self.budgets.limits = {scope: dict(caps) for scope, caps in body["budgets"].items()}
            self.teams.update(t["name"] for t in body.get("teams") or ())
            for agent in body.get("agents") or ():
                self._register_agent(agent)
        elif kind == "sys.session":  # Older logs recorded session changes separately.
            self.sessions[body["agent"]] = int(body["n"])
        elif kind == "sys.worker_exit":
            name = body["agent"]
            self.worker_exits[name] = body
            self.active_turns.pop(name, None)
            self._idle_parked.pop(name, None)
            if body["retry"]:
                self._set_session(name, body["session"] + 1, fresh_session=True)
            else:
                self.agent_states[name] = "exited" if body["exit_code"] == 0 else "failed"
        elif kind == "sys.tick":
            self.tick = int(body["n"])
        elif kind == "sys.turn.end":
            agent = body["agent"]
            self.turns[agent] = max(self.turns[agent] + 1, int(body.get("turn", self.turns[agent] + 1)))
            seen = ev.meta.get("seen_cursor")
            if body.get("status", "ok") == "ok" and type(seen) is int and self.turn_cursors[agent] < seen < ev.seq:
                self.turn_cursors[agent] = seen
            self.active_turns.pop(agent, None)
            self.last_turn_tick[agent] = ev.tick
            self.budgets.answered.discard(agent)
            self.budgets.declined.pop(agent, None)
            if body.get("status") != "paused" and self.agent_states.get(agent) != "removed":
                self.agent_states[agent] = "waiting"
            if body.get("status", "ok") == "ok" and self.agent_states.get(agent) == "waiting":
                cur_gen = self.sessions.get(agent, 0)
                prev = self._idle_parked.get(agent)
                prev_cur = prev[1] if (prev is not None and prev[0] == cur_gen) else 0
                self._idle_parked[agent] = (cur_gen, max(prev_cur, self.turn_cursors[agent]))
            else:
                self._idle_parked.pop(agent, None)
        elif kind in ("op.stop", "sys.stopping", "sys.end"):
            self.ended = True
            if kind == "sys.end":
                self.finalized = True
                self.service_errors = list(body.get("service_errors", ()))
                self.unsettled_calls = int(body.get("unsettled_calls", 0))
            self.end_reason = str(body.get("reason", "completed"))
            self.active_turns.clear()
            for a_name, a_st in list(self.agent_states.items()):
                if a_st in ("working", "waiting"):
                    self.agent_states[a_name] = "stopped" if self.finalized else "stopping"
                elif a_st == "stopping" and self.finalized:
                    self.agent_states[a_name] = "stopped"
        elif kind == "op.add":
            self._register_agent(body["agent"])
        elif kind == "op.remove":
            self._set_session(body["agent"], 0)
        elif kind == "op.restart":
            name = body["agent"]
            self.worker_exits.pop(name, None)
            self._set_session(name, self.sessions[name] + 1, reset_to=body.get("reset_to"),
                              fresh_session=bool(body.get("fresh_session")))
        elif kind == "op.budget":
            self.budgets.update_limits(body["scope"], body["limits"])
        elif kind.startswith("budget."):
            name = body.get("agent")
            current = name is None or (
                body.get("session", self.sessions[name]) == self.sessions[name]
                and body.get("turn", self.turns[name] + 1) == self.turns[name] + 1
            )
            self.budgets.apply(ev, current_turn=current)

        self.exts.apply_event(ev)

    def _route_and_record(self, ev: Event, root: int) -> tuple[set[str], set[str]]:
        topics, wake_topics, wake_agents = self.exts.route_event(
            ev, self.view(now=ev.ts), self.agents, self.teams
        )
        active = {a for a in self.agents if self.agent_states.get(a) in ("waiting", "working") and a != ev.by}
        if "all" in wake_topics:
            woken = active
        else:
            woken = {
                a for a in active
                if f"team:{self.agents[a]['team']}" in wake_topics or f"agent:{a}" in wake_topics
            } | (wake_agents & active)
        self.log.record_route(ev.seq, root, topics, woken)

        if ev.kind in ("sys.end", "sys.stopping", "sys.tick", "op.stop", "op.budget"):
            wake_topics.add("all")
        elif ev.kind in ("budget.charge", "budget.pause") and (ev.body.get("call_id") or ev.body.get("release_call_id")):
            wake_topics.add("all")  # Recheck reservations without scheduling a model turn.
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
        ts: float | None = None,
    ) -> Event:
        """Commit the action, reactions and routing before changing any projection."""
        if self.read_only:
            raise PermissionError("runtime is read-only")
        wake_topics: set[str] = set()
        wake_agents: set[str] = set()
        stop_reason: str | None = None
        with self.lock:
            if self._fault:
                raise RuntimeError("cannot append after projection failure") from self._fault
            with self.log.batch():
                tick = int(body["n"]) if kind == "sys.tick" else self.tick
                ev, inserted = self.log.append(by, kind, body, key=key, tick=tick, on=on, to=to, team=team, meta=meta, ts=ts)
                if not inserted:
                    return ev
                if self.finalized:
                    raise Refusal("run_ended", "cannot append after final accounting", 409)
                committed = [ev]
                if kind not in NO_REACT_KINDS:
                    reactions = self.exts.react(ev, self.view(now=ev.ts), self.max_emit)
                    for idx, (ext_name, item) in enumerate(reactions):
                        em, added = self.log.append(
                            f"ext:{ext_name}", item.kind, item.body,
                            key=item.key or f"#emit:{ext_name}:{ev.seq}:{idx}",
                            tick=tick, ts=ev.ts, on=ev.seq if item.on is None else item.on,
                            to=item.to, team=ev.team if item.team is None else item.team,
                        )
                        if added:
                            committed.append(em)
                            if em.body.get("stop_run") is True:
                                stop_reason = str(em.body.get("reason", em.kind))
                for event in committed:
                    wt, wa = self._route_and_record(event, ev.seq)
                    wake_topics.update(wt)
                    wake_agents.update(wa)

            try:
                for event in committed:
                    self._apply(event)
                    self.last_event_ts = event.ts
            except Exception as exc:
                # The log is durable. Never serve a partially folded projection.
                self._fault = exc
                self.ended, self.end_reason = True, "projection_failed"
                raise

            if self._on_commit:
                self._on_commit(committed, wake_topics, wake_agents)
            if ev.kind != "sys.end":
                self._dispatch_ext_commits(committed)
            if stop_reason and not self.ended:
                self.end(stop_reason)
        return ev

    def act(self, agent: str, raw: bytes) -> Event:
        if self.read_only:
            raise PermissionError("runtime is read-only")
        with self.lock:
            info = self.agents[agent]
            team = info["team"]
            visible_agents = {a for a, i in self.agents.items() if i["team"] == team}
            parsed = parse_act(
                raw, team, self.exts.actions,
                visible_agents, visible_agents | {team, "all"}, self.max_act_bytes, self.max_str_bytes,
            )
            if (prev := self.log.find_key(agent, parsed["kind"], parsed["key"])) is not None:
                if prev[1] != payload_hash(parsed["to"], parsed["on"], parsed["body"]):
                    raise KeyMismatch("key mismatch")
                return prev[0]

            if self.ended or self.agent_states.get(agent) in ("removed", "exited", "failed"):
                raise Refusal("run_ended", "agent is no longer active", 409)
            action = Act(agent, parsed["action"], parsed["kind"], parsed["key"], parsed["to"], parsed["on"], team, parsed["body"], parsed["meta"])
            act_view = self.view(viewer_agent=agent)
            refusal = self.exts.check_action(action, act_view)
            if refusal is not None:
                self.append(
                    "core", "sys.refusal", {"agent": agent, "action": parsed["action"], "kind": refusal.kind, "text": refusal.text},
                    to=agent, team=team,
                )
                raise refusal

            meta = {**action.meta, "result": action.result} if action.result else action.meta
            return self.append(agent, action.kind, action.body, key=action.key, on=action.on, to=action.to,
                               team=team, meta=meta, ts=act_view.now)

    def inbox_topics(self, agent: str) -> tuple[str, ...]:
        return ("all", f"team:{self.agents[agent]['team']}", f"agent:{agent}")

    def peek(
        self,
        agent: str,
        after: int,
        limit: int,
        *,
        tail: bool = False,
        kind: str | None = None,
        before: int | None = None,
    ) -> dict[str, Any]:
        """Read an independent MCP subscription without scheduling or acknowledging worker turns."""
        with self.lock:
            topics = self.inbox_topics(agent)
            head = self.log.topic_head(topics)
            if tail:
                events, cursor, more = self.log.query_topics_tail(topics, limit=limit, kind=kind, before=before)
                return {
                    "events": [e.to_dict(include_meta=False) for e in events],
                    "cursor": max(cursor, head) if before is None else cursor,
                    "has_more": more,
                    "last_seq": head,
                    "run_id": self.config["run_id"],
                }
            events, cursor, more = self.log.query_topics(topics, after=after, limit=limit)
            return {"events": [e.to_dict(include_meta=False) for e in events], "cursor": cursor,
                    "has_more": more, "last_seq": head, "run_id": self.config["run_id"]}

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
            if reason := self.budgets.blocked(agent, team):
                return _reply("budget_spent", reason=reason)

            events, cursor, has_more = self.log.query_topics(self.inbox_topics(agent), after=after, limit=limit)

            view = self.view(viewer_agent=agent)
            wake_tick = self.exts.wake_at(agent, len(events), view)
            if wake_tick is None or wake_tick > self.tick:
                return _reply("wait", wake=False)

            targets = self.log.wake_targets([ev.seq for ev in events])
            should_wake = any(agent in targets.get(ev.seq, ()) and self.exts.wake_pending(ev, view) for ev in events)

            if wake_only and events and not should_wake and not has_more:
                return _reply("ok", after, (), False, wake=False)
            if events and should_wake:
                self._idle_parked.pop(agent, None)
            if self.record_deliveries and events and not self.read_only:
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
            if not self.ended and agent in self.agents and self.agent_states.get(agent) in ("waiting", "working"):
                st = req.get("state")
                if st in ("working", "waiting"):
                    self.agent_states[agent] = st
                if st == "working":
                    raw_t = req.get("turn")
                    t_num = int(raw_t) if isinstance(raw_t, int) and not isinstance(raw_t, bool) and raw_t > 0 else (self.turns[agent] + 1)
                    self.active_turns[agent] = max(self.active_turns.get(agent, 0), t_num)
                    self._idle_parked.pop(agent, None)
                elif st == "waiting":
                    self.active_turns.pop(agent, None)
            return {
                "ok": True,
                "tick": self.tick,
                "ended": self.ended,
                "wait_s": round(self.budgets.paused_wait(agent), 3),
            }

    def turn_end(self, agent: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("runtime is read-only")
        req = body or {}
        with self.lock:
            team = self.agents[agent]["team"]
            turn_num = req.get("turn", self.turns[agent] + 1)
            if type(turn_num) is not int or turn_num <= 0:
                raise Refusal("bad_schema", "turn must be a positive integer")
            session = self.sessions[agent]
            key = f"#turn:{agent}:{session}:{turn_num}"
            record = {"agent": agent, "session": session, "turn": turn_num, "status": req.get("status", "ok")}
            if prev := self.log.find_key("core", "sys.turn.end", key):
                if prev[0].body != record:
                    raise KeyMismatch("different result for the same turn")
                return {"status": "ok", "tick": prev[0].tick, "turn": turn_num}
            if self.ended or self.agent_states[agent] not in ("waiting", "working"):
                return {"status": "ended" if self.ended else "removed"}
            if turn_num != self.turns[agent] + 1:
                raise Refusal("bad_turn", f"expected turn {self.turns[agent] + 1}", 409)
            if req.get("status") == "paused" or self.budgets.paused_wait(agent) > 0:
                return {"status": "paused", "wait_s": round(max(1.0, self.budgets.paused_wait(agent)), 3)}
            if req.get("status") == "budget_spent":
                reason = self.budgets.blocked(agent, team)
                if not reason and agent not in self.budgets.declined:
                    return {"status": "upstream_payment_required"}
                return {"status": "budget_spent", "reason": reason or "released"}
            if req.get("check_model") and agent not in self.budgets.answered:
                if reason := self.budgets.blocked(agent, team):
                    return {"status": "budget_spent", "reason": reason}
                return {"status": "no_model_answer", "wait_s": 0}
            self.append("core", "sys.turn.end", record, key=key, team=team, meta=dict(req.get("meta") or {}))
            return {"status": "ok", "tick": self.tick, "turn": turn_num}

    def op(self, req: dict[str, Any]) -> Event:
        if self.read_only:
            raise PermissionError("runtime is read-only")
        action = req.get("action")
        key = req.get("key")
        valid_ops = ("steer", "stop", "add", "remove", "restart", "budget")
        if action not in valid_ops or type(key) is not str or not ACT_KEY_RE.match(key):
            raise Refusal("bad_schema", "invalid op action or key")

        with self.lock:
            previous = self.log.find_key("op", f"op.{action}", key)
            if self.ended and not previous and action != "stop":
                raise Refusal("run_ended", "run is stopping or has ended", 409)
            if action == "steer":
                to = req.get("to")
                if to is not None and (not isinstance(to, str) or to not in self.teams | self.agents.keys() | {"all"}
                                       or (not previous and self.agent_states.get(to) == "removed")):
                    raise Refusal("bad_schema", f"unknown recipient {to!r}")
                if to in self.agents:
                    team = self.agents[to]["team"]
                elif to in self.teams:
                    team = to
                else:
                    team = None
                return self.append("op", "op.steer", {"text": str(req.get("text", ""))}, key=key, to=to, team=team)

            if action == "stop":
                reason = str(req.get("reason", "operator"))
                if self.ended and not previous:
                    raise Refusal("run_ended", "run is stopping or has ended", 409)
                ev = self.append("op", "op.stop", {"reason": reason}, key=key)
                if self._service_loop is None and not self.budgets.holds:
                    self.finalize()
                return ev

            if action == "add":
                from swarmory.config import expand_agents

                raw = req.get("agent")
                if type(raw) is not dict or not raw.get("name") or raw.get("count", 1) != 1:
                    raise Refusal("bad_schema", "add requires one named agent")
                teams = self.config.get("teams") or [{"name": t} for t in self.teams]
                add_spec: dict[str, Any] = {"agent": [raw], "team": teams}
                if self.config.get("mcp_servers"):
                    add_spec["mcp_servers"] = self.config["mcp_servers"]
                try:
                    [agent] = expand_agents(add_spec)
                    if not previous:
                        if agent["name"].lower() in {n.lower() for n in self.agents}:
                            raise ValueError("add requires a unique agent name")
                        if self.validate_roster:
                            self.validate_roster([a for n, a in self.agents.items() if self.sessions[n]] + [agent])
                except ValueError as exc:
                    raise Refusal("bad_schema", str(exc)) from None
                return self.append("op", "op.add", {"agent": agent}, key=key, team=agent["team"],
                                   meta={"result": {"session": 1}})

            if action in ("remove", "restart"):
                name = str(req.get("agent", ""))
                if name not in self.agents or (not previous and not self.sessions[name]):
                    raise Refusal("bad_schema", f"unknown or removed agent {name!r}")
                team = self.agents[name]["team"]
                if action == "remove":
                    return self.append("op", "op.remove", {"agent": name}, key=key, team=team)
                rbody = {"agent": name, "reset_to": req.get("reset_to"), "fresh_session": bool(req.get("fresh_session"))}
                return self.append("op", "op.restart", rbody, key=key, team=team,
                                   meta={"result": {"session": self.sessions[name] + 1}})

            from swarmory.config import validate_budget

            scope = str(req.get("scope", ""))
            limits = req.get("limits")
            if scope not in {"run", *(f"team/{t}" for t in self.teams), *(f"agent/{a}" for a in self.agents)}:
                raise Refusal("bad_schema", f"unknown budget scope {scope!r}")
            try:
                validate_budget(limits)
            except ValueError as exc:
                raise Refusal("bad_schema", str(exc)) from None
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
                "prices": self.config.get("prices") or {},
                "no_web": bool(self.config.get("no_web", False)),
                "limits": self.config.get("limits") or {},
            }

    def internal_hold(self, req: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            info, scope = self._verify_hold_token(str(req.get("token") or ""))
            agent, team = info["name"], info["team"]
            if self.ended or self.agent_states.get(agent) not in ("waiting", "working"):
                raise Refusal("run_ended", "agent is no longer active", 409)
            harness = info.get("harness")
            result = {
                "ok": True, "agent": agent, "team": team, "model": info.get("model"),
                "harness": harness,
                "harness_count": sum(1 for n, a in self.agents.items() if self.sessions[n] and a.get("harness") == harness),
                "session": self.sessions[agent], "turn": self.turns[agent] + 1,
                "no_web": bool(self.config.get("no_web")),
            }
            if req.get("check_only"):
                return result

            call_id = req.get("call_id")
            est = req.get("est_usd", 0.0)
            if type(call_id) is not str or not call_id or type(est) is bool or not isinstance(est, (int, float)) or not math.isfinite(est) or est < 0:
                raise Refusal("bad_schema", "hold requires call_id and finite non-negative est_usd")
            if scope is None and (model := info.get("model")) and (asked := req.get("model")):
                provider = model_provider(model)
                if ((not is_model_snapshot(asked, model) and (not provider or model_provider(asked) != provider))
                        or (provider and req.get("provider", provider) != provider)):
                    raise Refusal("model_mismatch", f"agent {agent} may only call the provider for {model}", 403)

            if (self.log.find_key("proxy", "budget.charge", f"#charge:{call_id}")
                    or self.log.find_key("proxy", "budget.pause", f"#pause:{call_id}")):
                raise Refusal("already_charged", "call_id already settled", 409)
            self.budgets.place_hold(call_id, agent, team, float(est), session=result["session"], turn=result["turn"],
                                    priced=req.get("priced", True))
            self.agent_states[agent] = "working"
            self.active_turns[agent] = result["turn"]
            self._idle_parked.pop(agent, None)
            return {**result, "call_id": call_id, "est_usd": float(est)}

    def _call_origin(self, req: dict[str, Any], call_id: str, kind: str, key: str) -> dict[str, int]:
        """A late settlement counts toward spend, but only its admitting turn can use it."""
        agent = req.get("agent")
        if previous := self.log.find_key("proxy", kind, key):
            source = previous[0].body
            if agent != source.get("agent"):
                raise KeyMismatch("different agent for the same call")
            return {k: source[k] for k in ("session", "turn") if k in source}
        other = ("budget.pause", f"#pause:{call_id}") if kind == "budget.charge" else ("budget.charge", f"#charge:{call_id}")
        if self.log.find_key("proxy", *other):
            raise Refusal("already_settled", "call_id already settled", 409)
        hold = self.budgets.holds.get(call_id)
        if self.finalized or (self.ended and not hold):
            raise Refusal("run_ended", "no pending call to settle", 409)
        if hold and hold.agent != agent:
            raise Refusal("hold_mismatch", "call belongs to another agent", 409)
        session = hold.session if hold else self.sessions[agent]
        turn = hold.turn if hold else self.turns[agent] + 1
        # The proxy also carries this identity across an expired reservation.
        if not hold and req.get("session") is not None and req.get("turn") is not None:
            session, turn = req["session"], req["turn"]
        return {"session": session, "turn": turn}

    def internal_charge(self, req: dict[str, Any]) -> dict[str, Any]:
        call_id = str(req.get("call_id") or "")
        agent = str(req.get("agent") or "")
        with self.lock:
            if not call_id or agent not in self.agents:
                raise Refusal("bad_schema", "charge requires call_id and valid agent")
            team = self.agents[agent]["team"]
            key = f"#charge:{call_id}"
            origin = self._call_origin(req, call_id, "budget.charge", key)
            usage = dict(req.get("usage") or {})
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
                usd = 0.0

            axes = dict(req.get("axes") or {})
            if tokens < 0 or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
                                 for v in (usd or 0.0, *axes.values())):
                raise Refusal("bad_schema", "charges must be finite and non-negative")
            body: dict[str, Any] = {
                **origin, "call_id": call_id, "agent": agent, "model": req.get("model", ""), "asked_model": req.get("asked_model", ""),
                "usd": usd, "unpriced": unpriced, "tokens": tokens, "usage": usage, "scopes": list(scopes_for(agent, team)),
                "aborted": bool(req.get("aborted", False)), "incomplete": bool(req.get("incomplete", False)),
                "ms": req.get("ms", 0), "axes": axes,
            }
            if "subscription" in req:
                body["subscription"] = bool(req["subscription"])
            ev = self.append("proxy", "budget.charge", body, key=key, team=team)
            if self.ended and self._service_loop is None and not self.budgets.holds:
                self.finalize()
            return {"ok": True, "seq": ev.seq, "call_id": call_id, "usd": usd, "unpriced": unpriced, "tokens": tokens}

    def internal_pause(self, req: dict[str, Any]) -> dict[str, Any]:
        agent = req.get("agent")
        until_wall = float(req["until_wall"]) if req.get("until_wall") is not None else time.time() + float(req.get("seconds", 30.0))
        with self.lock:
            call_id = req.get("release_call_id")
            if (agent is not None and agent not in self.agents) or (call_id and not agent) or not math.isfinite(until_wall):
                raise Refusal("bad_schema", "invalid pause")
            team = self.agents[agent]["team"] if agent in self.agents else None
            key = f"#pause:{call_id}" if call_id else req.get("key")
            origin = self._call_origin(req, call_id, "budget.pause", key) if call_id else {}
            if not call_id and self.ended:
                raise Refusal("run_ended", "cannot pause an ended run", 409)
            ev = self.append(
                "proxy",
                "budget.pause",
                {
                    **origin, "agent": agent,
                    "until_wall": until_wall,
                    "reason": str(req.get("reason") or "upstream_pause"),
                    "release_call_id": req.get("release_call_id"),
                },
                key=key,
                team=team,
            )
            if self.ended and self._service_loop is None and not self.budgets.holds:
                self.finalize()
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
            if type(amount) not in (float, int) or not math.isfinite(amount) or amount < 0:
                raise Refusal("bad_schema", "invalid charge amount")
            body = {
                "agent": agent,
                "usd": 0.0,
                "tokens": 0,
                "axes": {axis: float(amount)},
                "scopes": list(scopes_for(agent, team)),
            }
            if detail:
                body["detail"] = detail
            if not key or not self.log.find_key("core", "budget.charge", key):
                if self.ended:
                    raise Refusal("run_ended", "cannot admit a new charge", 409)
                self.budgets.check(agent, team, axis, amount)
            return self.append("core", "budget.charge", body, key=key, team=team)

    def needs_timer_ticks(self) -> bool:
        """Emit periodic `sys.tick` events only when explicitly configured, budgeted, or needed by an extension."""
        if self.config.get("tick"):
            return True
        if any("ticks" in lim for lim in self.budgets.limits.values()):
            return True
        from swarmory.extensions import BUILTIN_EXTENSIONS
        for ext in self.exts.list:
            flag_ticks = getattr(ext, "needs_ticks", None)
            if flag_ticks is True:
                return True
            if flag_ticks is False:
                continue
            if ext.name not in BUILTIN_EXTENSIONS and (
                type(ext).react is not BaseExtension.react or callable(getattr(ext, "on_commit", None))
            ):
                return True
        return False

    def step_tick(self) -> Event:
        if self.read_only:
            raise PermissionError("runtime is read-only")
        with self.lock:
            self.budgets.sweep_holds()
            now = round(time.time(), 3)
            return self.append("core", "sys.tick", {"n": self.tick + 1, "wall": now}, key=f"#tick:{self.tick + 1}")

    def end(self, reason: str = "completed") -> Event | None:
        """Close admission immediately. The serving lifecycle drains accepted work."""
        with self.lock:
            if self.ended:
                return None
            if self._service_loop is None and not self.budgets.holds:
                return self.finalize(reason)
            return self.append("core", "sys.stopping", {"reason": reason}, key="#stopping")

    def finalize(self, reason: str | None = None) -> Event | None:
        with self.lock:
            if self.finalized or self._fault:
                return None
            return self.append("core", "sys.end", {
                "reason": self.end_reason or reason or "shutdown",
                **self.budgets.accounting(),
                "unsettled_calls": len(self.budgets.holds),
                "service_errors": list(self.service_errors),
            }, key="#end")

    @property
    def failed(self) -> bool:
        return bool(self.service_errors) or self.end_reason in {
            "failed", "partial_failure", "coordinator_failed", "projection_failed", "startup_failed",
        }

    def close(self) -> None:
        try:
            if self.ended and not self.read_only:
                self.finalize()
        finally:
            self.log.close()

    def __enter__(self) -> "Runtime":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def mark_parked(self, agent: str, cursor: int, session: int | None = None) -> None:
        """Record that a worker is parked in /deliver waiting for wakes after `cursor`."""
        with self.lock:
            cur_gen = self.sessions.get(agent, 0)
            if cur_gen <= 0 or (session is not None and session != cur_gen):
                return
            if self.ended or self.agent_states.get(agent) != "waiting" or agent in self.active_turns:
                return
            prev = self._idle_parked.get(agent)
            prev_cur = prev[1] if (prev is not None and prev[0] == cur_gen) else 0
            self._idle_parked[agent] = (cur_gen, max(prev_cur, int(cursor)))

    def _has_pending_wake(self, agent: str, after: int) -> bool:
        topics = self.inbox_topics(agent)
        view = self.view(viewer_agent=agent)
        cur = max(0, int(after))
        while True:
            events, next_cur, has_more = self.log.query_topics(topics, after=cur, limit=200)
            if not events:
                return False
            targets = self.log.wake_targets([ev.seq for ev in events])
            if any(agent in targets.get(ev.seq, ()) and self.exts.wake_pending(ev, view) for ev in events):
                return True
            if not has_more or next_cur <= cur:
                return False
            cur = next_cur

    def idle_state(self) -> dict[str, Any]:
        """Return whether every active agent is cleanly parked with zero pending work or wakes."""
        with self.lock:
            if self.ended:
                return {"idle": False, "reasons": ["ended"]}
            if self.read_only:
                return {"idle": False, "reasons": ["read_only"]}
            reasons: list[str] = []
            if self._pending_commits > 0 or self._commit_tasks:
                reasons.append("pending_commits")
            if self.budgets.holds:
                reasons.append("inflight_calls")
            for ext in self.exts.list:
                fn = getattr(ext, "has_pending_work", None)
                if callable(fn) and fn():
                    reasons.append(f"ext_pending:{ext.name}")
            active = [
                name for name in self.agents
                if self.sessions.get(name, 0) > 0 and self.agent_states.get(name) in ("waiting", "working")
            ]
            has_failed = any(
                self.sessions.get(name, 0) > 0 and self.agent_states.get(name) == "failed"
                for name in self.agents
            )
            if not active:
                return {"idle": False, "reasons": ["no_active_agents"], "has_failed": has_failed}
            for name in active:
                if self.budgets.paused_wait(name) > 0.0:
                    reasons.append(f"paused:{name}")
                    continue
                if self.agent_states.get(name) != "waiting" or name in self.active_turns:
                    reasons.append(f"working:{name}")
                    continue
                if self.exts.wake_at(name, 0, self.view(viewer_agent=name)) is None:
                    # Extension explicitly holds this agent parked (e.g. retired branch team).
                    continue
                parked = self._idle_parked.get(name)
                if parked is None or parked[0] != self.sessions.get(name):
                    reasons.append(f"not_parked:{name}")
                    continue
                if self._has_pending_wake(name, parked[1]):
                    reasons.append(f"pending_wake:{name}")
            return {"idle": not reasons, "reasons": reasons, "has_failed": has_failed}

    def try_end_idle(self) -> bool:
        """Atomically end the run with reason='idle' (or 'partial_failure' if a worker failed) under the lock."""
        with self.lock:
            st = self.idle_state()
            if not st["idle"]:
                return False
            self.end("partial_failure" if st.get("has_failed") else "idle")
            return True

    def status(self) -> dict[str, Any]:
        with self.lock:
            idle_info = self.idle_state()
            return {
                "run_id": self.config.get("run_id") or self.folder.name,
                "tick": self.tick,
                "ended": self.ended,
                "end_reason": self.end_reason,
                "finalized": self.finalized,
                "failed": self.failed,
                "idle": idle_info["idle"],
                "idle_reasons": idle_info["reasons"],
                "service_errors": list(self.service_errors),
                "unsettled_calls": self.unsettled_calls if self.finalized else len(self.budgets.holds),
                "worker_exits": dict(self.worker_exits),
                "last_seq": self.log.last_seq(),
                **self.budgets.accounting(),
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

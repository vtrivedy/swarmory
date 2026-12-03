"""Minimal 2-protocol extension host, indexed team-isolation-enforced RunView, depth-1 emit, and topic routing."""
from dataclasses import dataclass, field
import hashlib, time
from typing import Any, Protocol, runtime_checkable
from .auth import RESERVED_NS, Refusal
from .event_log import Event

FieldSpec = tuple[Any, ...]
FORBIDDEN_EMIT = ("sys.boot", "sys.session", "sys.tick", "sys.end", "sys.deliver", "sys.refusal", "sys.heartbeat", "sys.turn.", "budget.", "op.", "a.")
INTERNAL_KINDS = frozenset({"sys.boot", "sys.session", "sys.tick", "sys.heartbeat", "sys.turn.end", "sys.deliver", "sys.end", "budget.charge", "budget.pause", "op.add", "op.remove", "op.restart", "op.budget", "op.stop"})

@dataclass(frozen=True, slots=True)
class Act:
    by: str
    action: str
    kind: str
    key: str
    to: str | None
    on: int | None
    team: str
    body: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)

@dataclass(frozen=True, slots=True)
class RouteDirective:
    topics: tuple[str, ...] | None = None
    team_seq: int | None = None
    wake_agents: tuple[str, ...] | None = None
    wake_topics: tuple[str, ...] | None = None
    suppress_wake: bool = False

@dataclass(frozen=True, slots=True)
class EmittedEvent:
    kind: str
    body: dict[str, Any]
    key: str | None = None
    to: str | None = None
    team: str | None = None
    on: int | None = None

@runtime_checkable
class Extension(Protocol):
    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    team_scoped: bool
    def on_event(self, ev: Event) -> None: ...
    def validate(self, act: Act, view: "RunView") -> Refusal | None: ...
    def route(self, ev: Event, view: "RunView") -> RouteDirective | None: ...
    def wake(self, agent: str, pending_count: int, view: "RunView") -> int | None: ...
    def emit(self, ev: Event, view: "RunView") -> list[EmittedEvent]: ...
    def snapshot(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]: ...

@runtime_checkable
class ServiceExtension(Protocol):
    async def on_start(self, rt: Any) -> None: ...
    async def on_stop(self, rt: Any, reason: str) -> None: ...
    def before_tick(self, rt: Any) -> bool: ...
    def routes(self, rt: Any) -> list[Any]: ...

class BaseExtension:
    name, needs, actions, team_scoped = "", (), {}, False
    def on_event(self, ev: Event) -> None: return None
    def validate(self, act: Act, view: "RunView") -> Refusal | None: return None
    def route(self, ev: Event, view: "RunView") -> RouteDirective | None: return None
    def wake(self, agent: str, pending_count: int, view: "RunView") -> int | None: return view.tick
    def emit(self, ev: Event, view: "RunView") -> list[EmittedEvent]: return []
    def snapshot(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]: return {}

class RunView:
    def __init__(self, rt: Any, *, viewer_agent: str | None = None, viewer_team: str | None = None, now: float | None = None):
        self._rt, self.viewer_agent, self.viewer_team = rt, viewer_agent, viewer_team
        self.tick, self.now, self.started_at, self.last_seq, self.is_isolated = rt.tick, (time.time() if now is None else float(now)), rt.started_at, rt.log.last_seq(), rt.isolated
        self.agents = tuple(sorted(a for a, i in rt.agents.items() if viewer_team is None or i["team"] == viewer_team))
        self.teams = ((viewer_team,) if viewer_team in rt.teams else ()) if viewer_team is not None else tuple(sorted(rt.teams))
    def _chk(self, agent: str) -> dict[str, Any]:
        info = self._rt.agents[agent]
        if self.viewer_team is not None and info["team"] != self.viewer_team: raise PermissionError(f"team isolation: cross-team read denied for agent {agent!r}")
        return info
    def _canon(self, scope: str) -> str:
        if scope in self._rt.agents: return f"agent/{self._chk(scope)['name']}"
        if scope in self._rt.teams:
            if self.viewer_team is not None and scope != self.viewer_team: raise PermissionError(f"team isolation: cross-team read denied for team {scope!r}")
            return f"team/{scope}"
        if self.viewer_team is not None and scope not in ({f"team/{self.viewer_team}"} | ({f"agent/{self.viewer_agent}"} if self.viewer_agent else set())): raise PermissionError(f"team isolation: cross-team read denied for scope {scope!r}")
        return scope
    team = lambda self, agent: self._chk(agent)["team"]
    agent_info = lambda self, agent: dict(self._chk(agent))
    agent_state = lambda self, agent: self._rt.agent_states.get(self._chk(agent)["name"], "waiting")
    is_parked = lambda self, agent: self._rt.exts.wake(self._chk(agent)["name"], 1, self) is None
    last_heartbeat = lambda self, agent: self._rt.heartbeats.get(self._chk(agent)["name"])
    turn = lambda self, agent: self._rt.turns.get(self._chk(agent)["name"], 0)
    ext = lambda self, name: self._rt.exts.by_name.get(name)
    has_ext = lambda self, name: name in self._rt.exts.by_name
    remaining = lambda self, scope, axis=None: self._rt.budgets.remaining(self._canon(scope), axis)
    spent = lambda self, scope, axis="usd": self._rt.budgets.spent_of(self._canon(scope), axis)
    limit = lambda self, scope, axis: self._rt.config.get("budget", {}).get("ticks") if (scope == "run" and axis == "ticks" and self.viewer_team is None) else self._rt.budgets.limits.get(self._canon(scope), {}).get(axis)
    draw = lambda self, *unit: int.from_bytes(hashlib.sha256(f"{self._rt.config.get('rng_seed', '0')}:{'/'.join(map(str, unit))}".encode()).digest()[:8], "big") / (1 << 64)
    def ext_state(self, name: str, team: str | None = None) -> Any:
        if (ext := self._rt.exts.by_name.get(name)) is None: return None
        if getattr(ext, "team_scoped", False):
            target = self.viewer_team if self.viewer_team is not None else team
            if self.viewer_team is not None and team is not None and team != self.viewer_team: raise PermissionError(f"team isolation: cross-team state read denied for {name}:{team}")
            for attr in ("state_for", "state_for_team"):
                if callable(fn := getattr(ext, attr, None)): return fn(target)
            return (getattr(ext, "by_team", None) or getattr(ext, "_state", {})).get(target)
        if self.viewer_team is not None and self.is_isolated: raise PermissionError(f"team isolation: non-team-scoped extension {name!r} unreadable under isolation")
        return ext

class ExtensionHost:
    def __init__(self, extensions: list[Any]):
        self.list, self.by_name, self.actions = list(extensions), {}, {}
        for ext in self.list:
            if not (name := getattr(ext, "name", "")) or name in self.by_name: raise ValueError(f"invalid or duplicate extension name: {name!r}")
            self.by_name[name] = ext
            for rv, fields in (getattr(ext, "actions", None) or {}).items():
                if (v := rv if "." in rv else f"{name}.{rv}").startswith(RESERVED_NS) or v in self.actions: raise ValueError(f"reserved or duplicate action: {v!r}")
                self.actions[v] = dict(fields)
        for ext in self.list:
            if miss := [d for d in (getattr(ext, "needs", ()) or ()) if d not in self.by_name]: raise ValueError(f"extension {ext.name!r} requires missing {miss[0]!r}")
    def on_event(self, ev: Event) -> None:
        for ext in self.list:
            if fn := getattr(ext, "on_event", None): fn(ev)
    def validate(self, act: Act, view: RunView) -> Refusal | None:
        refs = [r if isinstance(r, Refusal) else Refusal(r[0], r[1]) for ext in self.list if (fn := getattr(ext, "validate", None)) and (r := fn(act, view)) is not None]
        return min(refs, key=lambda r: (r.kind, r.text, r.status)) if refs else None
    def route(self, ev: Event, view: RunView, agents: dict[str, dict], teams: set[str]) -> tuple[list[str], int, set[str], set[str]]:
        if ev.kind in INTERNAL_KINDS: return [], ev.seq, set(), set()
        all_t = [f"team:{t}" for t in sorted(teams)] if (view.is_isolated and ev.kind == "op.steer") else ["all"]
        topics = ([f"agent:{ev.to}"] if ev.to else []) if ev.kind == "sys.refusal" else (all_t if ev.to in (None, "all") else ([f"team:{ev.to}"] if ev.to in teams else ([f"agent:{ev.to}", *([f"agent:{ev.by}"] if ev.by in agents and ev.by != ev.to else [])] if ev.to in agents else ([f"team:{ev.team}"] if ev.team else all_t))))
        tseq, wt, wa, sup = ev.seq, None, set(), False
        for ext in self.list:
            if (fn := getattr(ext, "route", None)) and (d := fn(ev, view)) is not None:
                if d.topics is not None: topics = list(d.topics)
                if d.team_seq is not None: tseq = int(d.team_seq)
                if d.wake_topics is not None: wt = set(d.wake_topics)
                if d.wake_agents is not None: wa.update(d.wake_agents)
                sup = sup or d.suppress_wake
        if not topics: return [], tseq, set(), set()
        if "all" not in topics:
            at, aa = {t[5:] for t in topics if t.startswith("team:")}, {t[6:] for t in topics if t.startswith("agent:")}
            wa = {a for a in wa if a in aa or (a in agents and agents[a]["team"] in at)}
        return list(dict.fromkeys(topics)), tseq, (set() if sup else (wt if wt is not None else (set() if wa else set(topics)))), wa
    def emit(self, ev: Event, view: RunView, max_emit: int) -> list[tuple[str, EmittedEvent]]:
        out = [(ext.name, it) for ext in self.list if (fn := getattr(ext, "emit", None)) for it in (fn(ev, view) or ())]
        if len(out) > max_emit or any(not isinstance(it, EmittedEvent) or it.kind.startswith(FORBIDDEN_EMIT) for _, it in out): raise ValueError("invalid or excessive emitted events")
        return out
    def wake(self, agent: str, pending_count: int, view: RunView) -> int | None:
        wt: int | None = view.tick
        for ext in self.list:
            if fn := getattr(ext, "wake", None): wt = None if (wt is None or (w := fn(agent, pending_count, view)) is None) else max(wt, int(w))
        return wt

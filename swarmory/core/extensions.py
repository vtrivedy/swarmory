"""Extension protocol, team-isolation-enforced RunView, depth-1 reactions, and topic routing."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import time
from typing import Any, Protocol, runtime_checkable

from .auth import RESERVED_NS, Refusal
from .event_log import Event

FieldSpec = tuple[Any, ...]

FORBIDDEN_EMIT = (
    "sys.boot",
    "sys.session",
    "sys.tick",
    "sys.end",
    "sys.deliver",
    "sys.refusal",
    "sys.heartbeat",
    "sys.turn.",
    "budget.",
    "op.",
    "a.",
)

INTERNAL_KINDS = frozenset({
    "sys.boot",
    "sys.session",
    "sys.tick",
    "sys.heartbeat",
    "sys.turn.end",
    "sys.deliver",
    "sys.end",
    "budget.charge",
    "budget.pause",
    "op.add",
    "op.remove",
    "op.restart",
    "op.budget",
    "op.stop",
})


@dataclass(frozen=True, slots=True)
class Act:
    """Validated agent action passed to `Extension.check_action` before commit."""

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
    """Routing override returned by `Extension.route_event`."""

    topics: tuple[str, ...] | None = None
    team_seq: int | None = None
    topic_seqs: dict[str, int] | None = None
    wake_agents: tuple[str, ...] | None = None
    wake_topics: tuple[str, ...] | None = None
    suppress_wake: bool = False


@dataclass(frozen=True, slots=True)
class EmittedEvent:
    """Follow-up event returned by `Extension.react`."""

    kind: str
    body: dict[str, Any]
    key: str | None = None
    to: str | None = None
    team: str | None = None
    on: int | None = None


@runtime_checkable
class Extension(Protocol):
    """Pure, deterministic event-log extension hooks (no I/O, replay-safe)."""

    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    team_scoped: bool

    def apply_event(self, ev: Event) -> None:
        """Fold a committed event into in-memory state (runs live and during replay)."""
        ...

    def check_action(self, act: Act, view: "RunView") -> Refusal | None:
        """Allow or reject an agent action before it commits to the event log."""
        ...

    def route_event(self, ev: Event, view: "RunView") -> RouteDirective | None:
        """Control which topics receive an event and which agents wake up."""
        ...

    def wake_at(self, agent: str, pending_count: int, view: "RunView") -> int | None:
        """Return the earliest tick when `agent` may wake, or `None` to keep parked."""
        ...

    def react(self, ev: Event, view: "RunView") -> list[EmittedEvent]:
        """Return follow-up events to append in reaction to a committed event."""
        ...

    def read_state(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]:
        """Return read-only state for `swarmory read <ext>` and the viewer."""
        ...


@runtime_checkable
class ServiceExtension(Protocol):
    """Optional lifecycle and HTTP hooks for extensions that perform I/O."""

    async def on_start(self, rt: Any) -> None: ...
    async def on_stop(self, rt: Any, reason: str) -> None: ...
    def before_tick(self, rt: Any) -> bool: ...
    def http_routes(self, rt: Any) -> list[Any]: ...


class BaseExtension:
    """Default no-op implementation of `Extension` for custom extensions to subclass."""

    name: str = ""
    needs: tuple[str, ...] = ()
    actions: dict[str, dict[str, FieldSpec]] = {}
    team_scoped: bool = False
    enables_isolation: bool = False

    def apply_event(self, ev: Event) -> None:
        return None

    def check_action(self, act: Act, view: "RunView") -> Refusal | None:
        return None

    def route_event(self, ev: Event, view: "RunView") -> RouteDirective | None:
        return None

    def wake_at(self, agent: str, pending_count: int, view: "RunView") -> int | None:
        return view.tick

    def react(self, ev: Event, view: "RunView") -> list[EmittedEvent]:
        return []

    def read_state(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]:
        return {}

    def guide_section(self, agent: dict[str, Any], view: "RunView | None") -> str | None:
        """Optional Markdown section appended to an agent's guide."""
        return None

    def inbox_context(self, agent: str, view: "RunView") -> str | None:
        """Optional Markdown context injected into an agent's turn inbox."""
        return None

    def room_summary(self, view: "RunView") -> dict[str, Any] | None:
        """Optional compact ground-truth summary exposed to observer extensions."""
        return None


class RunView:
    """Read-only, team-isolation-enforced window into Runtime state."""

    def __init__(
        self,
        rt: Any,
        *,
        viewer_agent: str | None = None,
        viewer_team: str | None = None,
        now: float | None = None,
    ):
        self._rt = rt
        self.viewer_agent = viewer_agent
        self.viewer_team = viewer_team
        self.tick: int = rt.tick
        self.now: float = time.time() if now is None else float(now)
        self.started_at: float = rt.started_at
        self.last_seq: int = rt.log.last_seq()
        self.ended: bool = bool(rt.ended)
        self.folder: Path = Path(rt.folder)
        self.is_isolated: bool = rt.isolated
        self.ext_names: tuple[str, ...] = tuple(rt.exts.by_name.keys())
        self.agents: tuple[str, ...] = tuple(
            sorted(a for a, info in rt.agents.items() if viewer_team is None or info["team"] == viewer_team)
        )
        if viewer_team is not None:
            self.teams: tuple[str, ...] = (viewer_team,) if viewer_team in rt.teams else ()
        else:
            self.teams = tuple(sorted(rt.teams))

    def _check_agent(self, agent: str) -> dict[str, Any]:
        info = self._rt.agents[agent]
        if self.viewer_team is not None and info["team"] != self.viewer_team:
            raise PermissionError(f"team isolation: cross-team read denied for agent {agent!r}")
        return info

    def _canon_scope(self, scope: str) -> str:
        if scope in self._rt.agents:
            return f"agent/{self._check_agent(scope)['name']}"
        if scope in self._rt.teams:
            if self.viewer_team is not None and scope != self.viewer_team:
                raise PermissionError(f"team isolation: cross-team read denied for team {scope!r}")
            return f"team/{scope}"
        if self.viewer_team is not None:
            allowed = {f"team/{self.viewer_team}"}
            if self.viewer_agent:
                allowed.add(f"agent/{self.viewer_agent}")
            if scope not in allowed:
                raise PermissionError(f"team isolation: cross-team read denied for scope {scope!r}")
        return scope

    def team(self, agent: str) -> str:
        return self._check_agent(agent)["team"]

    def agent_info(self, agent: str) -> dict[str, Any]:
        return dict(self._check_agent(agent))

    def agent_state(self, agent: str) -> str:
        return self._rt.agent_states.get(self._check_agent(agent)["name"], "waiting")

    def agent_role(self, agent: str) -> str:
        return str(self._check_agent(agent).get("role") or "")

    def display_turn(self, agent: str) -> int:
        name = self._check_agent(agent)["name"]
        fn = getattr(self._rt, "display_turn", None)
        return int(fn(name)) if callable(fn) else int(self._rt.turns.get(name, 0))

    def locked(self) -> Any:
        """Return the runtime re-entrant lock for taking consistent read snapshots."""
        return self._rt.lock

    def iter_events(self, *, after: int = 0, limit: int = 5000) -> list[Event]:
        if self.viewer_team is None and self.viewer_agent is None:
            return list(self._rt.log.iter_events(after=after, limit=limit))
        if limit <= 0:
            return []
        all_agents = self._rt.agents
        if self.viewer_agent is not None:
            team = self.viewer_team if self.viewer_team is not None else all_agents[self.viewer_agent]["team"]
            topics: tuple[str, ...] = (
                (f"team:{team}", f"agent:{self.viewer_agent}")
                if self.is_isolated
                else ("all", f"team:{team}", f"agent:{self.viewer_agent}")
            )
            allowed_to: set[str | None] = {None, "all", team, self.viewer_agent}
        else:
            assert self.viewer_team is not None
            base = (f"team:{self.viewer_team}", *(f"agent:{a}" for a in self.agents))
            topics = base if self.is_isolated else ("all", *base)
            allowed_to = set()

        raw = self._rt.log.iter_topic_events(topics, after=after, limit=None)
        out: list[Event] = []
        for ev in raw:
            if ev.kind in INTERNAL_KINDS:
                continue
            if ev.kind == "verify.score" and ev.body.get("private"):
                continue
            if self.viewer_team is not None:
                if ev.team is not None and ev.team != self.viewer_team:
                    continue
                if ev.by in all_agents and all_agents[ev.by]["team"] != self.viewer_team:
                    continue
            if self.viewer_agent is not None:
                if ev.to not in allowed_to and ev.by != self.viewer_agent:
                    continue
            out.append(ev)
            if len(out) >= limit:
                break
        return out

    def is_parked(self, agent: str) -> bool:
        return self._rt.exts.wake_at(self._check_agent(agent)["name"], 1, self) is None

    def last_heartbeat(self, agent: str) -> float | None:
        return self._rt.heartbeats.get(self._check_agent(agent)["name"])

    def turn(self, agent: str) -> int:
        return self._rt.turns.get(self._check_agent(agent)["name"], 0)

    def ext(self, name: str) -> Any:
        return self._rt.exts.by_name.get(name)

    def has_ext(self, name: str) -> bool:
        return name in self._rt.exts.by_name

    def remaining(self, scope: str, axis: str | None = None) -> Any:
        return self._rt.budgets.remaining(self._canon_scope(scope), axis)

    def spent(self, scope: str, axis: str = "usd") -> float:
        return self._rt.budgets.spent_of(self._canon_scope(scope), axis)

    def limit(self, scope: str, axis: str) -> Any:
        if scope == "run" and axis == "ticks" and self.viewer_team is None:
            return self._rt.config.get("budget", {}).get("ticks")
        return self._rt.budgets.limits.get(self._canon_scope(scope), {}).get(axis)

    def draw(self, *unit: Any) -> float:
        """Deterministic uniform float in [0, 1) keyed by `(rng_seed, *unit)`."""
        seed = self._rt.config.get("rng_seed", "0")
        digest = hashlib.sha256(f"{seed}:{'/'.join(map(str, unit))}".encode()).digest()
        return int.from_bytes(digest[:8], "big") / (1 << 64)

    def ext_state(self, name: str, team: str | None = None) -> Any:
        ext = self._rt.exts.by_name.get(name)
        if ext is None:
            return None
        if getattr(ext, "team_scoped", False):
            target = self.viewer_team if self.viewer_team is not None else team
            if self.viewer_team is not None and team is not None and team != self.viewer_team:
                raise PermissionError(f"team isolation: cross-team state read denied for {name}:{team}")
            for attr in ("state_for", "state_for_team"):
                fn = getattr(ext, attr, None)
                if callable(fn):
                    return fn(target)
            state_map = getattr(ext, "by_team", None) or getattr(ext, "_state", {})
            return state_map.get(target)
        if self.viewer_team is not None and self.is_isolated:
            raise PermissionError(f"team isolation: non-team-scoped extension {name!r} unreadable under isolation")
        return ext


class ExtensionHost:
    """Registers extensions, validates dependencies/actions, and dispatches core hooks."""

    def __init__(self, extensions: list[Any]):
        self.list: list[Any] = list(extensions)
        self.by_name: dict[str, Any] = {}
        self.actions: dict[str, dict[str, FieldSpec]] = {}

        for ext in self.list:
            name = getattr(ext, "name", "")
            if not name or name in self.by_name:
                raise ValueError(f"invalid or duplicate extension name: {name!r}")
            self.by_name[name] = ext
            for raw_verb, fields in (getattr(ext, "actions", None) or {}).items():
                verb = raw_verb if "." in raw_verb else f"{name}.{raw_verb}"
                if verb.startswith(RESERVED_NS) or verb in self.actions:
                    raise ValueError(f"reserved or duplicate action: {verb!r}")
                self.actions[verb] = dict(fields)

        for ext in self.list:
            for dep in getattr(ext, "needs", ()) or ():
                if dep not in self.by_name:
                    raise ValueError(f"extension {ext.name!r} requires missing {dep!r}")

    def apply_event(self, ev: Event) -> None:
        for ext in self.list:
            fn = getattr(ext, "apply_event", None)
            if fn is not None:
                fn(ev)

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        refusals: list[Refusal] = []
        for ext in self.list:
            fn = getattr(ext, "check_action", None)
            if fn is None:
                continue
            ref = fn(act, view)
            if ref is not None:
                refusals.append(ref if isinstance(ref, Refusal) else Refusal(ref[0], ref[1]))
        if not refusals:
            return None
        return min(refusals, key=lambda r: (r.kind, r.text, r.status))

    def route_event(
        self,
        ev: Event,
        view: RunView,
        agents: dict[str, dict[str, Any]],
        teams: set[str],
    ) -> tuple[list[str], int, dict[str, int], set[str], set[str]]:
        if ev.kind in INTERNAL_KINDS:
            return [], ev.seq, {}, set(), set()

        all_topics = [f"team:{t}" for t in sorted(teams)] if (view.is_isolated and ev.kind == "op.steer") else ["all"]
        if ev.kind == "sys.refusal":
            topics = [f"agent:{ev.to}"] if ev.to else []
        elif ev.to in (None, "all"):
            topics = list(all_topics)
        elif ev.to in teams:
            topics = [f"team:{ev.to}"]
        elif ev.to in agents:
            topics = [f"agent:{ev.to}"]
            if ev.by in agents and ev.by != ev.to:
                topics.append(f"agent:{ev.by}")
        elif ev.team:
            topics = [f"team:{ev.team}"]
        else:
            topics = list(all_topics)

        team_seq = ev.seq
        topic_seqs: dict[str, int] = {}
        wake_topics: set[str] | None = None
        wake_agents: set[str] = set()
        suppress_wake = False
        topics_suppressed = False

        for ext in self.list:
            fn = getattr(ext, "route_event", None)
            if fn is None:
                continue
            directive = fn(ev, view)
            if directive is None:
                continue
            if directive.topics is not None:
                if len(directive.topics) == 0:
                    topics = []
                    topics_suppressed = True
                elif not topics_suppressed:
                    topics = list(directive.topics)
            if directive.team_seq is not None:
                team_seq = int(directive.team_seq)
            if directive.topic_seqs is not None:
                topic_seqs.update({k: int(v) for k, v in directive.topic_seqs.items()})
            if directive.wake_topics is not None:
                wake_topics = set(directive.wake_topics)
            if directive.wake_agents is not None:
                wake_agents.update(directive.wake_agents)
            suppress_wake = suppress_wake or directive.suppress_wake

        if not topics:
            return [], team_seq, {}, set(), set()

        if "all" not in topics:
            allowed_teams = {t[5:] for t in topics if t.startswith("team:")}
            allowed_agents = {t[6:] for t in topics if t.startswith("agent:")}
            wake_agents = {
                a for a in wake_agents
                if a in allowed_agents or (a in agents and agents[a]["team"] in allowed_teams)
            }

        dedup_topics = list(dict.fromkeys(topics))
        if suppress_wake:
            final_wake_topics: set[str] = set()
        elif wake_topics is not None:
            final_wake_topics = wake_topics
        elif wake_agents:
            final_wake_topics = set()
        else:
            final_wake_topics = set(dedup_topics)
        return dedup_topics, team_seq, topic_seqs, final_wake_topics, wake_agents

    def react(self, ev: Event, view: RunView, max_emit: int) -> list[tuple[str, EmittedEvent]]:
        emitted: list[tuple[str, EmittedEvent]] = []
        for ext in self.list:
            fn = getattr(ext, "react", None)
            if fn is None:
                continue
            for item in fn(ev, view) or ():
                emitted.append((ext.name, item))
        if len(emitted) > max_emit or any(
            not isinstance(item, EmittedEvent) or item.kind.startswith(FORBIDDEN_EMIT)
            for _, item in emitted
        ):
            raise ValueError("invalid or excessive emitted events")
        return emitted

    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None:
        target_tick: int | None = view.tick
        for ext in self.list:
            fn = getattr(ext, "wake_at", None)
            if fn is None:
                continue
            w = fn(agent, pending_count, view)
            if target_tick is None or w is None:
                target_tick = None
            else:
                target_tick = max(target_tick, int(w))
        return target_tick

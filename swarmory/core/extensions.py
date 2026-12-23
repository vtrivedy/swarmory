"""Extension protocol, team-scoped RunView, topological dependency ordering, depth-1 reactions, and topic routing."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import time
from typing import Any, Protocol, runtime_checkable

from .auth import RESERVED_NS, Refusal
from .event_log import Event

FieldSpec = tuple[Any, ...]

FORBIDDEN_EMIT = RESERVED_NS + ("a.",)

INTERNAL_KINDS = frozenset({
    "sys.boot",
    "sys.session",
    "sys.worker_exit",
    "sys.stopping",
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


def teams_of(agent: dict[str, Any]) -> tuple[str, ...]:
    """An agent's teams, home first."""
    home = agent.get("team") or "default"
    return (home, *(t for t in sorted(agent.get("teams") or ()) if t != home))


def verb_allowed(rules: list[str] | None, action: str) -> bool:
    """None allows every verb and an empty list none. `!verb` forbids one, and a list of only those allows the rest."""
    if rules is None:
        return True
    return f"!{action}" not in rules and (action in rules or bool(rules) and all(r.startswith("!") for r in rules))


class ActionCatalog:
    """Resolve short names once and keep each schema with its owner."""

    def __init__(self, extensions: list[Any]):
        self.schemas: dict[str, dict[str, FieldSpec]] = {}
        self.owners: dict[str, Any] = {}
        for ext in extensions:
            for name, fields in (getattr(ext, "actions", None) or {}).items():
                verb = name if "." in name else f"{ext.name}.{name}"
                if not verb.startswith(f"{ext.name}.") or verb.startswith(RESERVED_NS) or verb in self.schemas:
                    raise ValueError(f"invalid, reserved or duplicate action: {verb!r}")
                self.schemas[verb] = dict(fields)
                self.owners[verb] = ext

    def check_bans(self, agent: dict[str, Any]) -> None:
        """A misspelled `!verb` would quietly allow what it means to forbid."""
        spaces = {verb.partition(".")[0] for verb in self.owners}
        for rule in agent.get("actions") or ():
            space, dot, _ = rule[1:].partition(".")
            if rule.startswith("!") and rule[1:] not in self.owners and (not dot or space in spaces):
                raise ValueError(f"agent {agent.get('name')!r}: {rule!r} forbids no known action")

    def permits(self, agent: dict[str, Any], action: str) -> bool:
        if action not in self.owners or not verb_allowed(agent.get("actions"), action):
            return False
        check = getattr(self.owners[action], "allows_action", None)
        return check is None or check(agent, action)

    def for_agent(self, agent: dict[str, Any]) -> dict[str, Any]:
        return {name: spec for name, spec in self.schemas.items() if self.permits(agent, name)}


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
    result: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RouteDirective:
    """Routing override returned by `Extension.route_event`."""

    topics: tuple[str, ...] | None = None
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
        """Fold a committed event into in-memory state (runs live and during replay; must be pure)."""
        ...

    def check_action(self, act: Act, view: "RunView") -> Refusal | None:
        """Validate against the prior state. Record resolved values in act.result."""
        ...

    def route_event(self, ev: Event, view: "RunView") -> RouteDirective | None:
        """Choose recipients using the candidate event and the prior state."""
        ...

    def wake_at(self, agent: str, pending_count: int, view: "RunView") -> int | None:
        """Return the earliest tick when `agent` may wake, or `None` to keep parked."""
        ...

    def react(self, ev: Event, view: "RunView") -> list[EmittedEvent]:
        """Derive atomic follow-ups from the candidate event and the prior state."""
        ...

    def read_state(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]:
        """Return read-only state for `swarmory read <ext>` and the viewer."""
        ...

    def guide_md(self, agent: dict[str, Any], view: "RunView") -> str:
        """Return optional Markdown instructions appended to the agent guide."""
        ...

    def format_overview(self, state: dict[str, Any], view: "RunView") -> str | None:
        """Return an optional one-line overview summary for worker prompts."""
        ...


@runtime_checkable
class ServiceExtension(Protocol):
    """Optional lifecycle, post-commit async hook, and HTTP routes for extensions that perform I/O."""

    async def on_start(self, rt: Any) -> None: ...
    async def on_stop(self, rt: Any, reason: str) -> None: ...
    async def on_commit(self, events: list[Event], srt: Any) -> None: ...
    def http_routes(self, rt: Any) -> list[Any]: ...


class BaseExtension:
    """Default no-op implementation of `Extension` for custom extensions to subclass."""

    name: str = ""
    needs: tuple[str, ...] = ()
    actions: dict[str, dict[str, FieldSpec]] = {}
    team_scoped: bool = False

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

    def guide_md(self, agent: dict[str, Any], view: "RunView") -> str:
        return ""

    def format_overview(self, state: dict[str, Any], view: "RunView") -> str | None:
        return None


class RunView:
    """Read-only, team-scoped window into Runtime state."""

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
        self.agents: tuple[str, ...] = tuple(sorted(rt.agents if viewer_team is None else rt.members.get(viewer_team, ())))
        if viewer_team is not None:
            self.teams: tuple[str, ...] = (viewer_team,) if viewer_team in rt.teams else ()
        else:
            self.teams = tuple(sorted(rt.teams))

    def _check_agent(self, agent: str) -> dict[str, Any]:
        info = self._rt.agents[agent]
        if self.viewer_team is not None and self.viewer_team not in teams_of(info):
            raise PermissionError(f"team scope: cross-team read denied for agent {agent!r}")
        return info

    def members(self, team: str) -> tuple[str, ...]:
        if self.viewer_team not in (None, team):
            raise PermissionError(f"team scope: cross-team read denied for team {team!r}")
        return tuple(sorted(self._rt.members.get(team, ())))

    def scopes(self) -> list["RunView"]:
        """This view, then one per other team the viewer belongs to."""
        if self.viewer_agent is None:
            return [self]
        others = [t for t in teams_of(self._rt.agents[self.viewer_agent]) if t != self.viewer_team]
        return [self, *(self._rt.view(viewer_agent=self.viewer_agent, viewer_team=t, now=self.now) for t in others)]

    def _canon_scope(self, scope: str) -> str:
        if scope in self._rt.agents:
            return f"agent/{self._check_agent(scope)['name']}"
        if scope in self._rt.teams:
            if self.viewer_team is not None and scope != self.viewer_team:
                raise PermissionError(f"team scope: cross-team read denied for team {scope!r}")
            return f"team/{scope}"
        if self.viewer_team is not None:
            allowed = {f"team/{self.viewer_team}"}
            if self.viewer_agent:
                allowed.add(f"agent/{self.viewer_agent}")
            if len(self._rt.teams) <= 1:
                allowed.add("run")
            if scope not in allowed:
                raise PermissionError(f"team scope: cross-team read denied for scope {scope!r}")
        return scope

    def team(self, agent: str) -> str:
        """The team this view sees the agent in, or its home team from an unscoped view."""
        home = self._check_agent(agent)["team"]
        return home if self.viewer_team is None else self.viewer_team

    def agent_info(self, agent: str) -> dict[str, Any]:
        return dict(self._check_agent(agent))

    def can_act(self, agent: str, action: str) -> bool:
        """Static capability for routing. State-dependent policy is checked on submission."""
        return self._rt.exts.catalog.permits(self._check_agent(agent), action)

    def action_schemas(self, agent: str) -> dict[str, Any]:
        return self._rt.exts.catalog.for_agent(self._check_agent(agent))

    def agent_state(self, agent: str) -> str:
        return self._rt.agent_states.get(self._check_agent(agent)["name"], "waiting")

    def is_parked(self, agent: str) -> bool:
        return self._rt.exts.wake_at(self._check_agent(agent)["name"], 1, self) is None

    def last_heartbeat(self, agent: str) -> float | None:
        return self._rt.heartbeats.get(self._check_agent(agent)["name"])

    def turn(self, agent: str) -> int:
        return self._rt.turns.get(self._check_agent(agent)["name"], 0)

    def ext(self, name: str) -> Any:
        return self._rt.ext(name)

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
                raise PermissionError(f"team scope: cross-team state read denied for {name}:{team}")
            fn = getattr(ext, "state_for", None)
            return fn(target) if callable(fn) else None
        if self.viewer_team is not None and len(self._rt.teams) > 1:
            raise PermissionError(f"team scope: non-team-scoped extension {name!r} unreadable across teams")
        return ext


def _topo_sort(extensions: list[Any], by_name: dict[str, Any]) -> list[Any]:
    """Stable topological sort of extensions by `needs`, raising ValueError on missing deps or cycles."""
    for ext in extensions:
        for dep in getattr(ext, "needs", ()) or ():
            if dep not in by_name:
                raise ValueError(f"extension {ext.name!r} requires missing {dep!r}")

    ordered: list[Any] = []
    state: dict[str, int] = {}  # 1 = visiting, 2 = visited
    path: list[str] = []

    def visit(name: str) -> None:
        st = state.get(name, 0)
        if st == 2:
            return
        if st == 1:
            cycle_start = path.index(name)
            cycle = " -> ".join([*path[cycle_start:], name])
            raise ValueError(f"cyclic extension dependency: {cycle}")
        state[name] = 1
        path.append(name)
        ext = by_name[name]
        for dep in getattr(ext, "needs", ()) or ():
            visit(dep)
        path.pop()
        state[name] = 2
        ordered.append(ext)

    for ext in extensions:
        visit(ext.name)
    return ordered


class ExtensionHost:
    """Registers extensions, topologically sorts dependencies, validates actions, and dispatches hooks."""

    def __init__(self, extensions: list[Any]):
        raw_list = list(extensions)
        self.by_name: dict[str, Any] = {}

        for ext in raw_list:
            name = getattr(ext, "name", "")
            if not name or "." in name or name == "core" or f"{name}." in RESERVED_NS or name in self.by_name:
                raise ValueError(f"invalid or duplicate extension name: {name!r}")
            self.by_name[name] = ext

        self.list: list[Any] = _topo_sort(raw_list, self.by_name)
        self.catalog = ActionCatalog(self.list)
        self.actions = self.catalog.schemas
        self._wake_checks = [ext.wake_pending for ext in self.list if hasattr(ext, "wake_pending")]

    def wake_pending(self, ev: Event, view: RunView) -> bool:
        """A routed wake can become obsolete before receipt. Its audience never expands."""
        return all(check(ev, view) for check in self._wake_checks)

    def apply_event(self, ev: Event) -> None:
        for ext in self.list:
            fn = getattr(ext, "apply_event", None)
            if fn is not None:
                fn(ev)

    def check_action(self, act: Act, view: RunView, *, requested: str | None = None) -> Refusal | None:
        # An effect can recheck the original permission against a different action’s policies.
        verb = requested or act.action
        if not view.can_act(act.by, verb):
            return Refusal("unauthorized_action", f"agent {act.by!r} may not call {verb}", 403)
        owner = self.catalog.owners[act.action]
        if check := getattr(owner, "check_action", None):
            if refusal := check(act, view):
                return refusal
        for ext in self.list:
            if ext is not owner and (check := getattr(ext, "check_action", None)):
                if refusal := check(act, view):
                    return refusal
        return None

    def route_event(
        self,
        ev: Event,
        view: RunView,
        agents: dict[str, dict[str, Any]],
        teams: set[str],
    ) -> tuple[list[str], set[str], set[str]]:
        if ev.kind in INTERNAL_KINDS:
            return [], set(), set()

        if ev.kind == "sys.refusal":
            topics = [f"agent:{ev.to}"] if ev.to else []
        elif ev.to in agents:
            topics = [f"agent:{ev.to}"]
            if ev.by in agents and ev.by != ev.to:
                topics.append(f"agent:{ev.by}")
        elif ev.to in teams:
            topics = [f"team:{ev.to}"]
        elif ev.team:
            topics = [f"team:{ev.team}"]
        else:
            topics = ["all"]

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
            if directive.wake_topics is not None:
                wake_topics = set(directive.wake_topics)
            if directive.wake_agents is not None:
                wake_agents.update(directive.wake_agents)
            suppress_wake = suppress_wake or directive.suppress_wake

        if not topics:
            return [], set(), set()

        if "all" not in topics:
            allowed_teams = {t[5:] for t in topics if t.startswith("team:")}
            allowed_agents = {t[6:] for t in topics if t.startswith("agent:")}
            wake_agents = {
                a for a in wake_agents
                if a in allowed_agents or (a in agents and not allowed_teams.isdisjoint(teams_of(agents[a])))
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
        return dedup_topics, final_wake_topics, wake_agents

    def react(self, ev: Event, view: RunView, max_emit: int) -> list[tuple[str, EmittedEvent]]:
        emitted: list[tuple[str, EmittedEvent]] = []
        # A clock tick and a removal service every board. Charge team notices
        # to that team's allowance, and global reactions to every allowance.
        teams = set(view.teams) if ev.kind in ("sys.tick", "op.remove") else set()
        per_team: dict[str, int] = {}
        shared = largest = 0
        for ext in self.list:
            fn = getattr(ext, "react", None)
            if fn is None:
                continue
            for item in fn(ev, view) or ():
                if (not isinstance(item, EmittedEvent) or item.kind.startswith(FORBIDDEN_EMIT)
                        or not item.kind.startswith(f"{ext.name}.")):
                    raise ValueError("invalid emitted event")
                if item.team in teams and item.team == item.to:
                    per_team[item.team] = per_team.get(item.team, 0) + 1
                    largest = max(largest, per_team[item.team])
                else:
                    shared += 1
                if shared + largest > max_emit:
                    raise ValueError("excessive emitted events")
                emitted.append((ext.name, item))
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

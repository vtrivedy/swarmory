"""Minimal 2-protocol extension host, indexed SUTVA-enforced RunView, depth-1 emit, and topic routing."""
from dataclasses import dataclass, field
import hashlib, time
from typing import Any, Protocol, runtime_checkable
from .auth import RESERVED_NS, Refusal
from .event_log import Event

FieldSpec = tuple[Any, ...]
FORBIDDEN_EMIT = ("sys.boot", "sys.session", "sys.tick", "sys.end", "sys.fault", "sys.deliver", "sys.refusal", "sys.heartbeat", "sys.turn.", "meter.", "op.", "a.")
INTERNAL_KINDS = frozenset({"sys.boot", "sys.session", "sys.tick", "sys.heartbeat", "sys.turn.end", "sys.deliver", "sys.end", "sys.fault", "sys.gap", "meter.hold", "meter.charge", "meter.pause", "op.add", "op.remove", "op.restart", "op.budget", "op.stop"})

@dataclass(frozen=True, slots=True)
class Act:
    by: str
    action: str
    kind: str
    key: str
    to: str | None
    on: int | None
    group: str
    body: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)
@dataclass(frozen=True, slots=True)
class RouteDirective:
    topics: tuple[str, ...] | None = None
    visible_seq: int | None = None
    wake_seats: tuple[str, ...] | None = None
    wake_topics: tuple[str, ...] | None = None
    suppress_wake: bool = False
@dataclass(frozen=True, slots=True)
class EmittedEvent:
    kind: str
    body: dict[str, Any]
    key: str | None = None
    to: str | None = None
    group: str | None = None
    on: int | None = None
@runtime_checkable
class Extension(Protocol):
    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    group_scoped: bool
    seat_routing: bool
    def on_event(self, ev: Event) -> None: ...
    def validate(self, act: Act, view: "RunView") -> Refusal | None: ...
    def route(self, ev: Event, view: "RunView") -> RouteDirective | None: ...
    def wake(self, seat: str, pending_count: int, view: "RunView") -> int | None: ...
    def emit(self, ev: Event, view: "RunView") -> list[EmittedEvent]: ...
    def snapshot(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]: ...
@runtime_checkable
class ServiceExtension(Protocol):
    async def on_start(self, rt: Any) -> None: ...
    async def on_stop(self, rt: Any, why: str) -> None: ...
    def before_tick(self, rt: Any) -> bool: ...
    def routes(self, rt: Any) -> list[Any]: ...
class BaseExtension:
    name, needs, actions, group_scoped, seat_routing = "", (), {}, False, False
    def on_event(self, ev: Event) -> None: return None
    def validate(self, act: Act, view: "RunView") -> Refusal | None: return None
    def route(self, ev: Event, view: "RunView") -> RouteDirective | None: return None
    def wake(self, seat: str, pending_count: int, view: "RunView") -> int | None: return view.tick
    def emit(self, ev: Event, view: "RunView") -> list[EmittedEvent]: return []
    def snapshot(self, params: dict[str, Any], view: "RunView") -> dict[str, Any]: return {}
class RunView:
    def __init__(self, rt: Any, *, viewer_seat: str | None = None, viewer_group: str | None = None, now: float | None = None):
        self._rt, self.viewer_seat, self.viewer_group = rt, viewer_seat, viewer_group
        self.tick, self.now, self.started_at, self.last_seq, self.is_embargoed = rt.tick, (time.time() if now is None else float(now)), rt.started_at, rt.log.last_seq(), rt.embargoed
        self.seats = tuple(sorted(s for s, i in rt.seats.items() if viewer_group is None or i["group"] == viewer_group))
        self.groups = ((viewer_group,) if viewer_group in rt.groups else ()) if viewer_group is not None else tuple(sorted(rt.groups))
    def _chk(self, seat: str) -> dict[str, Any]:
        info = self._rt.seats[seat]
        if self.viewer_group is not None and info["group"] != self.viewer_group: raise PermissionError(f"SUTVA: cross-group read denied for seat {seat!r}")
        return info
    def _canon(self, node: str) -> str:
        if node in self._rt.seats: return f"seat/{self._chk(node)['name']}"
        if node in self._rt.groups:
            if self.viewer_group is not None and node != self.viewer_group: raise PermissionError(f"SUTVA: cross-group read denied for group {node!r}")
            return f"group/{node}"
        if self.viewer_group is not None and node not in ({f"group/{self.viewer_group}"} | ({f"seat/{self.viewer_seat}"} if self.viewer_seat else set())): raise PermissionError(f"SUTVA: cross-group read denied for node {node!r}")
        return node
    group = lambda self, seat: self._chk(seat)["group"]
    seat_info = lambda self, seat: dict(self._chk(seat))
    seat_state = lambda self, seat: self._rt.seat_states.get(self._chk(seat)["name"], "waiting")
    last_heartbeat = lambda self, seat: self._rt.heartbeats.get(self._chk(seat)["name"])
    turn = lambda self, seat: self._rt.turns.get(self._chk(seat)["name"], 0)
    ext = lambda self, name: self._rt.exts.by_name.get(name)
    has_ext = lambda self, name: name in self._rt.exts.by_name
    remaining = lambda self, node, axis=None: self._rt.budgets.remaining(self._canon(node), axis)
    spent = lambda self, node, axis="usd": self._rt.budgets.spent_of(self._canon(node), axis)
    limit = lambda self, node, axis: self._rt.config.get("budget", {}).get("ticks") if (node == "run" and axis == "ticks" and self.viewer_group is None) else self._rt.budgets.limits.get(self._canon(node), {}).get(axis)
    draw = lambda self, *unit: int.from_bytes(hashlib.sha256(f"{self._rt.config.get('seed', '0')}:{'/'.join(map(str, unit))}".encode()).digest()[:8], "big") / (1 << 64)
    def ext_state(self, name: str, group: str | None = None) -> Any:
        if (ext := self._rt.exts.by_name.get(name)) is None: return None
        if getattr(ext, "group_scoped", False):
            target = self.viewer_group if self.viewer_group is not None else group
            if self.viewer_group is not None and group is not None and group != self.viewer_group: raise PermissionError(f"SUTVA: cross-group state read denied for {name}:{group}")
            for attr in ("state_for", "state_for_group"):
                if callable(fn := getattr(ext, attr, None)): return fn(target)
            return (getattr(ext, "by_group", None) or getattr(ext, "_state", {})).get(target)
        if self.viewer_group is not None and self.is_embargoed: raise PermissionError(f"SUTVA: non-group-scoped extension {name!r} unreadable under embargo")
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
    def route(self, ev: Event, view: RunView, seats: dict[str, dict], groups: set[str]) -> tuple[list[str], int, set[str], set[str]]:
        if ev.kind in INTERNAL_KINDS: return [], ev.seq, set(), set()
        all_t = [f"group:{g}" for g in sorted(groups)] if (view.is_embargoed and ev.kind == "op.steer") else ["all"]
        topics = ([f"seat:{ev.to}"] if ev.to else []) if ev.kind == "sys.refusal" else (all_t if ev.to in (None, "all") else ([f"group:{ev.to}"] if ev.to in groups else ([f"seat:{ev.to}", *([f"seat:{ev.by}"] if ev.by in seats and ev.by != ev.to else [])] if ev.to in seats else ([f"group:{ev.group}"] if ev.group else all_t))))
        vseq, wt, ws, sup = ev.seq, None, set(), False
        for ext in self.list:
            if (fn := getattr(ext, "route", None)) and (d := fn(ev, view)) is not None:
                if d.topics is not None: topics = list(d.topics)
                if d.visible_seq is not None: vseq = int(d.visible_seq)
                if d.wake_topics is not None: wt = set(d.wake_topics)
                if d.wake_seats is not None: ws.update(d.wake_seats)
                sup = sup or d.suppress_wake
        if not topics: return [], vseq, set(), set()
        if "all" not in topics:
            ag, as_ = {t[6:] for t in topics if t.startswith("group:")}, {t[5:] for t in topics if t.startswith("seat:")}
            ws = {s for s in ws if s in as_ or (s in seats and seats[s]["group"] in ag)}
        return list(dict.fromkeys(topics)), vseq, (set() if sup else (wt if wt is not None else (set() if ws else set(topics)))), ws
    def emit(self, ev: Event, view: RunView, max_emit: int) -> list[tuple[str, EmittedEvent]]:
        out = [(ext.name, it) for ext in self.list if (fn := getattr(ext, "emit", None)) for it in (fn(ev, view) or ())]
        if len(out) > max_emit or any(not isinstance(it, EmittedEvent) or it.kind.startswith(FORBIDDEN_EMIT) for _, it in out): raise ValueError("invalid or excessive emitted events")
        return out
    def wake(self, seat: str, pending_count: int, view: RunView) -> int | None:
        wt: int | None = view.tick
        for ext in self.list:
            if fn := getattr(ext, "wake", None): wt = None if (wt is None or (w := fn(seat, pending_count, view)) is None) else max(wt, int(w))
        return wt

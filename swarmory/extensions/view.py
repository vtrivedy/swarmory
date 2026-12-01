"""SUTVA scope guards, group-scoped extension base, and async dispatch helpers."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import Any, Generic, TypeVar

from swarmory.core.extensions import BaseExtension, RunView

T = TypeVar("T")


def scope_group(view: RunView, requested: str | None = None) -> str | None:
    """Enforce SUTVA viewer_group scope for snapshot/query parameters."""
    vg = view.viewer_group
    if vg is not None:
        if requested is not None and requested != vg:
            raise PermissionError(
                f"cross-group read forbidden under SUTVA scope ({vg!r} cannot read {requested!r})"
            )
        return vg
    return requested


def group_seats(view: RunView, group: str | None) -> tuple[str, ...]:
    """Return sorted seats visible in `group` (respecting `view.viewer_group`)."""
    target = scope_group(view, group)
    if target is None:
        return tuple(view.seats)
    return tuple(s for s in view.seats if view.group(s) == target)


def snapshot_groups(
    view: RunView,
    requested: str | None,
    existing: Iterable[str] = (),
) -> tuple[str | None, list[str]]:
    """Resolve snapshot target group or sorted non-global groups under SUTVA scope."""
    target = scope_group(view, requested)
    if target is not None:
        return target, []
    groups = sorted((set(existing) | set(view.groups)) - {"_global"})
    return (groups[0] if len(groups) == 1 else None), groups


def unwrap_runtime(rt: Any) -> Any:
    """Return the underlying synchronous Runtime from a ServerRuntime or Runtime."""
    return getattr(rt, "rt", None) or getattr(rt, "runtime", rt)


def schedule_on_loop(
    loop: asyncio.AbstractEventLoop | None,
    fn: Callable[..., Any],
    *args: Any,
) -> bool:
    """Invoke `fn(*args)` on `loop` from either the loop thread or another thread."""
    if loop is None or loop.is_closed():
        return False
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        fn(*args)
    else:
        loop.call_soon_threadsafe(fn, *args)
    return True


class GroupScopedExtension(BaseExtension, Generic[T]):
    """Base class for extensions with isolated per-group state and SUTVA-scoped snapshots."""

    group_scoped = True
    _state_factory: Callable[[], T]

    def __init__(self, state_factory: Callable[[], T]) -> None:
        self._state_factory = state_factory
        self._groups: dict[str, T] = {}

    def _grp(self, group: str | None) -> T:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = self._state_factory()
        return self._groups[key]

    def state_for(self, group: str | None) -> T:
        return self._grp(group)

    def _group_states(self, group: str | None = None) -> list[T]:
        return [self._grp(group)] if group is not None else list(self._groups.values())

    def _snapshot_groups(self, params: dict[str, Any], view: RunView) -> tuple[str | None, list[str]]:
        return snapshot_groups(view, params.get("group"), self._groups)


__all__ = [
    "RunView",
    "GroupScopedExtension",
    "scope_group",
    "group_seats",
    "snapshot_groups",
    "unwrap_runtime",
    "schedule_on_loop",
]

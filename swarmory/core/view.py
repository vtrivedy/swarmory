"""Team isolation scope guards and team-scoped extension base."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Generic, TypeVar

from .extensions import BaseExtension, RunView

T = TypeVar("T")


def flag(params: dict[str, Any], key: str) -> bool:
    """Read a boolean from a Python call or an HTTP query without coercing text filters."""
    return str(params.get(key, "")).strip().lower() in ("true", "1", "yes", "on")


def scope_team(view: RunView, requested: str | None = None) -> str | None:
    """Enforce team isolation viewer_team scope for snapshot/query parameters."""
    vt = view.viewer_team
    if vt is not None:
        if requested is not None and requested != vt:
            raise PermissionError(
                f"cross-team read forbidden under team isolation ({vt!r} cannot read {requested!r})"
            )
        return vt
    return requested


def agents_in_team(view: RunView, team: str | None) -> tuple[str, ...]:
    """Return sorted agents visible in `team` (respecting `view.viewer_team`)."""
    target = scope_team(view, team)
    if target is None:
        return tuple(view.agents)
    return tuple(a for a in view.agents if view.team(a) == target)


def snapshot_teams(
    view: RunView,
    requested: str | None,
    existing: Iterable[str] = (),
) -> tuple[str | None, list[str]]:
    """Resolve snapshot target team or sorted non-global teams under team isolation."""
    target = scope_team(view, requested)
    if target is not None:
        return target, []
    teams = sorted((set(existing) | set(view.teams)) - {"_global"})
    return (teams[0] if len(teams) == 1 else None), teams


def unwrap_runtime(rt: Any) -> Any:
    """Return the underlying synchronous Runtime from a ServerRuntime or Runtime."""
    return getattr(rt, "rt", rt)


class TeamScopedExtension(BaseExtension, Generic[T]):
    """Base class for extensions with isolated per-team state and team-scoped snapshots."""

    team_scoped = True
    _state_factory: Callable[[], T]

    def __init__(self, state_factory: Callable[[], T]) -> None:
        self._state_factory = state_factory
        self._teams: dict[str, T] = {}

    def _team(self, team: str | None) -> T:
        key = team or "_global"
        if key not in self._teams:
            self._teams[key] = self._state_factory()
        return self._teams[key]

    def state_for(self, team: str | None) -> T:
        return self._team(team)

    def _team_states(self, team: str | None = None) -> list[T]:
        return [self._team(team)] if team is not None else list(self._teams.values())

    def _snapshot_teams(self, params: dict[str, Any], view: RunView) -> tuple[str | None, list[str]]:
        return snapshot_teams(view, params.get("team"), self._teams)


__all__ = [
    "flag",
    "TeamScopedExtension",
    "scope_team",
    "agents_in_team",
    "snapshot_teams",
    "unwrap_runtime",
]

"""Indexed RunView helpers and SUTVA scope guards for Swarmory v4 extensions."""
from __future__ import annotations

import hashlib
from typing import Any

from swarmory.core.extensions import RunView


def scope_group(view: RunView, requested: str | None = None) -> str | None:
    """Enforce SUTVA viewer_group scope for snapshot/query parameters.

    When `view.viewer_group` is set, cross-group reads raise `PermissionError`
    and omitted group filters default strictly to `view.viewer_group`.
    """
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


def seeded_draw(seed: Any, *unit: Any) -> float:
    """Deterministic unit-interval PRNG draw in [0.0, 1.0)."""
    msg = f"{seed}:{'/'.join(map(str, unit))}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(msg).digest()[:8], "big") / (1 << 64)


class IndexedRunView(RunView):
    """Thin indexed RunView subclass with convenience helpers for O(1) extensions."""

    def scoped_group(self, requested: str | None = None) -> str | None:
        return scope_group(self, requested)

    def seats_in_group(self, group: str | None = None) -> tuple[str, ...]:
        return group_seats(self, group)


__all__ = ["RunView", "IndexedRunView", "scope_group", "group_seats", "seeded_draw"]

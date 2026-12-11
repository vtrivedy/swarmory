"""Built-in Swarmory O(1)-folded extensions registry."""
from __future__ import annotations

from .channels import ChannelsExtension
from .issues import IssuesExtension
from .review import ReviewExtension
from .sync_workdir import SyncWorkdirExtension
from .verify import VerifyExtension
from .view import (
    RunView,
    TeamScopedExtension,
    agents_in_team,
    scope_team,
    snapshot_teams,
    unwrap_runtime,
)

BUILTIN_EXTENSIONS: dict[str, type] = {
    "channels": ChannelsExtension,
    "issues": IssuesExtension,
    "verify": VerifyExtension,
    "review": ReviewExtension,
    "sync_workdir": SyncWorkdirExtension,
}

EXTENSIONS = BUILTIN_EXTENSIONS

__all__ = [
    "BUILTIN_EXTENSIONS",
    "EXTENSIONS",
    "ChannelsExtension",
    "IssuesExtension",
    "VerifyExtension",
    "ReviewExtension",
    "SyncWorkdirExtension",
    "RunView",
    "TeamScopedExtension",
    "scope_team",
    "agents_in_team",
    "snapshot_teams",
    "unwrap_runtime",
]

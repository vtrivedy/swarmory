"""Built-in Swarmory O(1)-folded extensions registry (6 core built-ins)."""
from __future__ import annotations

from .channels import ChannelsExtension
from .git import GitExtension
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
    "git": GitExtension,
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
    "GitExtension",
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

"""Built-in Swarmory O(1)-folded extensions registry."""
from __future__ import annotations

from .channels import ChannelsExtension
from .compute import ComputeExtension
from .fork_flush import ForkFlushExtension
from .git import GitExtension
from .isolate import IsolateExtension
from .issues import IssuesExtension
from .jobs import JobsExtension
from .newsroom import NewsroomExtension
from .ui import UIExtension
from .review import ReviewExtension
from .stagger import StaggerExtension
from .stall import StallExtension
from .sync_workdir import SyncWorkdirExtension
from .verify import VerifyExtension
from .view import (
    RunView,
    TeamScopedExtension,
    agents_in_team,
    schedule_on_loop,
    scope_team,
    snapshot_teams,
    unwrap_runtime,
)
from .wake import WakeExtension
from .winddown import WinddownExtension

BUILTIN_EXTENSIONS: dict[str, type] = {
    "channels": ChannelsExtension,
    "issues": IssuesExtension,
    "git": GitExtension,
    "jobs": JobsExtension,
    "review": ReviewExtension,
    "stall": StallExtension,
    "wake": WakeExtension,
    "stagger": StaggerExtension,
    "winddown": WinddownExtension,
    "verify": VerifyExtension,
    "isolate": IsolateExtension,
    "ui": UIExtension,
    "newsroom": NewsroomExtension,
    "compute": ComputeExtension,
    "fork_flush": ForkFlushExtension,
    "sync_workdir": SyncWorkdirExtension,
}

EXTENSIONS = BUILTIN_EXTENSIONS

__all__ = [
    "BUILTIN_EXTENSIONS",
    "EXTENSIONS",
    "ChannelsExtension",
    "ComputeExtension",
    "ForkFlushExtension",
    "IssuesExtension",
    "GitExtension",
    "JobsExtension",
    "NewsroomExtension",
    "UIExtension",
    "ReviewExtension",
    "StallExtension",
    "SyncWorkdirExtension",
    "WakeExtension",
    "StaggerExtension",
    "WinddownExtension",
    "VerifyExtension",
    "IsolateExtension",
    "RunView",
    "TeamScopedExtension",
    "scope_team",
    "agents_in_team",
    "snapshot_teams",
    "unwrap_runtime",
    "schedule_on_loop",
]

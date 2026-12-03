"""Built-in Swarmory O(1)-folded extensions registry."""
from __future__ import annotations

from .channels import ChannelsExtension
from .compute import ComputeExtension
from .fork_flush import ForkFlushExtension
from .git import GitExtension
from .isolate import IsolateExtension
from .issues import IssuesExtension
from .jobs import JobsExtension
from .judge import JudgeExtension
from .ui import UIExtension
from .review import ReviewExtension
from .stagger import StaggerExtension
from .stall import StallExtension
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
    "judge": JudgeExtension,
    "isolate": IsolateExtension,
    "ui": UIExtension,
    "compute": ComputeExtension,
    "fork_flush": ForkFlushExtension,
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
    "UIExtension",
    "ReviewExtension",
    "StallExtension",
    "WakeExtension",
    "StaggerExtension",
    "WinddownExtension",
    "JudgeExtension",
    "IsolateExtension",
    "RunView",
    "TeamScopedExtension",
    "scope_team",
    "agents_in_team",
    "snapshot_teams",
    "unwrap_runtime",
    "schedule_on_loop",
]

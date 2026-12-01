"""Built-in Swarmory v4 O(1)-folded extensions registry."""
from __future__ import annotations

from .channels import ChannelsExtension
from .compute import ComputeExtension
from .embargo import EmbargoExtension
from .git_repo import GitRepoExtension
from .issues import IssuesExtension
from .jobs import JobsExtension
from .judge import JudgeExtension
from .pages import PagesExtension
from .review import ReviewExtension
from .stagger import StaggerExtension
from .stall import StallExtension
from .view import (
    GroupScopedExtension,
    RunView,
    group_seats,
    schedule_on_loop,
    scope_group,
    snapshot_groups,
    unwrap_runtime,
)
from .wake import WakeExtension
from .winddown import WinddownExtension

BUILTIN_EXTENSIONS: dict[str, type] = {
    "channels": ChannelsExtension,
    "issues": IssuesExtension,
    "git_repo": GitRepoExtension,
    "jobs": JobsExtension,
    "review": ReviewExtension,
    "stall": StallExtension,
    "wake": WakeExtension,
    "stagger": StaggerExtension,
    "winddown": WinddownExtension,
    "judge": JudgeExtension,
    "embargo": EmbargoExtension,
    "pages": PagesExtension,
    "compute": ComputeExtension,
}

EXTENSIONS = BUILTIN_EXTENSIONS

__all__ = [
    "BUILTIN_EXTENSIONS",
    "EXTENSIONS",
    "ChannelsExtension",
    "ComputeExtension",
    "IssuesExtension",
    "GitRepoExtension",
    "JobsExtension",
    "PagesExtension",
    "ReviewExtension",
    "StallExtension",
    "WakeExtension",
    "StaggerExtension",
    "WinddownExtension",
    "JudgeExtension",
    "EmbargoExtension",
    "RunView",
    "GroupScopedExtension",
    "scope_group",
    "group_seats",
    "snapshot_groups",
    "unwrap_runtime",
    "schedule_on_loop",
]

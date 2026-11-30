"""Built-in Swarmory v4 O(1)-folded extensions registry (13 crisp built-ins, zero dead plugins)."""
from __future__ import annotations

from typing import Any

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
from .view import IndexedRunView, RunView, group_seats, scope_group, seeded_draw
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
REGISTRY = BUILTIN_EXTENSIONS


def create_extension(name: str, **kwargs: Any) -> Any:
    """Instantiate one of the 13 built-in extensions by canonical name."""
    cls = BUILTIN_EXTENSIONS.get(name)
    if cls is None:
        raise KeyError(f"unknown built-in extension {name!r}")
    return cls(**kwargs)


__all__ = [
    "BUILTIN_EXTENSIONS",
    "EXTENSIONS",
    "REGISTRY",
    "create_extension",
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
    "IndexedRunView",
    "scope_group",
    "group_seats",
    "seeded_draw",
]

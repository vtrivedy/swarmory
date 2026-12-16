"""Built-in Swarmory O(1)-folded extensions registry."""
from __future__ import annotations

from .git import Git
from .message_board import MessageBoard
from .task_board import TaskBoard
from .review import ReviewExtension
from .sync_workdir import SyncWorkdirExtension
from .verify import VerifyExtension

BUILTIN_EXTENSIONS: dict[str, type] = {
    "git": Git,
    "message-board": MessageBoard,
    "task-board": TaskBoard,
    "verify": VerifyExtension,
    "review": ReviewExtension,
    "sync_workdir": SyncWorkdirExtension,
}

__all__ = [
    "BUILTIN_EXTENSIONS",
    "Git",
    "MessageBoard",
    "TaskBoard",
    "VerifyExtension",
    "ReviewExtension",
    "SyncWorkdirExtension",
]

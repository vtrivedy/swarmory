"""Built-in Swarmory O(1)-folded extensions registry."""
from __future__ import annotations

from .board import BoardExtension
from .git import Git
from .message_board import MessageBoard
from .task_board import TaskBoard
from .review import ReviewExtension
from .sync_workdir import SyncWorkdirExtension
from .verify import VerifyExtension

BUILTIN_EXTENSIONS: dict[str, type] = {
    "board": BoardExtension,
    "git": Git,
    "message-board": MessageBoard,
    "task-board": TaskBoard,
    "verify": VerifyExtension,
    "review": ReviewExtension,
    "sync_workdir": SyncWorkdirExtension,
}

__all__ = [
    "BUILTIN_EXTENSIONS",
    "BoardExtension",
    "Git",
    "MessageBoard",
    "TaskBoard",
    "VerifyExtension",
    "ReviewExtension",
    "SyncWorkdirExtension",
]

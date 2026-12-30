"""Built-in Swarmory extensions (lean core registry)."""
from .git import Git
from .message_board import MessageBoard
from .sync_workdir import SyncWorkdirExtension
from .task_board import TaskBoard
from .verify import VerifyExtension

BUILTIN_EXTENSIONS: dict[str, type] = {
    "message-board": MessageBoard,
    "task-board": TaskBoard,
    "git": Git,
    "verify": VerifyExtension,
    "sync_workdir": SyncWorkdirExtension,
}

__all__ = [
    "BUILTIN_EXTENSIONS",
    "Git",
    "MessageBoard",
    "SyncWorkdirExtension",
    "TaskBoard",
    "VerifyExtension",
]

from .agents import agents, clock
from .board import board
from .dynamics import announce, embargo
from .judge import judge
from .log import log
from .store import store
from .tasks import tasks

REGISTRY = {f.__name__: f for f in (log, clock, store, board, tasks, judge, embargo, announce, agents)}

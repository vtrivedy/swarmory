"""Agent drivers, meaning (d): a swappable backend that turns a seat's delivered facts into acts. A real driver would
render the board into a prompt and run a harness; the scripted one calls the shared policy."""
from common import policy


def scripted(seat, tick, seen, seed):
    return policy(seat, tick, seen, seed)


def board_flat(seen):
    return "\n".join(f"{m['by']}: {m['text']}" for m in seen if m["kind"] == "post")


def design(seed=1):
    return {"driver": "scripted", "mechanisms": [{"use": "embargo", "every": 4}, {"use": "announce"},
                                                 {"use": "lease", "ticks": 3}]}

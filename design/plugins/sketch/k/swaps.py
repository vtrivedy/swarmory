"""Product swaps for K, both outside the kernel: a second driver backend and a threaded board view. Threading also
needs `re` in the a.post schema, which is a kernel row (counted in the report as a core change)."""
from common import lazy_policy, policy


def lazy(seat, tick, seen, seed):
    return lazy_policy(seat, tick, seen, seed)


def threaded_driver(seat, tick, seen, seed):
    return [{**a, "re": None} if a["kind"] == "post" else a for a in policy(seat, tick, seen, seed)]


def board_threaded(seen):
    roots = [m for m in seen if m["kind"] == "post" and m["re"] is None]
    return "\n".join(f"{m['by']}: {m['text']}" + "".join(f"\n  {r['by']}: {r['text']}" for r in seen
                                                         if r["kind"] == "post" and r["re"] == m.get("seq"))
                     for m in roots)

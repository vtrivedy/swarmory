"""Comms plugin: enforces post count, min post gap, max length, and group-mention bans over visible facts."""
from swarmory.kernel.door import Refusal


def comms(max_posts: int = 0, min_post_gap: int = 0, max_len: int = 0, no_group_mentions: bool = False):
    """Communication budget: max_posts={max_posts}, min_post_gap={min_post_gap}, max_len={max_len}, no_group_mentions={no_group_mentions}."""
    def refuse(act, run):
        if act["kind"] != "a.board.post":
            return None
        seat = act["by"]
        mine = [f for f in run.facts("a.board.post") if f["by"] == seat]
        if max_posts and len(mine) >= max_posts:
            return Refusal("max_posts", f"post limit reached ({max_posts})")
        if min_post_gap and mine and (run.tick - mine[-1]["tick"]) < min_post_gap:
            return Refusal("min_post_gap", f"must wait {min_post_gap} ticks between posts")
        text = act["body"].get("text", "")
        if max_len and len(text) > max_len:
            return Refusal("max_len", f"post exceeds max_len ({max_len})")
        to = act.get("to")
        if no_group_mentions and (to == "all" or to in run.groups):
            return Refusal("no_group_mentions", "group and broadcast mentions are disabled")
        return None

    return {"needs": ["board"], "refuse": refuse}

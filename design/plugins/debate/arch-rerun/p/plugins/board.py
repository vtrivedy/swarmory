"""The message board as a service, flat. Who sees a post is the `board/visible` waterfall; the default is "after it
was posted"."""
from common import SEATS


def board(fx, cfg):
    posts = []
    fx.on("log/fact", lambda f, replay: posts.append(f) if f["kind"] == "board.post" else None)

    class Board:
        def post(self, by, text, key, kind="post", **extra):
            group = extra.pop("group", SEATS.get(by))
            fx.use("log").append(by, "board.post", {"kind": kind, "text": text, "group": group, **extra}, key)

        def inbox(self, seat, tick):
            return [{**p["body"], "by": p["by"], "tick": p["tick"], "seq": p["seq"]} for p in posts             # replay-turn
                    if fx.waterfall("board/visible", p, seat, tick, default=lambda p, s, t: p["tick"] <= t)]

        def render(self, seat, tick):
            return "\n".join(f"{m['by']}: {m['text']}" for m in self.inbox(seat, tick))

    fx.provide("board", Board())


board.inject = ("log",)

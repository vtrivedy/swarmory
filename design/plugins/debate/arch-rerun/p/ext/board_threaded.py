"""A threaded board, swapped in for the flat one by changing the board row's `use`. Same service name and methods;
`post` takes `re`, `render` nests replies under their root."""
from common import SEATS


def board_threaded(fx, cfg):
    posts = []
    fx.on("log/fact", lambda f, replay: posts.append(f) if f["kind"] == "board.post" else None)

    class Board:
        def post(self, by, text, key, kind="post", re=None, **extra):
            group = extra.pop("group", SEATS.get(by))
            fx.use("log").append(by, "board.post", {"kind": kind, "text": text, "group": group, "re": re, **extra},
                                 key)

        def inbox(self, seat, tick):
            return [{**p["body"], "by": p["by"], "tick": p["tick"], "seq": p["seq"]} for p in posts
                    if fx.waterfall("board/visible", p, seat, tick, default=lambda p, s, t: p["tick"] <= t)]

        def render(self, seat, tick):
            seen = self.inbox(seat, tick)
            roots = [m for m in seen if m["re"] is None]
            return "\n".join(f"{m['by']}: {m['text']}" + "".join(f"\n  {r['by']}: {r['text']}" for r in seen
                                                                 if r["re"] == m["seq"]) for m in roots)

    fx.provide("board", Board())


board_threaded.inject = ("log",)

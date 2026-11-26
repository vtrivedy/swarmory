"""Two dynamics as listeners on the `board/visible` waterfall. Each is written the natural way: decide, or defer
with next()."""
from common import SEATS


def embargo(fx, cfg):
    every = cfg["every"]

    def visible(post, seat, tick, next_):
        group = post["body"]["group"]
        if group not in (None, SEATS[seat]) and tick < (post["tick"] // every + 1) * every:
            return False
        return next_()
    fx.on("board/visible", visible)


def announce(fx, cfg):
    """Records are public the moment they land."""
    def visible(post, seat, tick, next_):
        if post["body"]["kind"] == "record":
            return post["tick"] <= tick
        return next_()
    fx.on("board/visible", visible, prepend=cfg.get("prepend", False))

"""The same announce plugin with `prepend=True` written in code instead of config. Same name, same row."""


def announce(fx, cfg):
    def visible(post, seat, tick, next_):
        if post["body"]["kind"] == "record":
            return post["tick"] <= tick
        return next_()
    fx.on("board/visible", visible, prepend=True)

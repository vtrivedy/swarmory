"""B8 maverick as a P plugin: a maverick seat's attempt is refused if it is derived (by deletions) from one of the
last 2 records its line holds."""
from common import SEATS, is_subsequence


def maverick(fx, cfg):
    records = {}

    def fold(f, replay):
        if f["kind"] == "judge.verdict" and f["body"]["landed"]:
            records.setdefault(f["body"]["line"], []).append(f["body"]["text"])
    fx.on("log/fact", fold)

    def admit(seat, target, text, tick):
        if seat in cfg["seats"] and any(is_subsequence(text, r) for r in records.get(SEATS[seat], [])[-2:]):
            return "maverick"
    fx.on("judge/admit", admit)


maverick.inject = ("log",)

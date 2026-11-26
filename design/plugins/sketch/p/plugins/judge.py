"""The judge as a service. Asks `judge/admit` (bail) for a refusal, scores length if the public check passes, lands
a record if it beats the line, then commits it and posts it to the board. Holds the sealed holdout."""
from common import SEATS, SEED_TEXT, holdout_check, public_check


def judge(fx, cfg):
    standing = {}

    def fold(f, replay):
        if f["kind"] == "judge.verdict" and f["body"]["landed"]:
            standing[f["body"]["line"], f["body"]["target"]] = f["body"]["text"]
    fx.on("log/fact", fold)

    class Judge:
        holdout = staticmethod(holdout_check)

        def best(self, line, target):
            return standing.get((line, target), SEED_TEXT[target])

        def submit(self, seat, target, text, tick, key):
            log, line = fx.use("log"), SEATS[seat]
            why = fx.bail("judge/admit", seat, target, text, tick)
            ok = not why and public_check(text)
            v = log.append("judge", "judge.verdict", {
                "seat": seat, "line": line, "target": target, "text": text, "refused": why or None, "ok": ok,
                "landed": ok and len(text) < len(self.best(line, target))}, "#v:" + key)
            if v["body"]["landed"]:
                fx.use("store").commit(line, target, text, "#c:" + key)
                fx.use("board").post("judge", text, "#r:" + key, kind="record", target=target, group=line)
            fx.emit("judge/verdict", v)

        def seal(self):
            return {f"{line}/{t}": (s, self.holdout(s)) for (line, t), s in sorted(standing.items())}

    fx.provide("judge", Judge())


judge.inject = ("log", "store", "board")

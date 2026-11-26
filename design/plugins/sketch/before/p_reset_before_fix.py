"""B8 reset as a P plugin: after 3 judged attempts in a row that did not land, restart the seat fresh."""


def reset(fx, cfg):
    misses = {}

    def fold(f, replay):
        if f["kind"] != "judge.verdict" or f["body"]["refused"]:
            return
        seat = f["body"]["seat"]
        misses[seat] = 0 if f["body"]["landed"] else misses.get(seat, 0) + 1
        if misses[seat] == cfg.get("after", 3):
            misses[seat] = 0
            if not replay:
                fx.use("agents").restart(seat, f"#reset:{f['seq']}")
    fx.on("log/fact", fold)


reset.inject = ("log", "agents")

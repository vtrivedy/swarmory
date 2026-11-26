"""B8 reset as a P plugin: after 3 judged attempts in a row that did not land, restart the seat fresh."""


def reset(fx, cfg):
    misses, due = {}, []

    def fold(f, replay):
        if f["kind"] != "judge.verdict" or f["body"]["refused"]:
            return
        seat = f["body"]["seat"]
        misses[seat] = 0 if f["body"]["landed"] else misses.get(seat, 0) + 1
        if misses[seat] == cfg.get("after", 3):
            misses[seat] = 0
            if not replay:
                fx.use("agents").restart(seat, f"#reset:{f['seq']}")
            else:                                                         # restart-derive
                due.append((seat, f"#reset:{f['seq']}"))                  # restart-derive
    fx.on("log/fact", fold)
    fx.on("log/restored", lambda: [fx.use("agents").restart(*d) for d in due])  # restart-derive


reset.inject = ("log", "agents")

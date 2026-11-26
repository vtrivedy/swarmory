"""Mechanism host: a child process that holds only mechanism code and its own fold of the facts it is sent.
It never imports the scenario module, so the holdout, the judge and the kernel are not in its memory."""
import json
import sys
from pathlib import Path

MECHS = Path(sys.argv[1])
SEATS, SEED, FACTS, STANDING, HOOKS, NOW = {}, {}, [], {}, {}, [0]


class Run:
    __slots__ = ()
    tick = property(lambda self: NOW[0])

    def group(self, seat):
        return SEATS[seat]

    def facts(self, kind):
        return [{**f, "body": dict(f["body"])} for f in FACTS if f["kind"] == kind]

    def standing(self, line, target):
        return STANDING.get((line, target), SEED[target])


RUN = Run()
for raw in sys.stdin:
    m = json.loads(raw)
    op, out = m["op"], None
    try:
        if op == "init":
            SEATS.update(m["seats"])
            SEED.update(m["seed"])
        elif op == "load":
            ns = {}
            exec(compile((MECHS / f"{m['use']}.py").read_text(), m["use"], "exec"), ns)
            HOOKS[m["use"]] = ns[m["use"]](**m["params"])
            out = sorted(k for k in HOOKS[m["use"]] if k != "separates")
        elif op == "fact":
            f = m["fact"]
            FACTS.append(f)
            if f["kind"] == "judge.verdict" and f["body"]["landed"]:
                STANDING[f["group"], f["body"]["target"]] = f["body"]["text"]
        else:
            NOW[0] = m["tick"]
            fn = HOOKS[m["use"]][op]
            out = fn(m["fact"], m["seat"], RUN) if op == "sees" else fn(m["fact"], RUN)
        print(json.dumps({"ok": out}), flush=True)
    except Exception as e:
        print(json.dumps({"err": f"{type(e).__name__}: {e}"}), flush=True)

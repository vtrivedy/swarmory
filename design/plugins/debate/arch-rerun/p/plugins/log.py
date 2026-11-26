"""The run log as a service. Keyed append-if-absent on (by, kind, key). Any plugin holding it may append with any
`by`; nothing checks the caller."""
import json


def log(fx, cfg):
    facts, keys = [], {}

    class Log:
        tick = 0

        def append(self, by, kind, body, key):
            if (by, kind, key) in keys:
                return keys[by, kind, key]
            f = {"seq": len(facts) + 1, "tick": self.tick, "by": by, "kind": kind, "key": key, "body": body}
            facts.append(f)
            keys[by, kind, key] = f
            fx.emit("log/fact", f, False)
            return f

        def restore(self, lines):
            for line in lines:
                try:
                    f = json.loads(line)
                except json.JSONDecodeError:
                    break
                facts.append(f)
                keys[f["by"], f["kind"], f["key"]] = f
                self.tick = f["tick"]
                fx.emit("log/fact", f, True)
            fx.emit("log/restored")  # restart-derive

        def dump(self):
            return "".join(json.dumps(f, sort_keys=True) + "\n" for f in facts).encode()

    fx.provide("log", Log())

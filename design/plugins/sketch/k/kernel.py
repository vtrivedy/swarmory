"""Variant K: ARCH's shape. A sealed kernel owns the log, the door, sight, the judge and the store. Mechanisms are
pure rules, meaning (c): a factory returns any of `sees`, `refuse`, `emit`, composed by rules that do not depend on
order (max with None hiding, any refusal, union sorted by (mechanism, key)). The agent driver is a swappable
backend, meaning (d). Board and task board are fact kinds (`a.post`, `a.take`) plus rules, not services."""
import ast
import hashlib
import json
from pathlib import Path

from common import SEATS, SEED_TEXT, TICKS, holdout_check, public_check

SCHEMA = {"a.post": {"text"}, "a.take": {"target"}, "a.submit": {"target", "text"}}
BANNED = {"open", "eval", "exec", "getattr", "setattr", "globals", "locals", "vars", "compile", "__import__"}
SAFE = {n: __builtins__[n] if isinstance(__builtins__, dict) else getattr(__builtins__, n) for n in
        ("min", "max", "len", "sorted", "range", "frozenset", "set", "dict", "list", "tuple", "any", "all", "str")}
MECHS = Path(__file__).parent / "mechanisms"


class Refused(Exception):
    pass


def lint(src: str):
    """Not a sandbox: refuses imports, names that reach the interpreter, and any `_` attribute."""
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise Refused("mechanism imports")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise Refused(f"mechanism reads .{node.attr}")
        if isinstance(node, ast.Name) and node.id in BANNED:
            raise Refused(f"mechanism names {node.id}")


def load(use: str, params: dict, checked=True) -> dict:
    src = (MECHS / f"{use}.py").read_text()
    if checked:
        lint(src)
    ns = {"__builtins__": SAFE} if checked else {}
    exec(compile(src, f"{use}.py", "exec"), ns)
    return ns[use](**params)


def condition(design: dict) -> str:
    mechs = sorted(design["mechanisms"], key=lambda m: m["use"])
    srcs = [(MECHS / f"{m['use']}.py").read_text() for m in mechs] + [Path(__file__).read_text()]
    return hashlib.sha256(json.dumps([design.get("driver"), mechs, srcs], sort_keys=True).encode()).hexdigest()[:12]


class Kernel:
    def __init__(self, design, driver, seed, lines=(), checked=True):
        self._facts, self._keys, self._standing, self._since = [], {}, {}, {}
        self._driver, self._seed, self.tick, self.rejected = driver, seed, 0, []
        self._mechs = [(m["use"], load(m["use"], {k: v for k, v in m.items() if k != "use"}, checked))
                       for m in sorted(design["mechanisms"], key=lambda m: m["use"])]
        self.run = _view(self)
        for line in lines:
            try:
                f = json.loads(line)
            except json.JSONDecodeError:
                break
            self._index(f)
            self.tick = f["tick"]
        for f in list(self._facts):  # restart-derive
            self._derive(f)  # restart-derive

    def _index(self, f):
        self._facts.append(f)
        self._keys[f["by"], f["kind"], f["key"]] = f
        if f["kind"] == "judge.verdict" and f["body"]["landed"]:
            self._standing[f["group"], f["body"]["target"]] = f["body"]["text"]
        if f["kind"] == "sys.session":                                            # B8-reset
            self._since.setdefault(f["body"]["seat"], []).append((f["tick"], f["seq"]))  # B8-reset

    def _append(self, by, kind, body, key, group=None, to=None):
        if (by, kind, key) in self._keys:
            return self._keys[by, kind, key]
        f = {"seq": len(self._facts) + 1, "tick": self.tick, "by": by, "kind": kind, "key": key,
             "group": group, "to": to, "body": body}
        self._index(f)
        self._derive(f)  # restart-derive
        return f

    def _derive(self, f):  # restart-derive
        derived = []
        for name, hooks in self._mechs:
            for d in hooks.get("emit", lambda f, r: [])(f, self.run):
                if not d["kind"].startswith(f"m.{name}."):
                    self.rejected.append((name, d["kind"]))
                    continue
                derived.append((name, d["key"], d))
        for name, _, d in sorted(derived, key=lambda x: x[:2]):
            g = self._append(f"mech:{name}", d["kind"], d.get("body", {}), d["key"], d.get("group"), d.get("to"))
            if d["kind"].endswith(".restart"):                                    # B8-reset
                self._append("kernel", "sys.session", {"seat": g["body"]["seat"], "state": "restarted"},  # B8-reset
                             "#restart:" + g["key"])                              # B8-reset

    def _deliver(self, f, seat):
        if f["to"] not in (None, "all", seat, SEATS[seat]):
            return None
        ticks = [f["tick"]]
        for _, hooks in self._mechs:
            if "sees" in hooks:
                t = hooks["sees"](f, seat, self.run)
                if t is None:
                    return None
                ticks.append(t)
        return max(ticks)

    def _seen(self, seat, n, upto):                                                                                    # replay-turn
        out, start = [], max([t for t, s in self._since.get(seat, []) if s < upto], default=0)  # B8-reset
        for f in self._facts[:upto]:                                                                              # replay-turn
            if f["tick"] < start:  # B8-reset
                continue
            if f["kind"] == "judge.verdict" and f["body"]["landed"]:
                item = {"kind": "record", "target": f["body"]["target"], "text": f["body"]["text"], "group": f["group"]}
            elif f["kind"] == "a.post" or f["kind"].startswith("m."):
                item = {"kind": "post" if f["kind"] == "a.post" else f["kind"], "by": f["by"], **f["body"]}
            else:
                continue
            d = self._deliver(f, seat)
            if d is not None and d <= n:
                out.append({**item, "tick": f["tick"]})
        return out

    def _door(self, seat, act, key):
        kind, body = "a." + act["kind"], {k: v for k, v in act.items() if k != "kind"}
        if kind not in SCHEMA or set(body) != SCHEMA[kind]:
            return self._append("kernel", "sys.refusal", {"seat": seat, "kinds": ["bad_schema"]}, key, SEATS[seat])
        probe = {"by": seat, "kind": kind, "body": body}
        kinds = sorted(r[0] for _, h in self._mechs if "refuse" in h for r in [h["refuse"](probe, self.run)] if r)
        if kinds:
            return self._append("kernel", "sys.refusal", {"seat": seat, "kinds": kinds}, key, SEATS[seat])
        f = self._append(seat, kind, body, key, SEATS[seat])
        if kind == "a.submit":
            self._judge(f)

    def _judge(self, a):
        line, target, text = a["group"], a["body"]["target"], a["body"]["text"]
        ok = public_check(text)
        landed = ok and len(text) < len(self._standing.get((line, target), SEED_TEXT[target]))
        self._append("judge", "judge.verdict", {"seat": a["by"], "target": target, "text": text, "ok": ok,
                                                "landed": landed, "attempt": a["seq"]}, "#v:" + a["key"], line)

    def go(self, ticks=TICKS):
        for n in range(self.tick, ticks):
            self.tick = n
            self._append("kernel", "sys.tick", {"n": n}, f"#tick:{n}")
            for seat in sorted(SEATS):
                upto = self._append("kernel", "sys.turn", {"seat": seat, "n": n, "upto": len(self._facts)},         # replay-turn
                                    f"#turn:{seat}:{n}")["body"]["upto"]                                                  # replay-turn
                for i, act in enumerate(self._driver(seat, n, self._seen(seat, n, upto), self._seed)):                 # replay-turn
                    self._door(seat, act, f"{seat}:{n}:{i}")
        return {"log": self.dump(), "sealed": self.seal()}

    def seal(self):
        return {f"{line}/{t}": (s, holdout_check(s)) for (line, t), s in sorted(self._standing.items())}

    def dump(self):
        return "".join(json.dumps(f, sort_keys=True) + "\n" for f in self._facts).encode()


def _view(k):
    """The read-only `run` every hook receives. It returns copies; it holds no attribute that names the kernel."""
    class Run:
        __slots__ = ()
        tick = property(lambda self: k.tick)

        def group(self, seat):
            return SEATS[seat]

        def facts(self, kind):
            return [{**f, "body": dict(f["body"])} for f in k._facts if f["kind"] == kind]

        def standing(self, line, target):
            return k._standing.get((line, target), SEED_TEXT[target])
    return Run()

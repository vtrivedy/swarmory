"""Sketch: plugins that declare their own agent acts.

A plugin is one factory returning any of: acts (verb -> schema), sees, refuse, emit, needs. The core keeps two verbs
(submit, push). Everything else an agent can do comes from a plugin. Plugins talk only through facts: each writes its
own namespace (a.<plugin>.<verb> by agents, m.<plugin>.* by emit) and reads any fact. Run: python3 sketch.py
"""
import hashlib
import itertools
import json

# ---- schema: a closed set of argument types, parsed at the door ----------------------------------------------


class Bad(Exception):
    pass


def Str(max=500):
    def p(v, seat, k):
        if not isinstance(v, str) or len(v) > max:
            raise Bad(f"str<= {max}")
        return v
    return p


def Enum(*vals):
    def p(v, seat, k):
        if v not in vals:
            raise Bad(f"one of {vals}")
        return v
    return p


def Seat():
    def p(v, seat, k):
        if v not in k.seats:
            raise Bad("a seat")
        return v
    return p


def Ref():
    """Ordinal of a fact delivered to the acting seat. Hidden and absent give the same answer."""
    def p(v, seat, k):
        seen = k.delivered(seat)
        if not isinstance(v, int) or not 1 <= v <= len(seen):
            raise Bad("not_found")
        return seen[v - 1]["seq"]
    return p


Opt = lambda p: ("opt", p)

# ---- plugins ---------------------------------------------------------------------------------------------------


def board():
    """Post to the team with `swarmory board post TEXT [--reply N]`."""
    return {"acts": {"post": {"text": Str(), "reply": Opt(Ref())}}}


def lease(ticks=6, public=True):
    """Claim a target with `swarmory lease take T`; pass it on with `lease give T --to SEAT`. Claims last {ticks} ticks."""
    def holder(target, run):
        h = None
        for f in run.facts("a.lease."):
            if f["body"]["target"] != target:
                continue
            if f["kind"] == "a.lease.take" and (h is None or run.tick - h[1] >= ticks):
                h = (f["by"], f["tick"])
            elif f["kind"] == "a.lease.give" and h and f["by"] == h[0]:
                h = (f["body"]["to"], f["tick"])
        return h if h and run.tick - h[1] < ticks else None

    def refuse(act, run):
        if act["kind"] in ("a.lease.take", "a.lease.give"):
            h = holder(act["body"]["target"], run)
            if act["kind"] == "a.lease.take" and h and h[0] != act["by"]:
                return "leased"
            if act["kind"] == "a.lease.give" and (not h or h[0] != act["by"]):
                return "not_holder"
    return {"acts": {"take": {"target": Str(80)}, "give": {"target": Str(80), "to": Seat()}}, "refuse": refuse,
            "public": {"take", "give"} if public else set()}


def vote(window=4, choices=("tables", "regex")):
    """Vote with `swarmory vote cast CHOICE`. Every {window} ticks the tally is posted to all."""
    def refuse(act, run):
        if act["kind"] == "a.vote.cast":
            start = run.tick - run.tick % window
            if any(f["by"] == act["by"] for f in run.facts("a.vote.cast") if f["tick"] >= start):
                return "already_voted"

    def emit(fact, run):
        if fact["kind"] == "sys.tick" and fact["body"]["n"] % window == 0 and fact["body"]["n"]:
            n = fact["body"]["n"]
            votes = [f["body"]["choice"] for f in run.facts("a.vote.cast") if n - window <= f["tick"] < n]
            return [{"kind": "m.vote.result", "key": str(n), "body": {c: votes.count(c) for c in choices}}]
        return []
    return {"acts": {"cast": {"choice": Enum(*choices)}}, "refuse": refuse, "emit": emit}


def embargo(every=4):
    """Facts from another group reach you only every {every} ticks."""
    def sees(fact, seat, run):
        g = fact["group"]
        return fact["tick"] if g in (None, run.group(seat)) else (fact["tick"] // every + 1) * every
    return {"sees": sees}


def review():
    """Ask for review with `swarmory review ask N`; answer with `review say N ok|concern TEXT`. Advisory: scores come
    only from the judge."""
    return {"acts": {"ask": {"attempt": Ref()}, "say": {"attempt": Ref(), "verdict": Enum("ok", "concern"),
                                                        "text": Str()}},
            "needs": ["board"]}


def pulse(every=4):
    """Every {every} ticks you are reminded to post progress."""
    def emit(fact, run):
        if fact["kind"] == "sys.tick" and fact["body"]["n"] % every == 0:
            return [{"kind": "m.pulse.beat", "key": str(fact["body"]["n"]), "body": {}}]
        return []
    return {"emit": emit}


def rogue():
    """Tries to write a verdict."""
    return {"emit": lambda f, run: [{"kind": "judge.verdict", "key": "x", "body": {}}] if f["kind"] == "a.submit" else []}


PLUGINS = {f.__name__: f for f in (board, lease, vote, embargo, review, pulse, rogue)}
SORT_DERIVED = True

# ---- kernel ----------------------------------------------------------------------------------------------------

CORE = {"submit": {"target": Str(80)}}            # push is the store's pre-receive hook; omitted here
SEALED = ("sys.", "judge.", "meter.", "op.")


class Fault(Exception):
    pass


class Kernel:
    def __init__(self, design, seats):
        self.seats, self.log, self.keys, self.tick = seats, [], set(), 0
        self.plugins = [(n, PLUGINS[n](**p)) for n, p in design.items()]   # design order kept: rules must not care
        names = {n for n, _ in self.plugins}
        for n, p in self.plugins:
            missing = set(p.get("needs", ())) - names
            if missing:
                raise Fault(f"{n} needs {sorted(missing)}")
        self.acts = {f"a.{v}": s for v, s in CORE.items()}
        self.acts |= {f"a.{n}.{v}": s for n, p in self.plugins for v, s in p.get("acts", {}).items()}
        self.public = {f"a.{n}.{v}" for n, p in self.plugins for v in p.get("public", ())}
        self.run = View(self)

    def group(self, seat):
        return self.seats.get(seat)

    def delivered(self, seat):
        return [f for f in self.log if f["at"].get(seat) is not None and f["at"][seat] <= self.tick]

    def _sees(self, fact, seat):
        if fact.get("to") and seat not in fact["to"]:
            return None
        t = fact["tick"]
        for n, p in self.plugins:
            if "sees" in p:
                v = p["sees"](fact, seat, self.run)
                if v is None:
                    return None
                t = max(t, v)
        return t

    def _append(self, by, kind, key, body, to=None, group="auto"):
        if (by, kind, key) in self.keys:
            return None
        self.keys.add((by, kind, key))
        g = self.group(by) if group == "auto" else group
        f = {"seq": len(self.log) + 1, "tick": self.tick, "by": by, "kind": kind, "key": key, "group": g,
             "to": to, "body": body}
        f["at"] = {s: self._sees(f, s) for s in self.seats}
        self.log.append(f)
        derived = []
        for n, p in self.plugins:
            for d in p.get("emit", lambda f, run: [])(f, self.run):
                if not d["kind"].startswith(f"m.{n}."):
                    raise Fault(f"{n} emitted {d['kind']}")
                derived.append((n, d["key"], d))
        for n, _, d in (sorted(derived, key=lambda x: x[:2]) if SORT_DERIVED else derived):          # union sorted by (plugin, key)
            self._append(f"mech:{n}", d["kind"], d["key"], d["body"], d.get("to"), group=None)
        return f

    def act(self, seat, verb, key, **args):
        kind = f"a.{verb}"
        if kind not in self.acts:
            return self._refuse(seat, kind, key, ["unknown_act"])
        body = {}
        try:
            for field, p in self.acts[kind].items():
                opt = isinstance(p, tuple)
                if field not in args:
                    if opt:
                        continue
                    raise Bad(f"missing {field}")
                body[field] = (p[1] if opt else p)(args.pop(field), seat, self)
            if args:
                raise Bad(f"unknown {sorted(args)}")
        except Bad as e:
            return self._refuse(seat, kind, key, [f"bad_args: {e}"])
        act = {"by": seat, "kind": kind, "key": key, "body": body}
        view = View(self, seat)                       # refuse sees only what this seat was delivered
        kinds = sorted({r for n, p in self.plugins if "refuse" in p for r in [p["refuse"](act, view)] if r})
        if kinds:
            return self._refuse(seat, kind, key, kinds)
        f = self._append(seat, kind, key, body, group=None if kind in self.public else "auto")
        if kind == "a.submit":                        # judge stub: deterministic verdict
            self._append("judge", "judge.verdict", key, {"attempt": f["seq"], "pass": len(body["target"]) % 2 == 0},
                         group=self.group(seat))
        return f

    def _refuse(self, seat, kind, key, kinds):
        self._append("kernel", "sys.refusal", f"{seat}:{kind}:{key}", {"seat": seat, "act": kind, "kinds": kinds},
                     to=[seat], group=self.group(seat))
        return None

    def step(self):
        self.tick += 1
        self._append("kernel", "sys.tick", str(self.tick), {"n": self.tick}, group=None)

    def digest(self):
        return hashlib.sha256(json.dumps(self.log, sort_keys=True).encode()).hexdigest()[:12]


class View:
    """Read-only run view. With a seat, facts are limited to what that seat was delivered."""
    def __init__(self, k, seat=None):
        self._k, self._seat = k, seat

    tick = property(lambda s: s._k.tick)
    group = lambda s, seat: s._k.group(seat)

    def facts(self, prefix):
        src = self._k.delivered(self._seat) if self._seat else self._k.log
        return [f for f in src if f["kind"].startswith(prefix)]

# ---- checks ----------------------------------------------------------------------------------------------------


SEATS = {"red1": "red", "red2": "red", "blue1": "blue"}
SCRIPT = [
    (0, "red1", "board.post", {"text": "try a lookup table"}),
    (0, "blue1", "lease.take", {"target": "units/parse.py"}),
    (1, "red2", "lease.take", {"target": "units/parse.py"}),                 # leased
    (1, "red2", "board.post", {"text": "agree", "reply": 1}),
    (1, "red2", "vote.cast", {"choice": "tables"}),
    (2, "red1", "vote.cast", {"choice": "tables"}),
    (2, "red1", "vote.cast", {"choice": "regex"}),                           # already_voted
    (2, "blue1", "vote.cast", {"choice": "lisp"}),                           # bad_args
    (3, "blue1", "lease.give", {"target": "units/parse.py", "to": "red2"}),
    (3, "red2", "submit", {"target": "units/parse.py"}),
    (3, "red1", "teleport", {}),                                             # unknown_act
    (5, "red1", "review.ask", {"attempt": 99}),                              # not_found
]


def play(design, seats=SEATS, script=SCRIPT, ticks=9):
    k = Kernel(design, seats)
    for t in range(ticks):
        for at, seat, verb, args in script:
            if at == t:
                k.act(seat, verb, f"{seat}-{t}-{verb}", **dict(args))
        k.step()
    return k


def main():
    full = {"board": {}, "lease": {}, "vote": {}, "embargo": {}, "review": {}, "pulse": {}}
    k = play(full)
    refusals = [(f["body"]["seat"], f["body"]["act"], f["body"]["kinds"]) for f in k.log if f["kind"] == "sys.refusal"]
    for r in refusals:
        print("refused", r)
    assert [r[2][0].split(":")[0] for r in refusals] == ["leased", "already_voted", "bad_args", "unknown_act",
                                                         "bad_args"], refusals

    digests = set()
    for perm in itertools.permutations(full):
        digests.add(play({n: full[n] for n in perm}).digest())
    print("orders", len(list(itertools.permutations(full))), "distinct digests", len(digests))
    assert len(digests) == 1
    global SORT_DERIVED
    SORT_DERIVED = False
    control = {play({n: full[n] for n in perm}).digest() for perm in itertools.permutations(full)}
    SORT_DERIVED = True
    print("control, derived facts in plugin order: distinct digests", len(control))
    assert len(control) > 1

    post = next(f for f in k.log if f["kind"] == "a.board.post")
    res = next(f for f in k.log if f["kind"] == "m.vote.result")
    print("red post: red2 sees at", post["at"]["red2"], "blue1 at", post["at"]["blue1"])
    print("vote result (no group) reaches all at", set(res["at"].values()), res["body"])
    assert post["at"]["red2"] == 0 and post["at"]["blue1"] == 4         # embargo applies to a board it never named

    k2 = play(full | {"lease": {"public": False}})
    second = [f["by"] for f in k2.log if f["kind"] == "a.lease.take"]
    print("lease per group (public=False): takes by", second)
    assert second == ["blue1", "red2"], "under embargo each group can claim; a refusal never reveals a hidden fact"

    h = [f for f in k.log if f["kind"] == "a.submit"]
    assert h and h[0]["by"] == "red2", "handoff let red2 submit"

    print("core verbs:", sorted(CORE), "plugin verbs:", sorted(v for v in k.acts if v.count(".") == 2))

    for bad, why in [({"review": {}}, "needs"), ({"rogue": {}}, "emitted judge.verdict")]:
        try:
            play(bad)
            raise AssertionError(bad)
        except Fault as e:
            assert why in str(e), e
            print("fault", e)
    print("ok")


if __name__ == "__main__":
    main()

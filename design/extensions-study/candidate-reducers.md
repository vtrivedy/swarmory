# Candidate: event-sourced reducers with a closed effect set

Goal: let a researcher (or an agent) add a swarm mechanism as one small file, without touching core, while the run
stays replayable from log.jsonl, frozen against agents, and comparable across runs.

Shape in one line: a mechanism is a **policy**, a module with `fold(state, event) -> state` and
`react(state, input) -> list[Effect]`. Policies never do I/O. The runtime interprets a closed union of nine effects,
and every effect it carries out lands in the log as an event. Replay is fold only. Tests, simulation and metrics run
the same code over an export.

Grounding in today's code. `Triggers.event/tick` (swarm.py) and `Gate.decide` (gate.py) already have this shape,
except that they call `team.append`, `team.post` and `git` directly. `Team.apply` (team.py) is already the fold. The
design mostly turns those direct calls into returned values.

---

## 1. Usage first: the files a researcher writes

A run turns policies on in team.toml, or a pattern's swarm.toml. Each `[[policy]]` is one instance. Its keys other
than `use` and `as` are the policy's `Params`.

```toml
[[policy]]
use = "trigger"            # swarmory/policies/trigger.py, built in
as = "conference"
every = "30m"
first = "10m"
to = "conference"
text = "{groups} The conference is open. ..."

[[policy]]
use = "embargo"            # patterns/discovery/policies/embargo.py
until = "conference"       # the trigger instance whose firing releases held records

[[policy]]
use = "delay"
fraction = 0.5
most = "10m"

[[policy]]
use = "stall"
after = "30m"

[[policy]]
use = "dispute"

[[policy]]
use = "quota"
checks = 20
maverick = "ada"
k = 3
```

### Mechanism 2a. Embargo (records reach another group only at the conference)

`patterns/discovery/policies/embargo.py`

```python
"""A record's announcement reaches the record's own group at once, and every other group at the next firing of the
`until` trigger."""
from dataclasses import dataclass
from swarmory.policy import Hold, Release, World

ABOUT = "A record reaches your group at once, and the other groups at the next conference."


@dataclass(frozen=True)
class Params:
    until: str                 # a trigger instance's name
    channel: str = "records"


def react(p: Params, s: None, x, w: World) -> list:
    if x["type"] == "message" and x["conv"] == p.channel and x.get("tags", {}).get("record"):
        group = x["tags"]["group"]
        return [Hold(x["seq"], tuple(m for m in w.agents if w.group(m) != group))]
    if x["type"] == f"{p.until}.fired":     # events are namespaced by instance name: conference.fired
        return [Release(seq, members) for seq, members in w.held("embargo")]
    return []
```

No `State`, no `fold`: the holds live in the core's world (they are core events), so a stateless policy writes only
`react`.

### Mechanism 2b. Random delayed delivery to half the agents

`patterns/causal/policies/delay.py`

```python
"""Half the agents, drawn once per run, get each record announcement after a random delay up to `most`. The draw is
logged, so a metric can compare the two halves."""
from dataclasses import dataclass, field
from swarmory.policy import Append, Duration, Hold, World, rng


@dataclass(frozen=True)
class Params:
    most: Duration
    fraction: float = 0.5
    channel: str = "records"


@dataclass
class State:
    treated: tuple = None      # set once, from this policy's own `drawn` event


def fold(s: State, ev, w: World) -> State:
    if ev["type"] == "delay.drawn":
        s.treated = tuple(ev["treated"])
    return s


def react(p: Params, s: State, x, w: World) -> list:
    if s.treated is None:      # the first input of the run: draw and log it; the next input sees it folded
        agents = sorted(w.agents)
        return [Append("drawn", {"treated": rng(w, "draw").sample(agents, round(len(agents) * p.fraction))})]
    if x["type"] == "message" and x["conv"] == p.channel and x.get("tags", {}).get("record"):
        wait = rng(w, "wait", x["seq"]).uniform(0, p.most)
        return [Hold(x["seq"], s.treated, until=x["at"] + wait)]
    return []
```

### Mechanism 5. Stall trigger

`patterns/discovery/policies/stall.py`

```python
"""When no record has landed for `after`, post the two nearest misses from different groups and ask their authors to
merge them."""
from dataclasses import dataclass, field
from swarmory.policy import Append, Duration, Post, World


@dataclass(frozen=True)
class Params:
    after: Duration
    to: str = "general"


@dataclass
class State:
    since: float = None        # when the last record landed
    near: dict = field(default_factory=dict)   # group -> its nearest miss since then: the `attempt` event
    asked: float = None        # the `since` this already asked for


def fold(s: State, ev, w: World) -> State:
    if ev["type"] == "record":
        s.since, s.near = ev["at"], {}
    elif ev["type"] == "attempt" and not ev["landed"] and ev.get("gap") is not None:
        g = ev["group"] or ev["by"]
        if g not in s.near or ev["gap"] < s.near[g]["gap"]:
            s.near[g] = ev
    elif ev["type"] == "stall.asked":
        s.asked = ev["since"]
    return s


def react(p: Params, s: State, x, w: World) -> list:
    since = s.since or w.start
    if x["type"] != "tick" or x["at"] - since < p.after or s.asked == since or len(s.near) < 2:
        return []
    a, b = sorted(s.near.values(), key=lambda e: e["gap"])[:2]
    return [Post(p.to, f"@{a['by']} @{b['by']} No record for {(x['at'] - since) / 60:.0f} minutes. Your near misses "
                       f"{a['commit'][:7]} ({a['score']:g}) and {b['commit'][:7]} ({b['score']:g}) come from different "
                       f"groups: merge them and submit."),
            Append("asked", {"since": since})]
```

`gap` is how far an attempt fell short of beating main, which the gate writes on every `attempt`, so this policy never
needs to know whether lower or higher is better.

### Mechanism 6. Dispute

`patterns/review/policies/dispute.py`

```python
"""`swarmory dispute r4 --commit HEAD --paths tests/test_edge.py --run "pytest tests/test_edge.py"`: the test runs on
the record's commit and on the commit before it. If the commit before passes and the record fails, the record is
reversed in #records."""
from dataclasses import dataclass, field
from swarmory.policy import Append, Check, Param, Post, Refuse, Reply, Verb, World

VERBS = (Verb("dispute", "Challenge a record with a test that the record fails and main before it passes.", (
    Param("record", "string", "the record, like r4", True),
    Param("commit", "commit", "a pushed commit that holds the test", True),
    Param("paths", "array", "the test's files in that commit", True),
    Param("run", "string", "the command that runs the test", True))),)


@dataclass(frozen=True)
class Params:
    minutes: float = 10


@dataclass
class State:
    records: dict = field(default_factory=dict)   # record id -> its `record` event
    reversed: set = field(default_factory=set)
    open: dict = field(default_factory=dict)      # dispute seq -> {"req", "by", "results": {"record"|"prior": passed}}


def fold(s: State, ev, w: World) -> State:
    t = ev["type"]
    if t == "record":
        s.records[ev["id"]] = ev
    elif t == "reversal":
        s.reversed.add(ev["record"])
    elif t == "dispute":
        s.open[ev["seq"]] = {"req": ev["req"], "by": ev["by"], "results": {}}
    elif t == "finish" and ev.get("tag", "").startswith("dispute:"):
        _, seq, side = ev["tag"].split(":")
        s.open[int(seq)]["results"][side] = ev["status"] == "done"
    return s


def react(p: Params, s: State, x, w: World) -> list:
    if x["type"] == "proposal" and x["verb"] == "dispute":
        r = s.records.get(x["req"]["record"])
        if not r or r.get("baseline") or r["id"] in s.reversed:
            return [Refuse(f"{x['req']['record']} is not a record that can be disputed; see `swarmory records`")]
        return [Reply({"record": r["id"]}, f"Disputing {r['id']}: the result comes in #records.")]
    if x["type"] == "dispute":
        r, overlay = s.records[x["req"]["record"]], ((x["req"]["commit"], tuple(x["req"]["paths"])),)
        return [Check(r["commit"], x["req"]["run"], p.minutes, overlay, tag=f"dispute:{x['seq']}:record"),
                Check(r["base"], x["req"]["run"], p.minutes, overlay, tag=f"dispute:{x['seq']}:prior")]
    if x["type"] == "finish" and x.get("tag", "").startswith("dispute:"):
        d = s.open[int(x["tag"].split(":")[1])]
        if len(d["results"]) < 2:
            return []
        rid = d["req"]["record"]
        if d["results"] == {"record": False, "prior": True}:
            return [Append("reversal", {"record": rid, "by": d["by"]}),
                    Post("records", f"@all record {rid} is reversed: {d['by']}'s test passes on main before it and "
                                    f"fails on it. The best score is the one before {rid}.")]
        return [Post("records", f"@{d['by']} your dispute of {rid} did not hold: "
                                f"the record {'passes' if d['results']['record'] else 'fails'} the test and main "
                                f"before it {'passes' if d['results']['prior'] else 'fails'} it.")]
    return []
```

`reversal` is a well-known event type (section 2.3), so the gate folds it into its best score without importing this
file. Main's code stays where it is. Whether a reversal should also revert main is a research choice; it would need a
`Move` from the gate, which owns main.

### Mechanism 8. Check quota and the maverick rule

`patterns/quota/policies/quota.py`

```python
"""Each group gets `checks` submissions. The maverick's submissions may not contain any of the last `k` records."""
from collections import Counter
from dataclasses import dataclass, field
from swarmory.policy import Refuse, World

ABOUT = "Your group may submit {checks} times in this run."


@dataclass(frozen=True)
class Params:
    checks: int
    maverick: str = ""
    k: int = 3


@dataclass
class State:
    used: Counter = field(default_factory=Counter)
    records: list = field(default_factory=list)   # commits of records, oldest first


def fold(s: State, ev, w: World) -> State:
    if ev["type"] == "submit":
        s.used[w.group(ev["by"]) or ev["by"]] += 1
    elif ev["type"] == "record":
        s.records.append(ev["commit"])
    return s


def react(p: Params, s: State, x, w: World) -> list:
    if x["type"] != "proposal" or x["verb"] != "submit":
        return []
    g = w.group(x["by"]) or x["by"]
    if s.used[g] >= p.checks:
        return [Refuse(f"{g} has used its {p.checks} checks")]
    recent = s.records[-p.k:]
    if x["by"] == p.maverick and recent and w.main_index(x["facts"]["base"]) >= w.main_index(recent[0]):
        return [Refuse(f"your submissions may not build on the last {p.k} records: start from "
                       f"{s.records[-p.k - 1][:7] if len(s.records) > p.k else 'the mission'}")]
    return []
```

`facts.base` is the newest commit on main that the submitted commit contains. Main only fast-forwards, so "contains
one of the last k records" is "its base is at or after the oldest of them". Caveat, true of every design: today's gate
refuses any commit that does not build on main's head, so the maverick can never land. The rule needs the gate to
land non-descendants by merging, a gate param, not a quota change.

---

## 2. Types, signatures, loading, ordering, replay

### 2.1 The one file a policy imports: `swarmory/policy.py`

```python
Event = dict      # {"seq", "at", "type", ...}: a line of log.jsonl
# The inputs react sees are events, plus two kinds the runtime makes and never logs:
#   {"type": "tick", "at": now}
#   {"type": "proposal", "verb", "by", "req", "facts", "at"}: a write verb asked for, before anything is logged

Duration = float  # a Params field annotated Duration is parsed from "90s", "20m", "4h"


@dataclass(frozen=True)
class Post:       # a message from the server; tags ride on the message event, for other policies to match
    to: str; text: str; quiet: bool = False; tags: dict = None

@dataclass(frozen=True)
class Append:     # an event of this policy's own, logged as "<policy>.<kind>", or a well-known type (2.3)
    kind: str; data: dict

@dataclass(frozen=True)
class Hold:       # members do not see event `seq` (a message, a record) until released or `until`
    seq: int; members: tuple; until: float = None

@dataclass(frozen=True)
class Release:
    seq: int; members: tuple

@dataclass(frozen=True)
class Refuse:     # only in answer to a proposal: the verb fails with `why`, nothing is logged
    why: str

@dataclass(frozen=True)
class Reply:      # only in answer to a proposal: what the verb returns
    data: dict; text: str

@dataclass(frozen=True)
class Check:      # a check job on `commit` in a clean worker, `overlay` files copied in from other commits first
    commit: str; run: str; minutes: float; overlay: tuple = (); private: bool = False; tag: str = ""

@dataclass(frozen=True)
class Move:       # compare-and-swap of a ref, fast-forward only; its result comes back as a `moved` event
    ref: str; to: str; expect: str

@dataclass(frozen=True)
class Restart:    # stop the member's worker; its next one starts a fresh session on a clone at `commit`
    member: str; commit: str

Effect = Post | Append | Hold | Release | Refuse | Reply | Check | Move | Restart


@dataclass(frozen=True)
class Param:  name: str; type: str; doc: str; required: bool = False    # type "commit" adds facts to the proposal

@dataclass(frozen=True)
class Verb:   name: str; doc: str; params: tuple = (); look: bool = False; action: str = "team"


class World:      # read-only, the core's fold: what every policy may look at
    start: float; agents: tuple; head: str; seed: str
    def group(self, member: str) -> str | None: ...
    def main_index(self, commit: str) -> int: ...          # its place in main's history, -1 if never on main
    def held(self, policy: str) -> list[tuple[int, tuple]]: ...
    def visible(self, member: str, seq: int) -> bool: ...  # a view that lists events filters with this


def rng(w: World, *keys) -> random.Random: ...           # seeded by the run's seed and keys: the only randomness


class Policy(Protocol):   # a module; every name but react is optional
    VERBS: tuple[Verb, ...]
    EXTENDS: dict[str, tuple[Param, ...]]   # extra params on another policy's verb, e.g. {"submit": (expect,)}
    OWNS: tuple[str, ...]                   # refs it may Move, e.g. ("refs/heads/main",)
    ABOUT: str                              # one line for the agents' prompt, formatted with Params
    Params: type                            # a frozen dataclass; none means the policy takes no keys
    State: type                             # a dataclass; none means state is None
    def fold(s, ev: Event, w: World): ...
    def react(p, s, x: Event, w: World) -> list[Effect]: ...
```

Facts on a proposal are what the core computes with git for each `commit` param, so policies never run git:

| Fact | Meaning |
|---|---|
| `full`, `tree` | the commit and its tree |
| `base` | the newest commit on main it contains |
| `changed` | paths that differ from the mission's commit (the gate's frozen check) |

### 2.2 Module map

| File | Owns | Today |
|---|---|---|
| `swarmory/policy.py` | the types above, `rng`, `Duration`, `simulate()` | new, ~150 lines |
| `control_plane/world.py` | `fold(world, ev)`: members, channels, board, messages, inboxes, marks, jobs, holds, main history | `Team.apply`, `Jobs.apply`, moved out unchanged plus holds |
| `control_plane/runtime.py` | the log and lock, `step(input)`, the effect interpreter, verb dispatch for policy verbs | `Team.append`, `Run.after`, `Triggers` wiring, the git half of `Gate` |
| `control_plane/load.py` | find, freeze, check and instantiate policies | `swarm.checked()` trigger and gate parsing |
| `swarmory/policies/gate.py` | submit, records, gate verbs; attempt, record events | `gate.Gate` minus git |
| `swarmory/policies/trigger.py` | one trigger instance | `swarm.Triggers`, `kind`, `describe` |
| `patterns/*/policies/*.py` | research mechanisms | new |
| `swarmory/metrics/*.py` | `fold` + `result(s) -> dict[str, float]` | `tools/compare.facts` |

Core stays the substrate: members, groups and their ref rules, channels, DMs, the board, pages, jobs, wait and
delivery. Those have long-polls, tokens and files, and their folds are pure already. Policies are the mechanisms on
top.

### 2.3 Well-known event types

A policy's own events are namespaced (`stall.asked`). A few types are a shared vocabulary that any policy may Append
and any may fold, with their schema in `policy.py`:

| Type | Written by | Fields |
|---|---|---|
| `submit` | runtime, when a submit proposal is not refused | by, req (all params, `expect` and `direction` included), facts |
| `attempt` | gate | by, group, job, commit, base, score, gap, landed, why, req |
| `record` | gate | id, by, group, commit, base, score, prior, credit |
| `reversal` | anyone | record, by |
| `moved`, `job`, `finish`, `hold`, `release`, `message`, `worker` | runtime, as effect results | with `cause`: the seq that led to it |

### 2.4 Loading and freezing

1. `read_team` collects `[[policy]]` entries in layer order: patterns, then the mission's team.toml, then the arm.
2. The client sends each policy's source with the start request. The server writes it to `runs/RUN/policies/NAME.py`
   and its sha256 to config.json. Agents reach the server only through verbs, so they cannot change it. The export
   carries the sources.
3. `load.py` parses the source's AST and refuses imports outside `swarmory.policy, dataclasses, collections,
   itertools, math, re, statistics, functools, typing`, and the names `open, eval, exec, time, random, __import__`.
   The refusal names the replacement (`x["at"]`, `rng`).
4. `Params(**keys)` is built at start; unknown or missing keys, and Duration text, fail the start (the boundary).
5. A verb name is owned by one policy; a second owner fails the start. `EXTENDS` adds params to an owned verb. A ref
   in `OWNS` is owned by one policy; the pre-receive hook refuses every agent push to an owned ref.
6. Each instance gets a name, `as` or `use`; two instances with one name fail the start.

### 2.5 One step, ordering and conflicts

```python
def step(self, x: Event) -> Reply | None:        # under the run's lock
    out = [(p, e) for p in self.policies for e in p.module.react(p.params, p.state, x, self.world)]
    ...
```

| Rule | Behavior |
|---|---|
| Order | Policies react in config order, each on the state before this input's effects |
| Refuse | Any refusal refuses the proposal. All reasons are joined in the error |
| Reply | Exactly one, from the verb's owner. Extenders may only Refuse |
| Hold | Holds stack per (policy, seq, member). A member sees the event when every policy holding it has released it |
| Move | Only the ref's owner. At most one per ref per step. Fast-forward compare-and-swap; the `moved` event says ok or why |
| Post, Append, Check, Restart | Carried out in policy order. Each resulting event carries `cause` and `by: policy` |
| Cascade | Each logged event is folded, then reacted to, depth first. Depth over 8 logs `policy.error` and stops the chain |
| Bad effect | Refuse outside a proposal, a Move without owning the ref, an exception in react: logged as `policy.error`, posted to the operator, and dropped. The run keeps going |

### 2.6 Replay, crashes, determinism

- Replay is fold only. `world.fold` and each policy's `fold` run over log.jsonl. React never runs on replay, because
  every effect it caused is already in the log as an event.
- A crash between an event and its effects loses the effects. On start the runtime re-runs `react` over events after
  the last `reacted` mark (logged every tick that had events) and skips any effect whose `(policy, cause, index)` is
  already in the log. That is exactly once, because react is deterministic.
- Tick reactions must be level-triggered: work out what is due from state, and mark it done with an Append (stall's
  `asked`). Ticks are not logged.
- Determinism: time is `x["at"]`; randomness is `rng(w, keys)`; no I/O is importable.

### 2.7 Offline: tests, simulation, metrics

```python
def simulate(log: list[Event], policies: list[tuple[module, Params]], config: dict) -> list[tuple[int, Effect]]:
    """Folds the log and calls react on each event and on ticks every 5 s between them: (cause seq, effect)."""
```

| Use | How |
|---|---|
| The one key test | For every export in a fixtures folder, `simulate` with the run's own policies and compare against the logged events that carry a `cause`. Any difference is nondeterminism or a lost effect |
| A researcher's own test | Ten hand-written events in, the expected effects out. Pure, no server |
| Counterfactual | `simulate` a real log with `stall.after = 10m`. Valid only up to the first effect that differs, since agents would have acted differently after it |
| Metrics | `swarmory/metrics/calibration.py`: fold `submit` (req.expect) and `attempt` (score) by job, `result` returns mean absolute error and a calibration slope. Same fold, no react |
| Experiments | Arms are layers, as in architecture.md option C. An arm's `[[policy]]` entries are part of the layer; the client tool starts runs, exports them, and runs metrics. Two runs pool in one arm only if their policy hashes match |

---

## 3. The ten mechanisms, experiments and metrics

| # | Mechanism | Where it lives | New policy code | Core change it needs once |
|---|---|---|---|---|
| 1 | Attempts visible or hidden | gate param `attempts = "visible" \| "hidden"`: gate Posts failed attempts, and `records` lists them, only if visible | 0 lines (a param) | none |
| 2a | Embargo to the conference | `embargo.py`, about 15 lines | Hold, Release | holds in world; `sees()`/`undelivered()` and every view filter by `w.visible` |
| 2b | Random delayed delivery | `delay.py`, about 25 lines | Hold with `until`, `rng`, a logged draw | the runtime releases holds whose `until` passed, on tick |
| 3 | Reset from the record commit | `reset.py`: operator verb `reset MEMBER`, or react to a stall, returns `Restart(m, w.head)` | about 15 lines | Restart: stop the worker, clone at commit, fresh session |
| 4 | Forecast before submit | `forecast.py`: `EXTENDS = {"submit": (Param("expect", "number", ...),)}`, may Refuse a submit with no expect. Logging is free: it rides in the `submit` event. Calibration is a metric | about 10 lines + metric | none |
| 5 | Stall trigger | `stall.py`, about 30 lines | Post, Append | gate writes `gap` on attempts |
| 6 | Dispute | `dispute.py`, about 50 lines | a verb, two Checks, `reversal` | Check `overlay`; gate folds `reversal` into its best |
| 7 | Hidden check paths, holdout re-grade | gate param `hidden = ["tests/hidden"]`: those paths live in the mission's private store, never in work.git, and each Check overlays them. `holdout.py`: on `record`, `Check(commit, p.run, private=True, tag="holdout")`; a metric reads the `finish` | about 10 lines | seed keeps hidden paths out of the repo; Check `private` (no member sees the job) |
| 8 | Quota, maverick | `quota.py`, about 30 lines | Refuse on proposal | `facts.base`; the gate must land non-descendants by merge for the maverick to ever land |
| 9 | Direction labels, per-direction bests | `directions.py`: EXTENDS submit with `direction`, Refuses labels outside `Params.labels`, adds look verb `bests` folding `attempt.req.direction` | about 25 lines | none |
| 10 | Groups, private channels, pages | core substrate, config as today | none | none |
| 10 | Triggers | `policies/trigger.py`, one instance per trigger | today's code returning effects | none |
| 10 | The gate | `policies/gate.py`: Refuse on submit facts, Check on `submit`, decide on `finish`, Move main, `record` on `moved` | today's decide, pure | Move as fast-forward CAS |
| | Experiments | client-side arms x missions x repeats; an arm is a layer including `[[policy]]` | none | none |
| | Metrics | `swarmory/metrics/*.py`, fold + result over an export | per metric | none |

The gate, as a policy, in outline:

```python
OWNS = ("refs/heads/main",)
VERBS = (Verb("submit", ..., (Param("commit", "commit", ..., True), Param("note", ...), Param("credit", "array", ...))),
         Verb("records", ..., look=True), Verb("gate", ..., action="operate"))

def react(p, s, x, w):
    match x["type"]:
        case "proposal" if x["verb"] == "submit":  return refusals(p, x["facts"], w) or [Reply(...)]
        case "submit":                             return [Check(x["facts"]["full"], p.run, p.minutes, hidden(p), tag=...),
                                                           Post("records", ..., quiet=True)]
        case "finish" if mine(x):                  return decide(p, s, x, w)    # Move, or an attempt and a Post
        case "moved" if mine(x):                   return landed(s, x) if x["ok"] else missed(s, x)
        case "push" if mission_landed(x):          return [] if p.baseline is not None else [Check(x["new"], ...)]
```

---

## 4. What moves and what gets deleted

| Today | After |
|---|---|
| `swarm.Triggers`, `kind`, `describe`, `EVENTS` | `policies/trigger.py`; `fire` returns `[Post, Append("fired")]` instead of appending |
| `swarm.checked()` trigger and gate parsing (~70 lines of hand checks) | deleted; `Params` dataclasses parsed by `load.py` |
| `swarm.facts()` prompt section | the groups and reads lines stay; gate and trigger lines become each policy's `ABOUT` |
| `gate.Gate.submit/decide/baseline/pushed/change` | `policies/gate.py`, pure. The git calls (`merge-base`, `diff`, `update-ref`) move to the runtime's facts and Move |
| `gate.install` (pre-receive hook) | stays; locks every owned ref, not "main if gated" |
| `Team.apply`, `Jobs.apply` | `world.fold`, unchanged in substance, plus `holds` and main history |
| `Team.fired`, `Team.held`, the `fired`/`held` cases | deleted; trigger state is the trigger policy's fold |
| `Team.after`, `Run.after`, `Jobs.decide` hook | deleted; `runtime.step` |
| `Jobs.records` | deleted; the gate's state |
| `verbs.py` submit, records, gate | the gate policy's VERBS. The VERBS table becomes core verbs plus the run's policies' verbs, so MCP lists tools per run |
| `cli.read_team` TABLES for trigger and gate; `with_patterns` gate-frozen special case | `[[policy]]` is a list like the others; concatenated in layer order |
| supervisor `run.triggers.tick(now)` | `run.step({"type": "tick", "at": now})` |
| `tools/compare.facts` | `swarmory/metrics/*.py` |

Net: Triggers, Gate's control flow, three hooks and the hand-written swarm parsing go. `runtime.py`, `load.py` and
`policy.py` arrive. Guess: roughly even in lines, with the mechanism code moving out of core.

---

## 5. Honest weaknesses

### An agent contributor who sees only the files it opened and copies the nearest example

- Helps: one import file (`policy.py`) holds every type a policy can use, and the nearest examples (trigger, gate,
  stall) are real policies of the same form. The AST check fails I/O at start with the replacement named.
- Hurts: event types are strings. A policy that folds `"records"` instead of `"record"` is a silent no-op. A load
  check that every type a policy matches is a well-known type or some loaded policy's `<name>.<kind>` catches typos,
  but only by scanning string literals, which is heuristic.
- Hurts: proposal vs event is a real concept to learn. An agent copying the gate will put a Refuse in an event branch,
  which only shows up live as a `policy.error`. The `simulate` test over a fixture export catches it before a run,
  if the agent runs it.
- Hurts: react must not mutate state, and nothing enforces it except the replay-diff test.
- Hurts: "remember that I did X" takes two places, an Append in react and a case in fold (stall's `asked`). Agents
  will forget the fold half and fire every tick. This is the price of replay without re-reacting.

### Ceremony for a 10-line mechanism

- A stateless policy is Params plus react: embargo is about 15 lines, quota about 30. That is cheap next to today,
  where any of these is a core change.
- A stateful one carries a fixed cost of about 8 lines (State dataclass, fold, the Append/fold pair). Next to a
  four-line `[[trigger]]`, a policy file is heavier; the built-in trigger keeps that case in TOML.

### Does the effect union stay closed?

Not on its own. The ten mechanisms needed nine effects, and three effects grew fields along the way (Check: overlay,
private, tag; Hold: until; Post: tags). There are also two more closed vocabularies that are easy to miss:

| Closed set | Today | Likely next pressure (guess) |
|---|---|---|
| Effects | 9 | Spawn (add an agent mid-run), SetBudget, Join (channel membership), Publish (a page) |
| Proposal facts | full, tree, base, changed | diff size, tests touched, lines of a file |
| Well-known events | submit, attempt, record, reversal | label, forecast result |

Each addition is a core edit. That is the design's point (the core reviews every new power over the world) and also
its cost: "without touching core" holds for mechanisms that recombine existing powers, not for ones that need a new
power. Guess: the union grows to 12 to 14 and then levels off, because the world's powers (talk, hide, check, move a
ref, restart) are few.

### Other

- Mechanism 2 leaks through git. Holds hide announcements and records, but main moved, and `git pull` shows it. A
  true embargo needs per-group mains, a gate param plus a conference merge, which is the largest change in the table.
- Policy verbs make the MCP tool list per run; today it is static.
- Every react runs under the run's lock. A slow policy (scanning all attempts every tick) slows the whole run.
- Counterfactual simulation is valid only to the first divergence.
- Two policies coupled through event names (stall reads the gate's `gap`) are coupled by convention, not by import.

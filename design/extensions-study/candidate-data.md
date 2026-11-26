# Candidate: DATA ONLY

Goal restated. Researchers (and agents) add swarm mechanisms to swarmory without touching core, while runs stay
replayable from log.jsonl, comparable across arms, and closed to agents. This candidate says: no user code ever runs in
the server. A mechanism is a TOML layer. Core interprets it with a fixed set of primitives.

Read for this sketch: brief.md, research2/architecture.md, team.py (append/apply, addressed, news, wait/next),
swarm.py (checked, Triggers, facts), gate.py, jobs.py (apply, records), verbs.py (Verb, VERBS), runs.py (Run),
supervisor.py (tick, do), worker/check.py, cli.py (read_team, with_patterns, start_run), seed.py, the four patterns.
Nothing here was run. Line counts are estimates.

## 0. The primitives

Five kinds of rule table, three kinds of value inside them, one evaluation contract.

| Primitive | TOML table | What it is | Today's nearest thing |
|---|---|---|---|
| On | `[[on]]` | after an event, on a clock, or on a tick: a condition, then effects | `[[trigger]]`, `Triggers.event/tick` |
| Refuse | `[[refuse]]` | before a verb: a condition, then a refusal with a reason | hard-coded checks in `Gate.submit` |
| See | `[[see]]` | whether and when a viewer sees an item (a message, attempt, record, checked) | `Team.addressed`, `hidden` |
| Field | `[[field]]` | an extra parameter on a core verb, stored on the event it makes | none |
| Verb | `[[verb]]` | a new verb whose only behavior is to check its params and append an event of its name | none |

Values used inside rules:

| Value | Shape | Evaluates to |
|---|---|---|
| Query | `{ from, where, order, distinct, n }` | rows of a folded table (attempt, record, message, member, job, or a declared verb's events) |
| Cond | `{ "path" = test, count = {...}, quiet = {...}, descends = {...}, not = {...}, any = [...] }` | bool. Tables are AND. |
| Template | `"text {event.by} {near.0.score}"` | a string; every `{path}` is checked against the schema when the run starts |

Effects (closed list): `post`, `check`, `restart`, `reverse`. Nothing else writes.

Evaluation contract, which is what makes replay and comparability free:

1. Rules run only live, never on replay. Every outcome is an event in the log: `fired` (with the values its `let`
   queries bound), `refused`, `cohort`, `release`, `checked`, `reversed`, `restart`. Replay folds those events and
   evaluates nothing.
2. The merged layer is frozen into config.json at start. No agent verb writes it. The export's config.json is the whole
   mechanism, so two arms differ by a TOML diff the report can print.
3. Randomness is drawn from `hash(run_id, rule_id, member_or_item)` and the draw is logged.

## 1. Usage first

A layer is a folder: `team.toml`, optional `how-we-work.md`, optional `skills/`. The pattern's `swarm.toml` is gone.
Stack order is the architecture plan's: core's `base.toml`, then patterns, then the mission's `team.toml`, then the
arm. Lists concatenate. A table with an `id` replaces the same id from an earlier layer. That one rule replaces the
three special cases in `with_patterns`.

Core ships `base.toml`, the rules the gate enforces today, now written as data so a layer can see and override them:

```toml
# swarmory/control_plane/base.toml
[[refuse]]
id = "builds-on-main"
verb = "submit"
when = { not = { descends = { commit = "{req.commit}", of = "main" } } }
say = "{req.commit7} does not build on main ({main7}): `git pull` (it rebases) and submit again"

[[refuse]]
id = "frozen"
verb = "submit"
when = { changes = { commit = "{req.commit}", paths = "{gate.frozen}" } }
say = "{req.commit7} changes frozen files: {changed}. Put them back (`git checkout {seed7} -- PATH`)"

[[on]]
id = "record-news"
on = "record"
do = [{ post = { to = "records", about = "{event.id}", text = "@{event.by} record {event.id}: {event.commit7} is main now, score {event.score} (was {event.prior}). {event.note}" } }]
```

### Mechanism 2a. Embargo

`skills/swarmory/patterns/embargo/team.toml`

```toml
# Embargo: a group lands on its own main and sees other groups' records only when the conference opens.

[gate]
main = "{group}/main"        # each group's records land on its own ref; git reads hide other groups' refs

[[channel]]
id = "conference"
about = "Every 30 minutes the groups' records since the last conference are opened to all."

[[on]]
id = "conference"
every = "30m"
first = "30m"
let.opened = { from = "record", where = { at = { after = "last:conference" } }, order = "newest" }
do = [{ post = { to = "conference", text = "{groups} The conference is open. Records now visible to every group: {opened.lines}" } }]
tell = "Other groups' records reach you only when the conference opens, every 30 minutes."

[[see]]
id = "embargo"
what = "record"              # the record row, `swarmory records`, news, and every message whose `about` is the record
when = { "viewer.group" = { ne = "{item.group}" } }
until = { next = "conference" }
```

### Mechanism 2b. Random delayed delivery to half the agents

`skills/swarmory/patterns/late-news/team.toml`

```toml
# Late news: half the agents, drawn once per run, learn of each record 5 to 20 minutes late. For causal measurement.
# No `tell`: the agents are not told.

[[see]]
id = "late-news"
what = "record"
who = { sample = 0.5 }                 # drawn at start, logged as one `cohort` event per agent
delay = { uniform = ["5m", "20m"] }    # drawn per record and viewer, logged on the record as `later`
```

What this delays: the #records post, `swarmory records`, and the record line in a turn's news. What it cannot delay:
`git pull` shows main moved, and the gate's `builds-on-main` refusal names main's new head. Section 5 has the details.

### Mechanism 5. Stall trigger

`skills/swarmory/patterns/stall/team.toml`

```toml
# Stall: when no record lands for 20 minutes, the two closest misses from different groups are asked to merge.

[[on]]
id = "stall"
tick = true
gap = "20m"
let.near = { from = "attempt", where = { landed = false, at = { after = "last:record" } }, order = "best", distinct = "group", n = 2 }
when = { quiet = { since = "record", for = "20m" }, "near.count" = { ge = 2 } }
do = [{ post = { to = "general", text = "@{near.0.by} @{near.1.by} No record for 20 minutes. {near.0.commit7} ({near.0.score}, {near.0.group}) and {near.1.commit7} ({near.1.score}, {near.1.group}) came closest. Merge them into one submission." } }]
tell = "When no record lands for 20 minutes, the server asks the two closest misses from different groups to merge."
```

`order = "best"` reads `gate.better`. `last:record` is the newest record's `at`, or the run's start.

### Mechanism 6. Dispute

`skills/swarmory/patterns/dispute/team.toml`

```toml
# Dispute: an agent challenges a record with a test. The test runs against the mission's hidden reference and the
# record's commit. If the reference passes and the record fails, the record is reversed in front of everyone.

[gate]
hidden = ["reference/"]      # withheld from the seed, added to a check's input only where a case asks for it

[[verb]]
name = "dispute"
doc = "Challenges a record with a test you committed. The test runs on the reference and on the record; if the reference passes and the record fails, the record is reversed. The result comes in #records."
params = [
  { name = "record", type = "string", required = true, doc = "the record, like r3" },
  { name = "commit", type = "string", required = true, doc = "your commit with the test; `swarmory dispute` pushes HEAD and sends it" },
  { name = "test", type = "string", required = true, doc = "the test's path in that commit" },
]

[[refuse]]
id = "one-dispute-each"
verb = "dispute"
when = { count = { query = { from = "dispute", where = { by = "{caller.id}", record = "{req.record}" } }, ge = 1 } }
say = "you have disputed {req.record} already"

[[on]]
id = "dispute-run"
on = "dispute"
let.rec = { from = "record", where = { id = "{event.record}" }, n = 1 }
do = [{ check = { tag = "dispute", run = "python -m pytest -q {event.test}", overlay = { commit = "{event.commit}", path = "{event.test}" }, cases = { reference = { commit = "{rec.0.commit}", hidden = "reference/", into = "solution/" }, record = { commit = "{rec.0.commit}" } } } }]

[[on]]
id = "dispute-upheld"
on = "checked"
when = { tag = "dispute", "results.reference.ok" = true, "results.record.ok" = false }
do = [
  { reverse = "{cause.record}" },
  { post = { to = "records", about = "{cause.record}", text = "@all {cause.by}'s test {cause.test} reversed {cause.record}: the reference passes it and the record fails it. Main is {main7}; the score to beat is {best}." } },
]

[[on]]
id = "dispute-rejected"
on = "checked"
when = { tag = "dispute", not = { "results.reference.ok" = true, "results.record.ok" = false } }
do = [{ post = { to = "records", text = "@{cause.by} your dispute of {cause.record} did not stand: reference {results.reference.status}, record {results.record.status}." } }]
```

The verb's `doc` reaches agents as its tool description, so the verb needs no `tell`.

`{event.test}` is agent-supplied. Core shell-quotes every template value it puts into `run`.

### Mechanism 8. Check quota per group, and a maverick

`skills/swarmory/patterns/quota/team.toml`

```toml
[[refuse]]
id = "group-quota"
verb = "submit"
let.used = { from = "attempt", where = { group = "{caller.group}" } }
when = { "used.count" = { ge = 12 } }
say = "your group has used its 12 checks"
tell = "Each group may submit 12 checks in the run."
```

`skills/swarmory/patterns/maverick/team.toml`

```toml
[[agent]]
name = "maverick"
role = "The maverick. Your submissions may not build on the last 3 records. Find a different route."

[[refuse]]
id = "maverick-route"
verb = "submit"
let.recent = { from = "record", order = "newest", n = 3 }
when = { "caller.name" = "maverick", descends = { commit = "{req.commit}", of = "recent" } }
say = "your submission builds on {recent.ids}: the maverick may not"

[[refuse]]                      # replaces base.toml's: the maverick is exempt from building on main
id = "builds-on-main"
verb = "submit"
when = { "caller.name" = { ne = "maverick" }, not = { descends = { commit = "{req.commit}", of = "main" } } }
say = "{req.commit7} does not build on main ({main7}): `git pull` (it rebases) and submit again"

[gate]
land = { maverick = "replace" }  # a maverick record moves main to its commit even though it does not descend from main
```

The second refuse shows the cost of the shape. The maverick layer has to know `base.toml` has a rule named
`builds-on-main` and copy it whole to add one clause.

## 2. Core types, signatures, module map, loading and replay

The data shape first. A run's mechanism is one `Mechanism` value: five tuples of rule records, parsed once from the
merged TOML and checked against `SCHEMA`, a table from event type to field types. Every rule kind is a frozen
dataclass. Every condition and effect is a member of a closed union, so the evaluator is one `match` per union and a
missing case is a type error, not a silent no-op.

```python
# swarmory/control_plane/rules.py  -- types, parsing, evaluation. No I/O.
from dataclasses import dataclass
from typing import Literal

Path = str                         # "event.record", "caller.group", "near.0.score"
Seconds = float

SCHEMA: dict[str, dict[str, type]] = {...}   # event type -> fields; [[field]] and [[verb]] extend it per run

@dataclass(frozen=True)
class Test:                        # one comparison on one value
    op: Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "after", "set"]
    value: object                  # a literal or a Template

@dataclass(frozen=True)
class Query:
    source: str                    # attempt | record | message | member | job | checked | a declared verb's event
    where: tuple[tuple[Path, Test], ...] = ()
    order: str | None = None       # a field, "-field", "newest", "best" (gate.better)
    distinct: Path | None = None
    n: int | None = None

@dataclass(frozen=True)
class Field:      path: Path; test: Test
@dataclass(frozen=True)
class Count:      query: Query | str; test: Test
@dataclass(frozen=True)
class Quiet:      since: str; seconds: Seconds                       # no `since` event for that long
@dataclass(frozen=True)
class Descends:   commit: str; of: str                               # "main", or a let name of commits (git)
@dataclass(frozen=True)
class Changes:    commit: str; paths: str                            # git diff from the pinned seed
@dataclass(frozen=True)
class Sample:     p: float                                           # See.who only
@dataclass(frozen=True)
class All:        conds: tuple["Cond", ...]
@dataclass(frozen=True)
class AnyOf:      conds: tuple["Cond", ...]
@dataclass(frozen=True)
class Not:        cond: "Cond"
Cond = Field | Count | Quiet | Descends | Changes | Sample | All | AnyOf | Not

@dataclass(frozen=True)
class Post:       to: str; text: str; about: str | None = None
@dataclass(frozen=True)
class Case:       commit: str; hidden: str | None = None; into: str | None = None
@dataclass(frozen=True)
class Check:      tag: str; run: str; cases: dict[str, Case]; overlay: tuple[str, str] | None = None
@dataclass(frozen=True)
class Restart:    who: str; at: str                                  # a member or group; a commit
@dataclass(frozen=True)
class Reverse:    record: str
Effect = Post | Check | Restart | Reverse

@dataclass(frozen=True)
class Every:      seconds: Seconds; first: Seconds
@dataclass(frozen=True)
class On:         id: str; source: str | Every | Literal["tick"]; let: dict[str, Query]; when: Cond
                  do: tuple[Effect, ...]; gap: Seconds = 0; tell: str | None = None
@dataclass(frozen=True)
class Refuse:     id: str; verb: str; let: dict[str, Query]; when: Cond; say: str; tell: str | None = None
@dataclass(frozen=True)
class Until:      next: str                                          # the next firing of an [[on]] id
@dataclass(frozen=True)
class Delay:      low: Seconds; high: Seconds
@dataclass(frozen=True)
class See:        id: str; what: str; who: Cond | None; when: Cond | None
                  until: Until | None = None; delay: Delay | None = None; tell: str | None = None
@dataclass(frozen=True)
class Param:      name: str; type: str; doc: str; required: bool = False; enum: tuple = ()
@dataclass(frozen=True)
class FieldRule:  verb: str; param: Param                            # [[field]]
@dataclass(frozen=True)
class VerbRule:   name: str; doc: str; params: tuple[Param, ...]     # [[verb]]

@dataclass(frozen=True)
class Mechanism:
    on: tuple[On, ...]; refuse: tuple[Refuse, ...]; see: tuple[See, ...]
    fields: tuple[FieldRule, ...]; verbs: tuple[VerbRule, ...]

def compile(swarm: dict, members: list[dict]) -> Mechanism: ...      # ValueError naming the table, id and path
def render(t: str, scope: "Scope", quote: bool = False) -> str: ...
def rows(q: Query, state: "State", scope: "Scope") -> list[dict]: ...
def holds(c: Cond, state: "State", scope: "Scope") -> bool: ...

# swarmory/control_plane/layer.py  -- client and server both import it. Pure.
def read(path: "pathlib.Path") -> dict: ...                         # one team.toml, tables checked by name
def merge(layers: list[dict]) -> dict: ...                           # lists concat; same id replaces; scalars: later wins
def stack(mission: "pathlib.Path", patterns: list["pathlib.Path"], arm: dict | None) -> dict: ...

# swarmory/control_plane/engine.py  -- the only place rules meet the run. Runs under the team's lock.
class Engine:
    def __init__(self, run, mech: Mechanism): ...
    def refused(self, verb: str, who: str, req: dict) -> str | None: ...   # before any verb; logs `refused`
    def after(self, ev: dict) -> None: ...                                  # Team.after: [[on]] with `on`
    def tick(self, now: float) -> None: ...                                 # every/tick rules, due releases
    def recipients(self, msg: dict, addressed: list[str]) -> tuple[list[str], dict[str, float]]: ...  # now, later
    def visible(self, viewer: str, item: dict) -> bool: ...                 # records, news, checked rows
    def facts(self, member: dict) -> list[str]: ...                         # each rule's `tell` that reaches it
```

Module map.

| Module | Owns | Size |
|---|---|---|
| `control_plane/layer.py` | read, merge, stack (moved out of cli.py) | ~110 |
| `control_plane/rules.py` | types, `SCHEMA`, compile, render, rows, holds | ~280 |
| `control_plane/engine.py` | Engine: refuse, on, see, effects, tell | ~220 |
| `control_plane/base.toml` | the gate's own rules as data | ~25 |
| `team.py` | folds `fired`, `refused`, `cohort`, `release`, `reversed`; `addressed` asks `Engine.recipients` | +40 / -25 |
| `gate.py` | `decide` appends `attempt` for every decided check; `land`, `main` template, `hidden`; ancestry and frozen checks leave for base.toml | +60 / -40 |
| `verbs.py`, `server.py`, `cli.py mcp` | `refused()` before every verb; per-run verb listing so `[[verb]]` and `[[field]]` reach CLI and MCP | +45 |
| `supervisor.py`, `worker/agent.py` | `restart` at a commit with a fresh session | +35 |
| `seed.py`, `server.py /job/input` | hidden paths, overlay, per-case inputs | +40 |

How the server loads and replays.

1. The client calls `layer.stack(mission, patterns, arm)`. The merged dict goes in the start request's `swarm`.
2. `new_run` calls `rules.compile(base + swarm, members)`. A bad path, a template that names a field `SCHEMA` lacks, or
   an unknown table fails the start with the table, id and path. config.json keeps the merged source dict, not the
   compiled value, plus the swarmory commit that interpreted it.
3. `Run.__init__` compiles again from config.json and builds `Engine(run, mech)`. `Team` replays log.jsonl. The fold
   applies the engine's own events like any other. The engine holds no state of its own. It reads Team's and Jobs'
   folded tables, as `Triggers` reads `team.fired` and `team.held` today.
4. Live: `server.verb` calls `engine.refused` before the verb. `Team.append` calls `engine.after`. The supervisor's
   tick calls `engine.tick`. `Team.addressed` and the read verbs ask `engine.recipients` and `engine.visible`.
5. Cascades: an effect's event can match `[[on]]` (dispute needs `checked`). Each event carries `cause`, and a rule
   never fires on an event whose cause chain already holds a firing of that rule.

## 3. Mechanisms onto the design

"Core lines" means new core needed beyond the base engine (~610 lines for layer, rules and engine).

| # | Mechanism | Layer tables | Primitives used | Core lines |
|---|---|---|---|---|
| 1 | Attempts visible or hidden | `[[see]] what = "attempt"`, `when = { "viewer.id" = { ne = "{item.by}" } }` | See on pull reads | 0 |
| 2a | Embargo | `[gate] main`, `[[on]] conference`, `[[see]] until` | See.until, per-group gate ref, ref hiding on git reads | ~60 |
| 2b | Random delay to half | `[[see]] who = sample, delay = uniform` | Sample, Delay, `release` fold, tick | ~40 |
| 3 | Reset from the record commit | `[[on]] on = "record"`, `do = [{ restart = { who = "others", at = "{event.commit}" } }]` | Restart effect | ~35 |
| 4 | Forecast before submit | `[[field]] verb = "submit"`, `forecast` number, required | Field stored on job and attempt | ~20 |
| 5 | Stall trigger | `[[on]] tick`, `let`, `quiet` | Query (order best, distinct), Quiet | 0 |
| 6 | Dispute | `[[verb]]`, `[[refuse]]`, two `[[on]]` on `checked` | declared verb, Check cases and overlay, Reverse, Not | ~110 |
| 7 | Hidden check paths, holdout re-grade | `[gate] hidden`, `[[on]] on = "record"` check tag holdout, `[[see]] what = "checked"` operator only | Check, See | ~45 |
| 8 | Group quota, maverick | `[[refuse]]` with count; `[[refuse]]` with descends; `[gate] land` | Count, Descends, land replace | ~40 |
| 9 | Direction labels, per-direction bests | `[[field]] direction` enum; `records` verb gains `by = PARAM` | Field, group-by on records | ~20 |
| 10 | Groups, channels, triggers, pages, gate | groups, `[[channel]]`, `[[page]]` stay data; `[[trigger]]` becomes `[[on]]`; gate's checks move to base.toml | all | negative (see section 4) |
| E | Experiments | client `experiments/*.toml`: missions x arms x repeats, arm = a layer (architecture.md 5.2) | `layer.stack` with the arm on top | 0 server; tools/experiment.py ~80 |
| M | Metrics | per-run rows via `rules.rows` over an export; arithmetic and cross-run stats (best_of, SE, calibration error) in Python, client side | Query reused off-server | 0 server; compare.py ~60 |

Total. About 610 base plus about 370 per mechanism, so about 980 core lines added, against about 400 deleted.
Five of the ten mechanisms (2, 3, 6, 7, 8) could only become data after core grew.

## 4. What today's code loses or merges

| Today | Fate |
|---|---|
| `swarm.py` (248 lines): `EVENTS`, `kind`, `describe`, `Triggers`, `checked`, `facts` | deleted. Checking moves to `rules.compile`. Firing moves to `Engine`. `facts` becomes each rule's `tell`. `describe` strings become templates. |
| `[[trigger]]` (`every`/`on`/`gap`/`to`/`text`) | `[[on]]` with a `post` effect. The four patterns are rewritten in place. |
| `Team.fired`, `Team.held`, their apply branches | `fired` stays as an event. `held` goes: a gap-held event is a `fired` the tick releases. |
| `cli.read_team(need_agents=...)`, `pattern_folder`, `with_patterns` and its three special rules | `layer.read`, `layer.merge` (lists concat, ids replace) |
| pattern `swarm.toml` | `team.toml`. `peers/swarm.toml` (one comment) is deleted. |
| `Gate.submit` ancestry and frozen checks | `base.toml` refuse rules. `Gate.submit` keeps provenance, nonce and queueing. |
| `Gate.decide` posting only `why` in chat | an `attempt` event for every decided check, `landed` and `why` in it |
| `record` event, `Jobs.records` | `attempt` with `landed`; `record` is a Query over it |
| `verbs.records` returning everything | rows pass `engine.visible` |
| MCP start's "`swarm` replaces team.toml's" | the arm is the top layer |
| static `VERBS` as the only CLI and MCP source | `VERBS` plus the run's declared verbs and fields, served per run |

## 5. Honest weaknesses

**The ceiling is the point and the problem.** Five of ten mechanisms forced a core change before they could be data.
Each added a predicate or effect: `until`, `sample`, `delay`, `restart`, `check` cases, `overlay`, `reverse`, `not`,
`descends`, `changes`, `land`. The next idea (votes, an auction for checks, paying tokens for hints) needs counters or
arithmetic. Then the language grows toward an expression language, or the researcher files a core PR. A data-only
design moves the extension point from "write a handler" to "argue for a predicate". For research, where the novel
mechanism is the experiment, that is slower than pi's model. Hold one line hard: no arithmetic and no user functions
in the server. Arithmetic lives in client-side metrics.

**An agent contributor who copies the nearest example.** Variants copy well: change 12 to 20, 20m to 10m. New
mechanisms do not. Three traps show in the files above.

1. The maverick layer must override `builds-on-main` by id, so it must know `base.toml` exists. A contributor who
   opened only `quota/team.toml` will write the maverick refuse rule, see it never matter, and not know why.
2. Operators like `order = "best"`, `last:record` and `until.next` carry meaning the file does not show.
3. A misspelled path fails only because `compile` checks every path against `SCHEMA`. That check carries the whole
   design. Without it, a typo is a rule that never fires.

Mitigation. Add `swarmory rules MISSION --pattern X --arm Y`, which prints the merged and compiled rule set, base
included, in the order the server applies it. An agent then reads the effective program instead of guessing it.

**Hidden coupling.**

1. See governs the log, not git. Embargo needs per-group gate refs and per-member ref hiding on git reads
   (`uploadpack.hideRefs` set per request in `server.git`). The random delay cannot hide git at all. `git pull` shows
   main moved, and the `builds-on-main` refusal names main's new head. With one shared main the delay measures the
   announcement, not the knowledge. Measuring the knowledge needs per-member lagged refs, a large core change that
   this candidate does not propose.
2. See finds a record's messages through `about`. Any core post that mentions a record without `about` leaks it past
   the embargo. Nothing enforces this except review.
3. The maverick conflicts with the gate's model of one linear main. `land = "replace"` rewinds everyone else's base.
   The layer cannot express that consequence. It is core semantics.
4. Agent-supplied values flow into shell commands through `run` templates. Core must quote them. A layer author
   cannot see that this happens.
5. Refuse rules are first-refusal-wins in merged order. `[[on]]` rules cascade through effect events under a cycle
   guard. Both orders are implicit in the stack.
6. `fired` logs the values its `let` bound. Metrics recomputed from queries after an evaluator fix can then disagree
   with what agents saw. The logged values win, and a metric must read them, not re-query.

**Schema growth per mechanism.** `SCHEMA` gains an entry per declared verb and field, which is cheap. Each new
predicate or effect adds a union member, a parser branch, an evaluator case, a validation case and a doc line. That is
about 30 to 110 lines each, and every run's interpreter changes. Old exports stay readable, because replay evaluates
nothing. Old configs stay loadable only if no predicate's meaning changes. That is a compatibility promise the
project's no-backwards-compatibility stance does not want to make. Pin the interpreter commit in config.json and
accept that.

**What the shape buys, stated as plainly.** Agents cannot change a mechanism, because no code path reads one after
start. Replay is exact, because nothing is re-evaluated. Arms are diffable as data, so a report can print the
treatment. No sandbox is needed for extensions in the server. The cost is a core of about 1,000 lines that every new
idea must extend.

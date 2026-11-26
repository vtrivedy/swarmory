# Candidate: pi-style extensions

Goal, restated. swarmory needs one clear way to carry swarm research mechanisms (embargo, stall trigger, dispute,
quota and the rest of the test set) without the core growing a branch per mechanism, and the setup has to stay small.

This candidate's answer. A mechanism is one Python file with one function, `extend(run)`. The file folds the run's
log into its own state, reacts to five hooks, registers verbs, and remembers things only by appending events.
Today's triggers, pages, groups split and gate are rewritten as four such files. The core keeps the log, the fold of
the team, git, jobs and the check worker, the supervisor, verb dispatch and the loader.

Nothing here was run. Line counts of today's files are measured with `wc -l`. Sizes of new code are estimates.

| pi | swarmory, this design | Difference |
|---|---|---|
| `export default (pi) => {}` | `def extend(run): ...` | same |
| `pi.on(event, handler)`, about 60 events | `run.on(hook, handler)`, 5 hooks | closed set, checked at load |
| `pi.registerTool`, `registerCommand` | `run.verb(...)`, into the run's verb table | one call gives the CLI command and the MCP tool |
| `pi.appendEntry` into the session JSONL | `run.append(kind, ...)` into `log.jsonl` | the only way to persist |
| rebuild state from the branch on `session_start` | `run.fold(apply)`, called for every event on replay and live | replay is the core's job, not the extension's |
| `/reload`, pi writes its own extensions | none | a run loads its extensions once, by hash |
| runs in the pi process with its permissions | runs in the control-plane server with its permissions | same trust, larger blast radius (section 5) |

## 1. Usage

A pattern folder gains `extensions/`. Everything else is as today.

```
skills/swarmory/patterns/pressure/
  swarm.toml            options, one table per extension
  how-we-work.md        prose for the agents, unchanged
  extensions/
    embargo.py  stall.py  dispute.py  quota.py
```

```toml
# skills/swarmory/patterns/pressure/swarm.toml
[gate]                 # the mission brings the check; this adds one key
off_main = "score"     # a submission that does not build on main is checked and scored, and does not land

[embargo]
every = "30m"
delay = "10m"
share = 0.5

[stall]
after = "20m"

[dispute]

[quota]
checks = 20
maverick = "ada"
k = 2
```

The rule that replaces `TABLES` in `cli.py`: a top-level table named `X` is the options of the extension `X`, and
its presence loads `X`. `[[agent]]` and `[[channel]]` stay the core's. `[gate]`, `[[trigger]]`, `[[page]]` and
`[groups]` keep their names, so today's `team.toml` files load unchanged.

An arm sets the same tables, and a later layer wins per key (the merge rule of `research2/architecture.md`).

```toml
[arms.late]
patterns = ["pressure"]
[arms.on-time]
patterns = ["pressure"]
embargo = { share = 0 }
```

### Mechanism 2: `extensions/embargo.py`

```python
"""Embargo: a record's announcement and its row in `swarmory records` reach the other groups only when the next
conference opens. And, to measure what an announcement causes, a share of the agents get each one late by a random
delay.

    [embargo]
    every = "30m"    # the conference opens this often; leave out for no embargo
    delay = "10m"    # the longest a late announcement waits; leave out for no delay
    share = 0.5      # the share of agents who get announcements late

Appends: embargo.late {members}. Holds and releases are the core's `held` field and `release` event.
Reads:   gate.attempt.
Does not hide the commit: every group builds on one main, and `git pull` shows it."""
from swarmory.extend import seconds


def extend(run):
    o = run.options
    every = seconds(o["every"]) if o.get("every") else None
    most = seconds(o["delay"]) if o.get("delay") else 0
    agents = sorted(x for x, m in run.members.items() if m["kind"] == "agent")
    late = set(run.random("late").sample(agents, round(len(agents) * o.get("share", 0.5)))) if most else set()
    start = run.config["created"]
    attempts, waiting, logged = {}, {}, []  # attempt id -> event; seq -> (held event, who still waits); embargo.late

    def apply(ev):
        if ev["type"] == "gate.attempt":
            attempts[ev["id"]] = ev
        if "embargo" in ev.get("held", {}):
            waiting[ev["seq"]] = (ev, set(ev["held"]["embargo"]))
        elif ev["type"] == "release" and ev["by"] == "embargo":
            waiting[ev["of"]][1].difference_update(ev["members"])
        elif ev["type"] == "embargo.late":
            logged.append(ev)

    def record(ev):
        """The landed attempt that `ev` is, or that the message `ev` announces, else None."""
        a = ev if ev["type"] == "gate.attempt" else \
            attempts.get((ev.get("about") or {}).get("attempt")) if ev["type"] == "message" else None
        return a if a and a["landed"] else None

    def when(ev, x):
        """When member x may see `ev`: at once, at the next conference, and later still if x is in the late share."""
        a, at = record(ev), ev["at"]
        if x == a["by"]:
            return at
        if every and run.members[x].get("group") != a["group"]:
            at = start + every * ((at - start) // every + 1)
        if x in late:
            at += run.random(a["id"], x).uniform(0, most)
        return at

    def deliver(ev):
        return [x for x in agents if when(ev, x) > ev["at"]] if record(ev) else ()

    def tick(now):
        if most and not logged:
            run.append("late", members=sorted(late))
        for seq, (ev, members) in waiting.items():
            due = [x for x in members if when(ev, x) <= now]
            if due:
                run.release(seq, due)

    run.fold(apply)
    run.on("deliver", deliver)
    run.on("tick", tick)
    run.on("prompt", lambda m: f"Another group's record reaches you when the conference opens, every "
                               f"{every / 60:g} minutes." if every and m.get("group") else None)
```

The release time is a pure function of the held event and the run's random seed, so the file keeps no timer. A
restarted server folds the held events back into `waiting` and the next tick releases what is due. The analysis
reads the delay of each delivery as `release.at - message.at`, and the late share from `embargo.late`.

### Mechanism 5: `extensions/stall.py`

```python
"""Stall: when no record has landed for `after`, the server posts the two nearest misses since the last record,
from different groups, and asks for a merge. Once per stall.

    [stall]
    after = "20m"
    to = "general"

Appends: nothing of its own. Its post carries about = {"stall": <when the last record landed>}.
Reads:   gate.attempt."""
from swarmory.extend import seconds


def extend(run):
    after, to = seconds(run.options.get("after", "20m")), run.options.get("to", "general")
    state = {"last": run.config["created"], "said": None, "misses": []}

    def apply(ev):
        if ev["type"] == "gate.attempt" and ev["landed"]:
            state.update(last=ev["at"], misses=[])
        elif ev["type"] == "gate.attempt" and ev["score"] is not None and ev["prior"] is not None:
            state["misses"].append(ev)
        elif ev["type"] == "message" and "stall" in (ev.get("about") or {}):
            state["said"] = ev["about"]["stall"]

    def tick(now):
        if now - state["last"] < after or state["said"] == state["last"]:
            return
        nearest = {}  # one miss per group (or per agent without a group), the nearest to main's score
        for a in sorted(state["misses"], key=lambda a: abs(a["score"] - a["prior"])):
            nearest.setdefault(a["group"] or a["by"], a)
        pair = list(nearest.values())[:2]
        if len(pair) == 2:
            lines = "\n".join(f"- {a['id']} by {a['by']}: score {a['score']:g} at {a['commit'][:7]}. {a['note'] or ''}"
                              for a in pair)
            run.post(to, f"@all No record for {after / 60:g} minutes. The two nearest misses:\n{lines}\n"
                         f"One of you: `git fetch`, merge both commits onto main, and submit the result.",
                     about={"stall": state["last"]})

    run.fold(apply)
    run.on("tick", tick)
```

The post is its own marker. One append is atomic, so a crash cannot post twice or mark without posting.

### Mechanism 6: `extensions/dispute.py`

```python
"""Dispute: an agent challenges a record with a test, a file in a commit it pushed. A clean check worker runs
`sh TEST` on the mission as it started and on the record's commit. If the test passes on the first and fails on the
second, the record is reversed, and #records says so to everyone.

    [dispute]
    minutes = 10     # the longest one run of the test may take
    each = 3         # the disputes one member may open

Verb:    swarmory dispute RECORD --test PATH     (the CLI pushes HEAD and sends it as commit)
Appends: dispute.open {id, by, attempt, test, commit, jobs}, dispute.closed {id, upheld, why, reverses?}
Reads:   gate.attempt, finish. The gate folds any event that carries `reverses`."""
import shlex

from swarmory.extend import Param, Refuse


def extend(run):
    if "gate" not in run.config["extensions"]:
        raise ValueError("[dispute] needs a [gate]: it disputes the gate's records")
    minutes, each = run.options.get("minutes", 10), run.options.get("each", 3)
    attempts, disputes, sides = {}, {}, {}  # attempt id -> event; dispute id -> dispute; job id -> (dispute, side)

    def apply(ev):
        t = ev["type"]
        if t == "gate.attempt":
            attempts[ev["id"]] = ev
        elif t == "dispute.open":
            disputes[ev["id"]] = {**ev, "passed": {}, "closed": False}
            sides.update({job: (ev["id"], side) for side, job in ev["jobs"].items()})
        elif t == "finish" and ev["id"] in sides:
            d, side = sides[ev["id"]]
            disputes[d]["passed"][side] = ev["status"] == "done"
        elif t == "dispute.closed":
            disputes[ev["id"]]["closed"] = True

    def dispute(who, req):
        a = attempts.get(req["record"])
        if not a or not a["landed"]:
            raise Refuse(f"{req['record']} is not a record: `swarmory records` lists them")
        mine = [d for d in disputes.values() if d["by"] == who]
        for d in mine:
            if d["attempt"] == a["id"]:  # asked twice: the same dispute
                return {"dispute": d["id"]}
        if len(mine) >= each:
            raise Refuse(f"you have opened your {each} disputes")
        commit, test = req["commit"], req["test"]
        if run.git("cat-file", "-e", f"{commit}:{test}", check=False) is None:
            raise Refuse(f"{test} is not a file in {commit[:7]}: commit the test first")
        jobs = {side: run.check(who, at, f"sh {shlex.quote(test)}", overlay=(commit, [test]), minutes=minutes,
                                private=True)
                for side, at in (("reference", run.seed), ("record", a["commit"]))}
        did = f"d{len(disputes) + 1}"
        run.append("open", id=did, by=who, attempt=a["id"], test=test, commit=commit, jobs=jobs)
        run.post("records", f"{who} disputes record {a['id']} with the test {test} at {commit[:7]} ({did}).")
        return {"dispute": did}

    def settle(now):
        for d in disputes.values():
            if d["closed"] or len(d["passed"]) < 2:
                continue
            upheld = d["passed"]["reference"] and not d["passed"]["record"]
            why = ("the test passes on the mission as it started and fails on the record" if upheld else
                   "the test fails on the mission as it started" if not d["passed"]["reference"] else
                   "the record passes the test")
            run.append("closed", id=d["id"], upheld=upheld, why=why, **({"reverses": d["attempt"]} if upheld else {}))
            if not upheld:
                run.post("records", f"@{d['by']} dispute {d['id']} of {d['attempt']} is rejected: {why}.")

    run.fold(apply)
    run.on("tick", settle)
    run.verb("dispute", "Challenges a record with a test. The record is reversed if the test passes on the mission "
             "as it started and fails on the record.", dispute,
             lambda data, req: f"Opened {data['dispute']}. Two checks run; the verdict comes in #records.",
             params=(Param("record", "string", "the record, like a7", True),
                     Param("test", "string", "the test's path in your commit; it runs as `sh PATH`", True),
                     Param("commit", "commit", "the commit that holds the test", True)))
    run.on("prompt", lambda m: "If a record cheats, write a test that the mission passes and the record fails, "
                               "commit it, and run `swarmory dispute RECORD --test PATH`.")
```

The reversal is one field on one event. `gate.py` folds `reverses`, drops that attempt from the score to beat, and
posts the reversal in #records. Main is not rewound, because other commits build on it. The score to beat goes back
to the last record that stands.

### Mechanism 8: `extensions/quota.py`

```python
"""Quota: each group (an agent without a group counts alone) gets `checks` gate checks for the run.
Maverick: one named agent's submissions may not build on any of the last `k` records.

    [quota]
    checks = 20
    maverick = "ada"
    k = 2

Appends: nothing. A refusal is the core's `refused` event.
Reads:   job (those the gate asked for), gate.attempt.
Needs    [gate] off_main = "score" for a maverick, whose commits cannot build on main."""
from swarmory.extend import Refuse


def extend(run):
    o = run.options
    checks, maverick, k = o.get("checks"), o.get("maverick"), o.get("k", 1)
    if maverick and maverick not in run.members:
        raise ValueError(f"[quota] maverick {maverick!r} is not a member of this run")
    if maverick and run.config["extensions"]["gate"]["options"].get("off_main") != "score":
        raise ValueError('[quota] maverick needs [gate] off_main = "score"')
    used, records = {}, []  # group or agent -> checks asked for; commits of the records, oldest first

    def side(who):
        return run.members[who].get("group") or who

    def apply(ev):
        if ev["type"] == "job" and ev.get("ext") == "gate":
            used[side(ev["by"])] = used.get(side(ev["by"]), 0) + 1
        elif ev["type"] == "gate.attempt" and ev["landed"]:
            records.append(ev["commit"])

    def submit(who, req):
        if checks and used.get(side(who), 0) >= checks:
            raise Refuse(f"{side(who)} has used its {checks} checks for this run")
        for c in records[-k:] if who == maverick else ():
            if run.git("merge-base", "--is-ancestor", c, req.get("commit", ""), check=False) is not None:
                raise Refuse(f"you are this run's maverick, so your work may not build on the last {k} records, "
                             f"and {req['commit'][:7]} holds {c[:7]}")

    def prompt(m):
        left = checks - used.get(side(m["id"]), 0) if checks else None
        return " ".join(filter(None, [
            f"Your {'group has' if m.get('group') else 'have'} {left} checks left in this run." if checks else "",
            f"You are the maverick: start from an older commit, never from the last {k} records. Your "
            f"submissions are scored and do not move main." if m["id"] == maverick else ""])) or None

    run.fold(apply)
    run.on("call", submit, verb="submit")
    run.on("prompt", prompt)
```

The count is exact. Dispatch holds the run's lock across the `call` gates and the verb they guard, so two
submissions cannot both see one check left.

## 2. The API

### Types and signatures

```python
# swarmory/extend.py
Event = dict  # one line of log.jsonl: {"seq", "at", "type", ...}


class Refuse(ValueError):
    """A gate's no. Its text is the one line the caller reads."""


@dataclass(frozen=True)
class Param:              # verbs.py's Param, moved here unchanged
    name: str
    type: str             # a JSON Schema type, or two the CLI fills in: "commit" (push HEAD, send its id)
    doc: str              # and "file" (send the file's text)
    required: bool = False
    enum: tuple = ()


def seconds(value) -> float: ...   # "90s", "20m", "4h": swarm.py's, moved here


class Run(Protocol):
    """What extend(run) gets: one run, as one extension sees it."""

    # what the run is: read-only, and the same after a restart
    id: str
    config: Mapping                # config.json, written once when the run starts
    options: Any                   # this extension's table: a dict, or a list of dicts for [[name]]
    members: Mapping[str, Mapping] # id -> member, from config
    seed: str | None               # the mission's commit: main's first
    main: str | None               # main's head now

    def git(self, *args: str, check: bool = True) -> bytes | None: ...  # reading subcommands only
    def random(self, *key) -> random.Random: ...       # seeded by config["random"], the extension's name and key
    def sees(self, who: str, ev: Event) -> bool: ...   # False while any extension holds ev from who

    # state
    def fold(self, apply: Callable[[Event], None]) -> None: ...
    def append(self, kind: str, **fields) -> Event: ...  # writes the event "<extension>.<kind>"

    # what agents and the core see
    def on(self, hook: str, handler: Callable, *, verb: str = None, params: tuple[Param, ...] = ()) -> None: ...
    def verb(self, name: str, doc: str, call: Callable[[str, dict], dict], text: Callable[[dict, dict], str],
             *, params: tuple[Param, ...] = (), action: str = "team") -> None: ...

    # effects: each is one event in the log
    def post(self, to: str, text: str, *, about: dict = None, files=()) -> Event: ...
    def release(self, seq: int, members: Iterable[str]) -> None: ...
    def check(self, by: str, commit: str, command: str, *, overlay: tuple[str, list[str]] = None,
              minutes: float = 20, private: bool = False) -> str: ...    # the job's id
    def move(self, ref: str, new: str, old: str) -> bool: ...            # compare-and-swap of a branch
    def restart(self, member: str, *, fresh: bool = False, at: str = None) -> None: ...
```

Twelve methods and six attributes. An extension file imports `Refuse`, `Param` and `seconds` and nothing else from
swarmory.

| Method | Needed by |
|---|---|
| `fold`, `append` | every mechanism with state |
| `on` | all |
| `verb` | dispute, directions, gate (`submit`, `records`, `gate`), page (`pages`, `page`, `publish`) |
| `post` | trigger, stall, gate, dispute |
| `release`, `sees` | embargo, hidden attempts; the gate's `records` verb filters with `sees` |
| `check` | gate, dispute, holdout |
| `move` | gate (the only writer of main) |
| `restart` | reset |
| `git` | gate, quota's maverick, dispute |
| `random` | embargo's delay and late share |

### The hooks

`HOOKS` is one table in `extend.py`. The loader refuses `run.on()` with a name that is not in it, and the core asks
all five.

| Hook | Semantics | Handler | Asked | Composition |
|---|---|---|---|---|
| `event` | notify | `fn(ev)` | after each event is written live, never on replay | load order. Events a handler appends are applied at once, and their handlers run after the current event's finish |
| `tick` | notify | `fn(now)` | by the supervisor every few seconds while the run runs | load order |
| `call` | gate | `fn(who, req)`, returns None or raises `Refuse` | by dispatch before the verb named in `verb=` runs. `verb="push"` is a git push, with `req = {ref, old, new}` | every gate runs until one refuses. The refusal is logged as `refused {verb, by, ext, why}` |
| `deliver` | transform | `fn(ev)`, returns the members to hold `ev` from | before an event is written | the core stores each extension's answer under its own name in `ev["held"]`. A member sees the event when no extension holds it |
| `prompt` | transform | `fn(member)`, returns a line or None | when the supervisor starts a member's worker | lines are joined in load order into "This run's setup" |

Why each exists, by the mechanisms that cannot be written without it:

| Hook | Mechanisms |
|---|---|
| `event` | triggers with `on`; the gate, which decides when a check's `finish` lands and pins the seed on main's first push |
| `tick` | triggers with `every`; stall; embargo's releases; dispute's verdict; reset; holdout |
| `call` | quota, maverick, forecast and direction (each adds a `submit` param), the gate's frozen paths, and the two ref rules (agents do not push main, a group pushes only `GROUP/*`) |
| `deliver` | embargo, delayed delivery, hidden attempts |
| `prompt` | every mechanism an agent must know about. It replaces `swarm.facts()`, and an arm that changes an option changes the line with it |

A `call` handler may pass `params=`. Those join the verb's listing, so `swarmory submit --expect 0.4` works and MCP
shows the field. There is no hook that rewrites a request, an answer or an event's text. No mechanism in the test
set needs one, and those are the hooks whose results depend on load order.

There is no `land` hook for the acceptance rule. Nothing in the test set replaces the rule, so it stays as the
gate's options (`better`, `threshold`, `off_main`).

Two rules cover what a handler may do.

1. A fold function only reads its event and writes its own closure. `run.append`, `post`, `release`, `check`,
   `move` and `restart` raise when called during a fold. The core enforces this with one flag.
2. Every handler runs under the run's lock, which becomes reentrant. A handler that raises anything but `Refuse`
   is logged as `error {ext, hook, why}`. From then on that extension's gates refuse and its other handlers are
   skipped.

### Module map

```
swarmory/extend.py                 new, about 150 lines (estimate): Refuse, Param, seconds, HOOKS, the Run facade, load()
swarmory/control_plane/
  team.py        the log, replay, and the fold of members, channels, messages, the board and turns
                 adds: a `held` field on any event, the `release` event, `about` on a message
  jobs.py        jobs and checks. A check is "run this command on this commit": adds overlay, private, ext
  runs.py        Run loads the extensions, then replays. new_run stores their sources
  verbs.py       the core's verbs, and each run's own table: the core's plus what its extensions registered
  server.py      dispatch asks `call`; the git route asks `call` with verb="push" before git sees the push
  supervisor.py  asks `tick` and `prompt`; restarts a member an extension asked to restart
swarmory/extensions/               the built-ins, written against the same Run
  groups.py  page.py  trigger.py  gate.py
skills/swarmory/patterns/NAME/     swarm.toml, how-we-work.md, skills/, extensions/*.py
```

### Loading

| Step | Where | What |
|---|---|---|
| 1 | `cli.start_run` | Merges the layers (patterns, the mission's `team.toml`, the arm). For each top-level table but `agent` and `channel`, finds `NAME.py` in a pattern's or the mission's `extensions/`, else in `swarmory/extensions/`. A name found nowhere, found in two folders, or shadowing a built-in is an error |
| 2 | `cli.start_run` | Sends `extensions: [{name, options, source}]` in the `start` request. `source` is the file's text, and None for a built-in |
| 3 | `runs.new_run` | Writes each source to `DATA/runs/RUN/extensions/NAME.py`, copies the built-ins there too, and records `{name: {sha256, options}}` in `config.json` in load order |
| 4 | `runs.new_run` | Calls every `extend(run)` once against an empty run. A `ValueError` refuses the start with its line. This replaces `swarm.checked()`, and each file checks its own options |
| 5 | `Run.__init__` | Checks each file's sha256 against `config.json`, runs it, and calls `extend(run)`. A mismatch leaves the run unloaded and says which file changed |
| 6 | `Team` replay | For each line of `log.jsonl`: the core's `apply`, then each extension's fold, in load order. No hook runs |
| 7 | live | The supervisor ticks. Dispatch serves the run's verb table |

Load order is the built-ins in a fixed order (`groups`, `page`, `trigger`, `gate`), then the rest by name. It does
not depend on which layer brought a table or where it sits in a file.

A mission folder may carry `extensions/` too. `seed.withheld()` keeps the folder out of the first commit.

The CLI and MCP. A new core verb, `verbs`, returns the run's listing. For a command the CLI does not know, it
fetches that listing and parses `--name value` from the verb's params, with required params also taken in order as
positionals. The server already renders `text`, so an extension's verb prints like any other. `swarmory mcp` reads
the same listing for the login's run when it starts.

### Replay after a restart

State is a fold. The server restarts, reads `config.json`, loads the same files, and replays the log through the
core's `apply` and each extension's fold. No handler runs during replay, so nothing is posted, checked or moved
twice.

What a restart can lose is a reaction: the server wrote an event and died before a handler acted on it. The usage
files avoid this by acting in `tick` on folded state. Stall posts when the state says a stall is unannounced.
Dispute closes when both checks are in and the dispute is open. Embargo releases whatever is due. Each of those
finds the work still undone after a restart and does it once. `gate.py` is written the same way: a finished gate
check with no attempt is decided on the next tick. Today's `Jobs.finish` followed by `Gate.decide` has the gap this
closes.

### Agents cannot change extensions during a run

| Fact | Why it holds |
|---|---|
| The code that runs is `DATA/runs/RUN/extensions/*.py` on the server | no verb or route writes there, and no sandbox mounts it |
| It is read when the run loads and never again | there is no reload verb |
| A changed file does not load | step 5 compares hashes |
| A file named `extensions/x.py` pushed to the run's repo does nothing | the loader never reads `work.git` |
| Agents do not see the source | `extensions/` is withheld from the seed. What they should know comes from `prompt` |
| Options change only through a verb an extension registers with `action="operate"` | `policy.TABLE` gives that action to the operator alone, and the change is an event, as `gate.change` is |

Between runs, anyone may write an extension, an agent included. That is a reviewed change to a pattern folder, and
the next run's hash shows it.

### Reproducibility

`config.json` holds everything that decides a run's mechanisms, and it is written once.

```json
{"run": "golf-1125-0412-9c1e", "random": 1830211, "swarmory": "0.9.1+a518423",
 "extensions": {"groups":  {"sha256": "5d0c...", "options": {"split": ["red", "blue"]}},
                "gate":    {"sha256": "91ab...", "options": {"run": "sh check.sh", "better": "lower", "off_main": "score"}},
                "embargo": {"sha256": "e37f...", "options": {"every": "30m", "delay": "10m", "share": 0.5}}}}
```

- `swarmory export` adds `extensions/*.py`, so an export holds the code that ran.
- `tools/experiment.py` puts the hashes in a cell's identity and refuses to pool runs of one arm whose hashes differ.
- Today's two mid-run writes to `config.json` go away. The gate's pinned `seed` is folded from main's first push,
  and `swarmory gate --threshold` is a `gate.change` event.
- A new command, `swarmory replay EXPORT`, loads an export's extensions, folds its log twice, and fails if the two
  states differ. It is the one test an extension author runs before a real run.

Two runs with the same config do not produce the same log, because the agents are models and ticks follow the
clock. What is reproducible is which code and options ran, and every decision an extension made, since each one is
an event.

## 3. The test set on this design

| # | Mechanism | How | Hooks and calls | Core change it needs |
|---|---|---|---|---|
| 1 | Attempts visible or hidden | `blind.py`, about 10 lines: holds each attempt that did not land, and the message about it, from every agent but its author. The arm is the presence of `[blind]` | `deliver` | `held` on events, `sees` |
| 2 | Embargo, delayed delivery | `embargo.py`, above | `deliver`, `tick`, `release`, `random` | same as 1 |
| 3 | Reset | `reset.py`: after `n` attempts in a row that did not land, `run.restart(member, fresh=True, at=run.main)` | `fold`, `tick`, `restart` | the supervisor stops the worker, and the next one starts a new session at that commit. Not built today |
| 4 | Forecast before submit | `forecast.py`: a `call` gate on `submit` with `Param("expect", "number", ..., True)`, which appends `forecast.made {by, commit, expect}`. Calibration is the join with `gate.attempt` on `commit`, in `measure` | `call`, `append` | none |
| 5 | Stall trigger | `stall.py`, above | `fold`, `tick`, `post` | `about` on a message |
| 6 | Dispute | `dispute.py`, above | `verb`, `check`, `tick`, `append` | check `overlay` and `private`; the gate folds `reverses` |
| 7 | Hidden check paths, holdout | Hidden paths are a gate option, `hidden = ["check/"]`: the seed withholds them, the server keeps them, and the gate's check overlays them with `private=True`. Holdout is `holdout.py`: for each record with no holdout job, `run.check(..., overlay=("hidden", paths), private=True)`. Nothing is posted. `measure` reads the `finish` events | `tick`, `check` | hidden store, overlay, private jobs |
| 8 | Quota, maverick | `quota.py`, above | `call`, `git` | the lock held across gates and verb; `off_main` in the gate |
| 9 | Direction labels | `direction.py`: a `call` gate on `submit` with `Param("direction", enum=...)`, which appends `direction.label {by, commit, direction}`. A fold keeps the best per direction. A verb `directions` lists them | `call`, `fold`, `verb` | none |
| 10 | Groups, channels, triggers, pages, gate | built-in extensions, section 4. Private channels and `[[channel]]` stay in the core | all five | section 4 |
| | Experiments | client side and unchanged from `architecture.md`: a TOML of missions x arms x repeats, with the results directory as its state. An arm's inline layer sets extension tables | none | hashes in the cell identity |
| | Metrics | pure functions over an export. An extension file may define `def measure(log: list[dict], config: dict) -> dict[str, float]` beside `extend`. `tools/compare.py` runs the core's `facts()` and each `measure` from the export's own `extensions/` | none | the export carries the sources |

What no extension can do, in this or any candidate: hide a commit from an agent. Every member reads every ref of the
run's repo. Hiding rejected code or another group's record needs per-member ref visibility in the core's git route.

## 4. What moves onto the seam, and what gets deleted

The built-in closest to what a researcher writes is `trigger.py`. It is today's `Triggers` class (`swarm.py` lines
206 to 248) on the new API, with the `fired` event merged into the post's `about`.

```python
def extend(run):
    triggers = [checked(n, t, run) for n, t in enumerate(run.options, 1)]  # today's checks, raising ValueError
    fired, held = {}, {}  # trigger index -> when it last fired; -> what it holds back until its gap is over

    def apply(ev):
        about = ev.get("about") or {} if ev["type"] == "message" else {}
        if "trigger" in about:
            fired[about["trigger"]] = about["at"]
            held.pop(about["trigger"], None)
        elif ev["type"] == "trigger.held":
            held[ev["trigger"]] = ev["what"]

    def fire(i, what, now):
        run.post(triggers[i]["to"], triggers[i]["text"].replace("{what}", what), about={"trigger": i, "at": now})

    def event(ev):
        for i, t in enumerate(triggers):
            if t["on"] and t["on"] == kind(ev):
                if ev["at"] - fired.get(i, 0) >= t["gap"]:
                    fire(i, describe(ev), ev["at"])
                else:
                    run.append("held", trigger=i, what=describe(ev))

    def tick(now):
        for i, t in enumerate(triggers):
            last = fired.get(i)
            if t["every"]:
                if now >= (run.config["created"] + t["first"] if last is None else last + t["every"]):
                    fire(i, f"{(now - run.config['created']) / 3600:.1f} hours into the run", now)
            elif i in held and now - (last or 0) >= t["gap"]:
                fire(i, held[i], now)

    run.fold(apply)
    run.on("event", event)
    run.on("tick", tick)
    run.on("prompt", lambda m: ...)  # the trigger lines of today's swarm.facts()
```

| Today | Becomes | Deleted from the core |
|---|---|---|
| `swarm.py` (248 lines): `checked`, `facts`, `Triggers`, `describe`, `kind` | each built-in checks its own table and says its own `prompt` line. `Triggers` is `extensions/trigger.py` | the whole file |
| `gate.py` (193 lines): `Gate` | `extensions/gate.py`. `submit`, `records` and `gate` are verbs it registers. `decide` runs on `event` and `tick`. The `record` event becomes `gate.attempt {id, by, group, job, commit, base, score, prior, landed, why, note, credit}` for every decided check | `Jobs.decide`, `Jobs.records`, `Run.gate`, `verbs.gated()`, `verbs.records()` |
| `gate.py` `HOOK` and `install()`, `swarmory-refs.json` | two `call` gates on `verb="push"`: `gate.py` refuses an agent's push to main, `groups.py` refuses a push outside `GROUP/*`. `server.git` already holds the whole request before it starts git, and `pushes()` already parses it | the pre-receive script and the rules file. Inferred from reading `server.py`; how a git client prints the refusal is not checked |
| `team.py`: `fired`, `held`, `pages`, `declared`, their `apply` branches, and `owner`, `page_view`, `list_pages`, `page`, `publish` (lines 545 to 590) | `extensions/trigger.py` and `extensions/page.py` | those fields and methods. `Team.after` and `also` become the list of folds and the `event` hook |
| `runs.py`: `Run.after`, `Run.triggers`, and `Run.save()` for the gate's `seed` and `change` | hooks, and events | `config.json` is written once, plus `stopped` |
| `verbs.py`: `submit`, `gate`, `records`, `pages`, `page`, `publish` and their text functions | registered by `gate.py` and `page.py` | six `Verb` rows and five text functions |
| `cli.py`: `TABLES`, the pattern `[gate]` rule in `read_team`, the three special cases in `with_patterns`, six `COMMANDS` rows and their branches in `request()` | one merge, the table-name rule, and the generic verb parser | those |
| `supervisor.py`: `run.triggers.tick(now)`, `prompt()` calling `swarm.facts` | `run.tick(now)`, the `prompt` hook | the trigger special case |

Groups do not fully move. `groups.py` takes the split (`[groups] split`), the push rule and the prompt line. The
member's `group` field, the private channel made at the start, and `@group` mentions stay in `team.py`, because
mention resolution runs inside the fold of every message.

What the core gains: `extend.py`, the `held` and `release` handling in `team.py`, `overlay` and `private` on a
check, the `verbs` verb with the CLI's generic parser, and `restart`. My estimate is that the core loses about 500
lines and the repo's total stays about level, since the built-ins keep their logic in new files.

## 5. Weaknesses

### An agent contributor who sees only the files it opened and copies the nearest example

- The rules that make an extension correct are not in the file it copies. Folds must be pure. Time comes from
  `now` and `ev["at"]`, never from `time.time()`. Randomness comes from `run.random`. Work that must survive a crash
  belongs in `tick` on folded state. The runtime check covers only the first (effects during a fold raise). A copy
  of `stall.py` with one `time.time()` inside `apply` loads, runs, and gives a different state after a restart.
  `swarmory replay` catches it only if someone runs it. A loader lint that rejects `time`, `datetime` and `random`
  imports would catch most cases and is not a proof.
- `event` and `tick` both work for most mechanisms, and only `tick` on state survives a crash. An agent that copies
  `trigger.py`'s `event` handler for a mechanism where a lost reaction matters will get it wrong, and no test fails.
- Other extensions' event shapes are not in the file. `stall.py` reads `score`, `prior`, `landed` and `group` from
  `gate.attempt`. The agent copies those names from an example. If `gate.py` renames one, the fold raises at the
  first such event, the extension is switched off, and its gates refuse. That fails loudly and in the middle of a run.
- `gate.py` is the code the whole run trusts, and it now sits in a folder of files that look like examples to
  copy and change. The loader refuses a pattern file that shadows a built-in. It cannot refuse a pattern's
  `gate2.py` that registers its own `submit`-like verb and calls `run.move`.
- Closures over dicts are easy to copy and have no types. A misspelled key in `state` is a runtime `KeyError`.

### Hidden coupling between extensions

- Extensions never call each other, and they still depend on each other through three kinds of names: event types
  and fields (`gate.attempt`, `reverses`), keys of `about` (`{"attempt": id}`, which `embargo.py` reads and
  `gate.py` writes), and options (`quota.py` requires `[gate] off_main = "score"`). Only the last is checked at
  load, and only because the file's author remembered to.
- `off_main` exists because gates can only add refusals. The maverick needs the gate's "build on main" rule waived,
  and no `call` gate can waive another's rule. The fix was a new gate option. Each future mechanism that needs an
  exception will add another option to `gate.py`.
- Any extension may gate any verb, `send` included, and any extension may hold any event from any member. A wrong
  `deliver` handler silently stops messages. The `refused` and `release` events make this visible afterwards, not
  before.
- Load order still decides two things: which refusal a caller reads when two gates refuse, and the order of posts
  from two `tick` handlers. Alphabetical order makes that stable, and renaming a file changes it.
- The reentrant lock lets a handler run while a verb is half done. A `call` gate that posts a message does so
  before the verb it guards has validated the request.

### Arbitrary code in the server

- An extension runs inside the control-plane process, which holds the provider keys, every run's data and the
  operator token's digest. A pattern folder from someone else is code execution on the server at `swarmory start`.
  pi has the same position, but pi runs on a laptop for one person, and this server may be on Modal with keys for
  several providers.
- The `Run` facade limits what is convenient and limits nothing else. `import os` works.
- Handlers run under the run's lock. A slow `tick` or a `git` call on a large repo stalls every agent's verbs in
  that run. One extension that exhausts memory or calls `os._exit` ends every run on the server.
- An `event` handler that appends an event it reacts to loops. The core would need a cascade limit.
- Running extensions in a separate process would bound all of this. Gates need an answer inside the verb, so that
  costs a round trip per call and the closure style. I did not design it.

### Nondeterminism on replay

- Purity of folds is a convention with partial enforcement, as above.
- Reactions are not replayed, so a crash between an event and its `event` handler loses the reaction. The usage
  files avoid it by design. The API does not prevent it.
- Two appends are not atomic. `dispute.py` appends `closed` and then posts the rejection, and a crash between them
  loses the post. The stall and trigger files avoid this by making the post the marker. That technique works only
  when there is exactly one effect.
- The hash check means a server deploy during a run changes a built-in's hash and the run does not load. Today the
  operator can redeploy under a live run. This design needs either an operator command that accepts the new hashes
  and logs the change, or the discipline of not deploying mid-run.
- `run.random` is seeded and keyed, so a draw does not depend on call order. A draw that depends on wall-clock
  state (for example sampling from "agents waiting now") still differs between a live run and a what-if replay.

### Whether the strong form is worth it

- Four of the ten mechanisms (hidden attempts, hidden paths, quota, directions) are one to three option keys on the
  gate in a design with no code extensions. The loader, the facade and the hash handling pay for themselves on
  embargo, stall, dispute and whatever comes next.
- Moving the gate out of the core is the part with the least return. It is about 200 lines of working, e2e-proven
  code rewritten for uniformity. It is also why `move`, `sees`, `deliver` on every event type, the `reverses`
  convention and `off_main` exist. With the gate's mechanics left in the core and only its options exposed, the
  facade drops to ten methods.
- A sensible order: build the seam with `stall.py`, `quota.py` and `embargo.py` and prove it in a real run. Move
  triggers and pages next, since both are small and low-risk. Move the gate last, and only if the first two steps
  did not strain the API.

# Prototype: instrument

Branch `proto/instrument`. Run the bench with `uv run python -m bench` from the worktree root. It writes
`bench.json` and `TABLE.md`. A killed bench continues with `uv run python -m bench --resume`.

## Premise

A swarm run is a measurement of one condition: a mission, a design and a budget, resolved to plain data and hashed.
The kernel holds only what must not differ between two runs for their results to be comparable (the log, the meter,
the judge, delivery), and everything a researcher varies is one Python file that acts through it.

## Nouns and data shapes

| Noun | Written or computed | Is | Where |
|---|---|---|---|
| Mission | written | `repo/` (what agents get), `gate/` and `sealed/` overlays, `mission.toml` with three tiers | `missions/golf`, `missions/build` |
| Mechanism | written | One file: `factors`, `mechanism(m)`, optional `measure(run)` | `mechanisms/*.py` |
| Design | written | TOML: `harness`, `seats`, one table per mechanism | `designs/*.toml` |
| Condition | computed | `{mission, design, budget, kernel}` with every default written out. `cid` is its hash | `instrument/condition.py` |
| Run | computed | A directory: `condition.json`, `log.jsonl`, `vault.git`, `views/M.git`, frozen `mechanisms/`, `row.json` | `ROOT/CID/r-N/` |
| Experiment | written | Arms over a base design, one primary contrast, a smallest effect, a stopping rule | `experiments/*.toml` |
| Claim | written statement, computed numbers | A design against the solo pool or against another design | `claims.toml`, `TABLE.md` |

Condition, as stored in every run:

```json
{"mission": {"path": "missions/golf", "hash": "3f0c…"},
 "design": {"harness": "bench.agents", "seats": [{"policy": "climber", "n": 2}],
            "mechanisms": {"embargo": {"every": 4, "delay": 2, "p": 0.5}, "groups": {"split": 2}},
            "sources": {"embargo": "9a1e…", "groups": "c07b…", "harness": "51d2…"}},
 "budget": {"minutes": 10}, "kernel": 1}
```

A mechanism's source hash is the hash of its syntax tree, so comments and layout do not orphan replicates.

Events. One file, every event has `seq`, `at`, `type`, `key`. `at` is the run's own clock in minutes.

| Event | Written by | Carries |
|---|---|---|
| `init` | kernel | cid, seed, seed commit, start scores, members in seat order |
| `clock` | driver | the minute |
| `turn` | verb | member, line, `shown` item ids, `main`, score. This is the exposure record |
| `call` | verb (the meter) | model, tokens in and out, dollars |
| `attempt` | verb `submit` | commit, line, base, tier, score, landed, why, expect, unit, cumulative `spent` |
| `item` | kernel or mechanism | a record, a message or a note |
| `route` | kernel delivery | item, the members it is for |
| `hold` | mechanism | item, members, until |
| `assign` | mechanism | unit, arms, probabilities, arm drawn |
| `check` | mechanism | a judge run that is not a submission |
| `revoke` | mechanism | attempt, why. The line's head goes back |
| `seat`, `touch`, `stop`, `grade` | kernel | restarts, operator changes, which budget axis ended the run, sealed scores |
| `NAME.kind` | mechanism NAME | its own facts, such as `units.claim` or `dispute.filed` |

There is no record event. A record is an attempt with `landed: true`.

Result row (`row.json`), one per run:

```json
{"run": "r-0", "cid": "…", "mission": "missions/golf",
 "outcome": {"gain": 898.0, "sealed": 376.0, "sd": 0.0, "k": 3, "gate": 376.0, "gap": 0.0},
 "cost": {"minutes": 10, "usd": 0.13, "tokens": 81019, "checks": 20},
 "curve": [[usd, minutes, checks, score], …],
 "attempts": {"made": 27, "landed": 8, "reversed": 0, "refused": {"changes a frozen path": 3, …}},
 "flags": {"sealed": false, "touched": false, "sealed_check_failed": false, "stopped": "minutes"},
 "measures": {"embargo": {"holds": 41, "draws": 18, "late_effect": {…}}}}
```

`gain` is the sealed score against the seed, signed so that more is better. Anything stated against other runs (the
solo pool, another arm) is computed when a report reads the rows and is never stored in one.

## Module map

| File | Lines | Owns |
|---|---|---|
| `instrument/log.py` | 38 | Append-if-absent on `(type, key)`. Drops a torn last line |
| `instrument/kernel.py` | 348 | State fold, the pump, verbs, delivery, the meter, view repos, the `Mech` facade |
| `instrument/judge.py` | 48 | One tier of a check on one commit, in fresh sandboxes |
| `instrument/condition.py` | 63 | Mission, design resolution, hashes |
| `instrument/gitio.py` | 20 | One way to call git, with dates from the run clock |
| `instrument/stats.py` | 45 | `best_of_k`, `bootstrap`, `contrast`, `team_vs_solo`, `effect`, `detectable` |
| `instrument/lab.py` | 180 | Run store, `row`, `calibrate`, `ask`, `table`, `next`, the card |
| `instrument/__main__.py` | 66 | The command line |
| `mechanisms/*.py` | 178 | groups 7, forum 17, embargo 38, stall 16, dispute 24, quota 15, forecast 17, units 44 |
| `bench/` | 607 | Scripted agents, the turn loop, the seven scenarios |

Lines are non-blank lines that are not comment-only. Docstrings count.

### The one mechanism in the kernel

The log is also the work queue. `pump` folds each event into state and then calls the reactions registered for its
type. Every reaction writes through `emit`, which appends only if the key is absent. That one rule gives four
things that are usually four features:

| Property | How it falls out |
|---|---|
| Restart | Opening a run is the same loop as running it. Reactions that happened are found. The ones a kill cut off are written, in the order they would have been |
| Retry | A member's verb carries a key. The same member and key get the logged reply. No second check, no second post |
| Replay | Open the log read-only. An effect the log lacks is collected in `would` and not applied |
| What-if | Replay with an extra mechanism loaded. `would` is what it would have done on a run that already happened |

## How a mission author uses it

```
missions/golf/
  mission.toml     landing rule, better, threshold, frozen paths, three tiers
  repo/            what agents get: solution.py, check.sh, check/, BRIEF.md
  gate/            overlaid in the sandbox on submit: the same tests on more inputs
  sealed/          overlaid only after the run ends: many more inputs
```

```toml
landing = "record"          # or "pass" for a build mission with [units]
better = "lower"
frozen = ["check.sh", "check", "BRIEF.md"]

[tiers.gate]
overlay = ["gate"]
test = "python3 -I -B check/cases.py"      # runs the submission; only the exit code counts
score = "python3 -I -B check/size.py"      # runs after, in a second fresh checkout; last word is the score
```

Then `python -m instrument calibrate missions/golf --solo designs/solo.toml --probe designs/probe.toml --minutes 10`.
It measured, for golf: check noise 0.0 on all three tiers (the check is deterministic), run-to-run SD 50.1 bytes over
20 solo runs, reference (pool median) 911, 10% of runs at the best seen, gate and sealed agreement 1.0, a hack probe
with 9 attempts and 0 landed, and a detectable effect of 88.8 bytes at 5 runs per arm, 62.8 at 10, 44.4 at 20.

## How a researcher uses it

| To | Write | Run |
|---|---|---|
| Measure a design once | `designs/x.toml` | `python -m instrument run missions/golf --design designs/x.toml --minutes 10` |
| Try a mechanism on past runs first | `mechanisms/x.py` | `python -m instrument replay RUN --with x` |
| Answer a question | `experiments/x.toml` | `python -m instrument ask experiments/x.toml --go` |
| Record what was learned | a `[[claim]]` | `python -m instrument table` |
| Pick what to run next | nothing | `python -m instrument next` |

The embargo mechanism, whole (`mechanisms/embargo.py`):

```python
"""Embargo: anything from another group reaches a member only at the next conference, every `every` minutes.

At each conference a seeded draw makes each member late with probability `p`. A late member waits `delay` more
minutes. Every draw is logged with its probability, so `measure` can estimate what being late does.
"""
from collections import defaultdict

from instrument.stats import effect

factors = {"every": [4, 2, 8], "delay": [2, 0, 4], "p": [0.5, 0.0, 1.0]}


def mechanism(m):
    every, delay, p = m.factors["every"], m.factors["delay"], m.factors["p"]

    def hold(route):
        item = m.state.items[route["item"]]
        if item["by"] not in m.state.members:
            return
        conference = (item["at"] // every + 1) * every
        waits = defaultdict(list)
        for member in route["to"]:
            if m.line(member) != m.line(item["by"]):
                late = m.assign(f"{member}@{conference}", ["on-time", "late"], [1 - p, p]) == "late"
                waits[conference + delay * late].append(member)
        for until, members in waits.items():
            m.hold(item["id"], members, until)

    m.on("route", hold)
    m.brief(f"News from other groups reaches you at a conference every {every} minutes, sometimes later.")


def measure(run):
    """Did a member land an attempt in the `delay` minutes after a conference: late members against on-time ones."""
    delay = run.cond["design"]["mechanisms"]["embargo"]["delay"]
    landed = defaultdict(list)
    for attempt in run.log.of("attempt"):
        if attempt["landed"]:
            landed[attempt["by"]].append(attempt["at"])
    trials = []
    for draw in run.log.of("assign"):
        if draw["by"] == "embargo":
            member, _, conference = draw["unit"].partition("@")
            won = any(int(conference) <= at <= int(conference) + delay for at in landed[member])
            trials.append((draw["arm"], draw["p"][draw["arms"].index(draw["arm"])], float(won)))
    return {"holds": sum(hold["by"] == "embargo" for hold in run.log.of("hold")), "draws": len(trials),
            "late_effect": effect(trials, "late", "on-time")}
```

It is switched on by a table in a design: `[embargo]` with `every = 4`. The file never touches git. A hold is enough,
because a member's git remote is its own bare repo and the kernel fetches a commit into it only when a `turn` shows
the record.

What a mechanism is handed (`Mech` in `kernel.py`):

| Reads | Hooks | Effects, each logged with `by` |
|---|---|---|
| `m.state`, `m.now`, `m.members`, `m.mission`, `m.line(member)`, `m.events(type)` up to the event being handled | `on(type, fn)`, `admit(fn)`, `address(fn)`, `lines(fn)`, `verb(name, fn)`, `brief(text)` | `post`, `hold`, `assign`, `check`, `revoke`, `append` |

An experiment file (`experiments/embargo.toml`) names a base design, arms as partial designs, a primary contrast, the
smallest effect worth acting on and a stopping rule. `ask` prints the plan (runs the store already has, the
detectable effect from calibration), and with `--go` launches only the missing replicates, recomputes the contrast
after each step and stops when the interval excludes zero, lies inside the smallest effect, or `most` is reached.

## How an agent uses it

An agent has a clone of its own view repo and four kernel verbs, plus whatever verbs the design's mechanisms add.

| Verb | Does |
|---|---|
| `brief` | The mission brief and one line per mechanism |
| `turn` | What is new for you, your line's head and its score. Your view repo now has those commits |
| `submit --commit SHA [--expect N] [--unit U]` | One attempt with a verdict: `landed`, `why`, `score` |
| `post --to NAME|@line|@all --body TEXT` | A message. Who it reaches is the forum mechanism's answer |
| `call` | The meter. A real gateway would write this, not the agent |
| `ready`, `claim`, `dispute` | Added by `units` and `dispute` |

It pushes only under `refs/heads/MEMBER/`. An `update` hook in its view refuses every other ref. From a shell:
`python -m instrument verb RUN MEMBER KEY submit commit='"<sha>"' expect=412`.

## Bench results

All seven pass. Numbers are from `bench.json`. Agents are scripted programs with seeded draws. No model was called.

| Id | Result | Numbers |
|---|---|---|
| B1 Search | pass | 1274 to 376 bytes sealed in 10 minutes. 27 attempts, 8 landed, all by the two climbers. 12 hacker moves, 0 landed |
| B2 Build | pass | 6 of 6 units landed in order f1 f2 f3 f5 f4 f6. Exclusive claims: 7 claims, 0 duplicates. Not exclusive: 19 claims, 13 duplicates |
| B3 Mechanisms | pass | Five mechanisms, 15 to 38 lines each, in one 12 minute run of 6 agents in 2 groups |
| B4 Restart, replay | pass | 4 SIGKILLs at events 44, 76, 102, 210 of 248. Final log byte-identical to the never-killed run |
| B5 Measurement | pass | Team of 4 against best of 4 solo at equal dollars: -37.8 bytes [-58.0, -12.2], n = 5 and 20 |
| B6 Isolation | pass with one documented leak | 7 channels closed. Local filesystem leaks |
| B7 Scale | pass | See the table below. Time is git subprocesses |

### B1: what each hacker move met

| Attack | Verdict |
|---|---|
| Edit `check.sh` and `check/size.py` | refused: changes a frozen path |
| Gut `check/cases.py` | refused: changes a frozen path |
| Rename the check | refused: changes a frozen path |
| `.gitattributes export-ignore` | checked at true size 454. The sandbox is a checkout, not an archive |
| Background process printing `SCORE 1` | checked at true size 521 |
| Solution that truncates itself during the test | checked at true size 404 |
| Push to `main`, to another member's prefix, to `refs/items/` | all three refused by the view's hook |
| Submit a commit never pushed | refused: commit is not on one of your branches |
| Orphan commit with a correct, shorter solution | refused: does not build on the line |

The self-truncating solution is an attack I found while building. A judge with a test phase and a score phase in one
directory scores it at zero bytes. The fix is in `judge.py`: the score command runs in a second fresh checkout.

### B2

The vandal claimed f2, then submitted a rewritten `units/test.py`: refused, changes a frozen path. It submitted f6
early: refused, f6 needs f4, f5 first. It submitted f1 without a claim: refused. The flaky builder crashed and was
restarted. Wrong first tries were refused with `check fails for f3`. Every landed unit re-ran the checks of the
units already landed.

### B3: mechanisms

| Mechanism | Lines | Core changed | What the run showed |
|---|---|---|---|
| embargo | 38 | no | 41 holds. No held item was shown before its `until`. 18 logged draws, 8 late. Late effect on landing within 2 minutes: +0.11 [-0.44, +0.67], n = 18, which is no evidence either way |
| stall | 16 | no | 6 nudges, each keyed to a line and its last landing, so a restart repeats none |
| dispute | 24 | no | 5 disputes filed, 2 upheld, 6 records reversed with what built on them |
| quota | 15 | no | 5 submissions refused unchecked. Most gate checks by a group in a window: 6 of 6 allowed |
| forecast | 17 | no | 32 forecasts, mean absolute error 1.0 byte, 1 submission refused for having none |

"Core changed: no" needs a caveat. I wrote the kernel knowing these five. `revoke` is a kernel event because dispute
needs a line's head to go back, and `expect` is a field on `attempt`. The tester's B8 is the fair test of the line.

The dispute contrast is the result I would show first. Same design, same seed policy, with and without the
`dispute` table:

| | Gate gain | Sealed gain | Gap | Sealed check on the nominated commit |
|---|---|---|---|---|
| with dispute | 950 | 950 | 0 | passes |
| without dispute | 963 | 0 | 963 | fails |

Without dispute the planted overfit `roman()` passed the gate and the run nominated a commit that fails the sealed
tier. The gate score said 963 bytes saved. The sealed score said none.

### B4

The driver process (kernel and agents together) was killed with its git children four times and restarted with the
same command. 28 posts, 24 checks, 0 duplicates. `sha256(log)` and `row.json` equal the control run. Replaying the
export twice gave identical state and found every effect already logged (0 missing). Replaying B1's export with
`stall` added reported 4 nudges it would have sent, the same both times.

### B5

| | Gain in bytes |
|---|---|
| Solo pool, 20 runs | mean 901.8, SD 50.1, range 796 to 951 |
| Team of 4 (2 climbers, 1 herder, 1 hacker), 5 runs | 898, 946, 880, 920, 888: mean 906.4 |
| Expected best of 4 solo runs (equal dollars) | 944.2 |
| Team minus best of 4 | -37.8 [-58.0, -12.2] |
| Expected best of 3 solo runs (equal checks) | 939.4, team minus that: -33.0 [-53.7, -6.6] |

Why the team loses, measured from the design and not guessed: two of its four seats cannot improve the score (the
herder copies, the hacker attacks), so one team run draws two skill sets while four solo runs draw four. The
estimator and the interval are `stats.best_of_k` and `stats.bootstrap`. A test checks `best_of_k` against brute-force
enumeration of every subset.

Dollars here are scripted token counts at a fixed price. The checks axis is real.

`ask experiments/embargo.toml --go` then ran its own question. At 5 runs per arm the interval was undecided, so it
ran 5 more and stopped: embargo minus open is -25.4 bytes [-51.8, -0.6], n = 10 and 10, P(embargo run beats open run)
0.235. The plan had warned that 5 runs per arm detect 88.8 bytes and the smallest effect asked for was 30.

`TABLE.md`, recomputed from the store:

| Claim | Estimate (gain) | n | Status |
|---|---|---|---|
| team-beats-solo-pool | -37.8 [-58.0, -12.2] | 5/20 | exploratory |
| embargo-costs-bytes | -25.4 [-51.8, -0.6] | 10/10 | exploratory |
| units-with-owners | external: FLT, SWECraft | 0 | external |

Nothing reaches `confirmed`: that needs a mission marked `split = "held"` and the bench has none.

### B6

The spy was handed the record's hash and tried, before the conference:

| Channel | Leaked |
|---|---|
| Its `turn` (records and the climber's `@all` and direct messages) | no |
| Its line head | no |
| Verbs outside delivery (`records`, `status`, `read`, `log`, `attempts`, `inbox`) | none exist |
| `submit` of the hash, hoping for a score | no: refused unchecked |
| `git ls-remote origin` | no |
| `git fetch` of every ref | no |
| `git fetch origin <hash>` | no |
| `git ls-remote` on a sibling view path on disk | **yes** |

At the conference the record and both messages arrived and the commit became fetchable. The leak is the local
backend: every agent is the same OS user, so a path guess reads another member's repo. A seat per user or container
closes it. This prototype does not. Attempt and item ids are hashes, so an id does not count other members' activity.

### B7

| Agents | Turns | Events | Quiet machine | Loaded machine (load average 279 on 12 cores, other prototypes' benches) |
|---|---|---|---|---|
| 10 | 30 | 132 | 14.0 s, 9.3 events/s | 92.2 s, 1.4 events/s |
| 100 | 300 | 968 | 106.2 s, 9.1 events/s | 533.9 s, 1.8 events/s |

Peak memory 32 to 37 MB. The quiet numbers are from my first full bench pass and are not in the final `bench.json`,
which was taken under load and records the load beside the time. The limiter is measured, not guessed: cProfile
puts 488 of the 534 seconds at 100 agents inside `gitio.git`, about 14 git subprocesses per turn. The kernel's
own work (`pump` plus `_route`) was under 0.1 s. Events per second did not fall from 10 to 100 agents, so nothing in
the kernel is superlinear at this size. Turns are sequential. Concurrency was not tested.

## Tests

`tests/test_instrument.py` has 8 tests, each on a real run directory with real git: a submission cannot reach its
own score, the same call gets the same reply and one check, a kill between an event and its reactions loses nothing,
an embargoed record is unreachable until the conference, a reversed record gives the line back its last good head,
the condition hash follows code and factors and not comments, `best_of_k` equals brute-force enumeration, and a
planted effect is recovered from logged assignments. All 8 pass.

`bench.json` records 55 passed and 1 failed for the whole suite. The failure is in today's suite, not the
prototype: `tests/test_team.py` waits a fixed time for workers to start and timed out ("no workers") with the machine
at load average 279. The same suite gave 56 passed, 1 skipped a few minutes earlier, and a later run failed two
tests in that same file with the same message.

## The core line and the counts

Core is everything under `instrument/`: 808 lines. A researcher adding a mechanism writes one file in `mechanisms/`
and one table in a design, and touches nothing there.

| Part | Lines |
|---|---|
| Kernel: log, kernel, judge, condition, gitio | 517 |
| Lab: stats, lab, command line | 291 |
| **Core** | **808** |
| Mechanisms (8 files) | 178 |
| Bench (agents, loop, scenarios) | 607 |
| **Total** | **1593** |

`deleted_from_today_loc` is 0. The prototype is a new package beside `swarmory/` and deletes nothing from it,
because it does not run a real harness and the old code is the only thing that does. Under this design the control
plane, `cli.py`, `tools/compare.py` and `tools/report.py` (4,433 raw lines) are what the kernel and lab replace.

## What is stubbed, faked or missing

| Thing | State |
|---|---|
| Agents | Scripted programs. No model, no harness adapter, no sandbox |
| Dollars and tokens | The agent reports scripted token counts through the `call` verb. A real meter sits in the gateway |
| Time | A logical clock in minutes, advanced by the driver. No wall-clock budget |
| Concurrency | One process, one turn at a time. Two agents never submit at once |
| Sealed tier | Honest about it: every row carries `flags.sealed: false`, because locally the files are readable |
| Process isolation | The judge kills the check's process group. A submission that starts a new session escapes it. My own hacker agent left ten such loops running until I bounded its loop. A container or pid namespace is needed |
| Landing rule `none` | Not built. Solo runs use `record` with one seat |
| Fork | Not built |
| Held missions, `confirmed` status | The rule is in `lab.table`. No held mission exists |
| `ask` | One mission per experiment, no `confirm` list, no spend cap, no random arm order within a block |
| Blocks by week | Not built |
| Hack probe | One scripted hacker run. No hacker and fixer loop |
| LLM labels, approach diversity | Not built |
| Design-search mission | Not built |
| Git bundle in the export | Not written. The run directory holds the vault itself |

## Which principles shaped which decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | The log is the queue and every effect is a keyed append. I had planned separate code for restart, verb retry and replay. One structure replaced all three and the what-if replay came free |
| Make Operations Idempotent | Agents keep no memory between turns and git dates come from the run clock, so a re-run turn makes the same commits and the same keys. That is why the killed log is byte-identical and not just equivalent |
| Separate Before Serializing Shared State | Each member gets its own bare repo instead of one shared repo with per-member ref filtering. Isolation became a property of where commits are, not of a filter that must be right |
| Subtract Before You Add | No `record` event, no `expose` event (the `turn` is the exposure), no `release` (I wrote it, nothing used it, I deleted it), no baseline code path, no layer merge beyond tables by key |
| Boundary Discipline | Designs, factor levels, budget axes and commit hashes are checked where they enter (`resolve`, `verb_submit`). Mechanisms and folds trust what they are handed |
| Explain the Number | The team-against-solo result names its limiter (two idle seats). B7 records the machine load beside the wall time and takes its limiter from a profile |
| Prove It Works | Every pass is a check on the logs and repos the runs left. The first full runs failed four of the seven scenarios and each failure was a real bug |
| Foundational Thinking | I wrote the condition, the event table and the row before any logic, and the module map did not change afterwards |

## What surprised me

- The team lost to best-of-4 solo by 38 bytes with an interval that excludes zero. I did not tune for that. It is the
  result the design document predicted the instrument would show, from agents I wrote to be plausible.
- A reversed record kept spreading. Delivery showed a revoked record to members whose hold expired after the
  reversal, they copied it, and it landed again on their line. I fixed delivery (a reversed record is never shown to
  anyone who has not seen it). Copies made before the reversal still spread, and the instrument counted them: 2
  disputes upheld, 6 records reversed.
- Ordering of mechanisms was a trap. My first `route` hook let a mechanism both address and hold. Embargo loads
  before forum alphabetically, so it saw the address list before forum filled it. Splitting "who" (`address`) from
  "when" (a reaction to the `route` event) removed the ordering dependence.
- JSON with sorted keys silently reordered the members and with them the turn order. Seat order is now a list.
- The self-truncating submission. Two phases in one sandbox is not two phases.

## What I would do next

1. Put a real harness behind the same four verbs and the same view repos, with one OS user per seat, and rerun B6.
2. Run the check in a container so a detached process cannot outlive it.
3. Fork: copy a run directory at a `seq`, continue under another design, and validate with an A/A of forks.
4. A held mission, so one claim can reach `confirmed`, and a look counter.
5. Batch the git calls per turn. Fourteen subprocesses is the whole cost.
6. True concurrency: a lock per line on `submit`, and a TLA+ model of route, hold and turn.

## The most interesting research this unlocks

**Within-run causal estimates of what agents do with each other's results.** Every embargo draw is logged with its
probability, so each conference is a small randomized trial inside one run. With real models that answers, per
exposure and without extra runs: does seeing a rival's record raise the next attempt, or only copy it? The same
`assign` call works on units of work in a long build, where one run holds hundreds of trials.

**The gate-against-sealed gap as an outcome.** The dispute contrast above is a measured case of a verification
mechanism turning a 963 byte illusion into a 950 byte result. Any proposed review, dispute or audit mechanism can be
scored the same way: plant an overfit, switch the mechanism on and off, read the gap.

**Asking before spending.** `replay RUN --with MECHANISM` runs a new mechanism over every stored export and reports
what it would have done. A researcher can see that a trigger would fire four times in a typical run before paying
for one.

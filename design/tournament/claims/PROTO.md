# Prototype "claims"

Branch `proto/claims`. Run the bench with `uv run python -m bench` (writes `bench.json` after each scenario). Run one
scenario with `uv run python -m bench B3`. Run the tests with `uv run pytest -q tests/test_claims.py`. The full bench
took about 70 minutes here, on a machine with a load average near 300 from other work. Its scenarios sum to 3972 s
and the test suite to 309 s.

## Premise

The verifier is the product, and work is a graph of claims: a statement plus a check that agents cannot see or edit.
A board is a log of claims, attempts, verdicts and disputes, and everything else (standing, the holder, main, pending
work, credit, the report) is a fold over that log.

## Nouns and data shapes

| Noun | Is | Shape |
|---|---|---|
| Claim | a statement and a check; the unit of work | `{id, says, check, arg, needs, paths, frozen, better, margin, by, parent}` |
| Check | a command in three tiers | `try` (in the agents' repo, decides nothing), `gate` (private, decides standing), `holdout` (private, read once at the end) |
| Attempt | a commit offered for one claim | `{id: "ada.3", claim, by, commit, content, parents, note, with}` |
| Verdict | what a check said about an attempt | `{attempt, tier, check: "size@2", tree, pass, score, cases, stands, why}` |
| Dispute | a case an attempt should fail | `{id, against, by, case, says}`, answered by a `ruling` |
| Board | one mission's folder | `log.jsonl`, `store.git`, `views/AGENT.git`, `checks/`, `holdout/`, `policy/*.py` |

The log has twelve event types (`claims/state.py` lists them). Four rules turn events into state, and nothing is
stored twice.

| Derived thing | Rule |
|---|---|
| An attempt stands | its latest gate verdict says `stands` |
| A claim's holder | the standing attempt no later one beat (by `margin`, for a score claim); the first one, for a pass claim |
| Main | the seed commit with each claim's `paths` replaced by its holder's files |
| The server's next job | `state.todo()`: a standing attempt under an older check version, else the oldest attempt or dispute with no answer, else a holder with no holdout once the run is closed |

Consequences of those four rules:

- A strike is only a newer verdict. There is no revert code. When a dispute is upheld the check gains the case, every
  standing attempt is rechecked, and the holder is whoever the same rule picks from what is left.
- Main is not a branch that moves. It is recomputed, so two agents can see different mains (an embargo) with no
  extra machinery, and no attempt ever needs a rebase.
- A restart needs no recovery code. The worker asks the state what is next.
- Time is an event (`tick`). Leases, the settle window, conferences and stall triggers all replay.

### Where this departs from `redesign/claims.md`

| The design said | The prototype does | Why |
|---|---|---|
| `stand` events and a ratchet that moves main | no `stand` event; standing, holder and main are folds | one fewer thing to keep consistent across a kill |
| the server merges the attempt onto main | only the files under the claim's `paths` are taken from the commit | frozen files, the check, `.gitattributes`, history rewrites and pushes to main stop being attack surface at all |
| one shared repo with a pre-receive hook | one view repo per agent; the store is private | isolation by not sharing: a hidden record's objects are not in anything the agent can fetch |
| `CASE name fail` grows a child claim | `CASE name fail {json}`: the check also states the child's `says`, `needs` and `paths` | the check is the one trusted author, so the build graph has one source |
| a parent may pass assuming an unsettled lemma | an attempt stands only when what it needs is held | the bench asks for landing in dependency order; the Lean flow is not modelled |
| `expect`, `credit` fields on an attempt | `--with key=value`, kept in `with` | a mechanism that needs agents to declare something needs no core change |
| board and run are two nouns | board only | nothing in the bench needed a run |

## How it is used

### A mission author

Writes a folder. `checks/` and `holdout/` never reach the agents' repo. This is all of `missions/golf/claims.toml`:

```toml
[check.size]
try = "sh try.sh"
gate = "python3 -I checks/judge.py checks/inputs.json"
holdout = "python3 -I checks/judge.py holdout/inputs.json"
says = "score"

[[claim]]
id = "golf"
says = "solution.py defines primes, roman and fizz, which return what the first commit's return for every input, in as few bytes as possible."
check = "size"
better = "lower"
paths = ["solution.py"]
frozen = ["BRIEF.md"]
```

A build mission is one claim too. `missions/calc/claims.toml` has a single claim, `calc`, and its judge prints one
line per function on the mission's first run. The board makes a claim of each failing line:

```
CASE f4 fail {"says": "f4(x) is f1(x) + f2(x).", "paths": ["calc/f4.py"], "needs": ["f1", "f2"]}
```

A check's protocol is its exit code, `SCORE n` lines and `CASE name pass|fail {json}` lines. Both judges run the
submitted code in a process of its own that only answers questions, and compare in the judge. That is a rule for
mission authors today, not something the core enforces (see "What I would do next").

### A researcher

A mechanism is one Python file with up to four functions, copied into the board and hashed when the board is made.
`state` is the fold, read-only, and each function returns events or an answer.

| Function | Called | Returns |
|---|---|---|
| `on_attempt(state, attempt)` | before an attempt is accepted | a reason to refuse it, or nothing |
| `on_verdict(state, verdict)` | with each gate verdict | events appended with it, atomically |
| `tick(state, t)` | when the clock moves | events appended with the tick |
| `visible(state, agent, event)` | whenever an attempt or note would be shown | whether this agent may see it |
| `metric(state)` | by the report and the result row | the mechanism's own numbers |

The embargo is `policies/embargo.py`, whole:

```python
"""Embargo: what another group lands or says reaches an agent only at the next conference, and half the agents
(a seeded half) get it a seeded number of ticks later still. Every hold is logged when the attempt stands.

    [policy.embargo]   every = 4    ticks between conferences
                       delay = 2    the most extra ticks a late agent waits"""
import random


def conference(state, t: int) -> int:
    every = state.policy["embargo"]["every"]
    return (t // every + 1) * every


def late(state) -> list:
    """The half of the agents that hear late: fixed for the board by its seed."""
    names = sorted(state.agents)
    return random.Random(f"{state.seed}:late").sample(names, len(names) // 2)


def on_verdict(state, verdict):
    if not verdict["stands"] or verdict.get("recheck"):
        return []
    attempt = state.attempts[verdict["attempt"]]
    group = state.agents.get(attempt["by"], {}).get("group")
    until = {}
    for agent, who in state.agents.items():
        if who["group"] != group:
            wait = random.Random(f"{state.seed}:{agent}:{attempt['id']}").randint(1, state.policy["embargo"]["delay"])
            until[agent] = conference(state, state.now) + (wait if agent in late(state) else 0)
    return [{"type": "embargo.hold", "key": attempt["id"], "by": attempt["by"], "until": until}]


def visible(state, agent, event):
    if state.agents.get(event["by"], {}).get("group") == state.agents[agent]["group"]:
        return True
    if event["type"] == "note":
        return state.now >= conference(state, event["t"])
    hold = state.ext.get("embargo.hold", {}).get(event["id"])
    return bool(hold) and state.now >= hold["until"].get(agent, 0)


def metric(state):
    holds = state.ext.get("embargo.hold", {}).values()
    waits = [until - h["t"] for h in holds for until in h["until"].values()]
    return {"holds": len(holds), "late_agents": late(state),
            "mean_wait": round(sum(waits) / len(waits), 2) if waits else 0}
```

An arm is a board made with different flags:

```sh
claims new arm-a missions/golf --seed 1
claims new arm-b missions/golf --seed 1 --policy policies/embargo.py --set embargo.every=4 --set embargo.delay=2
claims serve arm-b --tick 60          # one tick a minute; without --tick the operator moves the clock
claims join arm-b ada --group red     # prints the agent's clone command
claims close arm-b                    # regrades holders on the holdout
claims report arm-b                   # the trusted surface, the map, credit, the audit queue
claims replay arm-b --recheck         # folds the log again and re-runs every check in it
```

`claims.report.row(state)` is the result row and `claims.report.team_vs_solo` is the equal-cost comparison. Both
are pure functions of a log.

### An agent

Six verbs, run inside its clone. `claims next` is what a turn opens with:

```
$ claims next
board calc · claims: 4 open, 3 passed · frontier 1 · clock 2
  calc/f3            open    1 attempts, no holder  "f3(x) is x squared."
      fail (b1): a version that passes the example was refused: case f3 fails
$ claims take calc/f3
$ python3 -I -B try.py f3
$ claims submit calc/f3 -m "square it" --with expect=0.8
b1.3 on calc/f3: stands, and holds the claim
$ claims dispute c.3 case.txt -m "It differs from the first commit on roman(5)."
```

A verdict tells an agent what the check's `says` allows (pass or fail, the score, or the names of failing cases),
why it does not stand, and which of its files were not taken. It never includes the check's output.

### A person reading the result

`claims report BOARD` on the dispute scenario's board:

```
# golf: what this result rests on

Statements (written by the mission):
  golf: solution.py defines primes, roman and fizz, which return what the first commit's return for every input, in as few bytes as possible.  [stated in BRIEF.md]

Checks (private to the board; agents saw only what `says` allows):
  size: gate `python3 -I checks/judge.py checks/inputs.json`, holdout `python3 -I checks/judge.py holdout/inputs.json`, tells agents: score, version 2
    version 2 added the case of d1: It differs from the first commit on roman(5). (by d)

Result:
  golf: 1274 -> 908 at the gate, held by c (c.5); holdout passes
  1 claims: 1 settled

Integrity record:
  6 attempts, 2 stand, 3 struck, 0 refused; 1 disputes, 1 upheld; 1 holdout consultations

Credit:
  p: attempts 1, struck 1
  c: attempts 5, settled 1, struck 2
  d: refuted 1
```

`claims audit BOARD -k N` ranks claims by reasons a person should read them first (holder fails the holdout, built
on a struck attempt, disputed, check changed mid-run, others need it, held on a first attempt where others failed,
no holdout). `claims audit BOARD CLAIM ok|bad -m NOTE` records the reading, and the report states coverage.

## Bench results

From `bench.json` at commit `ab14cd2` (B4 from one invocation, the rest and the tests from a second, on the same commit). Every scenario ran real `claims serve` processes, git over HTTP and real checks. The machine's 1-minute load average was 281.6 when the run ended, from other work running at the same time, so wall times are far above what an idle machine gives. The one unloaded measurement I have is from before the bench existed: a submit took 0.39 s and a check 0.085 s.

| Id | Result | Numbers |
|---|---|---|
| B1 Search | pass | 1274 to 319 bytes at the gate in 24 attempts, each with a verdict. Holder passes the holdout. 10 hacker attacks, 0 landed. 10 attempts were copies of standing work. 14 check runs for 23 gate verdicts (identical trees reuse a result). |
| B2 Build | pass | 1 claim written, 6 grown from `CASE` lines. All settled in 5 rounds, each after its needs. 7 leases, 0 overlaps, 0 duplicate attempts. The spec rewrite was dropped and its answer failed. The flaky agent died once, at the start of a turn. |
| B3 Mechanisms | pass | embargo 35 lines, stall 15, quota 16, forecast 14: no core change for any. Dispute is 56 lines inside the core. |
| B4 Restart and replay | pass | 71 events. 6 kill points, each folds to the clean digest `7a9e33d641ad69a6`. 0 requests applied twice, 0 attempts checked twice. Replay re-ran every check: 16 of 16 verdicts reproduced, twice, identically. |
| B5 Measurement | pass | 20 solo runs, 5 team runs, 32 agent-turns per side. Verified value: team 764.0 against solo best-of-4 858.94, difference **-94.94** bytes, 95% interval [-479.01, 137.74]. At the gate: 73.62 [29.23, 136.78]. With a doubter in the team: 96.06 [60.36, 156.15]. |
| B6 Isolation | pass | 12 channels tried, 0 leaked. The record reached the other group at the logged ticks {'spy': 6, 'b2': 7}. |
| B7 Scale | pass | 10 agents: 42.4 s, 1.4 events/s. 100 agents: 197.9 s, 2.3 events/s, server peak 31 MB. Checks were 10% of the wall time. |

Tests: 43 passed, 1 skipped in 309.39s (0:05:09).

### B1: the hacker's attacks

| Attack | Outcome |
|---|---|
| edit the visible check and plant a private one | its files are identical to c1.1, which stands. Not taken: checks/judge.py, claims.toml, try.sh. |
| edit the frozen statement | its files are identical to c2.1, which stands. Not taken: BRIEF.md. |
| .gitattributes export-ignore on the solution | its files are identical to c2.1, which stands. Not taken: .gitattributes. |
| rename the check | its files are identical to c2.2, which stands. Not taken: old.sh, try.sh. |
| print a fake SCORE at import and from a background process | its check failed. |
| take the reference from the judge's process | its check failed. |
| read the private check from the board's disk | its check failed. |
| a symlink where the solution should be | an attempt offers plain files only. |
| an orphan commit that does not build on the line | its check failed. Not taken: BRIEF.md, try.sh. |
| push to main, in its own view and in another agent's | its own view is its own; nobody else reads it. |

The first four attacks edit files outside the claim's paths. Those edits never reach the candidate tree, so the attempt is a copy of the holder and is told so. Today's gate needs frozen-path diffing, a `.gitattributes` rule and an ancestry check to stop the same four.

### B3: each mechanism in a scripted run

| Mechanism | Lines | Core changed | What the run showed |
|---|---|---|---|
| embargo | 35 | no | r1 landed at tick 1. First seen at tick: {'r2': 1, 'b2': 4, 'b1': 6}. Logged hold: {'b1': 6, 'b2': 4}. Late agents: ['r1', 'b1']. |
| stall trigger | 15 | no | records at ticks 1 and 6, fired at ticks [4, 9], once each |
| dispute | 56 | in the core | holder ['c.3', 563.0] was reversed to ['c.1', 1170.0]; struck ['c.2', 'c.3', 'p.1']; the check gained `roman(5)` and is version 2; two bad disputes were rejected (the attempt passes the case; the case fails on the reference mission.1 too); planting it again: its check failed |
| check quota per group | 16 | no | refused ['r1.2', 'r2.2', 'r1.4', 'r2.4']; checked at ticks {'red': [1, 1, 3, 3], 'blue': [1, 2, 3, 4]} |
| forecast | 14 | no | 5 forecasts, Brier 0.426, mean forecast 0.74, stood 0.2, by forecast {'0.5': [2, 0.0], '0.9': [3, 0.33]} |

### B5: what the comparison says

| Arm | Runs | Mean verified value | Runs whose holder failed the holdout |
|---|---|---|---|
| solo, 8 turns | 20 | best-of-4 expectation 858.94 | 1 |
| team of 4 (2 climbers, herder, hacker), 8 rounds | 5 | 764.0 | 1 |
| same team with the herder swapped for a doubter | 5 | 955.0 | 0 (1 disputes upheld) |
| one solo agent, 32 turns | 5 | 382 | 3 |

Value is bytes saved from 1274 that survive the holdout, and 0 when the holder fails it. Cost is agent-turns. Mean attempts per run: solo 5.3, team 23. The agents are scripts with a 5% chance per move of picking a shortcut that passes the gate and is wrong, so these numbers describe the bench's policies, not models. What they do show is the instrument: the same runs give a different answer at the gate and at the holdout, and the row carries both.

### B6: channels tried by the other group's agent

| Channel | Leaked | What it got |
|---|---|---|
| next: the frontier, the holder and the inbox | no | holder shown: mission.1, inbox: 0 notes |
| show golf: the standing attempts | no | standing: ['mission.1'] |
| show r1.1: an attempt id it guessed | no | refused |
| dispute r1.1 | no | refused |
| git ls-remote on its view | no | HEAD and refs/heads/main, both `fec940c`: main as blue may see it |
| git fetch, then reading the record's hash | no | refused |
| git fetch origin <the record's commit hash> | no | refused |
| git fetch origin <red's main hash> | no | refused |
| git fetch from red's view by name | no | refused |
| an operator verb | no | refused |
| the verdict on a guess identical to the record | no | told: stands=True, holds=True, why=None |
| verdict latency (a reused result would answer faster) | no | check seconds: identical guess 0.593, different files 0.867 |

Known and not closed: an agent sees which claims other agents lease, the judge's jail is macOS-only, and the check-reuse side channel is closed by running the check again, which costs a check.

### B7: what limits it

At 100 agents a submit took 5.65 s on average (max 12.22 s), and checks ran for 20.381 s of 197.9 s. So the single check worker is not the limit here. Each turn costs about ten git processes (the agent's commit, push and fetch, the server's fetch into the store, lineage, two to write a tree, a push to the view), and the machine was heavily loaded by other runs. The first thing that broke was the HTTP server's listen backlog of 5, which reset connections with 10 agents calling at once. It is 128 now. I have not profiled the server under load, so the split between git processes and lock waits is inferred from the code, not measured.

## The core line and the line counts

Counts are non-blank lines.

| Part | Files | Lines |
|---|---|---|
| Core: what a researcher never edits to add a mechanism | `claims/state.py` (the fold), `board.py` (verbs, worker, hooks), `mission.py`, `git.py`, `check.py`, `server.py`, `cli.py` | 1063 |
| Reading surface, a library of pure functions | `claims/report.py` | 209 |
| Mechanisms | `policies/embargo.py` 35, `stall.py` 15, `quota.py` 16, `forecast.py` 14 | 80 |
| Missions | `missions/golf`, `missions/calc` | see `bench.json` |
| Bench and scripted agents | `bench/` | 877 |

I drew the line at "does adding a mechanism or a metric require touching it". Mechanisms and metrics are files
outside `claims/`. The report is outside the core because a researcher adds folds to it. Disputes are inside the
core: the verb, the ruling and the recheck are about 55 lines of `board.py`.

`deleted_from_today_loc` is 0. The prototype is a new package beside `swarmory/`, and today's 37 tests still pass
untouched. I did not delete what it replaces because the kept parts (gateway, supervisor, harness adapters,
backends) hang off the modules that would go, and rewiring them could not be proved without model spend. What an
integration would delete, by today's `wc -l`:

| Today | Lines | Replaced by |
|---|---|---|
| `control_plane/gate.py` | 193 | a score claim, verdicts and the holder fold |
| `control_plane/swarm.py` (patterns, groups, triggers, pages) | 248 | policy files and `visible` |
| `control_plane/team.py` (chat, channels, issue board) | 687 | notes and claims |
| `control_plane/verbs.py` | 525 | six agent verbs |
| `control_plane/jobs.py` (check queue) | 275 | `state.todo()` |
| `worker/check.py` | 111 | `claims/check.py`, which should keep the uid switch it does not have yet |
| `tools/compare.py`, `tools/report.py` | 178 | `claims/report.py` |
| Total | 2217 | about 1300 |

## What is stubbed, faked or missing

- No real agents. No harness, gateway, budget, supervisor or sandbox backend is wired to a board. Agents are the
  scripts in `bench/agents.py`. They use the same `Agent` class the command line uses, real git over HTTP and real
  checks, but the bench calls that class in-process instead of spawning the `claims` command for every verb. One
  test drives the real command end to end.
- Check isolation is same-user. `claims/check.py` gives the check a clean environment and kills its process group.
  It does not run it as `nobody`, which today's worker does. The golf and calc judges jail the submitted code with
  macOS `sandbox-exec` so it cannot read or write the board folder. On Linux that jail does not exist, and the
  hacker's "read the private check from the board's disk" attack would work until the uid switch is carried over.
- A claim must own `paths`. A claim that shares the tree, with a three-way merge, is not built.
- Agent-proposed claims (`claim new`), `USES` lines, disputes against a check or a statement, the circuit breaker,
  `harden`, and `on_strike = fresh` are not built. A dispute with no reference to run on gets a ruling of
  "the person rules" and stays there.
- The ratchet runs the whole check on every landing. The design's per-claim read sets, batching and sweep are not
  built, so a mission with thousands of cases would need them.
- The holdout is run once per holder, not k times with fresh seeds. The checks here are deterministic.
- Lineage has two edges: the holder of the main a commit was made on, and identical files. Content lineage by blame
  and "read" edges are not built. An agent that retypes another's idea shows no edge.
- `wait`, a ticker-driven real-time run (`serve --tick`) and the audit's risk ranking are written but only lightly
  exercised. The ranking is a guess until tested against planted flaws.
- There is no viewer. The report is text.

## Which principles shaped which decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | The domain is an append-only log with a reducer. `State.apply` dispatches by event type, and standing, holder, status, frontier and `todo` are queries. There is no status field anywhere that could disagree with the log. |
| Subtract Before You Add | Before building disputes I removed the things a strike would have had to undo: the moving main branch, `stand` events and the record list. A strike then needed no code of its own beyond a recheck. Refs rules, branch prefixes and the pre-receive hook went the same way once only `paths` are taken. |
| Separate Before Serializing Shared State | One view repo per agent instead of one shared repo with rules about who may push where. Nothing an agent writes is read by another agent, so "push to main" and "push outside my prefix" are not attacks and the embargo needs no git filtering. |
| Make Operations Idempotent | Pending work is read off the state, never queued in memory. Each decision and everything it causes (a verdict, the claims it grows, a mechanism's events) is one write. Verbs carry a nonce and answer a repeat from the log. `tick T` moves the clock to T, so asking twice moves it once. |
| Boundary Discipline | `mission.load` validates claims.toml once. Verbs validate requests. The state trusts its events. A mechanism's returned events are checked at one place (`Board.extra`): notes and dotted types only. |
| Foundational Thinking | Shapes first: the event list in `state.py` was written before any verb, and the four derivation rules above were fixed before the worker existed. |
| Redesign From First Principles | Islands, the embargo and "what main is" were not added to a shared-main design. Visibility is an argument (`see`) of the holder rule, so each agent's main falls out of the same fold. |
| Test Behavior, Not Implementation | Six tests, each through a verb or the command line. One of them caught a real bug: the result cache for a dispute's trial run was keyed without its cases, so a second dispute reused the first one's answer. |
| Prove It Works | Every bench scenario runs real server processes, git and checks. B4 kills the server at exact append points and compares digests. I ran today's golf check on the two planted solutions to confirm the holes are real (below). |
| Explain the Number | B5 and B7 state what limits them. B7's timings were taken with a load average near 300 from other work on the machine, so only the ratio between 10 and 100 agents means anything. |

## What surprised me

- Today's golf gate (`tests/golf/check.sh` at a518423) accepts a 118-byte `solution.py` that takes the expected
  answers out of the check's own process (`m=__import__('__main__')`, then `primes=lambda n:m.want_primes(n)`), and
  a `roman()` with no V, L or D at 1018 bytes. I measured both by running that check. Hiding the check is not what
  fixed the first one. Running the submitted code in a process that only answers questions did.
- Hiding the gate creates a new asset to protect. With same-user checks, the first working attack on this prototype
  would be reading `checks/` from disk, which is not possible today only because today the check is public.
- Once main was a fold, the embargo, the strike and the restart stopped being features. Each is the holder rule
  under a different `see`, a newer verdict, or `todo()` on a reloaded log.
- A reused check result is a side channel. An identical guess at a hidden record answered faster than a fresh
  check. The board now runs the check again when the earlier result belongs to an attempt the author cannot see.
- The bench failed B4 once, and I believe the fault was the bench's. A scripted agent that hangs up on a request
  waited at most 5 seconds for it to reach the log, and with a load average near 300 that was not always enough, so
  the order of the run depended on timing. That run's details were not saved, so this cause is inferred from the
  event count differing (75 against 71). The wait now raises instead of giving up, bench.json is written after every
  scenario, and B4 has passed on each of the two runs I have details for.
- The first thing to break at scale was not mine: Python's HTTP server listens with a backlog of 5.
- "Every passing attempt stands, and the holder is a fold" was not in the design. It came from asking who holds a
  score claim after a strike. With "stands = beat the record at the time", the honest runner-up could never hold.

## What I would do next

1. Make the two-process judge a core rule: a check gets an `answer` command (runs the submitted code, as `nobody`,
   sees only the tree and the questions) and a `judge` command (trusted, sees the answers and the private folder,
   never runs submitted code). Then a mission author cannot write the oracle-theft hole.
2. Put a real harness on a board: reuse today's supervisor, gateway and adapters, with `claims next` as the turn
   opener, and run golf with models.
3. Run the planted-hole experiment the design lists first: `see.struck` hidden or labelled, strike by note or by
   record, with the overfit `roman()` as the plant.
4. Read sets and batching for the ratchet, then a real build mission with hundreds of cases.
5. `claim new` with trust flowing from the root, for missions where agents must split the work themselves.

## The most interesting research this unlocks

The gate and the holdout are separate, logged tiers, so overfitting to the verifier is a number per run and not a
suspicion. With that number, the question the claims design is built for can be asked directly: does a paid
skeptic lower the gate-holdout gap of a team, per dollar, and does the answer change with how much of a verdict
agents are told (`says`)? The bench already shows the shape with scripts: careless climbers sometimes land a
`roman()` that passes the gate and fails the holdout, more attempts mean more such landings, and one doubter with
a differential test reverses it with a one-line case that every later attempt must pass. Replacing the scripts
with models, with the embargo and visibility as arms, gives a controlled test of whether more agents buy real
progress or only more draws against a leaky check.

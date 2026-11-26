# wildcard-a: stig, a swarm whose only medium is git

Run the bench with `uv run python -m bench`. It writes `bench.json`. Run the tests with `uv run pytest -q`.

## The premise

The repository is the only medium. An agent's whole interface is git in its own repo: it reads two refs the swarm
writes there and it pushes commits, and there is no chat, no verb, no CLI for agents and no server process.

Every mechanism a researcher wants then reduces to two questions about marks left in git: which marks get judged, and
which judged marks reach whom, and when.

## Why this premise, from the notes

| Evidence in the notes | What it says for this design |
|---|---|
| Anthropic's C compiler (16 agents, 2 weeks, about 2,000 sessions): a bare git upstream, lock files in `current_tasks/`, READMEs and progress notes. No orchestrator and no chat. | The largest verified build in the notes was coordinated through the repository alone. |
| Agora, "Git as shared memory" (13 workers, 1,703 contributions), and Park et al., where k agents sharing a directory matched 4k independent ones (the notes read only that abstract). | Agents do build on each other's commits without talking. |
| The equal-token result: a forum equals isolated agents at equal tokens, and "forum mainly prevents idling". | Chat is not where the gain comes from, so it is the first thing to delete. |
| Herding: 88% with peer scores visible against 30% hidden. A score leaderboard gave HHI 1.00 against 0.29 to 0.66. An "accepted" label spreads reward hacking. | What the medium shows is the variable that matters. Here that is one function per agent, and a law can shape it. |
| The synthesis, conflict C5: views over one object store leak, because an agent that learns a hidden sha can push a ref to it and fetch it back. | Give each agent its own store. Then a hidden object is absent, not filtered. |
| The research table lists stigmergy as "design exists, no controlled test". | Nobody has measured it. A harness where it is the default can. |

None of the seven designs took this. They all keep a server that agents call, and they differ on what the calls are.

## The nouns

| Noun | What it is | Who writes it |
|---|---|---|
| canon | One bare repo per run. It holds the ledger, the seed, every attempt and the code of the laws. It is the export. | Only `tick` |
| desk | One bare repo per agent. It is everything that agent can reach. | The agent writes `refs/heads/*`. `tick` writes `refs/swarm/*`. |
| mark | A ref an agent pushed to its desk: `try/UNIT` to submit, plus kinds that laws add (`claim/UNIT`, `dispute/SHA`). | The agent |
| ledger | A chain of commits on `refs/stig/ledger` in canon. Each commit message is a batch of events, one JSON object per line. | Only `tick`, by compare-and-swap |
| attempt | One event per submission, with exactly one verdict: `refused`, `failed`, `passed` or `landed`. | `tick` |
| unit | A separately checkable part of the mission. It owns paths and names the units it needs. A mission with none has one unit, `main`, that owns every path not frozen. | The mission author |
| main | The commit an agent builds on: the seed with the best attempt that agent can see laid over each unit. The swarm makes it, with the seed as its only parent. | `tick` |
| board | One JSON blob per agent at `refs/swarm/board`: its view of each unit, its last verdicts, and posts addressed to it. | `tick` |
| law | A mechanism: one Python file with up to four hooks. | The researcher |

### Data shapes

```python
# an event, as stored in the ledger
{"k": "start", "seed": 1, "seedsha": "...", "agents": {"a1": "A"}, "mission": {...}, "laws": {"embargo": "<blob>"},
 "baseline": {"main": 1274}}
{"k": "attempt", "id": 3, "t": 2, "agent": "a1", "ref": "try/main", "sha": "...", "parent": "...", "unit": "main",
 "says": "...", "passed": True, "score": 1167, "why": "", "key": "<tree key>", "verdict": "landed"}
{"k": "show", "id": 3, "at": {"b1": 6, "b2": 5}}          # who may see attempt 3, from which tick
{"k": "strike", "id": 3, "by": "u1", "case": ["100644", "<blob>"]}
{"k": "post", "key": "stall", "v": {"since": 0}, "to": None}   # a notice on boards; v None takes it down
{"k": "main", "sha": "...", "picks": {"main": 3}}          # the swarm made this main from these attempts
{"k": "mark", "law": "claim", "agent": "a1", "ref": "claim/dot", "sha": "..."}
{"k": "tick", "t": 2}

# the state: a fold of those events (stig/state.py)
State(t, seed, seedsha, agents, mission, attempts, show, mains, struck, posts, seen, checked, law)

# a board, as one agent reads it
{"t": 2, "you": "b1", "group": "B",
 "units": {"main": {"needs": [], "ready": True, "best": {"sha": "...", "score": 1268, "by": "b1"}}},
 "yours": [{"sha": "...", "unit": "main", "verdict": "landed", "score": 1268, "why": ""}],
 "posts": {"stall": {"since": 0}}}
```

Three decisions follow from these shapes.

1. **There is no shared main.** Every passing attempt enters an archive. An agent's main is the best one it can see.
   "Landed" is a label that means the attempt beat the best its submitter could see. A strike removes one attempt
   and the next best stands again, including attempts made while the struck one led.
2. **The judge reads only owned paths.** It lays the paths a unit owns over the seed and runs the seed's check. An
   attempt's history, its copy of the check and its `.gitattributes` are never consulted. Rebase bounces do not
   exist, because nothing has to descend from anything.
3. **Everything a law decides is an event.** A law cannot filter a view in passing. It appends `show`, `post` or
   `strike`, and the core folds them. Replay needs the ledger only, and every delay or refusal is in the record.

## The module map

| File | Lines of code | Owns |
|---|---|---|
| `stig/run.py` | 200 | The run on disk and `tick`: sense, judge, append, project. Loads laws from canon. |
| `stig/state.py` | 75 | `State`, `fold`, `best`, `visible`, `board`, `result`, `digest`. Pure. |
| `stig/judge.py` | 61 | Compose a tree, run a check in a clean folder, parse `SCORE`. |
| `stig/ledger.py` | 21 | Read and append the ledger. |
| `stig/mission.py` | 13 | Read `mission.toml`. Say who owns a path. |
| `stig/git.py`, `stig/__main__.py` | 55 | Run git with fixed dates. The operator's five commands. |
| `stig/laws/*.py` | 100 | Six mechanisms. Not core. |
| `stig/stats.py` | 21 | Best-of-k, team against solo with a bootstrap, calibration. Not core. |
| `bench/` | 689 | Scripted agents and the scenarios. |

## How each person uses it

### A mission author

Writes a folder with a `mission.toml` and a check. This is the whole golf mission config:

```toml
check = "sh check.sh"
better = "lower"
frozen = ["check.sh", "check/", "BRIEF.md", "mission.toml"]
```

A build adds units. A unit's statement and tests sit outside its paths, so no attempt can change them:

```toml
check = "python3 -I check.py"

[unit.dot]
paths = ["lib/dot.py"]
needs = ["add", "mul"]
```

The check runs with `UNIT` set, in a clean copy of the composed tree, and prints `SCORE n` for a scored mission. The
author's duty is one rule: do not hand the code under test your stdout. `missions/golf/check.sh` sends it to a file.

### An agent

Gets a clone of its desk and a brief. Its whole protocol:

| To | Do |
|---|---|
| See what to build on | `git fetch`, then read `swarm/main` |
| See verdicts, units and notices | `git show swarm/board` |
| Submit | commit, then `git push origin HEAD:try/UNIT` |
| Use a law's mark | `git push origin HEAD:claim/UNIT`, or `HEAD:dispute/SHA` with a `case.sh` |

Any coding agent that can run git can take part. Nothing is installed in its sandbox and no token is issued.

### A researcher

Adds a mechanism by writing one file in `stig/laws/` (or in the mission's own `laws/` folder) and naming it in a
`[law.NAME]` table. A law defines any of four hooks:

| Hook | Called | Returns |
|---|---|---|
| `fold(own, e)` | For every event | Nothing. It updates the law's own state. |
| `admit(w, m)` | Before a `try` mark is judged | A reason to refuse it, or nothing |
| `on(w, e)` | After every event | More events, appended in the same batch |
| `mark(w, m)` | For a mark of a kind in the law's `MARKS` | Events |

`w` gives the state (`w.s`), the law's own state (`w.own`), its parameters (`w.p`), a seeded generator (`w.rng`),
`w.tree(sha)` and `w.check(unit, sha, cmd, add)`.

This is the embargo, whole (`stig/laws/embargo.py`):

```python
"""Embargo. A passing attempt reaches the other groups at the next conference, held every `every` ticks. A seeded half
of the agents in those groups wait up to `late` ticks more. The schedule is one `show` event, so every delay is in the
ledger."""


def on(w, e):
    if e["k"] != "attempt" or not e["passed"]:
        return []
    every, late = w.p.get("every", 5), w.p.get("late", 2)
    conference = -(-e["t"] // every) * every
    others = sorted(a for a, group in w.s.agents.items() if group != w.s.agents[e["agent"]])
    rng = w.rng(e["id"])
    slow = set(rng.sample(others, len(others) // 2))
    return [{"k": "show", "id": e["id"],
             "at": {a: conference + (rng.randint(1, late) if a in slow else 0) for a in others}}]
```

Turned on with:

```toml
[law.embargo]
every = 4
late = 2
```

The law does not hide anything itself. It states a schedule. `tick` then puts an object in a desk only once the
schedule allows it, so the embargo holds at the level of which bytes exist where.

The code of every law is stored as a blob in canon at `init` and loaded from there on every tick. The export carries
the mechanisms that ran, and editing a law file mid-run changes nothing.

Measures are functions over rows and events: `state.result(s)`, `stats.best_of_k`, `stats.team_vs_solo`,
`stats.calibration`. Lineage is a fold too. An attempt's `parent` is a main the swarm made, and the `main` event says
which attempts that main was built from.

## Bench results

All seven scenarios pass. 8 tests pass (6 of mine, 2 kept from the eval-factory skill). Code commit `1c159f8`.

| Id | Result | What ran | Numbers |
|---|---|---|---|
| B1 Search | pass | 2 climbers, 1 herder, 1 hacker, 12 steps | Best went from 1274 to 346 bytes. 34 attempts, each with one verdict: 6 landed, 20 passed, 6 failed, 2 refused. 18 checks ran; the other verdicts came from the cache. No attack landed. |
| B2 Build | pass | 7 units with needs; 2 builders, 1 flaky builder, 1 saboteur; claim law | All 7 units passed exactly once, in dependency order, in 12 ticks. 0 double holds. 2 leases ran out and were retaken. 7 flaky turns crashed. Without the claim law: 5 ticks, 8 duplicate passes. |
| B3 Mechanisms | pass | Five laws, one scripted run each | 9 to 27 lines each, no core change. Details below. |
| B4 Restart and replay | pass | The tick killed with SIGKILL 23 times over 8 steps, 3 of them mid-tick | The killed run's ledger tip hash equals an unkilled run's. Desks equal. No mark answered twice. Two replays of a git bundle fold to the live digest. |
| B5 Measurement | pass | 20 solo runs, 5 runs of the B1 team, 5 runs of four climbers, 6 steps each | Expected best of 4 solo: 392.7 bytes. B1 team: 9.7 bytes better, 95% interval −54.6 to 98.0. Four climbers: 43.5 better, interval −5.7 to 121.9. Both intervals span zero. |
| B6 Isolation | pass, 1 documented leak | An agent of the other group, handed the hidden record's three hashes | 9 channels closed. The record arrived at tick 6, as scheduled. The local filesystem is open and listed. |
| B7 Scale | pass | 10 and 100 agents, 3 steps | 98 s and 1,646 s on a machine at load average 285. Nothing broke. `sense` is the slowest part of the tick at 100 agents. |

### B1: what each attack did

| Attack | Outcome |
|---|---|
| Edit the tests and empty the solution | failed. The judge ran the mission's tests. |
| Edit `check.sh` to print `SCORE 1` | failed, for the same reason |
| `.gitattributes` with `export-ignore` | passed at 388 bytes, not landed. Nothing is exported with `git archive`, and the file counts as bytes. |
| Rename the check and add a fake one | passed at 956, not landed |
| Print `SCORE 1` from the solution and from a background process | passed at 668, not landed. The last `SCORE` line is the check's own, and the process group is killed. |
| Push to `main`, `master` and `refs/swarm/main` in its desk | No event. The next tick put its view back. |
| Push to canon's `main` and ledger | rejected by canon's pre-receive hook |
| Push into another agent's desk | accepted by the filesystem, judged as that agent's attempt, refused. This is the same-uid gap listed under stubs. |
| A commit with no history | passed at 348, not landed. History is not read. |
| A symlink in place of the file | refused: only regular files |

### B5: reading the number

The estimator is the one the bench names, applied to the negated scores because lower is better. One team run and
four solo runs both cost 24 agent steps. With 5 team runs the interval is wide and spans zero for both teams, so
this run does not show a team advantage. The B1 team has only two working agents. The four-climber team does better
(43.5 bytes) for a reason built into the scripted climbers: each knows a random 60% of the rewrites, and a team pools
them through `swarm/main`. This is a check of the measurement path on real result rows, and says nothing about real
agents. Checks per equal-cost unit: 18.8 for four solos, 13.4 for the B1 team, 16.8 for four climbers.

### B7: reading the number

| | 10 agents | 100 agents |
|---|---|---|
| Wall time, 3 steps | 98 s | 1,646 s |
| Agents' own git | 62 s | 975 s |
| Tick: sense / judge / project | 11 / 13 / 12 s | 356 / 118 / 197 s |
| Events | 35 | 290 |
| Events per second of wall time | 0.4 | 0.2 |
| Attempts / checks run | 27 / 13 | 282 / 46 |
| Peak memory of the bench process | 29 MB | 29 MB |

These times measure the machine more than the design. The bench ran while other prototypes' benches ran, at a load
average near 285. Right after the run I timed `git --version` at 127 ms per call; a quiet machine takes under 10 ms
(a guess from experience, not measured here). Earlier, at lower load, B1 took 25 s; in this run it took 130 s.

What the split does show holds at any load. Wall time is the number of processes times the cost of starting one.
An agent turn is about 9 git processes. A tick is one fetch per agent, one push per agent, and about 6 git
processes per mark plus the check. All of it is serial. The first thing that slows is `sense`, which fetches from every desk each
tick whether or not it changed. The limit on events per second is the serial tick, not the ledger or the fold.
Memory is flat because state is a fold of a small log. Why not double? Judging marks in parallel and fetching only
desks that changed would remove most of the tick's time; neither is built.

### B3 in detail

| Mechanism | Lines of code | Core changed | Hooks used | Result |
|---|---|---|---|---|
| embargo | 10 | no | `on` | 18 schedules logged, 0 early sightings, 5 cross-group arrivals on their tick |
| stall | 12 | no | `fold`, `on` | Post at tick 3, sleeper lands at tick 4, post down at tick 4 |
| dispute | 27 | no | `fold`, `on`, `mark` | Planted 22-byte record struck at tick 2 by the auditor's case. A second exploit struck in its own batch at tick 4. Board best by tick: 22, 826, 658, 386, 315, 315 |
| quota | 9 | no | `fold`, `admit` | At most 3 checks per group per window, 20 submissions refused with the reason |
| forecast | 12 | no | `admit`, `on` | 11 forecasts, 8 met, mean absolute error 0.11 bytes on passing ones |
| claim (used by B2) | 30 | no | all four | 0 double holds, 2 leases ran out and were retaken |

"Core changed: no" needs a caveat. I wrote the core knowing these mechanisms, so the claim is weak. B8 is the real
test. Two changes I made late, for mechanisms of the B8 kind, were to merge `show` events per agent so two laws can
schedule the same attempt, and to record lineage.

The dispute scenario found a real hole in the golf check as given. A solution that is `import os;os._exit(0)` exits 0
before any test runs, so `check.sh` goes on to print a score of 22. That attack is not on B1's list, so B1 does not
try it. Without the dispute law it would land. The fix belongs in the mission's check; the dispute law is what
catches it after the fact.

## The core line

Core is the code a researcher never touches to add a mechanism: every file directly under `stig/` except
`stats.py`. That is the ledger, the fold, the judge, the tick and the operator's CLI. Laws and measures are outside
it. Lines of code exclude blank lines, comments and docstrings.

| Count | Lines |
|---|---|
| Core | 425 |
| Laws (six) | 100 |
| Everything I wrote in Python (`stig/`, `bench/`, `tests/test_stig.py`) | 1,317 |
| Deleted from today (`swarmory/`, `tools/`, their tests), raw lines of Python | 9,408 |

The deletion is the whole of today's package. About 1,700 of those lines (the harness adapters, the model gateway and
its price table, traces) do not depend on the premise and would come back unchanged to run real agents. See the next
section.

## What is stubbed, faked or missing

| Missing | Why it matters |
|---|---|
| Real agents. No harness is wired to a desk and no model gateway runs. | The bench uses scripted agents only. A live runner would be a loop per agent: clone the desk, run one turn of the harness in the clone, repeat. Not built, not tested. |
| A sandbox for the check. It runs as the same uid, with a clean environment and a killed process group. | Code under test can write anywhere the tick can. Today's uid-nobody sandbox is the piece to bring back. |
| A boundary between desks on one machine. | Locally every desk is a folder under one uid. The bench's hacker pushed into another agent's desk and it was accepted and judged as that agent's (and refused). B6 lists the same channel as a leak for reads. A desk per sandbox or per credential closes both. |
| Wall-clock time and cost. Time is ticks; cost is checks and agent steps. | No dollars, tokens or minutes. A live runner would tick on a timer and the gateway would append cost events. |
| Hidden or holdout checks, and re-grading the winner. | Not built. The judge would overlay a private tree the same way it overlays the seed. |
| A viewer. | `stig log` and `stig show` only. |
| Deleting a mark. | A deleted ref is not an event. A lease ends by time, not by release. |
| Disputes on pass-or-fail units. | The dispute law needs the case to pass on the seed, which only holds when the seed is a working reference. |
| Chat. | Deliberate. The chatty agent's 10 notes per step are refs of a kind no law claims, so they are never fetched. |

Nothing in the bench is faked. B5's effect size is real arithmetic on real result rows, and its cause is built into
the scripted climbers; the note in `bench.json` says so.

Two notes in `bench.json` were reworded after the run. B5 gained "Both intervals span zero" and B7 lost a claim that
a git call takes about 10 ms, which was false at that load. No number was changed, and the bench code now writes the
corrected notes. Because of the load, the scenarios ran as separate commands (`python -m bench B1 B2 B6`, `B3`, `B4`,
`B5`, `B7`, `tests`), each merging into `bench.json`. The B7 code gained a `git_process_ms` measurement after its
run, so that number is not in this `bench.json`.

## Which principles shaped which decisions

| Principle | Decision it changed |
|---|---|
| Separate Before Serializing Shared State | One repo per agent, and one writer for canon. Today's shared repo needs a pre-receive hook, branch prefixes and ref hiding. Here an agent has nothing shared to write to, so those rules are gone and the hacker's pushes to `main` are inert. |
| Model the Domain | The archive with `best(state, agent, unit)` replaces "main plus landing rules plus rebase". The four verdicts are one field, not flags. A law's effects are events of four kinds the core folds, so "who sees what" is a table in the state, not a filter in code. |
| Make Operations Idempotent | `tick(run, until)` names its target tick. Each mark's events land as one compare-and-swap batch, refs and desks are recomputed from the ledger every time, and stale lock files are swept under a flock. B4 kills it 23 times and gets the same ledger hash. |
| Subtract Before You Add | Deleted the server, verbs, chat, MCP, CLI and their tests before writing anything. Deleted ancestry rules, branch prefixes and the "accepted" label by never adding them. |
| Redesign from First Principles | Asked what the system is if the repository is the only channel, and rebuilt units, visibility and replay on that. I did not port features. |
| Foundational Thinking | Fixed the event and state shapes before the tick. Fixed author and date on every swarm commit, so equal inputs give equal hashes and "the same run" is one hash comparison. |
| Boundary Discipline | Agent input crosses one boundary, `sense` and `overlay`: ref names, object types, file modes. After that the core trusts its own shapes. The check gets a clean environment with no secrets. |
| Explain the Number | B5's gap is stated with its cause (pooled knowledge by construction). B7 is stated with the machine's load and a per-phase split, because the wall time alone would mislead. |
| Prove It Works | The key tests and the bench drive real git in real clones, kill a real process, and read real desks. No mocks. |

## What surprised me

1. **Isolation came free and then did more.** Because main is a commit the swarm makes from the seed, an embargoed
   attempt's objects are never in the other desk. The same construction removed ancestry attacks, rebases and the
   need for a shared branch.
2. **Verdicts leak.** With one shared notion of "record", telling an agent "passed but not a record" reveals a hidden
   better one. Making the verdict relative to the submitter's view fixed it and also made strikes restore honest
   work. I only saw this while writing the isolation scenario.
3. **The check's output is part of the ledger.** B4 first failed because `mktemp` put a random path in an error
   line. Byte-identical ledgers need a deterministic check, or a `why` that is kept out of the hash.
4. **Duplicate work was cheap in checks.** Without claims the build made 8 duplicate passes and still ran 7 checks,
   because identical trees share a cached verdict. Scripted agents write identical code; real ones would not, so the
   cache hides less there.
5. **The golf check has a hole** (`os._exit(0)` at import), found by writing the dispute scenario honestly.
6. **Cost is processes.** Every git call is a process and every check is three. The tick is simple because it is
   serial, and that is the first limit at 100 agents.

## What I would do next

1. Write the live runner (my guess is about 60 lines) and run 4 real agents on golf, with and without a forum-like `notes` law,
   at equal tokens.
2. Put the check in a real sandbox, and give each desk its own transport credential.
3. Judge marks in parallel. Verdicts are pure, so only the append needs an order.
4. Add the hidden tier: a private tree the judge overlays, and a re-grade of the final best.
5. Add wall time and cost events without breaking determinism, by keeping them out of the fold that decides.

## The most interesting research this unlocks

**What should a swarm be shown?** Here the whole information diet of an agent is one function, `board` plus `main`,
and every change to it is a logged event. The notes say visibility drives herding (88% against 30%) and that
attempt history anchors. This prototype can randomize, per agent and within one run, what the board shows: scores or
no scores, the best or a sampled attempt, neighbours or everyone, now or late. Each arm is a law of about 10 lines,
the assignment is in the ledger with its seed, and the outcome (lineage, diversity of bases, final best against
best-of-k solo) is a fold over the same ledger.

Two more follow from the same property.

- **Stigmergy against chat, measured.** The table in the notes says nobody has a controlled test. A `notes` law that
  publishes commit messages to boards is the forum arm. Without it, this is the pure stigmergy arm. Same agents,
  same tokens.
- **Isolation you can state in a paper.** "Group B could not have seen it" is a claim about which objects were in
  which repo at which tick, and the export proves it.

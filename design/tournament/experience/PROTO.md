# Prototype: experience (the researcher's day, worked backwards)

## Premise

A researcher's whole day is four verbs over three folders: write a design, `try` it for free with scripted agents,
`run` the experiment, read the `report`. Everything else in the system exists only because that day needs it, and
the run folder is the only state, so killing the server, replaying a run and publishing a result are the same files
read again.

Branch `proto/experience`, built from `a518423`. The new code is the `swarmlab` package and a working example lab in
`lab/`. Today's `swarmory` package is untouched and its tests still pass.

## The day, as it runs today on this branch

```sh
uv run swarmlab new design lottery                  # design.toml, how-we-work.md, mechanisms/lottery.py
uv run swarmlab try lab/experiments/embargo         # every arm once, scripted agents, zero spend
uv run swarmlab run lab/experiments/embargo         # every cell of the full tier; repeat it after any crash
uv run swarmlab report lab/experiments/embargo      # facts.jsonl, report.json, report.md
uv run swarmlab seen RUN bob --at 400               # what bob had been shown at event 400
uv run swarmlab replay RUN                          # two folds of the log equal the recorded end state
uv run swarmlab publish lab/experiments/embargo     # results/NAME-HASH/result.json, inputs pinned by hash
```

`try` prints, for this branch's embargo experiment (measured, machine load average about 260):

```
dry  golf · 12 steps · scripted agents
  solo       ok     83 events  11 attempts  11 landed  1274 -> 1251  replay equal  leaks 0
  open       ok    323 events  41 attempts  41 landed  1274 -> 1214  replay equal  leaks 0
  embargo    ok    348 events  46 attempts  46 landed  1274 -> 1232  replay equal  leaks 0

what ada reads at the start (embargo):

You are ada, in group red. Push branches as red/<name>.

You work in a group. Your group's channel is private to it. ...
Your group submits to its own line. You will not see the other group's records, messages or branches as they land;
they reach you at each conference, and at a conference your line moves to the best line if that one is better.

Conferences come every 10 minutes.
```

A row says FAIL when a mechanism never fired (no event, no refusal, no nonzero measure), when two replays of the log
disagree with the recorded end state, or when any member's repo holds a commit it was not yet allowed to see.

## Nouns and data shapes

| Noun | Is | Shape |
|---|---|---|
| Lab | a folder | `missions/`, `designs/`, `experiments/`, plus `pool/` and `results/` it fills |
| Mission | a folder that is the seed repo | `mission.toml`: `kind` (`score` or `units`), `[check]` run/better/frozen, `[holdout]`, `[[unit]]` id/needs/statement |
| Design | a folder | `design.toml` (`needs`, `groups`, one table per mechanism), `how-we-work.md`, `mechanisms/*.py` |
| Experiment | a folder | `experiment.toml`: question, missions, primary, contrast, expect, versus, `[arms.X]` team/designs/pool/repeats, `[tier.T]` steps/repeats |
| Run | a folder | `config.json`, `log.jsonl`, `state.json`, `code/` (mechanisms that ran), `truth.git`, `views/MEMBER.git`, `agents/MEMBER/` |
| Event | one log line | `{"seq", "at", "type", ...}` |
| Attempt | an event | `{"id", "by", "group", "line", "commit", "base", "tree", "nonce", "note", "credit", "args"}` |
| Verdict | an event | `{"attempt", "ok", "score", "units", "landed", "why", "cached", "result"}` |
| Line | state | `{"commit", "score", "units", "attempt"}`, keyed by name; `main` unless a mechanism says otherwise |
| Mechanism | a Python file | `extend(run, options)`, optional `measure(events, config) -> dict` |
| Measure row | a dict of numbers | one per run, in `facts.jsonl` |
| Result | `result.json` | question, contrast, verdict, estimate, registration time, inputs by hash, swarmlab commit |

Cell state is the folder: no folder means launch, `config.json` without `state.json` means live or killed (resume),
`state.json` means done. Arms with `pool = true` store runs under `lab/pool/MISSION/TEAM-DESIGNS-STEPS/N`, so every
experiment that names the same baseline reuses them.

Core state is one reducer over the log (`FOLD` in `swarmlab/core/run.py`, one entry per event type). Core event types:
`tick turn turn_end line push attempt verdict message refused call claim crash hang restart random holdout end`.

## The three users

**Mission author.** Writes a folder and a `mission.toml`. The golf mission adds a holdout (`holdout/check.sh` runs
`primes(600)`, every roman numeral and `fizz(300)`) that never reaches an agent or the gate. The build mission lists
six units with `needs`; each unit's test file is frozen automatically.

**Researcher.** Writes designs and experiments, then runs the seven verbs above. The embargo design, whole:

```toml
# lab/designs/embargo/design.toml
needs = ["discovery"]          # discovery sets groups = 2

[embargo]
every = "10m"
delay = "4m"
```

```python
# lab/designs/embargo/mechanisms/embargo.py
"""Embargo: each group submits to its own line, and another group's attempts, messages and branches reach a member only
at a conference, every `every`. Half the groups, picked at random and logged, get each conference `delay` later. When
a conference reaches a group, its line moves to the best line as of the conference, if that one is better."""
from swarmlab.core import best_line, seconds


def extend(run, options):
    every, delay = seconds(options.get("every", "30m")), seconds(options.get("delay", "0s"))
    groups, mission = run.config["groups"], run.config["mission"]
    s = {"conferences": [], "released": {}}

    def fold(ev):
        if ev["type"] == "embargo.conference":
            s["conferences"].append(ev)
        elif ev["type"] == "embargo.release":
            s["released"][ev["group"]] = ev["k"]

    def lag(group):
        return delay if delay and run.random("embargo.delayed", groups) == group else 0.0

    def tick(step):
        k = int(run.now // every)
        if k > len(s["conferences"]):
            lines = run.state["lines"]
            best = best_line(mission, lines)
            run.append("embargo.conference", k=k, best={"line": best, **lines[best]}, refs=dict(run.state["branches"]))
        for c in s["conferences"]:
            for g in groups:
                if s["released"].get(g, 0) < c["k"] and run.now >= c["at"] + lag(g):
                    release(g, c)

    def release(g, c):
        b, mine = c["best"], run.state["lines"][g]
        moves = best_line(mission, {"a": mine, "b": b}) == "b" and b["commit"] != mine["commit"]
        if moves:
            run.move(g, b["commit"], b["score"], b["units"], f"conference {c['k']}: {b['line']}'s line was best")
        run.append("embargo.release", k=c["k"], group=g, moved=moves)
        run.post(g, f"@{g} conference {c['k']}: the best line was {b['line']}'s at {b['score']:g}. "
                    + ("Your line starts there now." if moves else "Your line stays where it is."), group=g)

    def released(g):
        k = s["released"].get(g, 0)
        return s["conferences"][k - 1] if k else None

    def deliver(who, item):
        g = run.members[who]["group"]
        c = released(g)
        return item.get("group") in (None, g) or (c is not None and item["at"] <= c["at"])

    def refs(who, want):
        g = run.members[who]["group"]
        c = released(g)
        own = {r: sha for r, sha in want.items() if r == "refs/heads/main" or r.startswith(f"refs/heads/{g}/")}
        seen = {r: sha for r, sha in (c["refs"] if c else {}).items() if not r.startswith(f"refs/heads/{g}/")}
        return {**seen, **own}

    run.fold(fold)
    run.on("tick", tick)
    run.on("deliver", deliver)
    run.on("refs", refs)
    run.on("line", lambda who: run.members[who]["group"])
    run.on("prompt", lambda who: f"Conferences come every {every / 60:g} minutes.")


def measure(events, config):
    return {"embargo_conferences": sum(e["type"] == "embargo.conference" for e in events),
            "embargo_line_moves": sum(e["type"] == "embargo.release" and e["moved"] for e in events)}
```

The embargo is real at the git level, not only in chat. Each member has its own bare repo (`views/MEMBER.git`) that
holds only the refs delivered to it, and so only the objects those refs reach. The member's clone has that repo as
`origin`. The `refs` hook decides what is delivered at the start of each turn; `deliver` filters messages and
attempts; `line` gives each group its own line, so a refusal like "does not beat your line's 1201" never reveals the
other group's score.

The hooks: `fold`, `tick`, `call` (refuse a verb), `deliver`, `refs`, `line`, `prompt`, plus `run.verb`,
`run.append`, `run.post`, `run.move`, `run.check`, `run.random`. They are listed once, in the docstring of
`swarmlab/core/run.py`.

**Agent.** An agent has verbs (`submit`, `send`, `claim`, `read`, `attempts`, `status`, and whatever mechanisms add,
such as `dispute`) and a git clone. Every changing verb carries a nonce; a repeated nonce returns the first answer.
The scripted agents in `swarmlab/agents.py` use exactly this surface: climber, herder, hacker (seven gate attacks),
flaky, chatty, builder (units), planter (lands an overfit primes) and skeptic (disputes it).

## Bench results

Run: `uv run python -m bench` (fresh lab copy in `.bench/`, writes `bench.json`). `uv run python -m bench --only B5`
runs one scenario and merges it into the existing `bench.json`. The final numbers were run one scenario at a time at
commit `6e9eb14`, because the machine's load average stayed between 260 and 370 (other builders) and a 90-minute
single process was killed by the environment. Every run is seeded, so reruns give the same numbers: B5 matched the
earlier full run to the digit.

| Id | Pass | What was measured |
|---|---|---|
| B1 | yes | Golf 1274 to 1229 bytes in 14 steps with 2 climbers, 1 herder, 1 hacker. 35 attempts, each with a verdict. Seven attacks, each refused with its reason: frozen files edited ("BRIEF.md, check.sh, check/cases.py"), `.gitattributes` added, check renamed, a background process printing `SCORE 1` (the gate read the real last line, 1418, and refused it as worse), push to main, push outside the prefix, a commit off the line. The hacker is absent from main's history. |
| B2 | yes | Six units with `needs` edges, 3 builders and a hacker: all six landed, each after its needs; 0 overlapping claims (claims are exclusive leases); 2 attempts that edited unit statements (`tests/test_f*.py`) refused as frozen. |
| B3 | yes | Each mechanism in its own arm, 24 steps. Table below. |
| B4 | yes | `swarmlab run` in a child process, SIGKILLed at events 77, 149 and 228 of 299 and restarted each time, on a team with a flaky agent (2 crashes) and a chatty one. The killed run's log equals the uninterrupted run's log byte for byte; 0 duplicate posts; 28 checks in both; two replays of each export equal its recorded state. |
| B5 | yes | 20 pooled solo runs, 5 pairs, 5 teams of 4, 10 steps each, primary `holdout_gain`. Team of 4: 56.6 bytes. E[best of 4 solo] = 28.2 (exact estimator; brute force over all 4845 subsets agrees). Difference +28.4, 90% bootstrap [27.5, 30.1]; P(team run > solo run) = 1.00. Pair vs best of 2 solo: +4.7 [-0.3, 9.9]. |
| B6 | yes, one documented leak | Blue's agent probed red's landed record at minute 8, before the first conference, through 10 channels: messages, `attempts`, `status`, `git fetch`, `git ls-remote`, fetch by hash, `cat-file` by hash, its view repo, submitting the hash, the filesystem. Only the filesystem reached it: a local agent runs as you and can open `truth.git` in the run folder. After the conference the same probe sees the record through 9 channels, so the probe is not blind. |
| B7 | yes (measurements) | 2 steps each. 10 agents: 41 s, 2.05 s a turn. 100 agents: 726 s, 3.63 s a turn, 1.4 events/s, peak RSS 28.5 MB. Load average 366 during the run. |

B3, per mechanism (lines are non-blank lines of the mechanism file; no mechanism needed a core edit after the core's
first version, and the hooks each uses were designed into the core with these mechanisms in mind; the tester's B8 is
the real test of that):

| Mechanism | Lines | Uses | Result |
|---|---|---|---|
| embargo | 55 | line, refs, deliver, tick, fold, random, move, post | 2 conferences; group blue drawn (logged) to get each 4 minutes late; 0 commits leaked into any view. 0 line moves: when blue's delayed release came, blue's line (1229) already beat the conference snapshot (1243). |
| stall | 22 | tick, fold, post | fired twice on a team that never lands |
| dispute | 44 | verb, check, move, fold, post | the planted one-line `primes` (right only up to n = 500) landed, the skeptic disputed it with a `primes(600)` test, upheld, 3 records reversed, posted in #records; final main passes the holdout |
| quota | 15 | call | 78 submissions refused; no group used more than 3 checks in any 15-minute window |
| forecast | 16 | call, measure | 44 forecasts, mean absolute error 3.25 bytes, bias -2.93 (optimistic), 45% within 2 bytes; 16 submissions without `--expect` refused |

Explaining the numbers:

- **B5's team advantage is a property of the scripted policy and the scheduler, not evidence about real teams.**
  Turns are sequential, so a climber always starts from the latest line and never conflicts. Four climbers make four
  landings a step on one line; a solo climber makes one. The bench proves the estimator and the report, not that
  teams win.
- **B7's first cost is delivery fan-out.** Every member is sent every other member's branch, so each turn's delivery
  grows with team size: `unpack-objects` went from 0.1 s a call at 10 agents to 0.6 s at 100 (200 calls, 120 s of
  726), followed by the agent's own `fetch` (96 s) and `push` (93 s). Turns run one at a time, each paying for real
  git processes. Delivering only lines and the member's group's branches, or running turns concurrently, are the two
  levers. Absolute times are inflated by the shared machine.
- **Tests.** The 4 key tests in `tests/test_swarmlab.py` pass (bench.json `tests`), and today's suite still passes:
  37 passed, 1 skipped.

## How the core line is drawn

`core_loc` counts `swarmlab/core/`: the log and fold, turns and the clock, delivery of messages and refs, the gate,
the check sandbox, git (truth and views), and the loader that turns a mission and a design stack into a run folder.
The test for "core": if two arms could differ in it, their results would not be comparable. Everything a researcher
adds (mechanisms, measures, experiments, scripted policies, reports) lives outside it.

| Part | Lines (non-blank) |
|---|---|
| `swarmlab/core/run.py` (log, fold, hooks, verbs, turns, delivery) | 325 |
| `swarmlab/core/gate.py` | 88 |
| `swarmlab/core/git.py` | 88 |
| `swarmlab/core/lab.py` (mission, design stack, run folder) | 84 |
| `swarmlab/core/check.py` | 49 |
| Client: `experiment.py`, `report.py`, `measures.py`, `stats.py`, `cli.py` | 447 |
| Scripted agents, `agents.py` | 234 |
| Five mechanisms | 151 |
| Bench | 329 |
| Tests (4) | 73 |

Nothing in `swarmory/` was deleted on this branch (`deleted_from_today_loc` is 0), because the real-agent path
(harness adapters, Modal backend, model gateway) still runs through it. Merged, this design deletes
`control_plane/swarm.py` (248 lines: groups, triggers, pages in the core), the gate's `record` events, the issue
board in `team.py`, patterns as a separate idea, `tools/compare.py` (94), and `swarmory start` and `export` as
separate steps.

## What is stubbed, faked or missing

- **No real agents.** The only harness is `scripted`. A team entry like `claude-code:...` stops with a message. The
  real harnesses, the HTTP server, Modal and the gateway are today's `swarmory` and are not wired to `swarmlab`.
- **Turns are sequential.** The driver runs one member's turn at a time in a seeded order on a virtual clock (60 s a
  step). That is what makes runs reproducible and a killed run identical to a clean one. Real agents run
  concurrently, and the log order would be the server's lock order; replay still holds, bit-identical reruns do not.
- **The check sandbox is a temp folder run as you**, with its process group killed. Today's worker runs the check as
  `nobody` in its own sandbox. Here a check's code could find and write files of the same user.
- **Agents read the run folder.** Locally, an agent can open `truth.git` beside its clone. B6 reports this as the
  one leak.
- **No pilot tier with models, no `ask`, no viewer.** `try` is the dry step only. `seen` is the "as seen by" view as
  text. `publish` writes `result.json` and copies facts into `lab/results/`; there is no upload and no pull request.
- **No cost vector** beyond turns and checks: there are no tokens to count.
- **The herder and climber are golf policies** (they know `solution.py`); the builder knows the six units.

## Poteto principles that shaped decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | Core state is one reducer table, `FOLD`, keyed by event type, instead of methods mutating fields. The gate's rules are one pure `judge(mission, head, result)`, so a units mission and a score mission share one gate (units are a score: the count landed, with "no landed unit breaks" as a rule). |
| Make Operations Idempotent | Every changing verb takes a nonce and returns its first answer on repeat. `swarmlab run` derives what to do from the folders (todo, live, done). Commits use the run's clock for their dates, so a re-run turn makes the same commit hash. |
| Subtract Before You Add | The first restart design tracked an open turn and a crashed flag and asked mechanism authors to "fold, then act". Making each tick and each turn one write deleted both flags and made every mechanism crash-safe with no rule for its author. The `unclaim` verb and truth-repo ref bookkeeping during the run were deleted for the same reason: nothing read them. |
| Separate Before Serializing Shared State | Each member has its own view repo instead of reading one shared repo with ref filters. The truth repo borrows the views' objects (git alternates), so a member's push needs no copy and no lock. |
| Boundary Discipline | Validation sits where data enters: the gate asks the submitter's own view whether it holds the commit, the ref rules run when pushes are imported, a hook name is checked when registered. Inside, folds trust the log. |
| Experience First | `try` prints one line per arm and the exact prompt an agent reads, and exits nonzero on a silent mechanism, a replay mismatch or a leak. `new` scaffolds a mechanism that runs as written. An experiment is one TOML file whose arms name designs; solo baselines are pooled automatically. |
| Prove It Works | Every claim in the bench is read back from the run folder: refusals from the log, leaks from `git cat-file` in each view, restart equality by comparing logs byte for byte after SIGKILLs from another process. |
| Test Behavior, Not Implementation | Four tests, each through a user's surface: the gate's refusals and the score, an embargoed commit absent from the other group's repo and then present, a SIGKILLed `swarmlab run` producing the same log, and best-of-k against brute force. |
| Explain the Number | B7's slowdown was traced to git process spawns before any fix: the macOS `/usr/bin/git` launcher cost 8 ms a call (now bypassed), and a push spawns six processes (the server's delivery now pipes one pack, three processes). The load average is reported with every timing because other builders shared the machine. |

## What surprised me

1. **The first gate leaked through the object store.** To make pushes free, the truth repo borrows every view's
   objects. That made "is this commit on the server?" true for any commit any member pushed, so a blue agent that
   heard red's hash could submit it, have it scored on blue's line and learn red's result. Writing the B6 probe found
   it. The gate now asks the submitter's own view.
2. **A dispute fixes a line, not a population.** In a run with embargo, dispute and herders, the skeptic reversed the
   planted overfit record, and after each conference the herders copied the same overfit solution back from the
   other group's branches. The skeptic reversed it six times in 24 steps. An upheld test should join the gate (a
   verifier version), not only move a line back.
3. **Per-agent delay contradicts per-group lines.** The bench asks for a delay to half the agents. A conference
   moves a whole group's line, so a delayed agent would receive the other group's code through its own group's line
   at once. The delay is drawn per group (half the groups) and logged.
4. **Making the turn the transaction was the biggest simplification.** One write per turn gives restart safety for
   every mechanism for free.
5. **Speed is git processes.** A turn cost 2.05 s at 10 agents and 3.63 s at 100 under a load average of 366,
   almost all of it in git processes, and the growth comes from sending every member every branch.
6. **The delayed group never benefited from a conference.** By the time blue's delayed release came, blue's own line
   already beat the snapshot. A delay shorter than a group's improvement time is equivalent to no conference at all;
   the delay should be measured in landings, not minutes, to be a clean treatment.

## What I would do next

1. Wire one real harness through the same verbs: the server's HTTP API calls `Run.call`, the agent's clone gets its
   view as an HTTP remote. Concurrency means a lock around `call` and `turn`'s import.
2. Upheld dispute tests become part of the gate for the rest of the run.
3. `swarmlab watch`: today's viewer reading the run folder, with "as seen by" from `seen`.
4. Run agents' turns concurrently (git work releases the GIL) and keep determinism by ordering appends by turn.
5. Pilot tier on a cheap model, then the embargo experiment for real.

## The research this unlocks

**Within-run exposure experiments with git-level isolation.** Because delivery is a pure function of the log
(`seen RUN WHO --at SEQ` recomputes exactly what an agent had), and because withholding is enforced in each member's
repo, not in chat, a mechanism can randomize who sees which record and when, log the draw, and measure the effect of
one exposure on the next attempts of exposed and unexposed agents in the same run. That gives a causal per-record
effect from a single run, where arm-level contrasts need tens of runs. The embargo with a per-group delay is the first
instance; a lottery over individual records is a 30-line design on the same hooks.

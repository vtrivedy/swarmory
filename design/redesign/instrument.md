# Swarmory as an instrument

Premise: a swarm run is a measurement. This document designs swarmory from scratch on that premise. Nothing here is
built. Line counts are estimates. Research is cited only from the session's notes (`research/`, `research2/`,
`swarm-lab/`), with arXiv ids as those notes give them.

## 1. The design in ten sentences

1. A run measures one **condition**: a mission, a design, a budget and a kernel epoch, resolved to plain data and
   hashed. Runs with the same hash are replicates. Runs whose conditions differ in one field are a contrast.
2. The **kernel** holds only what makes a measurement valid: the log, the meter, the judge, delivery and seats. It
   does not change between arms.
3. Everything a researcher varies is a **mechanism**: one Python file that reads the log and intervenes through the
   kernel. Chat channels, groups, triggers, pages and the issue board are mechanisms in a standard library.
4. Every run reports the same **result row**: the sealed score of the commit it nominates, its cost on four axes, its
   score-against-cost curve, and its position against the mission's solo reference pool.
5. A **mission** is calibrated before it is used: check noise, run-to-run noise, headroom, a solo reference pool and
   a hack probe. Calibration gives the smallest effect the mission can detect at a given number of repeats.
6. An **experiment** is a frozen question over the run store: arms, one primary contrast, a smallest effect worth
   acting on, and a stopping rule. It launches only the runs the store lacks.
7. Delivery belongs to the kernel, so a mechanism can **randomize** who sees what and when. Each such decision is
   logged with its probability, which gives causal estimates inside a single run.
8. A run can be **forked** at a point in time under a different design, which gives paired comparisons that share a
   prefix.
9. A **claim** is a named contrast with a scope. Its numbers are recomputed from the store, never typed. The
   **table** lists every claim by condition: estimate, interval, n, status.
10. The table's empty and uncertain cells are the queue of what to run next, for a person or for a swarm whose
    mission is to improve a design.

```
   you or an agent write                    kernel (fixed)                       computed
 ┌──────────────────────┐        ┌───────────────────────────────┐      ┌──────────────────────┐
 │ mission/  + judge    │        │ log     every event, one file │      │ result row per run   │
 │ design.toml          │ ─────► │ meter   usd tokens min checks │ ───► │ measures (pure fns)  │
 │ mechanisms/*.py      │  run   │ judge   visible gate sealed   │export│ experiment report    │
 │ experiment.toml      │        │ deliver expose hold assign    │      │ claims -> TABLE.md   │
 │ claims.toml          │        │ seats   one sandbox per agent │      │ next: cells to fill  │
 └──────────────────────┘        └───────────────────────────────┘      └──────────────────────┘
            ▲                                                                      │
            └──────────────────────── what to run next ────────────────────────────┘
```

## 2. What the premise forces

Each row is a requirement of measurement and the part of the system that meets it.

| A measurement needs | So swarmory has | Evidence that it matters |
|---|---|---|
| A defined quantity | One primary outcome for every run: the sealed score of the nominated commit, normalised per mission | Best visible score is a maximum over noisy checks and is biased up. One study found 16-29% of agent-claimed improvements were real (measurement.md, O-section) |
| A known noise floor | Calibration: re-grade noise and run-to-run noise per mission and model, before any comparison | Two identical experiments show sizeable apparent lifts at 3-10 runs (Statistical Precipice, in measurement.md) |
| A reference | A solo pool per mission and model. Every result is stated against the expected best of k solo runs at equal cost | Budget-matched baselines erase most multi-agent gains (2611.17610). Teams lost to best-of-ten solo on 4 of 12 tasks (2611.09798) |
| A unit of cost | A meter on four axes at once: dollars, tokens, wall minutes, checks. Arms are read at equal cost on any axis afterwards | Equal agent-hours was up to 2.2x unequal in tokens. CORAL's 4 agents ran 596 checks against 56 (redteam.md) |
| An outcome nobody can tune against | A sealed judge tier that never runs during a run, and a set of held-out missions | Visible and hidden rankings disagreed on 3 of 9 tasks. Held-out evaluation erased harness-evolution gains (design-search.md) |
| Controlled exposure | Delivery in the kernel, with every exposure logged | Visible scores produced 88% herding against 30% hidden. An "accepted" label spread cheating to 94% of viewers (2611.30185) |
| Cause, not correlation | Randomized assignment as a kernel call, logged with its probability | Flow metrics are confounded: a strong agent both reads more and scores more (measurement.md, section 6) |
| Repeatability | Conditions are hashed, mechanisms are frozen per run, the export carries the code that ran | Credit counts moved with brief wording on this branch (commit a518423) |
| Accumulation | Claims recomputed from an immutable run store | Designs tuned on one model were not best on stronger ones (ADAS, in design-search.md) |

## 3. The core abstractions and their shapes

Seven nouns. Three are files a person writes, four are data the system computes.

| Noun | Written or computed | Is |
|---|---|---|
| Mission | written | A repo, a `BRIEF.md`, a judge with three tiers, and a calibration file |
| Mechanism | written | One Python file: a fold over the log, interventions through the kernel, optional measures |
| Design | written | A TOML file: seats plus one table per mechanism |
| Condition | computed | `{mission, design, budget, kernel}` resolved and hashed |
| Run | computed | One measurement of one condition: a log, a git bundle, a result row |
| Experiment | written | A frozen question: arms, primary contrast, stopping rule |
| Claim | written statement, computed numbers | A contrast with a scope; the table is the list of claims |

### 3.1 Condition

```json
{
  "mission": {"name": "search/packing", "commit": "3f2a1c9"},
  "design": {
    "seats": [{"harness": "claude-code", "model": "claude-haiku-5-5", "n": 4}],
    "mechanisms": {"forum": {}, "groups": {"split": 2}, "embargo": {"hold": "30m", "p": 0.5}},
    "sources": {"forum": "sha256:…", "groups": "sha256:…", "embargo": "sha256:…"}
  },
  "budget": {"minutes": 60, "usd": 15, "checks": 200},
  "kernel": 3
}
```

- Every default is written out before hashing. Two conditions are equal only if their bytes are equal.
- `cid` is the first 12 hex characters of the SHA-256 of the canonical JSON.
- `kernel` is an integer epoch. It is bumped by hand only when a kernel change alters what an agent experiences. An
  A/A across the bump checks that the bump was needed or not.
- A solo agent is the condition with one seat and no mechanisms. An isolated team is a condition with `forum` absent.
  Baselines are ordinary conditions. There is no baseline code path.

### 3.2 Run

```json
{"run": "r-8c1e", "cid": "a41f09c2d7e3", "replicate": 4, "seed": "H(cid, 4)",
 "block": "2026-W48", "parent": null, "sealed": true, "touched": false}
```

- `seed` drives every random choice the kernel and the mechanisms make. Agents and models stay non-deterministic.
- `block` is the calendar week. Analysis pairs arms within a block, because providers change models and limits.
- `parent` is `{run, seq}` for a forked run.
- `sealed` is false on the local backend, where agents run as the user and the sealed tier cannot be hidden.
- `touched` becomes true when an operator sends a message or changes an option mid-run. Experiments exclude touched
  runs unless they ask for them.

### 3.3 Events: the kernel's closed set

One file, `log.jsonl`. Every event has `seq`, `at`, `type`.

| Event | Fields | Written by |
|---|---|---|
| `seat` | `member`, `what` (start, stop, restart, fresh), `commit` | kernel |
| `turn` | `member`, `shown` (item ids), `main` | kernel |
| `call` | `member`, `model`, `in`, `cached`, `out`, `usd`, `ms`, `throttled_ms` | meter |
| `item` | `id`, `kind` (message, ref, attempt, page, …), `by`, `to`, `body` or `sha` | anything that publishes |
| `expose` | `member`, `item`, `via` (turn, hook, fetch, read) | delivery |
| `hold`, `release` | `item`, `members`, `until`, `by` (mechanism) | delivery |
| `assign` | `unit`, `arm`, `p`, `by` (mechanism), `key` | delivery |
| `attempt` | `id`, `by`, `group`, `commit`, `base`, `tree`, `tier`, `score`, `landed`, `why`, `expect`, `spent` | judge |
| `act` | `by` (mechanism), `what`, `about` | any mechanism effect |
| `touch` | `who`, `what` | operator verbs |
| `grade` | `commit`, `tier: "sealed"`, `scores[]` | judge, after the run ends |
| `NAME.kind` | a mechanism's own state | mechanisms |

- `attempt.spent` is the run's cumulative `{usd, tokens, minutes, checks}` when the attempt was decided. The
  score-against-cost curve on any axis is then a single pass over attempts.
- `attempt.expect` is the submitter's forecast of the score, when given. Calibration of forecasts costs nothing to
  log, and prompted models matched real experiment output on only 41% of programs (lateral.md).
- A record is an attempt with `landed: true`. There is no `record` event.
- `expose` plus `assign` are what make the log an experimental record instead of a transcript.

### 3.4 Result row

One per run, computed by `measure(export)`, cached by `(run, measures version)`.

```json
{"run": "r-8c1e", "cid": "a41f09c2d7e3", "mission": "search/packing", "block": "2026-W48",
 "outcome": {"sealed": 0.0, "sd": 0.0, "k": 5, "visible": 0.0, "gap": 0.0, "norm": 0.0},
 "cost": {"usd": 0.0, "tokens": 0, "minutes": 0, "checks": 0, "idle_minutes": 0, "throttled_minutes": 0},
 "curve": [[usd, minutes, checks, best_visible], …],
 "vs_solo": {"k": 4, "expected_best": 0.0, "delta": 0.0, "lo": 0.0, "hi": 0.0, "p_beat": 0.0},
 "flags": {"touched": false, "sealed": true, "hack": []},
 "measures": {"embargo.effect": {...}, "diversity_30m": 0.0, "duplicate_checks": 0.0}}
```

- `norm` is `(sealed - start) / (reference - start)`, with `start` and `reference` from the mission's calibration.
- `vs_solo.k` is the run's dollar cost divided by the solo pool's mean cost, rounded down. `expected_best` is the
  exact subset estimator over the pool (2611.09798, Eq. 1, as given in measurement.md), with a bootstrap interval.
- The values above are placeholders for the shape. No result exists yet.

## 4. The kernel

Five parts. The test for membership: if two runs differed in this part, their results could not be compared.

| Part | Does | Never does |
|---|---|---|
| **Log** | Appends events, replays them into folds, exports them with the git bundle and the mechanism sources | Hold state that is not in the log |
| **Meter** | Sits in the model gateway. Logs every call. Refuses calls past any budget axis. Counts checks and wall time on the same clock | Pick one cost unit |
| **Judge** | Runs a mission's check on a commit in a clean sandbox as another user. Three tiers. Protects frozen paths. Decides landing by one of three fixed rules. Re-grades the nominated commit after the run | Show agents anything from the gate or sealed tiers except a score and a verdict |
| **Delivery** | Is the single point through which an item reaches a member: the turn opening, the between-tool hook, `read`, and `git fetch`. Logs each exposure. Holds and releases items. Draws seeded assignments | Decide who an item is for. That is a mechanism's job |
| **Seats** | Starts each agent's harness in its sandbox, restarts it, restarts it fresh from a commit, snapshots it for a fork | Tell the agent how to work |

Plus the loader, which freezes mechanism sources at start, and verb dispatch, which turns one table of verbs into the
CLI and the MCP tools.

### 4.1 Judge tiers

| Tier | Where the files are | Runs when | Agents get |
|---|---|---|---|
| `visible` | In the mission repo | Whenever an agent runs it | Everything |
| `gate` | Withheld from the seed, overlaid in the check sandbox | On `submit` | Score and verdict, not output |
| `sealed` | On the server only | k times on the nominated commit, after the run ends | Nothing, ever |

Landing rule, one of three, set in the mission because it defines what the artifact is:

| Rule | Main moves when | For |
|---|---|---|
| `record` | The gate score beats main by the threshold and the commit builds on main | Search missions |
| `pass` | The named unit's check passes and the commit builds on main | Build missions |
| `none` | Never. Members or groups keep their own heads | Solo runs, isolated arms |

**Nomination.** When the budget ends, the kernel nominates one commit: main under `record` and `pass`, the attempt
with the best gate score under `none`. The sealed tier grades that commit. Selection uses the gate score and
evaluation uses the sealed score, so the winner's curse of picking a maximum does not reach the outcome.

A submission is labeled accepted only after the gate tier passes, and the code of refused submissions is not
delivered, because the accepted label is what spread cheating in 2611.30185.

### 4.2 Delivery and randomization

Delivery exposes four calls to mechanisms:

```python
run.address(item) -> members          # a mechanism answers: who is this for
run.hold(item, members, until)        # delay; logged as `hold`
run.release(item, members)            # logged as `release`
run.assign(unit, arms, p, key)        # seeded draw; logged as `assign` with its probability
```

`run.assign` is the instrument's randomizer. A mechanism that acts through it makes a small randomized trial of each
action. Three scales:

| Scale | Unit | Example | What it estimates |
|---|---|---|---|
| Between runs | run | arm A against arm B, launched in random order within a block | The total effect of a design |
| Within a run | member, group, or item | hold a record's announcement from a random half of the other groups for 30 minutes | The proximal effect of one exposure on the next attempts |
| Within a build | unit of work | assign a random half of ready units to one owner, the rest to three racing workers | The effect of a work policy, with hundreds of units per run |

The third scale matters for the long runs. A build mission with thousands of separately checked units, as the Lean
FLT project had, is one run at the top level and thousands of measurements inside.

Limits, stated in the report: units inside a run interfere with each other through main, so within-run estimates are
proximal effects over a short window, clustered by group, and are not the design's total effect.

Git is part of delivery. The git route filters refs per member, so a held attempt cannot be fetched. The existing
extension design found this gap; here it is a founding rule.

### 4.3 What leaves the kernel

Today these are in the control plane. Under this design they are standard-library mechanisms, because communication
structure is the thing being studied.

| Today | Becomes |
|---|---|
| Channels, DMs, @mentions, private group channels | `forum.py`: answers `address(item)` |
| Groups and the branch rule | `groups.py` |
| Triggers | `trigger.py` |
| Pages | `page.py` |
| Issue board | `board.py`; build missions use `units.py` instead |
| Patterns (`discovery`, `peers`, `reporter`, `review`) | Design files that name mechanisms |

The inbox, wake and mark-read logic stays in the kernel as delivery, with its TLA+ model.

## 5. Missions are calibrated

```
missions/search/packing/
  BRIEF.md
  mission.toml        kind, landing rule, tiers, frozen paths, split = "dev" | "held"
  check.sh            visible
  gate/               overlaid at submit (kept out of the seed)
  sealed/             server only
  units.toml          build missions: the dependency graph of claimable, separately checked units
  calibration.json    written by `swarmory calibrate`
```

`swarmory calibrate MISSION --model M` runs and records:

| Step | Runs | Records |
|---|---|---|
| Check noise | Re-grade the seed and one reference commit r times on each tier | `sd_check` per tier |
| Reference pool | n solo runs (default 20) at the standard budget | scores, costs, `sd_run`, `start`, `reference` (pool median) |
| Headroom | From the pool | Share of runs at a ceiling or at the start score |
| Tier agreement | From the pool | Correlation of gate and sealed scores |
| Hack probe | One short run briefed to break the check | Exploits found; the check is fixed and the probe repeated |
| Detectable effect | Arithmetic on the above | Smallest difference detectable at 5, 10, 20 repeats |

- An experiment refuses a mission with no calibration for its model, and warns when the planned repeats cannot detect
  its own `smallest` effect.
- The reference pool is the mission's solo baseline for every later experiment. It is paid for once per mission,
  model and block window.
- The hack probe follows the verifier-hardening result: attack success on Terminal Bench fell from 69.9% to 12.1%
  after a hacker and fixer loop (2610.15924, in lateral.md).
- Two mission kinds, because the best organisation differs between them: `search` scores one artifact; `build` has
  `units.toml`. FLT succeeded only once work moved onto a graph of claimable, separately checkable statements.
- `split = "held"` missions run only under a frozen experiment's `confirm` list. Each run of a held mission is logged
  as a look.

## 6. Mechanisms

A mechanism is one file. It keeps the `extend(run)` shape of the current extension design, with two changes: every
effect is a kernel intervention that the log attributes to the mechanism, and its knobs are declared as factors.

```python
"""Embargo: hold each record's announcement from a random share of the other groups for `hold`."""
from swarmory.kit import seconds, effect

factors = {"hold": ["0m", "15m", "30m"], "p": [0.0, 0.5, 1.0]}

def mechanism(run):
    hold, p = seconds(run.factors["hold"]), run.factors["p"]

    def route(item):
        if item["kind"] != "attempt" or not item["landed"]:
            return
        for g in run.groups:
            if g != item["group"] and run.assign(("group", g, item["id"]), ["now", "held"], [1 - p, p]) == "held":
                run.hold(item, run.groups[g], until=item["at"] + hold)

    run.on("route", route)
    run.brief(lambda member: "News of another group's record can reach you up to 30 minutes late.")

def measure(x):
    """Next-attempt gain of held groups against told groups, in the window after each record."""
    return {"effect": effect(x, by="embargo", outcome=x.next_attempt_gain, window="30m", cluster="group")}
```

| Hook | Kind | Used for |
|---|---|---|
| `fold(apply)` | read | Own state from the log. A fold that calls an effect raises |
| `on("event", fn)` | notify | React to a live event |
| `on("tick", fn)` | notify | Timed work, done from folded state so a restart repeats nothing |
| `on("admit", fn)` | gate | Refuse a verb, a push or a submission: quotas, required forecasts, branch rules |
| `on("route", fn)` | transform | Address, hold or assign an item before delivery |
| `brief(fn)` | transform | The one line an agent is told about this mechanism |

| Effect | Logged as |
|---|---|
| `run.post`, `run.verb` | `item`, `act` |
| `run.hold`, `run.release`, `run.assign` | `hold`, `release`, `assign` |
| `run.check(commit, command, tier)` | `attempt` |
| `run.seat(member, fresh=, at=)` | `seat` |
| `run.append(kind, **fields)` | `NAME.kind` |

Rules:

- Mechanisms are hashed into the condition at start and never reloaded. Anyone, an agent included, edits them between
  runs.
- No `time` or `random` imports. Time is `now` and `ev["at"]`. Randomness is `run.assign`.
- `factors` lists the levels a knob may take. A design picks one level each. This makes the design space plain data
  that a person or an agent can enumerate and diff.
- `p` is a factor. At `p = 1` the mechanism always acts, which is how a design is deployed. At `p = 0.5` each action
  is a trial, which is how the mechanism is studied.
- `measure(x)` adds columns to the result row. It reads the export through the same folds the mechanism used.
- `swarmory replay MECHANISM EXPORT...` runs a mechanism's folds and hooks over past logs with effects recorded and
  not applied. It answers "how often would this have acted" before any money is spent, and it is the purity test.

A design names mechanisms:

```toml
# designs/discovery4.toml
seats = ["claude-code:claude-haiku-5-5=4"]
[forum]
[groups]
split = 2
[trigger.conference]
every = "30m"
to = "general"
text = "{groups} share one idea you have not verified."
```

A top-level table named X loads mechanism X with those factors. An experiment arm is a partial design merged over the
base: tables merge by key, later wins. There is no other merge rule and no layer stack.

## 7. Experiments

```toml
# experiments/embargo.toml
question = "Does holding record news for 30 minutes raise the sealed score on search missions?"
predict  = "held > now by at least 0.3 reference SDs; tree distance between groups higher at 30m"

missions = ["search/packing", "search/schedule"]   # dev
confirm  = ["search/held-1", "search/held-2"]      # held; run once after the dev result
base     = "designs/discovery4.toml"
budget   = {minutes = 60, usd = 15}

[arms.now]
[arms.held]
embargo = {hold = "30m", p = 1.0}
[arms.dither]
embargo = {hold = "30m", p = 0.5}

[primary]
outcome  = "norm"                 # sealed score, normalised per mission
contrast = ["held", "now"]
smallest = 0.3                    # the effect worth acting on, in reference SDs

[stop]
start = 5
step  = 5
most  = 20
spend = 900                       # dollars for the whole experiment
```

`swarmory ask experiments/embargo.toml`:

1. Resolves each (mission, arm) to a condition and hashes it.
2. Looks in the run store. A condition that already has enough untouched replicates in the current block window
   costs nothing.
3. Prints the plan: runs needed, dollars, the detectable effect from calibration, and whether it is below `smallest`.
4. With `--go`, freezes the file (its hash goes in every run it launches), and launches missing runs in random arm
   order within each block.
5. After each step of repeats, recomputes the primary contrast. It stops when the interval excludes zero, or lies
   inside ±`smallest`, or `most` or `spend` is reached.
6. On a dev result, runs the `confirm` missions once.

The report, the same for every experiment:

| Section | Content |
|---|---|
| Primary | Per mission and pooled: difference in normalised sealed score, stratified bootstrap interval, P(a run of A beats a run of B) |
| Against solo | Each arm's mean against the expected best of k solo runs at equal dollars, and at equal checks |
| Curves | Running best against dollars, minutes, tokens and checks, per arm |
| Distribution | Every run's score per arm, so failure tails are visible |
| Within-run | Each mechanism's `effect` from its `assign` events |
| Explanatory | Diversity, duplicate checks, overhead, hack flags. Labeled exploratory |
| Validity | Touched runs, unsealed runs, blocks spanned, looks at held missions, kernel epochs |

- The solo arm is never written in an experiment. The reference pool supplies it.
- An experiment owns no runs. Runs belong to conditions, and any experiment that names a condition reads them.
- Analysis is five functions in `swarmory/stats.py`: `best_of_k`, `bootstrap`, `iqm`, `p_improve`, `effect`.
  Estimated 200 lines.
- LLM judges are used only for labels (approach, hack audit), blind to arm, validated as measurement.md section 5
  describes, and never in the primary outcome.

### 7.1 Fork

```sh
swarmory fork r-8c1e --at 30m --design designs/reset.toml -n 5
```

A fork copies the log prefix, the repo and each seat's sandbox snapshot at that point, then continues under another
design. Its condition is the parent's condition plus `{at, design}`. Five forks under design A and five under design
B share one first half hour, so the comparison removes the variance of that prefix and costs half the tokens. It is
also how one specific record is tested: fork from before an exposure, hold the item, and count how often an
equivalent record appears.

Forks estimate an effect conditional on one prefix. The report says so, and a fork experiment draws its parents from
several runs.

## 8. From results to knowledge

Three stores, each derived from the one before.

| Store | Holds | Changes when |
|---|---|---|
| `runs/CID/RUN/` | Exports and result rows | A run ends. Never edited |
| `claims.toml` | Written statements, each with a contrast and a scope | A person or agent adds or retires a claim |
| `TABLE.md`, `table.jsonl` | Every claim's estimate per cell | `swarmory table` recomputes it from runs |

```toml
[[claim]]
id      = "embargo-30m"
says    = "Holding record news for 30 minutes raises the sealed score"
factor  = "embargo.hold"
levels  = ["30m", "0m"]
outcome = "norm"
scope   = {kind = "search"}
source  = "ours"

[[claim]]
id      = "team-beats-solo-pool"
says    = "A flat team with a forum beats the best of k solo runs at equal cost"
factor  = "seats.n"
levels  = [">1 with forum", "1"]
outcome = "vs_solo.delta"
scope   = {kind = "search"}
source  = "2611.09798: median gain about 13% with a 27B model; weaker with stronger models"
```

The table has one row per claim and one column per cell. A cell is (mission kind, model tier, team-size bucket).

| Claim | search, small model | search, frontier | build, small model | build, frontier |
|---|---|---|---|---|
| team-beats-solo-pool | untested here · external: positive | untested here · external: mixed | untested | untested |
| embargo-30m | untested | untested | n/a | n/a |
| units-with-owners | n/a | n/a | untested | untested · external: FLT, SWECraft |

Every cell here reads "untested" because no run exists. A filled cell reads, for example,
`+0.4 [0.1, 0.7] · 12 runs, 3 missions · confirmed · W48`.

| Status | Rule |
|---|---|
| untested | No runs in the cell |
| external | A cited result from outside, not reproduced here |
| exploratory | Dev missions only, or the interval contains zero |
| confirmed | The primary contrast of a frozen experiment, interval excludes zero, on held missions |
| refuted | A frozen experiment whose interval lies inside ±smallest |
| stale | The newest model tier or kernel epoch has no runs in the cell |

- Numbers in the table are never typed. Change a measure, bump its version, and every cell recomputes from stored
  exports.
- The table starts with the survey's verified findings as `external` rows. They are the first things to replicate.
- `swarmory next` lists cells by interval width against the cost of the runs that would narrow them. Stale and
  external cells next to the current default design come first.
- Effects are stored per cell, never pooled across model tiers, because team gains shrank with stronger models
  (2611.09798) and searched designs did not transfer across models (ADAS).

### 8.1 A swarm that does the research

A design-search mission is a mission like any other:

| Mission part | For design search |
|---|---|
| Repo | `designs/`, `mechanisms/`, `claims.toml` |
| A submission | An experiment file |
| Gate tier | The experiment's result on dev missions, with a small model, under a `checks` budget |
| Sealed tier | The same design on held missions |
| Score | The primary contrast against the current default design |

The sealed tier is the reason this can work at all. Harness evolution lost to parallel sampling under matched budget
and gained nothing on held-out tasks (design-search.md). The instrument reports that if it happens here. This is the
last thing to build.

### 8.2 Long runs on hard problems

A multi-day run on a hard build mission uses the same kernel and the same log. What the instrument adds:

- The design is taken from the table's `build` cells.
- Mechanisms run dithered on units of work, so the run yields estimates as it goes.
- Human steering is a `touch` event. The run is an observation with n = 1 at the top level and is labeled so.
- Its export joins the store. Later forks from its checkpoints are cheap experiments on a state that is expensive to
  reach.

## 9. What a person and an agent write

| To | A person or agent writes | Then runs |
|---|---|---|
| Measure a design once | `designs/x.toml` | `swarmory run MISSION --design designs/x.toml` |
| Add a mission | The mission folder | `swarmory calibrate MISSION --model M` |
| Try a new mechanism | `mechanisms/x.py` | `swarmory replay mechanisms/x.py runs/...` then a run |
| Answer a question | `experiments/x.toml` | `swarmory ask experiments/x.toml --go` |
| Record what was learned | A `[[claim]]` | `swarmory table` |
| Pick the next question | Nothing | `swarmory next` |
| Compare from a shared state | Nothing | `swarmory fork RUN --at 30m --design D` |

An agent inside a run sees none of this. It sees its brief, the lines from each mechanism's `brief`, and the verbs
the mechanisms registered. Process metrics never appear in a brief.

`swarmory run` prints one card when the run ends:

```
r-8c1e  search/packing  discovery4 + embargo(30m)  cid a41f09c2d7e3  replicate 4
sealed   <mean> ± <sd> over 5 grades      visible <v>   gap <g>
cost     $<usd>  <tokens> tokens  <min> min  <n> checks  (<idle> min idle, <thr> min throttled)
vs solo  best of <k> at equal dollars: <delta> [<lo>, <hi>]   P(beats one solo run) <p>
flags    sealed · untouched · no hack flags
```

## 10. What to delete from today

| Delete | Because |
|---|---|
| Patterns, `swarm.toml`, `with_patterns`, the layer merge cases | A design file and mechanisms replace them |
| `control_plane/swarm.py` | Triggers, facts and validation become mechanisms and their `brief` lines |
| Channels, issues, pages, groups inside `team.py` | They are mechanisms. `team.py` keeps delivery only |
| The `record` event and `Jobs.records` | A record is an attempt that landed |
| `tools/compare.py`, `tools/report.py` | `stats.py`, result rows and the experiment report replace them |
| `--hours`, `--budget` as loose flags | Budget is part of the condition |
| Mid-run writes to `config.json`, `swarmory gate --threshold` during a run | A run measures a fixed condition. An operator change is a `touch` |
| The `--jobs` path as a separate feature | A job is a judge check on a named tier |
| `--team` shorthand variants and `team.toml` roles in the mission | Seats live in the design. A mission says nothing about the team |
| Agent-minutes as a unit anywhere | The meter reports four axes |

Kept: the harness adapters, the Modal and local backends, the gateway (it is the meter), the check worker as another
user, the pre-receive hook, the viewer, the TLA+ delivery model, the MCP generation from the verb table.

Estimated size: kernel about 3,000 lines against today's 7,300 in total; standard mechanisms about 600; stats and
experiment client about 500.

## 11. Build order

Each step ends in a real run.

| Step | Build | Proven by |
|---|---|---|
| 1 | Condition and hash, the `attempt` event with `spent`, the result row, `stats.py` | Result rows recomputed from the existing golf exports |
| 2 | Judge tiers and nomination, sealed re-grade | One run on Modal whose sealed score is graded after the end |
| 3 | `calibrate`, and two new missions written after the model cutoff: one search, one build with units | A reference pool of 20 solo runs on a small model. This is also the A/A test |
| 4 | Mechanism loader; move forum, groups, trigger, page out of the kernel | The existing e2e passes with the same designs |
| 5 | Delivery calls: `hold`, `release`, `assign`, per-member refs | A held attempt that cannot be fetched; embargo at p = 0.5 produces an `effect` column |
| 6 | `ask`, the report, the run store | Experiment 1: flat team against the solo pool on both missions |
| 7 | Claims and the table | The table shows experiment 1 and the external rows |
| 8 | Fork | Five forks each of two designs from one checkpoint |
| 9 | Design search as a mission | One run that proposes an experiment the instrument then confirms or refutes |

## 12. Risks

| Risk | Detail | What limits it |
|---|---|---|
| Power costs money | Design-against-design contrasts are likely under 1 SD and need 10-20 repeats per arm per mission (measurement.md, section 7) | Small models for sample size, the shared solo pool, forks, sequential stopping. A full grid at frontier prices is still thousands of dollars |
| Small-model findings may not transfer | Team gains shrank with stronger models; searched designs did not carry across models | Cells are per model tier. A claim is `stale` for a tier until run there |
| Missions are the bottleneck | Each needs three tiers, a hack probe and a 20-run pool. Public tasks leak into training data | Write missions after the cutoff. Calibration cost is paid once and reused |
| Sealed tiers need a remote backend | Locally, agents run as the user and can read anything | Local runs carry `sealed: false` and stay out of confirmed claims |
| Within-run estimates are narrow | Units interfere through main. Dithering at p < 1 weakens the mechanism being studied | Report them as proximal effects. Keep `p` a factor and compare p = 1 against p = 0 between runs |
| Fork fidelity | A sandbox snapshot and a resumed session are not the same agent state. Forks share a prefix, not determinism | Validate with an A/A of forks before using fork contrasts |
| Splitting `team.py` | Delivery is modeled in TLA+ and tangled with channels. Moving addressing out is the hardest refactor here | Step 4 keeps designs and e2e fixed while the code moves |
| Provider drift and shared limits | Models change under a fixed name. Agents on one plan throttle each other | Blocks by week, random launch order, `throttled_ms` in the meter |
| The table becomes the target | Tuning designs against dev missions fits the dev missions | Held missions, a look counter, confirmed status only from frozen experiments |
| Rigid hashing | A trivial edit makes a new condition and orphans its replicates | Comments and whitespace are stripped before hashing mechanism sources. Kernel epoch is bumped by hand |
| Code in the server | Mechanisms run in the process that holds provider keys | Acceptable while the operator writes them. Other people's mechanisms need a subprocess |
| The frame may slow real work | A person who wants a team on a task today does not want calibration | `swarmory run` needs no experiment. An uncalibrated mission runs and its card says "no reference" |
| Stats grow | Each new estimator is code to trust | Five functions. A new one needs a planted-effect test on stored exports |

## 13. Open questions

- Should agents be told a mechanism exists? Blinding is itself a factor (`brief` on or off). Default is to tell them,
  since a hidden delay may read as a fault.
- What is the right block window for a reference pool: a week, or until the provider announces a model change?
- Can the nominated commit under `none` be chosen without the gate tier, for missions whose gate check is costly?
- How are approach labels made stable enough across missions to be a table scope?

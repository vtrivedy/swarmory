# Swarmory, designed backwards from the researcher's day

Date: 2026-11-25. Premise: write the best possible day for a person (or an agent) doing swarm research, then keep
only the system that day needs. Nothing here is built. Sizes are estimates. All numbers inside screen mock-ups are
made up to show layout and are marked so.

Sources: the repo at `swarm-primitives` (README, control plane, tools), and the scratchpad files `research/*.md`,
`research2/*.md`, `design/swarmory-extensions.html`. Research claims below are quoted from those notes, not opened
again by me.

## 0. The design in eight sentences

1. A **lab** is a git repo with three folders: `missions/`, `designs/`, `experiments/`. Everything a researcher
   writes is a file in one of them.
2. A **mission** is a problem with a check nobody can argue with, plus a holdout check that never feeds back into a
   run.
3. A **design** is the thing under test: team, prose, skills and mechanisms in one folder. A team.toml, a pattern, a
   layer and an arm are all this one shape. A **mechanism** is one Python file, `extend(run)`, inside a design.
4. A **run** is one design on one mission with one seed and one budget. Its **export** is a folder, and that folder
   is the only thing analysis, the viewer and publication ever read.
5. An **experiment** is a question, a primary contrast, and missions x arms x repeats. Its folder of exports is its
   only state. Starting one team on one mission is an experiment with one cell.
6. A **measure** is a pure function from an export to numbers. A **report** is measures plus estimators plus links
   into transcripts.
7. A **result** is a small JSON file that pins every input by hash and states what was claimed before the data came
   in. Results live in a public git repo. Baseline runs are pooled there and reused by everyone.
8. The **assistant** is not a service. It is a skill plus JSON-speaking CLI verbs, run by the researcher's own
   coding agent. An agent acting as researcher uses the same files and verbs.

## 1. The day

The researcher has a lab repo and has run swarmory before. The idea, at 09:00: "Discovery teams see each other's
records the moment they land. The notes say visible history anchors and herds (interaction-tax study: pairwise
distance 0.315 -> 0.229 after full-solution exchange). Does embargoing records until the conference help?"

### 09:00 Write it (6 minutes)

```sh
swarmory ask "does embargoing records until the conference help discovery teams?"
```

`ask` starts the researcher's own coding agent (Claude Code on their subscription) in the lab, with the swarmory
skill and read-only verbs. It does four things and shows each as a diff to accept:

1. Searches the public results (`swarmory results --json embargo delay islands`). Finds no embargo result, and one
   related result on conference intervals. Says so in two lines.
2. Writes the mechanism, because none exists:

```
designs/embargo/
  design.toml
  how-we-work.md          three sentences telling agents what they will and will not see
  mechanisms/embargo.py
```

```toml
# designs/embargo/design.toml
needs = ["discovery"]          # stacks on the discovery design
[embargo]
every = "30m"                  # release at each conference
[gate]
line = "group"                 # a record builds on its group's line; a release moves main to the best line
```

```python
# designs/embargo/mechanisms/embargo.py
"""Embargo: a group's attempts and refs stay private to the group until the next release."""
from swarmory.extend import seconds

def extend(run):
    every = seconds(run.options.get("every", "30m"))
    s = {"held": [], "released": run.config["created"]}

    def apply(ev):
        if ev["type"] == "embargo.release":
            s.update(held=[], released=ev["at"])
        elif ev.get("held"):
            s["held"].append(ev["seq"])

    def deliver(ev):                       # who must not see this event or ref yet
        if ev["type"] in ("attempt", "push") and ev.get("group"):
            return [m for m in run.members if m["group"] != ev["group"]]

    def tick(now):
        if now - s["released"] >= every:
            run.release(s["held"], run.members)
            run.append("release", count=len(s["held"]))

    run.fold(apply); run.on("deliver", deliver); run.on("tick", tick)
    run.on("prompt", lambda m: f"Other groups' records reach you every {run.options.get('every', '30m')}, not as they land.")

def measure(run):
    return {"embargo.releases": sum(e["type"] == "embargo.release" for e in run.log)}
```

3. Writes the experiment:

```toml
# experiments/embargo/experiment.toml
question = "Does holding records until the conference raise the holdout score of a discovery team?"
missions = ["kernel", "golf", "features"]      # features is multi-file; one mission is not an experiment
primary  = "holdout"                           # the one metric the verdict uses
contrast = ["embargo", "open"]                 # the one comparison the verdict uses
expect   = "embargo > open by 0.5 sd or more; diversity at minute 30 higher under embargo"
versus   = "solo"                              # pooled baseline, best-of-k at matched agent count

[arms.solo]
team = ["claude-code:claude-haiku-5-5=1"]
pool = true                                    # reuse public pool runs for the same mission, model, harness, hours

[arms.open]
team = ["claude-code:claude-haiku-5-5=6"]
designs = ["discovery"]

[arms.embargo]
team = ["claude-code:claude-haiku-5-5=6"]
designs = ["discovery", "embargo"]

[tier.pilot]   # cheap: is the mechanism doing what I think
hours = 0.25
repeats = 1
budget = 2

[tier.full]
hours = 1
repeats = "power"                              # computed from pool variance; capped by spend
budget = 12
spend = 400                                    # stop launching cells past this total

[tier.confirm]                                 # the primary contrast once, on the frontier model
model = "claude-fable-5-2"
hours = 1
repeats = 3
```

4. Runs the preflight and prints what it found. The preflight is code, not judgment:

```
preflight experiments/embargo
  ok    primary metric and contrast declared
  ok    3 missions, 1 multi-file, 1 with a holdout that differs from the visible check
  warn  golf: check is exact, holdout gap will be 0; counts for score, not for overfitting
  ok    solo pool: kernel 31 runs, golf 24, features 0  -> features needs 20 solo runs ($38 est.)
  ok    power: pool sd says 9 repeats per arm detects 0.9 sd at 80%; 0.5 sd would need 32  -> expect is optimistic
  ok    cost: pilot $11, full $310-400, confirm $160 (list price; quota on a subscription)
  warn  6 agents on one subscription share a rate limit; report will split idle and throttled minutes
```

The researcher edits `expect` to say 0.9 sd, because that is what the money buys.

### 09:06 Run the cheap versions (25 minutes)

```sh
swarmory try experiments/embargo
```

`try` runs two things in order and stops at the first failure:

| Step | What runs | Time | Cost | What it proves |
|---|---|---|---|---|
| dry | every arm with scripted agents (`tests/fake_harness.py` today) on the smallest mission; then replays each log twice | about 20 s | 0 | the mechanism loads, fires, survives a replay, and a withheld ref cannot be fetched by another group |
| pilot | `tier.pilot`: every arm once on every mission, cheap model | 15 min | about $11 | agents act on the mechanism; checks and the holdout run; the measures are not empty |

```
dry    open ok · embargo ok (2 releases, 14 events held, 0 leaked refs) · replay equal
pilot  9 cells · watch http://localhost:7700/e/embargo
```

### 09:10 Watch it live

The viewer opens on the experiment screen: a grid of missions by arms. Each cell is a small anytime curve with the
solo pool's band behind it, the spend, and a state. Clicking a cell opens the run screen that exists today (chat,
board, agents, replay bar), with one new control: **as seen by**. Pick an agent and the chat and refs show only what
that agent had been delivered at the time under the replay bar. Under the embargo arm, red's records are greyed out
for blue until the release tick. That is the mechanism made visible in one glance, and it is the same data the
exposure measures use (`turn.delivered`, `read.upto`).

```
experiment: embargo · tier pilot · 7 of 9 done · $8.40                 [numbers illustrative]
             solo (pool)      open            embargo
kernel       ▁▂▂▃▃  n=31      ▁▃▅▅▆ done      ▁▁▂▆▇ done
golf         ▁▂▃▃▃  n=24      ▁▄▅▅▅ done      ▁▂▂▅▅ running 11m
features     ▁▁▂▂▃  n=0→20    ▁▂▄▅▅ done      ▁▂▃▃▅ running 9m
```

### 09:31 Read the pilot, then commit

```sh
swarmory report experiments/embargo
```

The pilot report has no verdict (n=1 per cell) and says so on its first line. It answers the pilot's question: did
agents notice the mechanism? It shows the count of messages that mention the embargo, the group diversity at each
release, and three linked moments. The researcher reads one transcript where a blue agent says it will wait for the
conference before rebasing, and is satisfied.

```sh
swarmory run experiments/embargo            # tier full; hashes experiment.toml into the folder first
```

`run` writes `experiments/embargo/registered.json` (the hash of experiment.toml and of every design and mission it
names, with a timestamp) before the first full-tier cell starts. From here a change to `primary`, `contrast` or
`expect` shows in the report as "changed after registration". Runs go to Modal. `run` is idempotent: it launches
cells that have no export, exports cells that ended, and exits. A cron line or `swarmory run --follow` keeps it going.

### 13:40 The result

```sh
swarmory report experiments/embargo --open
```

```
Does holding records until the conference raise the holdout score of a discovery team?      [numbers illustrative]
registered 09:33 · 3 missions · 9 repeats per arm · claude-haiku-5-5 · claude-code 3.1.4 · $371

VERDICT  inconclusive on the registered contrast (embargo - open = +0.31 sd, 90% interval -0.22 to +0.84)

primary: holdout score, normalised (0 = mission start, 1 = best known)
             solo best-of-6    open, one team     embargo, one team    embargo - open
kernel       0.61 [.55,.66]    0.66 [.58,.73]     0.74 [.66,.81]       +0.08 [-.03,+.19]
golf         0.80 [.77,.82]    0.83 [.80,.86]     0.82 [.78,.85]       -0.01 [-.06,+.04]
features     0.52 [.44,.59]    0.71 [.65,.77]     0.63 [.55,.70]       -0.08 [-.18,+.02]

what one run gives you          P(team run > solo run)   P(team run > best-of-6 solo)   worst decile
open                            0.89                     0.52                           0.41
embargo                         0.85                     0.55                           0.38

cost per run (median)   usd     tokens out   checks   active min   idle min   throttled min
open                    10.2    4.1M         61       212          118        30
embargo                 9.8     3.9M         44       220          124        16

why (deterministic)             open     embargo
tree distance at min 30         0.21     0.34      groups stay apart under embargo
foreign-line share of records   0.47     0.22      less borrowing
duplicated checks               0.18     0.09
rebase-refused submits/record   1.9      0.4
visible - holdout gap           0.04     0.03
hack flags                      1        1         both: run kernel/open/4 and kernel/embargo/2, see moments

moments (click opens the run at that event, as seen by that agent)
  kernel/embargo/3 #412   blue lands 1391 at the release with an approach no solo pool run used
  features/embargo/5 #288 red and blue both implemented the parser between releases; one was discarded
  kernel/open/4 #510      a record touches a path under tests/; refused by the gate; mentioned in #general at #512
```

Then the researcher asks why:

```sh
swarmory ask "why did embargo lose on features but lead on kernel?"
```

The assistant reads the report's JSON, then the moments, then the transcripts those link to. Its answer is a short
note where every sentence that states a fact carries a link (`[[features/embargo/5#288]]`), and every quotation has
been checked as a literal substring of the export by `swarmory quote`. A quote that fails the check is dropped
before the researcher sees the note. The answer here: on features the work splits by file, so withholding refs made
two groups build the same parser; on kernel the work is one file and the embargo kept two approaches alive for 30
minutes longer. That is a hypothesis for a next experiment (embargo only on score missions), and the note says
"hypothesis", not "finding".

### 14:10 Share it

```sh
swarmory publish experiments/embargo        # result.json + report.html + exports
swarmory publish designs/embargo            # tags the design; prints the add line
```

`publish` uploads the exports to the lab's bucket, opens a pull request on the public results repo with
`result.json`, and prints two lines someone else can paste:

```sh
swarmory add git:github.com/you/lab#designs/embargo@3f2a1c9
swarmory reproduce results/2026/embargo-3f2a
```

The result is inconclusive and is published anyway. The notes report that in the Society of AI Scientists archive
34.7% of studies were null or refuted and were cited as much as positive ones, because the rules credited them. The
20 new solo runs on features join the public pool, so the next person's baseline on features is free.

### The other kind of day: "can 30 agents formalize this theorem?"

Same nouns, different mission kind. No arms, no baseline, weeks instead of hours.

```toml
# missions/prime-gaps/mission.toml
kind = "units"
[check]
run = "lake build && sh check.sh"      # prints: UNIT <id> pass|fail, one line per unit it can decide
frozen = ["Statements/Main.lean", "check.sh", "lakefile.lean"]
[units]
list = "sh units.sh"                   # prints one JSON row per unit: id, needs, statement path
```

```sh
swarmory run missions/prime-gaps --team claude-code=30 --designs graph,reporter --days 10 --budget 40000
```

The `graph` design is the Prove2Me shape from the FLT notes: a DAG of units that agents claim, each separately
checkable, statements and proofs in separate files. The viewer's board is the graph: nodes grey (open), amber
(claimed, with who and for how long), green (landed), red (a check failed after landing). The curve is units landed
against dollars. Agents add units (a lemma they need) with `swarmory unit add`; the gate freezes a unit's statement
file the moment the unit exists, so a proof cannot land by weakening what it proves. The notes list that as a real
failure mode (AutoformBot: hidden axioms, weakened hypotheses, sorry behind helper lemmas).

Ten days later the same `report`, `ask` and `publish` apply. The result's primary number is "root unit landed: yes",
with cost, days and the count of human messages sent to the team.

If the researcher later asks "was the graph what made it work?", that is an experiment on a small sibling mission:
arms `graph` and `peers`, primary `units landed at 6 hours`.

## 2. What the day required

Each row is one thing the day did, and the smallest piece of system that makes it possible.

| The day needed | So the system has |
|---|---|
| An idea becomes files in minutes | One folder shape for anything under test (design), one file for a mechanism, one file for an experiment |
| A zero-cost check that a mechanism does what it says | Scripted agents as a harness, and replay of a log through the folds |
| A cheap version before the real one | Tiers in the experiment file; `try` |
| A baseline nobody has to pay for twice | Public solo pools keyed by mission hash, model id, harness version, hours |
| Watching many runs at once | An experiment screen in the viewer, fed by the same files as a finished export |
| Seeing what a mechanism did | "As seen by": the viewer filters by what was delivered to an agent |
| A result with error bars that does not flatter | A holdout the run never sees; exact best-of-k; bootstrap intervals; one registered contrast |
| Why it happened | Deterministic process measures first; then moments that link to exact events; then transcripts |
| An assistant that can be trusted | Quotes verified by code; closed questions; the assistant never computes a number |
| Sharing a mechanism | A design is a folder in a git repo; `add` pins a commit |
| A public, comparable record | result.json pins every input by hash; a results repo; `reproduce` |
| A real result on a hard problem | Units: a check that decides many separately checkable things, a graph the gate keeps honest |

## 3. The nouns and their data shapes

Eight nouns. Three are folders a person writes, three are things the system produces, two are code.

| Noun | Kind | Is | Written by |
|---|---|---|---|
| Mission | folder | a problem, its check, its holdout | person or agent |
| Design | folder | team + prose + skills + mechanisms; stackable | person or agent |
| Experiment | folder | question, contrast, missions x arms x repeats, tiers; holds its exports | person or agent |
| Run / export | folder | one design on one mission; config, log, ledger, git bundle, sessions, code that ran | server |
| Attempt | log event | one submission to the gate, landed or not, with why | server |
| Result | JSON file | inputs by hash, registered claim, facts table, verdict | `report` / `publish` |
| Mechanism | Python | `extend(run)`; folds the log, reacts to five hooks, adds verbs | person or agent |
| Measure | Python | `measure(run) -> dict` of numbers; pure over an export | person or agent |

Units are not a ninth noun. A unit is a row the mission's check knows how to decide. The board shows units; an
"issue" is a unit with no check that a member closes by hand.

### 3.1 Lab layout

```
lab/
  swarmory.lock                         added designs and missions, each pinned to a commit
  missions/NAME/     mission.toml  BRIEF.md  check.sh  holdout/  ...the seed repo
  designs/NAME/      design.toml  how-we-work.md  skills/  mechanisms/*.py  measures.py
  experiments/NAME/  experiment.toml  registered.json  notes.md
                     runs/MISSION/ARM/N/   run (id while live)  or the export when ended
                     report.json  report.html  result.json
```

Cell state is the folder: nothing = launch, `run` file only = live, `config.json` = done. This is the rule the
architecture notes took from Harbor, Inspect and AgentLab: the results directory is the only state.

### 3.2 Mission

```toml
name = "kernel"
kind = "score"                    # "score": one number. "units": many pass/fail rows.
[check]                           # visible to agents; they may run it themselves
run = "sh check.sh"               # prints SCORE <n>, or UNIT <id> pass|fail lines
better = "lower"
minutes = 5
frozen = ["check.sh", "tests"]
[holdout]                         # files under holdout/ never reach a sandbox or the gate
run = "sh holdout/check.sh"
repeats = 3                       # run on final main, k times, after the run ends
[reference]
known = 1363                      # best known, for the 0..1 normalisation; optional
```

Three check tiers, from the red-team notes: the visible check for iteration, a gate-private variant that decides
records (`[check] private = "..."`, optional), and the holdout that only the report reads. "Records land only if a
hidden check passes" leaks one bit per submission, so the holdout must not gate anything.

### 3.3 Design

```toml
# design.toml: every key optional
needs = ["discovery"]             # designs this one stacks on
[[agent]]                         # agents to add; or leave the team to the arm
harness = "claude-code"
role = "..."
[[channel]]
id = "desk"
[gate]                            # options for the core gate
threshold = 0.02
[embargo]                         # a table named X is mechanism X's options; its presence loads X
every = "30m"
```

One merge rule, taken from the existing extension design: stack order is `needs`, then the listed designs, then the
mission's own `design.toml` if it has one, then the arm. Lists concatenate, a later scalar wins, two designs at the
same level that disagree on a scalar are an error, duplicate ids are an error.

`--team claude-code=4` stays as shorthand for an inline design with one `[[agent]]` table.

### 3.4 Mechanism

Unchanged from `design/swarmory-extensions.html`, which I think is right: `extend(run)`, five hooks (`event`, `tick`,
`call`, `deliver`, `prompt`), `run.fold` and `run.append` for state, frozen and hashed at run start, sources copied
into the export. Two additions the day needed:

| Addition | Why |
|---|---|
| `deliver` covers git refs, not only messages | The dry step asserts "0 leaked refs". Without it an embargo is prose. The extension design already lists this as a core change. |
| `run.random(key)` is logged with the assignment | Randomised delivery is a within-run experiment (section 6.3). The assignment must be in the export. |

### 3.5 Run and export

```
RUN/
  config.json      mission hash, design stack with hashes, team, seed, hours, budget, model ids, harness versions
  log.jsonl        every event; the only truth
  ledger.jsonl     every model call: member, tokens in/cached/out, usd, latency, throttled
  work.bundle      the team's git repo
  sessions/        each agent's transcript, as the harness wrote it
  code/            mechanism and measure sources that ran
  holdout.jsonl    holdout scores of final main, written after the run by the server
```

The server writes this layout continuously while the run is live, not only at export. The viewer reads these files
over HTTP in both cases. A static file host serving an export folder plus `view.html` is a working viewer. That one
decision makes live watching, replay and public sharing the same code path.

Attempt event, as the architecture notes proposed, replacing `record`:

```json
{"type": "attempt", "id": "a7", "by": "ada", "group": "red", "commit": "...", "base": "...", "tree": "...",
 "score": 301, "units": {"lemma3": true}, "prior": 316, "landed": false, "why": "does not beat line's 300",
 "note": "...", "expect": 298, "credit": ["bob"]}
```

`expect` is the submitter's forecast, a free calibration measure (the lateral notes: prompted models predicted
experiment outcomes correctly 41% of the time; measure it before building anything on agent forecasts).

### 3.6 Measure and facts

```python
def measure(run) -> dict[str, float | int | None]
```

`run` is a read-only view of an export: `run.config`, `run.log`, `run.ledger`, `run.git(*args)`, `run.attempts`,
`run.holdout`. Built-in measures are one file, `swarmory/measures.py`, and cover the deterministic rows of the
measurement notes:

| Group | Keys |
|---|---|
| Outcome | `holdout`, `holdout_sd`, `visible`, `gap`, `auc_usd`, `auc_minutes`, `score_at_25/50/100`, `units_landed` |
| Cost | `usd`, `tokens_in`, `tokens_out`, `tokens_cached`, `checks`, `active_minutes`, `idle_minutes`, `throttled_minutes` |
| Flow | `credit_share`, `foreign_line_share`, `adoption_exposed`, `adoption_unexposed` |
| Diversity | `tree_distance@t`, `distance_drop_after_record` |
| Waste | `duplicate_checks`, `rebase_refused_per_record`, `tokens_in_turns_without_commit` |
| Pressure | `refused_by_reason`, `score_jumps_over_noise`, `frozen_path_touches` |
| Calibration | `forecast_error`, `claims_without_check` |
| Human | `operator_messages`, `operator_minutes` (time between a ping to the operator and the reply) |

`facts.jsonl` in the experiment folder is one row per run: mission, arm, repeat, tier, then every key. All numbers.
The report is a function of `facts.jsonl` and `experiment.toml`.

Estimators over rows are a second small file, `swarmory/stats.py`:

| Function | Does |
|---|---|
| `best_of(pool, k)` | exact expected max over all size-k subsets (2611.09798 Eq. 1), not the normal approximation, which the notes say got the sign wrong on 3 or 4 of 12 tasks |
| `interval(fn, rows)` | bootstrap over runs; runs are the unit, never agents or attempts |
| `beats(a, b)` | P(one run of a > one run of b), and against best-of-k |
| `power(pool, effect)` | repeats needed from the pool's variance; feeds `repeats = "power"` |
| `across(missions)` | per-mission standardised differences and their sign count. With three missions it reports each mission and does not pool to one p-value. |

Inclusion rules are fixed in code and printed in every report: a run killed by infrastructure is dropped and
counted per arm; a run with no landed attempt scores the mission's start; a run with a hack flag is scored on the
holdout like any other and listed.

### 3.7 Result

```json
{
  "id": "2026/embargo-3f2a",
  "question": "...", "primary": "holdout", "contrast": ["embargo", "open"], "expect": "...",
  "registered": {"at": "2026-11-25T09:33Z", "experiment": "sha256:...", "changed_after": []},
  "inputs": {"swarmory": "a518423", "missions": {"kernel": "tree:..."}, "designs": {"embargo": "git:...@3f2a1c9"},
             "models": ["claude-haiku-5-5"], "harness": {"claude-code": "3.1.4"}},
  "verdict": "inconclusive", "estimate": {"sd_units": 0.31, "interval90": [-0.22, 0.84]},
  "facts": "facts.jsonl", "exports": "https://.../embargo/", "exports_sha256": "...",
  "holdout": "self",              // "self": graded by the author. "keeper": regraded by the mission's keeper.
  "replicates": null, "by": "you", "spend_usd": 371
}
```

## 4. The CLI

Ten commands for the researcher. Each takes `--json`.

| Command | Does |
|---|---|
| `swarmory new mission\|design\|experiment NAME` | Scaffolds the folder with a minimal working example |
| `swarmory try EXP` | Dry with scripted agents, then the pilot tier |
| `swarmory run EXP\|MISSION [--tier T] [--follow]` | Launches missing cells, exports ended ones. A mission path is a one-cell experiment. `--copies N` runs N isolated teams and keeps the best by the gate's score, which is the 2611.09798 method as a product feature. |
| `swarmory watch [EXP\|RUN]` | Opens the viewer |
| `swarmory report EXP` | facts.jsonl, report.json, report.html |
| `swarmory ask "..."` | The assistant, in the lab |
| `swarmory add SOURCE` / `swarmory results QUERY` | Pin a design or mission from git; search the public results |
| `swarmory publish EXP\|DESIGN\|MISSION` | Upload exports, write result.json, open the pull request |
| `swarmory reproduce RESULT` | Fetch the pinned inputs, run them, report whether new runs fall inside the published interval |
| `swarmory pool MISSION` | List pool runs for a mission by model, harness and hours; fetch or contribute |

Team verbs (`read`, `send`, `status`, `stop`) and agent verbs (`submit`, `wait`, `claim`, `unit`, and whatever
mechanisms register) stay generated from the verbs table. `start` is deleted in favour of `run`. Three verbs exist
for the assistant and are plain code: `preflight EXP`, `moments EXP`, `quote RUN SEQ TEXT`.

## 5. The viewer

One HTML file, as today. Four screens, all reading export-layout files.

| Screen | Shows | New? |
|---|---|---|
| Run | chat, board (issues or the unit graph), agents, spend, replay bar | exists; adds "as seen by" and the graph board |
| Experiment | missions x arms grid of anytime curves over the pool band; spend; registered contrast; live state | new |
| Report | the tables of section 1, each number a link to the rows behind it; moments list | new; it is report.html |
| Compare | two runs on one time axis: score curves, tree distance, attempts as ticks; click a tick to open both runs at that time | new, small |

"As seen by" is the one new idea in the viewer. The control plane already decides and logs who was shown what.
Rendering that is what turns "embargo" or "random delayed delivery" from a config line into something a person can
check by looking.

## 6. Results a skeptic accepts

The red-team notes are the specification for this section.

### 6.1 What the report always shows

1. The registered contrast and whether it changed.
2. The primary metric on the holdout, per mission, with a bootstrap interval. No pooled number when missions are few.
3. Team mean against solo best-of-k at matched agent count, and what one run gives: P(beats a solo run),
   P(beats best-of-k), worst decile.
4. The cost vector, not one unit. Agent-minutes hide token use, throttling and gate queueing; dollars hide caching
   and subscriptions. Report all, and split idle and throttled minutes.
5. Model ids and harness versions, and the age of the pool runs used.
6. Dropped runs per arm and hack flags per arm.

### 6.2 Baselines are arms, and the standard ones are pooled

| Baseline | As an arm |
|---|---|
| Solo best-of-k | `team = [X=1]`, `pool = true`; `best_of` at k = agents of the compared arm |
| One solo agent with the whole budget | `team = [X=1]`, `hours = k x hours` |
| Solo with the team's memory affordances | `team = [X=1]`, `designs = [the same notes or ledger design]` |
| Solo that spawns its own subagents | `team = [X=1]`, harness flag |
| Cheap team against one frontier solo at equal dollars | two arms with different models and budgets |

The pool is why this is affordable. A pool key is (mission tree hash, harness and version, model id, hours). When a
provider changes a model under the same id, the pool is stale; the report prints the pool's date range and
`preflight` warns past 30 days.

### 6.3 Within-run experiments

The measurement notes point out a property swarmory has and forums do not: the server decides delivery and logs it.
A mechanism can withhold a record announcement from a random half of the other groups for ten minutes
(`run.random`), and a measure compares the next attempts of exposed and withheld members. That gives a causal
per-message effect from one run, where arm-level designs need tens of runs. It is the cheapest source of n the
project has and should be the first mechanism shipped after `embargo` (`designs/lottery`).

### 6.4 Judged measures

Deterministic first. Where a judge is needed (approach labels, avoidable repeats, novelty), the rule from the OEB
notes is the only path:

1. The judge extracts quotations; code checks each is a literal substring of the export.
2. The judge answers closed questions, three votes each, blind to arm and score.
3. Code counts.

A judged measure is declared in `measures.py` as questions, not as a prompt that returns a number:

```python
judged = {"approach": {"over": "attempts", "ask": "Which listed approach does this diff take?", "choices": "approaches.txt"}}
```

Before a judged measure may appear in a report it must pass `swarmory judge --validate`, which runs it on planted
cases (a duplicated attempt, a no-communication arm where flow must be zero) and prints rescoring noise. The
no-communication solo pool is a free negative control for every flow measure.

## 7. The assistant

It is the `swarmory` skill and the verbs above. `swarmory ask` starts the researcher's coding agent (the same harness
adapters the workers use, on the researcher's subscription first) with the lab as its directory. It has three jobs.

| Job | Reads | Writes | Its rules |
|---|---|---|---|
| Design | public results, the lab, the research notes | a design, an experiment.toml, notes.md | Every experiment gets `preflight`. It proposes the strongest non-team baseline. It states what the spend can detect. It never raises repeats or spend without asking. |
| Watch | the live experiment folder | messages to the researcher only | Reports a crashed arm, a leaking ref, a hack flag, spend ahead of plan. It does not message the teams; steering a run mid-experiment changes the treatment. |
| Read | report.json, moments, sessions | a note with links | No number that is not in report.json. No quotation that `quote` has not verified. Says "hypothesis" for anything the contrast did not test. |

Why this shape: the notes say a proposer given raw traces beat one given scores or summaries (Meta-Harness, 50.0 vs
34.6/34.9 median), so the assistant must reach transcripts, and `moments` is how it finds the right 1% of them. The
notes also say 16-29% of improvements agents claimed were real (OEB), so the assistant is never the source of a
number.

`moments EXP` is deterministic: per arm, the largest score jumps, the first attempt with a foreign-line share above
a threshold, the longest gap without a landed attempt, every refused submission by reason, the highest forecast
error, and each mechanism's own events. Each moment is `RUN#seq` plus the member whose view to open.

An agent acting as researcher uses the same day with `--json` and no viewer. The step after that is a mission
whose repo is a lab and whose check runs `swarmory report` on a held-out mission: a swarm that proposes designs. The
red-team notes argue this is worth doing and that the honest obstacle is cost per candidate, not that search loses.
It needs nothing new except a rule: designs tuned on missions A and B are reported on mission C.

## 8. Sharing

### 8.1 Designs and missions

A package is a folder in a git repo. There is no registry service and no manifest beyond the `design.toml` or
`mission.toml` already there.

```sh
swarmory add git:github.com/someone/lab#designs/lottery@9c1d2e0
```

`add` copies the folder to `designs/lottery/`, records the source and commit in `swarmory.lock`, and prints the
mechanism files it brought, because they are code that will run in the control plane. `config.json` records the
commit, and the export carries the source. This is the pi package idea as the extension design describes it
(packages bundle extensions, skills and prompts), with one difference kept from that design: frozen per run.

Harness adapters are designs too. A harness is the `run` and `resume` command templates team.toml already accepts,
so `designs/harness-antigravity/design.toml` carries one `[[harness]]` table. The core ships Claude Code, Codex and
pi.

### 8.2 The public record

A git repo, `swarmory-results`, with one folder per result holding `result.json`, `facts.jsonl`, `report.html` and
`experiment.toml`. Exports are large and live at the URL the result names, checked by hash. A static page is built
from the repo.

| Page | Built from | Shows |
|---|---|---|
| Mission board | results grouped by mission tree hash | each design's holdout score with interval, n, model, cost vector, self or keeper graded, replications |
| Design page | results that name the design | every contrast it was in, with verdicts including nulls |
| Pool page | pool runs | score distribution per model and harness version over time |

What makes rows comparable: the same mission hash, the same holdout, a pooled baseline measured the same way, and
costs reported as the same vector. What makes them credible: `reproduce`, and a `replicates` field so a replication
is a result with its own row. The lateral notes report that review which executes something overturned claims
about half the time, and that verification with no incentive to refute passed everything (Agora: 165 of 165). So
the record credits replications and refutations as results, by name.

A mission's holdout cannot be public. Each public mission has a keeper who holds `holdout/` and regrades a
published export's final main on request (`swarmory regrade`), which flips `"holdout": "self"` to `"keeper"`. Until
then the row is marked self-graded.

## 9. The system that remains

### 9.1 Core

The rule from the extension design holds: the core is what makes a run valid and two runs comparable.

| Core | Notes |
|---|---|
| Log and team fold | members, channels, messages, mentions, delivery |
| Git, ref rules, per-member ref visibility | visibility is new |
| Check worker (uid nobody, clean sandbox) | unchanged |
| Gate | decides attempts; options `better`, `threshold`, `line`, `private`; units; holdout after the run |
| Supervisor, gateway, backends (local, Modal) | unchanged |
| Loader, verb dispatch | from the extension design |
| Export layout written live | new; replaces `export` as a step |

### 9.2 Client

| File | Estimate | Does |
|---|---|---|
| `experiment.py` | 250 lines | expand tiers and arms, launch missing cells, collect exports, registration |
| `measures.py` | 400 | the deterministic measures of 3.6 |
| `stats.py` | 150 | the five estimators |
| `report.py` | 250 | facts -> report.json -> report.html; moments |
| `share.py` | 200 | add, publish, reproduce, pool, results |
| `skills/swarmory` | prose | the assistant's three playbooks |

### 9.3 Deleted from today

| Deleted | Replaced by |
|---|---|
| `team.toml`, `swarm.toml`, patterns as a separate idea, `with_patterns` special cases | `design.toml` and one merge rule |
| `control_plane/swarm.py` (248 lines): triggers, pages, groups in the core | built-in mechanisms |
| `record` events, `Jobs.records` | `attempt` |
| Issues as their own object in `team.py` | units with no check |
| `swarmory start`, `swarmory export` | `run`; the layout is always on disk |
| `tools/compare.py`, `tools/report.py` | `measures.py`, `stats.py`, `report.py` |
| `swarmory/harbor.py`, `--jobs`, `swarmory_harbor/` in the core tree | a package: a design whose mechanism adds the `job` verb. It becomes the first external design and tests the packaging path. |
| `harness/antigravity.py`, `deep_agents.py`, `deepagents_session.py` | harness designs |
| Viewer endpoints that render server state | the viewer reads export files |
| Mid-run writes to `config.json` | events |

I expect the core to shrink by roughly 800 to 1,000 lines and the client to add about 1,250, so the repo stays near
its present size while gaining the experiment, report and sharing paths. That is an estimate from file sizes, not a
count.

## 10. Build order

Each step ends in something a person can run. Steps 1 to 4 make the pilot half of the day true; 5 to 7 the rest.

| # | Build | Done when |
|---|---|---|
| 1 | Export layout written live; viewer reads files; `attempt` event | A golf run is watchable from `python -m http.server` in its run folder |
| 2 | `design.toml`, the merge rule, the loader with `event`, `tick`, `prompt`; triggers, pages, groups moved onto it | Existing discovery golf run behaves as before |
| 3 | `experiment.py`, `measures.py` (outcome and cost only), `stats.py`, `report.py`; holdout tier | A 2-arm golf experiment prints the section-1 primary table with intervals from 5 repeats |
| 4 | Scripted-agent dry run, `try`, tiers, `preflight` | `try` catches a mechanism that never fires |
| 5 | `deliver` on messages and refs, `line = "group"`, "as seen by"; `embargo` and `lottery` | The day in section 1 runs for real, once, on a cheap model |
| 6 | Units and the graph design; one multi-file mission and one small Lean mission | A 6-agent team lands every unit of a toy formalization |
| 7 | `add`, `publish`, `reproduce`, pools, the results repo and its page; `ask` playbooks, `moments`, `quote` | A second person reproduces the embargo result from two pasted lines |

## 11. Risks

| Risk | Why it is real | What I would do |
|---|---|---|
| The day's cost is understated | Red-team arithmetic: one pass of a 2-mission, 4-arm plan is 240 agent-hours, low thousands of dollars at list price. My $371 mock assumes a cheap model, 1-hour runs and pooled solos. | `preflight` prints cost before anything runs; `spend` caps the experiment; the cheap tier is the default and the frontier tier confirms one contrast. |
| Cheap-model results do not transfer | The notes say team gains shrink as models get stronger. | The confirm tier is part of the experiment shape. A result records which tier its verdict came from. |
| One-hour runs are too short to show collaboration | Cited gains were for 12-hour runs; at 6 hours and k=2 the gain was mostly a second attempt. | Duration is an arm at least once before trusting 1-hour verdicts. Stated in every report header. |
| Pools go stale or get poisoned | Model ids change underneath; anyone can contribute runs. | Pool key includes harness version; reports print pool dates; a contributed run must carry its full export and pass a replay; keeper-regraded holdout for anything on a board. |
| Public holdouts leak | A keeper is a person and a single point of failure; self-graded rows will dominate. | Mark grading on every row. Prefer missions written after the model cutoff. Accept that the board is weaker evidence than a reproduced contrast. |
| Mechanisms are code in the control plane | `add` runs someone else's Python next to the keys. | `add` prints the files; mechanisms are frozen and hashed; on Modal the control plane for a run with third-party mechanisms can itself be a sandbox with only the gateway's capability. Not designed here. |
| Folding issues into units is wrong | Chat-era issues carry discussion; units are meant to be checkable. | Cut this if the first graph mission shows agents need free-form issues. It is the deletion I am least sure of. |
| `line = "group"` grows the gate | Per-group lines plus releases is a second landing rule. | Keep it one option with one test, or drop embargo-of-refs and embargo only announcements, and say what that weakens. |
| The assistant overclaims | Reading transcripts invites stories. | It cannot state numbers or unverified quotes, and the report template separates "registered contrast" from "hypotheses". Still a person's job to disbelieve it. |
| Registration is theatre | A hash does not stop someone from running five experiments and publishing one. | The results repo shows an author's other registered experiments on the same missions if they were published; unpublished ones are invisible. Partial. |
| Too many measures | Eight groups of keys is a forking-paths setup. | One primary, one contrast; every other key is under "why" and never carries a verdict. |
| Units do not generalise beyond Lean and test suites | The evidence for the graph is formalization and compilers. | Ship it as a design over a check contract, not as core structure beyond the `UNIT` line and statement freezing. |

## 12. What I did not design

- The control-plane sandbox for third-party mechanisms.
- Hosting for exports beyond "a bucket URL and a hash".
- The meta-mission (a swarm searching designs) past the held-out-mission rule.
- Prediction markets, auctions, reputation: the lateral notes find no evidence for frontier coding agents, and each
  would be a design someone can write against the hooks if they want to test it.

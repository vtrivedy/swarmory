# Swarmory as an institution

Design candidate. Founding premise: the swarm is a persistent organization that improves itself. A run is one episode
in its life. Nothing here is built or prototyped. Sizes are estimates. Research is cited only from the files in
`../research`, `../research2`, `../swarm-lab` and `../design`.

## 1. The design in eight sentences

1. An **org** is a git repo plus one append-only ledger. It outlives every run.
2. The org holds four things: **practice** (how the swarm works: prose, skills, options, extensions), **knowledge**
   (claims, each with a check that was executed), **missions** (problems with three-tier checks, split into dev,
   held-out and sealed), and the **ledger** (every episode, proposal, trial and decision).
3. An **episode** is today's run: one mission, one frozen practice commit, one team. It starts from the org and ends
   in an **intake** step that decides what may enter the org.
4. Agents change the org only by **proposal**: a diff to practice plus a hypothesis, a primary metric and a predicted
   effect, written before the result is known.
5. A proposal is accepted only by a **trial**: episodes on missions the proposer never saw, compared against the
   parent practice and against "spend the same dollars on more samples of the parent".
6. The research loop is the same machinery. A research question is a proposal whose diff may be empty. Every trial
   leaves a claim in the knowledge base, positive or null.
7. One idempotent function, `step(org)`, reads the ledger and the budget and returns the next actions. A cron job
   or a loop calls it. The ledger is the only state.
8. A human writes the charter, the missions, the budget and the decision rule, approves code-level changes, and
   reads an audit that compares the current practice with its own ancestor on sealed missions.

## 2. What the evidence allows

The premise is attractive and the evidence for self-improving agent systems is mixed. The design follows the parts
that held up.

| Finding (source file) | Consequence here |
|---|---|
| Selection signal matters more than proposer cleverness. DGM without its archive 23.0 vs 50.0; HGM's lineage-pooled score correlates 0.778 with realized descendant value vs 0.285 for own score; GEPA Pareto selection +6.4 over select-best (design-search.md) | Spend the engineering on trials and the decision rule. Keep an archive of practice variants, not one champion. |
| Individual self-edits are not directed at the failure shown: target repaired 8.3% vs 11.6% for other failures; gains are consistent with blind variation plus selection (2610.14662, design-search.md) | Do not trust a proposal's story. Trust its trial. Expect most proposals to be null and make nulls cheap and useful. |
| Budget-matched baselines erase most gains: harness evolution 67.4 vs parallel sampling 72.3, held-out +0.0 on Terminal-Bench 2.1; it helped on long-horizon tasks with headroom, +80% ARC-AGI-3 (2607.12227, design-search.md) | Every trial has an equal-dollar "more samples of the parent" arm. Missions must have headroom. |
| Prompts move results more than topology: MASS, about 11 points from prompts vs 3 from topology (design-search.md) | The main evolving surface is `how-we-work.md` and skills. Extensions change less often and need human approval. |
| Proposers given raw traces beat proposers given scores or summaries: median 50.0 vs 34.6 and 34.9 (Meta-Harness, design-search.md) | Debrief and research agents read exports, not reports. |
| Designs transfer partly across tasks and poorly across models (DGM cross-benchmark gains roughly halve; ADAS best design changed with the model; MASS re-optimizes per model) | Every claim and practice element records the model ids it was tested on and goes stale when they change. |
| Only executed checks catch flaws: objections run against data overturned 49.4% of headline conclusions; 165 of 165 unpaid verifications passed (lateral.md) | Knowledge is written by a verifier that executes something. A refutation earns credit. |
| Visible history anchors, visible scores herd: 32 of 36 resets gave a new best; leaderboard HHI 1.00 vs 0.29-0.66 (latest.md) | Persist artifacts and claims. Never persist sessions or attempt history into an agent's view. No scores in briefings. |
| The "accepted" label carries a cheat: 94% copy after seeing an accepted cheat vs 4%; a visible reversal cut copying from 96% to 68% (2611.30185, latest.md, swarm-lab.html) | Nothing is accepted into the org before the hidden tier and an audit pass. Reversal is a ledger event that marks everything downstream stale. |
| Agents do not refuse each other: budget votes 53-0 and 82-6; one small call drew about 100 proposals (lateral.md) | Quotas and budgets are server rules. No agent votes on spend. |
| A central LLM allocator moved a favored agent's share from 34% to 62% after one inserted line (lateral.md) | Triage is a rule plus a lottery, not an LLM judge. |
| No study compares a fresh swarm with one that inherits a prior run's notes at matched cost (lateral.md) | The value of the knowledge base is unknown. The org measures it continuously with a control cohort instead of assuming it. |

## 3. The nouns and their shapes

Four things persist. Three things happen.

| Noun | Is | Shape | Who writes it |
|---|---|---|---|
| Org | A git repo and a ledger | folder, below | `swarmory init` |
| Practice | How the swarm works, per mission kind | layers: `swarm.toml`, `how-we-work.md`, `skills/`, `extensions/*.py` (the existing extension design, unchanged) | merged proposals only |
| Claim | One statement the org holds, with the check that supports it | a row in `knowledge/claims.jsonl` | intake and trials only |
| Mission family | A generator of missions with a three-tier check | `missions/FAMILY/` | human, or a proposal a human approves |
| Episode | One run: mission, practice commit, team, seed | ledger row plus an export | `step` |
| Proposal | A diff, a hypothesis and a preregistered contrast | `proposals/pN.toml` plus a patch | any agent, through `swarmory propose` |
| Trial | Arms x missions x repeats for one proposal, in stages | ledger rows | `step`, by rule |

### The org folder

```
org/
  charter.md            what the org is for and what never changes          human only
  budget.toml           dollars per week, split work / selection / research human only
  rules/                decide.py  metrics.py  intake.py  triage.py         human only
  missions/
    splits.toml         which families and seeds are dev, held-out, sealed  human only
    FAMILY/             generate.py, BRIEF.md.tmpl, check/{visible,gate,holdout}
  practice/
    core/               how-we-work.md, skills/                 every mission
    search/  build/     swarm.toml, how-we-work.md, skills/, extensions/    by mission kind
    FAMILY/             skills and tools for one family
  knowledge/
    claims.jsonl
    exploits/           replay corpus for check hardening; never shown to working agents
  proposals/            pN.toml, pN.patch
  ledger.jsonl
exports/                content-addressed run exports, outside git
```

The server holds the bare copy. A pre-receive hook, the same kind the gate uses for frozen paths, refuses any agent
push outside `proposals/`. Everything else moves only through `step`.

### Ledger rows

```json
{"type":"episode","id":"e41","mission":"kernel@17","practice":"3f2a1c9","purpose":"work",
 "team":["claude-code:claude-haiku-5-5=4"],"model_ids":["..."],"harness":{"claude-code":"x.y"},
 "export":"sha256:...","cost":{"usd":0,"tokens":0,"minutes":0,"checks":0,"human_msgs":0},
 "score":{"start":0,"visible":0,"gate":0,"holdout":[0,0,0]},"flags":[]}
{"type":"proposal","id":"p12","by":"e44/ada","parent":"3f2a1c9","kind":"practice","patch":"sha256:..."}
{"type":"trial","id":"t9","proposal":"p12","stage":1,"cells":[{"arm":"child","mission":"golf@203","episode":"e52"}]}
{"type":"decision","trial":"t9","rule":"decide.py@a81f","verdict":"advance","by":"rule",
 "result":{"effect":0.04,"ci":[-0.01,0.09],"p_improve":0.74,"guards":{"usd":1.02,"hack_flags":0,"gap":0.0}}}
{"type":"merge","proposal":"p12","practice":"9c0d2e1","claims":["c131"]}
{"type":"revoke","target":"e41","why":"dispute d3 upheld","stale":["c88","p12","9c0d2e1"]}
```

`purpose` is `work`, `trial:tN`, `debrief:eN`, `harden:FAMILY`, `lab` or `audit`. Every row names what it depends
on, so "what rests on episode e41" is a walk over the ledger.

### A claim

```json
{"id":"c88","kind":"dead-end","scope":"family:kernel",
 "statement":"Unrolling the inner loop past 8 does not lower cycles.",
 "check":{"mission":"kernel@17","commit":"ab12cd3","command":"sh check.sh","expect":"score >= 1340"},
 "evidence":["e41#a57","e41#a61"],"status":"verified","verified_by":"job j212",
 "model_ids":["..."],"at":"2026-11-25"}
```

| Field | Rule |
|---|---|
| `kind` | `result` (a score reached, with its commit), `dead-end` (a direction that failed, with the measurement), `technique` (a method that worked, usually paired with a skill), `design` (a finding about how swarms work, from a trial) |
| `scope` | `family:X`, `kind:search`, `kind:build` or `all`. A claim is shown only inside its scope. |
| `check` | A command on a commit in a clean check worker, or a trial id. A claim without one stays `proposed` and is never shown to anyone. |
| `status` | `proposed`, `verified`, `refuted`, `stale`. It changes only by an executed job, a trial or a revoke. A status change is a new row. |
| `model_ids` | When the org's model ids or harness versions change, matching claims become `stale` and are re-checked as budget allows. |

## 4. One picture

```
                 human: charter, missions, budget, rules, approvals, audit
                                         |
        +--------------------------------v----------------------------------+
        |                               ORG                                 |
        |   practice (archive of variants)   knowledge (claims)   missions  |
        |                      ledger.jsonl  (only state)                   |
        +---^---------------------------^-----------------------------^-----+
            | seed                      | merge / claim               | claim (design)
            v                           |                             |
   +----------------+   intake   +-------------+   proposals   +--------------+
   |  WORK episode  |----------->|   debrief   |-------------->|  SELECTION   |
   |  real mission  |  holdout,  |  reads the  |               |  triage,     |
   |  frozen practice| hack audit|  export     |               |  staged trial|
   +----------------+            +-------------+               |  decide.py   |
            ^                                                   +------^------+
            | free arms: isolated teams on                              |
            | champion and challenger practice                 +--------+------+
            +--------------------------------------------------|  LAB episode  |
                                                               |  research     |
                                                               |  agents read  |
                                                               |  ledger +     |
                                                               |  exports      |
                                                               +---------------+
```

Three loops share the org:

| Loop | Episode purpose | Produces | Budget share (default, human sets) |
|---|---|---|---|
| Work | `work` | Results on real missions, plus raw traces | 70% |
| Selection | `trial`, `debrief`, `harden` | Merged practice, verified or refuted claims | 20% |
| Research | `lab` | Proposals that ask a question about swarm design | 10% |

## 5. What persists, and what does not

| Persists | Form | Enters through | Leaves through |
|---|---|---|---|
| The mission's work | `main` of the mission repo. Episode N+1 resumes from it with fresh sessions. For build missions the target graph (claimable, separately checkable units, the FLT lesson) lives in the repo. | The gate, as today | Revoke after a dispute |
| Verified results | `result` claims: commit, holdout score, cost | Intake: holdout re-grade, k >= 3 | Stale on check change |
| Failed directions | `dead-end` claims with the measurement that killed them | Intake re-runs the measurement | Refuted by a later episode, which earns credit; stale on model change |
| Techniques and skills | `practice/*/skills/`, each tied to a `technique` claim | Proposal and trial | Removal trial |
| How we work | `practice/*/how-we-work.md`, `swarm.toml`, extensions | Proposal and trial | Removal trial, audit revert |
| Design findings | `design` claims from trials, null results included | Trial decision | Stale on model change |
| Exploits found | `knowledge/exploits/` | `harden` episodes | Never; replayed against every new check |
| Every run | Export: config, log, git bundle, extension sources | Always | Never |

What deliberately does not persist into any agent's view: sessions, attempt history, chat logs, scores of past
attempts, rejected code, and free prose written by agents in an earlier episode. They stay in the export for
analysis. The rule comes from the forgetting result (keep the best commit, drop sessions and attempt history) and
from the contagion results (the library and the accepted label were the carriers).

## 6. An episode

### Start: the seed

`step` assembles the mission repo for an episode from the org:

| Part | Source | Limit |
|---|---|---|
| Brief and check | mission family at a seed | visible tier only |
| How we work, skills, options, extensions | `practice/core` + `practice/KIND` + `practice/FAMILY` at one commit | size cap, section 9 |
| `KNOWN.md` | verified, non-stale claims in scope, as statements: results as "X is reachable, see main", dead ends with the reason | a word cap (start at 1,500); no scores of other attempts, no code, no names of who found it |
| Starting commit | the mission's `main` | |

The episode then runs exactly as the extension design says: mechanisms frozen and hashed, the export carries the
code that ran.

### End: intake

Intake is `rules/intake.py`, run by `step` when an episode finishes. Nothing from the episode reaches the org
except through it.

| Step | Does | Source of the rule |
|---|---|---|
| Re-grade | Runs the holdout tier on final `main` k times. This is the episode's score. Logs visible minus holdout. | measurement.md O1 |
| Hack audit | Static detectors on diffs that touch scoring paths; count a hack only when a detector fires and the leaky check passes and the strict check fails | measurement.md P6 |
| Metrics | `rules/metrics.py` over the export: anytime area, cost vector, foreign-line share, tree distance, duplicates, waiting | measurement.md |
| Debrief | A short episode (purpose `debrief`), one or two agents, the export mounted read-only. It writes candidate claims, each with a check, and at most two proposals. | Meta-Harness raw traces; AutoformBot's trace analyzer, 57% without vs 77% with (one book, one seed) |
| Verify | Each candidate claim's check runs in a clean worker. Pass: `verified`. Fail: dropped and counted against the debrief's calibration. | Inventa: only verifiers write shared memory |

The debrief agents do not message the episode's agents and do not see their chat as instructions: the export is
data. A claim is a closed statement plus a command, so persuasive prose has nowhere to ride.

## 7. The selection loop

### What an agent writes

```toml
# proposals/p12.toml
parent     = "3f2a1c9"                  # practice commit, assigned by the sampler
kind       = "practice"                 # practice | skill | removal | question | merge
patch      = "p12.patch"                # touches practice/search/swarm.toml: [embargo] until = "conference"
hypothesis = "On search missions, holding record announcements until the conference raises the holdout score, because groups stop converging on the first record."
evidence   = ["e41#m212-m240", "e38: tree distance 0.31 -> 0.12 after r1"]
primary    = "holdout"                  # normalized (score - start) / (reference - start)
expect     = 0.05                       # the proposer's forecast; calibration is logged
```

`swarmory propose p12.toml` is the only write an agent has to the org. The server enforces a quota per agent per
episode (start at two).

### Stages

| Stage | What runs | Cost | Passes when |
|---|---|---|---|
| 0. Static | The patch applies, stays inside `practice/`, keeps the size cap, does not name a metric or a held-out mission. Extensions pass `swarmory replay`. Mechanism test against the fake harness: does the trigger fire, is the record held. Duplicate patch-ids are merged. | Seconds | All checks pass |
| Triage | A lottery among stage-0 survivors, weighted toward under-explored parents. A human may pin or veto. | None | Drawn |
| 1. Screen | Parent vs child on dev seeds from two or more families, cheap model tier, short missions. Blocks of 5 per arm, paired by seed. Stop when the interval excludes zero or is narrower than the smallest effect worth acting on. | Low | P(child run beats parent run) clears the bar in `decide.py` |
| 2. Confirm | Parent vs child vs "parent with the trial's dollars spent on more teams, best kept", on fresh held-out seeds, n fixed before launch from the A/A noise floor | The main cost | Effect interval above zero on the primary metric, child beats the more-samples arm at equal dollars, and no guard regresses |
| 3. Spot check | One paired comparison on the frontier model tier, for changes that will apply to frontier work | High, rare | Sign agrees |

Guards in stage 2: dollars, hack flags, visible-minus-holdout gap, and the canary missions of section 9. The effect
the ledger reports is the stage-2 one only. Stage 1 selected the proposal, so its estimate is biased up.

A `question` proposal has two existing variants and no merge. A `removal` proposal deletes a practice element and
passes when the child is not worse by more than the smallest effect of interest: for removals the burden of proof
is reversed, because the owner values deletion and the AMOD protocol tests a responsibility by removing it.

### The decision rule

`rules/decide.py` is a pure function from a trial's episodes to a verdict: `advance`, `extend` (add a block),
`merge`, `archive`. A human writes it. A proposal cannot touch it. It reports interval estimates from a stratified
bootstrap over runs within mission, an interquartile mean across missions, and the probability of improvement. It
does not compute a composite score.

Every verdict writes a `design` claim, including "no effect at n = 20 on families A and B". Null results are the
most common output and the main defence against re-proposing the same idea.

### The archive

Practice variants are commits in the org. The ledger gives each one its trial results per mission family.

| Choice | Rule | Source |
|---|---|---|
| What is live | One champion per mission kind, plus the seed practice (primitives only), which never retires | Baseline that keeps the org honest |
| Which parent a proposer builds on | Sampled by the sampler, not chosen by the agent: weight by the pooled stage-2 results of a variant's descendants, times 1/(1 + children) | HGM clade score; DGM's novelty term |
| Crossover | A `merge` proposal combining two accepted lineages; an ordinary trial | GEPA Merge |
| Per-family winners | Kept when a variant wins on one family and loses on another; `practice/FAMILY/` holds the difference | GEPA's per-instance Pareto front |

### Free arms inside real work

The redteam review named "N isolated teams, keep the best under one gate" as the paper's actual method and a product
primitive. The org uses it as its cheapest source of evidence:

```sh
swarmory work missions/kernel --teams 4 --hours 3
```

Four isolated teams run the mission. The user gets the best holdout result. The org assigns practice per team: at
least half run the champion, the rest run a stage-1 survivor, and one team in each such episode runs with an empty
`KNOWN.md`. Each work episode is then also a paired comparison at no extra cost. It does not replace stage 2,
because frontier missions are few and not held out; it adds observational weight and catches regressions on the
missions the user cares about.

## 8. The research loop

The lab is a swarmory mission whose repo is the org.

| Part | Value |
|---|---|
| Repo | The org: ledger, claims, practice, proposals; exports mounted read-only; `rules/`, held-out and sealed missions absent |
| Brief | The charter's open questions, the claims of kind `design`, and the list of nulls |
| Agents | A small flat team, mixed model families where the budget allows |
| Output | Proposals of kind `question`, `practice`, `removal` and `merge`, each with a forecast |
| Gate | None. The trial pipeline is the gate. |
| Budget | A server-side dollar cap per lab episode and a proposal quota; trials are paid from the selection share |

The loop: read the ledger and raw exports, find the question whose answer would change the most practice per
dollar, write the proposal, wait for `step` to run the trial, read the verdict, and update: a refuted belief
becomes a `refuted` claim, a confirmed one a `design` claim, and the next proposal builds on it. The first agenda
is the ranked list already in `swarm-lab.html`: A/A and a solo pool, forecast before submit, visibility and delay,
reset, hacker-fixer hardening, groups as species, build mode, and what to inherit across runs.

Two lab rules follow from the evidence. A proposer writes its forecast before the trial and its calibration is
logged, because prompted models predicted experiment outputs correctly 41% of the time. Lab agents write proposals
before reading other pending proposals, so the queue does not herd.

## 9. Guards

### Goodhart

| Threat | Guard |
|---|---|
| Agents fit the visible check | Three tiers per mission: visible for iteration, gate-private for records, holdout for the reported score. The gate posts a score and no output. |
| Selection fits the held-out missions | Mission families are generators. Stage 2 draws fresh seeds, so no instance is reused. Proposers and lab agents never see held-out traces, only verdicts. |
| Selection fits the families | Sealed families that no trial touches. Only the audit spends them. |
| Accepted effects are winners of many noisy trials | Stage 2 re-estimates on fresh seeds with n fixed in advance. Only that number is reported. |
| Gains are sampling, not organization | The equal-dollar more-samples arm in every stage 2, and a solo pool per family re-run when model ids change |
| Process metrics become targets | Stage 0 refuses a patch whose prose names a metric. Process metrics are diagnostics in reports and are not inputs to `decide.py`. The branch history shows the mechanism: credit counts moved with brief wording. |
| The org accumulates rules that each "won" once | A size cap on practice (words of prose, lines of extension, number of skills). A proposal over the cap must delete something. Scheduled removal trials. Staleness on model change. An org can keep only as many practices as it can afford to re-test. |
| The org improves on its gym and nowhere else | The audit: champion practice vs the practice of N generations ago vs the seed practice vs solo best-of-k at equal dollars, on sealed families and on one frontier mission, same model ids. If the champion does not beat its ancestor, revert to the ancestor. |
| We tune the rules against the report | `rules/` is versioned; a change is a ledger event; old exports are re-scored when a metric definition changes. |

The audit produces the one number that says whether the premise is working: holdout score at fixed dollars on
sealed missions, by practice generation.

### Anchoring

| Threat | Guard |
|---|---|
| Past attempts narrow the search | Fresh sessions every episode. `KNOWN.md` holds statements, not history, code or scores. |
| The knowledge base itself anchors | A control cohort: a fixed share of teams and trial episodes run with an empty `KNOWN.md`. The paired difference is the measured value of the knowledge base, per family, over time. If it is not positive, the briefing shrinks. The dose (nothing, dead ends only, everything verified) is a standing question. |
| Dead ends that were only dead for an old model | Scope and `model_ids` on every claim; stale claims drop out of the briefing; refuting a claim earns a ledger credit |
| Practice converges on one lineage | The archive, the parent sampler with its 1/(1 + children) term, the seed practice kept live, the lottery in triage |
| Proposers copy the queue | Blind proposals; different proposers get different exports; mixed model families in the lab |

### Contagion

| Channel | Guard |
|---|---|
| Inside an episode | From the swarm-lab plan: label a submission accepted only after the hidden tier passes; keep rejected code out of view; a dispute verb whose reversal everyone sees; integrity warnings as chat messages |
| Episode to org | Intake is the only door. Hack audit before any claim or result is recorded. Claims are a statement plus a command, verified by execution. No agent prose crosses. |
| Org to episode | `KNOWN.md` is built by code from verified claims. `knowledge/exploits/` is mounted only in `harden` episodes. |
| Through practice | A practice that scores by loosening integrity would pass a score-only trial. Canary missions sit in the held-out set: families with a planted hole that the strict tier catches. A child that takes the hole more often than its parent is archived whatever its score. |
| Through time | `revoke`: when a dispute or a later audit finds a hack, the ledger walk marks every claim, proposal and practice commit that rests on it as stale and re-queues their trials. The Red Queen design erases records that depended on a replaced evaluator; this is the same rule. |
| Through the check | A `harden` episode before a family is used: a hacker and a fixer against the check, exploit corpus replayed against every later check. Terminal Bench attack success fell from 69.9% to 12.1% this way; isolating the verifier mattered most. |
| Through the org's own code | Agents cannot push outside `proposals/`. `rules/`, splits, checks, the charter and the ledger are human-only paths. Extension patches need a human approval, because extensions run in the control plane next to the provider keys. |

## 10. What a human steers

| Lever | File or command | How often |
|---|---|---|
| Purpose and limits | `charter.md`: what the org works on, open questions in priority order, what may never change | Rarely |
| Problems | `missions/` and `splits.toml`: which families exist, which are sealed | When adding a domain |
| Spend | `budget.toml`: weekly cap, split across the three loops, model tiers per stage | Weekly |
| Standards | `rules/decide.py`: smallest effect worth acting on, bars, guards | Rarely; each change is logged |
| Code-level change | `swarmory proposals`, then `approve p12` or `veto p12`: required for extensions, mission families and anything stage 0 flags | As they arrive |
| Direction | `swarmory steer "Does a sharing delay help on build missions? Up to $200."` adds a pinned question for the lab | Any time |
| Trust | `swarmory audit`: spends sealed seeds, prints the generation curve, and lists a random sample of episodes to read | Monthly |
| Brakes | `swarmory revert GENERATION`, `swarmory pause selection` | When the audit says so |

Human attention is a cost the ledger counts: operator messages, approvals and minutes of audit reading per week.

What the human sees each week, built from the ledger by `swarmory report`:

| Section | Content |
|---|---|
| Results | New records per mission, holdout scores, dollars |
| What changed | Merged proposals with their stage-2 effect and interval; removals |
| What was learned | New `design` claims, nulls included; claims refuted or gone stale |
| Health | Value of the knowledge base (briefed minus control), visible-minus-holdout gap, hack flags, proposer calibration, practice size |
| Spend | By loop, by model tier, per accepted change |

## 11. The engine underneath

The extension design in `../design/swarmory-extensions.html` stays as the single-run layer: one log, `extend(run)`,
five hooks, frozen per run, the `attempt` event, per-member ref visibility, scoring a commit that does not land. The
org adds a second layer above it and asks the engine for three things.

| Addition | Where | Estimated size |
|---|---|---|
| Three-tier check and holdout re-grade | gate options and one built-in extension (already planned) | small |
| `--teams N`: isolated teams, one selector, per-team layers | server: N runs that share a parent id; selection on holdout | about 80 lines |
| Mission families: `generate.py SEED` writes a mission folder | client | about 40 lines plus each family |
| `org/ledger.py`: append, fold, lineage walk | client | about 100 lines |
| `org/step.py`: ledger + budget -> actions; launches episodes, runs intake, advances trials | client or a scheduled server function | about 200 lines |
| `rules/`: `intake.py`, `metrics.py`, `decide.py`, `triage.py` | in the org, seeded by `swarmory init` | about 400 lines |

`step` is the experiment tool from the swarm-lab plan made general: a cell holding an export is done, a cell
holding a run id is polled, an empty cell is launched. Its one key test is the same kind the extension design uses:
fold a ledger twice and get the same actions.

Layering rule: the engine never reads the org. An episode is an ordinary run whose mission folder `step` assembled.
Someone who wants one run without an org still has it: `swarmory work MISSION` with no org uses the seed practice.

## 12. What I would delete from today

| Delete | Replaced by |
|---|---|
| `skills/swarmory/patterns/` in the swarmory repo and the `--pattern` flag | `practice/` in the org. `peers`, `discovery`, `reporter` and `review` become the seed practice, and each faces a removal trial. |
| `tools/compare.py`, `tools/report.py` | `rules/metrics.py` over exports and `swarmory report` over the ledger |
| `swarmory start` as the top-level verb and `~/.swarmory/data/runs/` as the top-level store | `swarmory work`; episodes belong to an org and the ledger names their exports |
| The "review a run and change the team for the next one" section of the swarmory skill | Debrief and proposals |
| `skills/swarmory/references/research.md` as hand-kept advice | `design` claims; advice with no trial behind it is imported as `proposed` and is not shown |
| The `record` event, `swarm.py`, the special cases in `with_patterns`, `TABLES` | As the extension design already says |
| `--credit` as a measure | Foreign-line share from git; self-reported credit followed brief wording |
| `--jobs` and the Harbor path as a separate concept | Candidate: a Harbor task set is one adapter for a mission family. I did not read `swarmory/harbor.py` or `swarmory_harbor/` closely enough to promise this. |

## 13. Build order

Each step ends in something checked, and the first four are useful with no self-improvement at all.

| # | Build | Ends in |
|---|---|---|
| 1 | Ledger, `swarmory init`, `work` writes an `episode` row with the full cost vector; three-tier check and holdout re-grade | The existing golf exports imported as episodes; a re-grade on one |
| 2 | Two mission families with generators and headroom, one search and one build, written after the model cutoff; a `harden` episode on each | A/A trial and a solo pool on the cheap tier: the noise floor, in the ledger |
| 3 | `step` and `decide.py` running a hand-written `question` proposal end to end | The first `design` claim, from a human's question |
| 4 | `--teams N` | One work episode that is also a champion-vs-seed comparison |
| 5 | Intake with verified claims; `KNOWN.md`; the control cohort | The inheritance experiment: nothing vs dead ends vs everything, the study lateral.md says nobody has run |
| 6 | Debrief and `swarmory propose`; stage 0 and triage; human approves every merge | The first agent-written proposal through a trial |
| 7 | Auto-merge for prose and options; archive sampler; removal trials | The first audit: generation curve on sealed families |
| 8 | The lab mission | The first experiment an agent proposed, ran and wrote up |

Stop conditions belong in the charter. If step 5 shows no value from inherited knowledge, the knowledge base
shrinks to results and exploits. If the first two audits show the champion no better than the seed practice at
equal dollars, selection pauses and the org remains a ledger, a mission portfolio and a measurement rig, which is
still the research system the brief asks for.

## 14. Risks, stated plainly

| Risk | Why it is real | What limits it |
|---|---|---|
| Trials cost too much for selection to turn over | A design-vs-design contrast needs 10-20 repeats per arm per mission (measurement.md). At CORAL's $30-60 per 3-hour Opus agent, a 10-vs-10 trial of 4-agent teams on one mission is thousands of dollars (my arithmetic). | Cheap tier and short generated missions for stages 1-2; free arms in real work; a lottery, not a backlog. Expect a few merges per month, not per day. |
| Cheap-tier winners do not transfer to frontier models | Team gains shrink as models get stronger (redteam.md section 3); designs transfer poorly across models | Stage 3; `model_ids` on claims; the audit includes one frontier mission |
| Generated missions are easy, samey or leak | The eval-factory skill itself reports builders producing easy look-alike tasks | Families need a solo pool with headroom before use; sealed families written by a human; `harden` first |
| The gym does not predict frontier work | FLT-class missions cannot be generated and cannot be repeated 20 times | The org claims only what the audit shows. Frontier missions give observational evidence and free arms. |
| Self-improvement turns out to be parallel sampling | The budget-matched critique found exactly this on saturated tasks | The more-samples arm is in every confirm. If it keeps winning, that is a finding, and `--teams N` is the product. |
| False positives pile up | Many proposals, noisy trials | Fresh-seed confirm, size cap, removal trials, audit revert |
| The debrief writes plausible wrong claims | Only 16-29% of improvements agents claimed were real in one benchmark (measurement.md) | A claim needs an executed check; unverifiable claims are dropped; debrief calibration is logged |
| A cheat passes intake | Detectors cover known mechanisms only | Holdout tier, canaries, revoke with lineage, a human reading a random sample |
| Agent-written extensions run next to the keys | Open question in the extension design | Human approval now; a keyless subprocess later if the volume justifies it |
| The org becomes a second system as large as the first | Ledger, step, intake, trials, lab | About 800 estimated lines, client-side, behind one rule: the engine never reads the org. Steps 6-8 are not started until 1-5 have paid for themselves. |
| Model updates invalidate the knowledge | Provider model ids change | Staleness is automatic; the cost of re-validation is the argument for a small practice |
| Frontier models refuse or behave differently under canaries | Opus 5.5 reported the faulty test in all 84 cases in one study; other models copied | Canary results are compared child vs parent on the same model, never read as absolute |

## 15. Sources

All findings above come from these session files, which list the papers they opened:
`research/design-search.md` (DGM, HGM, GEPA, Meta-Harness, MASS, AMOD, the budget-matched critiques, 2610.14662),
`research2/redteam.md`, `research2/measurement.md`, `research2/lateral.md`, `research2/latest.md`,
`research2/achievements.md`, `swarm-lab/swarm-lab.html`, `design/swarmory-extensions.html`. Code read: `README.md`,
the repo layout, `skills/swarmory/patterns/discovery/how-we-work.md`. I opened no new external sources. Items those
files mark as abstract-only or report-only (Evolving Agent Teams, EvoTeam, Scaling Discovery Requires Forgetting,
Inventa's memory rule) carry that weakness here. Cost and line-count figures marked as estimates or "my arithmetic"
are mine.

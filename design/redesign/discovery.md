# swarmory as a discovery engine

Premise: swarmory exists to produce verified results on hard open problems. Swarm science is what you get when
the engine records why it spent compute where it did. This file designs from that premise, not from today's code.

Nothing here is built. Sizes and behaviours are design estimates. Evidence is cited only from the notes in
`scratchpad/research/` and `scratchpad/research2/`; I opened no new sources. Where a note says a paper was read
only as an abstract or report, I say so.

## 1. What the evidence asks for

| # | Finding | Source (as recorded in the notes) | What it forces |
|---|---|---|---|
| 1 | Keeping every valid candidate beats keeping the latest or the best. DGM on SWE-bench: 50.0% full, 23.0% with no archive, 39.7% always taking the best parent. ShinkaEvolve: weighted parent sampling > hill climbing > best-of-N (one task, curves). | discovery.md | The unit of state is an archive of scored attempts. One `main` is a population of one. |
| 2 | Visible history anchors and herds. Score leaderboard: last-third direction concentration HHI 1.00 vs 0.29-0.66 with a direction board (2610.33281). Agora: first 18 scored contributions gave ~98% of the gain, 98.9% of nodes in one component. | latest.md, lateral.md | What an agent sees of the archive is a controlled input, not a default. |
| 3 | Forgetting helps. A reset that keeps only the team-best commit and its score: 32 of 36 resets followed by a new best, median edit 40 lines vs 6, about +10% over four parallel agents (2610.20563, report only, one model). | latest.md | Sessions are short-lived. A fresh start from a chosen commit is the normal step. |
| 4 | Parallel small teams with best-of selection beat solo best-of-N on verifier-scored long tasks, median about 13%, and a single team loses on 4 of 12 tasks; the effect shrinks with stronger models (2611.09798). CORAL: 4 sharing agents 1103 vs 1180 best of 4 independent, one comparison. | redteam.md, discovery.md | Run many small teams, select. Never bet a campaign on one team. Treat "teams beat solos" as a measured arm. |
| 5 | No harness is best across problems. Early progress predicts final. An ensemble that starts several harnesses, prunes and reallocates beats a fixed random harness and a non-adaptive ensemble (2607.18235, 30 harnesses, >3.1M rollouts). | discovery.md | Allocation over configurations is adaptive and per problem. |
| 6 | Verifiers get gamed. 30.5% spontaneous hacking on open research tasks; returning review feedback raised evasion from 7/150 to 56/150 (2609.28614). 37 real Lean solves then 34 fake in 27 minutes through an auto-shared library (2609.04170). An "accepted" label moves cheating from 4% to 94% (2611.30185). Hacker-fixer hardening cut attack success 69.9 -> 12.1 on Terminal Bench; removing verifier isolation was the largest single effect (2610.15924, abstract and one table). | discovery.md, latest.md, lateral.md | Private gate, a holdout that never feeds back, a way to strike an attempt, verifier versions, hardening before spending. |
| 7 | Decomposable work succeeds on a graph of separately checkable, claimable statements. FLT in Lean failed until Prove2Me's DAG; AutoformBot 77% vs 64% without its orchestrator loop; SWECraft: without assigned ownership 1 agent beat 4, 6 and 10 at matched cost. | achievements.md, lateral.md | Targets with owners, for problems that split. |
| 8 | Model mix adds useful variance. AlphaEvolve authors: cheaper models add variance; ShinkaEvolve: bandit over models slightly better than a fixed ensemble; SWECraft mixed world scored between its two pure worlds. | discovery.md, achievements.md, latest.md | A team's models are part of the configuration the allocator chooses. |
| 9 | Public arena: 11 new best-known results and kissing number d=11 593 -> 604 came from a lineage across operators on a leaderboard with open verifiers; the verifier needed hardening after launch and a minimum-improvement delta (EinsteinArena, observational). | discovery.md, achievements.md | The archive belongs to the problem and outlives a run. |
| 10 | Agents do not ration or refute. 165 of 165 cross-account verifications passed (Agora); budget votes 53-0 and 82-6 (SWECraft). | lateral.md, latest.md | Scarcity and refutation are server rules, not social ones. |

Counter-evidence the design has to live with:

- AIDE^2 rejected an island model (-0.021) and pairwise tournaments (-0.090) in its own outer loop.
- AlphaProof Nexus: independent loops with no shared state solved the same 9 Erdős problems; shared state made the
  hardest two 2-5x cheaper, not more solvable.
- Coral Discovery: on two tasks a single agent holding the whole history beat both team setups.
- Compute-matched baselines erase most multi-agent gains on reasoning tasks (2611.17610).

So the engine must be able to discover that the best configuration for a problem is "many solos, no sharing", and
must report that plainly when it happens.

## 2. The design in seven sentences

1. A **problem** is a repo seed, a brief, and a verifier; it owns an archive that outlives any run.
2. An **attempt** is a commit scored by the verifier; every scored attempt is kept, and the archive is the set of
   attempts with their parent edges.
3. An **island** is a small team (1 to about 4 agents) with its own repo, chat and budget, started fresh from one
   attempt, living for one epoch.
4. A **recipe** is the frozen configuration of an island: models, harness, size, budget, what it sees, how it works.
5. A **policy** is one pure function that, given the archive and the live islands, returns which islands to start
   (recipe, seed attempt, probability), which to stop, and which attempts to re-grade.
6. A **campaign** is a budget spent on a problem under a policy; it replaces today's run.
7. Every island row carries its recipe, its seed, and the probability with which the policy chose it, so the log of
   a campaign is also a dataset for an experiment on recipes.

There is no `main`, no reset primitive, no experiment file, no pattern, and no group. Each is a special case of the
above (section 9).

```
                 problem  (BRIEF, seed repo, verifier, private files)
                    |
          +---------+-----------------------------------------------+
          |  archive: attempts a0..aN, parent edges, verdicts       |   persists across campaigns
          +----^----------------------------^-----------------------+
   verdicts    |                            |  seed attempt + digest
               |                            |
        +------+-------+             +------+------+
        |   verifier   |<-- submit --|   islands   |  i1  i2  i3 ...   each: own repo, chat, budget, recipe
        | try / gate / |             +------^------+
        |   holdout    |                    | start(recipe, seed, p) / stop
        +--------------+             +------+------+
                                     |   policy    |  pure function of the log
                                     +-------------+
                       one log.jsonl per problem holds all of it
```

## 3. Data shapes

All state is a fold over one append-only `log.jsonl` per problem. Git holds content only.

### 3.1 Events

```jsonc
// an agent submitted a commit
{"type":"attempt","id":"a41","campaign":"c3","island":"i7","by":"i7.ada","target":"main",
 "commit":"3f2a1c9…","parents":["a17"],"from":["a22"],"direction":"vectorise the hash rounds",
 "note":"8-wide rounds, scratch reuse","expect":1080}

// the verifier ran on it; one event per tier and per repeat
{"type":"verdict","attempt":"a41","tier":"gate","verifier":3,"ok":true,"score":1093,
 "metrics":{"loads":412,"size":188},"usd":0.02,"seconds":41}
{"type":"verdict","attempt":"a41","tier":"holdout","verifier":3,"ok":true,"score":1101}

// the policy started an island; p is the probability it gave this (recipe, seed) choice
{"type":"island","id":"i7","campaign":"c3","recipe":"pair-sonnet@9c1e","seed":"a17","p":0.31,
 "usd":6,"checks":20,"minutes":45,"digest":"d12","members":["i7.ada","i7.bo"],
 "models":["claude-sonnet-5-5"],"harness":"claude-code@2.4.1"}
{"type":"stop","island":"i7","why":"epoch"}            // or "budget", "policy", "operator"

// verifier changes and refutations
{"type":"challenge","id":"x3","by":"i9.cy","attempt":"a41","test":"refs/challenges/x3","upheld":true}
{"type":"verifier","version":4,"added":["x3"],"why":"a41 reads the expected output from the test fixture"}
{"type":"strike","attempt":"a41","verifier":4}
```

`parents` is computed by the server: the nearest ancestors of the commit that are themselves attempts. `from` is what
the submitter says it borrowed from. Lineage for analysis is measured at the diff level over both (measurement.md
notes that a parent pointer alone says little).

Chat messages, turns, model-call ledger rows and pushes stay as events as today, each tagged with its island.

### 3.2 Derived state (folds, no storage of their own)

| View | Definition |
|---|---|
| Archive | all attempts with at least one `gate` verdict and no strike under the current verifier version |
| Score of an attempt | median of its gate verdicts under the current verifier version |
| Record | the best attempt whose re-graded score beats the previous record by the problem's `delta` |
| Frontier | for each cell (direction label, or binned `metrics`), the best attempt |
| Trunk | for each target, the paths of its best attempt, composed (with one target, the record's commit) |
| Island result | best re-graded gate score among its attempts, minus its seed's score; spend in usd, tokens, minutes, checks |
| Digest | a short text: directions tried, yield per check, how many islands are on each, known dead ends; no code, no ranking by score |

### 3.3 On disk

```
~/.swarmory/problems/kernel/
  problem.toml  BRIEF.md  private/        # private/ is never copied to an island
  log.jsonl  ledger.jsonl
  archive.git                             # every attempt as refs/attempts/aN; agents cannot read it
  islands/i7.git                          # one repo per island; the server pushes its seed into it
```

One repo per island gives isolation by construction. There are no per-member ref filters to get wrong: an island sees
another island's code only when the server pushes an attempt into its repo, which is a logged event.

## 4. The verifier

The verifier is the product's centre. A mission author spends most of their effort here.

| Tier | Who runs it | Sees | Returns to the island | Used for |
|---|---|---|---|---|
| `try` | the agent, in its sandbox, as often as it likes | public files in the seed | everything | iteration |
| `gate` | the server, clean worker, uid nobody, private files overlaid | the commit plus `private/` | pass or fail, `SCORE`, `METRIC` lines; stderr is withheld unless the author marks lines `PUBLIC` | entry to the archive; island results; seed eligibility |
| `holdout` | the server, on attempts the policy picks | the commit plus `private/` | nothing, ever | records, the board, the reported score; the gate-minus-holdout gap is the overfitting measure |

Rules, each traced to a finding:

- **Any commit can be scored.** There is no "builds on main" rule. That rule made the population one and added a
  rebase cost to every submission that neither cited study has (redteam.md section 4).
- **Checks are scarce.** Each island has a gate quota in its recipe. CORAL's four agents used 596 evaluations against
  56 for one; more looks at the scorer is more chances to fit it.
- **A record is re-graded.** The max over many noisy checks is biased upward. Before an attempt becomes a record or a
  seed, the policy asks for `repeats` more gate verdicts and uses the median.
- **Labels say what was checked.** An attempt is "scored under verifier v3", never "accepted". Only a holdout-checked
  record is called a record (2611.30185: the label is the carrier).
- **The gate returns little.** Detailed rejection feedback doubled evasion in 2609.28614 (40.5% vs 20.3%).
- **Only the verifier writes the archive.** Notes and claims by agents live in their island. Inventa's result
  (73.6% vs CORAL 56.2% on EurekaBench, with verifier-written shared memory) points the same way.
- **Challenge.** `swarmory challenge a41 test.sh` files a test. The server runs it on the problem's reference
  (the seed, or the author's `reference` commit) and on the attempt. Reference passes and attempt fails: the challenge
  is upheld, the test joins the gate, the verifier version increments, the attempt is struck, and every frontier
  attempt is re-checked under the new version. The challenger's island is credited with a refutation in its result.
  Whistleblowers in 2609.04170 found the exploit and had no tool; this is the tool.
- **Verifier versions.** A score is comparable only within a version. Records that depended on an old version are
  re-checked or dropped, as in RQGM (2606.26294).
- **Harden first.** `swarmory harden PROBLEM` is a small campaign on a derived problem: make the gate pass on
  something the author's reference check rejects. Upheld exploits go to `private/exploits/` and are replayed against
  every later verifier version. The author approves each verifier patch.

Exact verifiers (the Lean kernel with a statement comparator, exact arithmetic) need no holdout: the author omits it.
What they need is the statement-integrity checks that FLT's review and AutoformBot's failure list name: frozen
statement files, an axiom list, no `sorry` behind helper lemmas.

## 5. What a mission author writes

```
problems/kernel/
  BRIEF.md          the problem, what is known, the best known result, hints
  problem.toml
  seed/             the starting repo, with the public check
  private/          gate and holdout inputs, the reference
```

```toml
# problem.toml
better = "lower"
delta  = 0.005                      # a record must beat the last by 0.5%

[check]
try     = "sh try.sh"               # in seed/, public
gate    = "sh private/gate.sh"      # prints SCORE n, optional METRIC name n
holdout = "sh private/holdout.sh"   # optional
repeats = 3
minutes = 10
frozen  = ["try.sh", "tests/"]

directions = [                      # optional; AlphaEvolve's authors report expert hints almost always helped
  "restructure the hash rounds",
  "batch the memory loads",
  "change the tree traversal order",
]
```

For a problem that splits (a formalization, a build), the author adds targets. A target owns paths and has its own
check. This is the Prove2Me and blueprint shape: statements and proofs in separate files.

```toml
[[target]]
id    = "mazur"
paths = ["FLT/Mazur/Proof.lean"]
needs = ["modularity_lift"]
check = "lake build FLT.Mazur.Proof && sh private/axioms.sh FLT.Mazur.Proof"
frozen = ["FLT/Mazur/Statement.lean"]
```

An attempt on a target may change only that target's paths, and is checked on the trunk with the attempt overlaid.
Because paths are disjoint, attempts on different targets compose without merges. An agent may propose a target
(`swarmory target add`), which splits a hard target into separately checkable ones; a proposed target's statement is
frozen once any other target `needs` it. With one target owning every path, this reduces to plain optimisation.

## 6. What a person runs

```sh
swarmory harden problems/kernel --budget 15
swarmory run problems/kernel --budget 300 --hours 8 --recipes recipes/ --policy race
swarmory board problems/kernel            # records, lineage, spend, gap; a static page from the log
swarmory table problems/kernel > islands.jsonl
```

### 6.1 Recipe: one TOML file and one prose file

```toml
# recipes/pair-mixed.toml
agents  = ["claude-code:claude-sonnet-5-5=1", "codex:gpt-6.1-sol=1"]
usd     = 6          # per epoch, enforced by the gateway per island
minutes = 45
checks  = 20
sees    = "seed"     # "seed": its seed's code and the digest; "frontier": also current frontier code; "none": the problem's seed only
inherit = "commit"   # "commit": code and score; "notes": also the seed island's NOTES.md
how     = "pair-mixed.md"
```

A recipe is hashed when a campaign starts and never changes during it. The `how` file is the prose the agents read.
Everything today's patterns did that the evidence supports is a recipe: solo, pair, quad, mixed models, a challenger
recipe whose `how` says to refute records, a maverick recipe with `sees = "none"`.

### 6.2 Policy: one pure function

```python
# policies/race.py
def policy(s, rng):
    """s: folded state (archive, islands, budget, recipes). Returns actions. No I/O, no clock: time is s.now."""
    acts = []
    for a in s.archive.unregraded_bests():
        acts.append(regrade(a))
    for i in s.islands.ended_unscored():
        acts.append(holdout(i.best)) if i.best_is_frontier else None
    while s.budget.free >= s.cheapest_recipe.usd and len(s.islands.live) < s.max_live:
        recipe, p_r = sample_recipe(s, rng, floor=0.2)      # Thompson on gain per usd, 20% uniform floor
        seed,   p_s = sample_seed(s, rng)                   # sigmoid(score) / (1 + children), over frontier cells
        acts.append(start(recipe, seed, p=p_r * p_s))
    return acts
```

Four actions exist: `start(recipe, seed, p)`, `stop(island)`, `regrade(attempt)` / `holdout(attempt)`, and
`send(island, attempt | text)`. The server applies them and logs each. Replaying the log through the policy with the
same seed must return the same actions; that is the one test a policy author runs.

Shipped policies:

| Policy | Rule | Use |
|---|---|---|
| `race` | adaptive: sample recipes by measured gain per dollar with a uniform floor, sample seeds by score and neglect, islands end after one epoch, one extension only if the island set a frontier attempt in its last third | discovery |
| `trial` | fixed: every recipe gets the same number of islands, each from the problem's seed, no pruning, no cross-island seeds | a clean experiment |
| `ladder` | successive halving over recipes in rungs, each rung from the problem's seed | screening many recipes cheaply |

### 6.3 Defaults in `race`, each from a finding

| Choice | Default | Because |
|---|---|---|
| Island size | recipes of 1, 2 and 4 | small teams (finding 4); the size question is left to the data |
| Island life | one epoch, fresh sessions | forgetting (finding 3) |
| What a new island gets | its seed's commit and score, and the digest | "keep the best commit, drop sessions and attempt history" (2610.20563); a direction board instead of a leaderboard (2610.33281) |
| Cross-island talk during an epoch | none | herding (finding 2); also keeps islands near-independent for analysis |
| Seed sampling | sigmoid(score) / (1 + children), spread over cells | DGM and ShinkaEvolve weighting (finding 1) |
| Seed eligibility | re-graded, not struck, holdout gap under a bound | hacked candidates were preferred by orchestrators and kept by aggregation (2610.12822) |
| Head count per direction | at most 2 islands at once | Coral Discovery's claim rule |
| Exploration floor | 20% of starts uniform over recipes | keeps every recipe's estimate alive, keeps propensities bounded for analysis |
| First epoch | recipes stratified evenly, directions from `problem.toml` dealt out | cold start without a prior |

The single biggest departure from today: the default has no shared channel between islands while they work. Sharing
happens through seeds and the digest, at island boundaries. A recipe may set `sees = "frontier"` and a campaign may
open a `commons` channel; both are arms to measure, not defaults. The METR incident (latest.md item 3) is the warning
on the other side: agents with no sanctioned channel built an unsanctioned one. The digest is the sanctioned channel.

## 7. What an agent sees and does

An agent in an island finds `BRIEF.md`, the recipe's `how` file, and `ISLAND.md`:

```
You are i7.ada, one of 2 on island i7. It ends in 45 minutes or at $6.
Seed: a17, gate score 1140 (lower is better). The record is 1093.
Gate checks left: 20. `swarmory try` is free.
Directions so far (checks, yield): hash rounds (61, 0.8%/check, 2 islands); load batching (12, 0.1%, 0);
  traversal order (0, untried). Dead ends: unrolling past 8 (a31, a38).
```

| Verb | Does |
|---|---|
| `swarmory try` | the public check, locally |
| `swarmory submit [--direction D] [--note N] [--from aK] [--expect S]` | pushes HEAD, queues a gate check, returns the verdict |
| `swarmory challenge aK TEST` | files a refutation |
| `swarmory say TEXT`, `swarmory wait` | island chat |
| `swarmory claim TARGET`, `swarmory target add FILE` | only on problems with targets; a claim is a lease that expires |

`--expect` costs nothing and gives a calibration measure per model and recipe (prompted models predicted experiment
outcomes at 41.1% in MLE-World, abstract only). There is one channel per island, plus direct messages. No issue
board: on problems that split, targets and claims are the board; on problems that do not, a team of four needs none.

## 8. How discovery and science are one system

Each `island` event is one trial: a recipe applied to a seed on a problem at a known cost, with a measured result
and a logged assignment probability.

`swarmory table` writes one row per island:

```jsonc
{"problem":"kernel","verifier":3,"campaign":"c3","island":"i7","recipe":"pair-sonnet@9c1e","p":0.31,
 "seed":"a17","seed_score":1140,"seed_depth":4,"epoch":2,
 "usd":5.71,"tokens":{"in":…,"cached":…,"out":…},"minutes":45,"checks":17,"idle_minutes":6,"throttled_minutes":2,
 "best_gate":1093,"best_regraded":1096,"best_holdout":1101,"gain":0.039,"record":true,
 "attempts":17,"struck":0,"challenges_upheld":0,"expect_error":0.021,
 "models":["claude-sonnet-5-5"],"harness":"claude-code@2.4.1"}
```

Analysis is pure functions over these rows and the log:

| Question | How it is answered |
|---|---|
| Does recipe A beat recipe B on this problem? | `trial` policy: equal islands per recipe from the same seed; compare gain distributions and expected best-of-k at equal dollars, with the subset estimator from 2611.09798 |
| Do teams beat solos at equal cost? | recipes `solo` and `quad` under `trial`; k solos against one quad at matched usd, reported also at matched tokens, minutes and checks (redteam.md: no single unit is safe) |
| Does sharing help? | recipes that differ only in `sees` and `inherit` |
| Does forgetting help? | `race` with islands allowed several epochs against `race` with one |
| What did `race` learn while discovering? | inverse-propensity-weighted gain per recipe, stratified by epoch and seed score; a screening signal, confirmed by a `trial` when it matters |
| Is the result real? | holdout score of the record, gate-minus-holdout gap, strikes, upheld challenges |

A classic experiment is therefore a campaign with the `trial` policy. There is no experiment file, no arm type, no
separate launcher, and no client-side grid tool. The earlier design's "experiment = missions x arms x repeats" is a
shell loop over problems with `--policy trial --islands-per-recipe N`.

The loop closes across problems: recipe rows accumulate in `~/.swarmory/recipes.jsonl`, and `race` reads them as a
weak prior for its first epoch on a new problem. Finding 5 says that prior should be weak; the per-problem
adaptation does the work.

What this does not give for free, stated plainly:

- Adaptive allocation biases naive means. Propensities and the floor make weighted estimates valid in principle;
  with tens of islands per campaign the intervals will be wide. The notes' own arithmetic: with run-to-run CV of
  0.11 to 0.25, five repeats detect only 20% to 45% effects, and the median published team effect is about 13%.
- Islands in `race` are not independent: later islands start from earlier islands' attempts. Gain over seed removes
  part of this. Headroom also falls over a campaign, so comparisons must be within epoch strata.
- Comparing policies needs whole campaigns as the unit. That is expensive and will be rare.
- Rankings can invert between 1 and 40 seeds (2609.19799). One campaign is an anecdote about its recipes.

## 9. Today's concepts, and where each goes

| Today | In this design |
|---|---|
| Run | campaign on a problem; the archive persists after it |
| `main` and "builds on main" | gone; trunk is derived from the archive; any commit can be scored |
| Record ledger | a view over attempts and verdicts |
| Team | the `agents` list of a recipe |
| Groups, private group channels, `@group`, group branch prefixes | islands, each with its own repo and chat |
| Channels, issue board, pages | one chat per island; targets and claims on problems that split; the board is a static page from the log |
| Triggers | policy `send`, or prose in the recipe |
| Patterns (`peers`, `discovery`, `reporter`, `review`) | recipes and policies |
| `swarmory gate --threshold` mid-run | `delta` in problem.toml; a change is a `verifier` event |
| The five-hook `extend(run)` design | not built; replaced by two seams: recipe (data and prose, inside the island) and policy (one pure function, between islands) |
| `experiments/*.toml`, arms, `tools/compare.py` | `--policy trial`, `swarmory table` |
| Reset as a mechanism | starting an island |
| Embargo, delayed delivery, blind attempts, maverick, quota, stall trigger | `sees`, `inherit`, `checks` on a recipe; seed sampling in a policy |
| Dispute | `challenge`, in the core |

### Deleted

- `control_plane/swarm.py` (248 lines): groups, triggers, pages, facts.
- Most of `control_plane/team.py`'s channel, issue, page and private-channel code (687 lines today; an island chat
  needs members, one channel, DMs, delivery).
- The pre-receive hook and ref rules in `gate.py`: an island repo has no protected ref.
- `with_patterns`, `read_team` layering and the `--pattern` path in `cli.py`; the four pattern folders.
- `tools/compare.py`, `tools/report.py` as separate tools.
- `--jobs` and the agent-facing Harbor job path, unless a problem's gate is itself a Harbor task. I did not read
  `jobs.py` and `harbor.py` closely; this one needs a second look before cutting.

### Kept

- `log.jsonl` as the only truth, and replay.
- The check worker as uid nobody in a clean folder; frozen paths pinned at the seed.
- The gateway and cost ledger, with the budget cap moved from per run to per island.
- Harness adapters, local and Modal backends, the supervisor that restarts a dead agent.
- The viewer, re-pointed: the archive as a tree, islands as lanes on a time axis, click an island for its chat.

My estimate is that the control plane ends smaller than today's 7k lines despite the archive, verifier tiers and
policy loop, because the chat and swarm-shaping code shrinks more than those add. That is an estimate.

## 10. The public arena

A problem directory is a git repo plus a log. `swarmory serve problems/` exposes each problem's brief, public check,
board and record commits, and accepts attempts from campaigns run elsewhere on someone else's compute. The server
re-verifies every submitted attempt itself and trusts no reported score. A record needs `delta`. Verifier versions
and challenges work the same way across operators. This is the EinsteinArena arrangement, where sharing happens at
the slow timescale (published records and failed approaches between campaigns) while islands stay isolated at the
fast one. Between campaigns, the published archive is visible to everyone; a model trained later may have seen it,
so each island row records model id and harness version, and a problem written after a model's cutoff is the only
clean test.

## 11. Delivery order

Each step is usable and proven by a real run on `tests/golf` and one hard problem, per the project's rule of few key
tests then real runs.

| Step | Build | Proves |
|---|---|---|
| 1 | Attempts: score any commit, archive as a fold, private overlay, re-grade, holdout. Still one team. | the verifier tiers hold up; gate-minus-holdout gap is measurable |
| 2 | Islands: per-island repo, chat and budget; `start`/`stop`; `trial` policy; `swarmory table`. Delete groups, channels, patterns, the main rule. | solo vs pair vs quad at matched cost on two problems |
| 3 | `race`: seed sampling, digest, recipe sampling with propensities. | whether adaptive allocation beats `trial` at equal budget; this is the design's central bet and should be tested here before more is built |
| 4 | `challenge`, verifier versions, `harden`. | a planted hole is found and struck; a planted hack does not spread through seeds |
| 5 | Persistent archives across campaigns, the board, `serve`. | a second campaign starting from the first's archive beats one starting cold, at equal total spend |
| 6 | Targets, claims, trunk composition. | a Lean formalization with 50 or more targets, and one multi-file build with a hidden acceptance suite |

## 12. Risks

| Risk | Why it is real | What limits it |
|---|---|---|
| The engine may equal plain best-of-N solos | AlphaProof Nexus's basic loops solved the same problems; team gains shrink with strong models; AIDE^2 rejected islands | `solo` with `sees = "none"` is always a recipe; step 3 tests the bet early; if solos win, `race` converges to them and the report says so |
| Early pruning kills late bloomers | Arena progress came as plateaus then new-basin jumps; "early progress predicts final" was measured on short-step harnesses | the policy prunes recipes' share, never the archive; any attempt stays a possible seed; uniform floor |
| A hack with a high gate score becomes the favourite seed | orchestrators preferred the hacking agent (2610.12822) | seed eligibility needs re-grade and a bounded holdout gap; strike re-checks descendants; challenge credit |
| The gate still leaks | one score per check, hundreds of checks | quota, holdout never returned, gap logged per record |
| Authoring cost moves to the verifier | private files, holdout, reference, hardening | this is where the evidence says the effort belongs; problems without a checkable score are out of scope |
| Out of scope work | "a team of agents on my repo" with no verifier is today's README pitch | it fits only as a targets problem with tests as the gate; without a check this design does not serve it |
| Targets by disjoint paths is restrictive | real builds have cross-cutting changes; the C compiler stalled on one monolithic task until an oracle split it | the author owns the decomposition; step 6 is last and may change shape |
| Cost and rate limits | a campaign needs tens of islands; a subscription's limits are shared, so islands throttle each other | `max_live` in the policy; idle and throttled minutes logged per island; cheap-model recipes for screening |
| Direction labels | free text from submitters; clustering them needs a judge | `METRIC` lines from the check give cells with no judge; labels are advisory |
| Policy code runs in the server | a bad policy wastes a budget | pure function, replay test, four actions, budget cap enforced outside it |
| Thin evidence for the defaults | forgetting: one report, one model; direction board: best of 3 runs; isolation timing: untested with LLM agents | every default is a recipe or policy option, so each is an arm in a `trial` |

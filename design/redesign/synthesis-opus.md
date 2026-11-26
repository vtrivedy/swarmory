# Swarmory redesign: synthesis of seven first-principles designs

Inputs read in full: `brief.md`, `instrument.md`, `experience.md`, `institution.md`, `discovery.md`, `claims.md`,
`kernel.md`, `harness.md`. Skimmed: the repo `README.md`, file sizes under `swarmory/`, and the text of
`design/swarmory-extensions.html`. Nothing here is built. Line counts are estimates. Research results are cited only as
the seven designs and the brief record them from the scratchpad notes; I opened no papers.

Short names below: INS (instrument), EXP (experience), ORG (institution), DIS (discovery), CLM (claims), KER (kernel),
HAR (harness).

## 1. Convergence map

Seven designs started from seven different premises. Where they agree without being told to, the agreement is the
strongest signal available. Ordered by how many designs share it.

| # | Abstraction | Shared by | Notes on the shape they agree on |
|---|---|---|---|
| 1 | One append-only log is the only truth; all state is a fold; "fold, then act" makes restarts safe | all 7 | KER and the extension design state the restart rule most cleanly: `apply(ev)` only updates own state, `act()` does undone work once. ORG's ledger and DIS's per-problem log are the same idea one level up. |
| 2 | The checkable unit for decomposable work: a target with its own check, owned `paths`, `needs` edges, `frozen` statement files, and an expiring lease rather than a lock | all 7 | CLM (claims), DIS (targets), EXP (units), INS (`units.toml`), KER (`dag.py` + `expect` CAS), HAR (subtree-keyed checks), ORG (target graph in the repo). All cite the FLT/Prove2Me DAG. |
| 3 | `check.py` isolation kept as is: other uid, clean sandbox, every process killed, command from config not from the commit | all 7 | The one piece of today's code nobody touches. |
| 4 | `attempt` replaces `record`: every submission gets a verdict, landed or not, with `why`; a record is an attempt that landed | INS, EXP, CLM, DIS, KER, HAR, (ORG via the extension design) | Shapes differ only in field names. |
| 5 | Three verifier tiers: visible (agents run it), gate (private, server side, decides standing), holdout/sealed (never feeds back, decides the reported number) | INS, EXP, CLM, DIS, ORG, HAR | KER leaves the policy to `gate.py` but provides the hidden-tree overlay to do it. |
| 6 | Re-grade the selected commit k times after the run; report `gap = gate − holdout` | INS, EXP, CLM, DIS, ORG, HAR | The winner's-curse correction; the max over noisy checks is biased up. |
| 7 | Cost is a vector (usd, tokens, minutes, checks, plus idle and throttled minutes); arms are compared at equal cost on any axis afterwards | INS, EXP, CLM, DIS, HAR, KER | Nobody picks agent-minutes. |
| 8 | Solo is an ordinary configuration, not a code path; the report states every result against exact best-of-k solo at equal cost (2611.09798 Eq. 1) | INS, EXP, DIS, CLM, ORG, KER | ORG adds "the same dollars spent on more samples of the parent". |
| 9 | The mechanisms that ran are frozen and hashed at start; the export carries their code | INS, EXP, ORG, KER, DIS, CLM | KER's version is the tightest: the boot tree's git hash is the condition. |
| 10 | Delete from the core: patterns, `swarm.py`, triggers, pages, groups-as-server-code, the issue board, `with_patterns`, `tools/compare.py`, `tools/report.py` | all 7 (issue board: 6) | They disagree only on what replaces them. |
| 11 | Measures are pure functions over an export; a small `stats.py` (best-of-k, bootstrap, P(improve), power) | INS, EXP, CLM, DIS, ORG, KER | About five functions in every version. |
| 12 | `expect`: the submitter's forecast on every attempt, logged for calibration | INS, EXP, CLM, DIS, ORG | Free to log; the notes report 41% forecast accuracy for prompted models. |
| 13 | Avoid the word "accepted"; label after the hidden tier; keep rejected or struck code out of default views | INS, CLM, DIS, ORG, HAR | From 2611.30185 (single author, one task type). |
| 14 | Something persists beyond a run: a problem's archive/standing, or a store of runs | CLM (board), DIS (problem archive), ORG (org), EXP (public pools/results), INS (run store, calibration) | They disagree on how much. |
| 15 | Zero-cost testing: scripted agents through the real server, plus replay of a log through a mechanism | HAR (tiers 0-2), EXP (`try` dry step), INS (`replay`), KER (`replay` with fake kernel), DIS (policy replay) | This is the project's "few key tests, then real runs" made concrete. |
| 16 | Executable disputes: a counterexample case that passes on a reference and fails on the attempt; verifier versions; strike and recheck descendants | CLM, DIS, ORG (`revoke`) | Grounded in "review that ran something overturned conclusions; unpaid verification passed everything". |
| 17 | Hacker-fixer hardening of a check before money is spent on it | CLM, DIS, ORG, INS (hack probe) | Every version reuses the run machinery: a mission whose target is another mission's check. |
| 18 | Computed lineage (git ancestry, blame, reads) replaces self-reported `--credit` | CLM, DIS, ORG, EXP | Commit a518423 is the local evidence: crediting followed brief wording. |
| 19 | Within-run randomization, logged with its probability | INS (`assign`), EXP (`run.random`, lottery), DIS (`p` on island start) | The cheapest source of n the project has. |
| 20 | Server-side merge instead of "main moved, pull and submit again" | HAR, CLM, DIS (no main at all) | Rebase bounce costs a model turn; a server merge costs milliseconds. |
| 21 | Fresh sessions from a chosen commit plus notes, not long-lived context | DIS, ORG, HAR (`NOTES.md`), KER (`resume=False`) | From the forgetting report (2610.20563, report only, one model). |

Three things nobody proposed: markets or reputation as coordination (EXP and CLM explicitly reject them from the
lateral notes), an LLM in the primary outcome, and a pooled single number across model tiers.

## 2. Real conflicts and resolutions

### C1. One shared main, lines per cell, or an archive with no main

INS keeps main with three landing rules (`record`, `pass`, `none`). HAR generalizes to lines per cell. DIS deletes main:
every scored commit enters an archive and islands start from sampled seeds.

**Resolution.** All three are one structure. Every submitted commit is pinned as `refs/attempts/ID` and scored: that is
DIS's archive, and it always exists. A **line** is a ref only the judge moves, under a landing rule. A run declares zero
or more lines. `main` is the line a single-team run has by default. `landing = "none"` with N isolated runs and
"keep the best" is DIS's islands and the method of 2611.09798. So the conflict is not about structure; it is about the
default.

**Experiment that decides the default.** Same mission, same total dollars: one flat team on one line with a forum; N
isolated solo-or-pair runs, landing none, best kept; the solo pool. This is also the first replication the brief asks
for, so it costs nothing extra. Until it runs, the default is a single line, because that is what today's users run.

### C2. Mechanisms: in-process `extend(run)`, processes with capabilities, or one pure policy function

INS, EXP and ORG keep the extension design's in-process `extend(run)` with five hooks. KER makes every mechanism a
process holding a capability token. DIS keeps only two seams: data (recipes) and one pure policy function.

**Resolution: processes with capabilities (KER), with two corrections.**

- Reasons. (a) Every design that keeps in-process hooks lists "third-party code runs next to the provider keys" as an
  open risk (INS, EXP, ORG). KER removes it by construction: only the gateway proc holds `env` caps. (b) KER needs no
  purity checker, no load order, no hook taxonomy: a mechanism's effects are the events it appended. (c) "Who sees what"
  becomes a capability table, which makes most communication experiments a diff to data, which is DIS's point about
  data seams. (d) The extension design's own example (`stall.py`) is already a fold plus a tick; KER's `k.loop(topics,
  apply, act)` is the same code with a token.
- Correction 1: the judge and the meter are not userspace. KER's own top risk is that a bad `gate.py` yields a bad run
  the kernel accepts; the extension design and EXP keep the gate in the core because it is the most audited code
  (seed pinning, `.gitattributes` freeze, process sweep: commits 70b73c3, 07b9295). INS's membership test decides it:
  if two arms could differ in this part, their results are not comparable. That test puts the judge and the meter in
  the kernel.
- Correction 2: synchronous refusal exists in exactly two places, both kernel: `submit` (judge options: quota,
  required `expect`, frozen paths) and `append` with `expect=seq` (compare-and-set, which gives claim leases). Nothing
  else needs to refuse synchronously.
- Cheap experiment that could reverse it: port trigger, embargo and the target board as procs (build step 6) and
  compare lines of code and wake latency with today's in-process versions. If procs cost more than about 2x the lines
  or add visible latency, std mechanisms run inline and only third-party ones get a process.

pi comparison, from KER: pi's extensions are in-process because pi has one trusted user. A swarm run has adversaries
inside it (agents, checked code), so a mechanism gets listed rights instead of all of them.

### C3. A persistent organization versus single runs

ORG makes the swarm an org that proposes, trials and merges changes to its own practice. CLM's board and DIS's problem
archive persist per problem. INS and EXP persist only a run store and results.

**Resolution.** Persist per **mission**, not per org: the mission's archive of attempts, its verifier versions, its
calibration (check noise, solo pool) and its exploit corpus. This is the part CLM, DIS, INS and ORG share, and it is
what a multi-day hard-problem run needs (FLT took 11 days of fresh sessions). The kernel never reads it (ORG's own
layering rule): a run boots from a tree that a client assembled, possibly from an archive snapshot.

Cut from ORG: auto-merging practice, the archive of practice variants, the parent sampler, debrief agents, budget
shares across three loops. Reason: ORG's own evidence table says harness evolution lost to parallel sampling at equal
budget (67.4 vs 72.3, +0.0 held out) and that self-edits look like blind variation plus selection. Keep from ORG: the
equal-dollar "more samples" arm (adopted in C8), canary missions with a planted hole, and the inheritance experiment.

**Experiment that decides whether more persistence earns its place.** ORG step 5: briefing from nothing, from verified
dead ends only, or from everything verified, at matched cost. The notes say nobody has run it. If inherited knowledge
shows no value, persistence stays at "archive and calibration".

### C4. Claims as the only unit of work versus mission kinds

CLM makes every mission a graph of claims (a search mission is one score claim). EXP, INS split `score`/`search` and
`units`/`build`. DIS has one target by default and targets when a problem splits.

**Resolution: CLM's generalization, under DIS's name.** A mission has one or more **targets**. One target owning every
path is plain optimization; many targets with `needs` is a build or proof. The check protocol carries it: `SCORE n`,
`CASE name pass|fail` (a failing case of a trusted check becomes a child target, which is Carlini's oracle split as a
rule), `USES id` (adds a `needs` edge). The word "claim" is reserved for findings in the research table (C9), so the
two meanings stop colliding.

Taken from CLM: `passed` versus `settled` as the label pair instead of "accepted"; `says` required on every target so a
person can read the map; trust flows from targets written by the mission or grown by the check, and agent-proposed
targets count only through a `USES` edge. Deferred from CLM: the circuit breaker, content lineage by blame, readability
claims, the audit queue. They are good, and none is needed before the first hard-problem run.

### C5. Isolation: one repo per island versus per-principal views of one store

DIS gives each island its own repo: isolation by construction. KER and HAR filter refs per principal with
`hideRefs`. KER notes a leak: one object store means a principal that learns a hidden sha can push a ref to it and
fetch it back.

**Resolution.** Isolation that a result depends on is a separate run with a separate store. N isolated teams are N
runs that share a parent id. Views inside one store are used for write rules (who may move which ref) and for soft
visibility (embargo, groups), where the export records `isolation` per mechanism and shas of held commits stay out of
readable topics until release (KER's mitigation). One key test: a principal cannot fetch a hidden ref by name, and the
sha-push route is either closed or documented as open.

### C6. Experiment as a file, a campaign with a policy, or a trial in an org

INS and EXP: `experiment.toml` with arms, a primary contrast and a stopping rule; the folder of exports is the state.
DIS: an experiment is a campaign under the `trial` policy; the adaptive `race` policy does discovery. ORG: staged
trials run by `step(org)`.

**Resolution.** One launcher, INS's form: an experiment file is data, the launcher is idempotent over a run store keyed
by condition hash, and it launches only missing replicates. DIS's adaptive `race` is a second launcher policy added only
if C1's experiment shows isolated islands are worth allocating among. ORG's stages are the experiment file's `tier`
table (EXP), not a separate machine.

### C7. Scale: cells for 1,000 agents versus evidence for small teams

HAR designs cells, log shards and several gateways for 1,000 agents. Every other design, and HAR's own risk table,
notes that flat scale pays little (Agensh 128 to 1,024 agents for +4 points; implementers plateau past 4).

**Resolution.** Build HAR's tier-0 simulator first, because it measures where today's code breaks for $0 and doubles
as the invariant test. Build the parts that pay at 4-16 agents (drivers as data, `classify` so a 429 does not destroy a
conversation, mission snapshot, tree-hash check cache, server-side merge). Do not build cells, log shards or federated
gateways until a mission needs them.

### C8. Baselines: a calibrated reference pool, public pools, or an in-trial arm

INS calibrates each mission once with a 20-run solo pool. EXP shares pools publicly. ORG puts a "more samples of the
parent" arm in every confirm stage.

**Resolution.** INS's per-mission pool, keyed by (mission tree, model id, harness version, block week), used as the
solo reference by every experiment. ORG's equal-dollar more-samples arm is required when the treatment is itself a team
design (it is the honest baseline for "a better team" as opposed to "a team"). Public pools are an export format
question; defer.

### C9. What happens to knowledge: claims table, design claims, public results

INS: `claims.toml` plus a recomputed `TABLE.md` with statuses. ORG: `design` claims written by trials. EXP: a public
`result.json` with registration. **Resolution:** INS's table, local, numbers never typed, statuses from frozen
experiments only. Registration is EXP's single idea worth keeping now: hash the experiment file before the first
full-tier run. Publishing, `reproduce`, keepers and the assistant's `ask` are deferred; the export format already
makes them possible.

### C10. Drivers and the model gateway

HAR replaces the 13-member `Harness` protocol with a dict plus `parse` and `classify`, adds a raw `loop` driver as the
control condition, and deletes LiteLLM (drivers speak their own family's API). Others keep today's adapters.
**Resolution:** adopt drivers as data and `loop`. Deleting LiteLLM drops "Claude Code on a Gemini model", which the
README advertises; it is an owner decision, and I recommend deleting it because `loop` and pi cover cross-family
studies. The gateway stays one process with the server until a measured load says otherwise; it enforces
subscription-first, key-second as route order, per the owner's standing instruction.

## 3. The unified design

### 3.1 Ten sentences

1. A **run** boots from one git tree, `mission/` plus `design/`, and a budget. The tree hash, the budget and the kernel
   epoch are the run's **condition**; runs with the same condition are replicates.
2. The **kernel** holds what makes a run valid and comparable: the log, the store, boxes with capabilities, the judge
   and the meter. It does not change between arms.
3. Every other actor is a **box**: a process holding a token whose capabilities are a subset of its parent's. Agents,
   mechanisms and the viewer differ only in command and capabilities.
4. Communication is topics on the log plus conventions. Channels, DMs, groups, triggers, pages and boards are small
   programs or capability lists in a design, not server code.
5. A **mission** is a seed repo, a brief and one or more **targets**. Each target has a check with three tiers, owned
   paths, statement files and `needs`.
6. The judge scores every submitted commit, pins it as an attempt, moves lines only by the mission's landing rule,
   merges on the server, and re-grades the nominated commit on the sealed tier after the run.
7. The meter is the model gateway: it logs every call, refuses calls past any budget axis, and routes subscription
   first.
8. A mission persists its archive of attempts, verifier versions, exploit corpus and calibration across runs.
9. An **experiment** is a frozen question over the run store; it launches only missing replicates and reports against
   the mission's solo pool at equal cost.
10. **Findings** are named contrasts whose numbers are recomputed from stored exports; the table's empty and uncertain
    cells are the queue of what to run next.

```
  written by people or agents                kernel (fixed)                        computed on the client
 ┌────────────────────────┐     ┌──────────────────────────────────────┐     ┌──────────────────────────┐
 │ mission/  targets,     │     │ log     append/read, stamps seq,by    │     │ result row per run       │
 │   private/, BRIEF      │boot │ store   git, per-principal ref views  │     │ stats.py (5 functions)   │
 │ design/   design.toml, │────►│ boxes   spawn with caps ⊆ parent's    │────►│ experiment report        │
 │   procs/*.py, bin/,    │tree │ judge   tiers, attempts, lines, merge │export│ findings -> TABLE.md     │
 │   how-we-work.md       │     │ meter   gateway, budgets, routes      │     │ next: cells to fill      │
 │ experiment.toml        │     └──────────────────────────────────────┘     └──────────────────────────┘
 └────────────────────────┘          userspace procs in design/:  agent loop, chat, trigger, embargo, board, viewer
```

### 3.2 Core nouns and their shapes

Five kernel nouns, three written folders, two computed records. Nothing else is a noun.

| Noun | Kind | One line |
|---|---|---|
| Event | kernel | One JSON line on a topic |
| Box | kernel | A process with a token, capabilities and limits |
| Attempt | kernel | A pinned commit offered for a target, with verdicts |
| Run | kernel | Boot tree + budget + epoch → log, store, export |
| Target | in a mission | A check, paths, statement files, needs |
| Mission | written folder | Seed, brief, targets, private checks; persists an archive |
| Design | written folder | Seats, capability roles, procs, prose, agent commands |
| Experiment | written file | Arms, primary contrast, smallest effect, stopping rule |
| Result row | computed | One per run, the same columns for every run |
| Finding | written statement, computed numbers | A contrast with a scope; the table is the list of findings |

**Event.** The kernel sets the first four keys; the body is free. `sys/*` topics are written only by the kernel.

```json
{"seq": 412, "at": 1795512345.2, "by": "ada", "topic": "chat/general", "text": "tests/parse pass on ada/lexer", "re": 398}
```

**Box and capabilities.** A capability is `VERB PATH`, with prefix-only wildcards so the subset test is exact (KER).

```json
{"name": "ada", "cmd": ["agent.py", "--driver", "claude-code", "--model", "worker"],
 "caps": ["read log/chat/*", "append log/chat/general", "read log/to/ada", "append log/to/*",
          "read log/judge/attempt", "fetch ref/heads/*", "push ref/heads/ada/*", "call svc/llm"],
 "limits": {"usd": 2.5, "until": "+3h", "checks": 40}, "where": "sandbox"}
```

A job (a check, a Harbor eval) is a box with a `tree` and no token, no capabilities, no network.

**Target**, in `mission.toml`:

```toml
[[target]]
id      = "golf"
says    = "The program passes every case and is as few bytes as possible."
paths   = ["solution/"]
frozen  = []                          # statement files; never changed by an attempt
needs   = []
better  = "lower"                     # omit for pass/fail
delta   = 0.02                        # a new holder beats the line by this share
[target.check]
try     = "sh try.sh"                 # in the seed; agents run it
gate    = "sh private/gate.sh"        # server side; agents get what `says` allows
holdout = "sh private/holdout.sh"     # server side; graded k times after the run; never fed back
says    = "score"                     # "pass" | "score" | "cases"
minutes = 10
quota   = "20/h"
```

**Attempt and verdict** (kernel-written topics `judge/attempt`, `judge/verdict`):

```json
{"id": "a41", "target": "golf", "by": "ada", "commit": "3f2a1c9", "base": "77c0d1e", "parents": ["a17"],
 "expect": 1080, "note": "8-wide rounds", "spent": {"usd": 4.1, "tokens": 812000, "minutes": 38, "checks": 17}}
{"attempt": "a41", "tier": "gate", "check": "golf@3", "tree": "9b1e…", "ok": true, "score": 1093,
 "line": "main", "landed": true, "state": "passed", "why": null, "cached": false, "seconds": 41}
```

`parents` is computed from git ancestry. `spent` is the run's cumulative cost when the verdict was decided, so the
score-against-cost curve on any axis is one pass. `state` is `scored`, `passed` or `settled`; there is no "accepted".
A struck attempt gets a later verdict with `state: "struck"`.

**Run and condition.**

```json
{"run": "r-8c1e", "cid": "a41f09c2d7e3", "tree": "9c1e…", "budget": {"usd": 15, "minutes": 60, "checks": 200},
 "epoch": 3, "replicate": 4, "seed": "H(cid,4)", "block": "2026-W48", "parent": null,
 "isolation": "sandbox", "sealed": true, "touched": false}
```

`cid` is a hash of `{tree, budget, epoch}` with comments and whitespace stripped from sources. `touched` flips when the
operator acts mid-run. `sealed` is false on local runs, where agents run as the user.

**Result row** (INS's shape, unchanged): outcome (sealed mean and sd over k, visible, gap, normalized), cost vector,
curve, `vs_solo` (exact best-of-k at equal dollars, interval, P(beat)), flags, and per-design `measure()` columns.

**Finding** (INS's claim, renamed):

```toml
[[finding]]
id      = "team-beats-solo-pool"
says    = "A flat team with a forum beats the best of k solo runs at equal cost"
factor  = "seats"
levels  = [">1 with forum", "1"]
outcome = "vs_solo.delta"
scope   = {kind = "single-target"}
source  = "2611.09798: median gain about 13% with a 27B model; weaker with stronger models"
```

Status (`untested`, `external`, `exploratory`, `confirmed`, `refuted`, `stale`) is computed, never typed. `confirmed`
requires a frozen experiment on held-out missions.

### 3.3 Kernel and userspace

Membership test (INS): a part is kernel if two arms that differed in it could not be compared, or if an agent could
game the run through it. Everything a researcher might want to vary is userspace.

| Kernel part | Does | Never does | Comes from |
|---|---|---|---|
| Log | append (with optional `expect` CAS), long-poll read filtered by caps, stamps `seq/at/by`, replay, export | hold state outside the log | KER |
| Store | git smart HTTP; `fetch` hides refs outside the caller's caps; pre-receive enforces `push` caps; writes `sys/ref`; blobs by hash | decide what a branch means | KER, HAR |
| Boxes | spawn with capability attenuation; jobs with no token as another uid; restart init; local and Modal drivers; mission snapshot | tell an agent how to work | KER, HAR, today's `check.py` |
| Judge | tiers, attempts, verdicts, landing rules `record`/`pass`/`none`, server-side merge (`git merge-tree`) inside owned paths, tree-hash cache, quotas, frozen paths, `.gitattributes` freeze, nomination and sealed re-grade, `challenge`, verifier versions, `CASE` → child targets | show agents gate or sealed output beyond `says` | today's gate, CLM, HAR, INS |
| Meter | the gateway: every call logged with tokens, usd, latency, throttled ms, `via`; budgets on four axes per run and per box; queue and fail over on 429; route order subscription then key | pick one cost unit | INS, HAR |

Estimated kernel: about 2,300 lines (KER's 1,300 plus the judge at about 500 and the meter at about 500). Today's
control plane, worker and backends are about 5,300 of 6,900 Python lines.

Userspace, all in a design's `procs/` and `bin/`, frozen by the tree hash:

| Proc or file | Replaces today's | Size (est.) |
|---|---|---|
| `init.py` | supervisor restart policy | 90 |
| `agent.py` + `drivers/*.py` (dicts plus `parse`, `classify`) and `loop` | `worker/agent.py`, `harness/*` | 700 |
| `chat` conventions: `chat/NAME`, `to/NAME`, mentions resolved by the agent loop | channels, DMs, mentions in `team.py` | 0 server lines |
| group = a capability role; `trigger.py`; `embargo.py` (relay) | `swarm.py`, groups, triggers | 40 each |
| `board.py` + `bin/take` (lease by `expect` CAS) | issue board | 60 |
| `bin/` agent commands | `verbs.py`, MCP tool list | shell scripts; MCP lists `bin/` |
| viewer | viewer endpoints | a static page reading the log with a read-only token |

### 3.4 What each party writes

**A mission author** writes `missions/NAME/`: `BRIEF.md`, the seed files, `mission.toml` with targets and the landing
rule, and `private/` (gate and holdout inputs, an optional reference commit). Then:

```sh
swarmory calibrate missions/golf --model worker        # check noise, 20-run solo pool, headroom, hack probe, detectable effect
```

An uncalibrated mission still runs; its card says "no reference". Hard proof missions omit the holdout (the checker is
exact) and instead freeze statement files and run an axiom check.

**A researcher** writes a design folder and an experiment file.

```
designs/embargo/
  design.toml        seats, roles (capability lists), procs and their options; one merge rule: lists concatenate,
                     later scalar wins, same-level disagreement is an error
  how-we-work.md     prose the agents read
  procs/embargo.py   a fold-then-act loop over the log
  bin/               commands the agents get
```

```toml
# experiments/embargo.toml
question = "Does holding record news for 30 minutes raise the sealed score on single-target missions?"
predict  = "held > now by at least 0.3 reference SDs"
missions = ["golf", "kernel"]            # dev
confirm  = ["held-1", "held-2"]          # held out; run once after a dev result
base     = "designs/discovery"
[arms.now]
[arms.held]
embargo = {hold = "30m"}
[primary]
outcome = "norm"
contrast = ["held", "now"]
smallest = 0.3
[stop]
start = 5
step = 5
most = 20
spend = 900
```

```sh
swarmory run missions/golf --design designs/discovery      # one run, one card
swarmory ask experiments/embargo.toml [--go]                # plan, cost, power; launch missing replicates
swarmory table                                              # findings recomputed from the run store
swarmory next                                               # cells whose interval is widest per dollar
```

**An agent inside a run** sees `BRIEF.md`, `how-we-work.md`, one line per mechanism it is subject to, and a small CLI:

| Command | Does |
|---|---|
| `swarmory` | What changed since my last turn: messages for me, lines that moved, targets I hold, budget left |
| `swarmory next` | Targets I could work on: open, needs met, not leased; shuffled per agent |
| `swarmory take T` | A lease on T that expires; any submit renews it |
| `swarmory try [T]` | The visible tier, locally |
| `swarmory submit [T] --expect S --note N` | Push HEAD; the judge scores, merges and replies |
| `swarmory challenge A CASE` | A counterexample against attempt A |
| `swarmory say TO TEXT`, `swarmory wait` | Post on a topic; sleep until addressed |
| `bin/*` | Whatever the design adds |

**An agent acting as researcher** uses the researcher's files and CLI with `--json`. The last step of the build is a
mission whose seed is a lab repo, whose submission is a design, whose gate is an experiment on dev missions with a
small model, and whose sealed tier is the same design on held-out missions. The sealed tier is the reason this can
work at all: harness evolution lost to parallel sampling under matched budget and gained nothing held out.

### 3.5 What is deleted from today

| Today | Fate |
|---|---|
| `control_plane/team.py` (687): channels, issues, pages, mentions, read marks | topics, conventions, the agent loop, `board.py` |
| `control_plane/verbs.py`, `mcp.py` (641) | `bin/` scripts; MCP lists `bin/` |
| `control_plane/swarm.py`, `policy.py` (307), patterns, `swarm.toml` vs `team.toml`, `with_patterns` | `design.toml` and one merge rule; patterns become std designs |
| `control_plane/supervisor.py` (163) | `init.py` proc |
| `gate.py`, `jobs.py`, `worker/check.py`, `worker/job.py` | the judge plus one task runner; `--jobs` becomes a job box with an image |
| `record` events, `Jobs.records`, "builds on main, pull and submit again" | attempts and verdicts; server-side merge |
| `control_plane/litellm.py`, pinned venv, `FIELDS` | price table JSON; drivers speak their own API (owner decision, C10) |
| `Harness` protocol, five classes; `antigravity`, `deep_agents`, `deepagents_session` | driver dicts; others come back as 30-line data files when a run needs them |
| `tools/compare.py`, `tools/report.py` | result rows, `stats.py`, the experiment report |
| `config.json` written mid-run; `swarmory gate --threshold` mid-run | the boot tree; an operator change is a logged `touch` |
| Gate check files visible in the agents' repo under `frozen` | `private/` on the server; `frozen` keeps its meaning for statements |
| `--credit` as the lineage measure | computed lineage; `--credit` kept as a soft edge |
| 240-second idle wakes | wake only on address |

Kept unchanged in substance: the check worker's isolation, the pre-receive hook's job (now a capability check), the
gateway, Modal and local backends, the viewer, the TLA+ delivery model as the spec for read filtering and wake.

Not built (cut, not deferred, unless a result asks for them): ORG's self-merging practice and archive sampler, DIS's
`race` allocator, HAR's cells and log shards, EXP's public results repo and keepers, CLM's circuit breaker and
readability claims, INS's fork (until an A/A of forks shows a resumed session behaves like the original).

## 4. Attacking the unified design

### O1. "This is a rewrite of 7,000 audited lines, and the audits are where the value is."

The judge carries every hard-won rule: seed pinning, `.gitattributes` freeze, the sweep of nobody's processes, frozen
paths, the gate checking the mission first. A rewrite can quietly lose one.

**Survives, with a change.** The judge is the one part moved rather than rewritten: today's `gate.py` and `check.py`
become the judge with their logic intact, and each fix in `git log` since the audits becomes a line in a checklist
that HAR's tier-0 `hacker` policy exercises. The build order (section 5) adds measurement on top of today's code for
the first four steps and only then replaces `team.py`; every step ends in a run.

### O2. "Processes with tokens are worse to write than pi's `extend(run)`, which the owner admires."

A mechanism becomes a process that replays the log at start, refusals become asynchronous, and the built manifest for
12 agents is hundreds of capability strings. A wrong prefix silently hides a channel.

**Survives, partly.** The client library makes a proc read like the extension design's example (`k.loop(topics,
apply, act)`), and the two refusals that must be synchronous are kernel calls (C2). Roles keep the written manifest
short; `swarmory run --dry` prints a who-reads-what table; `sys/refused` events show a missing capability in the first
minute. If the port in step 6 costs more than about 2x the lines of today's in-process versions, std mechanisms run
inline and only untrusted ones get a box. That fallback is stated now so the choice is a measurement, not a belief.

### O3. "The measurement apparatus is a stats lab. It will cost more than the runs it studies and slow real work."

Calibration is 20 solo runs per mission and model; design contrasts likely need 10-20 repeats per arm per mission
(INS, citing the measurement notes); small-model findings may not transfer (team gains shrank with stronger models;
searched designs did not carry across models).

**Survives.** `swarmory run` needs no experiment and no calibration. Calibration is paid once per mission, model and
block, and the pool is reused by every later experiment. Findings are stored per model tier and go `stale` for a tier
until run there, so a cheap-model result cannot pass for a frontier one. The honest residue: a full grid at frontier
prices is thousands of dollars, and the design does not make that cheaper, only visible before spending.

### O4. "Teams may not beat solo at matched compute. Then most of this is machinery for measuring nothing."

Compute-matched baselines erase most multi-agent gains on reasoning (2611.17610); the forum gain is a median near 13%
on a weak model and shrinks with stronger ones (2611.09798); some notes report single agents holding full history
beating teams.

**Survives, and this is its strongest property.** The first experiment (step 5) is exactly this question, and the
design makes "no gain" a cheap, clear finding. If solo wins, the product that remains is still useful: N isolated runs
with landing `none`, best kept on the gate and graded on the sealed tier, targets with leases for a single long agent
on a decomposable problem, and an archive that persists across fresh sessions. Every piece of that is already in the
kernel. What would be wasted is the communication procs, which are userspace and small.

### O5. "Persistence and isolation both leak: archives break replicate independence, and one object store leaks hidden commits."

A mission archive that persists means a later run starts from an earlier run's attempts, so replicates are not
independent. Per-principal views over one store leak a hidden commit to anyone who learns its sha. Local runs have no
isolation at all.

**Survives, with rules.** An experiment pins the archive snapshot in its condition, so every replicate of an arm
starts from the same state; only `work` runs advance the live archive. Isolation a result depends on is a separate run
with a separate store (C5); in-store views are used for write rules and soft embargo, and the export records the
isolation level. Local runs carry `sealed: false` and never count toward `confirmed`. The sha-push leak is closed by a
pre-receive connectivity rule or listed as open; it is the first key test of step 6.

## 5. Build order

Each step ends in a real check or a real run. Steps 1 and 2 are additive on today's code and take days.

| Step | Build | Ends in | Days or weeks |
|---|---|---|---|
| 1 | `attempt` event with `spent` and `expect`, replacing `record`; condition hash; result row; `stats.py` (best-of-k, bootstrap, IQM, P(improve), power) | Result rows recomputed from the existing golf exports, with cost curves on four axes; numbers checked against `tools/compare.py` output, which is then deleted | days |
| 2 | Judge tiers on today's gate: `private/` overlaid at check time and never in the agents' repo; nomination; sealed re-grade k=3 after the run; labels `scored`/`passed`; `says` controls what an agent sees | One golf run on Modal whose nominated commit is re-graded after it ends, with the gap printed on the run card | days |
| 3 | Tier-0 simulation: `fake` driver with `climber`, `herder`, `hacker`, `flaky` policies; clock object; log-property assertions | Today's code measured at 10 and 100 scripted agents; the `hacker` policy fails to move main, read `private/`, or land on a frozen path | about a week |
| 4 | `calibrate`; two missions written after the model cutoff, one single-target search and one multi-target build; a hack probe on each | A 20-run solo pool on a small model per mission: noise floor, headroom and detectable effect printed. This is also the A/A test | about a week |
| 5 | Experiment launcher over a run store (folder is the state), registration hash, report | Experiment 1: one flat team with a forum vs N isolated runs (landing `none`, best kept) vs the solo pool, at equal dollars, on both missions. Decides C1's default and answers O4 | weeks |
| 6 | Kernel cut: log topics, capabilities, boxes, store views; port chat, groups, trigger, page, board to procs and `bin/`; delete `team.py`, `verbs.py`, `swarm.py`, supervisor | The existing discovery golf e2e behaves as before; tier-0 `hacker` cannot read a private topic or fetch a hidden ref; the C2 lines-of-code comparison | weeks |
| 7 | Targets: `CASE` lines grow children, leases by CAS, server-side merge inside owned paths, tree-hash cache, mission snapshot | The build mission with 4 agents: frontier width over time, bounces per landing before and after merge | weeks |
| 8 | `challenge`, verifier versions, strike and recheck, `harden` | A planted-hole mission: a hole is found and struck; arms with struck code hidden or labelled (replicates 2611.30185 with coding agents) | weeks |
| 9 | Persistent mission archive; findings and `TABLE.md`; `next` | The inheritance experiment (nothing vs dead ends vs everything verified) at matched cost | later |
| 10 | Design search as a mission with a sealed tier on held-out missions | One run that proposes an experiment the launcher then confirms or refutes | last |

Stop rules, written now: if step 5 shows no team gain on either mission at the small-model tier, step 6's
communication procs shrink to chat only and step 7 is aimed at the single-agent-on-targets case. If step 9 shows no
value from inherited knowledge, persistence stays at archive and calibration.

## 6. Open questions for the owner

1. Delete LiteLLM and cross-family use of a single CLI (C10)?
2. Default for a new run before experiment 1 reports: one shared line, or N isolated teams with best kept?
3. Should agents be told a mechanism exists (blinding as a factor)? INS defaults to telling them.
4. Are the gateway and the judge both kernel (my choice), or is the gateway userspace as KER proposes?

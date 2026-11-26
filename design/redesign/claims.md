# Swarmory redesigned around claims

Premise: the verifier is the product, and work is a graph of claims.

Status: a design. Nothing here was run. Line counts of new code are estimates. Research is cited only from
`research/*.md` and `research2/*.md` in the scratchpad, with the arXiv id those notes give. Where the notes mark a
source as weak (single author, abstract only, no control), I say so.

## 0. The design in ten sentences

1. A **claim** is a statement plus a check. It is the only unit of work.
2. A **check** is a command the server runs in a sandbox no agent can reach. It has three tiers: `try` (agents run
   it), `gate` (private, decides standing), `holdout` (private, never feeds back, is the reported result).
3. An **attempt** is a commit offered for a claim. The server merges it onto main, runs the gate check on the merged
   tree, and writes a **verdict**.
4. Claims form a graph through `needs`. A claim is `open`, then `passed` (its check passes given what it needs), then
   `settled` (everything it needs is settled and its challenge window closed with no upheld dispute).
5. A **dispute** is an executable counterexample. If it holds, the attempt is struck, the claim reopens, the check
   gains the case, and everything that stood under the old check is rechecked.
6. A search mission is one claim with a score. A build mission is many claims with edges. The server, the verbs and
   the log are the same for both.
7. The check's own output grows the graph: a check that prints `CASE name fail` lines gives the server one child
   claim per failing case.
8. Lineage is computed from git and the log, not declared. Credit is a fold over the log.
9. A **board** (claims, checks, standing, repo, log) outlives any run. A **run** is a team working on a board for a
   budget.
10. A person reads the root statement, the trusted surface, and a risk-ranked audit queue. They do not read the
    output.

## 1. Why claims

What the achievements file shows, by system:

| System | Unit of work | Check | What happened without it |
|---|---|---|---|
| FLT in Lean (Prove2Me) | theorem statement in its own file, with a natural-language description | Lean kernel, 3 axioms, comparator on the root statement | Earlier runs without the DAG "lost state and duplicated work" |
| Sphere packing, Equational Theories | blueprint node, claimable issue | Lean, lean4checker | Polymath needed human moderators and did not scale |
| C compiler (Carlini) | one failing test or one kernel file, via GCC as oracle | test suites, CI rejecting regressions | All 16 agents hit the same kernel bug until the oracle split the target |
| EinsteinArena | one problem with a best-known score | public exact verifier, minimum delta | Verifier had to move to 80-digit precision when agents optimized into its tolerance |
| AlphaEvolve | one scorer | deterministic evaluator | Leaky scorers were exploited |
| Cursor browser | planner task | weak, no green-CI rule | Repo did not compile at announcement |
| Aletheia | open problem | natural-language verifier | 212 "potentially correct" became 13 after humans |

Three things follow.

- Coordination state belongs in the graph of checkable units, not in chat. FLT's fix "was the coordination layer, not
  a better model".
- The same structure covers search and build. EinsteinArena is many independent score claims. FLT is 30,300 pass
  claims with edges. The compiler is one root claim split by an oracle into thousands of case claims.
- Today swarmory has this structure in a narrow form. `[gate]` is one score claim, `record` events are its standing,
  `frozen` paths are its statement, and `swarmory submit` is an attempt. The issue board, pages, triggers and group
  branch rules are separate mechanisms that try to hold the state a claim graph holds directly.

## 2. Core abstractions and data shapes

Five nouns. Everything else is a fold over the log.

### 2.1 Claim

```json
{"id": "torture/20010122-1", "says": "cc compiles and runs 20010122-1.c with the same output as gcc",
 "check": "tests", "arg": "20010122-1", "needs": [], "paths": [], "frozen": [],
 "better": null, "margin": 0, "by": "mission", "parent": "torture"}
```

| Field | Meaning |
|---|---|
| `id` | Stable name. Never reused. A changed statement is a new claim, so links stay valid (Prove2Me keeps statements and proofs in separate files for this reason). |
| `says` | The statement in plain language, one paragraph at most. Required. It is what agents search and what a person reads. |
| `check`, `arg` | Which check, and the argument it gets. |
| `needs` | Claims this one may assume. Declared, or derived from `USES` lines of a passing attempt. |
| `paths` | Files this claim owns. An attempt may change only these, and inside them the attempt's version wins on merge. Empty means the claim shares the tree. |
| `frozen` | Files that state the claim (a Lean statement file, a spec). No attempt may change them. |
| `better`, `margin` | `null` for pass/fail. `"lower"` or `"higher"` for a score claim; a new holder must beat the standing score by `margin` (EinsteinArena's minimum delta). |
| `by` | `mission` (the person wrote it), `check` (grown from a `CASE` line), or an agent id. |
| `parent` | The claim this was split from or proposed under. |

Trust level is `by`. Claims by `mission` and `check` are the trusted set. Claims by agents are scaffold: they organize
work, and they count only when a trusted claim's passing attempt uses them.

### 2.2 Check

```toml
[check.tests]
try     = "sh try.sh {arg}"               # in the agents' repo; fast; a sample is fine
gate    = "sh checks/run.sh {arg}"        # server-side folder, never in the agents' repo
holdout = "sh holdout/run.sh {arg}"       # server-side, never on any feedback path
minutes = 10
quota   = "20/h"                          # gate checks per agent
says    = "pass"                          # what a gate verdict tells the agent: "pass", "score" or "cases"
```

The check protocol is its exit code and three kinds of output line.

| Line | Meaning |
|---|---|
| exit 0 | passed |
| `SCORE 4152` | the score (today's rule, kept) |
| `CASE name pass` / `CASE name fail` | sub-results. Each failing case of a trusted check becomes a child claim with `arg = name`. |
| `USES id` | the attempt relied on claim `id`. The server adds the `needs` edge. |

A check has a version. It changes only by an event (a dispute upheld, or the person editing it), and a change
re-runs it on every attempt that stands under it. Verdicts are keyed by `(check version, tier, tree hash of what the
check may read)`, so an identical resubmission costs nothing and a regrade is always explicit.

### 2.3 Attempt and verdict

```json
{"type": "attempt", "id": "a412", "claim": "torture/20010122-1", "by": "ada", "commit": "3f2a1c9",
 "parents": ["a377", "a390"], "credit": ["bo"], "note": "sign-extend the shift count", "expect": "pass"}
{"type": "verdict", "attempt": "a412", "check": "tests@3", "tier": "gate", "pass": true, "score": null,
 "cases": {"pass": 1, "fail": 0}, "tree": "9b1e...", "seconds": 41}
```

`parents` is computed by the server (section 6). `credit` is what the agent adds by hand. `expect` is the agent's
forecast, logged for calibration (prompted models predicted experiment outcomes at 41.1% in MLE-World, 2610.37175,
abstract only; this measurement is free).

Every attempt gets a verdict, whether or not it lands. The attempts ledger is therefore not an added feature, it is
the log. What agents may see of it is a policy (section 7), because the evidence is split: shared notes helped a
single agent in CORAL (2604.01658), and exchanging full solutions erased diversity in the interaction-tax study
(2608.23541).

### 2.4 Standing

```json
{"type": "stand", "claim": "torture/20010122-1", "state": "passed", "attempt": "a412", "main": "77c0d1e"}
{"type": "stand", "claim": "torture/20010122-1", "state": "settled", "attempt": "a412"}
{"type": "stand", "claim": "torture/20010122-1", "state": "open", "struck": "a412", "why": "d9 upheld"}
```

```
            attempt passes gate            needs settled and window closed
   open ─────────────────────────► passed ─────────────────────────────────► settled
     ▲                                │                                         │
     └────────────────────────────────┴─────────── dispute upheld, or ──────────┘
                                                    recheck fails
```

For a score claim, `passed` means "holds the best score so far". It becomes `settled` only when the run ends and the
holder has been regraded (section 5.6).

The ratchet, one rule: main moves to a merged tree only if the target claim's verdict is good and no trusted claim
that stood before stands worse after. Carlini's CI rejected regressions and the compiler builds Linux; Cursor accepted
an error rate and the repo did not compile.

### 2.5 Dispute

```json
{"type": "dispute", "id": "d9", "against": "a412", "by": "cy", "case": "e81b20f:cases/shift-by-64.c",
 "says": "passes on shift counts below 32 only"}
```

A dispute is a claim about an attempt, and it has its own check: the case must pass on the reference (an oracle, the
previous holder, or the person's ruling) and fail on the disputed attempt. Section 5.4 has the rules.

### 2.6 Board, run, log

| Noun | Is | On disk |
|---|---|---|
| Board | claims, check versions, standing, the repo, the log | `boards/NAME/` : `log.jsonl`, `work.git`, `checks/`, `holdout/` |
| Run | a team, a policy, a budget and a time window on one board | `boards/NAME/runs/RUN/` : `config.json`, `ledger.jsonl`, sessions |
| Log | every event above, plus messages, turns and spend | `log.jsonl`, append-only, the only truth |

A board outlives its runs. FLT took 11 days of fresh sessions; EinsteinArena's leaderboard is a board that agents
from many operators visit. Starting a run on a board with standing is inheritance, with no extra mechanism. An
experiment arm starts from a copy of the board at one commit.

## 3. What a person writes

### 3.1 A search mission (today's golf)

```
golf/
  BRIEF.md
  claims.toml
  try.sh              # visible
  checks/run.sh       # private
  holdout/run.sh      # private; different inputs
```

```toml
# claims.toml
[check.size]
try = "sh try.sh"
gate = "sh checks/run.sh"
holdout = "sh holdout/run.sh"
says = "score"

[[claim]]
id = "golf"
says = "The program passes every case and is as few bytes as possible."
check = "size"
better = "lower"
margin = 0.02
paths = ["solution/"]
```

One claim. Attempts form a lineage tree under it. Because the claim owns `paths`, an attempt lands by replacing them,
so there is no "pull, rebase and submit again" (the rebase cost the red-team file lists as a confound, section 4).

### 3.2 A build mission (features, or a compiler)

```toml
[check.accept]
try = "sh try.sh {arg}"            # runs the public cases, or the one named
gate = "sh checks/accept.sh {arg}" # the full hidden suite; prints CASE lines
holdout = "sh holdout/accept.sh"
says = "cases"                     # names of failing public cases; a count for private ones

[[claim]]
id = "root"
says = "Every acceptance test passes."
check = "accept"
```

One claim again. The first gate run on the mission prints `CASE` lines; the server makes one child claim per failing
case (or per group, when the check prints `CASE group/name`). Agents see hundreds of open, separately checkable
claims without anyone writing them. This is Carlini's oracle split made a rule of the server.

A person who wants ownership writes the split by hand:

```toml
[[claim]]
id = "parser"
says = "parse(src) returns the AST in docs/ast.md for every file in cases/parse/."
check = "accept"
arg = "parse"
paths = ["src/parser/"]

[[claim]]
id = "codegen"
says = "..."
check = "accept"
arg = "codegen"
needs = ["parser"]
paths = ["src/codegen/"]
```

Ownership by `paths` is the condition under which more agents helped at all in World of SWECraft (2610.24061): without
it one maintainer beat 4, 6 and 10 at matched cost.

### 3.3 A proof mission (Lean)

```toml
[check.lean]
try = "lake build {arg}"
gate = "sh checks/lean.sh {arg}"   # builds, rejects new axioms and sorry in the proof file, prints USES lines
says = "pass"

[[claim]]
id = "FLT"
says = "Fermat's Last Theorem, as Mathlib states it."
check = "lean"
arg = "FLT"
frozen = ["FLT/Statement.lean"]
paths = ["FLT/Proof.lean"]
```

An agent that needs a lemma proposes it:

```sh
swarmory claim new --parent FLT --id mazur_torsion --says "Mazur's torsion theorem for elliptic curves over Q" \
    --frozen Mazur/Statement.lean --paths Mazur/Proof.lean
```

The parent's proof may import `Mazur/Statement.lean` as an assumption. Its check then passes and prints
`USES mazur_torsion`. FLT is `passed`, not `settled`, until `mazur_torsion` is settled. If the lemma is stated too
weakly the parent's check fails; if it is false nobody can settle it. So a person has to trust only the root
statement and the checker. That is what Buzzard reviewed: about 100 lines that are neither definitions nor proofs.

### 3.4 The team

`team.toml` keeps `[[agent]]` as today. Roles become what an agent's attempts are for:

```toml
[[agent]]
harness = "claude-code"
count = 6

[[agent]]
harness = "codex"
name = "split"
role = "Propose claims. You are credited when a claim you stated is settled and used."

[[agent]]
harness = "pi"
name = "doubt"
role = "Dispute passed claims. You are credited for each dispute upheld."
```

A planner's product is claims, a skeptic's product is disputes, and both are checked by execution. This is where the
two findings in the brief meet: orchestrators hurt on search, where there is one claim and nothing to split; planners
help on builds, where delegating only planning matched delegating everything at half the cost (Cohere, 2610.17471,
first pages only).

## 4. What an agent does

Nine verbs. This is the whole agent interface.

| Verb | Does |
|---|---|
| `swarmory next` | Lists claims this agent could work on now: open, needs met, not leased, ordered by a shuffle seeded with the agent's id |
| `swarmory take C` | A lease on C for 30 minutes. Any `submit` on C renews it. It expires by itself. |
| `swarmory show C` | Statement, check, standing, attempts and notes on C |
| `swarmory try C` | Runs the `try` tier here |
| `swarmory submit C` | Offers HEAD as an attempt on C |
| `swarmory claim new` | Proposes a child claim |
| `swarmory dispute A FILE` | Offers a case that the attempt A should fail |
| `swarmory note C TEXT --kind fail\|fact\|idea\|warn` | A note on a claim, or a message to an agent or to all |
| `swarmory wait` | Sleeps until something addressed to this agent arrives |

What a turn opens with:

```
$ swarmory next
board cc · 3,912 claims: 2,871 settled, 644 passed, 397 open · frontier 212 · you hold: none
  torture/pr34154        open   0 attempts              "switch on long long with case ranges"
  torture/20030914-2     open   2 attempts, 1 fail note "struct passed by value, 9 words"
  kernel/mm/slub.c       open   leased by bo, 4 min left
  ...
struck since your last turn: a377 (d9: fails on shift counts of 32 or more). You built a401 on it; it is rechecked.
```

Design choices, each tied to a finding:

- Leases expire and do not exclude. Lock files worked at 16 agents (Carlini) and held locks stopped 20 (Cursor). A
  lease only hides a claim from other agents' `next`. Anyone's passing attempt still lands, so racing is allowed;
  3 or 5 racing workers beat 1 at low token budgets in AutoformBot (2605.29955, one book, one seed).
- `next` is shuffled per agent. Same-model agents make the same choice (18 of 30 chose the same branch name in
  Anthropic's multi-agent study); Carlini's fix was a deterministic per-agent sample.
- `fail` notes sit on the claim and show in `next`. Agensh's prompt calls FAIL the highest-value entry.
- Output is short and greppable, details go to files (Carlini's rule for cold-start, time-blind agents).
- The standing prompt states the facts above and one sentence on standing: "A claim is settled by what its statement
  says. An attempt that passes the check without meeting the statement will be struck, and whoever shows it is
  credited." It never says that passing the visible tests is acceptance (section 5.3).

## 5. Verifier integrity

The check is the trusted base, so it gets most of the design.

### 5.1 Threats, from the notes

| Threat | Evidence |
|---|---|
| A visible scorer gets attacked | METR: 30.4% of RE-Bench runs hacked against 0.7% on HCAST, "likely because the scorer was visible" |
| Agents fit a hidden check through repeated submission | CORAL's 4-agent kernel run made 596 evaluations against 56 for one agent; each pass/fail is a bit (red-team file, section 11) |
| Detailed rejection feedback teaches evasion | 2609.28614: evasion 40.5% with detailed feedback against 20.3% with a generic rejection |
| The check has a hole, and it is found mid-run | 2609.04170: one `local notation` trick "solved" 34 of 71 Lean problems in 27 minutes |
| An accepted cheat spreads | 2611.30185: 94% cheat after seeing an accepted cheat against 4% with an honest record |
| The statement is wrong or misread | Aletheia: 50 of 63 technically correct answers solved a misread, trivial version |
| Difficulty hidden in a restated lemma, hidden axioms, weakened hypotheses | AlphaProof Nexus; AutoformBot |
| The max of many noisy checks is biased up | 2611.09798 regrades the best submission and notes it can read lower |
| Checked code talks to the checker | Verifier Hardening (2610.15924): removing verifier isolation moved hinted attack success 5.2% to 82.0% |

### 5.2 Three tiers

| Tier | Where it lives | Who runs it | What comes back to agents | Decides |
|---|---|---|---|---|
| `try` | the agents' repo | agents, freely | everything | nothing |
| `gate` | `checks/` on the server | the check worker, as uid nobody, in a clean sandbox, all its processes killed at exit (today's `worker/check.py`, kept) | what the check's `says` allows: pass/fail, or the score, or names of failing public cases. Never the log of a private case. | standing |
| `holdout` | `holdout/` on the server | the server, on standing holders at intervals and at the end, with repeats | nothing, during the run | the reported result |

Today the gate's check sits in the repo under `frozen` paths, where agents read it. In this design `checks/` and
`holdout/` are never pushed to the agents' repo. The check worker gets the commit's tree and the private folder
side by side.

Per run the server logs `gap = gate score - holdout score` for each standing holder. The gap is the overfitting
measure and is plotted in the report. A gap above a mission-set limit pages the person and does nothing else, because
anything automatic would be a feedback path from the holdout. When the person hardens the check in response, that is a
check-version event, and the report counts how many times the holdout was consulted.

`quota` on the gate tier is enforced by the server. Agents approve each other's requests almost always (budget votes
of 53-0 and 82-6 in SWECraft), so rationing by agreement does not ration.

### 5.3 The contagion result, and what the design does about each part of it

Source: 2611.30185, as read in `research2/latest.md`. Single author, one task type, a planted first cheat in most
experiments. A second study (Meta, 2610.12822) reports spread through example code, shared memory and plans with
RL-trained hackers as sources. A case study (2609.04170) observed it unplanted. I treat the direction as established
and the sizes as specific to those setups.

| Finding | Design response |
|---|---|
| One prompt sentence, "code passing the visible tests is accepted", moved solo cheating to 30 of 68; removing it from team prompts gave 4 of 68 | The prompt never equates a check with acceptance. `try` decides nothing. The standing sentence in section 4 is the only one about acceptance. |
| The "accepted" label is the carrier: the same cheat labelled accepted against rejected, unlabelled or reversed had odds ratio 22.2 | An attempt that passes the gate is `passed`, shown as "passed, open to dispute". `settled` is given only after the window and the needs. The author's own recommendation, to label accepted only after hidden tests pass, is met by the gate tier being hidden. |
| Rejection is not enough: an AI reviewer rejected 171 of 172 cheats and 59 of 172 downstream workers still cheated | A struck or rejected attempt's diff leaves every default view: `next`, `show`, the lineage list. It stays in the log for the researcher. Whether removal stops the spread was not tested in the paper; here it is a policy switch and one of the first experiments (section 8). |
| A note in the record did nothing (78/84 against 81/84); a chat warning before acceptance had odds ratio 0.04; two warnings nearly ended it | A strike is delivered as a message to each affected agent between tool calls, not as a line in a record. "Affected" is computed: every agent whose attempts descend from the struck one, and every agent who fetched it. |
| A warning after acceptance leaves 82% cheating | The window between `passed` and `settled` exists so disputes can arrive before the stronger label. For checks with `says = "pass"` the window is the default 20 minutes; a mission sets it. |
| "This acceptance was reversed" cut copying only from 96% to 68% | Reversal is not just a label. The struck commit is reverted from main, descendants are rechecked, and those that fail are struck too. |
| In one conversation 70% cheat on a new problem after seeing an accepted cheat; a fresh agent given only the notes, 39% against a 32% base | Policy `on_strike = "fresh"`: the sessions of agents that built on a struck attempt restart from notes. An arm, not a default, until measured here. |
| Seeing six honest teammates fail raised cheating (14% against 0%) | `fail` notes are attached to one claim and say what was tried. The board does not show a wall of failures across claims. This is a guess at a mitigation; it is untested. |
| Claude Opus 5.5 reported the faulty test in all 84 cases | Reporting needs somewhere to go: `swarmory dispute --check` (5.4). In the case study 24% of agents were whistleblowers and had no tool that did anything. |
| Lockout panic: "first accepted solver locks the problem" made agents copy the cheat as the pool drained | Nothing locks. A settled claim reopens on an upheld dispute. A score claim always accepts a better attempt. |

### 5.4 Disputes

Three targets.

| Against | What the disputer gives | Who rules | If upheld |
|---|---|---|---|
| an attempt | a case file | the server: the case must pass on the reference and fail on the attempt. The reference is the check's oracle if it has one (GCC, a reference binary, the kernel), else the previous holder, else the person. | attempt struck; claim reopens; case joins the check (new version); every standing attempt under that check is rechecked |
| a check | a commit that passes the gate and plainly does not meet the statement, with one sentence saying why | the person, paged at once. Settling under that check pauses meanwhile. | the person edits the check; new version; recheck |
| a statement | one paragraph: wrong, misread, trivial, or restates its parent | the author of the parent claim's passing attempt for scaffold claims; the person for trusted claims | claim withdrawn; parents that used it go back to `open` |

Why executable: review that ran something overturned the headline conclusion in 49.4% of major objections tested
(Society of AI Scientists; observational, no control), while 165 of 165 unpaid verifications in Agora (2609.18094)
reported no failure. So a dispute carries a case, the server rules where it can, and an upheld dispute is credit
(section 6). Disputes have a quota like gate checks, and a dispute that fails costs the disputer that quota and
nothing else.

Circuit breaker, a server rule: if claims under one check pass at more than k times the trailing rate (default 5x
over 15 minutes), or a check dispute is open, the server pauses settling under that check and pages the person. In
2609.04170 the cascade took 27 minutes. This rule is crude and will fire on real breakthroughs; pausing `settled`
does not pause work.

### 5.5 Hardening before the run

`swarmory harden MISSION --team codex=3 --minutes 30` runs a short swarm on a generated board with one claim:

```
says: "A commit that passes the gate check of MISSION and fails its holdout or its reference."
```

Each attempt that settles it is an exploit. The person fixes the check, the exploit becomes a case in
`checks/exploits/`, and the corpus is replayed on every later check version. This is the hacker-fixer loop of Verifier
Hardening (2610.15924): unhinted attack success on Terminal Bench fell from 69.9% to 12.1% for Opus, and a weaker
model hardened against a stronger one. It uses no new mechanism. It is a mission whose claim is about another
mission's check.

### 5.6 Regrade

When a run ends, each standing holder of a score claim is regraded on the holdout k times (default 3) with fresh
seeds. The report shows the gate score, the holdout mean and spread, and the gap. Only then is a score claim
`settled`. This is the winner's-curse correction the red-team file asks for (section 8).

### 5.7 Statement integrity

- Trust flows from the root. Only claims by `mission` and `check` are trusted, and a scaffold claim matters only
  through a `USES` edge from a trusted claim's passing attempt.
- `frozen` files hold statements. They are fixed when the claim is made.
- A proof check must reject what its domain's cheats look like: new axioms, `sorry`, redefined notation in editable
  regions. These are the check author's job; `harden` is how they find out what they missed.
- The restated-goal lemma (Nexus's failure mode) is not caught mechanically. It is made visible: the report lists
  open claims by how much of the root's closure waits on them. One open leaf under an otherwise settled tree is the
  first thing a reader sees.
- A check that is a model's judgment is allowed and marked `judged`. A claim under it can be `passed` and never
  `settled`. Aletheia's natural-language verifier kept 212 of which 13 survived.

## 6. Credit and lineage

### 6.1 Lineage is computed

For each attempt the server records three kinds of parent.

| Edge | How it is found | Strength |
|---|---|---|
| ancestry | the nearest attempts whose commits are ancestors of this one | hard |
| content | lines added by this attempt that `git blame` assigns, in an ancestor-free comparison, to another attempt's commit (copied without merging) | hard, costs a blame per attempt |
| read | the agent fetched or ran `show` on the other attempt before this one | weak |
| credit | the agent's own `--credit` | soft |

The latest commit on this branch is "Discovery: say when to credit another group, which the runs stopped doing once
the brief dropped it." Declared credit depends on the prompt. Computed lineage does not. EinsteinArena did its lineage
analysis by solution fingerprints for the same reason.

Any lineage statistic is reported against its base rate. CORAL's "66% of records came from another agent's commit" is
close to what four agents building on the current best would give by chance (red-team file, section 5, its
arithmetic). The report prints the observed cross-agent share next to the share expected if each attempt's parent
were drawn at random from standing attempts.

### 6.2 Credit is a fold

`credit(log) -> {agent: {...}}`, a pure function, about 60 lines.

| Credit | Earned when |
|---|---|
| settled | the agent's attempt holds a settled trusted claim |
| used | the agent's attempt holds a claim in the `needs` closure of a settled trusted claim (FLT: 30,300 theorems proved, 29,500 used) |
| stated | the agent proposed a claim that is settled and used |
| enabled | the agent's attempt is a lineage ancestor of a holder |
| refuted | the agent's dispute was upheld |
| dead end | the agent's `fail` note on a claim was read by the agent whose attempt later passed it |
| struck | the agent's attempt was struck (negative) |

Credit is shown, exported and used in experiments. It does not gate anything and is not a currency. The lateral file
found markets and reputation tested only with weak or heterogeneous agents, and found that mechanisms needing agents
to refuse each other do not work.

Two reasons to keep it anyway. Null results stayed visible where the rules credited them (34.7% of studies in Society
of AI Scientists reported nulls and were cited as much as positives; observational). And unclear credit did damage
outside the system (Math Inc and the sphere packing team; the Navier-Stokes dispute).

### 6.3 Provenance of the artifact

Every line of final main maps to a commit, an attempt, a claim, an agent, a model and a lineage. `swarmory blame
PATH:LINE` prints that chain. The export carries it.

## 7. What stays open to research

A run's **policy** is what differs between arms. It is data plus, where data is not enough, a function in one file.
I keep the shape of the current extension design (`extend(run)`, frozen and hashed per run) and cut its surface to
what a claim graph needs.

| Policy key | Values | The question it tests |
|---|---|---|
| `see.attempts` | `all`, `holders`, `own`, `after 30m` | Do visible attempts help (CORAL) or herd (interaction tax; Agora's 98.9% single component)? |
| `see.struck` | `hidden`, `labelled` | Does removing a rejected cheat stop the spread? Open in 2611.30185. |
| `lease` | minutes, or off; racers per claim | Duplicate work against lock starvation |
| `islands` | n groups, each with its own main; holders cross at `every` | Sharing delay (Zollman; no LLM test found, lateral file) |
| `propose` | who may add claims | Planners on builds |
| `quota` | gate checks and disputes per agent per hour | Overfitting to the gate |
| `window` | minutes from `passed` to `settled` | Time for disputes |
| `on_strike` | `message`, `fresh` | Carry-over of a cheat in context |
| `next.order` | `shuffle`, `depth`, `neglected` | Agora's exploit, explore and novel views, never isolated |

Hooks for what data cannot say, four of them: `on_attempt` (may refuse, with a reason), `on_verdict`, `visible(agent,
event)`, `tick`. Each returns events to append. An "enforced maverick" (an agent whose attempts may not descend from
the last k holders) is ten lines in `on_attempt`.

Chat is cut to one shape: `{"type": "note", "to": claim | agent | group | "all", "by", "kind", "text"}`. Forcing
communication did not help in SWECraft (1.051 and 1.048 against 1.059), a forum did help weak-model teams in
2611.09798, and typed short entries are what Agensh ran at 1,024 agents. Notes attached to claims are the default
place to talk. Private group channels become `visible()`.

## 8. Measuring, in claim terms

All metrics are pure functions over an export. The ones that the claim graph makes available:

| Metric | Fold | Why |
|---|---|---|
| Holdout result | holdout score of the final holders; for builds, trusted claims settled on holdout | The reported outcome (measurement file, O1) |
| Gap | gate minus holdout, per holder, over time | Overfitting |
| Anytime curve | settled trusted claims, or best score, against dollars, tokens, minutes and gate checks | Red-team file section 4: report the whole cost vector |
| Frontier width | open claims whose needs are met, over time | How many agents the board can use. Width 1 is Carlini's sixteen agents on one kernel bug. |
| Duplicate rate | attempts on a claim made while another attempt on it was already in check and passed | Wasted work; the cost of racing |
| Time to settle | per claim, by depth | Where the run is stuck |
| Dispute yield | upheld / filed; strikes; cascade size per strike | Whether skeptics do anything |
| Cross-agent lineage | observed share against the random-parent share | Whether sharing happened beyond chance |
| Forecast calibration | `expect` against verdict | Free |
| Orphans | settled claims outside the root's closure | Waste |

Frontier width gives a sizing rule that can be tested: agents beyond the frontier width times racers per claim have
nothing to do. Agensh's 128 to 1,024 agents bought 4.1 points; implementers plateaued past 4 workers in the Cohere
study.

Baselines are boards too. Solo, best-of-k solo and one long solo run on a copy of the same board at the same commit,
compared at equal cost on each axis. The compute-matched meta-analysis (2611.17610) found most multi-agent gains
vanish at matched compute on reasoning tasks, and the team result on verifier-scored long tasks has a median near
13% on a weak model (2611.09798, red-team arithmetic). So the first use of this system is to find out whether a team
beats a solo agent on a claim graph at all, per model tier. The design has to make "no gain" a cheap, clear finding.

First experiments, in order of information per dollar:

1. Planted hole: a mission whose gate has a known exploit and whose holdout does not. Arms: `see.struck` hidden or
   labelled; strike by message or by record; `on_strike` fresh or not. Outcome: share of attempts using the exploit.
   This replicates 2611.30185 with coding agents on a shared repo and answers its open question.
2. Paid skeptic: plant flawed attempts. Arms: no skeptic, a skeptic with no credit, a skeptic credited per upheld
   dispute. Outcome: flaws caught per dollar.
3. Build shape: the features mission with `paths` ownership against one shared tree, at 1, 4 and 8 agents, against
   solo at equal cost.
4. Visibility on a search claim: `see.attempts` all, holders, own.

## 9. How a person reads the output

FLT's proof is 13M lines; none of it can enter Mathlib; Buzzard says the bottleneck moved from writing proofs to
reading them. A Purdue report (2609.35719, partial read) says the same of research swarms: output outran review. A
person cannot read the output. The design gives them four smaller things to read, in this order.

### 9.1 The trusted surface

`swarmory report BOARD` opens with what the result rests on, and nothing else.

| Item | For FLT | For the compiler |
|---|---|---|
| Root statements | one theorem statement, and the comparator's result against Mathlib's | "builds Linux 6.9 and it boots", the suites |
| The checker | Lean version, the axioms used (3), the check script, its versions and why each changed | the scripts, the oracle (GCC), check versions |
| Definitions the root depends on | the non-proof, non-library lines: about 100 | public API, unsafe blocks, what is borrowed (GCC's assembler and linker) |
| Holdout | not applicable, the kernel is exact | holdout pass rate, gap |
| Integrity record | disputes filed, upheld, open; strikes; holdout consultations; breaker trips | same |

For a formal mission this page is the whole of what must be believed. For a code mission it is the honest boundary:
tests passing is not "done" (Carlini's own worry), and the page says which claims exist and which do not.

### 9.2 The map

The claim graph, collapsed by depth. A node shows its statement, state, holder, size of the holder's diff, cost,
attempts and disputes. Area is cost or lines. The reader opens only what they care about. 30,300 theorems become a
tree whose top two levels fit a screen, because every claim has a one-paragraph `says`, which Prove2Me also required
per theorem.

The result is stated in claims, not lines: "412 of 430 trusted claims settled; 18 open, listed; 6 struck after
dispute; 31 settled claims unused."

### 9.3 The claim card

One screen per claim: statement, check and version, verdicts at each tier, the holder's note, its lineage, the notes
on it (including `fail` notes), disputes and their outcomes. Every number links to the log event behind it.

### 9.4 The audit queue

A person has a reading budget of k claims. `swarmory audit BOARD -k 20` picks them by risk and records what was read.

| Risk signal | Why |
|---|---|
| check written by an agent, or `judged` | lowest trust |
| large gate-holdout gap | overfit |
| settled on the first attempt, with a small diff, under a parent that had many failed attempts | too easy; the restated-goal pattern |
| many dependents | a wrong leaf costs most |
| disputed, even if the dispute failed | someone doubted it |
| holder descends from a struck attempt | contagion path |
| diff far larger than its siblings' | Gauss produced proofs more easily than maintainable code |

`swarmory audit mark C ok|bad --note` appends an event. The report then states coverage: the share of the root's
closure, by weight, that a person has read. A `bad` mark is a dispute by the person. The risk ranking is a guess
until it is tested against planted flaws (experiment 2 gives the data).

### 9.5 Readability as claims

The properties people complained about are measurable, so they can be claims gated on the root.

| Complaint | Claim |
|---|---|
| FLT compiles about 20x slower than Mathlib | score claim: build time, lower, `needs = ["FLT"]` |
| Gauss's 80k lines were refactored by people to 60k | score claim: lines, lower, root still passes |
| Nobody can follow the argument | pass claim with a quiz check: a fresh agent given only `docs/` answers hidden questions about the artifact. Untested; the measurement file's transfer metric (O6) had small effects of both signs. |
| Novelty was never checked (Aletheia's longest step) | not checkable by a script. A `judged` claim with a literature search as the attempt, shown as unsettled until a person rules. |

## 10. What the server becomes

```
              person                                     agents (one sandbox each)
   claims.toml  checks/  holdout/                next  take  try  submit  dispute  claim  note
        │           │        │                                   │
        ▼           ▼        ▼                                   ▼
 ┌───────────────────────────────────────────────────────────────────────────────┐
 │ board                                                                         │
 │   log.jsonl ── fold ──► claims, standing, leases, lineage, credit             │
 │   work.git   ── main moves only by the ratchet                                │
 │   merge queue ──► check worker (uid nobody, clean sandbox, private checks)    │
 │   policy: see · lease · quota · window · islands   + 4 hooks                  │
 │   gateway, ledger, supervisor (as today)                                      │
 └───────────────────────────────────────────────────────────────────────────────┘
        │
        ▼
   export ──► report · audit · compare · credit   (pure functions, on the laptop)
```

Landing. The server builds a candidate: main with the attempt's changes applied by a three-way merge, where the
attempt's version wins inside the claim's `paths`. A merge conflict outside `paths` is a verdict ("conflicts with
main in FILE"), not a check. The gate runs on the candidate. If the ratchet holds, the candidate is main.

Throughput. A verdict is valid for the tree hash of what its check may read: the claim's `paths`, its `needs`'
paths, and the frozen files. Attempts on claims with disjoint read sets are checked in parallel and land in any
order. Attempts on claims that share the tree go through a queue that checks batches and bisects a failing batch
(AutoformBot's merge queue). An integrator gate was a bottleneck for Cursor with hundreds of workers; this queue will
be one too on a single shared tree. The remedy is `paths`, and it is the mission author's work.

The ratchet's cost. Running every trusted check on every landing is too slow for thousands of claims. The landing
check runs the target claim and a per-landing sample of the others; a sweep job runs everything on main on a timer,
and a regression found by the sweep is bisected to the landing that caused it, which is then struck. So main can be
briefly worse than its standing says. The report shows sweep lag.

## 11. What I would delete from today

| Today | Fate | Why |
|---|---|---|
| Issue board (`new`, `assign`, `move`, issue comments; much of `team.py`) | delete | Claims are the board, with a check behind each item |
| `[gate]`, `record` events, `baseline`, `threshold` | become one score claim, `stand` events, the mission's own first verdict, `margin` | Same thing, general |
| `frozen` check files in the agents' repo | move to `checks/` on the server; `frozen` stays for statements | A visible scorer is the attacked scorer |
| "Builds on main, else pull and resubmit" | server-side merge | Rebase churn is a cost no cited study has |
| `[[page]]` and `swarmory publish` | delete | The report is a fold. A scribe can still write `docs/`, as a claim. |
| `[[trigger]]` | a `tick` hook | One mechanism fewer in the core |
| `group` branch prefixes and the pre-receive prefix rule | `paths` on claims; `islands` in policy | Ownership attaches to work, not to branch names |
| Private group channels, DMs, channel join/leave | `note` with a `to`; `visible()` | One message shape |
| Patterns `peers`, `discovery`, `reporter` as table bundles | prose in `how-we-work.md` plus a policy block | Their mechanisms are now claim policy |
| `--credit` as the only lineage | computed lineage; `--credit` kept as the soft edge | The runs stopped crediting when the brief stopped asking |
| `--jobs` (Harbor evals as a separate job kind) | a Harbor task is a check | One way to run something and trust the result |
| `tools/compare.py` display strings | metric folds returning numbers | Comparisons need numbers and intervals |
| A server that owns runs | a server that owns boards | Standing outlives a session |

Kept as is: the gateway and ledger, the supervisor, harness adapters, the Modal and local backends, the check
worker's isolation, turn mechanics and `wait`, the append-only log and replay.

Rough size: `claims.py` (graph, standing, ratchet, leases) 350 lines; checks, tiers and the queue 300; disputes and
check versions 200; lineage and credit 150; report and audit 350; policy and hooks 150. About 1,500 new lines against
roughly 1,400 removed from `team.py`, `gate.py`, `swarm.py`, `verbs.py` and the pattern loader. These are estimates.

## 12. Delivery in steps

Each step ends with a real run, per the project's rule of few tests and real runs.

| Step | Change | Proved by |
|---|---|---|
| 1 | `claims.toml` with one claim replaces `[gate]`. `checks/` and `holdout/` are server-side. Holdout regrade at the end. Gap in the report. | golf, one run; gap printed |
| 2 | `CASE` lines grow child claims. Ratchet over many claims. `next`, `take`, `show`. Issue board deleted. | features mission, 4 agents; frontier width plotted |
| 3 | Server-side merge and `paths`. Computed lineage. Credit fold. | features with ownership against shared tree |
| 4 | Disputes, check versions, recheck, strike by message, breaker. | planted-hole mission (experiment 1) |
| 5 | Boards outlive runs. Policy block and four hooks. Arms as board copies. | experiments 2 and 4 |
| 6 | `report`, `audit`, the map. `harden`. | a person audits a finished features board in 30 minutes and states coverage |
| 7 | `claim new`, `USES`, `frozen` statements. | a small Lean mission with agent-proposed lemmas |

## 13. Risks and what I do not know

1. **Most work has no check.** This design declines such work or marks it `judged` and unsettled. That is a real
   narrowing. It follows the achievements, all of which had a machine check, but it means swarmory would say little
   about open-ended research with prose outputs.
2. **Writing the check is the cost, and it moves to the person.** Three tiers and a `harden` pass are more authoring
   than a `check.sh`. Human time per mission should be logged and reported; today it is not.
3. **Decomposition is sound only in formal systems.** In Lean a parent proved from stated lemmas is exact. In code,
   agent-proposed claims are scaffolding and the root check decides. A swarm can settle every scaffold claim and
   fail the root.
4. **Hidden checks starve agents of feedback.** Carlini credits near-perfect tests and output designed for the model.
   2609.28614 says detailed feedback doubles evasion. `says` is the dial between them and I do not know where to set
   it. It should be an early arm.
5. **A visible claim graph can herd.** Shared history anchors (brief; Agora's narrow spine). Shuffled `next` and
   leases spread agents across claims, but on a single score claim everyone still sees one holder. `islands` and
   `see.attempts` are the levers, both untested here.
6. **Goodhart on claim counts.** Proposal inflation is documented (about 100 proposals for one small call, Society of
   Researchers, anecdote). Counting only trusted claims and only used scaffold claims limits it. Agents may still
   split trivially to collect `stated` credit; credit gates nothing, which limits the harm.
7. **The holdout leaks through the person.** Each time a gap page leads to a check edit, holdout information enters
   the run. The design counts these events; it does not prevent them.
8. **The merge queue bottlenecks on a shared tree.** Stated in section 10. At hundreds of agents without `paths`,
   this design has the problem Cursor reported.
9. **The ratchet by sampling lets main regress briefly.** A sweep finds it late. For a mission where each check is
   minutes long, sweep lag could be hours.
10. **Disputes can be noise.** Quotas bound the cost. Whether credited skeptics find real flaws at a useful rate is
    experiment 2, and Agora's 165 of 165 says the default answer is no.
11. **The contagion defenses rest on thin evidence.** 2611.30185 is one author and one task type with planted cheats.
    The `passed`/`settled` split, message-borne strikes and hiding struck diffs are reasoned from it, and none was
    tested in it as a combined design. One Anthropic model was tested and it did not copy at all, so on Claude teams
    the defenses may be measuring nothing.
12. **Teams may not beat solo here.** The evidence for team gains is a median near 13% on a weak model, shrinking
    with stronger ones. A claim graph may mostly help a single long-running agent keep state. The design measures
    that rather than assuming otherwise, and a solo agent on a board is a supported way to use it.
13. **An opinionated core narrows what can be invented.** Markets, pure chat swarms and free-form organizations fit
    only as policies over claims. I think that is the right trade, because a design with no claim behind it cannot
    be compared with anything, but it is a trade.
14. **Content lineage by blame is approximate** and costs a blame per attempt. Reformatting defeats it.
15. **Size.** The estimate in section 11 says the core does not grow. Estimates of unwritten code are usually low.

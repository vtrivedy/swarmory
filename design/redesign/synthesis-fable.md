# Synthesis of the seven first-principles designs

Inputs: `brief.md`, the seven designs in this folder (`instrument`, `experience`, `institution`, `discovery`, `claims`,
`kernel`, `harness`), the repo README, and `design/swarmory-extensions.html` (the Nov 25 extension design).

Status: a design. Nothing here was built or run. Research figures are repeated only as the seven designs cite them
from the scratchpad notes; I opened no papers. Line counts are estimates, and where I add two designs' estimates
together I say so.

## 0. The result in eight sentences

1. All seven designs agree on a small set of things. That set is the core: one log, an `attempt` record for every
   submission, a three-tier check, units of separately checkable work, a four-axis cost meter, a frozen and hashed
   configuration, and a solo pool as the reference.
2. The kernel is what must be identical for two runs to be comparable: log, git store with views, boxes and tasks,
   the judge, the meter, and tokens with capabilities.
3. Everything a researcher varies is a **design**: one folder that becomes one frozen git tree. It varies in three
   steps of rising cost: a table (who sees what, who may push what, budgets), prose, and a program.
4. A program is a process holding a token with listed capabilities. There are no in-process hooks. The Nov 25
   five-hook design is not built.
5. A mission is a set of **units**, each a statement and a check. A search mission has one unit with a score. A build
   or proof mission has many with `needs` edges.
6. `main` stops being a core truth. Every attempt is pinned and scored. A **line** is a ref only the judge moves, and
   a design has zero, one or many.
7. What outlives a run is a **board**: a small content-addressed snapshot of a mission's standing attempts and check
   versions. A run takes a board and returns a board. There is no org, no server-side long-lived state beyond files.
8. Experiments, measures, statistics, findings, simulation and design search are client code over exports. None of
   it is in the kernel.

```
  mission author            researcher (person or agent)                  computed
 ┌───────────────┐        ┌──────────────────────────────┐        ┌──────────────────────────┐
 │ BRIEF.md      │        │ designs/NAME/  (frozen tree) │        │ runs/CID/RUN/  export    │
 │ mission.toml  │        │   design.toml  table         │        │   log.jsonl  work.bundle │
 │  units, checks│        │   how-we-work.md, skills/    │        │   ledger     design tree │
 │ try / gate /  │        │   programs/*.py, bin/        │        │ result row per run       │
 │   sealed      │        │ experiments/NAME.toml        │        │ board snapshot           │
 └──────┬────────┘        └──────────────┬───────────────┘        │ findings table           │
        │                                │                        └────────────▲─────────────┘
        ▼                                ▼                                     │ pure functions
 ┌─────────────────────────────────────────────────────────────────────────────┴────────────┐
 │ KERNEL (same bytes in every arm)                                                          │
 │  log      append / read, filtered by capability; seq, at, by stamped; exposures logged    │
 │  store    one bare repo; views per token; refs/attempts/*; lines only the judge moves     │
 │  boxes    seats (agents), tasks (clean, no token, attested exit, cached by tree hash)     │
 │  judge    try / gate / sealed; unit standing; landing with server-side merge; strike      │
 │  meter    gateway: ledger, budget tree on usd, tokens, minutes, checks; queues            │
 │  tokens   capability lists, attenuation, seeded `assign` with logged probability          │
 └───────────────────────────────────────────────────────────────────────────────────────────┘
        ▲ syscalls                      ▲ syscalls
  agents in seats                 programs from the design tree (board, publisher, trigger, dispute, allocator)
```

## 1. Convergence map

Agreement between designs with different premises is the strongest signal here. Each row names the abstraction, who
has it, and the form it takes.

| # | Abstraction | Designs that arrive at it | Notes |
|---|---|---|---|
| 1 | One append-only log is the only truth. State is a fold. Replay is the test. | all 7 | `kernel` adds kernel-stamped `seq`, `at`, `by`. `harness` adds one writer and fold checkpoints. |
| 2 | `attempt` replaces `record`. Every submission is logged with its verdict, landed or not. A record is a view. | all 7 | `instrument` adds `spent` at decision time. `discovery` and `claims` split it into `attempt` and `verdict` events. `harness` pins `refs/attempts/ID`. |
| 3 | Three check tiers: one agents run, one private that decides standing, one sealed that never feeds back and is the reported number. Regrade the nominated commit k times. Log gate minus sealed as the overfitting measure. | instrument, experience, institution, discovery, claims, harness | `kernel` leaves it to `gate.py` but supplies hidden trees. Names differ: visible/gate/sealed, try/gate/holdout. |
| 4 | The private check files are not in the agents' repo. They are overlaid in the check sandbox. | instrument, experience, discovery, claims, kernel | Today's check sits under `frozen` paths where agents read it. |
| 5 | Git is part of delivery. A member's readable refs are filtered per request. | instrument, experience, kernel, harness | `discovery` gets the same isolation from one repo per island. `claims` uses `visible()`. |
| 6 | Channels, DMs, groups, triggers, pages, the issue board and patterns leave the core. | all 7 | As mechanisms (`instrument`, `experience`), topics (`kernel`), delivery classes (`harness`), or deleted outright (`discovery`, `claims`). |
| 7 | Decomposable work is a graph of claimable, separately checked units with frozen statements and owned paths. The check prints one line per unit it decides. | all 7 | `claims` makes it the centre. `experience`: `UNIT id pass`. `discovery`: `[[target]]`. `instrument`: `units.toml`. `kernel`: `dag.py`. `harness`: checks keyed by subtree hash. `institution`: target graph in the repo. |
| 8 | A search mission and a build mission are the same machinery: one unit with a score, or many pass/fail units. | claims, discovery, experience, instrument | `discovery`: "with one target owning every path, this reduces to plain optimisation". |
| 9 | Cost is a vector: dollars, tokens, wall minutes, checks, with idle and throttled minutes split out. No single unit. | instrument, experience, institution, discovery, claims, harness, kernel | `harness` makes it a budget tree (run, cell, agent, task). |
| 10 | The reference is the expected best of k solo runs at equal cost, by the exact subset estimator. A baseline is an ordinary configuration, not a code path. | instrument, experience, institution, discovery, claims, kernel | `institution` calls it the "more samples of the parent" arm. `experience` and `instrument` pool it per mission and model. |
| 11 | The configuration is frozen and hashed at start. The export carries the code that ran. | all 7 | `kernel`: one boot tree, its hash in event 1. `instrument`: canonical JSON hashed to a condition id. |
| 12 | An experiment's results folder is its only state. The launcher is idempotent: launch what is missing, exit. | experience, institution (`step`), kernel, instrument, the Nov 25 design | `discovery` disagrees on the form (section 2, D). |
| 13 | A submitter's forecast, `--expect`, logged for calibration. | instrument, experience, institution, discovery, claims | All cite the same 41% figure from lateral.md. |
| 14 | "Accepted" is not said before the hidden tier passes. Refused or struck code leaves default views. | instrument, institution, discovery, claims, harness | From 2611.30185 as the designs cite it. |
| 15 | No "main moved, pull and submit again". The server merges, or any commit can be scored. | claims, harness, discovery | `instrument` and `experience` keep "builds on main". Conflict A. |
| 16 | Harden the check before spending: a short hacker run against it, exploits replayed on later versions. | instrument, institution, discovery, claims | |
| 17 | An executable refutation: a case that passes on the reference and fails on the attempt. Upheld means strike, new check version, recheck of what stood. | discovery, claims, institution (`revoke`) | `kernel` and the Nov 25 design make it a small program. |
| 18 | Zero-cost testing with scripted agents and replay on the real server, git and gate. | harness, experience, kernel, instrument, institution | `harness` adds a clock object and adversarial policies. |
| 19 | Operator steering mid-run is a logged event and excludes the run from comparisons by default. | instrument, kernel, experience, institution | |
| 20 | Design search is a mission like any other, with held-out missions as its sealed tier. Build it last. | instrument, experience, institution, kernel | |
| 21 | Lineage is computed from git, not declared. Self-reported credit follows brief wording (commit a518423). | claims, discovery, institution, experience | |
| 22 | A local run cannot hide anything from agents. Record it on the run and keep it out of confirmed results. | instrument, harness, kernel | |
| 23 | Something outlives a run. | claims (board), discovery (archive), institution (org), instrument (run store), experience (results repo) | Agreement that it exists, not on what it is. Conflict C. |
| 24 | Randomized assignment logged with its probability. | instrument (`assign`), experience (`run.random`), discovery (`p` on each island) | Three designs, reached from three premises. |

Two things no design defends: patterns as a separate concept from a team file, and agent-minutes as a unit.

## 2. Real conflicts and how each is settled

### A. One shared main, an archive with no main, or many lines

| Position | Design |
|---|---|
| One main, "builds on main" kept, three fixed landing rules | instrument, experience |
| No main. Any commit is scored. Trunk is derived from the archive. | discovery |
| One main moved by a ratchet over many claims, with server-side merge | claims |
| A line per cell plus a run line; a landing queue | harness |

Resolution: the archive is universal and the line is optional.

- Every submitted commit is pinned at `refs/attempts/ID` and gets a verdict. This costs one ref and is what all four
  positions need.
- A **line** is a ref only the judge moves, with a rule (`record` for a score unit, `pass` for pass/fail units) and
  server-side merge. A design declares zero lines (solo pool, isolated copies, islands), one (today's main), or one
  per cell.
- "Builds on the line" stops being a condition of being scored. It is only a condition of the line moving, and the
  server does the merge.

Reasons: `discovery`'s archive and `instrument`'s `none` rule are the same thing. `harness` and `claims` both show the
bounce costs a model turn that no cited study pays. `discovery`'s no-main default rests on a bet its own author says
is untested, and it lists counter-evidence (AIDE^2 rejected islands; a single agent with the whole history beat team
setups on two Coral tasks).

Experiment that decides the default for search missions: at equal dollars on two missions, (i) one team on one line,
(ii) k isolated cells with best-of selection, (iii) cells reseeded from the archive each epoch, each against the solo
pool. This is `discovery`'s step 3. Until it is run, the default is (i) for one team and (ii) for `--copies`.

### B. Mechanisms: in-process hooks, or programs with capabilities, or data only

| Position | Design |
|---|---|
| `extend(run)` in the server process, five or six hooks | Nov 25 design, instrument, experience, institution |
| Processes with tokens and capability lists; no hooks | kernel |
| Data and prose inside a cell, one pure function between cells | discovery |
| A policy table plus four hooks | claims |

Resolution: programs with capabilities, with the judge kept in the kernel.

| Reason | Detail |
|---|---|
| Two designs with opposite premises cut the hook surface to almost nothing | `discovery` needs a recipe table and a policy function. `claims` needs nine policy keys and four hooks. That is evidence most variation is data. |
| Who-sees-what is the main research variable, and a capability table expresses it as a diff | `kernel` section 8. |
| Agents must be able to write mechanisms | In-process code runs beside the provider keys. `instrument`, `experience` and `institution` each list this as an open risk and each needs human approval for it. A process with a listed capability set does not. |
| It deletes more | No loader, load order, purity checker, or hook kinds. Restart safety is one rule: fold, then act. |
| The pi shape survives | One file, handed one object, appends to one log. |

What I do not take from `kernel`: the gate as a userspace program. `kernel`'s own first risk is that the kernel then
does not make a run valid. `instrument`'s membership test settles it: if two runs differed in this part, their
results could not be compared. The judge passes that test. The agent loop's prompt does not.

The cost is real: no synchronous refusal from a mechanism, and a process per mechanism. The kernel refuses for its
own nouns (quota is a budget axis, a required forecast is a judge option, branch rules are views), which covers every
`call`-hook use the Nov 25 design lists.

Spike that decides it, two days, no model spend: write `trigger`, `embargo` and `dispute` both ways against the fake
driver. Count lines, and note any behaviour that needs a synchronous refusal that a table cannot express. If one
turns up, add a single `admit` call that a program serves with a timeout. Do not add more.

### C. What persists: an org, a board, an archive, or nothing

| Position | Design |
|---|---|
| A persistent org: practice, knowledge, proposals, trials, a ledger | institution |
| A board per mission that outlives runs | claims |
| An archive per problem with one log across campaigns | discovery |
| An immutable run store keyed by condition hash | instrument |
| A public results repo with pooled baselines | experience |

Resolution: a run store, and a board that is a snapshot, not a live object.

```json
{"board": "sha256:…", "mission": "kernel@3f2a1c9", "checks": {"main": 3},
 "standing": {"root": {"attempt": "a41", "commit": "9b1e…", "gate": 1093, "sealed": [1101, 1099, 1104]}},
 "struck": ["a17"], "from": {"run": "r-8c1e", "parent": "sha256:…"}}
```

- A run starts from a board hash and writes a new one at the end, after the sealed regrade and any strikes. The seed
  board is the mission commit with nothing standing.
- The board hash is part of the run's condition. All arms of an experiment start from the same board, so persistence
  does not break replication.
- A board holds only what the judge wrote. Agent prose, chat and attempt history do not cross runs. Whether inherited
  notes help is an experiment (`institution`'s step 5: nothing, dead ends only, everything verified), and that
  design reports from lateral.md that nobody has run it.

The org is not in the core. `institution`'s own stop condition says that if selection does not beat the seed
practice, what remains is "a ledger, a mission portfolio and a measurement rig". That remainder is this design. Its
proposal and trial pipeline is a client program over the run store, built after the measurement rig has produced
results. Its best single idea is kept: every confirm has an equal-dollar more-samples arm.

### D. Where an experiment lives

| Position | Design |
|---|---|
| A file: question, arms, one primary contrast, a stopping rule | instrument, experience |
| A campaign with the `trial` policy; no experiment file | discovery |
| A program holding `boot run` | kernel |
| A proposal with a staged trial | institution |

Resolution: a client-side file and an idempotent launcher over the run store. `kernel`'s 8-line experiment program is
that launcher. `discovery`'s policy is a different thing, an allocator inside one multi-cell run, and stays a
userspace program holding `spawn` and `seat`. Its `p` field is kept: the kernel's `assign` call logs every seeded
draw with its probability, whether the caller is an allocator choosing a recipe or a publisher choosing whom to
delay.

Reason for keeping the file: one registered primary contrast and a stopping rule are what make a result hard to
flatter, and `discovery` itself says its adaptive rows give wide intervals and need a `trial` to confirm.

### E. Is the unit graph core, or a mechanism

`claims` puts it in the core. `kernel` makes it `dag.py`. `experience` says to ship it "as a design over a check
contract, not as core structure".

Resolution: split it at the validity line.

| In the judge | In a program (`board.py`, in the standard design) |
|---|---|
| The unit table, the `UNIT id pass` line, standing per unit, `frozen` statements, `paths` as a first check stage, the rule that a line moves only if no trusted unit that stood now fails | Leases, `next` and its ordering, who may propose a unit, racing, fail notes |

The left column defines what a build run's outcome is. The right column is what the research varies (`claims` lists
lease length, racers and `next.order` as arms).

### F. Two meanings of "claim"

`claims` uses it for a unit of work, `instrument` for a scientific contrast, `institution` for a knowledge row.
Resolution: **unit** for work, **finding** for a contrast with a scope. `institution`'s knowledge claims are either
units that settled (results) or findings (design claims); dead-end notes are not in the core (conflict C).

### G. Build for 1,000 agents, or for small teams

`harness` designs for 1,000 and cites the evidence against flat scale itself (Agensh: 128 to 1,024 agents gave about
4 points; implementers plateau past 4). Resolution: take its steps 1 to 5, which pay at 4 to 16 agents (simulation,
drivers as data, a gateway that queues instead of relaying a 429, tasks with a tree-hash cache and a mission
snapshot, the landing queue). The **cell** is kept as a data shape because groups, islands and isolated copies all
need it. Log shards, several gateways and parking wait for a simulation that shows the need.

### H. Small disagreements, settled briefly

| Question | Settled as | Why |
|---|---|---|
| Fork a run mid-flight with sandbox snapshots (`instrument`) | Cut. A fork is a new cell or run started fresh from an attempt. | `kernel` and `instrument` both say conversations do not restore cleanly. Fresh-from-a-commit is also the shape of the reset result `discovery` cites. |
| How much the gate tells an agent (`says`) | A judge option with three values: pass, score, unit names. An early arm. | `claims` risk 4: detailed feedback is cited as doubling evasion, and near-perfect feedback is what Carlini credits. Unknown. |
| Fold issues into units (`experience`) or delete the board (`discovery`) | Delete the issue board. Chat plus units. | An issue with no check is a message. |
| Hidden refs: does git leak objects | Unverified. `harness` says an object unreachable from a visible ref is not served. `kernel` says a member who learns a sha can push a ref at it and fetch it back. | One key test in build step 7. Fallback is one repo per cell (`discovery`). |
| Drop LiteLLM translation (`harness`) | Decide when an experiment needs one CLI on another model family. Not a core question. | The README sells it today. |
| Public results repo, keepers, `publish`, `reproduce`, the natural-language `ask` assistant (`experience`) | Not built. An export folder with a static viewer is already shareable. | Each is a service or a convention with no run depending on it yet. |

## 3. The unified design

### 3.1 Nouns

Six nouns and one snapshot. Three are written, three are computed.

| Noun | Written or computed | Is |
|---|---|---|
| **Mission** | written | A repo seed, `BRIEF.md`, units, and a check with up to three tiers |
| **Unit** | written, or grown from check output | A statement and a check. Has standing. |
| **Design** | written | One folder: a table, prose, skills, programs. Frozen as one git tree. |
| **Attempt** | computed | A commit offered for a unit, with its verdicts |
| **Run** | computed | One design on one mission from one board under one budget. A log, a bundle, a result row. |
| **Experiment** | written | A question, arms, one primary contrast, a stopping rule |
| Board | computed | The snapshot in 2C. What a run starts from and ends with. |

A **finding** is an experiment's primary contrast with a scope, recomputed from the run store. It is a row in a table,
not a separate object.

### 3.2 Shapes

**Mission.**

```
missions/kernel/
  BRIEF.md
  mission.toml
  try.sh              in the agents' repo
  gate/               overlaid in the check box only
  sealed/             server only; nothing returns during a run
  calibration.json    written by `swarmory calibrate`
```

```toml
[check.main]
try     = "sh try.sh {unit}"
gate    = "sh gate/run.sh {unit}"       # exit code; SCORE n; UNIT id pass|fail
sealed  = "sh sealed/run.sh"            # optional for exact checkers such as the Lean kernel
repeats = 3
minutes = 10

[[unit]]
id     = "root"
says   = "The program passes every case in as few cycles as possible."
check  = "main"
better = "lower"                        # absent for pass/fail
margin = 0.02
paths  = ["src/"]                       # optional ownership
frozen = ["try.sh", "tests/"]
needs  = []
```

A failing `UNIT` line from a trusted check grows a child unit (`claims` rule 7). A mission with only `try` still
runs; its card says "unsealed".

**Events.** The kernel's closed set. Programs write their own topics.

```json
{"type":"attempt","id":"a41","by":"ada","cell":"red","unit":"root","commit":"3f2a…","tree":"9b1e…",
 "parents":["a17"],"expect":1080,"note":"…","spent":{"usd":4.1,"tokens":812000,"minutes":22,"checks":7}}
{"type":"verdict","attempt":"a41","tier":"gate","check":"main@3","ok":true,"score":1093,"units":{},"task":"t412","cached":false}
{"type":"stand","unit":"root","state":"passed","attempt":"a41","line":"main","tip":"77c0…"}
{"type":"strike","attempt":"a41","why":"dispute x3 upheld","check":"main@4"}
{"type":"expose","member":"bo","item":412,"via":"hook"}
{"type":"assign","unit":["cell","blue",412],"arm":"held","p":0.5,"by":"publisher","key":"…"}
{"type":"call","member":"ada","model":"…","in":0,"cached":0,"out":0,"usd":0,"ms":0,"throttled_ms":0}
{"type":"touch","who":"operator","what":"…"}
```

`parents` is computed by the server as the nearest ancestor attempts. Standing states are `open`, `passed` and
`settled`; `settled` needs the sealed regrade (for a score unit) or settled `needs` (for a pass unit).

**Design.** One folder, built into one git tree whose hash names the architecture.

```
designs/discovery4/
  design.toml
  how-we-work.md
  skills/
  programs/conference.py
  bin/take                    commands the agents get
```

```toml
uses = ["std"]                                   # one merge rule: lists concatenate, later scalar wins

[[cell]]
name   = "red"
seats  = ["claude-code:claude-haiku-5-5=2"]
view   = "cell"                                  # all | cell | own
line   = false
budget = {usd = 6, checks = 20}

[[cell]]
name   = "blue"
seats  = ["codex:gpt-6.1-sol=2"]
view   = "cell"

[topics]                                         # who reads and appends what; built into capability lists
"chat/general" = {read = "all", append = "all"}
"chat/{cell}"  = {read = "cell", append = "cell"}

[judge]
line    = "main"
says    = "score"
publish = "passed"                               # which attempts other cells may fetch, and when: a program can override

[program.conference]
run   = "programs/conference.py"
caps  = ["read log/stand", "append log/chat/general"]
every = "30m"
```

A solo agent is one cell with one seat and no programs. An isolated team is a design with no shared topic.
`swarmory run --dry` prints the built who-reads-what table.

**Run condition and result row.** From `instrument`, unchanged in substance.

```json
{"mission":"kernel@3f2a1c9","board":"sha256:…","design":"tree:9c1e…","budget":{"usd":15,"minutes":60,"checks":200},"kernel":3}
```

```json
{"run":"r-8c1e","cid":"a41f09c2d7e3","replicate":4,"block":"2026-W48",
 "outcome":{"sealed":0,"sd":0,"k":3,"gate":0,"gap":0,"norm":0,"units_settled":0},
 "cost":{"usd":0,"tokens":0,"minutes":0,"checks":0,"idle_minutes":0,"throttled_minutes":0},
 "vs_solo":{"k":4,"expected_best":0,"delta":0,"lo":0,"hi":0},
 "flags":{"touched":false,"sealed":true,"isolation":"sandbox","struck":0}}
```

Values are placeholders for the shape. No result exists.

### 3.3 The kernel and userspace line

The test, from `instrument`: a part is kernel if two runs that differed in it could not be compared.

| Kernel | Holds | Source design |
|---|---|---|
| Log | `append(topic, expect)`, `read(after, topics, wait)` filtered by capability; kernel-stamped authorship; `expose` on delivery | kernel, instrument |
| Store | One bare repo, views by per-request `hideRefs`, `refs/attempts/*`, lines | kernel, harness |
| Boxes | Seats (start, restart, fresh from a commit; classified turn ends; backoff). Tasks (a command on a tree in a clean box as another uid, no token, no network; attested exit; cached by tree hash; booted from a mission snapshot) | harness, kernel |
| Judge | Tiers, unit standing, landing with server-side merge, sealed regrade, strike and check versions, labels | claims, instrument, discovery |
| Meter | The gateway: one ledger row per call, a budget tree on four axes, a queue so a provider limit is a slow call | harness, instrument |
| Tokens | Capability lists, attenuation on spawn, `assign` | kernel, instrument |

| Userspace, in the design tree | Was |
|---|---|
| Chat, DMs, group channels | topics and a capability table |
| `board.py`: `next`, `take` leases, proposing units | the issue board |
| `publisher.py`: which attempts reach which cells and when | embargo, hidden attempts, delayed delivery |
| `trigger.py`, `reporter` | `[[trigger]]`, `[[page]]`, the reporter pattern |
| `dispute.py`: runs a case as a task on the reference and the attempt, then calls `strike` | not built today |
| `copies.py`, `race.py`: allocators that start and stop cells | not built today |
| Drivers: a dict and two functions per coding agent | the `Harness` protocol and five classes |

| Client, over exports | Was |
|---|---|
| `measures.py`, `stats.py` (`best_of_k`, `bootstrap`, `iqm`, `p_improve`, `effect`) | `tools/compare.py`, `tools/report.py` |
| `ask`: the experiment launcher over the run store | not built today |
| `table`: findings recomputed per cell (mission kind, model tier) | hand-kept `references/research.md` |
| `sim`: the fake driver, a clock object, adversarial policies | `tests/fake_harness.py` |
| The viewer: one static page that reads the export layout, live or ended, with "as seen by" | server-rendered endpoints |

Size, by adding `kernel`'s estimate (about 1,300 without gate or gateway) to `claims`' judge pieces and `harness`'
gateway and task estimates: roughly 2,500 to 3,000 lines of kernel against 6,875 Python lines in `swarmory/` today.
This is arithmetic on other designs' estimates, not a count.

### 3.4 What each party writes

| Who | Writes | Runs |
|---|---|---|
| Mission author | `BRIEF.md`, `mission.toml`, `try.sh`, `gate/`, `sealed/` | `swarmory harden MISSION`, then `swarmory calibrate MISSION --model M` |
| Researcher, for one run | nothing, or a design folder | `swarmory run MISSION --design D --budget …` and `--copies N` |
| Researcher, for a question | `experiments/x.toml` (as in `instrument` section 7) | `swarmory sim`, then `swarmory ask experiments/x.toml --go`, then `swarmory table` |
| Agent in a run | commits; optional `--expect`, `--note` | `swarmory` (what changed, queue, budget), `try`, `submit [UNIT]`, `send`, `read`, `wait`, plus the design's `bin/` |
| Agent as researcher | the same design and experiment files | the same commands with `--json`; later, a lab mission whose gate is an experiment on dev missions and whose sealed tier is held missions |

`calibrate` records check noise, a solo pool of about 20 runs, headroom and the smallest detectable effect
(`instrument` section 5). `run` never requires it. The card for an uncalibrated mission says "no reference".

The card every run prints, from `instrument`:

```
r-8c1e  kernel  discovery4  cid a41f09c2d7e3  replicate 4  board 7f3c
sealed   <mean> ± <sd> over 3 grades      gate <g>   gap <d>      units 1/1 settled
cost     $<usd>  <tokens> tokens  <min> min  <n> checks  (<idle> idle, <thr> throttled)
vs solo  best of <k> at equal dollars: <delta> [<lo>, <hi>]
flags    sealed · untouched · sandbox · 0 struck
```

### 3.5 Deleted from today

| Deleted | Replaced by |
|---|---|
| Patterns, `swarm.toml`, `team.toml`, `with_patterns`, `--pattern`, `--team` variants beyond a shorthand | `design.toml` and one merge rule |
| `control_plane/swarm.py`; channels, private channels, mentions, issues and pages in `team.py` | topics, the capability table, `board.py`, `trigger.py` |
| `record` events, `Jobs.records`, `baseline`, `threshold` | `attempt`, `verdict`, `stand`; `margin` on a unit |
| "Builds on main, else pull and resubmit" | score any commit; server-side merge onto a line |
| The generated pre-receive hook and `swarmory-refs.json` | views |
| The check under `frozen` paths in the agents' repo | `gate/` and `sealed/` on the server; `frozen` stays for statements |
| `worker/job.py` and `worker/check.py` as two things; `--jobs` as a feature | one task shape. A Harbor eval is a task. Three designs flag this as needing a closer read of `harbor.py` first. |
| The `Harness` protocol and classes; `antigravity`, `deep_agents` | driver dicts; the two return as data when a run needs them |
| The proxy inside server request threads; relaying a 429 to the harness; `set_aside` after two failures | the gateway's queue; `classify` |
| The 240-second idle wake | addressed wakes only |
| Mid-run writes to `config.json`; `swarmory gate --threshold` during a run | `touch` events |
| `--hours` and `--budget` as loose flags; agent-minutes as a unit | the budget in the condition; four axes |
| `--credit` as a measure | lineage computed from git |
| `tools/compare.py`, `tools/report.py` | `measures.py`, `stats.py` |
| The Nov 25 five-hook extension design (not built) | programs with capabilities |
| `verbs.py` and `mcp.py` generation | a short kernel verb table and `bin/` files. Keep MCP only if a driver has no shell. |

### 3.6 Taken from each design, and cut from each

| Design | Kept | Cut |
|---|---|---|
| instrument | The membership test, condition hash, result row, calibration, `assign`, findings table, `touched` | Sandbox-snapshot forks; `hold` and `release` as kernel calls; `factors` declarations; in-process mechanisms |
| experience | Export layout written live; the viewer reads files; "as seen by"; `try` before spend; one registered contrast | The public results repo, keepers, `publish`, `reproduce`, the `ask` assistant, judged measures, issues as units |
| institution | The more-samples arm; staleness by model id on findings; nothing but judge output crosses runs; removal as a first-class change | The org, proposals, staged trials, archive sampler, `KNOWN.md`, debrief episodes. All can be client programs later. |
| discovery | Score any commit; the archive; per-cell budgets and check quotas; `p` on every allocation; verifier versions; `challenge` | No-main as the default; `race` as the default; digests and direction labels; the public arena |
| claims | Units with `says`, `paths`, `frozen`, `needs`; `UNIT` lines growing children; `passed` then `settled`; strike with recheck; the trusted-surface page | The seven-kind credit fold, the circuit breaker, the audit queue, readability claims, the sampled ratchet until a mission needs it |
| kernel | Capabilities, attested task exits, the boot tree as the freeze, fold-then-act, topics for chat | The gate and gateway in userspace; `agent.py` as a swappable program; no `config.json` |
| harness | Drivers as data, `classify`, the gateway queue, turn admission, task stages, tree-hash cache, mission snapshot, landing queue, three simulation tiers, the `loop` driver as a control | Log shards, several gateways, parking, budget leases, gateway message injection |

## 4. The five strongest objections

### 4.1 Teams may not beat solo, so the system studies an effect that is not there

The designs cite a median team gain near 13% that shrinks with stronger models (2611.09798), and compute-matched
baselines erasing most gains on reasoning tasks (2611.17610). `claims` adds that a unit graph may mostly help one
long-running agent keep state.

Survives, with a change of emphasis. Nothing in the kernel assumes a team. A solo agent on a mission with units and a
sealed tier is the base case, and `--copies N` (isolated cells, best by gate, regraded on sealed) is the method the
designs say the 2611.09798 paper actually used. If teams lose, the solo pool and `copies` are the product and the
card says so on every run. The change: build step 3 puts that comparison before any communication mechanism is
built.

### 4.2 A judge with units in the kernel fixes the answer to a research question

`claims` risk 13: markets, pure chat swarms and free-form organisations fit only as policies over units. `kernel`
argues the verifier's policy should be a file.

Survives, narrowed. The judge's kernel part is the unit table, standing, the landing rule and the tiers. Leases,
ordering, who proposes and who sees what are outside it. A design that wants another verifier can run tasks through
the attested `check` call and keep its own standing on its own topics, but its result row is then computed from the
mission's own sealed tier like any other, so it stays comparable. What is given up: work with no executable check.
That is stated on the first page of the README, not hidden.

### 4.3 Processes with capabilities are heavier than `extend(run)` and lose synchronous control

A mechanism cannot refuse a submission in-line, cannot transform delivery in flight, and each one is a process that
replays the log at start. `kernel` lists all three as risks. It is also further from pi's in-process model the owner
admires.

Partly survives; decided by the spike in 2B. The uses of synchronous refusal in the Nov 25 design (quota, forecast,
maverick, branch rule) each map to a budget axis, a judge option or a view. Delay and filtering map to a relay
program plus a capability. If the spike finds a mechanism that cannot be written this way, the change is one `admit`
call. If the process count hurts local runs, programs marked `host` run as threads of one userspace runner; they
still hold tokens and still go through syscalls.

### 4.4 The measurement and authoring cost exceeds what a personal project can pay

Design-against-design contrasts need 10 to 20 repeats per arm per mission (`instrument`, `institution`, citing
measurement.md). `experience` repeats red-team arithmetic of low thousands of dollars for one pass of a 2-mission,
4-arm plan. Each mission needs three tiers, a hack probe and a 20-run pool.

Survives only by ordering and by refusing a grid. What limits the cost: one shared solo pool per mission and model;
small models for sample size with one frontier confirm; within-run `assign` on units of work, which gives many
measurements per run; the tree-hash cache; simulation tiers 0 and 1 before any real budget. What changes: the first
four build steps are useful with no experiment at all, a mission with one tier still runs, and the findings table
starts as the notes' external results marked "external, not reproduced here". The design does not promise a filled
table.

### 4.5 This replaces about 7,000 working, red-team-audited lines

The gate's seed pinning, the `.gitattributes` freeze (commits 70b73c3, d4730d9) and the process sweep (07b9295) are
recent fixes. `kernel` names the rewrite as a risk and `claims` notes that estimates of unwritten code are usually
low.

Survives by sequencing. Steps 1 to 4 below are additive on today's code. The audited check worker moves into the task
runner unchanged. The topics-and-capabilities cut is step 7, after the measurement pieces have paid for themselves,
and it is proved by the adversarial simulation before any real run. Each fix in the git log since the audits becomes
one assertion in that simulation. If step 7 slips, steps 1 to 6 still stand as a better swarmory.

## 5. Build order

Each step ends in a real check or run. Steps 1 and 2 are days of work on today's code and need no rewrite.

| # | Build | Ends in | Size |
|---|---|---|---|
| 1 | The `attempt` and `verdict` events with `spent`, replacing `record`. `gate/` and `sealed/` kept off the agents' repo and overlaid in the check worker. Sealed regrade of the nominated commit k times after the run. The result row, `stats.py`, the card. | Result rows recomputed from the existing golf exports. One golf run on Modal that prints a card with gate, sealed, gap and four cost axes. | days |
| 2 | The `fake` driver, a clock object, `swarmory sim` with `climber`, `herder`, `hacker`, `flaky` policies. Score any commit; pin `refs/attempts/*`; land by `git merge-tree` on the server instead of bouncing. | A simulation at 10 and 100 scripted agents with the hacker present: no line moves without a clean check, no frozen path changes. The thresholds in `harness` section 2 replaced by measured numbers. A real 4-agent golf run: bounces per landing before and after. | days |
| 3 | `calibrate`, the run store keyed by condition hash, `--copies N`. Two missions written after the model cutoff: one search, one build. `harden` as a short run against the gate. | A pool of about 20 solo runs on a small model, which is also the A/A noise floor. The first comparison: one flat team and `copies` against best-of-k solo at equal dollars. | 1 to 2 weeks |
| 4 | Units: `UNIT` lines, standing, `pass` landing, `paths` and `frozen`, `board.py` with `next` and `take`. Delete the issue board. | The build mission with 4 agents, owned paths against one shared tree, against solo. A toy Lean mission with every unit landed. | 1 to 2 weeks |
| 5 | The gateway as its own process with a queue and `classify`; drivers as data; the mission snapshot; the tree-hash cache; the budget tree. | Simulation with a 20% 429 rate and zero failed sessions. One real run on the subscription with key fallback in which a forced limit loses no conversation. Check latency before and after on a mission with a real build. | 2 weeks |
| 6 | Nothing new. Spend the budget on one hard problem: a Lean formalization with 50 or more units, over days, with boxes rotated. | A root unit settled, or a report of exactly which units stayed open and why. This is the result the brief asks for, and it tests steps 1 to 5 under load. | a run |
| 7 | The kernel cut: topics, tokens and capabilities, views by `hideRefs`, programs from the design tree, `design.toml` with one merge rule. Move chat, groups, triggers and pages out. Delete `swarm.py`, patterns and most of `team.py`. Run the hooks-or-programs spike first. | Simulation: the hacker cannot read a hidden topic, fetch a hidden ref by name or by id, or reach a hidden commit by pushing a ref at its sha. The existing discovery golf run behaves as before under the new tree. | 3 weeks |
| 8 | `ask`, `assign`, `publisher.py`, the findings table, "as seen by" in the viewer. | The first registered experiment on communication: attempts published to other cells at once against held for 30 minutes at p = 0.5, with a within-run effect column and a between-run contrast. | 2 weeks |
| 9 | Boards across runs, `dispute.py`, strike and recheck, check versions. | A planted-hole mission: the hole is found, struck, and does not reach the next run's board. The inheritance experiment: a run from a prior board against a cold run at equal total spend. | 2 weeks |
| 10 | A lab mission: the repo is `designs/`, the gate is an experiment on dev missions with a small model, the sealed tier is held missions. | One agent-proposed design that the instrument confirms or refutes on held missions, against the more-samples arm. | open |

Steps 8 to 10 are not started until step 3's comparison and step 6's run have been read.

## 6. What I am least sure of

| Item | Why |
|---|---|
| Programs over hooks | The argument is strong on paper and untested. The two-day spike is cheap; run it before step 7, not during. |
| The board as a snapshot | It keeps runs replicable, but a multi-week run on one problem is then one very long run or a chain of runs, and I have not designed how seats carry over a chain beyond "fresh sessions from the line". |
| `says` | How much the gate tells an agent decides both cheating and progress. No design knows the setting. |
| Hidden refs in one repo | Two designs disagree on what git guarantees. If the key test fails, per-cell repos cost more disk and a federated fetch. |
| Kernel size | My figure adds other designs' estimates. The streaming gateway and git smart HTTP are where today's lines went. |
| Local runs | Nothing is hidden from an agent running as the user. Every result that depends on a hidden tier or a view needs the sandbox backend. This makes the cheap path the unsound one. |

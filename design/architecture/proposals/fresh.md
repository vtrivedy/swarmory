# Proposal: fresh synthesis

**Goal.** The owner asked to compare the tournament decision (proto/unified plus twelve grafts) with legion and
msgboard, keep swarmory's unique goals in view, and decide what to build. This file is one architect's answer under
the stance "fresh synthesis": the best idea on each dimension from all four systems and from the tournament's new
avenues, kept small.

**Thesis.** Build one fsynced log of typed facts with two memoized effects, `turn` and `check`. Everything a
researcher varies is a pure rule over that log at three named points (`sees`, `wakes`, `admits`). A mission is data
that one judge scores in its own process. Real agents come back by porting main's harness drivers and gateway onto
that kernel, outside the core.

## Evidence marks

**read** means I opened the lines this session. **ran** means I executed it (`wc -l` only; no test, model, key or
deploy). **inferred** is a conclusion from read code. **C1 to C6** means the claim rests on comparator file N in
`SP/compare/compare/`, which cites the source line. I did not reopen that source.

| Prefix | Path |
|---|---|
| `U/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-8/` (proto/unified) |
| `WB/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-11/` (wildcard-b) |
| `main:` | swarmory `main`, read with `git show main:<path>` |
| `D` | `SP/protos/DECISION.md` (read in full, without line numbers; line cites are the comparators', section cites are mine) |
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |

Sizes I measured (ran `wc -l`): unified's kernel is 833 lines in seven files (`__main__` 130, `caps` 31, `judge` 246,
`log` 60, `meter` 39, `run` 207, `store` 120). Its `lab.py` is 164, `client.py` 106, `cli.py` 75.

## What the fresh stance changes against "unified plus twelve grafts"

| # | Change | Taken from | Why (goal) |
|---|---|---|---|
| 1 | The log's write contract is whole: body hash on every key, fsync before acknowledge, `flock`, tail-only repair | msgboard (C1, C4), main `team.py:51-71` (C1) | Goal 6. Unified flushes and never fsyncs, and rewrites the file at open (`U/swarmory/kernel/log.py:26,44-45`, read) |
| 2 | Two memoized effects, `turn` and `check`, are the only places the outside world enters the log | Design-as-program avenue (`D`, "New avenues", read), graft 5 | Goals 1 and 6. A turn is the unit that fits both real harnesses (main runs one headless session per turn, C2) and memoization |
| 3 | Three rule points with fixed commutative composition, in place of one (`deliver_at`) | graft 4, legion's wake rule and comms budget (C1) | Goal 1 lists five axes. Visibility alone covers two. Triggers and budgets need `wakes` and `admits` |
| 4 | Missions are data. The judge holds cases and a closed metric and compares in its own process | "One judge, missions as data" avenue (`D:120`, C3), legion's typed result (C3) | Goal 2. Unified scrapes the last `SCORE` line of the check's combined output (`U/swarmory/kernel/judge.py:26,194-196`, read). Golf is sound only because its own `gate.py` compares in its process (`U/missions/golf/private/gate.py:45-56`, read) |
| 5 | Within-run randomization is a kernel service, `s.arm(unit, p)`, logged with its propensity | instrument `assign`, discovery (`D`, "Other avenues", read) | Goal 1. It is the estimator if n of 20 per arm is unaffordable (`D`, "Open decisions", read) |
| 6 | Islands are a design, not a core choice. A group owns a line. The path fold is the one landing rule on every line | discovery islands, claims path fold (`D:80`, C2) | Goal 5. Unified already folds N lines (`U/swarmory/kernel/run.py:73-77`, read) |
| 7 | Harness drivers, turn loop, gateway and Modal backend are named build steps | main (C2, C5, C6) | Goals 3 and 4. The decision's nine steps add none of them (`D:141-149`, C6) |
| 8 | The agent's guide is generated from the verbs and rules a design enables, and hashed into the condition | legion, msgboard (C2, C6) | Goals 1 and 4. A hand-written prompt is an unhashed design shared by every run |
| 9 | One read structure. `sees` governs facts and the refs they carry. The capability table shrinks to a verb list per role | open decision at `D:180` (C1) | Goal 5. Untested (inferred) |
| 10 | Dispute, `spawn`, mechanism programs, `/call`, `EPOCH`, the second ledger, mutable `config.json` and the issue board leave | C1 to C5, `D:101,104` (C3, C2) | Goal 5 |

## Data shapes

Named before any component, because every component is a function of them.

**Fact.** The only record. One JSON line in `log.jsonl`.

```
Fact = {
  seq:  int        # global order, stamped by the kernel, never reused
  tick: int        # logical time: count of sys.turn.end facts before this one
  at:   float      # wall time, recorded, never read by a rule, excluded from digests
  by:   str        # stamped from the token, never from the body
  kind: str        # closed set, namespaced: sys.* judge.* meter.* (kernel only), a.* (agents), op.* (operator)
  key:  str        # idempotency key, scoped (by, kind, key)
  hash: str        # sha256 of the normalized body; the same key with another hash is refused
  on:   int|null   # seq of the fact that caused this one
  to:   str|null   # a seat, a group or "all"; agent kinds only
  body: {...}      # closed schema per kind, unknown field refused
}
```

Kinds, complete for the first build:

| Namespace | Kinds | Written by |
|---|---|---|
| `sys.` | `boot`, `seat`, `session`, `turn.start`, `turn.shown`, `turn.end`, `wake`, `assign`, `end` | kernel |
| `judge.` | `attempt`, `verdict`, `sealed` | judge |
| `meter.` | `charge`, `pause` | gateway, judge |
| `a.` | `post`, `take`, `submit`, `note` | agents |
| `op.` | `steer`, `stop` | operator |

**Verdict.** A tagged union, one per attempt, never "accepted" (C3).

```
Verdict = refused(why: RefusalKind, text)
        | scored(score, landed: bool, unlanded_paths: [str])
        | unscored(why)                       # check timed out or died; never reads as a low score
RefusalKind = unreadable | outside_paths | needs_unmet | already_passed | no_checks_left | stale_token | not_held
```

**Mission.** A folder of data. The author writes no executable grader.

```
mission/
  BRIEF.md
  seed/                             # the starting tree
  mission.toml                      # [[target]] id, paths, needs, metric, better, delta, runner, seconds
  cases/<target>.jsonl              # {"call": "roman", "args": [14], "want": "XIV"}   tier: try (agents may read)
  private/<target>.gate.jsonl       # tier: gate, held by the judge
  private/<target>.holdout.jsonl    # tier: sealed, graded k times after the run
```

`metric` is one of `pass` (every case passes), `bytes` (size of the target's paths in the git tree, cases must
pass) or `fraction` (share of cases passed). `runner` is one of `python-call` or `stdio`. A third runner, `command`,
is the escape hatch for a mission that cannot be stated as cases, including a Harbor task's `tests/`. It runs in the
judge's box, returns one typed value on a file descriptor the candidate does not hold, and sets `flags.gate =
"custom"` on the row.

**Design.** A folder. `design.toml` is data with a strict schema. `rules.py` is optional code.

```
design.toml: [[group]] name, line, budget      [[seat]] name, group, count, harness, model, verbs
             [params] ...                      rules = ["embargo", "quota"]   hooks = true
rules.py:    pure functions registered at sees / wakes / admits
```

**Experiment.** One file: question, mission, arms (each a design plus overrides), replicates and a primary contrast,
as in `U/experiments/team-vs-solo.toml` (read). An optional `[assign]` table turns on within-run randomization.

**Charge.** `{seat, call, model, in, cached, written, out, usd|null, ms, incomplete}`, written by the gateway from
the provider's reply (C5). Unified's meter prices `in` and `out` only (`U/swarmory/kernel/meter.py:25-29`, read).

**Row.** One per run, a pure function of the run folder, the same columns for every run.

```
Row = {cid, arm, replicate, seed,
       outcome:  {gate, sealed, gap},
       cost:     {tokens, usd|null, checks, turns, minutes},
       comms:    {posts, response_ticks_median|null, unanswered, graph},
       refusals: {<RefusalKind>: n},
       flags:    {boxed, gate, steered, dirty, cost_unknown, sessions_restarted, sealed_sd_high}}
```

A null cell or a raised flag keeps the row out of `versus`. Unknown is null, never zero (C6).

## Components

The core rule is kept from unified (`D`, "The base", read): a part is core if two arms that differ in it could not be
compared, or if an agent could game the run through it.

### Core (target 900 lines, the tournament's cap at `D:71`, C4)

| Component | Role | Source | Est. lines |
|---|---|---|---|
| `log.py` | Fact append with `(by, kind, key)` plus body hash, fsync before notify, `flock` on the run folder, tail-only repair, per-seat wake | unified `log.py` (60, read) + msgboard's contract + main's repair | 95 |
| `door.py` | The one boundary. Closed verb and kind schema, namespace grammar, path match by component, strict parse of mission, design and experiment, 404 for anything a seat may not see | new (graft 8; legion `extra="forbid"`; msgboard's key regex, path rule and 404) | 120 |
| `sight.py` | `sees`, `wakes`, `admits` with their composition, per-seat inbox heap, `s.arm`, `turn.start` and `turn.shown` facts | wildcard-b `WB/sight/kernel.py:78-110` (read) + new | 100 |
| `judge.py` | Attempt to Verdict. Path fold as the landing rule. Cases and closed metrics compared in the judge's process. Sealed tier. `unscored` | unified `judge.py` (246, read) minus dispute, `tips` and the `SCORE` regex; claims fold | 220 |
| `box.py` | One seam with four verbs: start, list live, stop, check. Used for seats and for candidates | main `backends/base.py` (C4, C5) | 50 |
| `store.py` | Git store, one view repo per seat filled by the kernel | unified `store.py` (120, ran `wc`) + graft 9 | 120 |
| `meter.py` | Four token kinds, budget tree (run, group, seat), refuse before the call, null cost | unified `meter.py` (39, read) + main's `USED` (C5) | 55 |
| `kernel.py` | Fold, tokens as HMAC(name, start n), `next(seat)`, supervise and re-adopt, end | unified `run.py` (207, read) minus `spawn` | 140 |
| **Core total** | | | **900** |

### Trusted, outside the line count

These hold secrets or produce cost, so an agent must not influence them. They are ports, not new designs.

| Component | Role | Source | Est. lines |
|---|---|---|---|
| `gateway.py` | Anthropic route first. Keys and the subscription login stay here. Writes one `meter.charge` per call, keyed by call id | main `proxy.py` (434 lines, C5) | 250 |
| `backends/local.py`, `backends/modal.py` | Box backends. Modal sandboxes tagged and time-limited | main (modal 198 lines, C5) | 400 |

### Outside the core (a researcher or the owner edits these freely)

| Component | Role | Source | Est. lines |
|---|---|---|---|
| `harness/` | Five drivers plus `Command` | main (838 lines, C2; protocol at `main:swarmory/harness/base.py:36-73`, read) | 840 |
| `worker.py` | Turn loop: block in `next`, run one headless session, report `turn.end` | main `worker/agent.py` (C2) | 250 |
| `guide.py` | Agent guide generated from the seat's verbs, the enabled rules' docstrings and the mission's targets | new (legion `instructions.py`, msgboard `guide.py`, C2) | 60 |
| `lab.py` | `cid`, `prepare`, `row`, `versus`, `calibrate`, `ask` that resumes, `status` verdict, comms columns | unified `lab.py` (164, read) + instrument + msgboard's measures + legion's verdict | 300 |
| `rules/` | Library: embargo, quota, digest, knockout, peer-note, islands. 6 to 35 lines each | wildcard-b, discovery, claims (`D:63-67`, C4) | 150 |
| `cli.py` | One verb table for operator, agents and `--help` | unified `cli.py` (75, ran `wc`) | 150 |
| `view.html` | Reads a run folder. Adds "as seen by SEAT" | main (2,121 lines, C6) | port |
| `attacks/` | Every landed attack as a fixture with its control | tournament testers (`D`, "Scripted experiments", read) | fixtures |
| `skills/swarmory/SKILL.md` | Rewritten for the new verbs | main | docs |

## One run, end to end

```
 experiment.toml --ask--> lab.prepare --> run folder {boot.json, mission/, design/, log.jsonl, store.git}
                                              |
                              kernel (one writer, flock) -- folds log --> state
            +----------------------+----------+-----------+-----------------------+
        door.py                 sight.py                judge.py               meter.py
   parse every request     sees / wakes / admits     attempt -> verdict        budgets
            ^                      |                      ^   |                   ^
            | a.post a.take        | next(seat)           |   | cases over stdin  | meter.charge
            | a.submit             v                      |   v                   |
   seat box: worker -> harness session (one per turn) ----+ candidate box      gateway -> provider
            (Claude Code, Codex, pi, Deep Agents, Command)   (no net, no private/)   (keys, subscription)
```

| Step | What happens | Facts written |
|---|---|---|
| 1. Mission in | `lab.prepare` parses mission, design and experiment strictly, copies them into the run folder, and writes `boot.json` with `cid`, seed, kernel git sha, dirty bit, pinned price rows and the guide hash | none yet |
| 2. Boot | The kernel takes the folder lock, repairs a torn tail and folds the log. On a first start it writes boot and seats and submits the seed as the first attempt on each line | `sys.boot`, `sys.seat`, `judge.attempt` |
| 3. Seats start | The box backend starts one worker per seat with a scrubbed environment. A provider key in a box environment is a launch refusal | `sys.session {started}` |
| 4. Turn | The worker blocks in `next(seat)`. The kernel answers when `wakes` says so, with the guide, the brief and every fact `sees` has released to that seat, each with its reason. The worker runs one headless harness session | `sys.wake`, `sys.turn.start {n, upto, shown}` |
| 5. Acts | The agent calls the CLI. `door` parses, and `admits` may refuse with a closed kind and a text for the model. Model calls go through the gateway, which checks the budget first. A mid-turn hook delivery is logged | `a.post`, `a.take`, `a.submit`, `meter.charge`, `sys.turn.shown` |
| 6. Judge | A submit becomes an attempt. The judge folds the attempt's target paths onto the line, measures size from the git tree, starts the candidate in a fresh box, sends cases over stdin, compares answers in its own process and writes one verdict | `judge.attempt`, `judge.verdict`, `meter.charge {checks: 1}` |
| 7. Turn ends | The worker reports the session's end. The tick advances. Facts whose `sees` tick has come are pushed to seats, and `wakes` is asked again | `sys.turn.end` |
| 8. End | A budget on the cost vector runs out, every seat is done, or the wall deadline or the operator appends a stop. The judge grades each line's standing tree on the sealed holdout k times | `op.stop` or `sys.end`, `judge.sealed` |
| 9. Rows out | `lab.row(folder)` folds the log into one Row. `ask` reports arms with `versus`: team against expected best-of-k solo at equal spend (`U/swarmory/lab.py:113-128`, read) | none |

Restart. The kernel folds the log again. Workers outlive the kernel and are found by pid file and start time, as on
main (C4). A turn with a `turn.start` and no `turn.end` is resumed in the same harness conversation, never re-run. A
check with an attempt and no verdict is run again. That is safe because a check has no effect until its verdict is
appended under its key (`U/swarmory/kernel/judge.py:106-108`, read). Wall time may write a fact, such as a deadline
stop. No rule reads it.

## Extension surface

A researcher writes pure functions in `design/rules.py`. There are three points. The composition at each point is
fixed and commutative, so rule order cannot change a run (the tournament rejected order-dependent composition,
`D:98-99`, C1).

| Point | Signature | Composition | Design axis |
|---|---|---|---|
| `sees` | `(fact, seat, s) -> tick or None` | max; any `None` wins | visibility, communication, specialization |
| `wakes` | `(seat, pending, s) -> bool` | all must agree | triggers |
| `admits` | `(act, seat, s) -> None or Refusal(kind, text)` | any refusal refuses; the smallest kind is reported | allocation, budgets |

`s` is a read-only view of the folded state: `s.tick`, `s.params`, `s.group(seat)`, `s.owner(fact)` (the seat whose
act caused it, found by walking `on`), `s.count(kind, by)` and `s.arm(unit, p)`. `s.arm` is the within-run
randomizer. It is a seeded draw from `(run seed, unit)`, so it is pure. The kernel records each distinct draw as a
`sys.assign` fact with its propensity.

Worked example, embargo. A record from another group reaches a seat at the next conference.

```python
# designs/embargo/rules.py
from swarmory.rules import sees

@sees
def embargo(fact, seat, s):
    """A record from another group arrives at the next conference."""
    if fact.kind != "judge.verdict" or s.group(s.owner(fact)) == s.group(seat):
        return fact.tick
    every = s.params["every"]
    return (fact.tick // every + 1 + s.params.get("delay", 0)) * every
```

```toml
# designs/embargo/design.toml
rules = ["embargo"]

[params]
every = 3
delay = 2

[[group]]
name = "red"
line = "red"

[[group]]
name = "blue"
line = "blue"

[[seat]]
name = "red"
group = "red"
count = 2
harness = "claude_code"

[[seat]]
name = "blue"
group = "blue"
count = 2
harness = "claude_code"
```

The rule is 6 lines. Unified's embargo is a long-lived program that holds a token and nine capabilities
(`U/designs/embargo/design.toml:35-40`, read). The same design file gives islands, because each group has its own
line. Two more rules show the other points:

```python
@sees
def knockout(fact, seat, s):   # within-run randomization: drop a share of deliveries, logged with propensity
    return None if s.arm(("deliver", fact.seq, seat), p=s.params["drop"]) else fact.tick

@admits
def quota(act, seat, s):       # legion's comms budget, enforced at the door on every backend
    if act.kind == "a.post" and s.count("a.post", by=seat) >= s.params["max_posts"]:
        return Refusal("post_budget", "You have used your posts. Submit or wait.")
```

`swarmory new NAME` scaffolds a rule file. `swarmory try` runs it with scripted agents at zero spend. It exits
nonzero if the rule never fired, replay differs, a hidden fact leaked, or permuting the rule list changes the log
(graft 12). `try` with no arguments runs a bundled mission and design (msgboard's `demo`, C6).

The program form of a design (`D`, "New avenues") is not in the core. The two memoized effects are what it needs, so
step 9 tests it as one non-core file. Rules are the measured form, at 20 to 34 lines per mechanism (`D`, "The
base", read).

## Build steps

Each step ends in a check that must pass before the next starts. Steps 0 to 5 and 7 spend nothing.

| # | Step | Check |
|---|---|---|
| 0 | Subtract on a branch from `proto/unified`: `Judge.tips`, `spawn` and `within`, the `private/` copy (`judge.py:175-177`), `challenge`, the embargo program, `/call`, `EPOCH`, the unused `modal` extra. Set `getanyfile=false` | The e2e tests pass. Core lines fall below 833. The 264 B holdout reader fails |
| 1 | Log contract: body hash, key scope `(by, kind, key)`, fsync before notify, `flock`, tail-only repair | A reused key with new arguments is refused. Seeded SIGKILL and SIGINT sweep under load: every acknowledged fact is stored, no `seq` is reused, the digest is clean. A second kernel on the folder exits with a named refusal |
| 2 | Door: closed kinds and verbs, namespace grammar, strict mission, design and experiment parse, path match by component, overlapping targets refused | Harness `inject`, `desk.note`, `..` paths, `units/f1.py.x` and a misspelt design table are each refused, and the run continues |
| 3 | Judge as data: cases plus closed metric, compare in the judge's process, path fold, `unscored`, candidate through the box seam. Restate golf and build as data. Commit `attacks/` | Golf and build as data give the scores `gate.py` gave on the bench seeds. Each attack lands on the pre-fix code and 0 land after. A killed check reads `unscored` |
| 4 | Sight: tick, `sees`, `wakes`, `admits`, `s.arm`, turn facts, view repos | Embargo is the 6 lines above. B5 from clean at 1 and 4 workers gives identical digests. Permuting the rule list gives byte-identical logs. A five-agent thread replays to the same `sys.wake` facts |
| 5 | Lab: `cid` over mission, design syntax tree, kernel sha, guide hash and price rows. `calibrate`, `ask` that resumes, flags, null cells, comms columns, `status` verdict | The corrupted-grade row is flagged and excluded. A dirty tree is flagged. `ask` on a killed replicate resumes it. B10's planted effect is detected at the rate calibrate predicts |
| 6 | Real agents: port the harness drivers, the turn loop and the gateway's Anthropic route. Generate the guide | No spend: a recorded reply fixture yields a charge with four token kinds. A box with a provider key is refused. A `Command` seat killed mid-turn resumes with no act re-run. Then, with the owner's go, one Claude Code seat on the subscription lands a golf record with gateway-counted tokens |
| 7 | Product shell: `try` with no arguments, viewer on the run folder with "as seen by", skill and README | Fresh clone, one command, exit 0, no key in the environment. An embargoed fact is absent from the embargoed seat's view |
| 8 | Modal backend port and a load report in msgboard's form | Kill the server container mid-run. Sandboxes are found by tag and none starts twice. Needs the owner's OK for Modal compute |
| 9 | Stranger test, then the program-form experiment | A fresh agent writes maverick and reset rules in 35 lines or fewer and its first `try` passes. Program form: lines per mechanism against 20, killed if concurrent seats do not fit |

The first real-model experiment after step 6 is the decision's calibrate run on the subscription (`D:168`, C2).

## Open decisions this proposal takes a position on

| Decision (`D`, "Open decisions") | Position | Status |
|---|---|---|
| View repos or filtered HTTP | View repos, filled when `sees` releases a fact that names a commit | Git cost at 100 agents is unmeasured for this design. Instrument spent 382.7 s in git |
| Line model | Path fold on every line. Islands by giving each group its own line | The fold with shared files is untested |
| One visibility structure or two | One. `sees` for reads, a verb list per role for writes | Inferred |
| Sandbox form | One box seam. Modal first. Local macOS runs stay `boxed: false` and out of claims until the detached-child test picks a local form | Open |
| Dispute | Dropped. Overfitting is the gate minus sealed gap | As the panel ruled |
| Cost unit on a subscription | Gateway-counted tokens in four kinds, list-priced from pinned rows | Subscription signing answers Claude Code only. Other harnesses need keys held by the gateway |

## Risks

1. The core estimate is 900 lines against a cap of about 900, and unified is already 833 before any graft (ran).
   The per-component estimates are not measured.
2. A mission that cannot be stated as cases and a closed metric needs the `command` runner, which puts an
   author-written grader back. Rows from it are flagged, not trusted.
3. `tick` as the count of finished turns is new. With real agents turn length varies, so one tick-based embargo
   covers different wall time in two replicates. Unmeasured.
4. All tournament evidence is from scripted agents. Discovery's B7 divergence (1267 against 1270 events) is
   undiagnosed, and recorded acts depend on it (`D`, last paragraph, read).
5. Main's harness, gateway and Modal code are assumed to work because main is the working product. I ran none of it.
6. No local box on macOS is proven. Until one is, every local record is unboxed.
7. `sees` replacing the read half of the capability table is inferred. No prototype built it.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Foundational Thinking | Named Fact, Verdict, Mission, Design, Charge and Row before any component, and put the log contract first in the build |
| Model the Domain | Verdict and RefusalKind as closed unions. Three rule points as a table with fixed composition, not hooks per mechanism |
| Subtract Before You Add | Step 0 is deletions only. Dispute, spawn, programs, `/call` and `EPOCH` leave before anything lands |
| Boundary Discipline | One `door.py` parses requests and specs. Rules and the fold trust its types. The gateway is the adapter at the provider boundary |
| Make Operations Idempotent | `turn` and `check` are keyed and have no effect until their closing fact is appended, so a restart at any point converges |
| Separate Before Serializing Shared State | A group owns a line and a target owns its paths, so most landings stop being shared writes. The log is the one real shared writer, hence the lock |
| Laziness Protocol | Harness, gateway, Modal backend, viewer and tail repair are ports of main's files, not rewrites |
| Sequence Work into Verifiable Units | Ten steps, each with a check. Spend-free checks come before any model spend |

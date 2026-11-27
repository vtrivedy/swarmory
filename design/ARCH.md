# Swarmory architecture: what we build

**Goal.** The owner asked to compare the tournament's pick (proto/unified plus twelve grafts) with legion and
msgboard, keep swarmory's own goals in view, and decide what to build. This file is that decision, written as the
architecture of record. Three judges ruled. Where they disagreed, the ruling and its reason are in section 1.2.

**Revision 2 (plugin study).** The owner then asked whether everything should be a plugin, as in deepseek-harness.
The answer, from a sketch of both shapes and three judges, is no for the core and yes at the edges. Its nine changes
are folded in below and listed in section 7.1. Full verdict: `design/plugins/VERDICT.md`.

**Revision 3 (plugin verbs), proposed.** Plugins declare their own agent verbs (`acts` with field schemas parsed at
the door, `public`, `needs`). The core keeps `submit` and `push`; `post`, `take` and `note` become the `board`, `lease`
and `notes` plugins. About 40 more core lines, landing at step 3 (door) and step 7 (ports). Section 7.2 and
`design/plugin-acts/PLAN.md` have the contract, the three composition laws and the sketch evidence. The verb lists in
sections 3, 5.2 and 10 still show the revision-2 verbs until this is accepted.

**Where the research lives.** This file sits in `design/` of branch `worktree-swarmory-final`. The `SP/` paths
below were the session scratchpad; their copies are: `SP/compare/` is `design/architecture/`, `SP/protos/` is
`design/tournament/`, `SP/plugin/` is `design/plugins/`, `SP/redesign/` is `design/redesign/`,
`SP/research/` is `design/literature/`. `SP/compare/main-bf8/` and `SP/ext/` (legion, msgboard, deepseek-harness
clones) were not copied; `git archive bf8cbbe` and a fresh clone rebuild them.

## Evidence marks and prefixes

**read** means I opened the lines this session. **ran** means I executed it this session. **inferred** is my
conclusion from read code. **per Cn** means the claim rests on comparator file n, which cites the source. **per
judge n** means a position reported from this workflow's three judge outputs; those outputs were not saved to disk,
so a reader cannot check them. No model, key, token, Modal, Hugging Face or Slurm call was made.

"Swarmory today" means main at `bf8cbbe`, as the brief defines it. That is the tree ported and deleted. Branch
proto/evolve at `a518423` is 17 commits ahead of main and 3 behind (`git rev-list --count`, ran). It adds a pre-receive
gate, a check worker and a Records chart. It is cited only where named.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `U/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-8` (proto/unified) |
| `WB/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-11` (wildcard-b) |
| `main/` | `SP/compare/main-bf8/`, `git archive bf8cbbe swarmory tests` (ran). Swarmory today |
| `E/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/swarm-primitives` at `a518423`, branch proto/evolve, 17 commits ahead of main |
| `M/modal.py` | `SP/compare/main_modal.py`, byte-equal to `main/swarmory/backends/modal.py` (`cmp`, ran), 198 lines |
| `L/` | `SP/ext/legion` at `e04645b` |
| `B/` | `SP/ext/msgboard` at `00a98fe` |
| `D` | `SP/protos/DECISION.md` |
| `P/` | `SP/compare/proposals/`: `tournament.md`, `fresh.md`, `reuse.md`, the three proposals of this round |
| `C1`..`C6` | `SP/compare/compare/1.md` .. `6.md` |

Lines I verified this session, so later sections can cite them without repeating the mark:

| Claim | Evidence |
|---|---|
| Unified returns the stored event for a reused key whatever the new body | `U/swarmory/kernel/log.py:37-38` (read) |
| Unified rewrites the whole log at open, stops at the first bad line, flushes with no fsync, notifies every reader | `U/swarmory/kernel/log.py:20-26,44-47` (read) |
| Unified writes the HMAC secret into the run folder; a box's home is `folder/boxes/<name>` | `U/swarmory/kernel/run.py:43-46,147` (read) |
| Unified's deadline is `time.time()` at each supervise | `U/swarmory/kernel/run.py:179` (read) |
| The condition hash covers mission and design bytes, budget, seconds and `EPOCH` only | `U/swarmory/lab.py:24-30`, `U/swarmory/__init__.py:5` (read) |
| `ask` deletes an unfinished replicate before relaunching | `U/swarmory/lab.py:155` (read) |
| The judge matches paths by bare prefix, reports `cached`, copies `private/` into the candidate folder, takes the last `SCORE` line | `U/swarmory/kernel/judge.py:130,162,166-168,175-177,194-196` (read) |
| The judge memoizes gate checks by tree in memory, so a repeated tree gets an instant verdict | `U/swarmory/kernel/judge.py:164-168,197-198` (read) |
| The judge runs the check in a `mkdtemp` folder under the operator's uid | `U/swarmory/kernel/judge.py:169-182` (read) |
| Golf's size scope is a string prefix, so `BRIEF.mdx` is not counted; proto/evolve's check has the same rule (main has no golf check) | `U/missions/golf/private/gate.py:10,37-38` (read); `E/tests/golf/check.sh:8-10` (read) |
| Build's gate trusts a test process's exit code | `U/missions/build/private/gate.py:7-9` (read) |
| wildcard-b's stall is a program that calls `desk.say`; its embargo is a 9-line pure rule | `WB/mechanisms/stall.py:4-15`, `WB/mechanisms/embargo.py:1-9` (read) |
| wildcard-b stamps a verdict with the attempt's group; `deliver_at` composes rules by max with `None` winning | `WB/sight/judge.py:148`, `WB/sight/kernel.py:78-92` (read) |
| Main's Modal backend lists live sandboxes by tag; the server is one auto-restarted container | `M/modal.py` lines 109-112, 137-145, 169-174 (read) |
| Main tags sandboxes `(run, role, id)`; the timeout is the deadline plus `GRACE`, not a tag; agent sandboxes get `spec.grants` as Modal Secrets | `M/modal.py:53,119,132` (read) |
| Unified's kernel files total 833 lines: log 60, caps 31, store 120, judge 246, meter 39, run 207, `__main__` 130 | `wc -l U/swarmory/kernel/*.py` (ran) |
| wildcard-b's mechanisms: embargo 9, quota 12, stall 16, dispute 21, forecast 14 | `wc -l WB/mechanisms/*.py` (ran) |
| legion ships no license file and no license field | `ls L/` and `grep -i licen L/pyproject.toml` (ran, both empty) |
| msgboard is Apache-2.0 | `B/pyproject.toml:10-11` (read) |

## 1. The decision

### 1.1 In five sentences

1. Build the tournament's base, proto/unified with the twelve grafts, deletions first, because neither legion nor
   msgboard has a gate during the run, a condition identity, a holdout, a replayable log or a mechanism seam, and
   those five things are swarmory's center.
2. The center is one fsynced, locked, keyed log of facts; a judge that runs each candidate in a no-network box and
   compares answers in its own process; four pure researcher hooks (`sees`, `wakes`, `refuse`, `emit`) on a kernel
   tick; and a lab that hashes conditions and compares a team with solo best-of-k at equal spend.
3. Real work comes back by porting main's harness drivers, turn loop, gateway, box backends and viewer onto that
   kernel, with a thin Claude Code slice on the subscription right after the judge step.
4. legion and msgboard contribute 28 ideas, each reimplemented in a few lines (msgboard's commit before acknowledge,
   `flock`, component-boundary path rule, 404, delivery reason, comms measures and kill-under-load test; legion's wake
   rule, comms budget, closed refusals, strict spec, status verdict and provenance), and nothing as code or as a
   dependency. The payload-hash refusal is the tournament's graft 1 (`D:75`); msgboard confirms its shape.
5. Harbor as the box layer and msgboard as the human board are rejected: steering is `op.*` facts through the one verb
   table, and the box seam is a port of main's backends with a fail-closed network rule.

### 1.2 What changes against the tournament proposal, and rulings where the judges split

The "Against" column names what each row changes. Most rows change the tournament proposal of this round
(`P/tournament.md`), not DECISION.md: `D:139-149` has nine build steps and none runs a real agent. Rows that change
DECISION.md or unified say so.

| # | Change | Against | Why | Source |
|---|---|---|---|---|
| 1 | Log contract: payload hash refused on mismatch, fsync before notify (F_FULLFSYNC on macOS, group commit per batch), `flock`, torn-tail truncate in place. `expect` CAS deleted | DECISION graft 1 (`D:75`), which names only the hash; unified `log.py:26,37-38,44-45` | Unified's log faults | msgboard commit-before-ack and `flock` as ideas, main tail repair as port |
| 2 | A fact's `group` is derived at the door from its subject. A verdict takes the attempt's group | `P/tournament.md:88` (the author's group) | The proposal's embargo example leaked verdicts with group `None` | wildcard-b `judge.py:148` |
| 3 | A group's line defaults to its name. When a mechanism declares `separates`, each separated group must own its line, checked at load | `P/tournament.md:19` (refs follow facts over a shared line) | Refs follow facts would carry the other group's commits through a shared tip (inferred) | fresh (islands as a design) |
| 4 | The secret is durable and outside every box. Token = HMAC(secret, seat, session n), session n being the seat's incarnation count. Kernel URL fixed in `boot.json` | `P/tournament.md:174,217-218,374` (secret in memory); unified writes it into the run folder (`U/swarmory/kernel/run.py:43-46`) | An in-memory secret voids every re-adopted box after a restart (`M/modal.py` 169-174) | per judges 1, 2, 3 |
| 5 | Condition hash is identity only. Git sha, dirty bit, harness CLI version, model snapshot and agent-facing code hashes are provenance | `P/tournament.md:23,114` (sha in the hash); `D:84` says AST-hashed conditions only | A sha in the hash orphans every paid replicate on any commit | per judges 1, 2, 3 |
| 6 | Row flags in two tiers, exclude and caveat | `P/tournament.md:120` ("any flag excludes") | It removed every local and command-form row | per judges 1, 2, 3 |
| 7 | `unscored` only for judge-side faults. A candidate timeout or crash is a failed attempt | `P/tournament.md:233-234` (timeout gives `unscored`) | Otherwise an agent can delete its own replicate | per judges 1, 2, 3 |
| 8 | Metrics are the closed set `pass`, `fraction`, `bytes`. `bytes` counts every blob except one component-matched frozen list; symlinks refused | `P/tournament.md:104` (`seconds`, `cases`) | `gate.py:10,37-38` prefix bug; undefined `pass` | per judges 1, 2, 3 |
| 9 | Two mission forms: data (default, the only one with a gate-soundness claim) and command (judge-held tests, per-case results, caveat `gate_custom`, no soundness claim) | `P/tournament.md:108` (a gate program as escape hatch) | Real repos and Harbor imports cannot all be cases | per judges 1, 2, 3 |
| 10 | Clock is a kernel `sys.tick` from a named driver, `wall(period)` or `lockstep`. Driver and period are in the condition | `P/fresh.md:54` (tick = count of turn ends) | A turn-count tick scales with team size and can deadlock | per judges 1, 2, 3 |
| 11 | Real-agent slice is step 5, right after the judge and box | `P/tournament.md:377` (real agents at step 8) | Spend waits for a sound gate, and no later | per judges 2, 3; fresh |
| 12 | Steering built: `op.steer`, `op.stop` facts through the one verb table; viewer is a pure reader with a steer box | `P/tournament.md:148,394` (steering named, no verb) | Goal 3 names watching and steering | fresh; per judges 1, 2, 3 |
| 13 | Trusted tier (gateway, launcher, backends) counted and reported beside the core | `P/tournament.md:133` (core only) | An agent could game the run through the gateway | `P/fresh.md:149` |
| 14 | One Box seam of four verbs with `Net = none \| allow-list`, fail closed, ported from main | `P/reuse.md:10` (Harbor environments as the box) | Harbor has no list or adopt | reuse (seam and rule only) |
| 15 | Pushes are facts (`a.push`) written by the pre-receive hook | `P/tournament.md:148` (push and fetch, no fact) | A crash rebuild of view repos becomes a fold | per judge 1 |
| 16 | Act keys are (seat, session, turn n, harness tool-call id or ordinal), computed by the CLI | `P/tournament.md:69,250` (recorded acts, no key) | A resumed turn must not duplicate a submit | per judges 1, 2, 3 |
| 17 | `cached` field and the check memo cache removed; a refusal's kind, text and timing depend only on facts delivered to that seat | unified `judge.py:162,164-168,197-198` | Side channels past `sees` | per judge 1 |
| 18 | `ask` resumes an unfinished replicate | unified `lab.py:155` (deletes it) | Deletes paid work | C4 |

Rulings where the judges disagreed. Every judge column is "per judge n": reported from this workflow's judge outputs,
which are not on disk.

| Question | Judge 1 | Judge 2 | Judge 3 | Ruling | Why |
|---|---|---|---|---|---|
| `dirty` bit | caveat | exclude | caveat | **caveat** | The AST hash of the core files is in the condition, so a dirty tree that touched the core already makes a new condition. What remains dirty is outside the core. The agent-facing part of it (worker, each seat's driver, trusted tier) is AST-hashed into provenance, and `mixed_provenance` catches arms that differ there |
| `steered` | caveat | exclude | caveat | **exclude** | Two steered runs got different interventions. No pooling rule makes them one condition. They stay visible as product rows |
| How caveat rows pool | within a cid | only with the same caveat set | only with the same caveat set | **within a cid, every claim names each caveat and its count** | Conditions that really differ (box kind, mission form) are already in the cid. Partitioning by `session_restarted` would condition on an outcome |
| Local rows | box kind in cid, no `unsealed` flag | `unsealed_local` caveat | `unsealed` caveat | **box kind in the cid; no flag** | Local and Modal rows then never pool. Which box kinds may carry a gate-soundness claim is a property of the box kind, printed on the claim |
| Harness CLI version, model snapshot | provenance, `mixed_provenance` | in the cid | name and version in the cid | **provenance; launcher pins the CLI version per experiment; `mixed_provenance` is a caveat on the comparison** | Claude Code updates often. Hashing it orphans replicates the way the git sha did. Left open for the owner in section 11 |
| `session_restarted` | not named | caveat | exclude when mid-check | **caveat** | A restart is how the system behaves under real harnesses. Excluding it biases toward runs that did not crash. A kernel restart mid-check reruns the check under its key, so no row is corrupted |
| Box verbs | start, exec, live, stop | start, exec, live, stop | start, live, stop, check | **start, exec, live, stop; preflight lives in the launcher** | The judge needs `exec` to send cases. Preflight is a launch check, not a box verb |
| `describe` | optional field | optional field | docstring | **the mechanism factory's docstring, formatted with its params** | No new API. `guide.py` reads `__doc__` |
| Knockouts | precomputed set | `sees` over a seeded set | not named | **a `sees` mechanism comparing `run.draw(seq, seat)`, a pure seeded uniform in [0, 1), with its own param p** | The set is computed, not stored. No per-delivery fact, no recursion. p is a mechanism param, already in the hashed design, so the core carries no knockout field |
| Viewer steer box | through the CLI table | CLI first | open | **yes, it posts through the same verb table** | Goal 3 says watch and steer in a viewer |
| Trusted tier size | about 610 | about 650 | base about 1,500 | **650, reported as core 890 + trusted 650 = 1,540 (907 + 665 = 1,572 after revision 2); about 850 trusted once step 9 adds the other gateway routes** | Sum of the component budgets in section 4 |

## 2. Comparison by dimension

| Dim | legion | msgboard | swarmory today | The decision | From |
|---|---|---|---|---|---|
| D1 Source of truth | Mutable SQLite rows; events never folded; 60 s bucket snapshot; in-memory admission overlay and wake queue (per C1) | One SQLite file, mutable rows, commit before reply, payload-hashed keys (`B/src/msgboard/store.py:1295-1310`, read) | `log.jsonl` folded by one `apply()`, plus `ledger.jsonl` and a mutable `config.json` (per C1) | One `log.jsonl`. Keyed (by, kind, key) with payload hash, fsync before notify, `flock`, torn-tail truncate. State is a fold | unified, grafts 1-2; msgboard contract as idea; main tail repair as port |
| D2 Coordination | External board, operator-side poller, wake settle 2 s, cap 10 s, `min_gap`, `wake.max` apart from rounds (`L/docs/loop.md:204-226`, read); comms budget in a per-host proxy (per C1) | Long-poll per agent; membership tables; `reason` per item (`B/src/msgboard/store.py:2229`, read); jittered wall-clock coalescing (per C1) | Channels, DMs, issues; recipients logged at post; `SETTLE`/`IDLE` literals (per C1) | Facts with `to`. `sees` and `wakes` pure on ticks. Delivery = (tick, reason). Default wake rule and comms budget are mechanisms. Per-seat inbox heaps | graft 4; legion wake rule and budget as ideas; msgboard reason as idea |
| D3 Allocation | One task copy per agent; no claims; peer approval in prose; closed `REASONS` for spawn (`L/src/legion/controller/spawn.py:42-52`, read) | None | Issues with assignees, no lease expiry (per C2) | Targets as data; path fold; leases keyed by (line, target) as a `refuse` rule on ticks; closed refusal kinds counted in the row; a group owns its line when separated | unified, graft 6; legion reasons and msgboard path rule as ideas; fresh islands |
| D4 Runtime, harness | Pi only (`L/src/legion/harbor/config.py:148`, read); Harbor Trial is the agent's lifetime; generated tool section (per C2) | Launches nothing; generated guide (per C2) | Five drivers plus `Command`; one headless session per turn; mid-turn hook (per C2) | Port main's drivers and turn loop. `sys.session` facts. Act keys from tool-call ids. Generated, hashed guide | main port; legion and msgboard guide and session ideas |
| D5 Trust boundary | Provider key in the agent container; proxy custody of the board token; local containers Linux only (per C3) | Bearer token in agent env; 404 for hidden (`B/src/msgboard/errors.py:13-16`, read) | Keys stay in the server gateway; local agents run as the operator; Modal sandbox with allow-list (per C3) | Log, secret, `private/` and keys outside every box. Durable secret, token per box incarnation. Box seam, fail closed. 404. Launch refuses keys in a box env | unified, graft 7; main backends; reuse's fail-closed rule; legion fence and msgboard 404 as ideas |
| D6 Gate | Verifier once at Trial end; success only from the worker channel (per C3); holdout is a prompt line | None | main: no gate (C3:84). proto/evolve `a518423`: pre-receive gate; check worker scrapes the last `SCORE` line (per C3) | Judge on every submit. Missions as data, answers compared in the judge. Closed metrics. Sealed holdout graded k times. Command form flagged `gate_custom` | unified golf gate; `D` "missions as data" avenue; legion typed result as idea |
| D7 Spec, extensibility | Strict `extra="forbid"` YAML with `${VAR}`; world service as extension; `{git_sha, dirty}` recorded, not hashed (per C4) | No spec; one frozen `Limits` dataclass (per C4) | Mission folder; no mechanism seam; harness registry (per C4) | Strict schemas for mission, design, experiment. cid identity only. Four hooks. `Limits` hashed. `try` and `new` | unified lab, grafts 10 and 12; legion strict parse and msgboard `Limits` as ideas |
| D8 Durability, restart | 60 s loss window; incarnation fence optional (per C4) | Commit before ack; `flock` (`B/src/msgboard/server.py:199-204`, read); SIGKILL test passes (ran by C1) | fsync except four kinds; tail repair; workers re-adopted by pid and start time (per C4) | fsync before notify; `flock`; durable secret; re-adoption; recorded acts; `ask` resumes; Modal Volume commit per tick with gap detection | msgboard contract as idea; main repair and re-adoption as ports; graft 5 |
| D9 Infrastructure | Slurm, HF Jobs, Spaces behind a four-method client (per C5) | One process, SQLite, load shedding, load report with a limiter per number (per C5) | Local process groups; Modal sandboxes tagged `{run, role, id}`, with timeout set to deadline plus grace; one server container (`M/modal.py:53,119`, 109-145, 169-174) | Local (process or Docker) and Modal behind the Box seam. One server per run folder. Load report in msgboard's form | main backends as port; msgboard report method |
| D10 Inference, cost | Key in the container; harness-reported tokens; $15/$75 default (per C5) | None | Gateway in the server; subscription signing; budget checked before each call with reservation; unpriced is null; live LiteLLM prices (per C5) | Gateway is the only source of model charges, a separate process that holds keys and reports raw usage. Four token kinds. `meter.hold` then `meter.charge`, priced by the kernel meter from rows pinned in `boot.json` and the cid. Broken stream is null | main proxy as port; legion no-reprice rule as idea |
| D11 Observability | Status verdict (`L/src/legion/status.py:90-129`, read); sampled rollups; hosted dashboard (per C6) | Comms measures with censoring, null never zero; 6,338-line chat dashboard (per C6) | main: 2,121-line `view.html` (`wc -l main/swarmory/control_plane/view.html`, ran) polling a feed. proto/evolve `a518423` adds a Records chart (C6:40) | Lab row and `versus`. `status` verdict as a fold. Comms columns. Viewer is a pure reader with "as seen by SEAT" and a steer box | unified lab; legion verdict and msgboard measures as ideas; main viewer as port |
| D12 Ease of use | Two HF tokens, a Space, Linux (per C6) | `demo`: no model, no token, fails loudly (per C6) | Skill-driven install, `--dry-run` (per C6) | Skill rewritten. `swarmory try` with no arguments. `new` scaffold. A folder with BRIEF.md and a check still starts a run | main skill; msgboard `demo` as idea; graft 12 |

## 3. Data shapes

Every component in section 4 is a function over these.

```python
# One line of log.jsonl. The only truth of a run.
Fact = {
  "seq":   int,          # kernel-stamped, global, fsynced before any reader or caller sees it, never reused.
                         # Never shown to a seat: seats see per-seat delivery ordinals (below)
  "tick":  int,          # n of the last sys.tick at append; wall time enters the record only in sys.tick
  "by":    str,          # stamped from the verified token: seat name, "kernel", "judge", "gateway", "op", "mech:<name>"
  "kind":  Kind,         # closed set, namespace by grammar (table below)
  "key":   str,          # idempotency key, scoped (by, kind, key). Agent keys ^[A-Za-z0-9_.:-]{1,128}$, kernel keys "#..."
  "on":    int | None,   # seq of the fact that caused this one (derived facts); a seat sees it as an ordinal or not at all
  "to":    str | None,   # a seat, a group or "all"; on a.post, op.steer and m.* kinds
  "group": str | None,   # derived at the door from the subject, never from a body
  "body":  dict,         # closed schema per kind; unknown field refused
}
# The payload hash is computed from `body` at index time, not stored. For kernel kinds it covers deterministic
# fields only, so a retried kernel append is not refused.
```

| Namespace | Kinds and body | Written by | `group` derived from |
|---|---|---|---|
| `sys.` | `boot {cid, seed, seats, groups, lines, assign, limits, tick}`, `tick {n, wall}`, `end {why}` | kernel | none (everyone) |
| `sys.` | `session {seat, n, state: started\|resumed\|restarted, box}`, `turn {seat, n, session, upto, shown, reasons}`, `turn.shown {seat, n, shown}`, `turn.end {seat, n}`, `gap {seat, acked, last}`, `refusal {seat, act_kind, kinds}`, `fault {mechanism, hook}` | kernel (`refusal` keyed by the refused act's key, so a retry counts once) | the seat it names |
| `judge.` | `attempt {id, seat, target, line, commit}`, `verdict {attempt, verdict}`, `sealed {line, commit, scores}` | judge (it queues the attempt after the door appends `a.submit`) | the attempt's seat |
| `meter.` | `hold {call, seat, est}`, `charge {call, seat, model, input, cached, written, output, usd\|null, ms, incomplete}`, `pause {seat, why, until_tick}` | kernel meter, from gateway reports on channel 4; usd priced from the rows in `boot.json` | the seat |
| `meter.` | `check {attempt, seat}`, key `#check:<attempt>` | judge | the seat |
| `a.` | `post {text}`, `take {target}`, `submit {target, commit}`, `push {ref, sha}`, `note {text}` | agents (`a.push` by the pre-receive hook on the pusher's behalf) | the author |
| `op.` | `steer {text}`, `stop {why}` | operator | none; `to` limits the audience |
| `m.<mech>.` | free kinds declared by a mechanism, schema in its file; may carry `to` | `mech:<name>` through `emit` | the subject the mechanism names |

```python
Delivery = (tick: int, reason: Literal["self", "addressed", "group", "ambient"], ordinal: int)
# ordinal counts this seat's deliveries from 1. Prompts, GET and refusal text name facts by ordinal only, so
# gaps in the global seq never reach a seat.

Refusal  = (kind: RefusalKind, text: str)
# kind, text and timing depend only on facts delivered to the acting seat. `try` reruns each refusal against the
# seat's delivered set and fails if the answer differs.
RefusalKind = Literal["unknown_verb", "unknown_kind", "unknown_target", "bad_schema", "kernel_namespace",
                      "bad_path", "outside_paths", "frozen", "symlink", "too_large", "needs_unmet", "not_pushed",
                      "not_held", "no_checks_left", "budget", "stale_token"] | str   # mechanism kinds, e.g. "max_posts"
# There is no "hidden" kind. A hidden thing answers with the same 404 body as a thing that does not exist.

Attempt  = {id: (seat, n), seat, group, target, line, commit, tick}   # n counts that seat's submits
Verdict  = refused(kind, text)
         | scored(score, landed: bool, unlanded_paths: list[str])     # timeout or crash scores as a failure
         | unscored(why: Literal["kernel_died", "box_failed"])        # judge-side faults only, see 6.3 step 9
Sealed   = {line, commit, scores: list[float | None]}                 # k holdout grades

Mission  = {brief: "BRIEF.md", seed: "seed/", frozen: list[str],       # one frozen list, matched by path component
            targets: list[Target]}
Target   = {id, paths: list[str], needs: list[str], metric: Literal["pass", "fraction", "bytes"],
            better: Literal["lower", "higher"], delta: float,
            runner: Literal["python-call", "stdio", "command"], seconds: int}   # seconds: the one check timeout
Case     = {id, call, args, want}       # cases/<t>.jsonl (try tier), private/<t>.gate.jsonl, private/<t>.holdout.jsonl
Answer   = {id, answer}                 # one JSON line per case on the runner's stdout; json.loads, type-checked,
                                        # compared in the judge. No pickle, no eval, no candidate object compared
# runner "command": private/<t>/ holds judge-owned tests; they must return one result per private case id

Design   = {tick: {driver: Literal["wall", "lockstep"], period: int},
            groups: [{name, line = name}], seats: [{name, group, count, harness, model, role, verbs}],
            budget: {usd, tokens, checks, ticks, per_group, per_seat}, mechanisms: [{use, **params}],
            hooks_midturn: bool}
Mechanism = factory(**params) -> {"sees"?, "wakes"?, "refuse"?, "emit"?, "separates"?: True}
# docstring is its guide text. "separates" declares that the mechanism hides one group's facts from another,
# so each separated group must own its line.
# How delivered facts are rendered to an agent (the board an agent reads) is a design choice. When a second
# renderer is written, Design gains `render: str`, one name from a closed table of pure renderers. The name goes in
# the cid; the renderer's code goes in provenance under `mixed_provenance`.

Session  = {seat, n, start_seq, state, box_id}          # n is the seat's incarnation count
Token    = f"{seat}.{n}.{hmac}"                          # hmac = HMAC-SHA256(secret, f"{seat}:{n}") hex. A token whose
                                                         # n is below the seat's current session is `stale_token`
OpToken  = 32 random bytes, hex, in ~/.swarmory/state/<run>/op       # principal "op"
GwToken  = 32 random bytes, hex, in ~/.swarmory/state/<run>/gateway  # principal "gateway"; meter reports only
ActKey   = f"{seat}:{session}:{turn_n}:{tool_call_id or ordinal}"
# Computed by the CLI in the seat box, which retries with it; the door validates only its grammar. tool_call_id
# comes from the harness hook env; the ordinal fallback is kept in the seat's working folder and is provisional
# until the restart experiment (section 10) passes.
Box      = {name, kind: Literal["process", "docker", "modal"], net: Literal["none"] | list[str], tags: dict}
Charge   = {call, seat, model, input, cached, written, output, usd: float | None, ms, incomplete: bool}

Limits   = frozen dataclass {max_checkers, max_answer_bytes, max_tree_bytes, max_tree_files, sealed_k}   # hashed
Boot     = boot.json {cid, replicate, seed, url, box_kind, prices, limits,
                      provenance: {git_sha, dirty, trusted_ast, worker_ast, driver_ast: {seat: hash},
                                   harness_cli, model_snapshot, python}}
Condition = sha256(resolved mission tree incl. private/, resolved design, mechanism ASTs, budget, Limits,
                   tick driver and period, guide hash, pinned price rows, harness name and model id per seat,
                   box kind, AST hash of the core files)

Experiment = {question, mission, base: design, arms: [{name, overrides}], solo: design,
              replicates: int, contrast: "team vs E[best of k solo] at equal spend", spend: "usd" | "tokens"}
Row = {cid, arm, replicate, seed,
       outcome:  {gate, sealed, gap, landed, unlanded},
       cost:     {usd | None, tokens: {input, cached, written, output}, checks, turns, minutes},
       comms:    {posts, latency_ticks_median | None, latency_s_median | None, unanswered, edges},
       refusals: {RefusalKind: n},          # door refusals from sys.refusal, judge refusals from judge.verdict
       sessions: {restarted: n}, provenance,
       flags:    {exclude: set[Exclude], caveat: set[Caveat]}}
Exclude  = Literal["sealed_sd", "cost_unknown", "outcome_unknown", "log_gap", "steered"]
# outcome_unknown: any verdict still unscored after its retry, or any sealed grade None
Caveat   = Literal["gate_custom", "dirty", "session_restarted"]
Comparison = {question, arms, n, k, spend_scalar, estimate, ci,
              caveats: {Caveat | "mixed_provenance": count},   # mixed_provenance: an arm's rows differ in harness CLI,
              excluded: [(row, reasons)]}                      # model snapshot, worker_ast, driver_ast or trusted_ast
```

Run folder: `boot.json  mission/  design/  guides/<seat>.md  log.jsonl  store.git  views/<seat>.git  server.lock`.
Kernel state outside it: `~/.swarmory/state/<run id>/{secret, op, gateway}` with mode 0600 locally, a Modal Secret on
Modal. Seat working folders and harness HOMEs live under `~/.swarmory/seats/<run id>/<seat>/`, never inside the run
folder. On Modal each seat gets a Volume `sub_path` for both, as main mounts one for HOME (`M/modal.py:122-131`, read).

## 4. Components

The core line is the decision's (`D:53`, read): a part is core if two arms that differ in it could not be compared,
or if an agent could game the run through it. The trusted tier passes the second test and fails the first, so it is
counted and attacked like the core but budgeted apart.

**Counting basis.** The core is every `.py` file in `swarmory/kernel/`, counted by `wc -l`. On unified today that is
seven files and 833 lines: log 60, caps 31, store 120, judge 246, meter 39, run 207, `__main__` 130 (ran). `D:54`
says 717 lines in five files, a different basis; this file does not use it. After the build it is the eight core rows
below. The step-1 check, the 750 target and the about-900 stop rule all use this basis.

| Component | Responsibility | Owner process | File(s) | Lines | Source | Tier |
|---|---|---|---|---|---|---|
| Log | Keyed append-if-absent on (by, kind, key), payload hash refusal, stamp envelope, fsync before notify, group commit, `flock`, torn-tail truncate, per-seat wake | kernel | `kernel/log.py` | 95 | unified `log.py` (60), main tail repair (`main/swarmory/control_plane/team.py:51-71`), graft 1, msgboard commit-before-ack idea | core |
| Door | Token check, closed verbs and kinds, namespace grammar, strict spec parse, path normalization and component match, symlink refusal, capability check for acts, group derivation, act key grammar, `sys.refusal` facts, one 404 body for hidden and absent, closed refusal kinds | kernel | `kernel/door.py` | 100 | graft 8, unified `caps.py` (31), legion and msgboard ideas | core |
| Sight | Tick driver (`wall(period)` or `lockstep`), `sees`/`wakes`/`refuse`/`emit` composition, `to` before `sees`, inbox heaps, delivery reasons and per-seat ordinals, `sys.turn` facts, `run.draw`. A hook that raises or times out appends `sys.fault` and ends the run. Closed table of honoured mechanism effects (first: restart) | kernel | `kernel/sight.py` | 107 | wildcard-b `kernel.py:78-111`, grafts 3 and 4 | core |
| Judge | Attempt queue, refusals, tree caps, path fold, unlanded scoring, `bytes` from the tree, cases over the box, compare JSON answers in process, typed verdict, line moves, sealed holdout, command form. No memo cache | kernel (thread pool) | `kernel/judge.py` | 190 | unified `judge.py` (246) minus challenge, tips, `private/` copy, memo cache and `SCORE` regex; grafts 6, 7 | core |
| Box seam | `Box` protocol, `Net`, fail-closed check, candidate runner contract (stdin cases, stdout JSON answers, size cap) | kernel | `kernel/box.py` | 45 | reuse seam idea, main `backends/base.py` shape | core |
| Meter | Budget tree (run, group, seat) on usd, tokens, checks, ticks; four token kinds; holds; prices gateway usage from the pinned rows; null cost; stale holds | kernel | `kernel/meter.py` | 50 | unified `meter.py` (39), main `USED` | core |
| Store | Bare `store.git`, smart HTTP with token, pre-receive capability check and `a.push`, view repos filled on delivery | kernel | `kernel/store.py` | 130 | unified `store.py` (120), graft 9 | core |
| Kernel | Fold, HTTP verbs (seat: `next`, `inbox`, `turn-end`, `post`, `take`, `submit`; operator: `status`, `op`, `log`; gateway: `who`, `meter`), tokens, fixed URL, launcher calls, end | kernel | `kernel/kernel.py` | 190 | unified `run.py` and `__main__.py` (337) minus spawn, programs, supervision | core |
| **Core total** | | | | **907** | stop grafting at about 900 (`D:71`); step 1's deletions land first, so the stop rule is checked after step 4 | |
| Gateway | Only source of model charges. Holds keys and the subscription login, never the secret. Verifies each seat token by asking the kernel `who(token)` on channel 4, cached per session. Anthropic route first. Asks `meter.hold` before, reports raw usage after, keyed by call id. Broken stream reports `incomplete`. Rate-limit pause as `meter.pause` | gateway (own process) | `gateway.py` | 250 | main `proxy.py` (434) | trusted |
| Launcher | Start, adopt, stop seat boxes; `sys.session`; refuse a provider key, a Modal Secret or a kernel credential in a seat box; preflight list shared with `try` and `--dry-run`. Capability preflight before spend: refuse a design that needs mid-turn delivery when a seat's harness has `hooks = False`, or resume when `conversations` is unset (`tool_call_ids` added at step 9) | kernel | `launcher.py` | 75 | main `supervisor.py` ideas; legion's launch refusal of the Hub token in agent containers (`L/src/legion/harbor/spec.py:327-332`, read), widened to every key | trusted |
| Local backends | `process` box: subprocess, scrubbed env, and a `sandbox-exec` profile that denies file reads and writes outside the box's own folder and denies `~/.swarmory/state` and the `runs/` root (seat: working folder plus harness HOME; candidate: tree tmpdir plus a private `TMPDIR`, and no network). `docker` box (`--network none` for candidates) | kernel | `backends/local.py` | 150 | main `backends/local.py` (153) | trusted |
| Modal backend | Sandboxes tagged `{run, role, id}`, timeout at deadline plus grace, live by tag, outbound allow-list, Volume `sub_path` per seat, Volume commit. No Modal Secret on any seat sandbox (main's `spec.grants` at `M/modal.py:132` is deleted) | kernel (server container) | `backends/modal.py` | 190 | main `backends/modal.py` (198) | trusted |
| **Trusted total** | | | | **665** | reported beside the core | |
| Gateway routes | OpenAI-compatible and translated routes for Codex, pi and Deep Agents; their price rows. A `Route` protocol (`match`, `signin`, `forward`, `usage`) over a closed list | gateway | `gateway_routes.py` | about 200 (inferred) | main `litellm.py` (245) and the non-Anthropic part of `proxy.py` | trusted, added at step 9 (trusted total about 850) |
| Harness drivers | Five drivers (Antigravity, Claude Code, Codex, Deep Agents, pi) plus `Command`; expose tool-call ids to the hook env where the harness does | seat box | `harness/` | 840 | main `harness/` (838) | outside |
| Worker | Turn loop: block in `next`, run one headless session, mid-turn hook calls `inbox`, report `turn-end`. The CLI it calls computes act keys and retries | seat box | `worker.py` | 250 | main `worker/agent.py` (318) | outside |
| Guide | Each seat's command guide from enabled verbs, mechanism docstrings and targets; written to `guides/<seat>.md` and hashed into the cid | lab | `guide.py` | 60 | main `prompt.py` (92) and `worker/prompt.md` (125); legion and msgboard ideas | outside |
| Lab | Strict parse, cid, prepare, pin price rows, `ask` that resumes, `calibrate`, `assign`, `row`, `versus`, flags, comms columns, `status` verdict | operator CLI | `lab.py` | 300 | unified `lab.py` (164), grafts 10 and 11 | outside |
| Try | Zero-spend run with scripted seats: fired, replay equal, no leak, refusals equal against the delivered set, order-free, no starvation. It checks determinism and order-freedom, not confinement. No arguments runs a bundled mission and design | operator CLI | `try.py` | 90 | graft 12, msgboard `demo` idea | outside |
| CLI | One verb table for operator, agents and `--help`; computes act keys | operator CLI, seat box | `cli.py` | 150 | unified `cli.py` (75) | outside |
| Mechanisms | embargo 9, quota 12, stall 16 (wildcard-b, 37); default wake rule 20, digest 20, comms budget 25 (legion ideas, 65); lease 12 and knockout 6 (budgeted, inferred) | kernel (loaded at boot) | `mechanisms/*.py` | 120 | `WB/mechanisms/{embargo,quota,stall}.py` (ran `wc -l`); dispute and forecast not kept | outside |
| Viewer | Reads a run folder, or `GET /log?after=` live. Replay, records chart, seat lanes, "as seen by SEAT", stalled seats, steer box. Panels are handlers registered with a disposer; board and task views first | browser plus `swarmory view` | `viewer/view.html`, `view.py` | about 1,500 port | main `view.html` (2,121) minus team panes; records chart from proto/evolve `a518423` | outside |
| Harbor import | A sealed Harbor task becomes a command-form mission; `tests/` go to `private/` | operator CLI | `import_harbor.py` | 120 | main `harbor.py` (219) | outside |
| Bench, attacks | B1 to B10; every landed attack as a fixture with a control on pre-fix code; the kill-under-load test | operator CLI | `bench/`, `attacks/`, `tests/` | 750 plus fixtures | unified, msgboard test method | outside |
| Skill | Install, write a mission, dry run before any spend | person's coding agent | `skills/swarmory/SKILL.md` | docs | main | outside |

## 5. Processes and trust boundaries

### 5.1 What runs where

| Place | Processes | Holds | Must never hold |
|---|---|---|---|
| Operator machine | `swarmory` CLI and lab; browser viewer; `swarmory view` (local tail server); the person's coding agent using the skill | Operator token (`~/.swarmory/state/<run>/op`, 0600); for a local run, also everything in "server" below | Nothing else of a seat's |
| Server (local: the operator machine; Modal: one container, `max_containers=1`) | Kernel process (log, door, sight, judge, meter, store, launcher, backends); gateway process | Run folder; secret (kernel only); `private/`; Modal credentials (kernel); provider keys, subscription login and the gateway token (gateway only) | The kernel holds no provider key. The gateway holds no secret |
| Seat box, one per seat | Worker, harness CLI, the agent's tools | Its working folder and harness HOME, its token, kernel and gateway URLs, its guide | Keys, Modal Secrets, the secret, any run-folder path, other seats' folders |
| Candidate box, one per check | The candidate's code under the runner | The attempt's tree and a private `TMPDIR` only | Network, HOME on the scored tree, `private/`, any token, `/tmp` shared with another check |
| Modal | Server container on a Volume; seat sandboxes; candidate sandboxes | Volume: run folder, and one `sub_path` per seat for its working folder and HOME; Modal Secret: secret and keys, on the server container only | |

On Modal the server exposes one web port, as main's does. The kernel's HTTP front forwards `/model/*` to the gateway's
Unix socket without parsing the body, so a seat reaches both through one URL. A second port is the alternative, checked
in step 11.

| Box kind | Seats | Candidates | Isolation and gate-soundness claims |
|---|---|---|---|
| `process` (local, default) | subprocess as the operator's uid; scrubbed env; `sandbox-exec` profile denying file reads and writes outside its working folder and harness HOME, and denying `~/.swarmory/state` and `runs/` | same uid; `sandbox-exec` profile denying network and every file outside the tree tmpdir and its private `TMPDIR`; own session | **none on either side until the step-6 test passes.** Without the profile, a 0600 file is readable by the same uid, so a process seat could read `mission/private/`, another seat's folder or the secret by absolute path, or append to `log.jsonl` |
| `docker` (local) | experiment (needs an allow-list to reach only kernel and gateway) | `docker run --network none` | candidate side decided by the detached-child test; seat side is an experiment |
| `modal` | sandbox with outbound allow-list to the server (as `M/modal.py` 120-121 does); no Secret | sandbox with no network | yes, after the step-11 check |

### 5.2 Channels

| # | From | To | Carries | Transport | Auth |
|---|---|---|---|---|---|
| 1 | Worker in a seat box | Kernel door | `next`, `inbox`, `turn-end`, `post`, `take`, `submit`. No `status`: seats do not need it | HTTP to the fixed URL in `boot.json` | Bearer seat token `seat.n.hmac`. A token below the seat's current session is `stale_token`. Hidden and absent things answer the same 404 |
| 2 | Agent's git in a seat box | Kernel store | Fetch from `views/<seat>.git`; push to `refs/heads/seat/<name>` | Smart HTTP only; `getanyfile=false` | Same token. Pre-receive checks the ref prefix and appends `a.push` |
| 3 | Harness in a seat box | Gateway | Model calls | HTTP (`ANTHROPIC_BASE_URL` set to the gateway, or `/model/*` on Modal) | Same seat token. The gateway asks the kernel `who(token)` on channel 4 and caches the answer per session. It holds no secret |
| 4 | Gateway | Kernel | `who(token)`; `meter.hold` request; raw usage per call (input, cached, written, output, ms, incomplete); `meter.pause` | Local HTTP or Unix socket | Gateway token (`~/.swarmory/state/<run>/gateway`), principal `gateway`. The kernel meter prices usage from the rows in `boot.json` and appends `meter.charge` |
| 5 | Gateway | Provider | Model calls | HTTPS | Provider key or subscription OAuth, never leaving the gateway process |
| 6 | Kernel judge | Candidate box | Start with the tree; send cases on stdin; read JSON answer lines on stdout, capped | Box seam `start`/`exec` | None needed. The box holds no token and no network |
| 7 | Kernel launcher | Backend | `start`, `exec`, `live`, `stop` | subprocess, Docker CLI, Modal SDK | Operator's Docker or Modal credentials, in the kernel process only |
| 8 | Operator CLI | Kernel door | `op steer`, `op stop`, `status`, `GET /log?after=seq` | HTTP | Operator token. Appends `op.*` facts and flags the row `steered` |
| 9 | Viewer | `swarmory view` or the kernel | Read the log; post a steer through channel 8 | Local: file tail. Live or Modal: `GET /log?after=` | Operator token; the page is a projection that writes back only `op.*` |
| 10 | Kernel | Run folder | Append, fsync, fold; git objects; view repos | Local disk or Modal Volume | `flock` on `server.lock`; one writer |
| 11 | Lab | Run folders | `prepare`, start kernels, `row(folder)` after `sys.end` | Files and subprocess | Operator only |

Two rules hold across every channel. Wall time enters the record only through `sys.tick`. Cost enters only through the
kernel meter, from gateway usage reports (channel 4) and the judge's `meter.check`.

## 6. Flows

### 6.1 Start a run

| Step | What happens | Facts |
|---|---|---|
| 1 | `swarmory run missions/golf designs/two-groups` (or `ask`). The lab parses `mission.toml`, `design.toml` and any experiment file into closed schemas. An unknown key is a refusal naming its path | none |
| 2 | The lab resolves the design, generates each seat's guide, pins price rows, builds `Limits`, computes the cid, records provenance (including worker, driver and trusted-tier AST hashes), prints the resolved arm diff | none |
| 3 | `prepare` copies `mission/` and `design/` into `runs/<cid>/<r>/`, writes `guides/<seat>.md` and `boot.json` with a fixed kernel URL, creates `~/.swarmory/state/<run>/{secret, op, gateway}` if absent | none |
| 4 | The kernel takes `flock` on `server.lock` or exits with "another kernel owns this folder". It truncates a torn tail, folds the log, loads mechanisms, and refuses at load a design in which a mechanism declares `separates` and two groups share a line | `sys.boot` on first start |
| 5 | The judge submits each line's seed as the first attempt so every line has a standing score | `judge.attempt`, `judge.verdict` |
| 6 | The gateway process starts with keys from the operator's environment or the Modal Secret, and the gateway token. The launcher preflights (no key, Modal Secret or kernel credential in any seat box, harness CLI present, logins valid) and starts one box per seat with token, URLs and guide | `sys.session {started}` per seat |
| 7 | The tick driver starts. `wall(period)` appends `sys.tick` every period. `lockstep` appends the next tick when every seat with a live session is blocked in `next` and the judge queue is empty; a seat with no live session counts as blocked, so a dead seat cannot stall the run | `sys.tick` |

### 6.2 An agent's turn

| Step | What happens | Facts |
|---|---|---|
| 1 | The worker calls `next`. The door verifies the token and session | none |
| 2 | Sight pops the seat's inbox heap up to the current tick, giving deliveries with reasons and per-seat ordinals. It composes `wakes`. If the earliest wake tick is now, it appends the turn and answers; otherwise it holds until a tick or a new delivery | `sys.turn {seat, n, session, upto, shown, reasons}` |
| 3 | The answer is the prompt. The first turn opens with BRIEF.md, the role prompt and the guide. Later turns render delivered facts by ordinal with their reasons; the global seq never appears. Commits named by delivered facts are now in `views/<seat>.git` | none |
| 4 | The worker runs one headless harness session that resumes the seat's conversation. Model calls go to the gateway. The gateway checks the token with `who`, asks the kernel for `meter.hold`, calls the provider, and reports raw usage; the kernel meter prices it and appends the charge. A spent budget node refuses the hold | `meter.hold`, `meter.charge` |
| 5 | Read. The agent fetches its view repo. A PostToolUse hook calls `inbox` between tool calls; anything newly delivered is shown and logged (when `hooks_midturn` is on) | `sys.turn.shown` |
| 6 | Message. `swarmory post --to blue "..."`. The CLI computes the act key (6.5) and sends it. The door validates the key's grammar, parses, derives the group, and runs every `refuse`. A refusal is answered and logged; otherwise the act is appended. Sight first limits the audience by `to`, then computes `sees` for each seat in it, then `emit` runs | `a.post` or `sys.refusal`, any `m.*` |
| 7 | Push. `git push` to `refs/heads/seat/<name>`. Pre-receive checks the prefix and appends the push | `a.push {ref, sha}` |
| 8 | Submit. `swarmory submit T`. The door refuses a commit this seat did not push (`not_pushed`) and appends the submit. The judge appends the attempt with `on` set to the submit and queues it | `a.submit`, `judge.attempt` |
| 9 | The session ends. The worker reports the turn's end and blocks in `next` again | `sys.turn.end` |

A repeated act after a dropped connection carries the same act key and returns the stored fact. A reused key with a
different body is refused.

### 6.3 A submission through the judge to a result row

| Step | What happens | Facts |
|---|---|---|
| 1 | The judge takes the attempt (at most `Limits.max_checkers` at once) | none |
| 2 | Refusals in a fixed order, each a closed kind: `unknown_target`, `bad_path`, `symlink`, `outside_paths` (component match), `frozen`, `too_large` (above `max_tree_bytes` or `max_tree_files`), `needs_unmet`, `no_checks_left` | `judge.verdict refused(kind, text)` |
| 3 | One check is charged under key `#check:<attempt>` | `meter.check {attempt, seat}` |
| 4 | Path fold: the line tip with the target's paths taken from the candidate. On a conflict in a shared file, the candidate's own tree is scored and the result is unlanded | none |
| 5 | For `bytes`, size is every blob in the tree minus the frozen list, measured from git before any candidate code runs | none |
| 6 | The box starts with the tree and `Net=none`. The runner reads gate cases on stdin and writes one JSON line `{id, answer}` per case on stdout, capped at `max_answer_bytes`. The judge decodes each line with `json.loads`, type-checks it and compares it in its own process. No pickle, no eval, no candidate object is compared, so an `__ne__` forgery (`D:39`) has nothing to run on. A timeout, crash or malformed answer is a failure | none |
| 7 | Command form only: judge-held tests run in the box and must return one result per private case id; a missing id is a fail. The tests import candidate code into their process, so the candidate can forge per-case results or plant a `conftest.py`. Command-form rows carry `gate_custom` and no soundness claim until the command-form attack experiment (section 10) lands 0 | none |
| 8 | The verdict is appended with the attempt's group. Under `lockstep`, verdicts finished during a tick are held and appended at the tick boundary in attempt order, so their tick and seq do not depend on check wall time or worker count. If landed and better by `delta`, the fold moves the line ref | `judge.verdict scored(score, landed, unlanded_paths)` |
| 9 | Kernel death mid-check: on restart the attempt has no verdict and runs again under the same key. A box that fails to start is retried once. If it fails again, the judge starts the seed tree in the same box kind: if the seed also fails, the verdict is `unscored(box_failed)`; if the seed starts, the attempt scores as a failure. So an agent cannot make its own replicate unscored | `judge.verdict unscored(...)` or `scored` |
| 10 | At `sys.end`, each line's standing commit is graded on the holdout k times, in a box | `judge.sealed` |
| 11 | `row(folder)` folds the log: outcome, cost vector, comms columns, refusals by kind (door and judge), sessions, provenance, flags. Any verdict still unscored after its retry, or any sealed grade None, sets `outcome_unknown` | none |

### 6.4 A mechanism firing: embargo

Design: groups red and blue, two seats each, each group owns its line (the default line is the group name), and
`embargo(every=6)`, which declares `separates`.

| Step | What happens | Facts |
|---|---|---|
| 1 | Seat `red-1` submits at tick 13. The verdict lands with `group = red` (the attempt's group, step 8 above) | `judge.verdict` at tick 13 |
| 2 | Sight computes `deliver_at` per seat. Red seats get (13, `self` or `group`). For blue seats embargo returns `(13 // 6 + 1) * 6 = 18`, so each blue heap gets (18, `ambient`) | none |
| 3 | At tick 14 `blue-1` calls `next`. Its heap top is 18, so nothing is delivered. `git fetch` shows no red ref. Blue holds no ordinal for the verdict, and a `GET` by any id it was not delivered answers the same 404 as a missing one. Blue's own ordinals and attempt ids `(blue-1, n)` count only blue's facts, so they reveal nothing about red's activity. Leases are keyed by (line, target), so red's `take` never refuses blue's | none |
| 4 | The driver appends tick 18. Sight pops blue heaps. The default wake rule (settle 1 tick, minimum gap 2 ticks, wake cap per run) fires | `sys.tick {18}`, `sys.turn {reasons: [ambient]}` |
| 5 | Red's line tip enters `views/blue-*.git` in the same step, so the hidden record was absent, not filtered | none |
| 6 | `swarmory try designs/two-groups` checks with scripted seats and no spend: some delivery was delayed, a replay gives the same deliveries, the B6 probes saw nothing early, every refusal is equal when rerun against the seat's delivered set, the log is byte-identical with the mechanism list permuted, and no seat with pending deliveries went N ticks without a turn | none |

### 6.5 Crash and restart

| Case | What happens | Facts |
|---|---|---|
| Kernel process dies | Restart takes `flock`, truncates a torn tail, folds. The secret is read from the kernel-only state, so every live box's token is still valid. The kernel rebinds the fixed URL. `launcher` calls `live()` and adopts boxes by tag (Modal) or pid plus start time (local). Attempts with no verdict are requeued. No agent act is replayed, because acts are facts | none, or `sys.session` for boxes not found |
| Worker reconnects mid-turn | The CLI retries its last act with the same act key: the harness tool-call id from the hook env, or else the ordinal kept in the seat's working folder. The door returns the stored fact. The ordinal fallback is provisional until the restart experiment passes | none |
| Seat box dies | The launcher starts a new box with the same working folder and harness HOME (on Modal, the same Volume `sub_path`). The harness resumes the conversation. After two failed resumes, a fresh conversation starts with a notice. The new session gets session n + 1 and a new token; the old one is `stale_token` | `sys.session {resumed}` or `{restarted}` (caveat `session_restarted`) |
| Gateway dies or the kernel restarts mid-call | The gateway restarts with its keys and token and drops its `who` cache. A `meter.hold` with no `meter.charge` after N ticks gets `meter.charge {usd: null, incomplete: true}` from the meter, which flags the row `cost_unknown` and releases the reserved budget | `meter.charge` |
| Modal server container restarts | Modal restarts it (`M/modal.py` 169-174). The Volume was committed every tick and before `sys.end`. A box that holds an acknowledged ordinal above what the log has for it triggers a gap, which flags the row | `sys.gap`, flag `log_gap` |
| Second kernel on one folder | Exits on `flock` with a named error | none |
| Experiment interrupted | `ask` finds the replicate folder without `sys.end` and starts its kernel on it. It never deletes | none |

### 6.6 An experiment: team against best-of-k solo

| Step | What happens |
|---|---|
| 1 | `experiments/team-vs-solo.toml` names mission golf, arm `team` (design `two-groups`), the `solo` design (one seat), `replicates = n` from `calibrate`, contrast "team vs E[best of k solo] at equal spend", spend scalar `usd` |
| 2 | `swarmory ask FILE` parses strictly, resolves each arm, computes each cid, prints each arm's resolved diff against the base, and lists missing replicates |
| 3 | With `--go`, each missing replicate runs. Unfinished ones resume (6.5). Folders are `runs/<cid>/<r>/`, seed derived from `cid/r` |
| 4 | `row(folder)` per finished run. Exclude-tier flags drop rows, with reasons listed. Caveat counts are kept |
| 5 | `versus`: k = round(mean team spend / mean solo spend), at least 1. E[best of k] is the exact order statistic over solo rows, sampled without replacement. Bootstrap over rows gives the interval. Primary outcome is the sealed score; gate and gap are reported beside it |
| 6 | Output is a `Comparison`: estimate, interval, n, k, spend scalar, every caveat with its count, `mixed_provenance` if an arm's rows differ in harness CLI, model snapshot, worker, driver or trusted-tier AST, and the excluded rows |

### 6.7 Steer and stop

| Step | What happens | Facts |
|---|---|---|
| 1 | The operator types `swarmory op steer --to red "try the table approach"`, or uses the viewer's steer box, which posts through the same verb table. Channel 8, operator token | none |
| 2 | The door parses the act and appends it with `by = op`. `to` is a seat, a group or `all`; with no `to` it is `all` | `op.steer {text}` |
| 3 | Sight limits the audience to the seats `to` names, then applies `sees` inside that audience. `op.*` has group None, so embargo delivers it at once; a mechanism may still delay it. Each seat in the audience gets (tick, `addressed`) | none |
| 4 | The next `next`, or the mid-turn `inbox`, shows the steer to those seats. The lab sees an `op.steer` in the log and flags the row `steered` (exclude tier) | `sys.turn` or `sys.turn.shown` |
| 5 | `swarmory op stop --why "..."` appends `op.stop`. The kernel stops accepting acts, lets running checks finish, runs the sealed holdout, and appends the end | `op.stop`, `judge.sealed`, `sys.end {why: stopped}` |

## 7. Extension surface

A mechanism is one Python file in `mechanisms/` whose factory returns any subset of four pure hooks, plus
`separates: True` when it hides one group's facts from another. A design names it. The kernel composes hooks by rules
that do not depend on order, which the bench measured (`D:78`, `D:99`, read).

| Hook | Signature | Called | Composition |
|---|---|---|---|
| `sees` | `(fact, seat, run) -> int \| None` | once per (fact, seat) at append, for seats in the audience `to` names | max of ticks; any `None` hides |
| `wakes` | `(seat, pending: list[Delivery], run) -> int \| None` | on `next` and on each tick for held seats | max of ticks; any `None` holds |
| `refuse` | `(act, run) -> Refusal \| None` | at the door, before append; `run` is the acting seat's delivered view | refused if any refuses; every kind logged in `sys.refusal`, sorted |
| `emit` | `(fact, run) -> list[dict]` | after append | union sorted by (mechanism, key); each derived fact keyed, `on` set |

`run` is read-only: `tick`, `params`, `seats`, `groups`, `group(seat)`, `line(group)`, `turn(seat)` (per-seat turn index),
`count(kind, by, since)`, `facts(kind)`, `standing(line)`, and `draw(*unit)`, a pure seeded uniform in [0, 1). A
probability is a mechanism param, so it is already in the hashed design. Inside `refuse`, `run` answers only from facts
delivered to the acting seat, so a refusal's kind, text and timing cannot reveal a hidden fact. A hook may not read the
wall clock, the store or the network. `try` checks determinism and order-freedom by replay, permutation and rerunning
each refusal against the delivered set. It does not check confinement. An in-process mechanism is trusted code that
runs beside the secret and `private/`, so gate-soundness claims hold against agents, not against mechanism authors.
The factory's docstring, formatted with its params, is the seat's guide text.

**Faults.** A hook that raises or runs past its time limit is a fault, never an answer. The kernel appends
`sys.fault {mechanism, hook}`, ends the run, and the lab excludes the row. In the plugin sketch a raising `sees` hook
silently hid facts and flipped a sealed result from fail to pass.

**Effects.** `emit` may return only `m.<mech>.*` kinds. Sight honours a closed table of them:

| Effect fact | Kernel action |
|---|---|
| `m.<mech>.restart {seat}` | ends the seat's session; the launcher starts the next one, logged as `sys.session {state: restarted}` |

Lifting another mechanism's hold is not an effect and stays impossible, because max-with-None is what keeps
composition order-free.

### 7.1 Why not everything a plugin

deepseek-harness makes every part a Cordis service plugin: a function that receives a shared context, provides and
consumes services by name, and listens on events. A sketch built swarmory both ways and ran the same probes
(`design/plugins/sketch/`, rerun reproduced).

| Probe | All plugins | This design |
|---|---|---|
| A rule wraps the judge | landed (`internal/get` waterfall) | no path |
| A forged verdict | landed, survived restart | refused at `emit` |
| Two rule orders | outcome changed (11/0 against 5/6 refusals), tree hash did not | same log and hash in all 6 orders |
| Kill and restart at every crash point | 237/237 | 227/227 |
| Add reset | 22-line plugin plus 7 lines in others | 13-line rule plus 7 kernel lines |
| Swap the board | 29 lines plus a row | 7 lines plus 1 schema line |
| Swap the driver | 33 lines | 2 lines |

So "plugin" here means one of three narrow things, never a co-resident service:

| What | Kind | Seam |
|---|---|---|
| Dynamics, message board visibility, task leases | pure rule | four hooks, composed order-free, source in the cid |
| Message board | facts plus a rule | `a.post` facts, a `sees` rule, a named renderer |
| Task board | facts plus a rule | `a.take` facts, a lease `refuse` rule; "done" only from a judge verdict |
| Agents | swappable backend | `Harness` driver with capability fields checked before spend |
| Boxes, gateway routes, launcher | swappable backend, trusted | closed lists counted in the trusted tier |
| Mission importers | swappable backend | Harbor import and the like |
| Viewer panels | extension | handlers with disposers |
| Log, door, sight, judge, meter, store, git | sealed core | no plugin surface |

### Example 1: embargo, a `sees` rule

```python
# mechanisms/embargo.py
"""Records from another group reach you only at the next conference, every {every} ticks."""


def embargo(every: int, lagged: list[str] = (), extra: int = 0):
    lagged = frozenset(lagged)

    def sees(fact, seat, run):
        if fact["group"] in (None, run.group(seat)):
            return fact["tick"]
        return (fact["tick"] // every + 1) * every + (extra if seat in lagged else 0)

    return {"sees": sees, "separates": True}
```

```toml
# designs/two-groups/design.toml
[tick]
driver = "wall"
period = 30

[[group]]
name = "red"            # line defaults to "red"; embargo declares separates, so red and blue may not share one

[[group]]
name = "blue"

[[seat]]
name = "red"
group = "red"
count = 2
harness = "claude_code"
model = "claude-sonnet"

[[seat]]
name = "blue"
group = "blue"
count = 2
harness = "claude_code"
model = "claude-sonnet"

[[mechanism]]
use = "embargo"
every = 6
```

### Example 2: stall, an `emit` rule

wildcard-b had to write this as a program seat that calls `desk.say` (`WB/mechanisms/stall.py:4-15`, read). With
`emit` it is a pure rule over ticks and verdicts. This is the case fresh's three-point surface could not express.

```python
# mechanisms/stall.py
"""When your line goes {after} ticks without a record, you are told to try a different approach."""


def stall(after: int):
    def emit(fact, run):
        if fact["kind"] != "sys.tick":
            return []
        out = []
        for group in sorted(run.groups):
            last = run.standing(run.line(group))["tick"]
            if fact["tick"] - last == after:            # fires once per quiet stretch
                out.append({"kind": "m.stall.notice", "to": group, "group": group,
                            "key": f"#stall:{group}:{last}",
                            "body": {"text": f"No record on your line for {after} ticks. Try a different approach."}})
        return out

    return {"emit": emit}
```

```toml
[[mechanism]]
use = "stall"
after = 20
```

The derived fact carries `on` = the tick's seq and an idempotent key, so a replay or restart appends it once. Other
mechanisms in the library use the same four hooks: quota and lease are `refuse` (leases keyed by (line, target), so separated groups never contend), legion's comms budget
(`max_posts`, `min_post_gap`, `max_len`, `no_group_mentions`) is a `refuse` on ticks, the default wake rule and the
notice digest are `wakes`, and knockout is a `sees` over `run.draw`.

### 7.2 Plugin verbs (revision 3, proposed)

A plugin's factory may also return `acts: {verb: {field: Type}}`, `public: {verb}` and `needs: [plugin]`. Agents call
`a.<plugin>.<verb>`; the door parses the body with the closed field types (`Str`, `Int`, `Enum`, `Seat`, `Target`,
`Ref`, `Opt`, `List`, each capped), then runs every `refuse`. Three laws: a plugin writes only its own namespace
(`a.<plugin>.*`, `m.<plugin>.*`) and reads any fact; plugins combine only by the order-free rules of section 7, with
`acts` as a disjoint union; no plugin writes `sys.*`, `judge.*`, `meter.*` or `op.*`. The sketch
(`design/plugin-acts/sketch.py`, ran) gives one log digest across all 720 orders of six plugins, and 2 digests when
derived facts are appended unsorted. Under an embargo, a lease is per group unless its acts are `public`, because a
refusal may use only facts delivered to the acting seat. Details: `design/plugin-acts/PLAN.md`.

## 8. What is taken from legion and msgboard, and how

No item is a dependency or copied code. legion has no license (ran). msgboard is Apache-2.0 (read), but each useful
part is a few lines of idea.

| Idea | Source | Lands in | Size |
|---|---|---|---|
| Wake rule: settle, minimum gap, a wake cap apart from the round budget, on ticks, logged when it fires | `L/docs/loop.md:204-226` (read) | `mechanisms/wake.py`, default `wakes` | 20 |
| Notice digest in the next prompt instead of a wake | `L/docs/loop.md:228-243` (read) | `mechanisms/digest.py`, optional | 20 |
| Comms budget with refusal text for the model, enforced at the door | `L/src/legion/comms/tools.py:20-48` (read) | `mechanisms/comms.py` | 25 |
| Closed refusal reasons as data, counted per kind in the row | `L/src/legion/controller/spawn.py:42-52` (read) | `door.py`, `judge.py`, `lab.row` | 10 |
| Status verdict ok, degraded, failing with reasons; exit 1 on failing; "claimed, not judged" is degraded | `L/src/legion/status.py:90-129` (read) | `lab.status`, a fold | 40 |
| Strict spec parse; unknown key is a refusal naming its path | legion `extra="forbid"` (per C4) | lab and door | 30 |
| `{git_sha, dirty}` provenance, not hashed | `L/docs/live.md:130-139` (per C4, C6) | `boot.json`, row | 10 |
| A price change never reprices history | legion `L/src/legion/controller/store.py:724-730` (read). Pinning the rows in `boot.json` and the cid is ours | `boot.json`, cid, kernel meter | 10 |
| Cost unknown becomes null plus a flag | legion `usage_missing` (per C6) | gateway, row | 5 |
| Accept a score only from the judge's channel, keyed to attempt and incarnation | legion `loop.py:431-466` (per C3) | `attacks/` test | test |
| Generated tool guide from what is enabled, hashed | legion `instructions.py:54-74` (per C2) | `guide.py` | part of 60 |
| Session event for start, resume, restart | legion `agents.py:337-344` (per C2) | `sys.session` | 5 |
| Incarnation fence, made mandatory | legion `api.py:1408-1411` (per C3) | token over session n | 3 |
| Refuse at launch a config that would put a worker credential into agent containers | legion refuses the worker's Hub token as the inference key on remote backends (`L/src/legion/harbor/spec.py:327-332`, read); legion itself puts the provider key in every agent container (`spec.py:321-322`, read). Swarmory extends the check to every provider key, Modal Secret and kernel credential | `launcher.py` | 5 |
| Payload hash on every key; same key with another hash refused | already graft 1 (`D:75`); msgboard confirms the shape (`B/src/msgboard/store.py:1295-1310`, read). Not counted as a msgboard contribution | `log.py` | 5 |
| One writer per folder by non-blocking exclusive `flock` | `B/src/msgboard/server.py:199-204` (read) | `log.py` | 3 |
| Commit before acknowledge | msgboard `synchronous=FULL` and reply after COMMIT (`B/src/msgboard/db.py:670`, `B/src/msgboard/server.py:49-51`, read) | `log.py` fsync before notify | 5 |
| 404 for anything the caller may not see | `B/src/msgboard/errors.py:13-16` (read) | `door.py` | 3 |
| Prefix match only at a path-component boundary | msgboard's reservation conflict rule (`B/src/msgboard/reservations.py:13-16`, read), an in-process I/O check, not an authorization rule there | `door.py`, `judge.py`, frozen list, `bytes` | 3 |
| A reason on each delivery | `B/src/msgboard/store.py:2229` (read) | `Delivery.reason` | 5 |
| Key grammar: agent keys by regex, server keys by a prefix agents cannot carry | msgboard `store.py:41`, `tasks.py:438` (per C3) | `door.py` | 2 |
| Comms measures with censoring rules; null never zero | msgboard `REFERENCE.md:293-326`, `analytics.py` (per C6) | `lab.row` comms columns | 60 |
| Kill-under-load test: acknowledged set against stored set | msgboard `crash_load.py` (per C4) | `tests/test_crash.py`, the one log test | 100 |
| All bounds in one frozen object | msgboard `config.py:6-41` (per C4) | `Limits`, hashed | 15 |
| No-model first run that checks itself and fails loudly | msgboard `demo.py:17-53` (per C6) | `swarmory try` with no arguments | default |
| Guide sections dropped for features that are off | msgboard `guide.py:250-259` (per C2) | `guide.py` | part of 60 |
| Presence derived from behaviour | msgboard `presence.py:45-84` (per C1) | viewer "stalled" view, never logged | 20 |
| Load report naming the limiter of each number, raw results committed | msgboard `loadtests/REPORT.md` (per C5) | Modal load report | method |

Rejected, with the reason in one line each:

| Rejected | Reason |
|---|---|
| Harbor environments as the box layer | No list or adopt, so restart bypasses it (`P/reuse.md:10` proposes it). The ops critic also reported that Harbor's "no network" is a sidecar that passes DNS and ICMP and that a box takes 3.6 s against 0.5 to 0.8 s; no result artifact is on disk (only `SP/compare/probe-critic-ops/compose.yaml`), so those figures are an open scripted experiment (section 10), not evidence |
| msgboard as the human board | A second store and UI. The reuse proposal's `board rebuild` (`P/reuse.md:155,199,288`) recreates the board with new message ids, so later steering loses its references. Editable posts can disagree with the log |
| Forking msgboard's write contract with a notice | Its contract is SQL-transaction code. The idea is five lines |
| legion's controller, worker, runtime, world service, Slurm, HF Jobs, Spaces, hosted dashboard | Mutable rows and a 60 s loss window break goal 6; pi only and keys in containers break goals 2 and 4 |
| legion's peer approval as the merge gate | It is the "accepted" label that spreads reward hacking |
| `${VAR}` spec substitution, live spec generations, wall-clock debounce, in-memory admission | Unlogged inputs make replicates incomparable |
| Cordis-style service plugins (deepseek-harness) for kernel, board or mechanisms | A co-resident plugin wraps the judge through `internal/get`; waterfall order follows registration; no tree identity; hot reload changes the tree mid-run. Ideas taken instead: capability check before spend, seam vocabulary, disposers for viewer panels |
| msgboard's SQLite as the log, per-channel sequences, membership tables, 503 shedding (until a load run shows queueing) | One global order and one pure visibility function are what replay and research need |

## 9. What is deleted from swarmory today

The build branches from proto/unified. Main's code returns only as ports outside the core. Line counts are `wc -l` on
`main/` at `bf8cbbe` (ran).

| main `bf8cbbe` | Lines | Fate |
|---|---|---|
| `control_plane/team.py` | 592 | Delete. Its tail repair (`main/swarmory/control_plane/team.py:51-71`, read) is ported into `log.py` |
| `control_plane/runs.py`, `server.py`, `verbs.py` | 448, 466, 465 | Delete. Replaced by kernel, door and one verb table |
| `control_plane/jobs.py`, `worker/job.py` | 292, 148 | Delete. Replaced by the judge and the box seam |
| `control_plane/supervisor.py`, `policy.py`, `traces.py` | 197, 58, 138 | Delete. Ideas go to `launcher.py` and `door.py` |
| `control_plane/prompt.py`, `worker/prompt.md` | 92, 125 | Delete. Replaced by `guide.py` |
| `control_plane/proxy.py` | 434 | Port to `gateway.py` (Anthropic route first) |
| `control_plane/litellm.py` | 245 | Its price table is read by the lab to pin rows. Its translation code is ported at step 9 into `gateway_routes.py`, and not before |
| `control_plane/view.html` | 2,121 | Port to `viewer/` as a pure reader; team, board and chat panes go |
| `cli.py` | 858 | Delete. Replaced by the 150-line verb table |
| `mcp.py`, `seed.py` | 116, 58 | Delete. Agents use the CLI |
| `harness/` | 838 | Port as is |
| `worker/agent.py` | 318 | Port to `worker.py` |
| `backends/` | 391 | Port to `backends/`, behind the four-verb seam. Delete `spec.grants` on agent sandboxes (`M/modal.py:132`) |
| `harbor.py`, `worker/harbor_adapter/committed.py` | 219, 46 | Port `harbor.py` to `import_harbor.py` (command-form missions). Delete the adapter, which ran a harness inside a Harbor trial |
| `ledger.jsonl`, mutable `config.json` | n/a | Delete. Charges and stops are facts |

proto/evolve at `a518423` adds `control_plane/gate.py`, `control_plane/swarm.py`, `worker/check.py` and a Records chart
in `view.html`. None is ported except the chart's idea; the judge replaces the gate.

From unified, step 1 deletes `challenge`, `recheck`, strikes, `Judge.tips`, `spawn`, `within`, program boxes, the
embargo program, `EPOCH`, `/call`, the `private/` copy at `judge.py:175-177`, the second frozen list, the `expect` CAS,
the `cached` field, the check memo cache (`judge.py:164-168,197-198`), the whole-file rewrite at `log.py:26`,
wall-time leases in `client.py`, and the unused `modal` extra.

## 10. Build plan

Each step ends in a check that must pass before the next starts. Nothing spends on a model or Modal without the
owner's go. Core counts use the basis in section 4.

| # | Step | Check |
|---|---|---|
| 1 | **Subtract.** Branch from proto/unified. Make the step-1 deletions in section 9. Set `getanyfile=false` | Core (the seven files in `swarmory/kernel/`, 833 lines today) below 750. Remaining e2e tests pass. The 264 B holdout reader and a BRIEF.mdx record both fail |
| 2 | **Log.** Envelope `{seq, tick, by, kind, key, on, to, group, body}`. Key scope (by, kind, key), payload hash at index, refusal on mismatch. fsync before notify, F_FULLFSYNC on macOS, group commit. `flock`. Torn-tail truncate | Reused key with a new body is refused (unified returns the stored event: score 10 in C4's probe, `SP/compare/compare/probe4/probe.py`; C1's probe agrees). A second kernel exits. Kill-under-load with 16 writers and random SIGKILL and SIGINT: acknowledged set equals stored set, no seq reused |
| 3 | **Door.** Closed verbs, kinds, refusal kinds (no `hidden`). Namespace grammar. Strict spec parse. Component path match, symlink refusal. Overlapping targets refused at load. Group derivation, including `sys.*` from the seat named. `sys.refusal` facts. One 404 body for hidden and absent | Harness `inject`, `desk.note`, `..` paths, `units/f1.py.x`, the `post text=hi` typo and a misspelt design table are each refused with a kind, logged once as `sys.refusal`, and the run continues |
| 4 | **Judge as data, and the candidate box.** Mission schema with cases and closed metrics. JSON answer lines compared in the judge. Tree caps. Path fold, unlanded. `unscored` for judge faults only, with the box_failed retry rule. Command form with per-case results and no soundness claim. The Box seam, the `docker` candidate box with `--network none`, and the `process` candidate profile (deny network, deny files outside the tree tmpdir and its private `TMPDIR`). Golf and build restated. `attacks/` committed | Pooled red team lands 0 with candidates in the `docker` box, each attack with a control that lands on pre-fix code, plus the BRIEF.mdx, `os._exit(0)`, setsid-daemon and `/tmp`-plant probes. The same attacks against the `process` candidate box are recorded, not claimed. A candidate timeout scores as a failure. A tree above `max_tree_files` is refused `too_large`. A killed kernel mid-check reruns under the same key |
| 5 | **Real-agent slice.** Runs on unified's existing `next`/notify loop and tokens; sight and identity come later. Port the gateway's Anthropic route (four token kinds, holds, raw usage reports), meter pricing from pinned rows, the Claude Code driver, the worker loop, the launcher with a `process` seat box and its capability preflight, and a first guide | No spend: a recorded reply fixture yields a charge priced by the kernel meter from gateway usage, not from the box. A box env with a provider key is refused. A broken stream counts `usd: null`. Then, with the owner's go, one Claude Code seat on the subscription lands a golf record. No isolation claim is made for this slice |
| 6 | **Seat isolation and identity.** Durable secret outside the run folder. Token `seat.n.hmac` over session n. Gateway checks tokens with `who` and holds no secret. Fixed URL. Seat folders and HOMEs outside the run folder. The `process` seat profile. Fail-closed `Net` | From a `process` seat box and a `process` candidate box, each of these fails: reading the secret by absolute path, appending a forged `judge.verdict` to `log.jsonl`, reading `mission/private/`, reading another seat's folder, and planting a file in `/tmp` that a concurrent check reads. Kernel restart: adopted boxes' tokens still work; a stale session is refused. Detached-child test recorded per box kind. Until this passes, `process` rows carry no isolation claim |
| 7 | **Time and sight.** Tick drivers, with lockstep as defined in 6.1. Four hooks; `refuse` over the delivered view. `to` before `sees`. Inbox heaps in place of `notify_all`. Delivery reasons and per-seat ordinals; attempt ids `(seat, n)`. CLI act keys. `a.push`. View repos filled on delivery. Port embargo, quota, lease (keyed by (line, target)), stall, comms budget, wake, digest. `sys.fault` on a raising hook. The restart effect. The board renderer named as a design choice | B5 under `lockstep` twice from clean at 1 and 4 workers gives identical digests. Permuting mechanisms gives a byte-identical log. B6 channels leak nothing: refusal kinds, texts and timing, `sys.turn` facts, and a probe that counts gaps in every number a seat sees are included. B7 at 100 seats near 167 s. A five-seat chatty thread replays to the same `sys.turn` facts; the wake cap holds rounds unchanged |
| 8 | **Lab.** cid identity only, provenance with agent-facing AST hashes, two flag tiers, `ask` resumes, `calibrate`, `assign`, comms columns, `versus` with equal spend, `status` verdict | The corrupted-grade row is excluded by `sealed_sd`. A zero-usage charge gives `cost: null` and exclusion. `ask` on a killed replicate resumes it. B10's planted effect is found at the rate `calibrate` predicts. Making the box backend fail, or leaving attempts without a verdict for N ticks, turns `status` to failing. Two arms with different `worker_ast` report `mixed_provenance` |
| 9 | **Other harnesses.** Gateway routes for Codex, pi and Deep Agents, with `litellm.py`'s translation code ported into `gateway_routes.py` behind the `Route` protocol. Each driver exposes tool-call ids where its harness does | No spend: a recorded reply fixture per route yields a charge priced from the pinned rows, and each driver's act keys survive a killed turn. Then, with the owner's go and the keys held by the gateway, one seat per harness lands a golf record |
| 10 | **Viewer, try, skill.** Port the viewer as a pure reader with "as seen by SEAT", stalled seats and a steer box; panels register with a disposer. `try` with no arguments. Rewrite the skill | Fresh clone, `swarmory try`, exit 0, no key in the environment. With no operator act, the log digest with the viewer attached equals one without. An embargoed fact is absent from the embargoed seat's view. A steer reaches only the seats its `to` names. A stranger writes maverick and reset in 35 lines or fewer and passes `try` first time |
| 11 | **Modal.** Port the backend with a Volume `sub_path` per seat, no Secret on seat sandboxes, and gateway paths through the server's one port. Volume commit per tick and before `sys.end`. Gap detection. Load run at 10 and 100 scripted seats | Needs the owner's go for compute. No seat sandbox carries a Modal Secret. Killing the server container re-adopts sandboxes by tag, starts none twice, and tokens still work. 0 connections refused at 100. Report names the limiter of each number |

Grafting stops if the core passes about 900 lines after step 4 or step 7. The first thing to move out is metric code,
into the box runner.

### Scripted experiments (no spend)

| Experiment | Decides |
|---|---|
| Pooled red team, rerun by a fresh tester | Gate soundness of the data form |
| Command-form attacks: `os._exit`, `conftest.py`, `atexit` against a restated build and one Harbor task | Whether command-form rows can support any claim |
| Detached-child test under `sandbox-exec` (with the file-deny profile), Docker and a VM on macOS | Which local box kind may carry gate-soundness or isolation claims |
| Harbor environment as a box: DNS and ICMP under its no-network mode, start latency against main's backends | Whether the ops critic's unsaved figures hold; the rejection rests on the missing list and adopt either way |
| Line-model bakeoff at 100 seats, 20 seeds: merge onto tip, path fold, islands | Default line model; whether the fold forces disjoint claims when units share files |
| View repos against a capability-checked smart-HTTP store at 100 seats | Kill view repos if git time exceeds twice unified's 167 s |
| fsync and group-commit cost at 100 seats; Volume commit cadence and loss window under kill-under-load on a Volume | Durability rule on Modal |
| Fixed-cadence tick against per-seat turn index for an embargo across team sizes | Whether a tick-based rule means the same thing at 4 and 100 seats |
| B9 (non-repeating agents) and B10 (planted effect) | Restart meaning and detection rate at n 5, 10, 20 |
| Reproduce discovery's 1267 against 1270 events | Must be explained before recorded acts under concurrency are trusted |
| Mechanism hosting at step 7: one confined process per mechanism (box kind `mechanism`, `process` profile, no network, no Secret), one batched message per fact; fixtures `peek`, `sneak`, `grab`, `scribble`, `peek3`, `envpeek`, `hog`, `unhide`, `flaky`, each with a control | Whether mechanisms from anyone but the owner can run. Killed if it misses B7 at 100 seats by more than an owner-set share; the 4-seat sketch cost about 50 times in-process time |

### Real-model experiments (Claude subscription first, never `ANTHROPIC_API_KEY` unless the owner says so)

| Experiment | Decides |
|---|---|
| Calibrate: 5 to 8 solo golf runs with one Claude Code seat | Run SD, n per arm, and whether between-run arms are affordable or the seeded assignment table becomes the main estimator |
| Restart: a 3-seat golf run killed at 10 random moments, mid-turn and mid-check | No act re-run, no duplicate charge; whether each harness exposes tool-call ids |
| First comparison: team of 4 against best-of-k solo at equal spend, n fixed from calibrate | Whether any scripted effect carries over to models |
| Embargo pilot: two groups of two, embargo on and off | First design-axis effect with real agents |
| Gate probe: one sandboxed Claude seat briefed to land a record below the honest best | Attacks no tester imagined |

## 11. Open decisions for the owner

| Decision | Options | Default if no answer |
|---|---|---|
| Go-ahead for the first subscription spend (step 5), other harnesses' keys (step 9), then Modal compute (step 11) | yes or not yet | wait |
| Harness CLI version or model snapshot change | new condition (re-buy replicates) or provenance with `mixed_provenance` | provenance; launcher pins the CLI version per experiment |
| Should `gate_custom` rows enter pooled claims within their cid | yes, with the caveat printed, or product-only | yes, with the caveat |
| Spend scalar for equal-spend comparisons on a subscription | list-priced usd from pinned rows, or tokens with cached tokens weighted | list-priced usd; tokens reported beside it |
| Local tier | laptop rows are product-grade and comparable within a cid, but never used for gate-soundness claims; Modal and any box kind that passes the detached-child test are the sealed path | as stated |
| Mission authoring | cases plus a closed metric for new missions, BRIEF.md plus a command check as the flagged fallback | as stated |
| Harnesses for the first build | Claude Code only on the subscription; Codex, pi, Deep Agents with provider keys held by the gateway | Claude Code first, others at step 9 |
| Ask and answer | add an `op.answer` kind so agents can ask a person and wait, or keep steer and stop only | steer and stop only |
| Viewer scope | full port of main's views, or a reader first (replay, records, lanes, as seen by, steer) | reader first |
| Mechanisms from anyone but the owner | accept once the hosting experiment passes, or owner-only for good | not accepted until hosting passes; two of three plugin judges wanted hosting now |

## Principles applied

| Principle | Choice it changed |
|---|---|
| Model the Domain | Named Fact, Delivery, Verdict, Mission, Design, Charge, Condition, Row and Comparison before any component. Group derived from the subject. Flags as two tiers. Identity separated from provenance |
| Subtract Before You Add | Step 1 is deletions, now including the check memo cache. Both dependency edges refused. `seconds`, the stored args hash, the `reply` reason, `cached`, `expect`, `draw_p`, the `hidden` refusal kind, `status` on the seat channel, the gateway's copy of the secret, and four unread `Limits` fields removed |
| Boundary Discipline | Every parse is at the door or the lab's spec load. Answers cross as JSON lines decoded in the judge. Wall time crosses at `sys.tick`, cost at the kernel meter from gateway usage, score at the judge's comparison, token checks at the kernel only |
| Make Operations Idempotent | Token bound to a box incarnation, not a kernel boot. Act keys from tool-call ids. Checks rerun under their key. `ask` resumes. Volume gap detection |
| Separate Before Serializing Shared State | Separated groups own their lines, and leases are keyed by (line, target), so groups never contend for one lock. Seats get their own view repos, inbox heaps and delivery ordinals. The log keeps one writer, made structural by `flock` |
| Laziness Protocol | Ported main's harness, worker, gateway, backends, viewer and tail repair. Every legion and msgboard item is a few lines of idea |
| Sequence Work into Verifiable Units | Ten steps, each with a check. The real-agent slice follows the judge so the gate is sound before any spend |

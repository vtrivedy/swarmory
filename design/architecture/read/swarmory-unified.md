# Catalog: the tournament's decided design (proto/unified plus twelve grafts)

The owner wants to compare swarmory's decided direction against legion and msgboard, keeping swarmory's unique goals
in view, and then decide what to build. This file catalogs the decided direction as one design on twelve dimensions.
It is a reader's catalog. Nothing here was changed, and no model, key or deploy was touched.

## How to read it

| Mark | Means |
|---|---|
| read | I opened the file and saw the code or text at that line |
| ran | I executed a command and saw the output (only `ls` and `grep` listings; no bench, no tests) |
| inferred | A conclusion I drew, or a planned graft that exists only as a row in DECISION.md and in another branch |
| EXISTS | The part is code in `proto/unified @ b5713f3` |
| GRAFT n | The part is planned. It is row n of the graft table (DECISION.md:227-240). It is not in unified's code |

Path prefixes: `W` = `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-8`.
`P` = `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/protos`.
Bare `PROTO.md` and `TEST.md` mean `P/unified/PROTO.md` and `P/unified/TEST.md`. `DECISION.md` is `P/DECISION.md`.
Bare `log.py`, `judge.py`, `run.py`, `store.py`, `caps.py`, `meter.py`, `__main__.py` are under `W/swarmory/kernel/`.
`client.py`, `lab.py`, `cli.py` are under `W/swarmory/`.

Bench numbers are quoted from PROTO.md, TEST.md and DECISION.md. I did not rerun them. All of them come from scripted
agents (DECISION.md:160, read).

## The design in one table

| Part | In unified today (EXISTS) | After grafts (GRAFT, inferred) |
|---|---|---|
| Truth | One `log.jsonl`, kernel-stamped envelope, CAS and per-author key | Keyed append-if-absent on (type, key) with an argument hash; one writer; logical time |
| Visibility | Capability table per role; read filter in `/read`; `hideRefs` in git | `deliver_at(fact, seat)` as the only read path; one bare view repo per member |
| Mechanisms | Long-lived programs holding a token, polling the wall clock | In-process pure rules, commutative composition (max with None, AND, first refusal) |
| Work | Targets in `mission.toml`; attempts; server-side merge; conflict refused | Path fold: line = seed plus holders' paths; a conflict is scored as unlanded |
| Judge | Gate measures first and compares in its own process; `private/` copied into candidate cwd | Candidate in a fresh box, no network, `private/` never in its cwd |
| Restart | Fold the log, reconcile refs, requeue pending, restart boxes | Agent acts are recorded input events; agents are never re-run |
| Lab | `condition`, `row`, `best_of_k`, `versus`, `plan`, `ask` | AST-hashed conditions, `calibrate`, fixed n, `assign` with propensities, sealed-SD flag, `try` |
| Real agents | None. No harness driver, no gateway, no Modal, no viewer | Not in the graft table. Named as real-model experiments only |

## D1 Core data model and source of truth

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| One append-only JSON-lines file is the only truth of a run. State is a fold over it | EXISTS | log.py:1-3, 16-27 (read); run.py:47-50 (read) | Stated: "A run is a fold over one append-only log" (PROTO.md:5, read) | Serves goal 6 (replay) and goal 1 (a run folder is its own export). No database. Fits "small core" |
| The kernel stamps `seq, at, by, topic, key` and strips them from bodies | EXISTS | log.py:9, 41-43 (read) | A body cannot forge authorship | Graft 2 keeps this. Envelope overwrite was found in three other prototypes (DECISION.md:230, read) |
| `sys/`, `judge/`, `meter/` topics are written only by the kernel | EXISTS | run.py:25 (read); __main__.py:72-77 (read) | The record cannot be written by an agent | Goal 2. This is the rule that stops an "accepted" label from being forged |
| Events are untyped beyond the envelope. `type` is a free field in the body | EXISTS | judge.py:43-61 dispatches on `ev.get("type")` (read); __main__.py:77 passes `req["body"]` through (read) | Inferred: smallest kernel | A gap. Graft 8 adds a closed verb and fact-kind schema parsed at the door (DECISION.md:236, read). Two forgeries elsewhere came from the missing parse |
| Idempotency key is per (author, key) and returns the first event whatever the new arguments are | EXISTS | log.py:33, 37-38 (read) | One retry mechanism for everything (PROTO.md:242-244, read) | A reused key with different arguments returns a stale event. GRAFT 1 stores an argument hash and refuses (DECISION.md:229, read; that unified has the same exposure is inferred from log.py:37-38) |
| Compare-and-set on a topic's last seq (`expect`) | EXISTS | log.py:39-40 (read) | Leases without a lock service (PROTO.md:245-247, read) | Graft 1 makes keyed append-if-absent "the only log write". Whether `expect` survives is not stated (inferred open point) |
| `at` is wall-clock `time.time()` | EXISTS | log.py:41 (read) | None stated | Replays differ in `at`. `Kernel.state()` omits times to compensate (run.py:160-161, read). GRAFT 3 replaces it with logical time (DECISION.md:231, read) |
| A line tip is held twice: `Judge.tips` and the git ref | EXISTS | judge.py:39, 52, 59 (read); run.py:53-55 (read) | Avoids a git call under the lock (TEST.md:149-153, read) | To be deleted in build step 2 (DECISION.md:296, read). Minimize Reader Load: derive, do not sync |
| The git store is a second store, reconciled to the log on boot | EXISTS | run.py:51-55 (read) | The log wins; refs are derived | Goal 6. Graft 9 adds one bare repo per member, also derived |

Data shape after grafts (inferred): `Fact = {seq, tick, by, topic, type, key, args_hash, on, ...body}` with `type` from a
closed set, `on` the cause (graft 11), and judge kinds in a namespace agents cannot write.

## D2 Agent coordination and communication

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| Communication is appends to topics. Chat, DMs and boards are topic names, not kernel features | EXISTS | W/designs/flat/design.toml:5-7 (read); PROTO.md:207 (read) | Core line: a part is core only if two arms could not be compared without it, or an agent could game through it (PROTO.md:205-207, read) | Goals 1 and 5. Communication topology is the thing a researcher varies, so it is data |
| Who sees what is a capability list per role, with `{self}`, `{cell}`, `{line}` filled per box | EXISTS | run.py:90-93 (read); W/designs/embargo/design.toml:4-7 (read) | "Who-sees-what is a capability table, so the embargo design differs from flat by data" (PROTO.md:240-241, read) | The research variable costs a diff to a table |
| Read is a long-poll, filtered per box by `read` caps, capped at 30 s | EXISTS | log.py:50-60 (read); __main__.py:80-87 (read) | Inferred: wake without a push channel | No mentions, threads, presence or server-side unread cursor. The client carries `after` (client.py:55-56, 100-106, read). `@all` is plain text (W/designs/audited/programs/stall.py:21, read) |
| Cross-cell news goes through a mechanism: the embargo program sets `refs/pub/AGENT/ATTEMPT` and appends to `to/AGENT` | EXISTS | W/designs/embargo/programs/embargo.py:33, 56 (read); PROTO.md:87-149 (read) | A mechanism holds a token like an agent | Rejected by the panel as the mechanism form. It polls `time.time()` (embargo.py:33, read), which the panel names as the cause of the B5 sign flip (DECISION.md:210, read) |
| `deliver_at(fact, seat) -> tick or None` becomes the only read path between agents. Rules compose by max; any None wins | GRAFT 4 | DECISION.md:232 (read); P/wildcard-b/PROTO.md:33, 112-122 (read) | Embargo in 6 lines, B8 in 20; order-dependent rivals gave 0 of 8 or 8 of 8 by filename (DECISION.md:232, 253, read) | Goal 1: every delivery is a logged row, so exposure is measurable and a knockout is one rule. Open: two visibility structures, caps and `deliver_at` (DECISION.md:334, read) |
| Documented side channels: seq gaps and a global attempt counter | EXISTS | PROTO.md:191-194 (read); judge.py:76 `a{len(self.attempts)}` (read) | Documented, not closed | A small leak for embargo experiments. Per-seat delivery would remove seq gaps (inferred) |

## D3 Work allocation and task model

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| A mission is a table of targets. No mission kinds. A target with `better` is scored; one without lands when it passes | EXISTS | W/missions/golf/mission.toml:1-13 (read); W/missions/build/mission.toml:1-65 (read); judge.py:151-153 (read) | Model the Domain: golf and build share one judge path (PROTO.md:240, read) | Goals 1 and 3 with one code path. A build is six targets with `needs` |
| Dependencies are `needs`, enforced at submit | EXISTS | judge.py:133-135 (read) | The judge refuses early work | Sound ordering without a planner |
| An attempt may touch only its target's `paths`, and no `frozen` path | EXISTS | judge.py:122-132 (read) | Gate soundness | The frozen set is stated twice: `mission.toml` and `gate.py` `MISSION` (W/missions/golf/private/gate.py:10, read). The panel rejects a frozen set stated in more than one place (DECISION.md:251, read) |
| Claims are leases: a CAS append on `board/TARGET` with a wall-clock `until`, in the client | EXISTS | client.py:68-78 (read) | "Leases are a compare-and-set append, not a lock service" (PROTO.md:247, read) | Userspace, so allocation is a design variable. Uses `time.time()`, so graft 3 must cover it. Leases are advisory: PROTO.md:174 reports 2 unleased attempts (read) |
| The judge merges an attempt onto the line tip server-side. A textual conflict is refused | EXISTS | judge.py:140-144 (read) | A stale base cannot revert anyone (PROTO.md:272-273, read) | Tester: 10 of 10 mavericks refused on a shared single-file line (TEST.md:111-124, read). 67 to 75% conflict share at 100 agents (PROTO.md:179; TEST.md:41, read) |
| Path fold: an attempt contributes only its target's paths; the line is seed plus holders' paths; a conflict is scored as unlanded | GRAFT 6 | DECISION.md:234 (read); P/claims/PROTO.md:31-32, 48, 249 (read) | Frozen, `.gitattributes`, rename and orphan attacks become inert | Removes `stand` events and both frozen lists. Open: does it work when units share files (DECISION.md:333, read) |
| Cells own lines; a cell has a budget | EXISTS | W/designs/embargo/design.toml:9-17 (read); run.py:73-77 (read) | Groups as data | Islands (one repo per group, no shared main) stay an open avenue (DECISION.md:278-279, read) |

## D4 Agent runtime, harness abstraction and tools

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| A box is a local subprocess with `SWARMORY_URL`, `SWARMORY_TOKEN` and a scrubbed env | EXISTS | run.py:28, 146-158 (read) | Agents and programs are the same kind of thing | Harness-neutral in principle: a seat is any `cmd` (W/designs/flat/design.toml:9-14, read) |
| The agent surface is a CLI over eight HTTP calls plus git | EXISTS | __main__.py:1-11, 106-112 (read); cli.py:1-9, 62-75 (read) | Inferred: a CLI works in any harness with a shell | Goal 4 by construction. No MCP server; it was deleted (PROTO.md:9-11, read) |
| No real harness driver exists. The Claude Code, Codex, pi and Deep Agents drivers and the model proxy were deleted and not rebuilt | EXISTS (as absence) | PROTO.md:222-224 (read); ran `grep -rn "getanyfile\|harbor\|modal" W/swarmory`, no hits | Stated: stubbed | The largest gap against goals 3 and 4. Not one of the twelve grafts. Harness's `claude_code` driver "has never run" and was rejected as speculative (P/harness/PROTO.md:15, 373, read; DECISION.md:258, read) |
| The supervisor restarts a crashed box, up to 5 non-zero exits, with backoff | EXISTS | run.py:172-174, 185-191 (read) | Inferred: flaky agents | Restarting a box re-runs the agent. The panel rejects restart by re-running agents (DECISION.md:249, read) |
| Agent acts become recorded input events; restart re-derives only pure policy and effects | GRAFT 5 | DECISION.md:233 (read); P/discovery/PROTO.md:54, 121 (read) | A non-pure agent diverged at event 3 when re-run | Goal 6 for real models. Blocked: discovery's B7 failure and 1267 against 1270 events is undiagnosed (DECISION.md:341-342, read) |
| `spawn` with caps attenuation exists with no non-test caller | EXISTS | run.py:132-144 (read); caps.py:25-26 (read) | Speculative | Deleted in build step 2 (DECISION.md:296, read). Laziness Protocol |
| A box exits when its parent kernel is gone | EXISTS | client.py:30-34 (read) | A restarted kernel never runs two copies | Works for the Python client only. A real harness process would need the same rule (inferred) |

## D5 Isolation, sandboxing and trust boundary

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| Identity is an HMAC token over the box name with a per-run secret | EXISTS | run.py:43-46, 123-130 (read) | No token table | Simple. The secret sits in the run folder beside the log (I opened no `secret` file) |
| Every HTTP call checks a capability; verbs are read, append, fetch, push, ref, submit, challenge, call, spawn | EXISTS | caps.py:3, 21-31 (read); __main__.py:58, 76, 92, 101 (read) | Boundary Discipline: checks at the HTTP surface and the hook (PROTO.md:248-250, read) | One uniform trust model |
| Git reads are filtered with `transfer.hideRefs` built from `fetch` caps; the store speaks protocol v0 only | EXISTS | store.py:5-7, 109-115 (read) | Protocol v2 serves any named sha (PROTO.md:261-263, read) | A real finding. Any design that hides refs in one store needs it |
| A pre-receive hook checks `push` caps and refuses a ref at objects the pusher did not send and cannot read | EXISTS | store.py:18-44 (read) | Closes push-then-fetch of a hidden sha | Needed `receive.unpackLimit=1` (store.py:115, read; PROTO.md:264-268, read) |
| Dumb-HTTP `getanyfile` is left on | EXISTS | store.py:111 sets `GIT_HTTP_EXPORT_ALL=1` and 109-115 set no `http.getanyfile=false` (read); DECISION.md:185, 209 (read) | Oversight | An advocate got a hidden blob by direct call. Fixed in build step 2 |
| One bare view repo per member, filled by the kernel. A hidden object is absent, not filtered | GRAFT 9 | DECISION.md:237 (read); P/wildcard-a/PROTO.md:21 (read); P/instrument/PROTO.md:189-191 (read) | Removes the dumb-HTTP and name-resolution leak classes | Cost: instrument spent 382.7 s of 425.8 s in git at 100 agents (DECISION.md:184, read). Open decision (DECISION.md:332, read) |
| Checks run as the same uid, in a temp folder, with scrubbed env and a process-group kill. No sandbox, container or other-uid worker | EXISTS | judge.py:169-193 (read); `boot.json` records `"sealed": false` (lab.py:44, read); ran `grep -n "sandbox\|uid\|container" W/swarmory/kernel/*.py`, no hits | Stated as local-only (PROTO.md:225-228, read) | A candidate can read the run folder by absolute path. Agents run as the same uid too (run.py:155, read) |
| Candidate runs in a fresh box: no network, no HOME on the scored tree, `private/` never in cwd, own pid namespace or container | GRAFT 7 | DECISION.md:235 (read) | Closes holdout reader, truncate, atexit, PATH shim, `/tmp` plant, setsid daemon | The form is undecided: `sandbox-exec` locally and containers on Modal, or one container form (DECISION.md:335, read). No prototype contained detached children |
| The kernel binds 127.0.0.1 | EXISTS | __main__.py:117 (read) | Local only | No remote agents today |

## D6 Verification, scoring and the gate

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| Every submit is an attempt with exactly one verdict. States: refused, scored, passed, struck, error. Never "accepted" | EXISTS | judge.py:69-81, 95-110, 115-116, 162 (read); PROTO.md:21 (read) | The "accepted" label carries contagion (brief, goal 2) | Goal 2. `state` is not a clean union: `scored` covers two cases (TEST.md:168-170, read) |
| The verdict pipeline is one function of eight ordered refusals, then merge, charge, check | EXISTS | judge.py:112-162 (read) | Boundary in one place | Dense but local (TEST.md:155-158, read) |
| The golf gate measures size before candidate code runs, runs the candidate in its own subprocess, and compares answers in the gate's process | EXISTS | W/missions/golf/private/gate.py:37-38, 45-46, 53-56 (read) | Nothing the candidate prints or leaves running can set the score (gate.py:1-3, read) | The reason unified won: 0 of 12 gate attacks landed (DECISION.md:166-167, 206, read) |
| That property lives in the mission's `gate.py`, not in the kernel. The kernel reads the last `SCORE` line and the exit code from the gate's output | EXISTS | judge.py:26, 194-196 (read) | Inferred: the kernel trusts the mission author's gate | Another mission's gate can be forgeable. "The judge was rewritten eleven times and deferred eleven times" (DECISION.md:267-268, read). The "one judge, missions as data" avenue addresses it (DECISION.md:274, read) |
| Three tiers: `try` (agents), `gate` (submit), `holdout` (sealed, after the run, k grades) | EXISTS | W/missions/golf/mission.toml:8-13 (read); judge.py:236-246 (read); run.py:205 (read) | Overfitting to the gate shows as the gate minus sealed gap (lab.py:100-102, read) | Goal 1 names a sealed holdout |
| The holdout is copied into the candidate's working folder | EXISTS | judge.py:175-177 (read); gate.py:41-44 (read) | Oversight | A 264 B solution read `private/gate.py` and passed all sealed grades (TEST.md:79-96, read). The top tier gives no signal until graft 7 lands |
| Gate results are cached by (tree, tier, target, cases), in memory | EXISTS | judge.py:166-168, 197-198 (read) | Identical trees are not rechecked | In memory, so no stale cache file can break replay. Harness hit that failure with a disk cache (P/harness/PROTO.md:415, read) |
| Challenge: a case that passes on the seed and fails on a landed attempt is added; landed attempts are rechecked and struck | EXISTS | judge.py:201-234 (read) | Dispute as a kernel verb | Rejected by the panel: dispute was griefed in every prototype that built it and must leave the core (DECISION.md:255, read). Open decision (DECISION.md:336, read) |
| A check in flight when the kernel dies runs again; it is charged once | EXISTS | run.py:70-71 (read); judge.py:147 (read); PROTO.md:234 (read) | Keyed charge | Correct for a deterministic check. A noisy check could give a different verdict on rerun (inferred) |
| Harbor verifiers | not addressed in the kernel | ran `grep -rn harbor W/swarmory`, no hits. Harbor appears only as carried-over skills: `W/skills/eval-factory`, `W/skills/running-harbor-jobs` (ran `ls`) | n/a | The eval-factory work is not connected to the judge on this branch |
| Pooled red team of every landed attack, each with a control on pre-fix code | planned experiment | DECISION.md:309 (read) | Kernel's B6 discipline: show the attack lands on plain git first | Build the Lever: an attack corpus a reviewer reruns |

## D7 Experiment specification and extensibility

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| A design is a folder: `design.toml` (roles as caps, cells, seats, programs, judge options) plus `programs/*.py` | EXISTS | W/designs/embargo/design.toml:1-40 (read); run.py:79-94 (read) | Everything a researcher varies is outside the kernel | Goal 5. Embargo 48 lines, stall 19, quota 2, no core change (PROTO.md:175, read) |
| An experiment is a TOML file: question, mission, arms (a design plus overrides, replicates), primary contrast | EXISTS | W/experiments/team-vs-solo.toml:1-18 (read); lab.py:131-147 (read) | The file alone gives the plan | Goal 1 |
| The condition id hashes mission bytes, design bytes, resolved design, budget, seconds and EPOCH | EXISTS | lab.py:24-30 (read) | Two runs compare only under one cid | It hashes raw bytes, so a comment edit orphans replicates. The kernel's own source is covered only by a hand-bumped EPOCH (lab.py:19, 29, read). GRAFT 10 hashes the syntax tree (P/instrument/PROTO.md:34, read) |
| `ask` launches only the replicates the run store lacks | EXISTS | lab.py:150-164 (read) | Idempotent launcher | n is fixed in the file, not from calibration. GRAFT 10 fixes n from `calibrate` |
| Mechanisms as long-lived token-holding programs | EXISTS, to be replaced | W/designs/audited/programs/stall.py:1-26 (read); client.py:100-106 (read) | Programs are "small" (PROTO.md:269, read) | Rejected: nondeterministic, about 170 lines for the tester's B8 (TEST.md:133, read) against 20 to 34 as in-process rules (DECISION.md:217-219, 254, read) |
| Mechanisms as in-process pure rules with commutative composition and a narrow surface | planned change to the base | DECISION.md:217-221 (read) | Deterministic replay; order cannot change the result | Judge 2 left it open: no tester attacked an in-process seam (DECISION.md:220-221, read). Researcher code would run inside the kernel process, which moves the trust line (inferred) |
| `try`: zero-spend dry run that fails if a mechanism never fired, replay differs, a leak occurs, or permuting mechanism order changes the log | GRAFT 12 | DECISION.md:240 (read); P/experience/PROTO.md:17, 44, 269 (read) | A stranger's B8 passed `try` on the first run | The commutativity rule becomes a check, not a convention |
| Design-as-program avenue (`act`, `check`, `sleep`, `gather` memoized in the log) | open avenue | DECISION.md:272 (read) | Composition order becomes visible control flow | Not chosen. A 150-line prototype with a stated kill condition |

## D8 Durability, restart, idempotency and replay

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| `Kernel(folder)` on an existing folder continues the run: fold, reconcile refs, requeue attempts without verdicts, restart unfinished boxes | EXISTS | run.py:1-3, 47-56, 70-71, 180-182 (read) | Opening a run is the same code as running it | Goal 6. Tester: 2 SIGKILLs, 9 of 9 state parts equal (TEST.md:38, read) |
| A torn last log line is dropped and the file rewritten at open | EXISTS | log.py:20-26 (read) | Crash mid-write | Sound. The file is flushed, not fsynced (log.py:44-45, read), so a power loss can lose events (inferred) |
| Every effect carries a key: verdict, challenge, strike, sealed, charge, end | EXISTS | judge.py:93, 108, 216, 232, 246 (read); run.py:120-121, 206 (read) | Make Operations Idempotent | The meter key had to be scoped by box; a replay test caught it (PROTO.md:274-275, read) |
| `stand` events carry no key | EXISTS | judge.py:233 (read) | Not stated | A kill between strike and stand could write a second stand on redo (inferred). The path fold removes `stand` (P/claims/PROTO.md:48, read) |
| Replay folds a copy of the export and returns `state()` without times | EXISTS | lab.py:68-74 (read); run.py:160-170 (read) | Audit from the folder alone | Replay folds recorded events. It does not re-run checks. Claims' `replay --recheck` does (P/claims/PROTO.md:162, read) |
| Multi-agent interleaving is not deterministic | EXISTS | PROTO.md:232-233 (read) | Free-running processes on the wall clock | B5 flipped sign between builder and tester, +34.5 against -23.7 (TEST.md:39, 43-50, read) |
| Logical time replaces the wall clock in embargo, leases and the deadline | GRAFT 3 | DECISION.md:231 (read); P/harness/PROTO.md:8, 43, 59 (read). Wall-clock sites: log.py:41, client.py:72-74, run.py:179, embargo.py:33 (read) | Three identical digests at 4, 4 and 1 workers | Goal 1: comparability needs it. With real models time is real, so the tick must come from recorded acts (inferred, ties to graft 5) |
| Seeded random-time SIGKILL sweep, plus SIGINT, replaces fixed-point kills | method carried over | DECISION.md:242-243 (read) | Experience diverged under SIGINT only | Build the Lever |

## D9 Infrastructure, deployment and scale

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| Local processes only. One kernel process per run: a threaded stdlib HTTP server and N checker threads | EXISTS | __main__.py:26-28, 115-126 (read); lab.py:48-51 (read) | Smallest thing that runs the bench | Zero runtime dependencies (W/pyproject.toml:8, read) |
| No Modal, HF Jobs, Slurm or Spaces backend | EXISTS (as absence) | PROTO.md:224 (read); W/pyproject.toml:10-11 keeps a `modal` extra with no code using it (read; ran grep, no hits in `W/swarmory`) | Deleted with the old backends | Gap against goal 3 ("locally or on Modal"). Not in the graft table. A leftover extra to delete |
| Scale evidence: 100 scripted agents, 115.58 s (builder), 167 s (tester), kernel peak 33 to 35 MB | EXISTS | PROTO.md:179, 198-201 (read); TEST.md:41 (read) | Checks moved outside the line lock; the listen backlog was 5 (PROTO.md:254-256, read) | Wall times are upper bounds on a machine with load average about 260 (PROTO.md:166-169, read). First to slow is the merge on one line |
| Checks run in parallel; only landing takes the per-line lock, with a retry if the tip moved | EXISTS | judge.py:95-110 (read) | Separate Before Serializing | The subtlest code in the kernel (TEST.md:160-161, read) |
| One shared line wastes most work at 100 agents | measured | 67 to 88% refused or stale in every prototype with a shared line (DECISION.md:278-279, 333, read) | Structural, not tuning | A line-model bakeoff is planned (DECISION.md:312, read) |

## D10 Inference, cost and metering

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| The meter is core. Every call and check is a charge event against a budget tree (run, cell, box) on usd, tokens, checks | EXISTS | meter.py:1-39 (read); run.py:117-121 (read) | No arm can outspend another (meter.py:1-2, read) | Goal 1: the cost vector and equal-cost baselines. `AXES` has no minutes axis (meter.py:5, read); wall seconds come from the row (lab.py:107, read) |
| A charge that would pass a budget is refused before the work | EXISTS | meter.py:31-36 (read); judge.py:145-149 (read) | Hard cap | The per-group check quota is one line of TOML (W/designs/embargo/design.toml:12, read) |
| Token counts are reported by the box through `/call` | EXISTS | __main__.py:99-103 (read) | Stub for the bench | An agent can under-report. A real gateway must call `charge` (TEST.md:172-174, read) |
| No gateway, no model proxy, one price entry (`scripted`) | EXISTS | lab.py:21 (read); PROTO.md:222-224 (read) | Deleted | Not in the graft table. Harness's gateway is a model that relays no bytes (P/harness/PROTO.md:374, read) |
| Subscription first for real-model experiments | planned | DECISION.md:173, 318 (read) | Owner's rule | The cost unit on a subscription is open: tokens counted at a proxy are the likely unit (DECISION.md:337, read). A proxy in front of a subscription login is itself unproven here (inferred) |
| Equal-spend more-samples arm in every comparison | GRAFT 11 | DECISION.md:239 (read); P/institution/PROTO.md:371 (read) | It caught a change that won at twice the cost and lost against best of 2 | Goal 1: solo best-of-k at equal cost becomes mandatory |

## D11 Observability, viewer, reports, measurement and analysis

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| One result row per run, a pure function of the export: outcome (gate, sealed, gap), cost, curve, forecast calibration, flags | EXISTS | lab.py:87-110 (read) | Same columns for every run | Goal 1 |
| Exact expected best-of-k and a bootstrap contrast | EXISTS | lab.py:113-128 (read) | Equal-cost solo baseline | The estimator reproduces; the conclusion at n=5 does not (TEST.md:43-50, read) |
| Forecast: `--expect` logged per attempt, calibration computed | EXISTS | lab.py:77-84 (read); judge.py:120-121 (read) | Agent self-knowledge as data | A design option, `expect = "required"` (W/designs/audited/design.toml:4-5, read) |
| No viewer, report, findings table or `calibrate` | EXISTS (as absence) | ran `ls W`: no `viewer/`; PROTO.md:229-231 (read) | Out of the prototype's scope | Gap against goal 3 (watch and steer in a viewer). Not in the graft table |
| `calibrate` prints the detectable effect at n 5, 10, 20; rows whose sealed SD exceeds calibrated noise are flagged and kept out of claims | GRAFT 10 | DECISION.md:238 (read); P/instrument/PROTO.md:122-125 (read) | The SD 217 corrupted row is the case the flag catches | Explain the Number as a tool. Calibrate printed 88.8, 62.8, 44.4 B on scripted agents |
| `assign` with logged propensities; within-run randomization | GRAFT 10 | DECISION.md:238, 282-283 (read). Unified's embargo already logs `p` (PROTO.md:127-130, read) | n from agents, not runs | Becomes the main estimator if 20 runs per arm is unaffordable (DECISION.md:339, read) |
| An `on` cause field on every derived event and the decide-rule hash on each decision | GRAFT 11 | DECISION.md:239 (read); P/institution/PROTO.md:74, 79-82 (read) | Revoke walked `on` to 203 stale rows | Audit: which input caused this effect |
| Per-box stdout goes to `boxes/NAME/out.log`; kernel output to `kernel.log` | EXISTS | run.py:147-154 (read); lab.py:50 (read) | Plain files | Enough for debugging. Not a transcript view |

## D12 Ease of use

| Decision | Status | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| One command with two audiences: `run, row, replay, ask` for researchers; `whoami, read, say, take, submit, challenge` for agents | EXISTS | cli.py:1-9, 50-75 (read) | Small surface | One flat flag set shared by all verbs (cli.py:34-41, read) |
| `uv run swarmory run MISSION DESIGN` creates the run folder and prints the row | EXISTS | cli.py:51-55 (read); W/README.md (read) | First run is one line | True for scripted agents only. There is no way to start a real agent |
| A mission author writes `seed/`, `private/gate.py` and `mission.toml` | EXISTS | PROTO.md:47-63 (read); W/missions/golf/mission.toml:1-13 (read) | Folder as mission | The author writes an executable grader, and gate soundness depends on writing it the way golf's is written (gate.py:1-3, read). No tester wrote a mission (DECISION.md:268, read) |
| No AGENTS.md, no `skills/swarmory/SKILL.md`, no install doc on the branch | EXISTS (as absence) | ran `ls W W/skills`: skills are create-task, eval-factory, rewardkit, running-harbor-jobs | Prototype | The swarmory skill that main's AGENTS.md points to is gone here |
| `git clone` fails for an agent whose line is not `main` when another line is `main` | EXISTS | store.py:68 `-b main` (read); TEST.md:126-131 (read) | HEAD symref to a hidden ref | Friction for any multi-line design. View repos (graft 9) would remove it (inferred) |
| `new` scaffolds a mechanism that runs as written; `try` checks it | GRAFT 12 | P/experience/PROTO.md:269 (read); DECISION.md:303 (read) | Build step 9: a stranger writes B8 in 35 lines or fewer from docs and `new` | Experience First is the stated principle in experience's PROTO |

## What exists and what does not, against swarmory's six goals

| Goal | Exists in code | Planned by graft | Not planned anywhere in the decision |
|---|---|---|---|
| 1 Research instrument | cid, row, best-of-k, bootstrap, ask, sealed tier, cost on three axes | logical clock, AST hash, calibrate, fixed n, assign, SD flag, equal-spend arm, `on` | A minutes axis in the meter |
| 2 Sound gate | kernel-only topics, golf gate, frozen and paths checks, hidden refs | fresh box, path fold, closed schema, view repos, red-team corpus | One judge shared by all missions (an avenue only) |
| 3 Product | CLI run on scripted agents | `try`, `new` | Real agents, Modal, viewer, steering, skill and docs |
| 4 Any harness | A seat is any command plus a CLI | recorded acts | Any driver, the gateway, the subscription path |
| 5 Small core | 717 lines in 7 files; 9,392 deleted (PROTO.md:211-215, read) | Cap of about 900 lines (DECISION.md:225, read) | n/a |
| 6 Restart and replay | Fold, keys, ref reconcile, state-equal replay | keyed append with argument hash, recorded acts, kill sweep | fsync; replay that re-runs checks |

## Surprises

1. The gate's soundness is a property of one mission file, not of the kernel. `judge.py:194-196` reads the last
   `SCORE` line and the exit code of whatever the mission's gate printed (read). Golf's `gate.py` is sound because it
   measures first and compares in its own process (gate.py:37-56, read). "0 of 12 attacks" is a result about golf.
2. TEST.md says the tests are "5 end-to-end runs through the real store and gate" (TEST.md:24, read).
   `W/tests/test_kernel.py` has three test functions, at lines 37, 49 and 65 (ran grep). The other two passes are
   `W/tests/test_eval_factory.py:17` and `W/tests/test_lint_task.py:59` (ran grep), which belong to the eval-factory
   skill. Build step 2's check "the 5 e2e tests pass" (DECISION.md:296, read) counts two tests that do not touch the
   kernel (inferred from the file names and test names; I did not read their bodies).
3. Git protocol v2 serves hidden objects by sha under `hideRefs`. The store forces v0 by dropping the client's
   `Git-Protocol` header (store.py:5-7, read). The tester confirmed it against a real v2 client (TEST.md:73-77, read).
4. The honest-push check broke honest pushes until `receive.unpackLimit=1` kept every pack whole (store.py:115, read;
   PROTO.md:264-268, read).
5. The headline research number flipped sign between two runs of the same code: +34.5 [-18.9, 99.9] for the builder,
   -23.7 [-47.8, -4.0] for the tester (TEST.md:39, read). The panel names wall-clock scheduling as the cause
   (DECISION.md:210, read). That is a hypothesis until the logical-clock B5 runs twice (DECISION.md:311, read).
6. "Non-descendant submissions are still scored" is false on a shared single-file line: 10 of 10 were refused as
   conflicts (TEST.md:118-124, read; judge.py:141-143, read).
7. The twelve grafts are all about integrity, determinism and measurement. None rebuilds a harness driver, a model
   gateway, Modal or the viewer. Unified deleted all four (PROTO.md:9-11, 222-231, read). The decided design cannot
   yet run one real agent, and the first real-model experiment (DECISION.md:322, read) needs a driver that no build
   step lists (DECISION.md:293-303, read; the gap is inferred).
8. Moving mechanisms in-process puts researcher code inside the kernel's process. The capability model that protected
   the kernel from programs does not apply to rules. The decision names "a narrow surface", and no tester attacked
   it (DECISION.md:217-221, read).
9. Two visibility structures will coexist after grafts 4 and 9: the capability table (verbs and refs) and
   `deliver_at` (facts). The decision lists this as open (DECISION.md:334, read).
10. `W/pyproject.toml:10-11` still declares a `modal` extra, and line 4 says "on your machine or on Modal" (read).
    There is no Modal code on the branch.
11. Failure modes other prototypes hit that this design must not inherit: a disk check cache breaking replay
    (harness), restart by re-running agents diverging at event 3 (institution), a second log writer giving duplicate
    seq (instrument, experience), read filters at 8 sites leaking through 4 channels (evolve), dispute griefing in
    every prototype that built it (DECISION.md:184-194, 249-256, read).

## Principles applied in this catalog

I read these leaves this session and used them as follows.

| Principle | Where it changed a judgment |
|---|---|
| Model the Domain | Named the data shape per dimension. Flagged the untyped `type` field and the `state` field that is not a clean union |
| Laziness Protocol | Flagged the second frozen list, the two visibility structures, `spawn`/`within`, and the leftover `modal` extra |
| Minimize Reader Load | `Judge.tips` is a synced copy of the ref: derive instead of sync |
| Make Operations Idempotent | Checked each effect for a key. Found `stand` has none, and that a reused key returns a stale event |
| Boundary Discipline | The parse belongs at the HTTP door (graft 8). The meter must be charged by a gateway, not by the box |
| Separate Before Serializing Shared State | Per-agent work branches and a per-line landing lock; the shared line is the 100-agent bottleneck |
| Explain the Number | B5's sign flip is treated as unexplained until the logical-clock rerun. Wall times are marked as contended upper bounds |
| Prove It Works | Separated code I read from grafts that are only rows in a table. I ran no bench, so every number is quoted |

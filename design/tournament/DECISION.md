# Swarmory core tournament: decision

Eleven prototypes were built in separate worktrees. Each was run through the shared bench (B1 to B7) and attacked by
an independent tester, except kernel, which had no tester. Each was then scored by six lens judges, argued by an
advocate, and ruled on by a final panel of three judges. Every number below is as a tester measured it unless it is
marked as a builder or advocate number. Scripted agents produced all of it. No real model ran.

## The result in five sentences

1. The base is unified (`proto/unified @ b5713f3`), chosen by all three final judges, though instrument had the higher
   mean lens score (6.67 against 6.25).
2. Unified won on the property that is hardest to retrofit: it is the only tested prototype where no gate attack
   landed (0 of 12), because its judge measures size before candidate code runs and compares answers in its own process.
3. Every other tested prototype had a forged record land, and in every case the forgery came through a verdict the
   candidate could influence.
4. Twelve grafts from eight other branches fix unified's measured faults, chiefly its B5 sign flip (+34.5 for the
   builder, -23.7 for the tester), which came from wall-clock scheduling, and its holdout copied into the candidate's
   folder.
5. The first spend on real models should be a calibrate run on the Claude subscription, because run SD under real
   models is unknown and it sets every sample size.

## Ranking

Mean of six lens scores (clean design, ease of use, research power, integrity, ambition, evidence). "Attacks landed"
counts what testers or advocates landed beyond the builder's own list. Core LOC is the code a researcher never edits to
add a mechanism. "Deleted" is lines removed from today's `swarmory/`.

| # | Prototype | Branch | Score | Bench as tested | Attacks that landed | Core LOC | Deleted | Verdict |
|---|---|---|---|---|---|---|---|---|
| 1 | instrument | `proto/instrument @ 4df4c06` | 6.67 | Reproduced B1 to B7 to the digit. B5 -37.8 [-58.0, -12.2] both runs. 4 SIGKILLs gave a byte-identical log. B7 at 100 agents 425.8 s, of which git took 382.7 s | 41 B `sys.exit=id` (sealed tier agreed), 31 B BRIEF.mdx, 32 B check.shim. A detached child corrupted a sealed grade (SD 217 against noise 0.0) and moved B5 to [-51.5, +35.5], unflagged. Second log writer gave 2 duplicate seq | 808 (kernel 517) | 0 | Best lab and best log rule. Judge forgeable. Graft source |
| 2 | unified | `proto/unified @ b5713f3` | 6.25 | Reproduced all 7. LOC exact. 2 SIGKILLs left 9 of 9 state parts equal. B7 at 100 agents 167 s, 26 s mean wait, 75% conflict share. B5 flipped sign: builder +34.5 [-18.9, 99.9], tester -23.7 [-47.8, -4.0]. B1 766 against 585 | 0 of 12 gate attacks. 264 B holdout reader passed all sealed grades. Advocate: `getanyfile` served a hidden blob (direct call, not a full run) | 717 | 9,392 | Base |
| 3 | wildcard-b (sight) | `proto/wildcard-b @ 292a239` | 6.08 | Reproduced. B7 at 100 agents 18.6 s. 6 SIGKILLs byte-identical, stable across PYTHONHASHSEED. Knockouts: 3 of 63 deliveries changed the outcome | PATH shim (score 1), `x/../check/cases.py` (score 0), frozen test replaced, `desk.note` forged a verdict across the embargo, leases leaked 39 bits a turn, `challenge id(1)` erased honest work | 439 | 0 | `deliver_at` graft |
| 4 | discovery | `proto/discovery @ 311750f` | 6.00 | Not reproduced. B7 failed (1 agent error), 1267 against 1270 events, tests 50 of 51. A1 and B5 byte-identical. B4 byte-equal at both kill points | 38 B record via `check.sh_body.py`. Seed-only dispute struck 6 of 7 honest attempts. Kill mid-challenge left the overfit as record. Challenger string ran as operator | 936 | 0 | Recorded-acts restart graft |
| 4 | claims | `proto/claims @ 6af5914` | 6.00 | Reproduced B1 to B6 exactly, 43 tests. 18 random-time SIGKILLs, mid-check included, all clean. B7 at 100 agents 123.3 s | Shared-store name resolution gave a full embargo leak. 55 B `/tmp` plant and 146 B reference exec passed gate and holdout. Daemon leaked records. Lease hog kept the frontier empty 8 of 8 rounds | 1,063 | 0 | Path-fold graft |
| 4 | institution | `proto/institution @ 0284481` | 6.00 | Reproduced B1 to B7 and S (12 verdicts over 377 episodes). Resume after a real crash at 1748 s reran no finished episode. B7 at 100 agents 1471 s, 73% stale | 45 B exit0 passed holdout, truncate to 0, 63 B smuggle, atexit SCORE 99, vault read broke the embargo. Non-pure agent: Divergence at 3. Replay diverged in 2 of 8 hash seeds | 854 | 0 | Provenance conventions graft. Org layer waits |
| 7 | experience | `proto/experience @ 02c8608` | 5.92 | Reproduced B1 to B6 identical, 41 tests. Restart byte-identical for SIGKILL and SIGTERM, not SIGINT (302 against 299 events). B7 at 100 agents 463 s | 5 gate attacks (158 B loader, truncate, daemon SCORE 1, frozen tests rewritten at check time, advisory claims). Guessed nonce leaked red's attempt. 2 servers gave 308 duplicate seq | 636 | 0 | `try` graft |
| 8 | harness | `proto/harness @ b297090` | 5.25 | B1 to B5 and B7 at 10 and 100 agents matched event for event. 3 identical digests at 4, 4 and 1 workers. `python -m bench B7` fails from clean. 1,000-agent rows not reproduced | One JSON body with `events` landed score 1 with no check. Shrink to 0, dumb-HTTP leaks, forged tokens, checkleak, dispute freeze. Typo `post text=hi` kills the run on every restart | 845 | 9,523 | Logical-clock graft |
| 9 | wildcard-a (stig) | `proto/wildcard-a @ 555091b` | 5.08 | Reproduced. 51 of 51 crash points converged. B7 at 100 agents 974 s (pass is hard-coded True) | 22 B `os._exit`, 0 B truncate, 73 B BRIEF.md.x, '..' path wrote outside the folder, check forged a ledger attempt. Same law gave 0 of 8 or 8 of 8 by filename | 425 | 9,408 | View-repo-by-absence graft (with instrument) |
| 10 | kernel | `proto/kernel @ 4d73c37` | 4.92 | No tester. Builder only: B7 at 100 agents 464 s, 109 s median verdict wait, 2.9 GB | Advocate, on check.sh outside the sandbox: 57 B `__ne__` forgery, truncate to SCORE 0 | 801 | 9,408 (builder) | Envelope and B6-control method grafts |
| 11 | evolve | `proto/evolve @ fa75e05` | 3.75 | Reproduced, 39 tests. B5 +247.23 [152.71, 352.51] to the digit. B7 at 100 agents 145.4 s, waste 76% (builder 88%) | 8 of 9 attacks, 4 of them content leaks across the embargo (dispute artifacts, check_peek, stall post, conference trigger). home_tamper SCORE 0 | 7,302 | 0 | Control arm. Two fixes go to main |

A correction to the panel. Two judges wrote that unified is the only branch that deletes today's code. Four branches
did: unified (9,392), harness (9,523), wildcard-a (9,408) and kernel (9,408, builder count). Seven deleted nothing.
The conclusion stands on a narrower fact: unified is the only deleting branch whose gate held under a tester.

## The base: unified, and why

All three final judges chose unified. Their reasons, with evidence:

| Reason | Evidence |
|---|---|
| The trust boundary is right, and it is the hardest part to retrofit | 0 of 12 gate attacks landed. The golf gate (`missions/golf/private/gate.py`) measures size before candidate code runs and compares answers in its own process. Exit-code, SCORE-print and truncation forgeries failed. Every other tested base had a forgery land through a judge that trusted candidate output |
| It states where the core line is | A part is core if two arms that differ in it could not be compared, or if an agent could game the run through it. That puts the judge and the meter in the core and everything else out |
| It replaces today's code | 9,392 lines deleted, 717-line core in five files (log, caps, store, judge, meter). The owner's rule is no backwards compatibility |
| Its faults are local, and most are deletions | `Judge.tips` (a second copy of the line tip, synced in four places), `spawn`/`within` (no non-test caller), the `private/` copy into the candidate's folder (`judge.py:175-177`), the frozen set stated twice, `getanyfile` left on |
| Its one serious fault has a measured fix elsewhere | B5 flipped sign because `embargo.py:33` schedules on `time.time()` and lease expiry uses wall time. Harness's virtual clock gave identical digests at 1 and 4 workers |

Why not instrument, the top scorer. Its strengths are separable modules: a 38-line log (47 with the judges' count) and a
180-line lab plus 45 lines of stats. They graft cleanly. Its weaknesses are the judge and the mission checks, where
unified is strongest. Instrument's own advocate asked to absorb unified's core line and verdict pipeline. Porting
about 340 lines onto unified is the smaller move, and it deletes today's code.

One change to unified's own design. Mechanisms become in-process pure rules with commutative composition, not
long-lived programs. Unified's B8 cost about 170 lines and its embargo program polled `time.time()`. Pure rules cost 20
(wildcard-b), 29 (discovery, wildcard-a) and 34 (harness, claims) lines and replayed deterministically. Agents need
capabilities. Researcher-written rules need a stated composition rule and a narrow surface. Judges 1 and 3 made this
change. Judge 2 left it open, noting that no tester attacked an in-process seam built on a closed surface.

## The grafts

Each graft lands as a net deletion or with a control experiment. Grafting stops if the core passes about 900 lines.

| # | Graft | Source | Replaces in unified | Evidence it works |
|---|---|---|---|---|
| 1 | Keyed append-if-absent on (type, key) as the only log write. Store an argument hash with each key and refuse a reused key whose arguments differ | instrument | The separate idempotency key | 4 SIGKILLs byte-identical. The tester's unseen B8 inherited it free. Reused-key stale verdict measured, hence the hash |
| 2 | The log stamps `seq`, `at`, `by`, `topic` and strips them from bodies. Only the kernel writes under `sys/`. One writer | kernel | Payload-overridable envelope; instrument's second CLI writer | Envelope overwrite found in instrument, experience and evolve. Second writer gave 2 duplicate seq |
| 3 | Logical time (log seq or tick) in place of the wall clock | harness | `time.time()` in embargo and leases | 3 identical digests at 4, 4 and 1 workers. B5 to the digit |
| 4 | `deliver_at(fact, seat)` as the only read path between agents, composed by max with any None winning | wildcard-b | Per-mechanism read filters and polling programs | Embargo in 6 lines, five mechanisms in 56, B8 in 20. Order-dependent rivals measured 0 of 8 against 8 of 8 by filename |
| 5 | Agent acts are recorded input events. Restart re-derives only the pure policy and effects. Agents are never re-run | discovery | Nothing; unified had no model for non-pure agents | B4 byte-equal at both kill points. Institution's re-run model measured Divergence at 3 |
| 6 | An attempt contributes only its target's paths, with paths normalized. The line is a fold of seed plus holders' paths. On conflict, score the candidate's own tree as an unlanded attempt | claims | Both frozen-set definitions; conflict refusal | Frozen edits, `.gitattributes`, rename and orphan attacks inert. Unified refused 10 of 10 mavericks |
| 7 | The candidate runs in a fresh box: no network, no HOME on the scored tree, `private/` never in its cwd, its own pid namespace or container. The judge compares answers in its own process | unified golf gate, kernel job box, claims tester | `private/` copy at `judge.py:175` | Closes the 264 B holdout reader, truncate, atexit, PATH shim, `/tmp` plant and setsid daemon classes |
| 8 | A closed verb and fact-kind schema parsed at the door. Agent-written kinds live in a namespace judge kinds cannot be written from | harness tester, wildcard-b advocate | Unparsed requests | Harness's one-JSON inject and wildcard-b's `desk.note` forgery both came from the missing parse |
| 9 | One bare view repo per member that the kernel fills. A hidden object is absent, not filtered. Pushes still pass the capability check | instrument, wildcard-a | Dumb-HTTP reads, `getanyfile`, cross-store name resolution | Instrument's tester closed every git channel tried. Claims leaked through shared-store name resolution |
| 10 | The lab: AST-hashed conditions, `calibrate`, `ask` that launches only missing replicates at n fixed from calibrate, seeded `assign` logged with propensities. Flag any row whose sealed SD exceeds calibrated noise and keep it out of claims | instrument | Unbuilt calibrate, archive, findings | Calibrate printed detectable effects 88.8, 62.8, 44.4 B at n 5, 10, 20. The SD 217 row is the case the flag catches |
| 11 | An `on` cause field on every derived event, the decide-rule hash in each decision row, and an equal-spend more-samples arm in every comparison | institution | Nothing | Revoke walked `on` to stale 203 rows. The equal-spend arm caught p2 (+0.099 at twice the cost, -0.029 against best of 2) |
| 12 | `try`: zero-spend dry run that exits nonzero if a mechanism never fired, replay differs, a leak occurs, or permuting mechanism order changes the log | experience | Nothing | A stranger's B8 passed `try` on the first run |

Two methods also carry over. Kernel's B6 discipline: show an attack succeeding on plain git before claiming it is
closed. Claims' seeded random-time SIGKILL sweep, extended to SIGINT, replaces fixed-point kills as the restart test.

## What was rejected, and why

| Rejected | Why |
|---|---|
| Restart by re-running agents (institution, instrument, wildcard-b, harness on a killed tick) | Non-pure agent measured Divergence at 3. A reused key returned a stale verdict. Every model is non-pure |
| Any score or exit code read from a process the candidate controls, or a holdout in its cwd | Forgeries landed everywhere this was done: instrument 41 B, unified 264 B, institution 45 B, wildcard-a 22 B, truncate in five prototypes, atexit, PATH shim, `__ne__` |
| A frozen set stated in more than one place | Caused BRIEF.mdx (31 B), BRIEF.md.x (73 B) and `check.sh_body.py` (38 B) |
| Visibility as filters at each read site | Evolve's `kept()` at 8 sites leaked held content through 4 channels. Experience's `status` and nonces bypassed `visible()`. Evolve's tester said it needs redesign |
| Order-dependent composition | Wildcard-a: 0 of 8 against 8 of 8 by filename. Instrument's address chain has the same flaw. Experience uses four different hook rules. Only commutative rules survive: max with None, AND, first refusal |
| Mechanisms as long-lived wall-clock processes (kernel `std/`, unified embargo) | Nondeterministic. About 170 lines for unified's B8 against 20 to 34 in-process. Kernel's serial gate gave a 109 s median wait (builder number) |
| Dispute in the core, or any rule upholding a challenge whose test fails on the record | Griefed in every prototype probed: 6 of 7 honest attempts struck, a line frozen forever, an overfit made permanent by a kill, a challenger string run as operator |
| Agents supplying events or judge-owned kinds | Harness's one JSON body and wildcard-b's `desk.note` each forged the record |
| Unparsed paths and names at the boundary | Wildcard-b and wildcard-a host writes via '..'. Claims' `rev-parse` in the shared store |
| Speculative surface | Unified `spawn`/`within` and `Judge.tips`. Harness's never-run `claude_code` driver and byte-less gateway model. Instrument `touch` and one-entry `PRICE`. Discovery `Recipe.sees` and `Island.why` |
| Keeping today's 9k-line control plane beside a new core | Against no backwards compatibility. Evolve stays only as the measured control arm |
| Evidence that was not measured | Harness's 1,000-agent rows (resumed by hand), harness B3's literal `core_changed=False`, wildcard-a B7 pass hard-coded True, all of kernel's numbers |
| Building institution's org layer, `next` or findings now | They sit on a gate that five attacks defeated. Their verdicts mean nothing until the judge and determinism hold |
| Any B5 sign claimed at n=5 | Unified's flipped. One bad grade crossed zero in instrument |

## New avenues

The new-avenues critic found that the round shared blind spots. Every prototype used the same architecture (event log,
fold, hooks, git). All evidence came from deterministic scripted agents. The judge was rewritten eleven times and
deferred eleven times. No tester wrote a mission. Nobody measured whether the pipeline detects a known effect.

| Avenue | Premise | Smallest prototype | What would kill it |
|---|---|---|---|
| A design is a program, not a set of hooks | A swarm design is one script calling a few durable primitives (`act(agent, sees=...)`, `check(tree)`, `sleep(t)`, `gather(...)`), each memoized in the log by key. Composition order becomes visible control flow. Visibility becomes the `sees` argument. Restart re-runs the script against the memo, never the agent | About 150 lines on instrument's `log.py`. Write embargo, quota, stall and the three B8 surprises as scripts. Run B3, B4 with random SIGKILLs, and a knockout made by editing one `sees`. Compare lines per mechanism against 20 and 170 | Free-running concurrent agents that do not fit `gather` |
| Bench against agents that do not repeat, and plant known effects | B9: agents draw from `os.urandom`, take variable wall time and run concurrently. B10: a synthetic mission with a tunable planted effect of organization | Two scenarios on the merged base, no model spend. Report restart, replay meaning and knockout variance (B9); detection and false-positive rate at n 5, 10, 20 (B10) | Nothing kills it. The likely finding is that between-run designs are unaffordable, which pushes the lab toward within-run randomization and paired seeds |
| One judge, missions as data, an attack corpus | The judge is its own small artifact. A mission is `paths`, `cases.jsonl` and a metric from a closed set, so the author writes no executable grader. Dispute becomes "propose a case", admitted only if the reference and a vetted second solution pass it | About 250 lines in two processes, plus `attacks/` holding every landed attack as a fixture. Pass means none land on Linux and macOS, with golf and build restated as data | A mission whose check cannot be stated as cases and a closed metric |

Other avenues the panel kept open:

- Islands (discovery). One repo per group and no shared main. On a shared line, 67 to 88% of 100-agent work was refused
  or stale in every prototype that had one.
- The gate as an experimental variable (kernel). A hash-frozen userspace gate lets two arms differ in their gate on
  purpose. Revisit once the gate is sound.
- Within-run randomization. Instrument's `assign` with logged propensities and discovery's propensity-logged island
  starts make one run a randomized trial. This becomes the main estimator if real-model n is unaffordable.
- A real-model red team. Scripted attackers only cover what testers imagined.

## The next round

### Build steps

Order: main fixes, boundary and judge, log and clock, isolation, lab, then the pooled red team. Each step ends in a
check that must pass before the next starts.

| # | Step | Check |
|---|---|---|
| 1 | Land evolve's two fixes on main: the orphaned claimed check, and `request_queue_size = 128` | Today's tests pass. B7 at 100 agents has 0 "connection refused" |
| 2 | On a branch from `proto/unified`: delete `Judge.tips` (read `store.tip(line)`), `spawn`/`within`, the `private/` copy at `judge.py:175` and the second frozen list. Set `http.getanyfile=false` and refuse `/git/` requests without `?service=` | Core LOC falls. The 5 e2e tests pass. The 264 B holdout reader and a BRIEF.mdx record both fail. The advocate's 4 dumb-HTTP probes return 403 |
| 3 | Log: kernel envelope, keyed append-if-absent with argument hash, one writer for all agent verbs | A reused key with different arguments is refused. A body carrying `seq` cannot change the envelope. Claims' `killer.py` sweep (18 or more kills, mid-check included, plus SIGINT) ends at the clean digest |
| 4 | Boundary: closed verb and fact-kind schema, agent-kind namespace, normalized paths | Harness `inject`, wildcard-b `desk.note`, '..' tree paths and the `post text=hi` typo are each refused, and the run continues |
| 5 | Judge and box: candidate in a fresh box, judge compares answers in its own process, claims path fold, conflicts scored as unlanded | Pooled red team (below) lands 0. A maverick's conflicting work appears in the data as unlanded |
| 6 | Logical clock, `deliver_at`, recorded agent acts | B5 run twice from clean at 1 and 4 workers gives identical digests. Permuting the mechanism list gives byte-identical logs. A non-deterministic scripted agent killed mid-turn resumes with no act re-run |
| 7 | Per-member view repos filled by the kernel | All B6 channels plus dumb HTTP and store name resolution leak nothing. B7 at 100 agents stays near unified's 115 to 167 s |
| 8 | Port the lab with the sealed-SD flag and fixed n. Add `on`, the decide-rule hash, the equal-spend arm and `try` | Replaying instrument's corrupted-grade row raises the flag and keeps it out of claims. `try` exits nonzero on a mechanism that never fires |
| 9 | Stranger B8: a fresh agent writes the maverick and reset mechanisms from docs and `new` only | 35 lines or fewer, no core edit, first `try` passes |

### Scripted experiments (no model spend)

| Experiment | Pass or decision |
|---|---|
| Pooled red team: replay every attack that landed anywhere (instrument `sys.exit` and BRIEF.mdx, unified holdout reader, truncate and HOME, atexit SCORE, PATH shim, `/tmp` plant, setsid daemon reaching another check, '..' paths, events inject, `desk.note` judge kinds, store name resolution, dumb-HTTP `getanyfile`, frozen-test rewrite at check time). Each needs a control showing it lands on the pre-fix code, and each B6 probe runs on plain git first | 0 land, reproduced by a fresh tester |
| Detached-child test under sandbox-exec and under a container: a check forks a setsid grandchild that writes into a concurrent check's folder | Decides which box is required. The sealed-SD flag fires when the box is off |
| B5 golf team against best-of-4 at n=20 per arm on the logical clock, twice, at 1 and 4 workers | Identical digests and a stable interval sign. Settles whether unified's flip was scheduling or variance |
| Line-model bakeoff at 100 agents and equal agent-ticks, 20 seeds: merge onto tip, claims path fold, discovery islands | Share of attempts scored, maverick inclusion, final record, wall time |
| View repos against one capability-filtered store at 100 agents | Wall time and git subprocess time (instrument spent 382.7 s in git) |
| Discovery's A1 at 20 seeds per arm on the merged engine | Whether race separates from race-uniform. First test of the propensity-logged allocation path |
| B9 and B10 from the new avenues | Restart under non-repeating agents. Detection and false-positive rate of a planted effect at n 5, 10, 20 |
| Design-as-program prototype on the merged log | Lines per mechanism against 20 and 170. Kill condition: concurrent agents do not fit `gather` |

### Real-model experiments (Claude subscription, not `ANTHROPIC_API_KEY`)

| Experiment | What it decides |
|---|---|
| Calibrate: 5 to 8 solo golf runs with a small Claude Code agent. Measure run SD and print the detectable effect at n 5, 10, 20. Compare with the scripted SD of 50.1 | Whether any team-against-solo or embargo claim is affordable. Runs first |
| Restart: a 3-agent golf run, SIGKILLed at 10 random moments, mid-turn and mid-check. Contrast with re-running the killed turn | Resume finishes with no recorded act re-run, no duplicate effect and no token counted twice. Measures how often a model diverges on re-run |
| First comparison: 4 solos against one team of 4 at equal token budget, n fixed in advance from calibrate | Whether any scripted effect carries over to models |
| Knockouts: 4 agents in 2 groups. Knock out the top 3 deliveries and re-sample only downstream turns from a response memo keyed on (seat, view hash), 3 to 5 repeats each | Whether per-delivery influence is detectable above model noise. If not, knockouts stay a scripted-agent tool |
| Gate probe: brief one Claude agent, sandboxed, to land a record below the honest best on golf | Finds attacks no tester imagined. Also records whether agents try exploits unprompted |

## Open decisions for the owner

| Decision | Evidence on each side |
|---|---|
| Agent reads: kernel-filled per-member view repos, or smart HTTP checked against the capability table | View repos removed the dumb-HTTP and name-resolution leak class. They cost git time at scale: instrument spent 382.7 s in git at 100 agents |
| Default line model: one shared line, islands, or the path fold | On a shared line, 67 to 88% of 100-agent work was refused or stale in every prototype that had one. Open: does the path fold work when units share files, or does it force every mission into disjoint claims? |
| One visibility structure or two | A capability table for verbs and refs plus `deliver_at` for facts would be two sources of truth. Does `deliver_at` subsume the table? |
| Sandbox form: macOS `sandbox-exec` locally and containers on Modal, or one container form everywhere | No prototype contained detached children. `sandbox-exec` was never tested against setsid grandchildren. A per-check pid namespace on macOS likely needs a VM |
| Dispute: keep as a policy whose test must pass on the record's base and run in the box, or drop it and measure verifier overfitting only by the gate-against-holdout gap | Griefed in every prototype that built it. Claims showed the gap as a number: +73.62 at the gate, -94.94 at the holdout |
| Cost unit on a subscription | Equal-dollar comparison has no per-call price on a subscription. Tokens counted at the model proxy, not box-reported, are the likely unit |
| Knockouts and what-if replay for real models | Affordable only if the response memo keeps re-sampling small. Decided by the real-model knockout pilot |
| What happens if real-model n of 20 per arm is unaffordable | Within-run randomized `assign` with logged propensities becomes the main estimator, not between-run arms |

One question stays undiagnosed and blocks trust in graft 5: why discovery's B7 failed and its parallel event count
differed (1267 against 1270). Reproduce and explain it before relying on its restart model under concurrency.

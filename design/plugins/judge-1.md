# Judge 1: research instrument and gate (goals 1, 2, 6)

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git,
dynamics, agents) a plugin the way deepseek-harness (dsh) does, and whether that fits what the 11-prototype tournament
and the legion/msgboard comparison just settled in ARCH.md.

## Verdict

Position B (keep ARCH, as updated in `arch-rebuttal.md`) wins under my lenses, by a narrow margin over position C as
updated. The all-plugin advocate withdrew to C's position in its own rebuttal. B and C now differ on three small points,
and on goals 1, 2 and 6 B's choice is the safer one on two of them. I graft C's agent-facing renderer into the
condition hash and A's "launch the host as a box" into B.

"Everything is a plugin" in dsh's sense, meaning (a), does not fit the instrument. A plugin that can wrap the judge does
not need to replace it, row order changed an outcome without changing a sorted-row hash, and dsh records no tree
identity at all. In the senses (c) and (d), "everything is a plugin" is already what ARCH is. The message board and the
task board are not components under any position. They are fact kinds plus (c) rules.

The debate also found one thing that ARCH must change whatever the owner decides about plugins. ARCH runs mechanisms
inside the kernel process, which holds the secret and `private/`, and an in-process lint did not keep a mechanism out.
Mechanisms must run in a confined process. I add one finding the debaters missed. Their mechanism host turns a hook
that raises into `None`, and under ARCH's `sees` rule `None` hides the fact. I ran it. The run finished with no fault
fact and a different sealed result.

## Which "plugin", marks, prefixes

Every use of "plugin" names its meaning. (a) is a Cordis-style service plugin. (b) is a pi-style extension on a fixed
event surface. (c) is a pure rule the kernel calls. (d) is a swappable backend behind a narrow seam.

**read** means I opened those lines this session. **ran** means I executed it this session. **inferred** is my
conclusion from read or ran evidence. **per R** means a reader note cites the source and I did not open that source.
No model was called, nothing was installed, no input tree was changed. I wrote only this file and the folder `J/`.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `R/` | `SP/plugin/read/` (cordis, dsh-core, dsh-multi, dsh-trust, swarmory) |
| `SK/` | `SP/plugin/sketch/` |
| `AP`, `B`, `C` | `SP/plugin/debate/all-plugin.md`, `arch.md`, `split.md` |
| `APR`, `BR`, `CR` | the three rebuttals in `SP/plugin/debate/` |
| `Q/` | `SP/plugin/debate/arch-rebuttal/` |
| `J/` | `SP/plugin/judge-1/q/` (my copy of `Q/`, rerun, plus `probe_fault.py` and `mechs/flaky.py`) |
| `DSH/` | `SP/ext/deepseek-harness/` |

**Missing input.** The task names `SP/plugin/sketch/REPORT.md`. It does not exist (ran `ls`). I used the sketch's
`results.json` and code instead, and the debaters' reruns of it.

## Spot checks

I checked eight citations myself. All held. One rerun differed in a way the debater's inputs explain.

| Claim | Cited by | What I found | Mark |
|---|---|---|---|
| In P, wrap, read and forge landed; a second judge was refused; K refused the forged `emit` | `B:68`, `C:202` | `SK/results.json` `1_gate`: P wrap, read and forge `landed: true`, forge `after_restart_from_log: ["zz", false]`; P replace refused; K forge `rejected: [forge, judge.verdict]`; K format-string read landed with `(None, 'ab')` | read |
| P's log takes `by` from the caller | `AP:59`, `B:101` | `SK/p/plugins/log.py:1-2,12` "Any plugin holding it may append with any `by`; nothing checks the caller" | read |
| K's lint was passed by a format string | `AP:145`, `C:153` | `SK/k/mechanisms/peek.py:6` walks `run.facts.__func__.__globals__[holdout_check]` | read |
| Reordering P rows changed the outcome, not the sorted-row hash | `B:67` | `SK/results.json` `2_condition`: "P base" and "P rows reordered" both `hash_rows_sorted 49ecf5eeab56`; logs `ef9ff90090ab` and `cb0bc12d934c`; hack copied at tick 4 and 2. All 6 K orders give cid `1cbdefab4e70`, log `f97f1c03188c` | read |
| Cordis routes every service read through a waterfall any plugin can join | `R/cordis.md`, `R/dsh-trust.md` | `DSH/vendor/cordis/src/reflect.ts:196` `ctx.events.waterfall('internal/get', ...)`; `reflect.ts:261-266` `get(name)` reads "without the inject requirement" | read |
| dsh's session log does not check the writer | `R/dsh-trust.md`, `B:103` | `DSH/packages/core/session/src/types.ts:432` "Session append does not reject other writers"; `DSH/packages/core/session/src/index.ts:552-570` has no caller check | read |
| dsh's capability record has none of the fields swarmory needs | `BR:97-98` | `DSH/packages/subagent/subagent/src/types.ts:140-146`: `agentOptions`, `agentPreset`, `outputSchema`, `depthLimit` | read |
| `grab`, `scribble`, `unhide` results | `BR:112-144` | Reran `Q/probe.py` as `J/probe.py` (5.9 s wall). Every log hash, `blue/t1` and error matched. The cid of `grab` and `scribble` differed, because both take a file path as a param and my folder differs; the cid hashes params | ran |

## New probe: a failing hook in the host

The three positions agree on a mechanism host. None of them asked what the host returns when a hook fails. The
host catches every exception and replies `{"err": ...}` (`SP/plugin/debate/split/host.py:48-49`, read). The kernel-side
proxy returns `r.get("ok")`, which is `None` on error (`Q/probe.py:39-41`, read), and passes it as the hook's answer
(`Q/probe.py:68-73`, read). K's `_deliver` returns `None`, meaning hidden, when any `sees` answers `None`
(`SK/k/kernel.py:102-105`, read). ARCH's rule is the same: "max of ticks; any `None` hides" (`A:431`, read).

`J/probe_fault.py` adds one mechanism whose `sees` raises on every call (`J/mechs/flaky.py`), with one host per
mechanism, no sandbox.

| Run | cid | Log | `blue/t1` sealed | Fault in the log |
|---|---|---|---|---|
| base | `1cbdefab4e70` | `f97f1c03188c` | `ax`, fail | none |
| base plus `flaky` | `0c45eee4b87b` | `604cf0274b7d` | `zabrabx`, pass | none. The errors exist only in the probe's in-memory list |

Source: `python3 -I J/probe_fault.py` (ran, once). A broken rule hid every fact from every seat and changed the sealed
result, and the log does not say why. An arm labelled "embargo plus X" would have measured "no communication at all".
In the in-process K kernel the same exception would propagate out of `_deliver` (`SK/k/kernel.py:103`, read), so the
host makes this failure silent where it was loud (inferred). This is a goal-1 and goal-6 defect of the host as all
three positions built it. The fix is in ARCH change 3 below.

## The positions on goals 1, 2 and 6

These are the final positions, after the rebuttals. A-split moved to C with three amendments (`APR:166-187`, read).

| Goal | B updated | C updated | A-split, as withdrawn |
|---|---|---|---|
| 1. Comparable runs | ARCH's cid. One host per mechanism always, so a mechanism cannot rewrite a sibling's rule (`BR:197`, read). Misses the agent-facing renderer, which sits in the worker's provenance (`CR:113`, read) | ARCH's cid plus the renderer's AST (`CR:142-143`, read). Per-mechanism host is a run flag; one shared host by default for one researcher (`CR:144`, read). A shared host let `unhide` make "embargo plus X" equal "no embargo" (`BR:139`, ran by B; I reran it) | Ordered rows and sources of three trees over-split runs and contradict hot reload in a hashed tree (`CR:74-80`, read). Withdrawn (`APR:128-133`, read) |
| 2. Sound gate | Host under the `process` box profile: file read and write outside its folder denied, network denied (`BR:197`, read). Box backends and routes stay a closed list in the trusted tier (`BR:199`, read) | Host under the file-and-network deny profile (`CR:138`, read). Per-kind registries, generic loader dropped (`CR:141`, read) | Host as a box kind with scrubbed env, Modal sandbox with no Secret (`APR:181-183`, read). Only this one names the environment, and `envpeek` leaked a dummy value from it (`APR:54`, ran by A) |
| 6. Restart and replay | Restart fact, 7 kernel lines; re-derive and turn snapshot once in the kernel (`B:80-81`, read) | Same, plus "the host restarts by refolding the log" (`C:183`, read) and the admission that two folds can drift (`C:213`, read) | Restore phase in a loader; withdrawn with the rest |
| Host fault handling | not addressed | not addressed | not addressed |

B wins on goal 1 because it does not make sibling isolation optional. C's flag rests on "a single researcher's own
mechanisms" (`CR:144`, read), but the swarmory skill has the person's coding agent write the next run's design after
reading the swarm's records (`APR:89-95`, read; the skill path is per APR). That is one step removed from the agents,
not absent. The marginal cost is also small next to hosting itself. On the toy run, one shared host took a median
0.668 s, one host per mechanism 0.970 s and in-process 0.019 s (`BR:150-153`, ran by B, 5 runs each). Hosting at all
is the expensive step, and goal 2 already requires it. C wins on the renderer, and B should take it. A wins on the
environment, and B should take that too.

## Does "everything is a plugin" align with the tournament and the legion/msgboard debate

### Where it agrees

| Finding of record | Quote | How it matches |
|---|---|---|
| A mechanism is one file a design names | "A mechanism is one Python file in `mechanisms/` whose factory returns any subset of four pure hooks ... A design names it." (`A:425-426`, read) | This is a (c) plugin: drop a file, name it, no core edit. Goal 5's "pi-like extensions" is met in this sense |
| Researchers need a narrow surface | "Researcher-written rules need a stated composition rule and a narrow surface." (`D:66`, read) | A plugin interface that is narrow and typed is what the tournament asked for |
| Seams for backends | "One Box seam of four verbs with `Net = none \| allow-list`, fail closed, ported from main" (`A:96`, read) | dsh's "seam = definition + provider + consumer" (per R `R/cordis.md`, `DSH/docs/architecture.md:146`) is the (d) shape ARCH already uses |
| Harnesses are swappable | "Five drivers ... plus `Command`" outside the core (`A:276`, read) | dsh's subagent providers on a broker are (d) backends in (a) shells (per R `R/dsh-multi.md`). Same idea, without the shell |
| dsh's real core is fixed too | Cordis has 400 runtime dependents, the session vocabulary 117, the agent loop 4 (per R `R/dsh-core.md:127-134`) | dsh in practice has a sealed core and swappable edges. So does ARCH |

### Where it conflicts

| Finding of record | Quote | What (a) brings back |
|---|---|---|
| Mechanisms are not long-lived services | "Mechanisms become in-process pure rules with commutative composition, not long-lived programs." (`D:63-64`, read); rejected: "Mechanisms as long-lived wall-clock processes ... Nondeterministic" (`D:100`, read) | A Cordis plugin is a long-lived fiber with its own state, listeners and effects (per R `R/cordis.md` section 1) |
| Order-free composition only | "Only commutative rules survive: max with None, AND, first refusal" (`D:99`, read) | Waterfall and bail run in registration order, which follows activation order (per R `R/cordis.md` sections 2 and 6). The sketch reproduced it: P's maverick gave refusals 11/0 or 5/6 by row order (`SK/results.json` `4_extension`, read) |
| The gate is not userspace | "Every other tested prototype had a forged record land, and in every case the forgery came through a verdict the candidate could influence." (`D:14-15`, read) | Any co-resident (a) plugin can wrap a service through `internal/get` (`DSH/vendor/cordis/src/reflect.ts:196`, read). In the sketch the wrap removed red's standing (`SK/results.json` `1_gate`, read) |
| Only the kernel writes judge kinds | Rejected: "Agents supplying events or judge-owned kinds" (`D:102`, read) | dsh's `Session.append` accepts any writer (`DSH/packages/core/session/src/types.ts:432`, read) |
| The core line | "a part is core if two arms that differ in it could not be compared, or if an agent could game the run through it" (`A:250-251`, read) | "Everything is a plugin" makes the log, judge and meter swappable per profile. Two arms could then differ in the instrument itself |
| Condition identity | "Condition hash is identity only." (`A:87`, read); the cid covers "mechanism ASTs ... AST hash of the core files" (`A:222-224`, read) | dsh records no plugin list or tree digest in a session (per R `R/dsh-trust.md` section 5), and its config holds `!!js` evaluated at load |
| Unlogged inputs | Rejected from legion: "`${VAR}` spec substitution, live spec generations, wall-clock debounce, in-memory admission ... Unlogged inputs make replicates incomparable" (`A:574`, read) | Cordis `!!js` config and HMR are the same class: config computed at load and a tree that can change mid-run with no log mark (per R `R/dsh-trust.md` section 5) |
| Mechanism as a service, from legion | "A resource is a long-lived service per mechanism. The tournament measured that shape and dropped it. Keep only the launch-time `REQUIRES` check" (`SP/compare/compare/2.md:68`, read) | (a) plugins are that shape |
| One store, one order | Rejected: msgboard's "per-channel sequences, membership tables ... One global order and one pure visibility function are what replay and research need" (`A:575`, read); "msgboard as the human board ... A second store" (`A:570`, read) | A board plugin with its own state is a second store. dsh's team board also marks work done on the owner's word (per R `R/dsh-multi.md:81`), which is the accepted-label pattern goal 2 forbids (`A:573`, read) |

The comparison already ran this argument once. The legion reader called `Resource` "the pi-extension-like seam goal 5
asks for" (per R `R/swarmory.md`, citing `LW:92`), and the comparator overruled it on the tournament's evidence
(`SP/compare/compare/2.md:68`, read). dsh's Cordis model is a larger version of the same proposal.

## Where the plugin line falls

The line is ARCH's core test plus one question the debate added. A part may be a plugin, in some sense, only if all
three hold.

1. Two arms that differ in it can still be compared, or the part is in the cid (`A:250-251`, read).
2. No agent can game the run through it (`A:250-251`, read).
3. The process it runs in holds nothing it must not see. The sketch and the host probes showed that code reaches
   whatever its process can reach, in memory (`peek`, `sneak`) or on disk and in the environment (`grab`, `peek3`,
   `envpeek`) (`SK/results.json` `1_gate`, read; `J/` rerun, ran; `CR:56`, `APR:52-54`, ran by C and A).

| Part | Meaning | Where it runs | In the cid | Why |
|---|---|---|---|---|
| Log, door, sight, judge, meter, store | none, sealed | kernel | core AST | Fails test 1 or 2 |
| The fold that computes `run` (`standing`, `count`, `facts`) | none, one module imported by kernel and host | kernel and mechanism host | core AST | Two folds can drift (`C:213`, read) |
| Lab statistic (`versus`, flags) | none, one file | operator CLI | no; it defines what the comparison means | A plugin lab lets two people report different effects from one run (`CR:99-101`, read) |
| Message board | `a.post` facts; visibility is a (c) `sees` rule | rule in the mechanism host | design and mechanism AST | `A:165,431` (read) |
| Task board | `a.take` facts; lease is a (c) `refuse` rule; "done" is a judge verdict | rule in the mechanism host | same | `A:125,525` (read); per R `R/dsh-multi.md:125-139` |
| Dynamics (embargo, stall, wake, quota, knockout) | (c) | one confined host per mechanism | mechanism AST | `A:282,425-441` (read) |
| Agent-facing render of delivered facts | (d), named in the design | worker, seat box | renderer AST, next to the guide hash | What agents read is a design choice (`A:349`, read; `CR:113-115`, read) |
| Harness drivers | (d) with a capability record | seat box | harness name and model per seat; AST in provenance | The seat box holds only the seat's own things (`A:296`, read) |
| Mission importers | (d) | operator CLI | the mission bytes it wrote | The lab's strict parse is the guard (`A:279`, read) |
| Box backends, launcher | (d), closed list | kernel process | box kind | Runs beside the secret (`A:295`, read) and sees private cases through `exec` (`A:113`, read) |
| Gateway routes | (d), closed list | gateway process | model id per seat | Runs beside every key (`A:270,295`, read) |
| Viewer panels | (b), disposers | browser | no | The viewer cannot change a fact; step 10 checks the log digest with and without it (`A:624`, read) |
| Anything | (a) | nowhere | | Fails tests 1, 2 and 3 together |

Git is the kernel's store and is sealed. View repos filled on delivery are how embargo reaches git (`A:267`, read), so a
store plugin could fill a repo early and defeat `sees` (inferred, as `C:57` also says).

## Changes ARCH.md should take

Line references are to `A` as it stands.

| # | Change | Where | Basis | Cost |
|---|---|---|---|---|
| 1 | Mechanisms run in a mechanism host, one process per mechanism, launched by the launcher as box kind `mechanism` through the Box seam. Locally it gets the `process` profile: scrubbed environment, file reads and writes denied outside its folder, `runs/` and `~/.swarmory/state` denied, no network. On Modal it is a sandbox with no Secret. The Mechanisms row's owner process changes from "kernel (loaded at boot)" to "mechanism box" | `A:272-273,282`, section 7 | `grab`, `scribble` (ran, rerun), `peek3` (ran by C), `envpeek` (ran by A), `unhide` (ran, rerun), `hog` (ran by C) | about 30 core lines of proxy (`CR:168`, read), about 80 for the host outside the core, a few lines of launcher wiring |
| 2 | Replace "`try` enforces that by replay, permutation and rerunning each refusal" as the purity guard. A deterministic read of `private/` or of the environment replays identically and is order-free, so `try` cannot see it (inferred from `A:439-441`, read). State that confinement is the guard and `try` checks determinism | `A:439-441` | `grab` gave the same log, `17e06a5cc693`, in B's run and in my rerun (ran) | text |
| 3 | A host error, a timeout or a closed pipe is a fault, never an answer. The kernel appends `sys.fault {mechanism, hook}` and ends the run; the lab excludes the row. Each host call has a deadline in ticks or a fixed wall bound recorded in `Limits` | section 7, `A:218`, lab flags | `J/probe_fault.py` (ran): a raising `sees` hid every fact and changed the sealed result with nothing in the log | about 10 core lines |
| 4 | The host does not keep its own fold. It imports the one fold module the kernel uses, which is in the core file set. Facts go to every host in one message per appended fact; `refuse` gets the acting seat's delivered view | `A:263`, section 7 | `C:213` (read); `BR:181-184` (read); the round-trip count in `H/results.json` (per C, 3,640 per toy run) | inside change 1 |
| 5 | A closed table in sight of mechanism effects the kernel honors. First row: `m.<mech>.restart` becomes `sys.session {restarted}` | `A:263`, section 7 | `SK/results.json` `6_size` "B8-reset" 7 lines (per B and C); `APR:186` (read) | about 7 core lines |
| 6 | The agent-facing renderer of delivered facts is named in the design and its AST goes into the cid, next to the guide hash | `A:222-224` | `CR:113-115,142-143` (read); `A:349` (read) | about 3 lines |
| 7 | Each harness driver declares a capability record (resume, mid-turn inbox, tool-call ids, usage reporting). The launcher's preflight refuses a design whose needs a seat's harness cannot meet, before spend | `A:271,276` | dsh's record shape (`DSH/packages/subagent/subagent/src/types.ts:140-146`, read); `BR:198` and `CR:141` both adopt it | about 15 lines outside the core |
| 8 | Box backends and gateway routes stay a closed list in the trusted tier. Add a `Route` protocol so routes have a seam like `Box` | `A:270-275` | `BR:160-169,199` (read); `CR:107-109` (read) | about 10 trusted lines |
| 9 | Step 7's check adds the hostile-mechanism fixtures to `attacks/`, each with a control that lands on the unconfined host: `peek`, `sneak`, `grab`, `scribble`, `envpeek`, `unhide`, `flaky`. B7 at 100 seats is measured with hosting on | `A:621` | All hosting numbers are from one 4-seat, 12-tick scenario | fixtures |
| 10 | Until change 1 is built and its fixtures pass on a box kind, rows from that box kind carry no gate-soundness claim against mechanism code, printed on the claim the way box kinds already are | `A:110` | Same rule ARCH uses for box kinds (`A:110`, read) | text |
| 11 | Record the rejection in the rejected table: "Cordis-style (a) plugins for kernel, board or mechanisms. A co-resident plugin wraps the judge through `internal/get`; registration order decides waterfall results; dsh records no tree identity" | `A:565-575` | This file | one row |

Total core change is about 50 lines (changes 1, 3, 5, 6), so step 1's deletions must land first to keep the core
under the about-900 stop rule (`A:627-628`, read). No new dependency.

## Reuse from dsh

Ideas only. No dsh package or file should be copied into swarmory.

| Candidate | Verdict | Why |
|---|---|---|
| Cordis, loader, include (5,628 lines), boot glue (11,213) | no | TypeScript beside a Python core of about 890, and the features it adds (interception, waterfalls, HMR) are what goals 1 and 2 must deny (per R `R/cordis.md` section 5) |
| `subagent-claude-code`, `subagent-codex`, ACP | no | One task per run, final text only, no usage, host login, cannot join the board (per R `R/dsh-multi.md:184-209`). ARCH needs resume every turn and gateway-metered calls |
| Codex `app-server` JSON-RPC wire | reference only | Useful to read when writing a resumable Codex driver at step 9 (per R `R/dsh-multi.md`). Not a dependency |
| Team board | no | "Done" is self-declared (per R `R/dsh-multi.md:81`) |
| Capability record on each provider | idea | Change 7, with swarmory's own fields |
| Seam = definition + provider + consumer | idea, already in ARCH | Box, Harness, and the new Route |
| Registration returns its disposer | idea | Viewer panels only |
| "Not started" against "outcome unknown" closers | idea, already stricter in ARCH | ARCH's act keys (`A:98`, read) dedupe a resumed submit; dsh never uses its call key for idempotency (per R `R/dsh-core.md`) |
| Durability barrier in an optional row | anti-pattern | Removing one row makes "not started" false for a call that ran (per R `R/dsh-core.md:107`). ARCH keeps fsync before notify in the log (`A:261`, read) |

## Where I depart from the debaters

| Point | Debater | My ruling |
|---|---|---|
| Per-mechanism host as a flag, shared host by default | C (`CR:144`) | No. Always one host per mechanism. The extra cost over a shared host is about 45% on the toy, while hosting at all is about 35 to 50 times in-process (`BR:150-153`, ran by B). Goal 2 already pays the second cost |
| "Agents cannot author mechanisms" as the mitigation | B (`B:130-131`) | Too weak to rely on, as A showed (`APR:89-95`). Also irrelevant to the decision: `try` cannot catch a deterministic holdout read, so confinement is needed for goal 1's sealed holdout whoever writes the mechanism |
| Host errors | all three | Not addressed by anyone; change 3 |
| A-split's "kernel grows by rows" | A (`AP:96-99`) | Withdrawn by A (`APR:134-141`). Agree with the withdrawal. A frozen kernel bundle is a core edit under another name (`CR:66-72`, read) |
| Product-edge (a) | A (`AP:48`) | Withdrawn (`APR:142-145`). One provider per slot leaves DI nothing to arbitrate |

## Open checks, with the result that would change a decision

| Check | Changes the decision if |
|---|---|
| B7 at 100 seats with one confined host per mechanism and per-fact batching | It misses ARCH's budget (`A:621`, read). Then batching must improve before step 7 passes, or the per-mechanism split moves to a measured flag |
| Modal form of the mechanism host | A sandbox round trip per fact is too slow. `sandbox-exec` does not exist on Linux (per APR, inferred), so the Modal host has no confinement until this is built; change 10 covers the gap |
| Refusal equality across the host boundary (`A:433,438-440`) | A refusal computed in the host differs from one computed in the kernel for the same delivered view |
| A tester who did not write the host attacks it | Any attack lands that the seven fixtures in change 9 do not cover |

Every timing above is from one 4-seat, 12-tick scenario on one Mac, unprofiled. The debaters reported a per-call range
of 104 to 189 µs over 10 runs (`CR:60`, ran by C) and did not find the limiter. I did not time anything new.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Boundary Discipline | I placed each part by what its process can reach, not by its name. That kept box backends and routes in a closed trusted list and put mechanisms behind the existing Box seam rather than a new sandbox |
| Attack the Premise | All three hosts assumed a hook either answers or is caught. I wrote that premise down and tested a hook that raises. The answer became `None`, which `sees` reads as "hide". That produced change 3 |
| Explain the Number | I kept the hosting costs with their run counts and spread, did not extrapolate them to 100 seats, and named B7 at 100 seats as the result that would change the per-mechanism decision |
| Laziness Protocol | I took the smallest set of ARCH edits the evidence forces (about 50 core lines) and declined every framework, Cordis or home-grown |
| Model the Domain | The board and task board stay fact kinds and rules, and mechanism effects the kernel honors become one closed table in sight rather than ad hoc verbs |

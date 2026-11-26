# Position B: keep the architecture of record

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git,
dynamics, agents) a plugin the way deepseek-harness (dsh) does, and whether that fits the architecture the tournament
and ARCH.md just settled.

## Thesis

Keep ARCH. A sealed kernel owns the log, door, sight, judge, store and meter; mechanisms are (c) pure rules on a kernel
tick; harnesses, boxes and gateway routes are (d) swappable backends behind narrow seams. Making those parts (a) Cordis
service plugins let one plugin wrap the judge, read the holdout and forge a verdict that survives restart, and made the
condition hash disagree with the run, so it breaks goals 1, 2 and 6 and buys only product-edge swaps that (d) seams
already give.

The sketch forces two changes to ARCH, and this position adopts both. Mechanisms must run where the holdout and the
secret are not, and the kernel must honor a mechanism's `restart` fact.

## Evidence marks and prefixes

**read** means I opened those lines this session. **ran** means I executed it this session. **inferred** is my
conclusion from read or ran evidence. **per R** means the claim rests on a reader note that cites the source; I did not
open the dsh source myself. No model was called, nothing was installed, no input tree was changed.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `R/` | `SP/plugin/read/` (reader notes: `cordis.md`, `dsh-core.md`, `dsh-multi.md`, `dsh-trust.md`, `swarmory.md`) |
| `SK/` | `SP/plugin/sketch/` (the two-variant sketch; `results.json` is its output) |
| `RR/` | `SP/plugin/debate/arch-rerun/`, my copy of the sketch, rerun this session |

**Rerun.** I copied the sketch to `RR/` and ran `python3 probes.py` there. It took 59 s wall time and wrote a
`results.json` identical to `SK/results.json` after key sorting (ran). Every sketch number below is therefore ran,
not only read. I added one probe, `RR/peek2_probe.py` (ran), described under "against".

**Which plugin.** Every use of the word names its meaning: (a) Cordis service plugin, (b) pi-style extension, (c) pure
rule, (d) swappable backend behind a narrow seam. "Variant P" is the sketch's (a) design. "Variant K" is the sketch's
ARCH-shaped design, (c) plus (d).

## Components under this position

| Component | What it is under B | Plugin meaning | Evidence |
|---|---|---|---|
| Log | Core file `kernel/log.py`, 95 lines. Keyed append-if-absent, payload hash, fsync before notify, `flock`, torn-tail truncate. The only writer is the kernel | none | `A:261` (read) |
| Board, messages | Not a component. A message is an `a.post` fact with `to`. Who sees it, and when, is the `sees` hook composed by max with any None hiding. Rendering the board into a prompt or a page is a view function in the worker or viewer | facts: none. visibility: (c). rendering: (d) | `A:165,431` (read); `SK/k/drivers.py:10-11`, `SK/k/swaps.py:14-18` (read) |
| Task board | Targets are mission data. A claim is an `a.take` fact. A lease is a `refuse` rule keyed by (line, target). "Done" is a judge verdict, never a self-report | (c) | `A:125,189-191,525` (read); `SK/k/mechanisms/lease.py:8-15` (read) |
| Git store | Core file `kernel/store.py`, 130 lines. Bare repo, pre-receive writes `a.push`, view repos filled on delivery | none | `A:267` (read) |
| Judge | Core file `kernel/judge.py`, 190 lines. Missions as data, answers compared in the judge. Change from ARCH: private cases and the holdout must not be readable by mechanism code (see "against") | none | `A:264,369` (read) |
| Dynamics, mechanisms | One file per mechanism. A factory returns any of `sees`, `wakes`, `refuse`, `emit`, composed by order-free rules. A loader imports the file and hashes its source into the condition. Change from ARCH: a `m.<mech>.restart` fact becomes `sys.session {restarted}`, and hooks run in a child process | (c) | `A:425-441` (read); `SK/k/kernel.py:83-95` (read) |
| Agents, harness drivers | Main's five drivers plus `Command`, behind the `Harness` protocol. The worker turn loop sits beside them in the seat box | (d) | `A:276-277` (read); `R/swarmory.md:278-279` (read) |
| Boxes | One `Box` seam of four verbs (`start`, `exec`, `live`, `stop`), `Net` fail closed. Backends `process`, `docker`, `modal` | (d) | `A:113,215,265,272-273` (read) |
| Gateway | Trusted tier, its own process. Holds every key and the subscription login, never the secret. Per-provider routes added at step 9 | trusted process; routes are (d) | `A:270,275,295` (read) |
| Viewer | Outside the core. A pure reader of the log with a steer box that posts `op.*` through the one verb table. If the owner wants hot swapping here, (a) composition is acceptable, because the viewer cannot change a fact | (d) by default; (a) acceptable | `A:283,624` (read) |
| Lab | Outside the core. Strict parse, condition hash, `ask`, `versus`, flags | none | `A:279` (read) |
| Missions | Data. `paths`, cases, a closed metric. Command form is a flagged fallback with no soundness claim | none (data, not code) | `A:188-196,370` (read) |

ARCH's line for what is core is "a part is core if two arms that differ in it could not be compared, or if an agent
could game the run through it" (`A:250-252`, read). Each row above marked "none" passes one of those two tests. Making
it an (a) plugin would let a design swap the thing two arms must share. The dsh-multi reader reached the same verdict
(`R/dsh-multi.md:281`, read).

## How each goal fares

| Goal | Under B (sealed kernel, (c) rules, (d) seams) | Under "everything is (a)" | Evidence |
|---|---|---|---|
| 1. Research instrument | Holds. All 6 orders of the mechanism list and a composition reversed inside the kernel give one condition hash and one log. Hash identity matched run identity in all 8 cases | Breaks. A hash over sorted rows, dsh's "row order carries no meaning" stance, did not change when rows were reordered, but the outcome did: red copied the hack at tick 2 instead of 4. Three different trees produced one log under three hashes. No hash computable from config tracked run identity | `SK/results.json:123-241` (ran: K orders, all `1cbdefab4e70` / `f97f1c03188c`); `SK/results.json:315-322,369-376` (ran: P base and reordered, same sorted hash `49ecf5eeab56`, logs `ef9ff90090ab` vs `cb0bc12d934c`); `SK/results.json:261-295` (ran); `R/cordis.md:58` (read) |
| 2. Sound gate | Holds through the surface. An `emit` of `judge.verdict` is refused by the namespace check. The `run` view exposes facts, group, standing and tick only. Does not hold around the surface (conceded below) | Breaks. A dynamics plugin wrapped the judge through `internal/get` with `prepend` and red ended with no standing. It read the holdout source with `fx.get`, which needs no inject. It appended a forged verdict as `judge`, and the forgery came back after restart from the log. Exclusive provision refused a second judge, but no attacker needs to replace what it can wrap | `SK/k/kernel.py:87-89,162-176` (read); `SK/results.json:19-20` (ran); `SK/p/ext/attacks.py:24,29,36` (read); `SK/p/core.py:19-20,74-75` (read); `SK/p/plugins/log.py:12-19` (read); `SK/results.json:43-63` (ran) |
| 3. Real work | Holds, with a cost. Swapping the agent driver is a 2-line function. A threaded board needed 7 lines outside the kernel plus 1 schema line in the door; without it all 48 posts were refused `bad_schema` | Holds, and cheaper at the edge. The threaded board was 1 new file plus a row change. A driver swap was 33 lines, because driver and dispatch live in one plugin | `SK/k/swaps.py:6-18` (read); `SK/results.json:550-551` (ran); `SK/p/ext/agents_lazy.py:6-33` (read) |
| 4. Any harness | Holds. Harnesses are (d) drivers behind one protocol; model calls go through the gateway, which reports usage | No gain. dsh's Claude Code, Codex and ACP subagents are (d) backends inside (a) shells. Each runs one task, returns text only, reports no usage and cannot join the board | `A:276` (read); per R `R/dsh-multi.md:184-209` (read) |
| 5. Small, editable core | Holds. K's whole base is 220 lines against P's 364. ARCH's core is 890. A mechanism is one file of 5 to 17 lines here; maverick took 17 lines and no kernel change | Breaks on size, mixed on editing. P's framework (113) is smaller than K's kernel (176), but it guards nothing. Real Cordis is 5,628 lines and dsh's boot glue another 11,213, about 19 times ARCH's core | `SK/results.json:598-713` (ran, `wc`); `SK/k/mechanisms/maverick.py:1-17` (read); per R `R/cordis.md:93,97,102` (read) |
| 6. Restart and replay | Holds. After the turn snapshot and the re-derive step, 227 of 227 and 231 of 231 crash points restarted byte-equal. The fix is 9 kernel lines, written once | Holds in the sketch, at a recurring cost. 237 of 237 and 239 of 239 byte-equal, but the fix is spread over log, board, agents and reset, and each new agents plugin repeats it. dsh puts its write-ahead barrier in an optional plugin row; remove the row and a crash can report "not started" for a call that ran | `SK/results.json:408-429` (ran); `SK/k/kernel.py:63-64,80-83` (read); `SK/p/ext/agents_lazy.py:18-20` (read); per R `R/dsh-core.md:87,107,157` (read) |

## Cost in lines and new dependencies

| Item | Lines | Where | Evidence |
|---|---|---|---|
| ARCH core as budgeted | 890 | kernel | `A:269` (read) |
| ARCH trusted tier | 650 (about 850 after step 9) | gateway, launcher, backends | `A:274-275` (read) |
| Kernel honors a mechanism `restart` fact | about 7 | sight, kernel | sketch analogue `SK/k/kernel.py:71-72,93-95,110-112` (read, `# B8-reset`) |
| Re-derive `emit` facts after folding the log | about 4 | kernel | `SK/k/kernel.py:63-64,80-83` (read) |
| Turn snapshot | 0 new; ARCH already has `sys.turn {upto}` | sight | `A:161` (read) |
| Mechanism hooks in a child process, called over a pipe with JSON in and out | about 40 to 60 (inferred, not built) | kernel | needed by the 1c and peek2 results below |
| Each fact-schema change (for example `re` on `a.post`) | 1 per change | door | `SK/results.json:550-551` (ran) |
| **Total change to ARCH** | **about 50 to 70 lines**, which keeps the core near the 900 stop rule only if step 1's deletions land first | | `A:627-628` (read) |
| New dependencies | **none**. Standard library only | | `SK/probes.py:1` (read) |

For comparison, adopting (a) brings a framework with no Python port. The Cordis core, loader and patch engine are 5,628
TypeScript lines, and dsh's smallest working tree mounts 36 packages and 47,328 lines (per R `R/cordis.md:93`,
`R/dsh-core.md:51`, read). A Python imitation that keeps only `internal/get`, exclusive provision and three dispatch
modes was 113 lines in the sketch, and it guarded nothing (`SK/p/core.py`, ran `wc`).

## Strongest evidence for this position

1. **A plugin that can wrap does not need to replace.** P refused a second judge, as Cordis does (`SK/results.json:58-60`,
   ran; per R `R/cordis.md:122`, read). The same plugin then wrapped the judge through the `internal/get` waterfall and
   removed red from the scoreboard (`SK/p/ext/attacks.py:9-24`, read; `SK/results.json:62-63`, ran). In real Cordis
   only convention stops this (per R `R/cordis.md:130,133`, read). The tournament ranked gate soundness above everything
   and chose unified because no gate attack landed on it (`D:12-15`, read). Kernel, the prototype whose gate was a
   userspace program, had a 57 B `__ne__` forgery land (`D:39`, read).
2. **The forged verdict survives restart.** P's log appends with any `by` and checks no caller
   (`SK/p/plugins/log.py:12-19`, read), so replaying the log gives "zz" again (`SK/results.json:43-50`, ran). Goal 6
   then faithfully reproduces a poisoned run. dsh's `Session.append` has the same shape (per R `R/dsh-trust.md:38`,
   read). K refused the same emit at the namespace check (`SK/k/kernel.py:87-89`, read; `SK/results.json:19-20`, ran).
3. **Natural (a) code is order-dependent, and the hash cannot see it.** The P `announce` listener decides without
   calling `next()`, which is how a waterfall listener is written (`SK/p/plugins/dynamics.py:17-23`, read). Its row
   position changed when the hack crossed groups (`SK/results.json:322,376`, ran). P's maverick changed which refusal r2
   saw, 11 maverick and 0 not_held against 5 and 6, by row order alone (`SK/results.json:471-482`, ran). K logged 11 of
   the same refusals in either order (`SK/results.json:434-449`, ran). The tournament had already measured this failure
   in four prototypes and kept only commutative composition (`D:78,99`, read; `R/swarmory.md:93-102`, read).
4. **An honest condition hash under (a) is a runtime observation.** The runtime listener-chain hash was the only one
   that matched the reordering, yet it missed a config patch (`SK/results.json:320,347`, ran: both `d683c52a5c8e`).
   Hashing ordered rows plus source caught every change but split one run into three conditions
   (`SK/results.json:261-295,369-376`, ran). Splitting orphans paid replicates, the reason ARCH took the git sha out of
   the hash (`A:87`, read). dsh records no tree hash at all (per R `R/dsh-trust.md:98,101`, read).
5. **The tournament already tested the (a) premise and dropped it.** Mechanisms as long-lived services cost about 170
   lines for unified's B8 against 20 to 34 for in-process rules, and were nondeterministic (`D:63-65,100`, read).
   legion's `Resource` and world service were rejected for the same reason (`R/swarmory.md:188-192`, read).

## Strongest evidence against this position, and what I concede

1. **K's boundary is an API plus a lint, not a sandbox.** A format string read the holdout through `__globals__` with
   the lint on (`SK/k/mechanisms/peek.py:6`, read; `SK/results.json:28-33`, ran). A closure walk under a plain import
   set a standing the log does not contain (`SK/k/mechanisms/sneak.py:5-6`, read; `SK/results.json:3-13`, ran). I
   tested the obvious patch. With `holdout_check` deleted from the kernel module, a walk through
   `ast.sys.modules[common]` still leaked `(None, 'ab')` (`RR/peek2_probe.py:18`, ran). Any code in the process can
   reach anything loaded in the process. ARCH loads mechanisms into the kernel process, which holds `private/` and the
   secret (`A:282,295`, read; `R/swarmory.md:243-247`, read). **Conceded.** ARCH as written does not meet goal 2
   against a hostile mechanism. The fix is a process boundary, as the Cordis paper itself says (per R `R/cordis.md:84`,
   read). Two mitigating facts remain. Agents cannot author mechanisms, so this is a researcher-side threat, not the
   agent-side threat goal 2 names (inferred from `A:425-426`, read). And a pure (c) rule can cross a pipe as plain data
   and stay deterministic, while an (a) plugin that wraps services and listens on waterfalls cannot without becoming
   the long-lived service the tournament rejected (inferred from `D:100`, read).
2. **Subtractive mechanisms needed a kernel change in K and none in P's framework.** Reset took 13 rule lines plus 7
   kernel lines in K, and a 22-line plugin with no framework change in P (`SK/k/mechanisms/reset.py`,
   `SK/p/ext/reset.py`, ran `wc`). This was the B8 gap in every hook-style prototype (`R/swarmory.md:112-122`, read), and
   ARCH has no hook that can restart a seat (`R/swarmory.md:300`, read). **Conceded.** ARCH needs the `restart` fact.
   The P advantage is smaller than it looks, though. P's reset still changed the agents plugin by 6 lines and the log
   plugin by 1 (`SK/p/plugins/agents.py:7-13`, `SK/p/plugins/log.py:31`, read). Those are the parts ARCH calls core.
   "No framework change" in P means only that the 113-line context did not change.
3. **Product swaps were cheaper in P.** The threaded board touched 1 file in P and 1 kernel line in K
   (`SK/results.json:550-551`, ran). **Conceded** for the viewer and board rendering. A fact schema is the shared
   language, and changing it is a core change in dsh too: the session event vocabulary has 117 runtime dependents and a
   change to it is an on-disk format break (per R `R/dsh-core.md:128,140`, read).
4. **Replay did not separate the designs in the sketch.** Both replayed byte-identically, because the sketch runs on one
   thread with ticks and list-order activation (`SK/results.json:398-407`, ran). The real sources of (a) drift, dropped
   `emit` promises, concurrent teardown and `Promise.all` activation, are read, not measured (per R
   `R/cordis.md:108-117`, read). **Conceded.** Goal 6 evidence against (a) is from reading and from the cost of the fix,
   not from a divergence the sketch produced.
5. **P's framework is smaller than K's kernel.** 113 lines against 176 (ran `wc`). **Conceded.** The K kernel also
   holds the log, door, judge and sight that P spreads over 197 lines of plugins (`SK/results.json:598-713`, ran).
6. **The sketch's `run` is wider than ARCH's.** In K, `run.facts` returns every fact, while ARCH says `refuse` answers
   only from facts delivered to the acting seat (`SK/k/kernel.py:171-172`, read; `A:438-440`, read). So the sketch
   tested a weaker K than ARCH specifies. This cuts in K's favor on leaks and against it on the 1c result, which does
   not depend on `facts` contents.

## Verdict for each item the owner named

| Item | Verdict | Meaning | Probe |
|---|---|---|---|
| Message board | Facts plus a (c) visibility rule. The rendered view may be (d), or (a) outside the kernel | (c) core, (d) or (a) view | 2a, 5a |
| Task board | Fact kind plus a `refuse` rule. Done means a judge verdict | (c) | 4b; `R/dsh-multi.md:81,127,137` (read) |
| Git | Kernel store | none | 1d (the store is where `a.push` facts come from) |
| Dynamics | Pure rules, source hashed, run in a child process | (c) | 2a to 2d, 1c |
| Agents | Harness drivers | (d) | 5b |

## Principles applied

| Principle | Choice it changed |
|---|---|
| Boundary Discipline | I asked where each guard sits. In P there is none between plugins. In K the guard is the `run` view and the namespace check, and peek2 showed that is not a boundary against hostile code. That moved this position from "ARCH as written" to "ARCH plus a process boundary for mechanisms" |
| Model the Domain | The board and task board stay fact kinds and rules, not services, because "done" must be a verdict the agent cannot write. That is why they have no row of their own in the cost table |
| Laziness Protocol | I priced (a) against the 890-line core and chose the smallest changes the sketch forced (about 50 to 70 lines) over adopting a framework |
| Explain the Number | I reran the probes instead of trusting the report, and kept the replay result out of the case for B because the sketch's single thread explains its equality |
| Make Operations Idempotent | The restart fix belongs in one place that every mechanism inherits. In K it is 9 kernel lines once; in P each new plugin with side effects repeats it |

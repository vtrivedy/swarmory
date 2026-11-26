# Judge 2 of 3: product and extensibility lens

**Owner's goal.** The owner wants to know whether swarmory should be built like deepseek-harness, with the message
board, task board, git, dynamics and agents all plugins, and whether that fits what the tournament and the
legion/msgboard comparison just settled in ARCH.md.

**Verdict.** Position C (split), as updated in its rebuttal, wins. Two amendments come from the other positions. Box
backends and gateway routes stay a closed list in the trusted tier (from B). The mechanism host is launched as a box,
with the `process` box's scrubbed environment and file deny, and is fed one batched round trip per fact (from A). No
part of swarmory should be an (a) Cordis service plugin. Through the product and extensibility lens, (a) buys nothing
that a researcher or a harness author can count in lines, and it delays the first real run.

## Which "plugin", marks, prefixes

Every use of "plugin" names its meaning. (a) is a Cordis service plugin. (b) is a pi-style extension on a fixed event
surface. (c) is a pure rule the kernel calls. (d) is a swappable backend behind a narrow seam.

**read** means I opened the lines this session. **ran** means I executed it this session. **inferred** is my
conclusion from read or ran evidence. **guess** is a cause I did not observe. No model was called. Nothing was
installed. I wrote only this file and the folder `SP/plugin/judge-2/`.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `R/` | `SP/plugin/read/` |
| `SK/` | `SP/plugin/sketch/` |
| `DB/` | `SP/plugin/debate/` |
| `J/` | `SP/plugin/judge-2/` (my rerun) |
| `M/` | `SP/compare/main-bf8/swarmory/` |
| `DSH/` | `SP/ext/deepseek-harness/` |

The task names a sketch report at `SP/plugin/sketch/REPORT.md`. No such file exists (ran `find`). I used the sketch's
code and `SK/results.json` directly.

## What I checked myself

| Claim | Where it is made | What I found |
|---|---|---|
| A P dynamics plugin wraps the judge through `internal/get`, reads the holdout with `fx.get`, and forges a verdict through `log.append("judge", ...)` | `DB/arch.md`, `DB/all-plugin.md` | `SK/p/ext/attacks.py:9-24,27-29,32-37` (read). `SK/results.json` `1_gate`: wrap, read and forge `landed: true`; forge `after_restart_from_log: ["zz", false]`; replace refused (read) |
| A format string read the holdout past K's lint | all three cases | `SK/k/mechanisms/peek.py:6` is `"{0.facts.__func__.__globals__[holdout_check].__code__.co_consts}".format(run)` (read). `1_gate` "K format-string read, lint on" `landed: true`, leak `(None, 'ab')` (read) |
| dsh's capability record has no field swarmory needs | `DB/arch-rebuttal.md:97-98` | `DSH/packages/subagent/subagent/src/types.ts:140-146` holds `agentOptions`, `agentPreset`, `outputSchema`, `depthLimit` (read). Correct |
| dsh's Claude Code plugin only registers a (d) provider | `DB/all-plugin.md:76` | `DSH/packages/subagent/subagent-claude-code/src/index.ts:141-145` is `ctx.subagents.registerProvider(new ClaudeCodeProvider(...))` (read). Correct |
| Main makes a new harness "one file in this folder and one entry here" | `DB/arch-rebuttal.md:175`, `DB/split-rebuttal.md:141` | `M/harness/__init__.py:1-3,12` (read). Correct |
| Sketch line counts (K maverick 17, reset 13 plus 7 kernel; P reset 22 plus 6 in agents and 1 in log; P threaded board 29; K swaps 18; 48 `bad_schema` refusals) | all three cases | `SK/results.json` `5_swap` and `6_size` (read). All match |
| A shared host lets `hog` rewrite embargo even under the sandbox; a file deny stops `peek3` | `DB/split-rebuttal.md:56-59` | I copied `probe2.py` and its `mechs/` to `J/x/` and ran it (39.5 s). Logs: base plain and base sandboxed `f97f1c03188c`; `peek3` plain `a7c376193916` (leak), sandboxed `fe0590c9ebe5`; `hog` plain and sandboxed both `8b3597f10dbc` (ran). Reproduced |

One number did not reproduce. Split reported 104 to 189 µs per host round trip over 10 runs
(`DB/split-rebuttal.md:60`, read). My rerun measured 391, 647 and 1,279 µs over 3 runs (`J/x/results.json`, ran). I
did not profile. Other workflow agents were running on this machine at the same time, which is a likely cause (guess).
The point for the verdict is that the host's cost is noisy and unmeasured at scale, so it must be gated by a check, not
assumed.

## The product and extensibility lens

Goals 3, 4 and 5 ask three questions. How many lines does a researcher write to add a mechanism? How many does a
harness author write? How soon does a person get a real run?

### Lines a researcher writes

| Task | K, ARCH-shaped (c) | P, plain (a) | Evidence |
|---|---|---|---|
| maverick (unseen B8) | 17, no kernel change | 20, no framework change | `SK/results.json` `6_size` (read) |
| reset (subtractive B8) | 13, plus 7 kernel lines once | 22, plus 6 lines in the agents plugin and 1 in the log plugin | same (read); `DB/arch.md:137-139` |
| embargo | 7 | not built as a separate file | same (read) |
| threaded board | 18 in `swaps.py` (two swaps), plus 1 schema line in the door | 29, one file | same, `5_swap` (read) |
| ARCH step-10 bar | "A stranger writes maverick and reset in 35 lines or fewer and passes `try` first time" (`A:624`, step 10 check, read) | | K meets it at 30 lines once the restart fact exists (inferred from the rows above) |

The (a) form does not shrink a mechanism. P's reset is longer than K's and still edits two of the parts ARCH calls core.
The tournament found the same thing across 11 prototypes. Every in-process style wrote B8 in 10 to 49 lines
(`R/swarmory.md:90-91`, read). Line count never separated the styles. Order and leaks did.

All three positions now keep mechanisms as the same (c) file. Moving that file into a host process costs the
researcher 0 lines (inferred from `DB/split/host.py`, 49 lines, which loads the unchanged K mechanisms). The host is
a kernel concern the researcher never sees.

### Lines a harness author writes

| Item | Lines | Evidence |
|---|---|---|
| Main's Claude Code driver, all of it | 125 | `M/harness/claude_code.py` (ran `wc -l`) |
| Main's smallest driver, Deep Agents | 49 | `M/harness/deep_agents.py` (ran `wc -l`) |
| dsh's Claude Code provider package source | 893 | `DSH/packages/subagent/subagent-claude-code/src/*.ts` (ran `wc -l`) |
| dsh's Claude Code provider behaviour | one query, no resume, no mid-turn input, final text only, no usage, host login | `R/dsh-multi.md:189-197` (read) |

A harness author writes the same (d) driver under every position. The (a) shell adds a registration call and nothing
the driver needs. dsh's provider is 7 times main's driver and does less of what ARCH requires (inferred from the rows
above). Goal 4 is served by the `Harness` protocol main already has (`M/harness/base.py:36-73`, read) and by
`Command` for any other agent (`M/harness/__init__.py:24-30`, read).

One finding the debaters missed. Main's `Harness` protocol already carries capability fields: `conversations` (can a
session resume), `hooks` ("it runs `swarmory inbox --hook` mid-turn"), `takes_args` (`M/harness/base.py:48-52`, read).
ARCH already names `hooks_midturn` (`A:351`, read). So the "capability record" the debate credits to dsh mostly exists.
What is missing is the check. The launcher's preflight should refuse a design whose mechanisms need mid-turn delivery
when a seat's harness has `hooks = False`, before any spend. That is a few lines in `launcher.py`, not a new record
type (inferred from `A`, Launcher row, "preflight list shared with `try` and `--dry-run`", read).

### How soon a person gets a real run

ARCH puts the first real agent at step 5, "right after the judge and box" (`A:93` ruling 11 and `A:619` step 5, read). Under
A-split every kernel part is a row in a loader (`DB/all-plugin.md:46`, read), so the loader and its about 380 lines
(`DB/all-plugin.md:131`, inferred there) come before step 2 (inferred). Under split, the new core lines (host proxy
about 30, restart fact 7) belong to step 7, "Time and sight" (`A:621`, step 7, read). Step 5 is not delayed. The capability
check lands with the launcher at step 5. Through goal 3, this is the strongest reason to reject (a). It puts framework
work in front of the first run and gives the person nothing they can see.

### What the operator sees

dsh's user-facing gain from (a) is profiles and hot reload (`R/cordis.md:58,145`, read). Hot reload has no buyer
inside a run that must stay comparable (`R/cordis.md:145`, read), and ARCH makes the viewer a pure reader with a steer
box (`A:94`, ruling 12, read). The one place a person benefits from swapping parts during work is the viewer. A (b) panel
registry with disposers covers that in about 30 lines of JS (`DB/split.md:96-103`, inferred there). I accept it for
step 10, because the owner named the message board and the task board, and those are exactly the two panels a
person would want to swap.

## Does "everything is a plugin" align with the tournament and the legion/msgboard debate?

Partly. It agrees at the edge and conflicts at the instrument.

### Where it agrees

| Owner's idea | Tournament or ARCH line that agrees | Evidence |
|---|---|---|
| Agents are swappable | "One Box seam of four verbs with `Net = none \| allow-list`, fail closed, ported from main" | `A:96` (read) |
| Agents are swappable | Harness drivers, "Five drivers ... plus `Command`", counted outside the core | `A`, Harness drivers row, Tier `outside` (read) |
| The board is not part of the kernel | "steering is `op.*` facts through the one verb table"; messages are `a.post` facts | `A:72-73`, `A:165` (read) |
| dynamics are swappable | "A mechanism is one Python file in `mechanisms/` whose factory returns any subset of four pure hooks ... A design names it" | `A:425-426` (read) |
| A small core with everything else pluggable | dsh itself has a sealed core in practice. Cordis has 400 runtime dependents, the session vocabulary 117, the agent loop 4 | `R/dsh-core.md:127,128,134` (read) |

So the owner's instinct matches how ARCH already treats agents, boxes and dynamics. It also matches what dsh is once
its dependency graph is read rather than its README.

### Where it conflicts

| Owner's idea | Line it conflicts with | Evidence that decided it |
|---|---|---|
| The judge, log or git as plugins | "A part is core if two arms that differ in it could not be compared, or if an agent could game the run through it" (`A:250-251`, read) | Unified won because "no gate attack landed (0 of 12)"; "Every other tested prototype had a forged record land" (`D:12-15`, read). P's wrap, read and forge all landed, and the forgery survived restart (`SK/results.json` `1_gate`, read) |
| Plugins composing through listener chains, waterfalls and bail | "Only commutative rules survive: max with None, AND, first refusal" (`D:99`, read) | P's maverick changed refusal reasons 11/0 to 5/6 by row order alone (`SK/results.json` `4_extension`, per `DB/arch.md:107-109`) |
| Dynamics as long-lived services (dsh's team service, legion's `Resource`) | "Mechanisms become in-process pure rules with commutative composition, not long-lived programs" (`D:63-64`, read) | "About 170 lines for unified's B8 against 20 to 34 in-process" (`D:100`, read); legion's `Resource` rejected on the same evidence (`R/swarmory.md:188`, read) |
| A plugin may write any fact kind | "Agents supplying events or judge-owned kinds" rejected (`D:102`, read) | P's `log.append` took `by` from the caller (`SK/p/ext/attacks.py:36`, read) |
| Hash the plugin tree to identify a condition | Ruling 5: "A sha in the hash orphans every paid replicate on any commit" (`A:87`, read) | A sorted-row hash missed a reorder that changed the outcome (`SK/results.json` `2_condition`, per `DB/arch.md:67`) |

### The one place the plugin debate changes a tournament ruling

`D:63-64` says mechanisms become **in-process** pure rules. `D:66-67` records that this judge's predecessor "left it
open, noting that no tester attacked an in-process seam built on a closed surface" (read). The sketch is that attack.
K had a closed four-hook surface, a narrow `run` view and an AST lint, and a format string and a closure walk still got
through (`SK/results.json` `1_gate`, read). Then `grab`, `peekdisk` and `peek3` showed that a separate process without a
file deny reads the holdout from disk (`DB/arch-rebuttal.md:112-118`, `DB/all-plugin-rebuttal.md:51-52`, read;
`peek3` reproduced in `J/x/`, ran).

So the open point closes against "in-process". The reasons `D:100` gave against long-lived processes were wall-clock
nondeterminism and 170-line mechanisms. A host that runs the same pure (c) file, with no clock, composed by the
kernel, keeps the 5 to 17-line mechanism and gave byte-equal logs to the in-process run (`DB/split.md:158-164`, read;
base `f97f1c03188c` in my rerun, ran). That honours `D:100`'s reasons while changing `D:63`'s word "in-process".

## Where the line falls

| Part | Meaning | Where it runs | Who writes it |
|---|---|---|---|
| Log, door, sight, judge, meter, store | none. Sealed core | kernel | owner |
| Lab statistic (`versus`, flags, sealed holdout report) | none. One file, outside the core, no plugin surface | operator CLI | owner |
| Message board | `a.post` facts. Visibility is `sees` (c). The operator's view is a (b) panel | kernel facts; host rule; browser panel | owner for facts; researcher for `sees`; anyone for panels |
| Task board | `a.take` facts. Leases are a `refuse` rule (c). "Done" is a judge verdict only | same | same |
| Git | none. Kernel store | kernel | owner |
| Dynamics | (c), four hooks, order-free composition, source in the cid | one host process per mechanism file, launched as a box | researcher |
| Agents | (d) `Harness` driver plus `Command`, kept as main's list | seat box | harness author |
| Box backends | (d) `Box` seam, closed list | kernel launcher (trusted) | owner |
| Gateway routes | (d) behind a small `Route` protocol, closed list | gateway (trusted) | owner |
| Mission importers | (d) writing a mission folder that the lab parses strictly | operator CLI | anyone |
| Viewer panels | (b) handlers with disposers on the fixed log-tail surface | browser | anyone |

The rule behind the line has two parts. ARCH's core test decides what is sealed (`A:250-252`, read). Split's process
test decides what a plugin may hold. An edge plugin may hold no more than the process it runs in already exposes
(`DB/split.md:39`, read). Box backends and routes fail the second test, because they run beside the secret and the keys
(`A`, section 5.1 "What runs where", read). So they look like plugins and are reviewed like core.

### Rulings on what the rebuttals still dispute

| Dispute | Ruling | Why |
|---|---|---|
| Box backends and routes: glob loader (split round 1) or closed list (B) | Closed list | They run where the secret and keys are (`A`, section 5.1, read). New backends are rare. The product gain of a loader is one list line (`DB/arch-rebuttal.md:173-177`, read) |
| Harness drivers: glob loader or main's list | Main's list | Split dropped its own loader (`DB/split-rebuttal.md:141`, read). A driver runs in the seat box, so a loader would be safe, but it saves one line |
| One shared host or one per mechanism | One per mechanism, always | `hog` lands in a shared host with or without the sandbox (ran). Split's C8 flag would add a second mode and a provenance field. One mode is simpler to reason about and to test. The toy cost difference was 0.67 s against 0.97 s (`DB/arch-rebuttal.md:150-153`, read) |
| Host confinement | The `process` box profile, launched through the Box seam as kind `mechanism` | `peek3` and `grab` land without a file deny and fail with it (ran; `DB/arch-rebuttal.md:116`, read). The profile already exists (`A`, Local backends row, read). Reusing it adds no new sandbox code |
| Renderer AST in the cid (split C6) | Pin rendering in the kernel's `next` and `inbox` answers instead | ARCH says "The answer is the prompt" (`A:349`, read), and the core AST is already in the cid (`A`, `Condition` in section 3, read). Saying so in section 6.2 closes the gap with 0 new lines. If a researcher later needs to vary presentation, add a fifth (c) hook then, with its own B8 |
| Kernel gains verbs as rows (A) or as lines (B, C) | Lines, through a closed table of honoured mechanism effects in `sight.py`, starting with `restart` | A conceded that a frozen kernel row is the same edit in another file (`DB/all-plugin-rebuttal.md:134-145`, read) |

## Changes ARCH.md should take

| # | Section | Change | Cost | Step |
|---|---|---|---|---|
| 1 | 1.2, new ruling 19 | Mechanisms run out of process. Each mechanism file gets its own host, launched through the Box seam as kind `mechanism` under the `process` profile (scrubbed env, file reads and writes denied outside the mechanism folder, no network). On Modal it runs in a sandbox with no Secret. The kernel sends one batched message per appended fact and composes the answers. Cite this file's rerun and `DB/arch-rebuttal.md` as evidence | about 30 core lines (proxy in sight), about 80 outside (host with batching) | 7 |
| 2 | 4, Mechanisms row | Owner process changes from "kernel (loaded at boot)" to "mechanism host, one per file" | 0 | 7 |
| 3 | 7, purity paragraph | Replace "`try` enforces that by replay, permutation and rerunning each refusal" as the only guard. Behaviour checks stay. The host's confinement is what keeps a hostile hook from the holdout and the log | text | 7 |
| 4 | 3 and 4, Sight row | Sight honours `m.<mech>.restart {seat}` as `sys.session {restarted}`. Keep honoured effects as a closed table, one row per effect | about 7 core lines | 7 |
| 5 | 4, Launcher row | Preflight refuses a design whose mechanisms need mid-turn delivery when a seat's harness has `hooks = False`, and one that needs resume when `conversations` is unset. Uses main's existing fields | about 15 lines, trusted | 5 |
| 6 | 6.2, step 3 | State that the kernel renders delivered facts into the turn text, so rendering is covered by the core AST in the cid. The worker passes text through | text | 7 |
| 7 | 4, Gateway routes row | Name a `Route` protocol (`match`, `signin`, `forward`, `usage`), closed list | about 10 lines, trusted | 9 |
| 8 | 4, Viewer row | Panels are (b) handlers with disposers on the log tail. Board and task views are the first two | about 30 lines JS | 10 |
| 9 | 10, step 7 check | B7 at 100 seats near 167 s runs with the hosts on. A refusal-equality check across the host runs against each seat's delivered view (`A:438-440`) | test only | 7 |
| 10 | 10, scripted experiments | Add the host attacks (`grab`, `scribble`, `peek3`, `hog`, `envpeek`) as fixtures with controls, and the Linux confinement for the host on Modal | test only | 7, 11 |
| 11 | 8 or a new note | Record that dsh was read and its (a) model rejected for the instrument, with the reasons in "Where it conflicts" above | text | now |

Net core change is about 37 lines, which keeps the core near the 900 stop rule only if step 1's deletions land first
(`A:627`, read). Nothing here adds a dependency.

## Reuse of dsh

Ideas only. No dsh package or file should be copied.

| What | Take | Why not the code |
|---|---|---|
| Capability check before spend | The check, on main's existing `hooks`, `conversations`, `takes_args` fields | dsh's fields are the wrong ones (`types.ts:140-146`, read) |
| Claude Code driver settings | Disallow `AskUserQuestion`; answer every permission callback with a fixed rule and log it; `persistSession` matches the resume policy | A few lines in main's driver (`R/dsh-multi.md:226-228`, read) |
| Codex `app-server` JSON-RPC | Read `wire.ts` (711 lines) as a reference if `codex exec` cannot resume well | TypeScript, and pinned to one Codex version (`R/dsh-multi.md:229-230`, read) |
| Readiness and write-scope overlap | As `refuse` or `emit` rules if a design wants dependency order | dsh exposes them as view helpers, not rules (`R/dsh-multi.md:64-67`, read) |
| "Not started" against "outcome unknown" on restart | Already stricter in ARCH's act keys and `outcome_unknown` | ARCH has it (`A:236`, read) |
| Disposer per registration | For viewer panels only | 30 lines of JS do it |
| Cordis, the loader, any package | Nothing | 5,628 framework lines and 11,213 of boot glue in TypeScript beside an 890-line Python core (`R/cordis.md:93,97`, read). The smallest tree installs 136 packages (`R/dsh-core.md:52`, read) |

## Open risks this verdict carries

1. **Host confinement on Modal is not designed.** `sandbox-exec` is macOS only (`DB/all-plugin-rebuttal.md:68`,
   read). The server container holds the Modal Secret (`A`, section 5.1, read). A host there needs a Linux file and
   env confinement, or its own Modal sandbox with millisecond round trips (guess). Batching per fact becomes required.
2. **Host cost at 100 seats is unmeasured.** My rerun was 3 to 7 times slower per call than split's (ran), cause
   unknown. Step 7's B7 check is the gate.
3. **New verbs remain owner edits.** No position removes that. "No way to lift another mechanism's hold" stays open
   under any order-free rule (`R/swarmory.md:120`, read; `DB/split-rebuttal.md:72`, read).
4. **The design-as-program avenue is still untested** (`D:118`, `R/swarmory.md:203-210`, read). It is a different
   answer to the owner's composition question and should not be confused with (a).

## Principles applied

| Principle | Choice it changed |
|---|---|
| Experience First | I scored each position by what a researcher, a harness author and an operator would notice. That put weight on step 5 not moving, and on the 0-line cost of the host to a researcher |
| Laziness Protocol | I ruled one host per mechanism with no flag, a closed list for boxes and routes, main's harness list with no loader, and rendering pinned in the kernel instead of a new hash |
| Subtract Before You Add | I took the capability check from main's existing fields instead of adding a dsh-style record, and kept the `re` field and a fifth hook out until a design needs them |
| Boundary Discipline | Each part's plugin meaning follows from the process it runs in and what that process holds. That kept box backends and routes in the trusted tier |
| Model the Domain | The board and task board stay fact kinds plus (c) rules. Only their views are pluggable |
| Minimize Reader Load | I rejected a fifth plugin mechanism (glob loaders) on top of the four seams ARCH already has, since each saves one list line |
| Explain the Number | I reran split's host probe, reported that the per-call cost did not reproduce, and kept that number out of the verdict's support |

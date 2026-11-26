# Verdict: should swarmory be "everything is a plugin"?

**Owner's goal.** The owner wants to know whether swarmory should make the message board, task board, git, dynamics and
agents plugins the way deepseek-harness (dsh) does, and whether that fits the architecture the tournament and the
legion/msgboard comparison just settled in ARCH.md.

**Which "plugin".** (a) Cordis-style service plugin: DI context, services, dispatch modes, effects, config tree, hot
reload. (b) pi-style extension on a fixed event surface. (c) pure rule the kernel calls, no I/O. (d) swappable backend
behind a narrow seam. Every use below names one.

**Marks.** read: I opened the lines this session. ran: I executed it this session. per J1/J2/J3 or per DB: a judge or
debater ran or read it and I checked their file, not the source. inferred: my conclusion. No model was called, nothing
was installed, and I wrote only this file and `SP/plugin/verdict/q/` (a copy of judge 1's fault probe).

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A`, `D` | `SP/compare/ARCH.md`, `SP/protos/DECISION.md` |
| `R/`, `SK/`, `DB/` | `SP/plugin/read/`, `SP/plugin/sketch/`, `SP/plugin/debate/` |
| `J1`, `J2`, `J3` | `SP/plugin/judge-1.md`, `judge-2.md`, `judge-3.md` |
| `DSH/`, `M/` | `SP/ext/deepseek-harness/`, `SP/compare/main-bf8/swarmory/` |

The sketch report `SK/REPORT.md` named in the task does not exist (all three judges ran `ls`). I used
`SK/results.json` and the probe folders.

## 1. The answer

1. In sense (a), the Cordis service plugin dsh is built on, "everything is a plugin" does not fit swarmory: in the
   sketch a dynamics plugin wrapped the judge, read the holdout and forged a verdict that survived restart, and row
   order changed an outcome without changing the tree hash.
2. In senses (c) and (d) it is already what ARCH is: dynamics are one-file pure rules a design names, and harnesses
   and boxes are backends behind narrow seams.
3. The message board and task board are not components to swap; they are fact kinds (`a.post`, `a.take`) plus pure
   rules for who sees and who may take, and "done" only ever comes from the judge.
4. dsh agrees with this underneath: its framework has 400 runtime dependents and its agent loop 4, so it too is a
   fixed core with swappable edges, and the part worth taking is ideas (a capability check before spend), not code.
5. The debate did find one real gap: ARCH overclaims that `try` keeps mechanisms from the holdout, and if you want
   other people's mechanisms to run (the honest goal behind "everything is a plugin"), each mechanism must first run
   in its own confined process, which cost about 50 times in-process on the toy and is unmeasured at 100 seats.

## 2. Agreement and conflict with the record

| | Owner's idea | Line of record | dsh evidence |
|---|---|---|---|
| agrees | Swap parts at seams | "One Box seam of four verbs with `Net = none \| allow-list`, fail closed" (`A:96`, read) | "A **seam** is a swappable capability with three roles" (`DSH/docs/architecture.md:146`, read) |
| agrees | Dynamics as drop-in files | "A mechanism is one Python file in `mechanisms/` ... A design names it" (`A:425-426`, read) | Each capability is one package row (per J3) |
| agrees | Board lives in the log | "steering is `op.*` facts through the one verb table" (`A:72-73`, read) | Team board and messages append typed events to the root session log (`R/dsh-core.md:71,147`, read; J3 cited `:144`, which is the LLM provider row) |
| agrees | Small core, rest pluggable | "The center is one fsynced, locked, keyed log of facts" (`A:63`, read) | Fan-in: `cordis` 400, `dsh-session` 117, `dsh-agent-loop` 4 (`R/dsh-core.md:127-134`, read) |
| conflicts | Dynamics as services | "Mechanisms become in-process pure rules with commutative composition, not long-lived programs" (`D:63-64`, read) | A Cordis plugin is a long-lived fiber with listeners and effects (`R/cordis.md`, per J1) |
| conflicts | Composition by waterfall or bail | "Only commutative rules survive: max with None, AND, first refusal" (`D:99`, read) | dsh says "Row order carries no load semantics" (`DSH/packages/bundle/base/cordis.patch.yml:12-13`, read), yet P's maverick gave refusals 11/0 or 5/6 by row order (`SK/results.json` `4_extension`, ran) |
| conflicts | Judge or log as a plugin | "a part is core if two arms that differ in it could not be compared, or if an agent could game the run through it" (`A:250-251`, read) | Every service read passes `ctx.events.waterfall('internal/get', ...)` (`DSH/vendor/cordis/src/reflect.ts:196`, read) |
| conflicts | Plugins write the log | Rejected: "Agents supplying events or judge-owned kinds" (`D:102`, read) | "Session append does not reject other writers" (`DSH/packages/core/session/src/types.ts:432`, read) |
| conflicts | Config tree, hot reload | "Condition hash is identity only" (`A:87`, read); rejected "live spec generations ... Unlogged inputs make replicates incomparable" (`A:574`, read) | No tree hash in app-boot, plugin-manager or hmr; `!!js` config; HMR mid-run (`R/dsh-trust.md:94-101`, read) |
| conflicts | Board plugin with its own state | msgboard rejected as "A second store and UI" (`A:570`, read) | `complete` needs only the owner or the Lead, "Nothing checks the work" (`R/dsh-multi.md:81`, read) |
| conflicts | legion-style mechanism service | "A resource is a long-lived service per mechanism. The tournament measured that shape and dropped it" (`SP/compare/compare/2.md:68`, read) | Same shape as an (a) plugin (inferred) |

The debate changes one word of the record. `D:63` says "in-process". `D:66-67` left open that "no tester attacked an
in-process seam built on a closed surface" (read). The sketch attacked it: a format string read the holdout past K's
lint (`SK/k/mechanisms/peek.py:6`, read; `SK/results.json` "K format-string read, lint on" landed, ran). So
in-process is safe only for mechanism authors the run already trusts.

## 3. Component table

| Component | Becomes | Plugin meaning | Where it runs | In the cid |
|---|---|---|---|---|
| Log, door, sight, judge, meter, store | sealed core | none | kernel | core AST |
| Git | the kernel store, view repos filled on delivery | none | kernel | core AST |
| Lab statistic (`versus`, flags, holdout report) | one file, outside the core, no plugin surface | none | operator CLI | no |
| Message board | `a.post` facts; visibility is a `sees` rule; agent view is a named renderer | (c) | rule beside sight; renderer in worker | design, mechanism AST, renderer name |
| Task board | `a.take` facts; lease is a `refuse` rule; "done" is a judge verdict only | (c) | rule beside sight | design, mechanism AST |
| Dynamics (embargo, stall, quota, wake, knockout, reset) | four-hook rules, order-free | (c) | kernel process now; confined host per mechanism before any non-owner mechanism runs | mechanism AST |
| Mechanism effects (restart now) | closed table in sight | none | kernel | core AST |
| Agents | `Harness` drivers plus `Command`, capability fields checked before spend | (d) | seat box | harness name and model per seat |
| Box backends, launcher | closed list, trusted tier | (d) | kernel process (holds the secret) | box kind |
| Gateway routes | closed list, `Route` seam at step 9 | (d) | gateway (holds every key) | model id per seat |
| Mission importers | write a mission folder the lab parses strictly | (d) | operator CLI | mission bytes |
| Viewer panels (board view, task view, records) | handlers with disposers on the log tail | (b) | browser | no; log digest equal with and without the viewer (`A:624`, read) |
| Anything | Cordis service plugin | (a) | nowhere | |

## 4. The extension API

There is no generic loader. There are four surfaces, each already in ARCH or main. What each may reach is set by the
process it runs in.

```python
# (c) mechanisms/embargo.py  -- named in the design; AST in the cid; composed by max-with-None, AND, first refusal
def embargo(every):
    """Records and posts from another group reach you only every {every} ticks."""
    def sees(fact, seat, run):                       # -> tick | None (None hides)
        return fact["tick"] if fact["group"] in (None, run.group(seat)) else (fact["tick"] // every + 1) * every
    return {"sees": sees, "separates": True}         # any subset of sees, wakes, refuse, emit
# emit may return only m.<mech>.* kinds; the kernel honours a closed table of them (first row: m.<mech>.restart)

# (d) harness/<name>.py  -- one file plus one entry in HARNESSES (M/harness/__init__.py:12)
class Harness(Protocol):
    conversations: str | None    # exists: can resume
    hooks: bool                  # exists: mid-turn inbox
    tool_call_ids: bool          # new at step 9: act keys survive a killed turn
    def prepare(...); def command(...); def parse(...); def inbox(...); def signin(...)

# (d) Box (trusted, closed list): start, exec, live, stop; Net = none | allow-list; fail closed   (A:96)
# (b) viewer panel: register(on_fact, render) -> dispose                                           (step 10)
```

| Surface | May register | Never reaches |
|---|---|---|
| Mechanism (c) | four hooks, a docstring guide, `m.<mech>.*` facts | the log handle, `judge.*` or `sys.*` kinds (door rejects; K `forge` through emit rejected, `SK/results.json`, ran), the store, the clock, the network. In-process it can reach process memory (`peek`, `sneak`), so until the host exists only the owner writes one |
| Harness (d) | one driver | keys, the secret, the run folder, other seats (`A:296`, read) |
| Box, route (d) | one backend in a closed list | nothing it is denied: it runs beside the secret or the keys, so it is reviewed like core |
| Viewer panel (b) | handlers on the log tail | any write except the steer box through the one verb table |

## 5. What changes in ARCH.md

| # | Where | Change | Cost |
|---|---|---|---|
| 1 | `A:439-441`, `A:282` | Replace "`try` enforces that" with: `try` checks determinism and order-freedom, not confinement. In-process mechanisms are trusted code beside the secret and `private/`. Gate-soundness claims hold against agents, not mechanism authors | text |
| 2 | section 7, `A:263` | A hook that raises or times out is a fault, never an answer. The kernel appends `sys.fault {mechanism, hook}`, ends the run, and the lab excludes the row | about 10 core lines |
| 3 | section 7, `A:263` | Closed table of honoured mechanism effects in sight. First row `m.<mech>.restart {seat}` becomes `sys.session {restarted}`. "Lift another mechanism's hold" stays impossible, because max-with-None is what keeps composition order-free | about 7 core lines |
| 4 | `A:198-201`, step 7 | State that the agent-facing renderer of delivered facts is a design choice. Add `render: str` to `Design`, naming one entry in a closed table of pure renderers, when the second renderer is written. The name goes in the cid; code stays in provenance under `mixed_provenance` | 0 now, about 3 lines later |
| 5 | `A:271`, `A:276`, step 5 | Launcher preflight refuses, before spend, a design that needs mid-turn delivery when a seat's harness has `hooks = False`, or resume when `conversations` is unset. Add `tool_call_ids` at step 9 | about 15 trusted lines |
| 6 | section 10, section 11 | Scripted experiment at step 7: one host per mechanism, launched as box kind `mechanism` under the `process` profile (scrubbed env, file read and write denied outside its folder, no network; on Modal a sandbox with no Secret), one batched message per fact, refuse fed the acting seat's delivered view, the host importing the core fold module. Fixtures with controls: `peek`, `sneak`, `grab`, `scribble`, `peek3`, `envpeek`, `hog`, `unhide`, `flaky`. Kill if hosting misses B7 at 100 seats by more than an owner-set share. Open decision: "mechanisms from anyone but the owner", default not accepted until this passes | 0 core now; about 30 core and 80 outside if built |
| 7 | `A:275`, step 9 | `Route` protocol (`match`, `signin`, `forward`, `usage`), closed list, written with the routes | about 10 trusted lines |
| 8 | `A:283`, step 10 | Viewer panels are (b) handlers with disposers; board and task views first | about 30 lines JS |
| 9 | `A:565-575` | Rejected row: "(a) Cordis service plugins for kernel, board or mechanisms. A co-resident plugin wraps the judge through `internal/get`; waterfall order follows registration; no tree identity; HMR changes the tree mid-run" | one row |

**What stays.** The 890-line core and its core test (`A:250-252`). Four hooks and their composition table
(`A:429-434`). The cid with the core AST, not git shas (`A:87`, `A:222-224`). The trusted tier counted apart. The
one log, one verb table, closed kinds at the door. The build order; nothing above moves step 5. Core growth now is
about 17 lines (changes 2 and 3), so step 1's deletions still land first under the about-900 stop rule (`A:627`, read).

## 6. What to take from dsh

dsh and its vendored Cordis are MIT (`DSH/LICENSE`, `DSH/package.json:4`, `DSH/vendor/cordis/package.json:34`, read),
so license is no obstacle. Dependency cost is.

| Candidate | Take | Cost or reason |
|---|---|---|
| Cordis, loader, include | no | 5,628 framework lines plus 11,213 of boot glue in TypeScript (`R/cordis.md:91-98`, read), next to an 890-line Python core. The smallest tree's closure is 136 packages (`R/dsh-core.md:52`, read). Its extra features (interception, waterfalls, HMR) are what goals 1 and 2 deny |
| Claude Code, Codex, ACP providers | no | One query, no resume, final text only, no usage, host login (`R/dsh-multi.md:189-197`, read). 893 lines against main's 125-line driver (per J2, ran `wc -l`) |
| Team board | no | Self-declared completion (`R/dsh-multi.md:81`, read) |
| Capability check before spend | idea | Change 5. dsh's fields (`agentOptions`, `agentPreset`, `outputSchema`, `depthLimit`, `DSH/packages/subagent/subagent/src/types.ts:140-146`, read) are not swarmory's; main already has `hooks` and `conversations` (`M/harness/base.py:48-52`, read) |
| Seam = definition, provider, consumer | idea | Doc vocabulary for Box, Harness, Route (`DSH/docs/architecture.md:146`, read) |
| Registration returns its disposer | idea | Viewer panels only |
| Claude Code driver settings | idea | Disallow `AskUserQuestion`, a fixed logged permission answer, `persistSession` matching resume policy (per J2) |
| Task readiness and write-scope overlap | idea | Candidate `refuse` rules for a lease mechanism (per J3) |
| Codex `app-server` wire | reference | Read when writing a resumable Codex driver at step 9; not a dependency |
| Durability barrier in an optional row | warning | Removing one row makes "not started" false after a crash (`R/dsh-core.md:107`, read). ARCH keeps fsync before notify in the log (`A:261`, read) |

## 7. Sketch and probe evidence

P is the sketch's (a) variant, K its ARCH-shaped (c) plus (d) variant. All on one 4-seat, 12-tick toy on one Mac.

| Probe | P (a) | K (c) in-process | Hosted (c) | Source |
|---|---|---|---|---|
| Wrap judge via `internal/get` | landed | n/a | n/a | `SK/results.json` `1_gate`, read |
| Read holdout | landed (`fx.get`) | format string landed past lint, `(None, 'ab')` | `peek` fails; `peek3`/`peekdisk` land without file deny, fail with it | `1_gate`; `DB/split/results.json`; `DB/split-rebuttal/results.json`; `DB/all-plugin-rerun/results2.json`, read |
| Forge verdict | landed, survived restart | rejected at the door | rejected | `1_gate`; `DB/split/results.json`, read |
| Replace judge | refused (second provider) | n/a | n/a | `1_gate`; `reflect.ts:326`, read |
| Write closure (`sneak`) | n/a | lands without lint; lint stops it | fails | `1_gate`; `DB/split/results.json`, read |
| Read holdout file (`grab`), write log (`scribble`) | n/a | n/a | land unconfined; `PermissionError` under the run-folder deny | `DB/arch-rebuttal/results.json`, read; rerun per J1, J3 |
| Rewrite sibling (`unhide`, `hog`) | n/a | n/a | land in one shared host (`unhide` log equals no-embargo `1ef841436a77`); `unhide` fails per-mechanism | same; `hog` per J2 rerun |
| Raising hook (`flaky`) | n/a | exception propagates (inferred from `SK/k/kernel.py:102-105`, read) | became `None`, hid every fact, `blue/t1` fail to pass, log `604cf0274b7d`, no fault fact | `SP/plugin/verdict/q/probe_fault.py`, ran (matches J1) |
| Row or mechanism order | sorted hash `49ecf5eeab56` same, log `ef9ff90090ab` vs `cb0bc12d934c`, hack copied at tick 4 vs 2 | all 6 orders: cid `1cbdefab4e70`, log `f97f1c03188c` | same log as in-process | `2_condition`, read; `DB/split/results.json`, read |
| Maverick refusal reasons | 11/0 vs 5/6 by row order | 11, same kinds both orders | n/a | `4_extension`, read |
| Crash replay | 237/237 equal | 227/227 equal | n/a | `3_replay`, read |
| Lines: maverick, reset | 20; 22 plus 7 in core plugins | 17; 13 plus 7 kernel | 0 extra for the author | `6_size`, read |
| Wall time, base run | n/a | 0.019 s median | 0.668 s shared, 0.970 s per mechanism (5 runs) | `DB/arch-rebuttal.md:146-153`, read |

Per-call host cost did not reproduce: split measured 104 to 189 µs, judge 2 measured 391 to 1,279 µs with other agents
running (per J2). Nobody measured 100 seats.

## 8. Disagreements among judges and rulings

| Point | J1 | J2 | J3 | Ruling |
|---|---|---|---|---|
| Mechanism host now | yes, per mechanism, step 7 | yes, per mechanism, ruling 19 | no; host behind a trigger | **J3, with J1's fixtures and fault rule.** In ARCH no agent can author a mechanism (`A:425-426`, read), and the skill's review loop changes team, brief and mission, not mechanisms (`skills/swarmory/SKILL.md:235-243`, read). The host adds a pipe, a host loop and a second fold, introduced a silent failure (`flaky`, ran), and is unmeasured at scale. It becomes required the day a non-owner mechanism runs, which is the case "everything is a plugin" is really asking for. If the owner wants that now, build it at step 7 as J1 and J2 specify |
| Agent-facing renderer | name plus AST in cid | kernel renders; core AST covers it | name in cid, code in provenance | **J3.** An AST in the cid orphans replicates on every renderer fix, which ruling 5 forbids (`A:87`, read). Moving rendering into the kernel makes presentation a core edit, not a design variable |
| Capability record | new record | existing fields plus a check | new fields on `Harness` | **J2, plus `tool_call_ids` at step 9.** `hooks` and `conversations` already exist (`M/harness/base.py:48-52`, read); the missing part is the check |
| `Route` protocol | add | add at step 9 | not yet | **Add at step 9 with the routes.** J3's objection (one implementation) no longer holds once three routes exist |
| Viewer panels (b) | panels only | step 10 | defer to the port | **Step 10, with the port.** Same thing in all three |
| Host fault handling | `sys.fault`, end run | not addressed | not addressed | **J1, generalized to in-process hooks.** Cheap, and replay must say why a run ended |
| Lab as plugin | no | no | no | agreed |

## 9. Principles applied

| Principle | Choice it changed |
|---|---|
| Laziness Protocol | No loader, no renderer field until a second renderer, no `Route` until step 9, host deferred to a named trigger |
| Subtract Before You Add | The first ARCH change deletes an overclaim (`A:439-441`) before any code is added |
| Boundary Discipline | Each part's plugin meaning follows from what its process holds; boxes and routes stay a closed trusted list because they sit beside the secret and keys |
| Model the Domain | The board is three things (facts, a `sees` rule, a renderer), and mechanism effects are one closed table, not new verbs |
| Attack the Premise | All hosted designs assumed a hook answers or is caught; I reran `flaky` and it reproduced the silent `None` |
| Minimize Reader Load | The hosted design adds layers and a second fold for one question ("what does embargo answer?"); that count, against an attacker ARCH does not have yet, decided the host ruling |

## Citations I checked myself

| Citation | Result |
|---|---|
| `DSH/vendor/cordis/src/reflect.ts:196` waterfall on `internal/get` | holds (read) |
| `DSH/packages/core/session/src/types.ts:432` append accepts other writers | holds (read) |
| `A:250-251` core test; `D:63-64`, `D:99`, `D:102` | hold (read) |
| `M/harness/base.py:48-52` `conversations` and `hooks` | holds, lines 48 and 51 (read) |
| `skills/swarmory/SKILL.md:235-243` names team, brief, mission, not mechanisms | holds (read) |
| `R/dsh-core.md:144` (from J3) | did not hold; corrected to `:71,147` above |
| J1's `flaky` result | reproduced: log `604cf0274b7d`, `blue/t1` `zabrabx` pass, errors only in the probe's list (ran, 13 s) |

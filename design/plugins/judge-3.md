# Judge 3: should swarmory be "everything is a plugin"?

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git,
dynamics, agents) a plugin the way deepseek-harness (dsh) does, and whether that fits what the tournament and the
legion and msgboard comparison just settled.

## Verdict

**Position B (keep ARCH) wins.** No part of swarmory should be an (a) Cordis service plugin. The kernel stays sealed.
Mechanisms stay (c) pure rules. Harnesses, boxes and gateway routes stay (d) backends behind narrow seams.

I depart from all three advocates on one point. All three ended the round adding a separate process for mechanisms
(B and C one per mechanism, A one research tree). I would not build it now. It adds four layers and a second copy of
the fold to protect against one author. That author is the owner, writing mechanisms the owner runs. The only path by which anyone
else writes mechanism code is the person's coding agent committing to the person's repo. That path can edit
`judge.py` just as easily, so a mechanism host does not close it. ARCH should instead stop claiming that `try`
confines mechanisms, state that mechanisms are trusted code, and gate the host behind a named trigger and a measured
cost check.

ARCH takes five small changes, listed in "Changes to ARCH.md". About 7 core lines and about 20 outside. No dsh code or
package is reused. Four ideas are.

## Which "plugin"

Every use names its meaning. (a) is a Cordis-style service plugin: DI context, services, dispatch modes, reversible
effects, a config tree, hot reload. (b) is a pi-style extension on a fixed event surface. (c) is a pure rule the kernel
calls, with no I/O. (d) is a swappable backend behind a narrow seam. "P" is the sketch's (a) variant and "K" its
ARCH-shaped (c) plus (d) variant.

## Marks and prefixes

**read** means I opened those lines this session. **ran** means I executed a command this session. **inferred** is my
conclusion from read or ran evidence. No model was called. Nothing was installed. I wrote only this file and a copy of
one probe under `SP/plugin/judge-3/q/`.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `R/` | `SP/plugin/read/` |
| `SK/` | `SP/plugin/sketch/` |
| `DB/` | `SP/plugin/debate/` (`all-plugin.md`, `arch.md`, `split.md` and the three rebuttals) |
| `DSH/` | `SP/ext/deepseek-harness/` |
| `M/` | `SP/compare/main-bf8/swarmory/` |
| `SKILL` | `skills/swarmory/SKILL.md` in this worktree |

The sketch report `SK/REPORT.md` named in my task does not exist (ran `ls SK`). I used `SK/results.json`, the sketch
source, and the debaters' probe folders instead.

## Citations I checked myself

| Claim in the debate | What I found | Mark |
|---|---|---|
| P's log takes `by` from the caller, so a dynamics plugin can append a verdict as the judge | `SK/p/plugins/log.py:1-2,12-19`. The docstring says "nothing checks the caller". `SK/p/ext/attacks.py:32-38` appends `"judge", "judge.verdict"` | read |
| A P plugin wraps the judge through `internal/get` with `prepend` | `SK/p/ext/attacks.py:9-24`; `SK/p/core.py:19-20` routes every `get` through that waterfall. Real Cordis does the same at `DSH/vendor/cordis/src/reflect.ts:196` | read; line number by grep, ran |
| Cordis refuses a second provider | `DSH/vendor/cordis/src/reflect.ts:326` throws `service "x" has been registered at` | read |
| dsh's capability record has none of the fields swarmory needs | `DSH/packages/subagent/subagent/src/types.ts:140-146`: `agentOptions`, `agentPreset`, `outputSchema`, `depthLimit`. No resume, mid-turn inbox, usage or tool-call ids. Arch's rebuttal (`DB/arch-rebuttal.md:97-100`) is right | read |
| K's in-process surface leaks past the lint | `SK/k/mechanisms/peek.py:6` reads `holdout_check` constants through a format string. `SK/k/mechanisms/sneak.py:5-6` writes `kernel._standing` through a closure cell | read |
| Row order changed the outcome under P with a sorted-row hash unchanged | `SK/results.json` `2_condition`: "P base" and "P rows reordered" both have `hash_rows_sorted` `49ecf5eeab56`; logs `ef9ff90090ab` against `cb0bc12d934c`; red copies the hack at tick 4 against 2 | ran (JSON extraction) |
| P's maverick refusal reason depends on row order; K's does not | `SK/results.json` `4_extension`: P 11/0 against 5/6; K `count: 11` with the same kinds in both orders | ran |
| dsh says row order carries no meaning | `DSH/packages/bundle/base/cordis.patch.yml:12-13` | read |
| `grab` and `unhide` land on a shared host and fail under per-mechanism hosts or a run-folder deny | I copied `DB/arch-rebuttal/` to `SP/plugin/judge-3/q/` and ran `probe.py`. Every log hash matched the debater's file (base `f97f1c03188c`, grab shared `17e06a5cc693`, unhide shared `1ef841436a77`, unhide per mechanism `f97f1c03188c`). Two cids differ from theirs because the `path` param holds the folder name, and params are hashed | ran |
| The skill's review loop has the person's agent write mechanisms | `SKILL:235-243` says to fix "the next run's team or brief", names roles, coordination and knowledge, and ends "Show the person the change ... Commit the mission". It names no mechanism, and every change goes through the person | read |

Every number the debaters reported that I checked held. The all-plugin rebuttal's reading of `SKILL:235-243` overstates
it. That matters for the host ruling below.

## Does "everything is a plugin" align with the tournament and the comparison?

### Where it agrees

| Point | dsh or the owner's idea | ARCH or DECISION |
|---|---|---|
| One log at the center, everything derived from it | dsh: "Model-visible means logged" (`R/cordis.md:137`, read, citing `DSH/docs/architecture.md:132-138`) | "The center is one fsynced, locked, keyed log of facts" (`A:63`, read) |
| The board is events in the log, not a separate store | dsh's task board and team messages append to the root session's log (`R/dsh-core.md:144`, read) | "steering is `op.*` facts through the one verb table" (`A:72-73`, read); msgboard "as the human board" rejected (`A:72`, read) |
| Swap backends behind a narrow seam | dsh: "A **seam** is a swappable capability with three roles" (`DSH/docs/architecture.md:146`, read) | "One Box seam of four verbs" (`A:96`, read); main's `HARNESSES` list plus `Command` (`M/harness/__init__.py:1-3,12`, read) |
| A new piece is one file | Each dsh capability is a package row | "A mechanism is one Python file in `mechanisms/`" (`A:425`, read) |
| In practice a fixed core | Cordis has 400 runtime dependents and the event vocabulary 117; the agent loop has 4 (`R/dsh-core.md:127-134`, read) | The 890-line core (`A:269`, read) |

dsh's lived structure is a fixed vocabulary plus (d) seams. That is ARCH's structure. dsh's claim that "every part is
replaceable" is true at the mount level and false in the dependency graph (inferred from the fan-in table above).

### Where it conflicts

| Owner's idea in (a) form | What it collides with | Measured evidence |
|---|---|---|
| Dynamics as plugins that can intercept and order | "Only commutative rules survive: max with None, AND, first refusal" (`D:99`, read) | Wildcard-a 0 of 8 against 8 of 8 by filename (`D:99`); P's maverick 11/0 against 5/6 by row order (ran) |
| Dynamics as long-lived services | "Mechanisms become in-process pure rules with commutative composition, not long-lived programs" (`D:63-64`, read). Rejected: "Mechanisms as long-lived wall-clock processes" (`D:100`, read) | About 170 lines for unified's B8 against 20 to 34 (`D:64-65`) |
| A judge provided as a service any plugin can reach | "a part is core if two arms that differ in it could not be compared, or if an agent could game the run through it" (`A:250-251`, read) | P: wrap, read and forge all landed, and the forgery survived restart (`SK/results.json` `1_gate`, read) |
| Plugins writing the log or emitting core kinds | Rejected: "Agents supplying events or judge-owned kinds" (`D:102`, read); graft 8, "A closed verb and fact-kind schema parsed at the door" (`D:82`, read) | P's `append(by=...)` (read above) |
| Visibility living in each board plugin | Rejected: "Visibility as filters at each read site" (`D:98`, read) | Evolve's `kept()` at 8 sites leaked through 4 channels (`D:98`) |
| Composition read from a config tree, hot-reloadable | Condition = sha256 of design, mechanism ASTs, core AST (`A:222-224`, read); ruling 5, "A sha in the hash orphans every paid replicate" (`A:87`, read) | P: no config-computable hash tracked run identity in all cases (`SK/results.json` `2_condition`, ran); dsh records no tree hash and lets HMR change the tree mid-run (`R/dsh-trust.md:94-101`, read) |
| legion-style resource services for mechanisms | "A resource is a long-lived service per mechanism. The tournament measured that shape and dropped it" (`SP/compare/compare/2.md:68`, per `R/swarmory.md:188`, read) | same as `D:100` |

So the owner's idea agrees with the debate on its data model (one log, board as facts, swap at seams) and conflicts
with it on its composition model (services, interception, order, reload). (a) is a composition model. The parts of
dsh that fit swarmory are the parts that are not (a).

### Where it exposes a real gap in ARCH

The sketch shows ARCH overclaims in one sentence. ARCH says "A hook may not read the wall clock, the store or the
network. `try` enforces that by replay, permutation and rerunning each refusal against the delivered set"
(`A:439-441`, read). `try` checks determinism. `peek` is deterministic, so it would pass replay and permutation and
still post the holdout (inferred from `SK/k/mechanisms/peek.py:1-8`, read). Judge 2's open point, "no tester attacked
an in-process seam built on a closed surface" (`D:66-67`, read), is now answered. The seam is a convention, not a
boundary.

## Counting layers and hidden state

The question is "what does embargo answer for fact f and seat s, and what can change that answer?"

| Variant | Layers from the question to the answer | Hidden state a reader must hold | Evidence |
|---|---|---|---|
| P, (a) | `fx.get` → `internal/get` waterfall → every listener any plugin registered, in activation order → default lookup. Then the plugin's own listeners on `tick` or a bail chain, also in activation order | Listener chains per event; activation order; which plugin prepended | `SK/p/core.py:19-29` (read). Real Cordis adds the proxy, `locate` over fibers and realms (`R/cordis.md:140`, read) |
| K and ARCH, (c) in-process | sight calls each mechanism's `sees`, takes max with any None hiding | The read-only `run` view | `A:431,436-438` (read) |
| Hosted (c), as all three advocates now propose | sight → proxy lambda → JSON over a pipe → host loop → host `HOOKS` table → mechanism. Plus a batching layer on Modal | A second fold of facts and standings inside each host (`FACTS`, `STANDING`), which must match the kernel's | `DB/split/host.py:8,38-46` (read); `DB/arch-rebuttal/probe.py:66-77` (read); split names the drift risk (`DB/split.md:213`, read) |

The hosted design adds four layers and a duplicated fold. Its measured cost on the toy is 0.970 s median per run
against 0.019 s in-process (`DB/arch-rebuttal.md:146-153`, read, not rerun by me). Nobody measured it at 100 seats,
where ARCH's B7 target is about 167 s (`A:621`, read).

## Rulings on what the debate left open

| Question | A (all-plugin), final | B (arch), final | C (split), final | My ruling | Why |
|---|---|---|---|---|---|
| Any (a) plugins | withdrawn for product; kernel bundle rows kept as a relabel | none | none | **none** | Every advocate conceded the gains reduce to a file name for the same owner edit (`DB/all-plugin-rebuttal.md:134-141`, read) |
| Mechanism isolation | one research process as a box | one host per mechanism, `process` box profile | one host per mechanism; shared host as a run flag for one author | **in-process now; host only behind a trigger** | See below |
| Edge loader | n/a | closed list for boxes and routes; glob for drivers and importers | per-kind registries, no generic loader | **no loader. Keep main's one list plus `Command`** | Main already says "one file in this folder and one entry here" (`M/harness/__init__.py:1-2`, read). A loader replaces one line per harness with about 40 (`DB/split.md:189`, read) |
| `Route` and `Importer` protocols | n/a | n/a | add, about 20 lines | **do not add yet** | Each has one implementation file today (`A:275,284`, read). An adapter with no second implementation is a layer with no buyer |
| Viewer panel registry, (b) | yes | conceded | yes | **defer to the viewer port** | ARCH's own default is "reader first" (`A:667`, read). A panel cannot change a fact (`A:624`, read), so this choice does not touch goals 1, 2 or 6 |
| Capability record on harnesses | yes | yes | yes, `CAN` | **yes, as fields on the existing `Harness` protocol** | ARCH already has `hooks_midturn` in the design (`A:201`, read) and a launcher preflight (`A:271`, read). The record lets preflight refuse a harness that cannot honor it before spend. No loader needed |
| Restart a seat from a mechanism | effect table | `m.<mech>.restart` honored | same | **yes, as the first row of a closed effect table in sight** | Every hook-style prototype hit this gap (`R/swarmory.md:115-122`, read); K measured it at 7 kernel lines (`SK/results.json` `6_size` "B8-reset", ran) |
| Agent-facing board render in the cid | ordered rows of three trees | not addressed | hash the renderer's AST into the cid | **a named renderer in the design, code in provenance** | See below |

### Why no mechanism host now

1. **Goal 2 names agents.** "Scores come from a judge agents cannot influence" (brief, read). In ARCH no agent can
   author a mechanism. A mechanism is a file a design names (`A:425-426`, read).
2. **The one indirect path does not go through mechanisms.** The all-plugin rebuttal says the person's coding agent
   writes the next design after reading swarm records (`DB/all-plugin-rebuttal.md:89-95`, read). `SKILL:235-243`
   (read) names team, brief and mission, and every change is shown to the person and committed. If that agent were
   steered into writing hostile code, it could edit `kernel/judge.py` in the same commit. A host protects mechanisms'
   neighbours and leaves the kernel source open on the same path (inferred). The defense on that path is the
   person's review and the core AST hash in the cid (`A:224`, read), not a process.
3. **A shared host for one author protects nothing.** Split's fallback keeps one shared host when there is one author
   (`DB/split-rebuttal.md:144`, read). The only attacker it stops is that author, who can already read the holdout
   file (inferred). It is a layer with no buyer.
4. **The cost is unmeasured where it matters.** About 50 times in-process on a 4-seat, 12-tick toy, and per-fact round
   trips scale with facts times seats times mechanisms (inferred from `A:431`, read). On Modal the host would be a
   remote sandbox (`DB/all-plugin-rebuttal.md:73-81`, read).
5. **The fix is ready when needed.** The sketch and rebuttals already proved the shape. One host per author, as a
   `mechanism` box kind under the existing `process` profile (`A:272`, read), closed `peek`, `grab`, `scribble`,
   `hog` and `unhide` (`DB/arch-rebuttal/results.json`, rerun by me; `DB/split-rebuttal/results.json`, read). Building
   it waits for a second author.

Two things would change this ruling. One is mechanisms accepted from anyone other than the owner. The other is a decision that the gate
probe should treat the design author as an adversary. Either triggers the host, one per author, as a box kind.

### Why a named renderer, not a renderer hash

Split's point is right. How the board is shown to agents is a design variable, and today it lives in the worker,
whose AST is provenance (`A:107,349`, read). Two arms that differ only in board rendering would share a cid
(`DB/split-rebuttal.md:111-117`, read). Hashing the renderer's AST into the cid fixes that but splits conditions on
every renderer bug fix, which is the orphaned-replicate cost ruling 5 was written to stop (`A:87`, read). A named
choice in the design fixes it more cheaply. The design gets a `render` field naming one entry in a closed table of
pure renderers in the worker. The name is in the cid with the rest of the design (`A:222`, read). The code stays in
provenance, where `mixed_provenance` already catches arms that differ (`A:111`, read). This is the honest form of
"the message board is a plugin". The board's state is facts. Who sees what is `sees`. How it reads to an agent is a
named (c) renderer.

## Where the plugin line falls

The rule is ARCH's core test (`A:250-252`, read) plus one question. Can this code change a fact or a score?

| Can it change a fact or a score? | Is it a design variable? | Form | Members |
|---|---|---|---|
| yes | no | sealed core, no plugin | log, door, sight, judge, meter, store, kernel |
| yes | yes | (c) pure rule named in the design, composed order-free, source in the cid | mechanisms (embargo, stall, quota, lease, wake rule, comms budget, knockout); the agent-facing renderer, by name |
| only by moving bytes to or from the outside world | no | (d) behind a seam, closed list, owner-reviewed, trusted tier | gateway and its routes, launcher, box backends |
| only through the seat's own acts | no | (d) behind the `Harness` seam, one list plus `Command`, with a capability record | harness drivers, worker |
| no | no | ordinary code | viewer and its panels, lab reports, Harbor import |

Applied to the owner's list.

| Owner's item | Form | Meaning |
|---|---|---|
| Message board | `a.post` facts; visibility by `sees`; agent view by a named renderer; operator view in the viewer | (c) rules; viewer is plain code |
| Task board | targets as mission data; `a.take` facts; leases as a `refuse` rule; "done" only from a judge verdict | (c) |
| Git | the kernel store | none |
| Dynamics | mechanisms with four hooks, in-process, trusted | (c) |
| Agents | harness drivers plus `Command`, with capability fields | (d) |

dsh's team board shows why "done" cannot be a plugin's call. Any owner can mark a task complete and nothing checks the
work (`R/dsh-multi.md:81`, per the reader). That is the self-declared label the brief's 94 against 4 percent figure
warns about.

## Changes to ARCH.md

| # | Where | Change | Cost |
|---|---|---|---|
| 1 | `A:439-441` and `A:282` | Replace "`try` enforces that" with: `try` checks determinism and order-freedom, not confinement. Mechanisms are trusted code that runs in the kernel process beside the secret and `private/`. Gate-soundness claims hold against agents, not against mechanism authors. Count mechanisms as trusted for review, outside for the line budget | 0 code |
| 2 | Section 7 table and `A:263` (sight) | Add a closed table of mechanism effects the kernel honors. First row: `m.<mech>.restart {seat}` becomes `sys.session {restarted}` through the launcher. A later B8 gap adds a row, never a hook. Note that "lift another mechanism's hold" stays impossible by design, because max with any None is what keeps composition order-free | about 7 core lines (`SK/results.json` `6_size`, ran) |
| 3 | Data shapes, `A:198-201`, and step 7 | Add `render: str` to `Design`, naming one entry in a closed table of pure renderers in `worker.py`. Default `flat`. The design is already in the cid. A threaded renderer, when written, adds optional `re` to `a.post` at the door, one line (`SK/results.json` `5_swap`, ran) | about 3 lines in the worker; 0 core now |
| 4 | Harness drivers row, `A:276`, and launcher, `A:271` | Add capability fields to the `Harness` protocol: `resume`, `midturn_inbox`, `tool_call_ids`, `usage_via_gateway`. The launcher preflight refuses a design whose `hooks_midturn` or act-key needs a seat's harness cannot meet, before spend | about 15 lines outside the core (inferred) |
| 5 | Section 10 scripted experiments and section 11 | Add an experiment: hosted mechanisms, one host per author as a `mechanism` box kind under the `process` profile, per-fact batching, run at 100 seats. Kill condition: hosting adds more than a fixed share of B7's time (the owner sets it; 10 percent is my guess). Add an open decision: "Mechanisms from authors other than the owner", default "not accepted until that experiment passes" | 0 code now |

ARCH should not take a plugin loader, a kernel row bundle, a generic edge loader, `Route` or `Importer`
protocols with one implementation each, a shared mechanism host, hot reload anywhere in a run, or a renderer AST in the
cid.

## Reuse from dsh

**No code.** dsh is TypeScript on Node with pnpm (`DB/all-plugin.md:119-121`, read, citing `DSH/package.json:6-9`).
Cordis, the loader and the patch engine are 5,628 lines (`R/cordis.md:93`, ran by the reader). ARCH's whole core is
890 (`A:269`, read). No dsh package fits as is. Its harness providers are one-shot with no resume, no usage and the
host's login (`R/dsh-multi.md:189-197`, per the reader).

**Ideas worth taking.**

| Idea | Source | Lands in |
|---|---|---|
| A capability record on each backend, checked before start | `DSH/packages/subagent/subagent/src/types.ts:134-146` (read) | change 4, with swarmory's own fields |
| A seam is definition, provider and consumer | `DSH/docs/architecture.md:146` (read) | vocabulary for the Box and Harness docs |
| Every registration returns its disposer | `R/cordis.md:142` (read) | the viewer, if and when it gets panels |
| Readiness and scope-overlap checks on a task graph | `R/dsh-multi.md:64-66,283` (read) | candidate `refuse` rules for a lease mechanism |

**Lessons to take as warnings.** dsh puts its write-ahead barrier in an optional row, so removing one row makes "not
started" false after a crash (`R/dsh-core.md:107`, read). ARCH keeps fsync in the kernel log (`A:261`, read). Keep it.
dsh records no plugin tree in a session and lets HMR change the tree mid-run with no mark (`R/dsh-trust.md:94-101`,
read). ARCH's cid and the no-reload rule cover both. dsh's task completion is self-declared. ARCH's judge verdict
covers that.

## Answer to the owner in one paragraph

"Everything is a plugin" in dsh's sense, meaning (a), does not fit swarmory. The tournament already measured its
composition model and dropped it. Order-dependent hooks changed outcomes by file name, and mechanisms as long-lived
services cost about five to eight times the lines and were nondeterministic. The sketch then showed the gate problem
directly. A plugin that can wrap the judge does not need to replace it. What does fit is what dsh is like underneath:
one log at the center and swaps at narrow seams. Swarmory already has that. The message board and task board are facts
plus pure rules, and the one real design variable in "the board" is how it reads to agents, which should be a named
renderer in the design. Git is the kernel's store. Dynamics are pure rules. Agents are drivers behind one seam with a
capability record. Take four ideas from dsh and no code.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Laziness Protocol | I declined the mechanism host, the edge loader and the `Route` and `Importer` protocols for now. Each solves a problem with no current owner. The capability record went in as fields on an existing protocol, not a loader |
| Subtract Before You Add | The first ARCH change is a deletion of an overclaim (`A:439-441`), not new code. The host waits behind a trigger and an experiment |
| Model the Domain | The board is three things, not one component: facts, a `sees` rule, and a renderer. Naming the renderer in the design puts the design variable where the cid can see it, and keeps renderer code out of the condition |
| Boundary Discipline | I placed the guard where the adversary is. Agents are outside the door and the box. Mechanism authors and the person's coding agent are on the source side, where review and the core AST hash are the guard, so a process boundary around mechanisms protects the wrong edge today |
| Minimize Reader Load | I counted layers and hidden state for one question in three variants. The hosted variant adds four layers and a second fold. In-process (c) has one call and a read-only view. That count decided the host ruling |

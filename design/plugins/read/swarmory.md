# Reader: what swarmory's own debate said about plugins, extensions, hooks and seams

**Owner's goal.** The owner wants to know whether making every part of swarmory a plugin (board, task board, git,
dynamics, agents), as deepseek-harness does, fits the tournament and the architecture of record, and what to think of
it.

This file answers only the swarmory side: what the 11-prototype tournament, the two redesign syntheses, the three
comparison proposals and ARCH.md already found about extension surfaces. It does not read deepseek-harness.

## Evidence marks and prefixes

**read** means I opened those lines this session. **ran** means I executed a command this session (a JSON extraction
over the `bench.json` files and `grep` over main). **inferred** is my conclusion from read text. No model, key, network
install or deploy was used.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` (architecture of record) |
| `D` | `SP/protos/DECISION.md` (tournament decision) |
| `PR/<name>/` | `SP/protos/<name>/` (each prototype's `PROTO.md`, `TEST.md`, `bench.json`) |
| `CP/` | `SP/compare/proposals/` (`fresh.md`, `reuse.md`, `tournament.md`) |
| `CC/` | `SP/compare/compare/` (comparator files) |
| `RD/` | `SP/redesign/` (`synthesis-opus.md`, `synthesis-fable.md`) |
| `LW` | `SP/compare/read/legion-worker.md` |
| `M/` | `SP/compare/main-bf8/swarmory/` (main at `bf8cbbe`) |

"Plugin" has four meanings in this file, as the brief defines them.

| Mark | Meaning |
|---|---|
| (a) | Cordis-style service plugin: DI context, services, events with dispatch modes, reversible effects, config-composed tree, hot reload |
| (b) | pi-style extension: code that registers handlers on a fixed event surface, usually holding a mutable `run` object |
| (c) | Pure rule: a function the kernel calls, no I/O, composed by a fixed rule |
| (d) | Swappable backend behind a narrow seam (legion `Resource`, ARCH's `Box`, main's harness registry) |

None of the eleven prototypes built meaning (a). The nearest were two prototypes whose mechanisms were long-lived
processes holding capability tokens (unified, kernel). They share (a)'s idea of a mechanism as a service with its own
lifecycle and state, but have no DI context, no effect tracking and no hot reload (inferred from `PR/kernel/PROTO.md:5-8`
and `PR/unified/PROTO.md:5-7`, read).

## 1. Which prototypes used which extension style, and how they scored

Scores and attack results are the tournament's (`D:28-40`, read). B3 lines come from each `bench.json` (ran an
extraction; the values are as the files hold them). B8 is the tester's surprise mechanism, from each `TEST.md` (read).

| Prototype | Extension style | Meaning | Score | B3 lines: embargo, stall, dispute, quota, forecast | B3 core changed | B8 mechanism, lines, core changed |
|---|---|---|---|---|---|---|
| instrument | `Mech` facade: `on`, `admit`, `address`, `lines`, `verb`, `brief` (`PR/instrument/PROTO.md:193-197`) | (b) | 6.67 | 38, 16, 24, 15, 17 | no | pairs, 49, no (`PR/instrument/TEST.md:149-170`) |
| unified | A mechanism is a program holding its own token (`PR/unified/PROTO.md:87`) | process program | 6.25 | 48, 19, 53, 2, 11 | no | maverick, about 170 (79 program, 23 toml, 66 driver), no (`PR/unified/TEST.md:105-107,133`) |
| wildcard-b | Sight rules `rule(fact, seat, run) -> step or None` by max, plus a gate, a verb, a program seat (`PR/wildcard-b/PROTO.md:33,59`) | mostly (c) | 6.08 | 6, 13, 17, 9, 11 | dispute yes | maverick, 20, no (`PR/wildcard-b/TEST.md:106-110`) |
| discovery | One pure `policy(s, rng, **opts) -> [start, stop, send]` (`PR/discovery/PROTO.md:22`) | (c) | 6.00 | 19, 13, 28, 8, 10 | no, but dispute, quota, forecast were core from the start | pairs, 29, no as a relay; a real shared channel needs a core change (`PR/discovery/TEST.md:18,128-140`) |
| claims | Up to four functions over the read-only fold: `on_attempt`, `on_verdict`, `tick`, `visible`, plus `metric` (`PR/claims/PROTO.md:91-100`) | (c) | 6.00 | 35, 15, core, 16, 14 (`PR/claims/PROTO.md:303`) | dispute in core | maverick, 34, no (`PR/claims/TEST.md:106`) |
| institution | `extend(run, opts)` with `run.on`, rule lists, eight verbs (`PR/institution/PROTO.md:176-179`) | (b) | 6.00 | 34, 15, 15, 12, 14 | no | reset, 10, no to count it; 12 core lines to enforce it (`PR/institution/TEST.md:140,161-166`) |
| experience | Hooks `fold`, `tick`, `call`, `deliver`, `refs`, `line`, `prompt` plus `run.verb` (`PR/experience/PROTO.md:165-167`) | (b) | 5.92 | 55, 22, 44, 15, 16 | no | maverick, 31 plus 18 policy, no (`PR/experience/TEST.md:94-97`) |
| harness | Hook table `fold`, `tick`, `deliver`, `view`, `admit`, `refs`, `observe`, `check`, `VERBS` (`PR/harness/PROTO.md:107-117`) | (b) | 5.25 | 35, 14, 52, 13, 16 | no (literal in the bench, see 2.3) | pairs, 34, no (`PR/harness/TEST.md:106-109`) |
| wildcard-a | Laws with `fold`, `admit`, `on`, `mark` (`PR/wildcard-a/PROTO.md:131-138`) | (b)/(c) | 5.08 | 10, 12, 27, 9, 12 | no | pairs, 29, no (`PR/wildcard-a/TEST.md:96-97`) |
| kernel | Every mechanism, the gate and the agent loop are processes with capability lists (`PR/kernel/PROTO.md:5-8,105`) | process program | 4.92 | 66, 28, 60, 5, 12 | no | no tester |
| evolve | `extend(run)`, five hooks `event`, `tick`, `call`, `deliver`, `prompt`, a mutable `run` API (`PR/evolve/PROTO.md:7-9,42-55`) | (b) | 3.75 | 60, 39, 73, 33, 38 | embargo and dispute yes | reset, 38, no (`PR/evolve/TEST.md:79`) |

All marks in the table are read, except the B3 numbers, which are ran.

Two prototypes are the closest analogues of "everything is a plugin". Kernel put the gate, agent loop, chat, triggers,
embargo, disputes, claims and init outside the kernel as programs: "The gate, the agent loop, chat, triggers, embargo,
disputes, claims and init are ordinary programs in the run's boot tree" (`PR/kernel/PROTO.md:6-7`, read). Unified did
the same for everything but the judge and meter: "Chat, DMs, groups, leases, embargo, triggers and disputes are
userspace" (`PR/unified/PROTO.md:207`, read). Evolve is the closest analogue of a meaning (b) extension layer bolted
onto today's server, and it scored last (`D:40`, read).

## 2. What the tournament learned about extension surfaces

### 2.1 Pure rules beat long-lived programs, on size and on determinism

The deciding lines change unified's own design.

> "Mechanisms become in-process pure rules with commutative composition, not long-lived programs. Unified's B8 cost
> about 170 lines and its embargo program polled `time.time()`. Pure rules cost 20 (wildcard-b), 29 (discovery,
> wildcard-a) and 34 (harness, claims) lines and replayed deterministically." (`D:63-65`, read)

The rejection list states the same rule: "Mechanisms as long-lived wall-clock processes (kernel `std/`, unified
embargo)" are rejected as "Nondeterministic. About 170 lines for unified's B8 against 20 to 34 in-process. Kernel's
serial gate gave a 109 s median wait (builder number)" (`D:100`, read). Unified's B5 sign flip, the reason for graft 3,
came from its embargo program scheduling on `time.time()` (`D:56`, read).

The ruling was not unanimous. "Judges 1 and 3 made this change. Judge 2 left it open, noting that no tester attacked an
in-process seam built on a closed surface" (`D:66-67`, read).

### 2.2 Composition order was the failure that mattered, not line count

Every in-process style, (b) or (c), wrote B8 in 10 to 49 lines. Line count does not separate (b) from (c) (inferred from
the table in section 1). What separated them was whether composition depended on load order.

| Prototype | Order finding | Evidence |
|---|---|---|
| wildcard-a | The same law gave the partner 0 of 8 or 8 of 8 in-window attempts depending on whether its file was named `aa_naive` or `zz_naive` | `PR/wildcard-a/TEST.md:107-114` (read) |
| instrument | "Address answers are chained in alphabetical load order ... A mechanism named `alpha` would silently lose" | `PR/instrument/TEST.md:178-179` (read) |
| experience | "Hook order decides silently ... `line` takes the first answer" | `PR/experience/TEST.md:108-109` (read) |
| institution | "Extension handlers run after the core's. ... An extension cannot see an input before the core acts on it" | `PR/institution/PROTO.md:427-428` (read) |

The decision turned this into a rule: "Only commutative rules survive: max with None, AND, first refusal" (`D:99`,
read). Graft 4 took wildcard-b's `deliver_at` "composed by max with any None winning" because "Order-dependent rivals
measured 0 of 8 against 8 of 8 by filename" (`D:78`, read).

### 2.3 B3 "core_changed: false" is weak evidence; B8 is the real test

Builders wrote their hooks knowing the five B3 mechanisms. Several said so. Harness: "'Core changed: no' is weaker than
it reads. I designed the hooks with these five in mind" (`PR/harness/PROTO.md:263-264`, read). Instrument's bench note:
"The kernel was written with these five in view, so core_changed false means only that each is one file under
mechanisms/" (`PR/instrument/bench.json`, ran). Harness's bench wrote `core_changed=False` as a literal
(`PR/harness/TEST.md:165`, read), and the decision lists that as "Evidence that was not measured" (`D:106`, read).

B8 (a mechanism the builder never saw) needed no core change in every tested prototype. Where it fell short, the gap was
a missing verb on the surface, not a missing hook.

| Prototype | What B8 could not do without the core |
|---|---|
| institution | "'Restart fresh' cannot be written as an extension. The surface is the log; it has no verb that acts on an agent's session or clone" (`PR/institution/TEST.md:174-176`, read) |
| discovery | "A real shared room for two islands needs a core change to `say` and `me`" (`PR/discovery/TEST.md:139-140`, read) |
| experience | "Scoring it against the team line needs a core change or a verb that copies the gate" (`PR/experience/TEST.md:107`, read) |
| instrument | "No way to lift another mechanism's hold" (`PR/instrument/TEST.md:172`, read). The tester concluded the surface "handles additive effects well and subtractive ones (undo a hold, change a line) not at all" (`PR/instrument/TEST.md:208-209`, read) |
| wildcard-b | "Descent is self-declared ... A fix needs the kernel to own lineage" (`PR/wildcard-b/TEST.md:115-118`, read) |
| claims | "Hooks get the fold only. They cannot read git ancestry or blobs" (`PR/claims/TEST.md:120`, read) |

### 2.4 A wide extension surface leaked; a narrow one did not get tested

The prototypes whose mechanisms got the whole `run` object or the whole state dict leaked through it.

| Prototype | Finding | Evidence |
|---|---|---|
| evolve, meaning (b) | "The seam is a good shape for the mechanisms that only read the log and post. It is not a safe shape for isolation. Each new extension or verb can open a leak that no single file shows." 8 of 9 new attacks landed, 4 of them embargo leaks | `PR/evolve/TEST.md:20-22` (read) |
| evolve | An extension's `at=` or `seq=` overwrote the log envelope. "The envelope is not protected. This is a real bug" | `PR/evolve/TEST.md:92-95` (read) |
| wildcard-b | "The extension surface is the whole `Run` object. B8 took 20 lines and no core change, but only because a gate may read anything in the kernel." Dispute "works by reaching into the kernel, not through a surface" | `PR/wildcard-b/TEST.md:28-29,54` (read) |
| harness | "Mechanisms may emit core events ... The extension surface is the whole event vocabulary"; "The state dict is the API" | `PR/harness/TEST.md:133-135,163` (read) |
| experience | Visibility bypassed `visible()` through `status` and nonces | `D:98` (read) |

The decision rejected "Visibility as filters at each read site" (`D:98`, read) and "Agents supplying events or
judge-owned kinds" (`D:102`, read), and added graft 8, a closed verb and fact-kind schema at the door (`D:82`, read).

### 2.5 The gate cannot be a plugin

This is the result the tournament ranked above all others. Unified won because "it is the only tested prototype where
no gate attack landed (0 of 12), because its judge measures size before candidate code runs and compares answers in its
own process" (`D:12-13`, read). "Every other tested prototype had a forged record land, and in every case the forgery
came through a verdict the candidate could influence" (`D:14-15`, read). Kernel, the prototype that made the gate a
userspace program, had a 57 B `__ne__` forgery land (`D:39`, read).

Both syntheses had already made the same correction to kernel's design before the tournament.

> "Correction 1: the judge and the meter are not userspace. KER's own top risk is that a bad `gate.py` yields a bad run
> the kernel accepts" (`RD/synthesis-opus.md:73-74`, read)

> "What I do not take from `kernel`: the gate as a userspace program." (`RD/synthesis-fable.md:137`, read)

### 2.6 The debate reversed itself once, on in-process versus process

Before the tournament, both syntheses chose processes with capabilities over in-process hooks.

| Source | Position | Reason given |
|---|---|---|
| `RD/synthesis-opus.md:65` (read) | "processes with capabilities (KER), with two corrections" | "Every design that keeps in-process hooks lists 'third-party code runs next to the provider keys' as an open risk" (`:67-68`) |
| `RD/synthesis-opus.md:85-86` (read) | pi comparison | "pi's extensions are in-process because pi has one trusted user. A swarm run has adversaries inside it (agents, checked code), so a mechanism gets listed rights instead of all of them" |
| `RD/synthesis-fable.md:19-20,127` (read) | "There are no in-process hooks. The Nov 25 five-hook design is not built" | "In-process code runs beside the provider keys" (`:133`); "The pi shape survives. One file, handed one object, appends to one log" (`:135`) |

Both named a spike that could reverse it: write the mechanisms both ways and compare lines (`RD/synthesis-opus.md:81-83`,
`RD/synthesis-fable.md:145-147`, read). The tournament was that spike. Unified built the process form, and the measured
cost (about 170 lines for B8, nondeterminism from wall-clock polling) reversed the choice (`D:63-65,100`, read). The
key-custody worry was answered a different way in ARCH: the gateway is a separate process that holds every key, and
"The kernel holds no provider key" (`A:295`, read).

## 3. What was explicitly rejected, and why

### 3.1 In the tournament (`D:91-108`, read)

| Rejected | Reason, quoted or summarised |
|---|---|
| Mechanisms as long-lived wall-clock processes | "Nondeterministic. About 170 lines for unified's B8 against 20 to 34 in-process" (`D:100`) |
| Order-dependent composition | "Only commutative rules survive" (`D:99`) |
| Visibility as filters at each read site | Evolve's `kept()` at 8 sites leaked through 4 channels (`D:98`) |
| Agents supplying events or judge-owned kinds | Harness's one JSON body and wildcard-b's `desk.note` forged the record (`D:102`) |
| Dispute in the core | "Griefed in every prototype probed" (`D:101`) |
| Speculative surface | Unified `spawn`/`within`, harness's never-run driver, instrument `touch`, discovery `Recipe.sees` (`D:104`) |
| Keeping today's 9k-line control plane beside a new core | "Against no backwards compatibility" (`D:105`) |

### 3.2 In the comparison with legion and msgboard

| Rejected | Meaning | Reason | Evidence |
|---|---|---|---|
| legion's `Resource` contract (`start`, `bind`, `wait`, `export`, `stop`, optional `add`, `remove`, `watch`) as the mechanism seam | (a)/(d) hybrid: a managed service per mechanism | "A resource is a long-lived service per mechanism. The tournament measured that shape and dropped it. Keep only the launch-time `REQUIRES` check" | `CC/2.md:68` (read) |
| legion's world service as the home of a mechanism | (a)-like service | "A world holds task state in its own store on its own clock. The tournament measured long-lived mechanism processes as nondeterministic and 5 to 8 times larger than pure rules"; "It moves the research variable into a second store that cannot be replayed with the run" | `CC/4.md:76,88-89` (read) |
| legion's tool tar bundle and `legion-tool` | code shipped into the box | "Swarmory's mechanisms are in-process rules ... so no code ships into the box" | `CC/2.md:67` (read) |
| legion's controller, worker, runtime, world service | whole runtime | "Mutable rows and a 60 s loss window break goal 6; pi only and keys in containers break goals 2 and 4" | `A:572` (read) |
| Board and world as separate services | (a)-like services | "Three stores mean no single replay, and the research variable would live outside the instrument" | `CP/tournament.md:390` (read) |
| msgboard as the human board | a second store | "A second store and UI ... Editable posts can disagree with the log" | `A:570` (read) |
| Harbor environments as the box layer | (d) | "No list or adopt, so restart bypasses it" | `A:569` (read) |
| msgboard's SQLite, per-channel sequences, membership tables | (d) | "One global order and one pure visibility function are what replay and research need" | `A:575` (read) |

The legion reader had praised the `Resource` contract: "a cleaner extension seam than a hook list. A mechanism is a
service plus what each agent is bound to" (`LW:200-201`, read), and called it "the pi-extension-like seam goal 5 asks
for" (`LW:92`, read). The comparator overruled that on the tournament's measured evidence (`CC/2.md:68`, read). The
legion reader also recorded that resource and tool modules are "trusted code, loaded with `exec_module` in the worker
process" (`LW:107`, read).

### 3.3 Program form of a design: kept open in the decision, absent from ARCH

The decision's first new avenue was "A design is a program, not a set of hooks": a script calling durable primitives
(`act`, `check`, `sleep`, `gather`), each memoized in the log by key (`D:118`, read). It was listed as a scripted
experiment, "Lines per mechanism against 20 and 170" (`D:162`, read). The fresh proposal kept it as a non-core step-9
test (`CP/fresh.md:286-288`, read). ARCH's scripted experiments (`A:630-643`, read) do not list it, and step 1 deletes
"program boxes, the embargo program" (`A:603-604`, read). So the program form was neither built nor tested to its kill
condition (inferred).

## 4. What ARCH says the core, the trusted tier and the researcher surface are

### 4.1 The line

> "The core line is the decision's (`D:53`, read): a part is core if two arms that differ in it could not be compared,
> or if an agent could game the run through it. The trusted tier passes the second test and fails the first, so it is
> counted and attacked like the core but budgeted apart." (`A:250-252`, read)

### 4.2 The tiers

| Tier | Components and budgeted lines | Evidence |
|---|---|---|
| Core, 890 | log 95, door 100, sight 90, judge 190, box seam 45, meter 50, store 130, kernel 190 | `A:261-269` (read) |
| Trusted, 650 (about 850 after step 9) | gateway 250, launcher 60, local backends 150, Modal backend 190; later gateway routes about 200 | `A:270-275`, `A:117` (read) |
| Outside | harness drivers 840, worker 250, guide 60, lab 300, try 90, CLI 150, mechanisms 120, viewer about 1,500, Harbor import 120, bench and attacks 750 | `A:276-285` (read) |

Grafting stops if the core passes about 900 lines after step 4 or step 7 (`A:627-628`, read).

### 4.3 The researcher surface

> "A mechanism is one Python file in `mechanisms/` whose factory returns any subset of four pure hooks, plus
> `separates: True` when it hides one group's facts from another. A design names it. The kernel composes hooks by rules
> that do not depend on order" (`A:425-427`, read)

| Hook | Composition | Evidence |
|---|---|---|
| `sees(fact, seat, run) -> int or None` | max of ticks; any `None` hides | `A:431` (read) |
| `wakes(seat, pending, run) -> int or None` | max of ticks; any `None` holds | `A:432` (read) |
| `refuse(act, run) -> Refusal or None` | refused if any refuses; every kind logged, sorted | `A:433` (read) |
| `emit(fact, run) -> list[dict]` | union sorted by (mechanism, key); each derived fact keyed | `A:434` (read) |

The purity rule is enforced by behaviour, not by a sandbox: "A hook may not read the wall clock, the store or the
network. `try` enforces that by replay, permutation and rerunning each refusal against the delivered set" (`A:439-441`,
read). Mechanisms are "kernel (loaded at boot)" for their owner process but "outside" for their tier (`A:282`, read).
So a mechanism is researcher code that runs inside the kernel process, which holds the secret (`A:295`, read), with no
process boundary (inferred). That is the same trust model as a pi extension or a Cordis plugin: trusted, in-process code.

The `emit` hook exists because fresh's three-point surface (`sees`, `wakes`, `admits`) could not express stall as a
pure rule (`A:494-495`, read; `CP/fresh.md:212-216`, read).

Other seams in ARCH are meaning (d), not researcher plugins.

| Seam | Shape | Evidence |
|---|---|---|
| Box | "One Box seam of four verbs with `Net = none \| allow-list`, fail closed, ported from main" | `A:96`, `A:215`, `A:265` (read) |
| Harness drivers | Five drivers plus `Command`, ported as is | `A:276`, `A:594` (read) |
| Gateway | One trusted process, Anthropic route first; other routes at step 9 | `A:270`, `A:275` (read) |

### 4.4 Where the owner's list lands in ARCH

| Owner's item | Where it lives in ARCH | Plugin meaning, if any | Evidence |
|---|---|---|---|
| Message board | Not a component. Messages are `a.post` facts in the one log; who sees them is `sees` | none for the board; (c) for visibility | `A:165`, `A:431` (read) |
| Task board | Targets are mission data; leases are a `refuse` rule keyed by (line, target) | (c) | `A:125`, `A:189-191`, `A:525` (read) |
| Git | Store, core, 130 lines; view repos filled on delivery | none | `A:267` (read) |
| Dynamics (embargo, stall, wake, quota, comms budget, knockout) | Mechanisms, four pure hooks | (c) | `A:282`, `A:525-527` (read) |
| Agents | Harness drivers and worker, outside the core; boxes behind the Box seam | (d) | `A:276-277`, `A:265` (read) |
| Judge, meter, log, door | Core. Not replaceable per run | none | `A:261-266` (read) |

ARCH keeps a design-as-data stance on the board and tasks: "steering is `op.*` facts through the one verb table"
(`A:72-73`, read).

## 5. Swarmory main today (`bf8cbbe`)

| Seam | Meaning | Evidence |
|---|---|---|
| Harness registry: `HARNESSES = [ClaudeCode(), Codex(), Antigravity(), DeepAgents(), Pi()]`; any other agent joins as a `Command` | (d) | `M/harness/__init__.py:1-3,12,24-30` (read) |
| `Harness` protocol: `env`, `prepare`, `inbox`, `command`, `signin`, `parse` | (d) | `M/harness/base.py:36-73` (read) |
| `Backend` protocol: `start`, `live`, `stop`, `check` | (d) | `M/backends/base.py:26-39` (read) |
| One permission table: "Nothing else decides a permission" | none | `M/control_plane/policy.py:9-11,16-30` (read) |
| The pi harness writes a pi extension (`pi.on("tool_result", ...)`) into pi's own runtime to deliver messages mid-turn | (b), inside pi, not inside swarmory | `M/harness/pi.py:14-22,59-64` (read) |
| No mechanism seam | none | `A:129` (read, per C4); `grep -rni 'extension\|plugin\|entry_points\|importlib'` over `M/` matches only `pi.py` and `litellm.txt` (ran) |

## 6. Principles applied

| Principle | Choice it changed in this reading |
|---|---|
| Explain the Number | I did not take B3's `core_changed: false` at face value. Builders designed hooks for those five (section 2.3), so B8 is the only independent test. I also noted that the "170 against 20 to 34" contrast compares process programs against in-process hooks of mixed purity, since harness and wildcard-a are (b)-style hook lists, not strict pure rules |
| Attack the Premise | The shared premise "a mechanism is a long-lived service with its own state and clock" failed in unified, kernel, and legion's world and `Resource`. The tournament tested that premise directly and dropped it. Any "everything is a plugin" proposal of meaning (a) re-adopts that premise and must answer the same evidence |
| Boundary Discipline | The judge stays at the trust boundary; every prototype that let candidate output reach a verdict had a forgery land. Graft 8 parses at the door. A plugin layer that lets mechanisms emit core kinds re-opens what graft 8 closed |
| Model the Domain | ARCH models the board, tasks and dynamics as fact kinds and data plus four typed hooks, not as services. That is why most of the owner's list has no component of its own in ARCH |

## 7. Open points this reading leaves for the plugin question

| Point | Evidence |
|---|---|
| No tester attacked an in-process hook surface built on a closed schema. Judge 2 left that open | `D:66-67` (read) |
| The program form of a design was never built to its kill condition and is absent from ARCH's experiments | `D:118,162`, `A:630-643` (read) |
| Subtractive effects (lift a hold, restart a session, own lineage) were the B8 gaps in every hook style. ARCH adds `sys.session` and the launcher, but no hook can restart a seat | section 2.3; `A:161`, `A:271`, `A:429-434` (read); "no hook can restart a seat" is inferred |
| One visibility structure or two (capability table plus `deliver_at`) was listed as an owner decision | `D:180` (read) |

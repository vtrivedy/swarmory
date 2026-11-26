# Position A: everything is a Cordis-style service plugin

**Owner's goal.** The owner wants to know whether swarmory should be built the way deepseek-harness (dsh) is, with the
message board, task board, git, dynamics and agents all plugins, and whether that fits the architecture the tournament
and ARCH.md just settled.

I argue for position A as strongly as the evidence allows. I also say where it fails. Unless a sentence says otherwise,
"plugin" means **(a)**, a Cordis-style service plugin: a function `(ctx, config)` that provides and consumes named
services, registers listeners and effects that return disposers, and is mounted as a row of a config tree. Where a
part plays a narrower role inside that shell, I name it: **(b)** a pi-style extension on a fixed event surface,
**(c)** a pure rule, **(d)** a swappable backend behind a narrow seam.

## Prefixes and marks

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `R/` | `SP/plugin/read/` (reader notes: `cordis.md`, `dsh-core.md`, `dsh-multi.md`, `dsh-trust.md`, `swarmory.md`) |
| `K/` | `SP/plugin/sketch/` (the P and K sketch, its `probes.py` and `results.json`) |
| `DSH` | `SP/ext/deepseek-harness` |

**read** means I opened the lines this session. **ran** means a command I or the sketch ran produced the number; the
sketch numbers come from `K/results.json`, which I opened. **inferred** is my reasoning. I spent no model calls,
installed nothing, and wrote only this file.

## Thesis

Swarmory should be one plugin loader with every part, the kernel's parts included, mounted as plugin rows. The gate
and the comparable condition are then kept by splitting the rows into three trees in two trust zones, not by keeping
a closed kernel. The research tree runs in its own process. Its only event modes are commutative reducers, and its
rows and sources are hashed.

In short: A is right for the product edge and for how the kernel grows. It is only safe for the instrument once it
gives up most of what makes Cordis Cordis. The sketch shows that the plain form fails the gate.

## 1. The design I am defending ("A-split")

Plain A, with one shared context, is what the sketch built as variant P. It lost three of four gate attacks
(`K/results.json`, `1_gate`: wrap, read and forge landed; ran). I do not defend that form. I defend the version that
keeps the plugin model and moves the guards to the two boundaries that actually hold.

| Tree | Process | Who writes rows | Dispatch modes allowed | What it holds |
|---|---|---|---|---|
| Kernel tree | kernel process | swarmory itself, from a frozen base bundle. A design cannot patch a kernel row id | all five, exclusive provision for every service | log, door, sight, judge, meter, store, launcher, box backends, verb and kind registry |
| Research tree | its own process, one per run | the design | three commutative reducers only: `sees` (max of ticks, any None hides), `refuse` (collect every kind, sorted), `emit` (union sorted by mechanism and key, kinds forced into `m.<row id>.*`) | mechanisms. One service only: a read-only `run` view sent across the pipe |
| Product tree | operator machine and seat boxes | the operator's profile | all five | viewer panes, board views, steer, notifications, mission sources, lab reports, harness drivers registered on a `harness` broker, box backends registered on a `box` broker |

Three rules hold the split together (all inferred as design, each tied to a sketch result).

1. **No shared `ctx` across a trust zone.** The research tree never holds a reference to the kernel's context. It
   gets facts and the `run` view over a pipe and returns reducer results. This is the fix the Cordis paper itself
   gives for untrusted code: a process or VM boundary (`R/cordis.md:84`, read). It also closes the read that beat
   K's lint (`K/k/mechanisms/peek.py:6`, read; `K/results.json` "K format-string read, lint on": landed; ran) and the
   closure walk (`K/k/mechanisms/sneak.py:5-6`, read).
2. **The log names the caller, not the argument.** The kernel's log service hands each fiber its own appender, bound
   to that fiber's row id as an effect with a disposer. There is no `by` parameter. P's forge worked only because
   `append` took `by` from the caller (`K/p/plugins/log.py:12`, read; `K/p/ext/attacks.py:36`, read).
3. **Restore is a loader phase, written once.** After load, the loader folds the log through every plugin's fold, then
   emits `restored`, then re-derives keyed `emit` facts and the turn snapshot. P spread this over four plugins and
   made each new plugin repeat it (`K/p/plugins/log.py:21-31`, `K/p/ext/reset.py:16-19`, `K/p/plugins/agents.py:18`,
   read). K wrote it once in the kernel (`K/k/kernel.py:63-64`, `:80-95`, read). A-split puts it in the loader, which
   is the kernel's place in this design.

## 2. Component table

| Component | What it is under A-split | Meaning | Tree | Evidence for the shape |
|---|---|---|---|---|
| Log | A kernel plugin providing `log`. Keyed append-if-absent, fsync before notify, `flock`, torn-tail truncate. Per-fiber appenders. Other plugins add fact kinds by registering a schema with the door's registry | (a) shell; (d) storage inside it | kernel | dsh's log is a service with a 5-method persistence seam (`R/dsh-core.md:143`, read). ARCH's log duties (`A:261`, read) |
| Message board | Not a store. `a.post` facts, plus a product plugin that renders a view of the delivered facts. A threaded board is a new view row | (a) view; visibility is (c) | product (view), research (`sees`) | P swapped flat to threaded with one 29-line file and one row (`K/p/ext/board_threaded.py:1-29`, read). K needed a kernel schema line, or all 48 posts were refused (sketch summary, 5a; ran) |
| Task board | `a.take` facts plus a `refuse` rule for leases. The view is a product plugin | (c) rule; (a) view | research, product | P's lease veto through `bail` made the refusal reason depend on row order: 11/0 against 5/6 (`K/results.json` `4_extension`, ran). Under the `refuse` reducer both orders give the same kinds, as K did (same file, "K maverick": `maverick+not_held` in both orders; ran) |
| Git store | A kernel plugin providing `store`: bare repo, smart HTTP with token, pre-receive check, view repos filled on delivery | (a) shell; (d) transport | kernel | `A:267` (read) |
| Judge | A kernel plugin providing `judge`. Exclusive provision. Holdout lives only in this tree's process | (a) | kernel | A second provider was refused (`K/p/core.py:14-15`, read; `K/results.json` "P replace judge": refused; ran) |
| Dynamics / mechanisms | Research rows. A factory `(ctx, params)` registers on `sees`, `wakes`, `refuse`, `emit` reducers. Same four hooks as ARCH section 7, delivered through a loader | (a) form, (c) semantics | research | `A:425-441` (read). The reducers are ARCH's composition rules (`A:433`, read) |
| Agents / harness drivers | One product plugin per harness, each registering a (d) provider with a capability record on a `harness` broker | (a) shell, (d) provider | product, in the seat box | dsh's Claude Code plugin does exactly this: `ctx.subagents.registerProvider(new ClaudeCodeProvider(...))` (`DSH/packages/subagent/subagent-claude-code/src/index.ts:141-145`, read). Capability record shape (`DSH/packages/subagent/subagent/src/types.ts:140-146`, read) |
| Boxes | Backends (`process`, `docker`, Modal) registered on a `box` broker in the kernel tree. Fail closed | (d) behind (a) | kernel | `A:265`, `:272` (read). dsh's broker pattern for side-by-side backends (`R/cordis.md:125`, read) |
| Gateway | Its own process, as in ARCH. Its routes (Anthropic first, then OpenAI-compatible) are rows of its own small tree | (a) shell, (d) routes | gateway | `A:270` (read) |
| Viewer | Product tree. Panes are plugins on the `GET /log` tail. Hot reload allowed here and only here | (a) | product | `A:283` (read). HMR has no buyer inside a run (`R/cordis.md:145`, read), but the viewer is not inside a run |
| Lab | Product-side CLI plugins: `calibrate`, `ask`, `versus`, report formats. It reads the condition hash the loader computes | (a) | product | `A:279` (read) |
| Missions | Data, not plugins. Mission sources (folder, Harbor import) are product plugins that produce a mission folder | data; (a) importer | product | `A:284` (read) |

## 3. How each goal fares

| Goal | Plain A (sketch P) | A-split | Evidence |
|---|---|---|---|
| 1. Research instrument | Fails. Row order changed the outcome without changing a sorted-row hash. Three trees produced one log under different hashes | Holds if the condition hash covers ordered rows plus sources of all three trees, and the research tree allows only order-free reducers. That hash over-splits identical runs into several conditions. It never merged two different runs in the sketch | `K/results.json` lines 261-294 (ran): config prepend and code prepend give the same log `cb0bc12d934c` under different ordered-source hashes. The runtime chain hash alone missed the `every: 3` patch (`d683c52a5c8e` for both base and patch; ran). K kept hash and run identity equal in all 8 cases (ran) |
| 2. Sound gate | Fails. Wrap, read and forge all landed. The forged verdict survived a restart | Holds as well as K, and better on reads, because the research tree has a process boundary that K does not. The kernel tree is frozen and its services are exclusive | `K/results.json` `1_gate` (ran). K's lint was passed by a format string (`K/k/mechanisms/peek.py:6`, read). Cordis's own claim: no sandbox without a process boundary (`R/cordis.md:84,133`, read) |
| 3. Product | Strong. Board swap in one file. Profiles compose a local run, a Modal run, and a research run from the same rows | Same | `K/p/ext/board_threaded.py` (read). dsh ships 101-row base bundles and profile patch layers (`R/cordis.md:58`, read) |
| 4. Any harness | Strong on structure. A new harness is one plugin and one row, with a capability record the launcher checks before spend | Same | dsh's provider seam (`DSH/.../subagent-claude-code/src/index.ts:141-145`, read). Main today lists harnesses in one Python list (`R/swarmory.md:278`, read) |
| 5. Small editable core | Mixed. New capability lands as a row, never a kernel edit. But the framework is wider and mechanisms in P were order-dependent | Better than K on "without touching the core": reset is a kernel-tree plugin that honors `m.*.restart` facts, and a threaded board's schema is registered by its plugin. K needed 7 kernel lines for reset and 1 for the board | Sketch summary 4a, 5a (ran). Subtractive B8s failed in every hook prototype for lack of a verb (`R/swarmory.md:115-122`, read) |
| 6. Restart and replay | Holds after fixes, but the fixes repeat per plugin | Holds, with restore written once in the loader. No HMR in the kernel or research tree during a run | Kill test: P 239/239 and K 231/231 byte-equal after the same fixes (sketch summary 3b; ran). dsh's lesson: putting the write-ahead rule in an optional row silently breaks crash truth (`R/dsh-core.md:107,157`, read) |

### What A-split buys that ARCH does not have today

- **The kernel grows by adding rows, not editing files.** ARCH's door has "closed verbs and kinds" (`A:262`, read).
  Every new act or fact a mechanism needs (restart, lift a hold, own lineage, a shared room) is then a kernel edit.
  The tournament's B8 gaps were all of that kind (`R/swarmory.md:115-122`, read). In A-split a trusted plugin adds the
  verb and its schema, and the kernel bundle's hash changes, so the condition records it (inferred).
- **One composition model from kernel to viewer.** ARCH has four mechanisms of extension today: the hook table for
  mechanisms, the Box protocol, the harness registry, and the gateway routes (`A:265`, `:270`, `:276`, `:425`, read).
  A-split has one loader and one row format for all of them (inferred).
- **Capability records for harnesses.** dsh's provider declares what it supports, and the manager rejects a request
  it cannot honor before starting (`DSH/packages/subagent/subagent/src/types.ts:136-146`, read). Swarmory's version
  would declare resume, mid-turn inbox, usage reporting and tool-call ids, so a design that needs mid-turn delivery
  refuses a harness that cannot do it before any spend (inferred).

### Reuse of dsh packages

I would reuse ideas and wire code, not packages.

| dsh package | Reuse as is? | Why | What to take |
|---|---|---|---|
| `subagent-claude-code` | No | One query per run, no resume, no mid-turn input, final text only, no usage, host login (`R/dsh-multi.md:189-197`, read). ARCH needs resume every turn, mid-turn `inbox`, metered calls (`R/dsh-multi.md:218-224`, read) | Disallow `AskUserQuestion`, fixed permission callback logged as a diagnostic, `persistSession` matching the resume policy (`R/dsh-multi.md:226-228`, read) |
| `subagent-codex` | No, as a package | Same one-shot limits | The `app-server` JSON-RPC wire, 711 lines, as the reference for a resumable Codex driver (`R/dsh-multi.md:229-230`, read) |
| `sandbox` | No | Confines only spawned argv, file effects only, same kernel (`R/dsh-trust.md:61-63`, read) | Fail closed with a named error; per-call policy (`R/dsh-trust.md:128`, read) |
| team board | No | `complete` is self-declared and unblocks dependents; nothing checks the work (`R/dsh-multi.md:81`, read). That is the forged-label pattern goal 2 forbids | `ready` and scope-overlap as (c) rules (`R/dsh-multi.md:64-66`, read) |

Using the packages directly would also bring a second language and runtime into a Python codebase: dsh pins Node
`^24.22.3 || >=26.13.1` and pnpm (`DSH/package.json:6-9`, read), and the smallest tree's install closure is 136
packages and 142,906 lines (`R/dsh-core.md:52`, ran by the reader).

## 4. Cost in lines and new dependencies

| Item | Lines | Basis |
|---|---|---|
| Sketch P framework (services, inject, three dispatch modes, effects, loader) | 113 | `K/p/core.py` (read; `wc -l` ran) |
| Add: protected kernel ids and patch layers | about 80 | inferred |
| Add: research-tree process bridge (pipe, `run` view, reducer results) | about 120 | inferred |
| Add: reducer dispatch modes, per-fiber appender, restore phase, condition hash over three trees | about 70 | inferred; the sketch's turn snapshot and re-derive took 9 kernel lines (sketch summary, ran) |
| **Framework total** | **about 380** | inferred |
| Offset: parts of ARCH's `kernel.py` wiring (fold dispatch, mechanism loading) the loader replaces | minus about 60 | inferred from `A:268` (read) |
| **Net over ARCH's 890-line core** | **about +320 (about 36 percent)** | inferred. The sketch measured the same direction: P base 364 against K base 220 (sketch summary, ran) |

New dependencies: none if written in Python with the standard library. The real Cordis framework is 5,628 lines and
dsh's boot glue another 11,213 (`R/cordis.md:93,97`, ran by the reader). I would not port either. I take the model,
not the code.

## 5. Strongest evidence for A

1. **Every hook-style prototype failed the subtractive B8s for lack of a verb**, and the sketch reproduced it: K
   needed 7 kernel lines for reset and 1 for a threaded board, P needed none in its framework (`R/swarmory.md:115-122`,
   read; sketch summary 4a, 5a, ran). Goal 5 says "without touching the core". A closed kernel cannot meet that for
   new verbs. A loader can.
2. **K's boundary is not a sandbox either.** A format string read the holdout past K's lint, and a closure walk wrote
   the standing under a plain import (`K/k/mechanisms/peek.py:6`, `K/k/mechanisms/sneak.py:5-6`, read;
   `K/results.json` `1_gate`, ran). ARCH runs mechanisms inside the kernel process that holds the secret
   (`R/swarmory.md:243-247`, read). So both designs need a process boundary for goal 2. Once it exists, what composes
   the trusted side is a free choice.
3. **The kill test did not separate the designs.** Both failed at the same points for the same two reasons and passed
   with the same two fixes (sketch summary 3b, ran). Goal 6 depends on the log and the restore rule, not on whether
   the kernel is closed.
4. **dsh shows the pattern carries a large product.** 101-row base bundle, the agent loop swappable with a runtime
   fan-in of 4, storage and model behind (d) seams inside (a) rows (`R/cordis.md:58`, `R/dsh-core.md:134,143-145`,
   read). Swarmory's product edge (viewer, drivers, boxes, gateway routes, mission sources) is the same kind of work.
5. **Exclusive provision works.** A second `judge` was refused (`K/p/core.py:14-15`, read; `K/results.json`, ran).

## 6. Strongest evidence against A

1. **The plain form lost the gate.** In one shared context, a dynamics plugin wrapped the judge through
   `internal/get`, read the holdout without `inject`, and forged a verdict that survived restart
   (`K/p/ext/attacks.py:9-38`, read; `K/results.json` `1_gate`, ran). dsh has no permission model between plugins
   (`R/dsh-trust.md:25`, read). Exclusive provision does not help, because an attacker wraps instead of replacing.
2. **Order leaks into outcomes and hashes disagree with runs.** Reordered rows changed when red copied the hack, tick
   2 against 4, with a sorted-row hash unchanged; maverick's refusal reason flipped 11/0 to 5/6 by row order
   (`K/results.json` `2_condition`, `4_extension`, ran). The tournament measured the same, 0 of 8 against 8 of 8 by
   filename (`D:99`, read). A-split survives this only by banning waterfall and bail in the research tree. That
   makes its research surface ARCH's section 7 with a loader in front.
3. **The tournament already measured mechanism-as-service and dropped it.** Long-lived mechanism programs cost about
   170 lines for B8 against 20 to 34 and were nondeterministic (`D:63-65`, `D:100`, read). legion's `Resource` and
   world service were rejected for the same reason (`R/swarmory.md:188-189`, read). A-split's research tree is a
   long-lived process. It must stay a pure reducer host with no clock, or it repeats that result (inferred).
4. **Size.** A-split adds about 320 lines to an 890-line core budget with a stop rule near 900 (`A:269`, read). Real
   Cordis plus dsh boot glue is about 16,800 lines (`R/cordis.md:93,97`, read).
5. **Driver swap was cheaper in K.** 2 lines against a 33-line plugin that repeated dispatch, restart and snapshot code
   (sketch summary 5b, ran).
6. **dsh's packages do not fit.** Its harness providers are one-shot with no resume, no usage and the host's login,
   and its team board trusts self-reported completion (`R/dsh-multi.md:81,189-197`, read). Reuse is limited to wire
   code and small settings.
7. **dsh records no composition in its logs and lets HMR change the tree mid-run** (`R/dsh-trust.md:97-101`, read).
   A-split has to add both the hash and the no-reload rule. dsh does not supply them.

## 7. Verdict from the advocate's chair

A, as dsh does it, does not fit swarmory's instrument. The evidence is the sketch's gate and condition probes, and
the tournament's order result. A-split keeps the plugin model where it pays: the product edge and the way the trusted
kernel gains verbs. It keeps goals 1, 2 and 6 by putting mechanisms in a separate process with order-free reducers,
and by hashing the rows and sources of all three trees. At that point the research surface is ARCH section 7, and the
remaining disagreement with ARCH is narrow. Should the kernel's verbs, kinds and backends be rows in a frozen, hashed
bundle, or lines in `kernel.py`? The sketch's 7-line reset and 1-line schema edits are the cost of the second answer.
About 320 framework lines is the cost of the first. Either way, ARCH should add the process boundary for mechanisms.
The sketch shows K needs it too.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Boundary Discipline | I moved the guards from "inside one context" to the two places they hold: a process boundary for research code, and a log that names its caller. That is why A-split has three trees, not one |
| Redesign from First Principles | I did not bolt a permission model onto Cordis. I asked what a plugin loader would look like if a sound gate had been a requirement from day one. The answer bans the dispatch modes that leak order and moves the gate out of the shared context |
| Make Operations Idempotent | I placed the restore phase (fold, re-derive keyed emits, turn snapshot) in the loader, because the sketch showed per-plugin restore code repeats and is lost when one plugin forgets it |
| Experience First | I kept full Cordis freedom (all modes, hot reload) in the product tree, where the operator and the next maintainer gain from it, and nowhere else |

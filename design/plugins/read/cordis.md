# Reader: the Cordis plugin model as dsh uses it

**Owner's goal.** The owner wants to know whether making every part of swarmory (message board, task board, git, dynamics, agents) a plugin in the way deepseek-harness does fits the architecture the team just chose and swarmory's six goals.

This file describes the mechanism only. It answers what Cordis is, how it orders work, what its paper proves, and where it lets one plugin reach into another. The last section lists what that means for swarmory, marked inferred.

**Which "plugin".** Unless a sentence says otherwise, "plugin" here means meaning (a): a Cordis service plugin, with a DI context, services, events with dispatch modes, reversible effects, a config-composed tree and hot reload. Where Cordis contains the other meanings, I name them. A waterfall listener is a (b) pi-style handler on a fixed event. A dsh "pure message projection" is a (c) pure rule. A dsh "seam" provider is a (d) swappable backend.

**Evidence marks.** `read` means I opened the file or paper page. `ran` means I ran a command such as `wc` or `grep`. `inferred` means my reasoning from what I read. Paths are relative to `SP/ext/deepseek-harness/` unless they start with `SP/`. The paper is arXiv 2608.25512, read through alphaXiv. Paper page numbers are the PDF's own numbers.

**Principles used.** These are the poteto-mode principles I read and applied.
- **Minimize Reader Load.** I counted the layers between `ctx.foo` and the object it returns, and the hidden state a reader has to hold. That count drove findings 7 and 8.
- **Laziness Protocol.** I compared framework size against the kernel ARCH chose. That comparison is the size section.
- **Make Operations Idempotent.** I asked what happens after a crash, not only after an orderly unload. That separated Cordis's in-process reversal from swarmory's restart-and-replay goal.

---

## 1. The four nouns

| Noun | What it is | Evidence |
|---|---|---|
| **Plugin** | A function `(ctx, config)`, an object with `apply(ctx, config)`, or a class constructed with `(ctx, config)`. It can also export `name`, `Config` (a Standard Schema validator), `inject` (services it needs), `provide` and `intercept`. | `vendor/cordis/src/registry.ts:92-133` (read); `docs/cordis-tutorial/01-first-plugin.md:55-75` (read) |
| **Fiber** | The runtime instance of one plugin application. It holds state (`PENDING, LOADING, ACTIVE, FAILED, DISPOSED, UNLOADING`), raw and effective config, the services it provides, the services it committed to, and its disposers. `ctx.plugin(p, config)` returns one. | `vendor/cordis/src/fiber.ts:177-184, 214-244` (read); `registry.ts:316-336` (read) |
| **Context** | A JS `Proxy`. Property reads on `ctx` resolve services by walking up fibers. A child context inherits from its parent through the prototype chain. `extend`, `isolate` and `intercept` derive child contexts without mutating the parent. | `vendor/cordis/src/context.ts:42-151` (read); `reflect.ts:176-241` (read) |
| **Service** | A named value one fiber provides on `ctx` (for example `ctx.tools`). `new Service(ctx, name)` calls `ctx.reflect.provide`. Consumers name it in `inject`. A read without `inject` throws `cannot get property "x" without inject`. | `service.ts:45-62` (read); `reflect.ts:185, 313-349` (read) |
| **Effect** | `ctx.effect(body)` runs `body` now and records the disposer it returns. The body can return one disposer, a promise of one, or a sync or async iterator of them. `ctx.on`, `ctx.provide`, `ctx.plugin` and `ctx.accessor` are themselves effects. When the fiber unloads, its disposers run. | `fiber.ts:113-123, 443-589` (read); `events.ts:267-274` (read); `reflect.ts:314, 386` (read) |

Lifecycle. A fiber starts `PENDING`. When every `inject` name has an active provider it goes `LOADING` then `ACTIVE`. When a provider disappears it goes `UNLOADING`, runs its disposers, and returns to `PENDING`. A throw during load sets `FAILED`, and the fiber stays failed until `update()` clears the error (`fiber.ts:652-668, 703-768`, read; `fiber.ts:656`, read).

A provider waits for its dependents. `_unload` blocks until no dependent still holds the provider's services (`fiber.ts:738-740`, read). The provider's disposer for a service also waits on `impl.dependents` (`reflect.ts:340-343`, read). This is the code form of the paper's "withdrawal guarded until dependents deactivate" (paper p.49, Theorem 70; read).

## 2. Dispatch modes and how they order listeners

Listeners are stored per event name in one array. `ctx.on` appends. `ctx.on(..., { prepend: true })` puts the listener at the front (`events.ts:267-274`, read). Each dispatch takes a snapshot of the array, filtered by the receiver's context filter (`events.ts:162-173`, read).

| Mode | Code | Awaits listeners? | Order | Return | Error behavior |
|---|---|---|---|---|---|
| `emit` | `events.ts:207-210` | No. A returned promise is dropped. | Registration order | None | A sync throw stops later listeners and goes to the caller. No catch. |
| `bail` | `events.ts:232-238` | No | Registration order until a value that is not `null`, `false` or `undefined` | First such value | Sync throw goes to the caller |
| `serial` | `events.ts:218-224` | Yes, one at a time | Registration order until a bail value | First bail value | A rejection stops the chain |
| `parallel` | `events.ts:193-200` | Yes, all at once (`Promise.allSettled`) | Concurrent | None | All run. Failures come back as one `AggregateError`. |
| `waterfall` | `events.ts:250-265` | Only if listeners do | Outermost first. Each gets `next()`. | Outermost listener's value | A listener that skips `next()` vetoes every later listener and the built-in default. Calling `next()` twice throws. |

The primer's table (`docs/cordis-primer.md:19-25`, read) and the tutorial's table (`docs/cordis-tutorial/04-events.md:84-90`, read) disagree on wording. The primer calls `serial` "registration order, has return value". The tutorial says `serial` stops at the first non-null value. The code agrees with the tutorial (`events.ts:218-224`, read).

How dsh uses the modes. Of the 100 declared harness events, 66 are `emit`, 22 are `waterfall`, 9 are `parallel`, 2 are `serial` and 1 is `bail` (`docs/event-producer-consumer.md:10-113`, ran). The turn loop's interception points are waterfalls: `agent/pre-step`, `agent/request`, `llm/stream`, and `tools/pre-execute`, `tools/execute` and `tools/post-execute`. A listener there that only observes must still call `next()` (`docs/architecture.md:112`, read; `docs/cordis-tutorial/04-events.md:138`, read). `prepend: true` appears in 21 source files under `packages/` (ran).

Framework hooks are events too. `internal/get` and `internal/set` are waterfalls that wrap every service read and write through the proxy (`reflect.ts:196, 226`, read). `internal/listener` is a bail that can replace any listener registration (`events.ts:306-307`, read). `internal/config` and `internal/update` are waterfalls that resolve config and decide whether a config change restarts a fiber (`events.ts:147-159, 352-366`, read; `fiber.ts:700, 828`, read).

## 3. Composing and patching the tree from YAML

**Loader.** The Loader is itself a Cordis service (`vendor/loader/src/index.ts:77-198`, read). It holds an `EntryTree`. Each YAML row is an `Entry` with `id`, `name` (module specifier), `config`, `disabled`, `group`, `inject`, `intercept` and `isolate` (`vendor/loader/src/config/entry.ts:10-23`, read; `config/isolate.ts:5-9`, read). On start an entry imports its module and calls `ctx.registry.plugin(plugin, config)` (`entry.ts:263-276`, read). A group row mounts a nested list that loads and unloads as one unit (`config/group.ts:113-127`, read).

**Reconciliation.** `EntryGroup.update(config)` diffs old and new rows by `id`. It creates, updates or removes each row, and runs all of them at once with `Promise.all` (`group.ts:86-104`, read). `Entry.update` compares options key by key. A change only in fields the schema marks `volatile` is written into the running fiber's config references without a remount, and the fiber gets `loader/volatile-update` (`entry.ts:155-211`, read; `vendor/loader/src/config/diff.ts:17-45`, read). Any other change goes through `loader/patch-context`, then `fiber.update`, which restarts the fiber unless an `internal/update` listener vetoes it (`entry.ts:118-129`, read; `fiber.ts:805-841`, read). A row with no `id` gets a random one (`config/tree.ts:132-139`, read). The next edit then treats it as removed and added, so it remounts (`docs/cordis-tutorial/06-composition-and-hmr.md:59`, read).

**`!!js` expressions.** `config` values and `disabled` can be `!!js` expressions. `config` is evaluated after the injections activate, against the plugin's own context. `disabled` is evaluated at each mount decision, against the loader context (`docs/cordis-primer.md:39`, read; `entry.ts:108-116`, read; `loader/index.ts:124-131`, read). The base bundle uses this to gate rows, for example `disabled: !!js "!ctx.get('profileContext')"` (`packages/bundle/base/cordis.patch.yml:22`, read).

**Patch layers.** dsh builds the tree by applying ordered patch lists to an empty list: bundle patches in profile order, then the profile's `cordis.patch.yml`, then the home patch, then `--patch` overlays (`docs/architecture.md:25`, read; `packages/boot/app-boot/src/profile.ts:755-762`, read). A patch either inserts rows (`insert:`) or targets a row by `id`. A targeted patch overwrites each key it names. It replaces a key whole and does not merge into it. Last write wins (`vendor/include/src/patch.ts:136-178`, read). A missing target or a `name` mismatch logs a warning and skips the patch (`patch.ts:154-158`, read). A patch file that cannot be parsed fails boot loudly (`packages/boot/app-boot/src/index.ts:515-547`, read). The dsh base bundle is one `insert` of 101 rows (`packages/bundle/base/cordis.patch.yml`, ran). Its header says row order carries no load meaning and that a row whose config differs by mode belongs in each mode bundle, because patches replace whole configs (`cordis.patch.yml:1-13`, read).

**Isolation (realms).** A row's `isolate: { shell: true }` gives that entry its own realm for `shell`. `isolate: { shell: 'label' }` joins a named realm shared by every entry with that label (`config/isolate.ts:48-89`, read). Under the hood this is `ctx.isolate(name, label)`, which swaps the symbol the name resolves to (`context.ts:126-130`, read). On a realm change the loader moves the service impl between symbols and notifies only the fibers whose view changed (`isolate.ts:96-156`, read). dsh uses realms to give one agent preset its own capability set (`docs/architecture.md:160`, read).

## 4. What "spatiotemporal composability" claims and what the paper proves

**Claim.** Two properties should hold for components loaded and unloaded at runtime. Temporal composability means removing a component reverts all of its side effects. Spatial composability means components declare dependencies and are activated and deactivated as those dependencies come and go (paper p.1 abstract; read).

**Model.** Each effect returns its own inverse, and the runtime composes the inverses in LIFO order (paper §3.1; p.59, Algorithm 1; read). A component is a triple of declared keys `d`, provided keys `p`, and an effect iterator. Its runtime instance is a fiber. Nine rules (O-Insert, O-Retire, O-Remove, and the L- rules) move fibers through `Inactive`, `Reloading`, `Active` and `Unloading` (paper §4.1-4.2; read). Provisions must be disjoint. One key has one provider, or one per realm (paper p.33; p.56 "Isolation"; read).

**Theorems** (paper §4.3; read).

| Result | Statement | Assumptions |
|---|---|---|
| Preservation (Thm 64) | The rules keep the registry well formed | none beyond the rules |
| Recovery exactness (Thm 68, Cor 69) | A fiber's accumulated inverse restores the context to its pre-activation state up to observational equivalence (≃), even with other fibers' effects interleaved. A fully deactivated fiber's table is empty. | Inverses are correct. Operations on shared keys commute. Effects are confined. |
| Ordering and coherence (Thm 70, 71) | A fiber activates only once its dependencies are met. A provider's withdrawal waits until its dependents finish teardown. Activation sees a stable view, and a mid-activation change diverts it. | as above |
| Progress (Thm 73) | Every maximal sequence of lifecycle steps reaches a quiescent state | The dependency relation is acyclic (stated as an assumption, p.49). Effect length is bounded. The set of names is finite. |
| Confluence (Thm 80) | Any schedule of inserts, removes, activations and deactivations reaches the same quiescent state as a from-scratch load in dependency order, up to renaming and ≃ | Same as Progress. Failed fibers are excluded (p.56). |

**What is not proved or not enforced.**
- The implementation does not check that an inverse actually reverts its effect. It does not check that operations on a key commute either. Both are "an obligation on the component author" (paper p.59; read).
- Confluence "speaks of the state, not of the emissions the system produced along the way" (paper p.55; read). Writing bytes to a file, sending a packet, or calling a model crosses the system boundary and is not reverted. Only acquisitions such as opening a handle or registering a listener are tracked (paper p.70-71 §6.1; read).
- Confluence excludes failed fibers, because whether an iteration fails depends on the schedule (paper p.56; read).
- Async hosts can take only the "landing" branch of L-Divert, which the paper calls inertia: an in-flight activation finishes and then unwinds. The paper argues the theorems still hold (paper p.55-56; read). The code matches. `_reload` checks the epoch after a microtask and again after load (`fiber.ts:703-731`, read), and an async effect iterator stops at the next yield once its epoch moves (`fiber.ts:411-423`, read).
- The evidence is a single ecosystem, Koishi, with over 4000 plugins. The paper calls it "existence-and-adoption" with no quantitative or controlled comparison (paper p.69-70; read). Koishi runs Cordis v3. The paper presents v4 (paper p.69 footnote 4; read). The vendored copy is `4.2.0-alpha.1` (`vendor/cordis/package.json`, read).
- Cordis provides access control through declarations (`inject`) and interception metadata. It provides no sandbox. Untrusted code needs an external process or VM boundary (paper p.72-73 §6.3; read).

## 5. Size

| Part | Lines | Evidence |
|---|---|---|
| Cordis core (`vendor/cordis/src`, 9 files) | 2,865 (fiber 842, reflect 458, events 375, registry 337, utils 297, logger 263, context 152, service 125) | ran `wc -l` |
| Loader (`vendor/loader/src`, 9 files) | 1,564 | ran |
| Include, the patch engine (`vendor/include/src`) | 1,199 | ran |
| Framework total | 5,628 | ran |
| `packages/boot/app-boot/src` | 5,514 (tests 10,022) | ran |
| `packages/boot/plugin-manager/src` | 3,952 (tests 6,208) | ran |
| `packages/boot/hmr/src` | 1,747 (tests 4,090) | ran |
| Boot glue total (src) | 11,213 | ran |
| `ctx` keys in the seams table | 121: 64 `core`, 36 `seam`, 20 `service`, 1 `bundle` | `docs/capability-seams.md:707+` (ran) |
| `package.json` files under `packages/` | 406 | ran |
| Rows in the base bundle | 101 | ran |

ARCH's kernel is about 890 lines plus a trusted tier of about 650 (`SP/plugin/brief.md`, read). The Cordis framework alone is about 6.3 times the kernel. With dsh's boot glue it is about 19 times (inferred from the counts above).

## 6. Where ordering and nondeterminism enter

| Source | Mechanism | Evidence |
|---|---|---|
| Load order | Rows start at once. File position means nothing, and only `inject` orders activation. Group reconciliation runs every row under `Promise.all`. | `docs/cordis-tutorial/01-first-plugin.md:31` (read); `group.ts:95` (read) |
| Listener order across plugins | Listeners run in registration order, and registration happens when each plugin activates. Two plugins with no dependency between them can activate in either order, so their listeners on one waterfall can wrap in either order. `prepend` reorders only against later registrations. | `events.ts:267-274` (read); inferred |
| `emit` with async listeners | Returned promises are dropped. Work started in a listener races the code after `emit`. A sync throw in one listener skips the rest. | `events.ts:207-210` (read) |
| Waterfall short-circuit | One listener that forgets `next()` silently removes the default behavior for everyone after it. The repo treats this as a standing rule, not a check. | `events.ts:250-265` (read); `docs/cordis-tutorial/04-events.md:138` (read) |
| Teardown order | `DisposableList.clear()` returns disposers in reverse order, and `_unload` then runs all of them at once under `Promise.all`. Inside one effect, disposal is sequential in reverse. Across a fiber's top-level effects, async disposers interleave. The docstring at `fiber.ts:101` says "reverse registration order". The tutorial admits the concurrency. | `utils.ts:28-32` (read); `fiber.ts:742-752, 455-470` (read); `docs/cordis-tutorial/02-lifecycle-and-effects.md:94` (read) |
| Async effects and inertia | An activation in flight finishes before it unwinds. The fiber can chain reload, unload, reload while dependencies flap. | `fiber.ts:703-768` (read) |
| Failure | A failed fiber stays failed until its config changes. Confluence does not cover it, and schedule decides who fails. | `fiber.ts:656` (read); paper p.56 (read) |
| HMR | A serialized queue (`runExclusive`) orders reloads against config edits and plugin-manager mutations. A reload evicts module-cache entries by calling `Map.prototype.delete` on Node's internal `loadCache`, disposes the old runtime, then starts the new one. If the new one fails, it restores the caches and starts the old plugin again from fresh state. In-memory state in the old fibers is gone either way. | `packages/boot/hmr/src/index.ts:268-276, 652, 711, 741, 765-789` (read); fresh-state point inferred |
| Config reloads | `loader/volatile-update` is an ordinary `emit`, delivered without waiting for listeners to reconfigure. | `docs/cordis-tutorial/05-config.md:93` (read) |
| Generated ids | A row without `id` gets `Math.random` ids, and an edit remounts it. | `tree.ts:132-139` (read); `include/src/patch.ts:20-26` (read) |

## 7. Can a plugin replace or wrap another's service, and what stops it

**Replace.**
- Two providers of one name in one realm are refused. `provide` throws `service "x" has been registered at <fiber>` (`reflect.ts:325-327`, read). This matches the paper's disjoint provisions (paper p.33, read).
- Only the providing fiber may `ctx.set` the value (`reflect.ts:296-297`, read).
- The sanctioned replacement is configuration. Disable the provider's row and mount another. Every dependent unloads and reloads against the new one (`docs/cordis-tutorial/03-services.md:76-78`, read). Or give a subtree its own realm (section 3). The paper calls this "exclusive binding" and recommends a broker when providers must coexist (paper p.71 §6.2, read).
- dsh uses brokers widely. `ctx.tools.register`, `ctx.llm` adapters and `ctx.storage` backends that "register side by side under names" are (d) swappable backends behind a (a) service (`docs/capability-seams.md:738, 772`, read).

**Wrap.**
- There is no first-class decorator.
- Event-level wrapping is built in. Any plugin can listen on a waterfall such as `tools/execute` and rewrite or veto the result (`docs/architecture.md:112`, read).
- Service-level wrapping is open to anyone. Any plugin can `ctx.on('internal/get', (ctx, name, err, next) => ...)` and return a different object for any service name. `internal/set` and `internal/listener` work the same way, and a `global: true` listener skips the isolation filter (`reflect.ts:196, 226`, read; `events.ts:170, 306-307`, read).
- No dsh source package uses `internal/get`, `internal/set` or `internal/listener` today (ran grep over `packages/` and `vendor/`, tests excluded).

**What stops it.** Convention and code review. There is no runtime barrier. All plugins share one process and one root context (`context.ts:72-86`, read). Installed plugin code "executes in-process outside the workspace sandbox" (`packages/boot/plugin-manager/README.md`, "Use this package", read). The paper says language-level checks do not stop malicious code and that a sandbox needs a process or VM boundary (paper p.73, read).

## 8. Findings for swarmory (inferred unless marked)

1. **Cordis reversal is in-memory and in-process.** It undoes registrations, not emissions. A git commit, a message posted to the board, a judge score written to disk and a model call are all emissions, and Cordis's guarantees do not cover them (paper p.55, p.70-71, read). Swarmory's restart-and-replay goal needs a durable log. dsh itself grounds that on its append-only session log, not on Cordis: "Model-visible means logged" (`docs/architecture.md:132-138`, read). **Make Operations Idempotent** applies here. A crash skips every disposer, so idempotent recovery comes from the log, never from Cordis.
2. **Confluence covers state, not traces.** Listener order on a waterfall depends on activation order, `emit` drops promises, and teardown runs concurrently (section 6). Two runs of the same config can call the same listeners in different orders. Goal 1 needs two runs that differ in one design choice to be comparable. Under Cordis the condition hash would have to cover activation order as well as config, or the kernel would have to fix it.
3. **The judge cannot be protected by Cordis.** Any co-resident plugin can wrap `internal/get` for the judge's service name (`reflect.ts:196`, read). Goal 2 needs that wrap to be impossible. ARCH's trusted tier sits outside the extension surface, and Cordis has no tier like that. Under Cordis the judge would have to live outside the process, which the paper itself says (p.73, read).
4. **Size runs against goal 5.** Framework plus boot glue is about 16,800 lines of src (ran). ARCH's kernel is about 890. **Laziness Protocol** says take the smallest mechanism that meets the need. **Minimize Reader Load** counts layers too. To answer "where does `ctx.board` come from", a reader goes through the proxy trap, `internal/get`, `locate`'s walk over fibers and the realm table, then the provider's committed view (`reflect.ts:177-202, 147-166`, read). That is four layers and two prototype chains of hidden state.
5. **What transfers cheaply.** Three ideas carry over without the framework.
   - "Every registration returns its disposer, owned by the registrant" (`fiber.ts:443-589`, read). This is a small, testable rule that a (b) pi-style extension surface can adopt.
   - Config rows keyed by stable `id`, patched in layers, last write wins per key (`include/src/patch.ts:136-178`, read). This maps onto ARCH's condition hash. A hash over the composed row list is well defined.
   - "Seam = definition + provider + consumer" (`docs/architecture.md:146`, read). This is the (d) shape ARCH already uses for Box.
6. **Hot reload is not needed.** Swarmory runs are batch and must not change mid-run to stay comparable. HMR's value, which is preserving live in-memory state across edits, has no buyer in a run. Its cost is real: Node-internals eviction and a 1,747-line package (`hmr/src/index.ts:765-789`, read; ran).

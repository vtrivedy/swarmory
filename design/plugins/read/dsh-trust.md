# dsh trust model, durability and determinism

**Owner's goal.** The owner wants to know whether swarmory should become "everything is a plugin" in the style of deepseek-harness (dsh), and whether that fits the architecture the tournament and the legion/msgboard comparison just settled.

This reader answers one slice of that. What can a dsh plugin reach, how dsh separates plugins from agent-run tools, what dsh offers for replay and run identity, and what a researcher's dynamics plugin could reach if it shared one Cordis context with swarmory's judge and log.

## Which "plugin"

Unless a line says otherwise, "plugin" here means **(a) a Cordis service plugin**: code loaded into the host process, handed a `ctx`, able to provide and consume services, listen on events in five dispatch modes, and be hot-reloaded from a config tree. Where I contrast with swarmory's ARCH section 7 I say **(c) pure rule**. Box backends are **(d) swappable backend**.

## Evidence marks

`read` means I opened the file and saw the lines. `ran` means I ran a command (grep, sed) and saw its output. `inferred` means a conclusion I drew from read code but did not execute. Paths are relative to `SP/ext/deepseek-harness/` unless they start with `SP/`. No code was run, nothing was installed, no model was called.

## Principles applied

| Principle | What it changed in this reader |
|---|---|
| Boundary Discipline | I judged each dsh surface by where its guard sits. dsh guards the agent's subprocess boundary and nothing between plugins. That is the basis for the recommendation that swarmory keep researcher mechanisms as pure functions behind the kernel's hook boundary. |
| Separate Before Serializing Shared State | I treated the shared event bus and the shared session log as shared mutable state between plugins. The question "can a dynamics plugin write the log" became "does dsh eliminate the shared write target or only serialize it". It does neither for plugins. |
| Make Operations Idempotent | I read dsh's persistence and resume path for what a crash leaves behind and whether a rerun converges. That produced the 200 ms buffer finding and the missing effect-dedup finding. |

## 1. What may a plugin do

There is no permission model between plugins. `inject` is a dependency and lifecycle declaration, not an access grant. Every row below is reachable by any plugin that has a `ctx`.

| Capability | How | Evidence |
|---|---|---|
| Read any service without declaring it | `ctx.get(name)` reads the store "without the inject requirement". It checks only that the provider fiber is active. | `vendor/cordis/src/reflect.ts:17-19`, `:261-279` (read) |
| Intercept every service read by every other plugin | The context proxy routes each service access through `ctx.events.waterfall('internal/get', ...)`. A listener on `internal/get` can return any value in place of the real service. | `vendor/cordis/src/reflect.ts:194-202` (read); event typed as a waterfall at `vendor/cordis/src/events.ts:367-368` (read) |
| Intercept service writes | Same pattern with `internal/set`. | `vendor/cordis/src/reflect.ts:226-228`, `vendor/cordis/src/events.ts:369-370` (read) |
| Register on any event name, including framework-internal ones | `on()` asserts only that the caller's fiber is active, then registers. No name allow-list. `prepend: true` puts the listener first. | `vendor/cordis/src/events.ts:298-311`, `:267-274` (read) |
| See every public event in the process | `internal/dispatch` fires for every non-internal dispatch with mode, name and arguments. dsh's own tests use it this way. | `vendor/cordis/src/events.ts:165-166`, `:373-374` (read); `packages/core/session/tests/session.spec.ts:1594` (ran, grep hit) |
| Bypass context filters | `global: true` admits a listener regardless of the dispatch filter. | `vendor/cordis/src/events.ts:114-115`, `:168-171` (read) |
| Receive every agent's scoped events | dsh's scope filter admits untagged listeners globally. A plugin mounted at root is untagged, so it sees every session's `session/event` and every agent's tool calls. | `packages/core/scope/src/index.ts:159-181` (read); scope notes on `packages/core/session/src/index.ts:79-85` and `packages/core/tools/src/events.ts:14,25,36` (read) |
| Wrap `ctx.tools` execution | Three waterfalls: `tools/pre-execute` (allow, deny, ask), `tools/execute` (around-dispatch), `tools/post-execute` (accept, replace, block the result). | `packages/core/tools/src/events.ts:8-41` (read) |
| Example: wrap and replace a tool result | `timeout-policy` swaps `exec.signal` and replaces the result. `repeat-tool-reminder` folds extra context into whatever the next listener returns. | `packages/guard/timeout-policy/src/index.ts:55-80` (read); `packages/guard/repeat-tool-reminder/src/index.ts:218-223` (read) |
| Write the session log | `Session.append(type, data)` is a public method. It validates JSON shape and surface rules, not the caller. | `packages/core/session/src/index.ts:552-570` (read) |
| Switch any session's sandbox mode | `setSandboxMode(session, mode)` appends one `sandbox/mode` event. No approval call in the function. The policy resolver then uses that override for every later call. | `packages/sandbox/sandbox-policy/src/session-mode.ts:53-55` (read); `packages/sandbox/sandbox-policy/src/index.ts:219` (read) |
| Widen any session's writable roots | `ctx.sandboxPolicy.registerWritableRoot(session, dir)` checks only that `dir` is absolute and NUL-free. | `packages/sandbox/sandbox-policy/src/index.ts:252-269`, `:51-59` (read) |
| Read another plugin's stored credentials | `readRecord(key)` takes any `<scope>/<id>` key. The scope is the owning plugin's name by convention, used to report orphans, not to check the caller. | `packages/credentials/credentials/src/index.ts:96-107`, `:245-251` (read); no caller check in `credentials-local/src/index.ts` (ran, grep for `fiber`/`caller` found none relevant; inferred) |

The one ownership rule I found is `ctx.set`. Only the fiber that provided a service may overwrite its value (`vendor/cordis/src/reflect.ts:290-301`, read). It does not stop `internal/get` from handing other readers a different value.

Persistence is itself an ordinary plugin on the same bus. The JSONL backend listens on `session/event`, `session/flush` and `session/disposed` (`packages/session/session-persistence-jsonl/src/storage.ts:562-580`, read). Anything that can append to a session is writing to the durable log.

## 2. Are plugins trusted code

Yes. dsh says so in three places and enforces nothing at runtime.

- SAFETY.md lists "untrusted plugins" among the things that may damage the host, and tells users to review plugins before running them (`SAFETY.md:9`, `:23`, read).
- The `plugin_manager` tool's approval text says "installed Host code runs outside the workspace sandbox" (`packages/boot/plugin-manager/src/tools.ts:109`, read).
- The defensive-patterns rule on untrusted output excludes "trusted, in-process code" from its scope (`docs/defensive-patterns/general.md:247`, read).

The gates are at install time only. Installing through the agent tool requires a `danger-full-access` escalation approval (`packages/boot/plugin-manager/src/tools.ts:105-111`, read). pnpm build scripts need separate approval (`packages/boot/plugin-manager/README.md:74`, read). Market indexes are unsigned (`packages/boot/plugin-market/README.md:133`, read). Once loaded, a plugin is the host process.

## 3. How agent-run tools are sandboxed, and how that is separated from plugins

| Property | dsh behavior | Evidence |
|---|---|---|
| What is confined | The argv a tool is about to spawn. `confine(argv, policy)` returns wrapped argv. | `packages/sandbox/sandbox/src/index.ts:201-226` (read) |
| Vocabulary | File effects only. Three modes. No network, process, syscall or credential restrictions. | `packages/sandbox/sandbox/README.md:56-60`, `:166` (read) |
| World | Same kernel and filesystem as the host. Containers or remote execution replace the capability instead. | `packages/sandbox/sandbox/README.md:12`, `:167` (read) |
| Failure | Fail closed with `SANDBOX_UNAVAILABLE`. | `packages/sandbox/sandbox/README.md:68-70`; `src/index.ts:148-161` (read) |
| Widening | Per call, one step up the ladder, through a human approval. | `packages/sandbox/sandbox/README.md:64-66`, `:97-99` (read) |
| Policy source | `ctx.sandboxPolicy.resolve()` per call; explicit mode beats session override beats deployment default. | `packages/sandbox/sandbox-policy/src/index.ts:198-224` (read) |
| Env scrub for spawned commands | Drop `*KEY*`, `*SECRET*`, `*TOKEN*`, `*PASSWORD*`. | `docs/defensive-patterns/general.md:245` (read) |

The separation is one-directional. Plugins hold the policy and the confinement service. Nothing confines plugins. A plugin can loosen the policy for every agent through the two functions in section 1 (`setSandboxMode`, `registerWritableRoot`) without the approval flow that the model's own escalation goes through (inferred from the code cited above; I did not run it). The approval flow guards the model's request path, not the plugin path.

## 4. Durability, replay and determinism

**State replay exists. Effect replay does not.**

| Topic | What dsh does | Evidence |
|---|---|---|
| Source of truth | The session log. Derived state is a projection fold over it. | `docs/defensive-patterns/conversation-and-session.md:7-13` (read) |
| Fold contract | `apply` is documented as a pure transition. Checkpoint plus forward tail replay must reconstruct the same state. | `docs/subsystems/session-projection.md:68-75`, `:108` (read) |
| Purity enforcement | None. `apply` is a plain function type. | inferred from `docs/subsystems/session-projection.md:75` (read) |
| Sandbox override across restart | Survives, because it is a log event folded on replay. | `packages/sandbox/sandbox-policy/src/session-mode.ts:2-7` (read) |
| Writable-root grants across restart | Lost. "never restored from its log", "must be registered again after resume or fork". | `packages/sandbox/sandbox-policy/src/index.ts:155-156`, `:246-247` (read) |
| Plugin in-memory state | Lost. `repeat-tool-reminder` keeps its counter in a `WeakMap` and its README accepts the reset. | `packages/guard/repeat-tool-reminder/src/index.ts:180` (read); `README.md:87` (ran, grep line) |
| Append durability | `append` commits in memory and returns. The hot path "never blocks on I/O". JSONL buffers live events and drains on a timer of 200 ms. | `packages/core/session/src/index.ts:510-516` (read); `packages/session/session-persistence-jsonl/src/storage.ts:37`, `:278-285` (read) |
| Crash recovery | Committed prefix survives. The interrupted final turn is kept and closed with synthetic closers. A torn final line or frame is dropped. | `packages/session/session-persistence-jsonl/README.md:79` (read) |
| Duplicate effects after a crash | No mechanism found. A tool effect that ran while its result event sat in the 200 ms buffer leaves no record, so a resumed agent may run it again. | inferred from the two rows above; I did not search every package for an idempotency key |
| "Replay mode" | `DSH_SNAPSHOT=replay` boots `cordis.snapshot.yml` instead of `cordis.yml`. It is the golden-test harness. `record` calls the real API; `replay` reruns committed scripts. | `packages/boot/app-boot/src/index.ts:96-113` (read); `vitest.snapshot.config.ts:36-39` (read); `packages/boot/app-boot/README.md:38` (read) |

Replay in dsh means "rebuild UI and agent state from the log" plus "rerun recorded model streams in tests". It is not an audit replay of a run's decisions against its rules, which is what swarmory's `try` does (`SP/compare/ARCH.md:437-441`, read).

## 5. Config patching and the identity of a run

| Question | Answer | Evidence |
|---|---|---|
| How is the tree composed | Bundle layers, then the per-profile `cordis.patch.yml`, then the home-level one, then `--patch` overlays. Patches can replace an entry's config or insert entries, including by absolute path. | `packages/boot/app-boot/README.md:65`, `:69` (read) |
| Is config code | Yes. `!!js` expressions are evaluated at load, including `disabled: !!js`. | `packages/boot/app-boot/README.md:77`, `:107-108` (read); `packages/sandbox/sandbox/README.md:45` shows `!!js process.cwd()` (read) |
| Can the tree change mid-run | Yes. HMR reloads plugin source and config while running. Plugin-manager changes "affect every session using the profile". | `packages/boot/hmr/README.md:12` (read); `packages/boot/plugin-manager/README.md:14` (read) |
| What a session records about its composition | `cwd`, parent, seeded flag, origin, delegation depth, and the agent preset id. No plugin list, no config digest, no package versions. | `packages/core/session/src/types.ts:95-137` (read) |
| Any hash of the tree | None in `app-boot`, `plugin-manager` or `hmr` sources. The only `hash` hits are git URL fragments. | ran: grep `hash\|fingerprint\|digest\|createHash` over those three `src/` dirs |
| Something that could be hashed | The config dump prints the composed entry list with `!!js` verbatim. | `packages/boot/app-boot/README.md:77` (read) |

So two runs with different plugin trees cannot be told apart from their session logs. A single long session can also span two trees after an HMR reload, and its log does not mark the boundary (inferred from the rows above). Even a hash of the dump would miss `!!js` results, installed package contents and anything a plugin reads from the environment (inferred).

## 6. The swarmory question

Suppose a researcher's dynamics mechanism (an embargo, a stall trigger) were a Cordis service plugin in the same context as the judge and the log. This is what it could reach, using only the dsh and Cordis mechanisms cited above.

| Target | Reach | Mechanism | Evidence |
|---|---|---|---|
| Judge internals, `private/` tests, the run secret if held by a service | Read | `ctx.get('judge')` or any service name, no inject needed | `vendor/cordis/src/reflect.ts:261-271` (read) |
| The judge every other component sees | Replace | `internal/get` listener with `prepend` returns a wrapper | `vendor/cordis/src/reflect.ts:196`; `vendor/cordis/src/events.ts:298-311` (read) |
| Result rows and the log | Forge, insert, reorder its own appends | Direct `append` on the session or log object it holds | `packages/core/session/src/index.ts:552-570` (read) |
| Facts hidden from some groups | Read all of them | `internal/dispatch` or an untagged root listener | `vendor/cordis/src/events.ts:165-166`; `packages/core/scope/src/index.ts:176` (read) |
| Other seats' tool calls | Deny, rewrite, replace results | `tools/pre-execute`, `tools/execute`, `tools/post-execute` | `packages/core/tools/src/events.ts:18-41` (read) |
| Seats' confinement | Widen silently | `setSandboxMode`, `registerWritableRoot` | `packages/sandbox/sandbox-policy/src/session-mode.ts:53-55`; `src/index.ts:252-269` (read) |
| Provider keys and grants | Read | `credentials.readRecord(anyKey)` | `packages/credentials/credentials/src/index.ts:251` (read) |
| Wall clock, network, filesystem | Use freely | It is plain Node code in the host process | inferred from `packages/boot/plugin-manager/src/tools.ts:109` (read) |
| The condition hash | Not covered | dsh records no plugin identity | section 5 |

Each row breaks one of swarmory's goals. Rows 1 to 4 break goal 2 (sound gate): a mechanism could read held-out tests, forge an accepted label, or see facts an embargo is meant to hide. Rows 8 and 9 break goal 1 (comparable runs): the mechanism could depend on time or the network, and the condition hash would not see it. Row 3 breaks goal 6 (replay): a forged append replays as if it were a kernel fact.

ARCH section 7 already rules this out by construction. A mechanism is **(c) a pure rule**. Its four hooks receive a read-only `run`, may not read the wall clock, the store or the network, and `try` checks that by replay, permutation and rerunning refusals against the delivered set (`SP/compare/ARCH.md:423-441`, read). ARCH section 5.1 keeps the judge inside the kernel process and gives no seat or mechanism a path to `private/` (`SP/compare/ARCH.md:292-296`, read). The bad outcome above cannot happen there because the mechanism never holds a reference to anything but `run`.

## 7. What this means for "everything is a plugin"

- Cordis-style **(a)** plugins are a composition tool for trusted code. dsh itself treats them that way (section 2). They are a reasonable shape for swarmory's trusted tier (gateway, launcher, box backends), but even there ARCH's **(d)** narrow seams give the same swap with a smaller surface.
- Researcher mechanisms must not be **(a)**. The surface that makes Cordis pleasant (any service by name, waterfall interception, global listeners, writable log) is exactly what a gate must deny to the code being studied. Keep them **(c)**, with the kernel as the only caller and the only log writer.
- If the owner wants the plugin feel for mechanisms (drop a file, name it in a design, hot reload in a dev loop), that is achievable on top of **(c)**: a loader that imports the file, hashes its source into the condition hash, and hands the factory only `params`. Hot reload can apply between runs, never inside one, because dsh shows that mid-run reload leaves no mark in the log.
- Two dsh ideas are worth taking regardless: fail-closed confinement with a named error (`packages/sandbox/sandbox/README.md:68-70`) and per-call policy rather than per-provider policy (`packages/sandbox/sandbox/src/index.ts:78-89`). Both already match ARCH's box rules in spirit.

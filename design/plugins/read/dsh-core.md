# dsh core as plugins

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git, dynamics, agents) a plugin in the way deepseek-harness does, and whether that fits the kernel-plus-hooks architecture the tournament and ARCH.md just settled on.

This file answers one narrow part of that. It reads dsh's core and its smallest working tree and reports what is core, what is replaceable, how the session log is stored, how a session restarts, and how tool calls are keyed.

`D` is `SP/ext/deepseek-harness` (shallow clone at commit `4b399c39`, 2026-11-22, ran `git log -1`). `A` is `SP/compare/ARCH.md`. Marks are read, ran, or inferred. The scripts behind every count are `SP/plugin/read/tools/loc.py` and `SP/plugin/read/tools/fanin.py`. Both read only `package.json` files and count lines; neither installs or builds anything.

## Which "plugin" this file means

dsh uses one meaning. Every dsh package is (a), a Cordis service plugin: it claims a `ctx.<key>` service, declares `inject` dependencies, and registers listeners and effects that unwind on unload (`D/docs/cordis-primer.md:9-15`, read). The core packages are mounted as ordinary rows of a YAML tree, the same as any tool (`D/packages/bundle/sdk-minimal/cordis.patch.yml:95-142`, read).

Inside that (a) shell, the pieces play three narrower roles. This file labels each piece with the role it plays.

| Role | dsh example | Evidence |
|---|---|---|
| (a) Cordis service plugin | every row, including `dsh-session`, `dsh-agent-loop`, `dsh-tools` | `sdk-minimal/cordis.patch.yml:97-142` (read) |
| (c) pure rule, delivered as a waterfall listener | the checkpoint policy: flush before model call, flush before tool body, flush at pre-step | `D/packages/session/session-checkpoint-policy/src/index.ts:63-82` (read) |
| (d) swappable backend behind a narrow seam | `SessionPersistence` (5 abstract methods), LLM adapter (`prepareCall`), tool executor (`setExecutor`) | `D/packages/session/session-persistence/src/index.ts:160-233` (read); `D/packages/llm/llm/src/index.ts:950` (read); `D/packages/core/tool-executor-native/src/index.ts:33-35` (read) |
| (b) pi-style extension | none as a separate tier. A third-party extension is just another (a) row in a profile patch | `D/docs/architecture.md:11,25` (read) |

The checkpoint policy is not a pure function. It awaits I/O through `ctx.sessions.flush`. It is (c) in intent (a fixed ordering rule) and (a) in form.

## 1. The smallest working tree

`sdk-minimal` is the smallest shipped tree. It does not layer over `dsh-base`. Its one patch file is the complete Cordis tree (`D/packages/bundle/sdk-minimal/cordis.patch.yml:1-3`, read; `D/docs/architecture.md:23`, read).

It has 37 rows naming 36 distinct packages (ran: `grep -c` on the patch file; `terminal-bash` is mounted twice, once as pwsh). `dsh-base` has 101 row lines (ran).

| Group | Rows in sdk-minimal | Lines |
|---|---|---|
| Carrier | `sdk-app-startup`, `sdk-jsonrpc-server` | `:5-15` (read) |
| One model | `llm-deepseek` with `DEEPSEEK_API_KEY`, `llm`, `llm-retry`, `deepseek-auth`, api extensions | `:17-34,100-101,133-134` (read) |
| The agent kernel | `timer`, `llm`, `session`, `system-prompt`, `tools`, `tool-executor-native`, `agent`, `agent-loop` | `:95-142` (read). The file's own comment calls this "the minimal agent kernel" at `:95` |
| Storage | `sessions` (JSONL, `compression: none`), `session-checkpoint-policy` | `:172-179` (read) |
| Execution world | `sandbox-local`, `fs-local`, `subprocess-local`, `pty`, `terminal-bash`, `persistent-bash`, `tool-fs` (read and write disabled, image read on) | `:36-53,76-93,144-170` (read) |
| Optional producers it still keeps | `session-title`, `token-meter`, `compaction-basic`, `image-offload`, `mcp-resources`, `jobs`, `session-projection`, `working-directory`, `attachment-local` | `:44-68,106-111,126-127,136-137` (read) |
| Policy | `sandbox-policy` with `mode: danger-full-access` | `:70-74` (read) |

So the smallest working dsh is a model, a log, a loop, a tool registry, and a persistent bash. The sandbox is mounted but set to full access.

## 2. Line counts, minimal tree versus full product

All counts are `.ts` lines under each package's `src/`, tests excluded. dsh keeps tests in a sibling `tests/` folder, so `src/` is product code (ran: counting with and without test files gave the same totals).

| Scope | Packages | Source lines | How measured |
|---|---|---|---|
| The 7 core packages in the architecture table (`session`, `agent`, `agent-loop`, `tools`, `scope`, `system-prompt`, `llm`) | 7 | 17,280 | `loc.py pkg` (ran) |
| Cordis framework itself (`vendor/cordis`) | 1 | 2,865 | `loc.py` (ran) |
| Session persistence (contract 659 + JSONL backend 5,216) | 2 | 5,875 | `loc.py pkg` (ran) |
| sdk-minimal, the 36 mounted packages | 36 | 47,328 | `loc.py pkg` over the patch file's `name:` rows (ran) |
| sdk-minimal, full workspace dependency closure | 136 | 142,906 plus 7,337 vendor | `loc.py bundle` (ran) |
| dsh-base closure | 164 | 155,477 plus 7,337 vendor | `loc.py bundle` (ran) |
| dsh-web-app closure | 243 | 349,461 plus 7,337 vendor | `loc.py bundle` (ran) |
| Whole repository (packages, apps, vendor) | 433 | 621,815 plus 7,946 vendor | `loc.py all` (ran) |

What limits each number (Explain the Number).

- The mounted count (47,328) is the code that runs. The closure count (142,906) is the code that installs. The gap is the `sdk-app` row. Its package depends on schedule, workspace, office kit, client connection and others (`D/packages/bundle/sdk-app/package.json:42-63`, read). Those packages are installed with sdk-minimal though the tree does not mount them (inferred from the two counts and that file).
- The largest mounted packages are the JSONL backend (5,216), `subprocess-local` (5,139), `llm` (4,256), `tools` (3,798) and `session` (3,771) (ran, `SP/plugin/read/tools/minimal-mounted.txt`).
- `agent-loop`, the driver, is only 2,051 lines (ran). The log vocabulary, the LLM vocabulary, and the tool pipeline are each larger than the loop.

Against swarmory's ARCH, the core budget is 890 lines (`A:269`, read). The dsh core 7 packages are about 19 times that. Cordis alone is about 3.2 times that. The sdk-minimal mounted tree is about 53 times that (arithmetic on the counts above).

## 3. The session event log

### Shape

One log per session. The envelope is `{type, seq, time, data, ignorable?}` plus `surfaceOp` and `sourceEventSeqs` on the four message-producing types (`D/packages/core/session/src/types.ts:513-531`, read). `seq` is "Monotonic sequence number within the session" (`types.ts:516-517`, read). There is no global sequence across sessions (inferred: `seq` is assigned as `this.log.length` of one `Session` at `D/packages/core/session/src/index.ts:567`, read).

`SessionEventMap` is "merge-extensible, append-only" and the source of truth; message history is derived from it (`types.ts:290-296`, read). Plugins add durable event types by TypeScript declaration merging (`D/docs/subsystems/session.md:790-792`, read). The generated catalog lists 65 durable event types across core and plugins (ran: `grep -c` on `D/docs/persistence-catalog.md`). Team events (`team/task`, `team/member`, `team/message/queued`, `team/message/delivered`, `team/mode`) are among them (`D/docs/persistence-catalog.md:69-73`, read). So dsh's task board and message board are plugins that write into the root session's log.

A reader that meets an unknown event type without `ignorable: true` must refuse to load the session (`types.ts:520-529`, read). Experimental plugins write `plugin:`-prefixed records that are always ignorable (`session.md:798`, read).

Rule stated by the architecture: "Model-visible means logged. Every model request must be reconstructable from the log" (`D/docs/architecture.md:138`, read).

### Append path and durability

| Layer | What happens | Evidence |
|---|---|---|
| In-memory `Session.append` | Validates JSON, assigns seq, pushes to the array, then emits `session/event` synchronously. "The hot path never blocks on I/O" | `D/packages/core/session/src/index.ts:510-513,557-569` (read) |
| Persistence contract | "`append` persists best-effort; `flush` ... is the durability barrier" | `D/packages/session/session-persistence/src/index.ts:147-148` (read); `handle.ts:88-92,100-109` (read) |
| JSONL backend, live path | Listens to `session/event`, buffers a copy, starts a write after at most 200 ms | `D/packages/session/session-persistence-jsonl/src/storage.ts:36,278-285,567-570` (read) |
| JSONL backend, write | `writeFile` then `fsync` per batch. On failure it truncates back to the old size and fsyncs | `D/packages/session/session-persistence-jsonl/src/index.ts:1524-1567` (read) |
| First write | Header and first batch go to a temp file, fsync, `link` into place, then fsync the directory | `index.ts:1380,1428` (read) |
| Barrier | `session/flush` is a parallel event; the JSONL listener drains the buffer and flushes | `D/packages/core/session/src/index.ts:93` (read); `storage.ts:571-576` (read) |
| Who calls the barrier | Only the checkpoint policy plugin: before the model stream starts, before a top-level tool body runs, and at each pre-step | `D/packages/session/session-checkpoint-policy/src/index.ts:63-82` (read). The `turn/end` docstring says the loop does not flush at turn boundaries (`types.ts:306-309`, read) |
| Single writer | A kernel `flock` on `session.lock` held for the write handle's life. No expiry | `D/packages/session/session-persistence-jsonl/src/lease.ts:1-28` (read) |
| Torn tail | A torn physical tail is never returned to a reader and is truncated before the first append | `session-persistence/src/index.ts:144-146` (read); `index.ts:1569-1577` (read) |
| Format generations | Version-named files beside the old one; committed generation files are never renamed or deleted | `D/docs/architecture.md:136` (read) |

So the answer to "append-only? fsync? replay?" is yes, yes by batch, and replay means projection. Events are append-only and fsynced in batches of up to 200 ms. Write-ahead before an effect is guaranteed only at three points, and all three live in an optional plugin row.

"Replay" in dsh means deriving model history and UI state from the log with `deriveMessages()` and projection units (`D/docs/architecture.md:134,140`, read). It does not mean re-executing tools. A model adapter may store an opaque replay envelope with the assistant message so a later request can be rebuilt exactly (`D/docs/subsystems/llm-streaming.md:310`, read).

## 4. How a session restarts

`AgentLoop.resumeWith` runs these steps (`D/packages/core/agent-loop/src/index.ts:770-830`, read).

1. Open the stored session with `write` access. This takes the `flock` first so a second resume of the same id fails (`:795-801`).
2. Read the physically valid log. The write path has already cut any torn tail (`:806`).
3. Call `interruptedTurnClosers(persisted)` and append the result as one batch (`:809-810`).
4. Build the in-memory `Session` from the persisted events plus the closers, then start the agent (`:811-830`).

`interruptedTurnClosers` scans for an open turn and step (`D/packages/core/session/src/repair.ts:53-98`, read). For each tool call the assistant requested but that has no result, it writes a synthetic error `tool/result`, then `step/end`, then `turn/end` with reason `interrupted` (`repair.ts:157-196`, read). There are two codes. `TOOL_NOT_STARTED` means no `tool/call` event was logged. `TOOL_OUTCOME_UNKNOWN` means the call was logged and no result was (`repair.ts:14-18`, read). The model-facing text tells the model to retry only if the tool is read-only or idempotent, and otherwise to check external state first (`repair.ts:33-36`, read).

So dsh does not guarantee "no duplicated effects" after a crash. It records which calls may have run and asks the model to decide. The only thing that makes `TOOL_NOT_STARTED` truthful is the checkpoint policy's flush before the tool body (`session-checkpoint-policy/src/index.ts:70-75`, read). Remove that row and a call can run before its `tool/call` event is durable; after a crash the closer would say "not started, retry it" for a call that ran (inferred from `repair.ts:131-135,167-176` and the 200 ms buffer at `storage.ts:36`).

Fork uses the same closer with cause `forked` and a `session/end-seed` marker at the cut (`D/packages/core/session/src/fork.ts:29`, read; `session.md:780-786`, read).

## 5. How tool calls are keyed

The key is the provider's tool-call id, typed `ToolCallId`. The model stream supplies it. If the provider gives none, the assembler makes `call-${index}`, unique only inside one message (`D/packages/llm/llm/src/assembler.ts:115`, read).

`tool/call` records `{turn, step, callId, name, arguments}` with arguments as the raw JSON string (`types.ts:376`, read; written at `D/packages/core/tools/src/batch.ts:247-248`, read). Recovery pairs a result to its call by `callId` and also checks that turn and step match (`repair.ts:136-141`, read). The effective key is therefore (session, turn, step, callId).

No tool sees that key as an idempotency token. The tool pipeline passes calls through `tools/pre-execute`, `tools/execute`, `tools/post-execute` waterfalls (`D/packages/core/tools/src/events.ts:18,29,41`, read). Nothing in the read code dedupes a repeated effect by `callId` (inferred: no such check in `batch.ts`, `repair.ts`, or the checkpoint policy).

## 6. What is truly core and what is replaceable

dsh says there is no privileged core and every part, the loop included, is replaceable from configuration (`D/docs/architecture.md:9-11`, read). Mount-level replaceability is real. Code-level coupling tells a different story.

Runtime fan-in, meaning packages that list the target in `dependencies` or `peerDependencies` (ran: `fanin.py`).

| Package | Runtime fan-in | Dev-only fan-in | Reading |
|---|---|---|---|
| `cordis` | 400 | 1 | The framework is the real kernel. Nothing runs without it |
| `dsh-session` (event vocabulary, `Session`, repair) | 117 | 93 | De facto core. The event types are the shared language |
| `dsh-llm` (message and stream types, adapter seam) | 110 | 56 | De facto core |
| `dsh-agent` (the `Agent` interface and `agent/*` events) | 90 | 54 | Core contract |
| `dsh-tools` | 75 | 22 | Core contract |
| `dsh-system-prompt` | 45 | 49 | Shared but narrower |
| `dsh-scope` | 27 | 15 | Library, not a service (`D/docs/subsystems/scope.md:5`, read) |
| `dsh-agent-loop` (the driver) | 4 | 55 | Replaceable. Only the two bundles, a testkit and one MCP package depend on it at runtime |

The core doc states the rule that keeps the loop swappable: extension plugins depend on `agent`, never on `agent-loop` (`D/docs/subsystems/core.md:20`, read). The fan-in confirms the rule holds.

| Piece | Status | Seam |
|---|---|---|
| Event vocabulary and envelope | Core. Changing it is an on-disk format break (`session.md:843`, read) | none, it is the language |
| Agent contract, tool contract, LLM message types | Core contracts | imported types |
| Agent loop | Replaceable (a) | `Agent` interface |
| Session storage | Replaceable (d) | `SessionPersistence`, 5 methods (`session-persistence/src/index.ts:180-233`, read) |
| LLM provider | Replaceable (d) | adapter `prepareCall` (`D/packages/llm/llm/src/index.ts:950`, read) |
| Tool executor | Replaceable (d) | `ctx.tools.setExecutor`, native executor is 35 lines (`tool-executor-native/src/index.ts:1-35`, read) |
| Durability ordering | Replaceable (a) carrying a (c) rule, and correctness depends on it | waterfalls on `llm/stream`, `tools/execute`, `agent/pre-step` |
| Task board, team messages | Optional (a) plugin writing log events into the root session | `D/docs/architecture.md:150` (read); catalog `:69-73` (read) |

## 7. What this means for swarmory

These are inferences from the reading above against ARCH. They are for the synthesis step, not verdicts.

| Question | dsh | ARCH | Inference |
|---|---|---|---|
| What is the center | One append-only log per session; everything derives from it | One fsynced, locked, keyed log of facts (`A:63-64`, read) | Same idea. dsh is evidence that "log at the center, everything else derives" scales to a large product |
| Log scope | Per session, per agent. `seq` is local | One global log for all seats, kernel-stamped `seq` (`A:143`, read) | A dsh-style per-agent log does not give a swarm a total order. ARCH's global log is the part dsh lacks |
| Durability | Append best-effort, 200 ms batch, fsync per batch; barriers placed by an optional plugin | fsync before notify inside the kernel's log (`A:83,261`, read) | dsh shows the risk of putting the write-ahead rule in a plugin: one missing row silently breaks crash truth. ARCH keeps it in the kernel. Keep it there |
| Crash and effects | Closes open calls with `TOOL_OUTCOME_UNKNOWN` and lets the model decide | Act keys from tool-call ids, keyed append-if-absent (`A:148,676`, read) | ARCH is stricter than dsh here. dsh's id scheme (provider id, fallback `call-N`) is not safe as a cross-restart idempotency key by itself |
| What is swappable | The loop, storage, model, executor, all by config rows | Box backends and gateway in a trusted tier; four pure hooks for researchers | dsh's (d) seams match ARCH's Box. dsh's (a) loop swap has no analogue in ARCH and swarmory does not own the agent loop (each harness has its own) |
| Size | 47,328 mounted lines minimum, 2,865 for the framework alone | 890 core plus 650 trusted (`A:117,269`, read) | Adopting Cordis-style (a) plugins for swarmory would cost more lines in the framework than ARCH's whole core |

The owner's list (message board, task board, git, dynamics, agents) maps onto dsh as follows. dsh's task board and team messages are (a) plugins that append typed events to the shared log. That matches ARCH's choice that the board is facts in one log. What dsh adds on top is the Cordis machinery: DI, dispatch modes, reversible effects, hot reload. The reading here finds nothing in dsh's core that needs that machinery for the log, the restart, or the tool keying. Those three are plain data and plain functions in `dsh-session` (inferred from `repair.ts` having no Cordis import, read lines 8-11).

## Principles applied

- **Foundational Thinking.** I started from the data shape (the event envelope and `SessionEventMap`) before the loop. That ordering showed the vocabulary, not the loop, is what 117 packages depend on.
- **Make Operations Idempotent.** I judged restart by asking what happens if the process dies at each point. That is what exposed the dependency of `TOOL_NOT_STARTED` on the optional checkpoint row.
- **Explain the Number.** I reported both mounted and installed line counts and named why they differ (the `sdk-app` dependency list), instead of one headline number.
- **Laziness Protocol.** The size comparison to ARCH's 890-line core is the input for a deletion-biased verdict. I did not propose new layers.

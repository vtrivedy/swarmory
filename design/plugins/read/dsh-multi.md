# dsh multi-agent plugins, read against ARCH

**Owner's goal.** Decide whether swarmory should become "everything is a plugin" in the way deepseek-harness is, and
whether that fits the architecture the tournament and the legion/msgboard comparison just produced.

This file answers one slice of that question. It reads how dsh builds multi-agent work (team board, messaging,
subagent providers for Claude Code, Codex and ACP, workflow, goal, jobs, schedule, plan, todo) and sets each part next
to ARCH sections 3, 4 and 6.

## Prefixes and marks

| Prefix | Path |
|---|---|
| `DSH` | `SP/ext/deepseek-harness` |
| `TEAM` | `DSH/packages/team` |
| `SUB` | `DSH/packages/subagent` |
| `ARCH` | `SP/compare/ARCH.md` |

`SP` is `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad`.
Each claim carries one mark. "read" means I opened the line. "ran" means I ran a command (grep, wc) and saw the
output. "inferred" means a conclusion drawn from read lines, not observed behavior. I ran no dsh code and installed
nothing.

"Plugin" means one of four things in this file. (a) A Cordis service plugin: a DI context, services, events, a
config-composed tree. (b) A pi-style extension: code that registers handlers on a fixed event surface. (c) A pure
rule: a function the kernel calls with no I/O. (d) A swappable backend behind a narrow seam. Every use below names its
letter.

## 1. How dsh packages multi-agent work

Every package read here is an (a) Cordis plugin. `TeamService` extends a service class and declares
`static inject = ['agents', 'sessions', 'sessionPersistence', 'sessionProjections', 'subagents']`
(`TEAM/agent-team/src/index.ts:46-47`, read). The model tools live in a separate (a) plugin with `name`, `inject` and
`apply(ctx)` (`TEAM/tool-agent-team/src/index.ts:13-15`, `:94`, read). The Claude Code provider is an (a) plugin whose
only job is to register a (d) backend on the subagent seam: `ctx.subagents.registerProvider(new ClaudeCodeProvider(...))`
(`SUB/subagent-claude-code/src/index.ts:141-145`, read). The provider contract is one `start(request)` method plus a
capability record (`SUB/subagent-claude-code/src/index.ts:73-115`, read; `SUB/subagent/src/types.ts:140-146`, read).

So dsh splits each capability three ways: a service (state and rules), a tool plugin (model surface), and for
subagents a (d) provider. The split is consistent across team, goal, jobs, schedule and workflow (package tables in
`DSH/packages/goal/README.md` and `DSH/packages/workflow/README.md`, read).

Size, for scale. The eight directories read hold 93,170 lines including tests and READMEs (`wc -l` over
team, subagent, workflow, goal, jobs, schedule, plan, todo, ran). The subagent manager alone is 1,385 lines
(`SUB/subagent/src/manager.ts`, ran). The team board's core is 286 lines (`TEAM/agent-team/src/task-board.ts`, ran).

## 2. The shared task board

### Data shape

One task is a full snapshot, rewritten on every change
(`DSH/docs/subsystems/agent-team.md:56-72`, read).

| Field | Meaning | Evidence |
|---|---|---|
| `id` | `task-<n>`, counter in team state | `TEAM/agent-team/src/task-board.ts:64`, read |
| `revision` | compare-and-set value, +1 per mutation | `task-board.ts:129-134`, `:222-225`, read |
| `subject`, `description` | text, 200 and 16,384 char caps | `task-board.ts:71-72`, read |
| `status` | `pending`, `in_progress`, `completed`, `deleted` (tombstone) | `agent-team.md:74`, read |
| `ownerId`, `ownerName` | session id and agent path captured at claim | `task-board.ts:153-155`, read |
| `blockedBy` | task ids; must exist, no cycles | `TEAM/agent-team/src/task-graph.ts:26-69`, read |
| `writeScopes` | workspace-relative path prefixes, advisory, not locks | `TEAM/agent-team/src/validation.ts:21-34`, read |

Views add two derived fields. `ready` is true when the task is pending and every blocker is `completed`
(`TEAM/agent-team/src/task-view.ts:22-24`, `:56`, read). `writeScopeWarnings` lists in-progress tasks whose scopes
overlap on path components (`task-view.ts:12-14`, `:36-45`, read). Both are pure functions over the snapshot list.
They are (c) pure rules in this file's sense, though dsh does not expose them as a seam.

### Who writes, and ownership

There is one board per subagent tree. Its state lives in the root ("Lead") session's log as `team/task` events
(`TEAM/agent-team/src/journal.ts:63-64`, read). Any member creates tasks. The transitions and their authority are a
closed switch (`task-board.ts:142-221`, read).

| Action | Who | Precondition |
|---|---|---|
| `claim` | any member | pending, unowned or own, all blockers completed |
| `release`, `edit`, `set_dependencies`, `complete`, `reopen`, `delete` | owner or Lead | per action; delete refused while a live task depends on it |
| `reassign` | Lead only | target must be a `continuable` descendant (`task-board.ts:236-242`, read) |

`complete` needs only the owner or the Lead (`task-board.ts:182-186`, read). Nothing checks the work. A completed
task makes its dependents `ready` at once (`task-view.ts:22-24`, read). The guidance tells agents the workflow is
"list, get, claim with the current revision, perform the work, then complete"
(`TEAM/tool-agent-team/src/index.ts:31`, read).

### Races

Mutations for one Lead run through a per-root promise chain, `transact(rootId, operation)`
(`journal.ts:45-55`, read). A test fires two creates in parallel and expects `task-1` and `task-2`
(`TEAM/agent-team/tests/team.spec.ts:401-416`, read). On top of that, every update carries `expectedRevision`, and a
mismatch is `TEAM_TASK_STALE_REVISION` (`task-board.ts:129-134`, read). Two agents claiming the same task get one
success and one stale or already-claimed error.

The serializer is process-local memory (`journal.ts:16`, read). That holds because every in-process agent shares one
Cordis context (inferred from `SUB/subagent-spawn-in-process/src/index.ts:1-5`, read). It would not hold across
processes or machines (inferred).

Retries are not idempotent for creates. When the flush fails after the append, the caller gets
`TEAM_TASK_PERSISTENCE_UNCONFIRMED` with "read the task before retrying" (`journal.ts:63-75`, read). `createTask`
takes no key (`task-board.ts:56-83`, read). A blind retry of a create therefore makes a second task (inferred).
Updates are protected by the revision check, so a blind retry of an update fails stale instead of applying twice
(inferred from `task-board.ts:129-134`).

Board changes never wake anyone. "Task changes do not end wait_agent calls, add inbox messages, or start idle agents.
Use send_message when another agent needs to act on a task" (`TEAM/tool-agent-team/src/index.ts:33`, read;
`agent-team.md:28`, read).

### Write isolation

There is none. "The Team Lead and all teammates share the same working directory and filesystem. Edits are
immediately visible to every member ... Write-scope overlap is advisory, not a lock"
(`TEAM/tool-agent-team/src/index.ts:29`, read). The child's directory resolves from the parent's working directory
(`SUB/subagent/src/manager.ts:496-499`, read). The only worktree code in `packages/` is in an experimental UI package,
`experimental/client-ui-forge` (ran grep for "worktree").

### Against ARCH

ARCH has no task board object. The closest parts are mission targets with `needs` (`ARCH:190`, read), the `a.take
{target}` act (`ARCH:165`, read), the lease mechanism budgeted at 12 lines (`ARCH:282`, read), and the judge's
`needs_unmet` refusal (`ARCH:365`, read).

| Question | dsh team board | ARCH |
|---|---|---|
| Unit of work | free-text task created by any agent | mission target, declared by the operator, with paths and a metric |
| Dependencies | `blockedBy`, satisfied by self-reported `complete` | `needs`, checked by the judge before scoring |
| Ownership | `ownerId` on the snapshot, CAS on revision | `a.take` fact plus a lease mechanism keyed by (line, target) (`ARCH:385`) |
| Done means | the owner said so | a `judge.verdict scored(...)` with `landed` (`ARCH:162`, `:371`) |
| Concurrency control | in-memory promise chain plus CAS | one kernel writer under `flock`, keyed append-if-absent (`ARCH:148`, `:261`, `:323`) |
| Retry | read first, creates not keyed | same act key returns the stored fact (`ARCH:356-358`) |
| Write isolation | shared cwd, advisory scopes | per-seat working folder, per-seat git ref, path fold in the judge (`ARCH:245`, `:315`, `:367`) |

Principle **Separate Before Serializing Shared State** decides the write-isolation row. dsh keeps one shared
directory and adds advisory scopes and a warning. That is the "instructions and conventions are not concurrency
control" case the principle names. ARCH removes the shared write target first (own folder, own ref) and serializes
only the log. ARCH's choice is the one the principle asks for.

The `complete` row matters most for goal 2 (sound gate). In dsh a task becomes "done" by an agent's word, and that
label unblocks other work. That is the exact pattern the brief flags: a forged "accepted" label that spreads. ARCH
ties "done" to a judge verdict the agent cannot write (`ARCH:162`, read).

## 3. Messaging between agents

`send_message(agent, message)` is the one peer channel (`SUB/tool-subagent-control/src/index.ts:44-85`, read). The
tool resolves a name to a session id in the caller's tree, then calls `ctx.subagents.sendMessage`. The manager checks
that sender and target share a root and are not the same agent (`SUB/subagent/src/manager.ts:568-575`, read). It
delivers with `delivery: 'steer'`, so a working agent sees it at its next step and an idle agent starts a turn
(`manager.ts:576`, read; tool description at `tool-subagent-control/src/index.ts:47`, read).

The message is a user message prefixed `Agent <name> sent a message:` with a durable source
`{kind: 'agent-message', senderSessionId}` (`SUB/subagent/src/continuation-messages.ts:14-20`, `:64-76`, read). The
sender id comes from the calling agent object, not from model text (`tool-subagent-control/src/index.ts:75`, `:81`,
read). Runtime notices about a child ending use a different source kind, `subagent-settled`, so the transcript never
credits a child with words the runtime wrote (`continuation-messages.ts:22-39`, read).

There is no broadcast, no group address, and no rule that hides or delays a message. A grep for "broadcast" in the
subagent sources returned nothing (ran). Any member may message any other member of its tree (inferred from
`manager.ts:568-575`). The old Team mailbox is kept only so historical records decode; Team never delivers them
(`DSH/docs/subsystems/agent-team.md:26-28`, read).

External children cannot receive messages. "External executions stop permanently and cannot receive follow-ups"
(`tool-subagent-control/src/index.ts:128-130`, read).

### Against ARCH

| Question | dsh | ARCH |
|---|---|---|
| Address | one named agent in the tree | a seat, a group, or `all` (`ARCH:150`, read) |
| Sender identity | the live calling agent, in one process | `by` stamped from a verified HMAC token (`ARCH:146`, `:207`, read) |
| Visibility | everyone in the tree can reach everyone | `sees` hook per seat, `to` applied first (`ARCH:352`, read) |
| Timing | next step of the target, now | inbox heap per seat, delivered at a tick with a reason and ordinal (`ARCH:170`, `:348`, read) |
| Wake | an idle target always starts a turn | `wakes` hook composed by sight (`ARCH:348`, read) |
| Mid-turn | steer lands at the next step | PostToolUse hook calls `inbox` (`ARCH:351`, read) |

dsh's sender attribution and ARCH's `by` field follow the same rule. Principle **Boundary Discipline** explains why
both work. Identity is set where the call enters (the tool's `exec.agent`, the door's token check) and trusted inside.
dsh can skip a token because all senders live in one process. ARCH needs the token because seats run in other boxes.

What dsh lacks for swarmory's research goal is the middle row set. There is no seam where a researcher can change
who sees what, or when. In swarmory that seam is the whole of `sees` and `wakes` (`ARCH:202`, read). In dsh a
researcher would have to wrap `sendMessage` inside the 1,385-line manager or replace the `send_message` tool (inferred).

## 4. Claude Code, Codex and ACP as subagents

All three are (d) backends behind `SubagentProvider.start`, each shipped as an (a) plugin. All three run one task and
end. None can be resumed or messaged.

| | Claude Code | Codex | ACP |
|---|---|---|---|
| Protocol | official `@anthropic-ai/claude-agent-sdk` `query()` in the harness process; the SDK's spawn hook places the real CLI under dsh's subprocess owner (`SUB/subagent-claude-code/src/run.ts:10-17`, `:370-375`, read) | `codex app-server --stdio`, JSON-RPC: `initialize`, `thread/start {cwd, ephemeral: true}`, one turn (`SUB/subagent-codex/src/run.ts:132-137`, read; `SUB/subagent-codex/README.md:110`, read) | ACP over stdio: `initialize`, `newSession`, one prompt (`SUB/subagent-acp/README.md:93`, read) |
| Turns | one query, `persistSession: false` (`run.ts:330`, read) | one ephemeral thread, one turn (`README.md:95`, read) | one task (`README.md:93`, read) |
| Follow-up or resume | none (`SUB/subagent-claude-code/README.md:97`, read) | none (`SUB/subagent-codex/README.md:167`, read) | none (`SUB/subagent-acp/README.md:93`, read) |
| Identity | native login and settings; `settingSources` omitted so host user, project and local settings apply (`SUB/subagent-claude-code/README.md:56`, `:172`, read) | native `HOME` and `CODEX_HOME` (`SUB/subagent-codex/README.md:96`, read) | the ACP agent's own |
| Env | parent env with credential-shaped names scrubbed, then explicit `env` (`run.ts:329`, read; `DSH/packages/subprocess/subprocess/README.md:80`, read) | same scrub (`SUB/subagent-codex/README.md:54`, read) | same seam (inferred) |
| Permission | `permissionMode` default `dontAsk`; `canUseTool` always denies; `AskUserQuestion` disallowed; `bypassPermissions` only by explicit config (`run.ts:44-56`, `:330-349`, read) | `never` (sandbox omitted), `approve-for-me` (`workspace-write`, auto review), or explicit `danger-full-access` (`SUB/subagent-codex/README.md:50-52`, read) | `reject` by default, or `allow` first option (`SUB/subagent-acp/README.md:41`, read) |
| OS sandbox | none added by the provider (inferred from `run.ts:317-377`, read) | Codex's own sandbox when the mode sets one | none added |
| Working dir | parent's working directory (`SUB/subagent/src/manager.ts:496-499`, read) | same | same |
| What comes back | final text only; reasoning, tools, usage, stderr and diffs stay out of the parent (`SUB/subagent-claude-code/README.md:152`, `:175`, read) | selected answer text only (`SUB/subagent-codex/README.md:150`, read) | final text and stop reason |

Two consequences follow.

First, an external child cannot join the team board. `reassign` needs a `continuable` descendant
(`TEAM/agent-team/src/task-board.ts:239`, read), and external runs are cataloged as mode `external`
(`SUB/subagent/src/catalog.ts:39-42`, read). The child also runs its own harness, so it has no `team_task_*` tools
(inferred). In dsh, only dsh's own in-process agents (spawn or fork providers) are teammates. Claude Code and Codex
are leaf workers that take one prompt and return text.

Second, there is no cost record for external children. Usage is deliberately kept out of the parent session
(`SUB/subagent-claude-code/README.md:152`, read). A grep for usage fields in the subagent result types found only a
comment about empty usage-only messages (`SUB/subagent/src/types.ts:272`, ran).

### Against ARCH

ARCH drives the harness from a worker in a seat box that blocks in `next`, runs one headless session that resumes the
seat's conversation, and calls `inbox` mid-turn (`ARCH:277`, `:347-355`, read). Model calls go through a gateway that
holds the login and reports usage to the meter (`ARCH:270`, `:316-318`, read). The seat box holds no key and runs
under `sandbox-exec` or a Modal sandbox (`ARCH:272`, `:296`, `:306-308`, read).

| Need in ARCH | dsh provider |
|---|---|
| Resume the same conversation every turn | not offered; one query per run |
| Mid-turn delivery | not offered; no input after start |
| No credential in the seat | the child uses the host's native login directly |
| Every model call metered | usage dropped |
| Seat confined to its folder | shared parent directory, no OS sandbox added |

Three details are worth copying into swarmory's Claude Code driver, each a small change, not a plugin system:
disallow `AskUserQuestion`, answer every permission callback with a fixed deny or allow and log it as a diagnostic,
and set `persistSession` to match the resume policy (`run.ts:330-349`, read). The Codex `app-server` JSON-RPC wire is a
documented alternative to `codex exec`, pinned to one version with regenerated schema evidence
(`SUB/subagent-codex/README.md:171`, `:186`, read). It is 711 lines (`SUB/subagent-codex/src/wire.ts`, ran).

## 5. Workflow, goal, jobs, schedule, plan, todo

| Package | What it is | Shared across agents | Evidence |
|---|---|---|---|
| workflow | a model-written script with `agent(prompt, {label, phase, schema, provider, model})` and `parallel(thunks)` in a sandboxed Node runtime, with a concurrency slot queue | no; one script, its children | `DSH/packages/workflow/workflow-ptc/src/runtime.ts:78-79`, `:140`, `:253`, read |
| goal | one durable objective per session; `goal-round-driver` re-prompts in rounds up to `maxGoalRounds` | no | `DSH/packages/goal/README.md` summary, read; `goal/goal-round-driver/src/prompt.ts:15-24`, read |
| jobs | background work owned by one session; "one agent never sees another's work" | no | `DSH/packages/jobs/README.md` summary, read |
| schedule | RFC 5545 recurring tasks delivered as follow-up messages | no | `DSH/packages/schedule/README.md` summary, read |
| plan | plan mode, guidance only, every tool stays available | no | `DSH/packages/plan/README.md` summary, read |
| todo | whole-list replace, only the owning session writes | no | `DSH/packages/todo/tool-todo/README.md` summary, read; `tool-todo/src/index.ts:200`, read |

The goal driver tells the model to "gather evidence that the whole objective is achieved ... and mark it complete"
(`goal/goal-round-driver/src/prompt.ts:20-22`, read). The model marks it complete through `update_goal`
(`DSH/packages/goal/tool-goal/src/index.ts:119`, `:295-296`, read). Completion is self-declared, as on the team
board.

`workflow` with `provider: 'claude-code'` and `parallel` could start k Claude Code runs on one prompt (inferred from
`runtime.ts:253`). That looks like best-of-k. It is not one. All k runs share one working directory (section 4). Nothing
scores them. Nothing records spend.

## 6. Judge, gate, scoring, run, replicate, condition

None of these exist in the packages read. A grep for `score|verdict|replicate|holdout|judge|grader|best-of` across the
`src/` trees of team, subagent, workflow, goal, jobs, schedule, plan and todo returned one hit, a code comment about a
"commit verdict" for structured output (`SUB/subagent/src/structured.ts:128`, ran). Nothing in these trees hashes a
configuration into a condition id (ran, same grep scope, no "condition" concept found in the files read; inferred
for the rest of the repo, which I did not search).

The nearest things are these. A goal has a round cap (`prompt.ts:16-17`, read). A workflow returns `agentsStarted`
and a stop reason (`runtime.ts:102`, `:109`, read). Session logs replay into projections, which gives restart and
audit of state (`DSH/docs/subsystems/agent-team.md:115-117`, read; `TEAM/agent-team/tests/persistence.spec.ts:139`,
read).

ARCH sections 3 and 6 are mostly these missing things: `judge.*` facts (`ARCH:162`), `Verdict` and `Sealed`
(`ARCH:183-186`), `Condition` (`ARCH:222-224`), `Experiment` and `Row` (`ARCH:226-237`), flows 6.3 and 6.6
(`ARCH:360-411`), all read.

## 7. What this means for "everything is a plugin"

Principle **Model the Domain** frames the answer. dsh's domain is one person's coding session that sometimes delegates.
Its structures fit that domain: a tree rooted at the user's session, a board in the root's log, point-to-point steer,
one-shot leaf workers in the user's directory with the user's login. swarmory's domain is a controlled experiment on a
team. Its structures are a keyed fact log, a door with tokens, per-seat sight, a judge outside the agents' reach, and a
hashed condition. The dsh multi-agent packages do not contain the parts swarmory's goals 1 and 2 depend on.

On the four meanings.

| Meaning | Fit for swarmory, from this slice |
|---|---|
| (a) Cordis service plugin for board, messaging, git, agents | Poor. dsh's team board shows what (a) yields: a service anyone in the process can call, state in memory plus a session log, concurrency by in-process promise chain. swarmory's seats are other processes and other machines (`ARCH:296`), so the guarantees must come from the door and the log, not from a shared context. Making the board or the judge an (a) plugin would let a design swap the thing two arms must share to be comparable (`ARCH:250-252`, read). |
| (b) pi-style extension | Not used by these packages. |
| (c) pure rule | dsh has good candidates but does not expose them: `taskReady`, scope overlap, the graph check (`task-view.ts`, `task-graph.ts`, read). ARCH already makes this the researcher seam (`sees`, `wakes`, `refuse`, `emit`). A lease or readiness mechanism in swarmory can borrow dsh's readiness and overlap rules as `refuse` or `emit` rules in a few lines (inferred). |
| (d) swappable backend | Strong match. dsh's `SubagentProvider` with one `start` and a capability record is the same shape as ARCH's harness drivers and Box seam (`ARCH:265`, `:276`, read). This is where swarmory should look like dsh. |

The short version for the owner. dsh's multi-agent layer is an (a) plugin tree around a single-user session, and its
team features trust agents' own reports. Swarmory already chose (c) rules for mechanisms and (d) seams for harnesses
and boxes, with a fixed kernel for log, door, sight, judge and meter. This slice of dsh supports that choice. It
supports neither turning the board, the messaging or the judge into swappable (a) plugins, nor using dsh as
swarmory's runtime.

## Principles applied

- **Separate Before Serializing Shared State.** It decided the write-isolation comparison in section 2. dsh shares one
  directory and relies on advisory scopes, and ARCH gives each seat its own folder and ref.
- **Boundary Discipline.** It explained in section 3 why both systems stamp the sender where a call enters, and why
  ARCH needs a token where dsh does not.
- **Model the Domain.** It set the frame for section 7. Each system's structures fit its own domain, and the dsh
  structures lack swarmory's judge, condition and sight.

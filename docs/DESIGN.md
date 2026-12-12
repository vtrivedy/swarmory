# Swarmory runtime

A caller gives a team a goal, a workspace and limits. Agents decide how to divide the work. They can send a message, reserve an issue, push a candidate, review it or ask for a check. The caller evaluates the result and can change the team or stop it. There is no plan file, required role, task graph compiler or planning turn.

The useful contract is **what the system can prove after a retry, a restart or a replay**. An issue claim returns the issue that changed hands. A land request returns the commit it proposed. Its outcome records the tip actually published. A clean shutdown describes execution. The caller still has to check whether that tip meets the goal.

See the [architecture diagram](ARCHITECTURE.html), [MCP protocol and examples](cli-and-mcp.md) and [extension contract](extensions.md).

## Where decisions live

| Decision | Owner | Evidence |
| --- | --- | --- |
| Which run started? | [RunOptions and run](../swarmory/run.py) | Allocated ID, directory, config, authenticated readiness and child exit |
| Which worker should run? | [Runtime](../swarmory/core/runtime.py) records the desired session. [AsyncLauncher](../swarmory/launcher.py) reconciles it. | Boot, operator actions, `sys.worker_exit`, session-fenced tokens |
| Who owns a piece of work? | [Issues](../swarmory/extensions/issues.py) for that team | Action `result` with an ID, assignee and lease deadline |
| Who sees a change and who should work? | [ExtensionHost](../swarmory/core/extensions.py) and [EventLog](../swarmory/core/event_log.py) | Visibility topics, wake targets and batch boundaries stored with the event |
| What became accepted work? | [Workspace](../swarmory/workspace.py) | `git.landed` with the proposed commit, old tip and published tip, or `git.conflict` |
| Can a model call start? | [Budgets](../swarmory/core/budgets.py) | Reservation for an authenticated agent, session and turn, then a charge, release or expiry |
| How did the run finish? | Runtime after services drain | `sys.worker_exit` and `sys.end` with the stop reason, accounting and service errors |

The [CLI](../swarmory/cli.py), [operator MCP server](../swarmory/mcp.py) and [Harbor adapter](../swarmory/harbor_agent.py) share the launch inputs. A worker gets a [separate MCP server](../swarmory/agent_mcp.py) backed by the same agent-scoped HTTP client as shell commands. The viewer, research tools and MCP Events read the existing history. There is one SQLite writer per run.

## One command, one durable decision

1. Authenticate the session. Validate the verb, fields, recipients and permissions against the caller's action catalog. A retry with the same actor, kind, key and payload returns the original event. Reusing the key for a different payload is a conflict.
2. Under the runtime lock, resolve state-dependent choices once. Keep the request body intact for retry identity. Persist the server's decision in the reserved result field and expose it as `event.result`. For instance, `issues.claim_next` records which ready issue won and when the lease expires.
3. In one SQLite transaction, append the candidate, derive depth-one follow-ups and record visibility, wake targets and the root sequence. Both `react` and `route_event` see the **prior** projection. If either fails, the transaction rolls back and the board is unchanged.
4. Fold the committed batch in sequence with `apply_event`. A failed fold fences the runtime so a partly updated board cannot serve more actions. Correct the fold and rebuild from history. Only committed batches wake readers and reach asynchronous services.

An event's `seq` is its identity within a run. `on` links a reply or later outcome to the request. A batch root identifies writes committed together. A fork includes the whole batch containing its requested cut. It can legitimately end before a later asynchronous outcome.

## Work, attention and recovery

- Team-scoped visibility and the decision to wake are separate. An issue claim receipt stays readable without scheduling a second turn. A review request can wake eligible peers. A stale request can be vetoed at delivery after a peer has already replied.
- The board orders ready work, enforces dependencies and grants leases. Eligibility uses the decision timestamp. The clock clears expired leases in the projection and emits at most one expiration notice per affected team. Removing a worker releases its claims. Old notices have no authority to erase a new lease.
- An MCP subscription only reads. The worker inbox and the harness handle acknowledgment. The coordinator saves the cursor of a **successful** turn. A replacement process starts from that cursor, so uncommitted messages may be delivered again. Side effects need stable action keys.
- Each session has one reconciliation path. Restart invalidates older tokens. Retryable exits advance the session and consume the supervisor's retry allowance. A failed worker remains visible in the final report even when a peer finished normally. The local sandbox cleans up the process group before reaping its leader. Each Harbor session owns one deletion task, which the supervisor awaits on shutdown.
- The launch process publishes owner-only `live.json` atomically. The operator MCP server owns its children by default and asks them to stop on disconnect. A detached child has an explicit wall-time limit and can be controlled from a later connection.

## Git is the publication boundary

Each writer pushes to its own ref. Review records evidence for a full commit from the same team. A `git.land` action pins the proposed commit and target branch before any asynchronous work begins. Live verification can propose a higher-scoring commit through the same path.

Workspace prepares a candidate against the current branch, checks the resulting tree, rechecks policy at publication and compares the previous tip before advancing the ref. If the target moved it must reconsider the merge. If recording the land fails, Workspace tries to restore the previous ref. A process kill can interrupt this compensation. Diff and apply therefore pin the most recent recorded tip. Reopening a run for writing and forking both rebuild private Git refs from the same projection before processing pending requests. This assumes the run's Git objects are still intact. Only modify the run store through Workspace.

`git.push`, `review.submit` and `verify.score` each describe different evidence. For acceptance, match `git.landed.on` to the proposal and inspect the resulting tip. An experiment reset uses a separate `git.reset` event and is unavailable with publication gates. Private grading can report a last push when the team has no accepted work. That fallback is labeled and does not advance a branch. Workdir sync defaults to accepted work. The Harbor adapter opts into a fallback for unlanded trials.

## Admission and shutdown

The proxy authenticates via a meter hold before signing a provider request. The hold supplies current worker identity and harness count. The proxy caches run-level pricing and limits. It never needs a copy of private worker prompts. Local runs call the meter in process. A split proxy uses the same four operations over authenticated HTTP. The remote coordinator gets available route names and modes for live additions.

Reservations guard estimated cost at agent, team and run scope. A blocked worker keeps the pending instruction and turn number. It rechecks admission after a release, expiry or limit change and includes any new messages when it retries. The actual charge can exceed the estimate. The report distinguishes overruns, unpriced usage, incomplete responses, unsettled calls and estimated subscription usage. A late response is counted once and cannot grant credit to a different session or turn.

Stopping closes admission first. The coordinator drains accepted work, runs service shutdown in reverse startup order, then writes `sys.end`. Check `finalized`, `end_reason`, worker outcomes and the accepted artifact separately. A killed coordinator without a terminal event is an interrupted run. Read-only replay never starts workers or runs grading. Loading third-party extension code for replay requires explicit trust.

## Compatibility and tests

- Use `await rt.flush_commits()` to wait for accepted work, including work scheduled by earlier commits. This replaces the `drain()` methods on Workspace and Verify. A caller may stop waiting without cancelling accepted work.
- New writes keep decision results and routing metadata. JSONL export and reimport preserve them. Older history cannot recover details it never captured. Keep original logs for comparisons.
- Custom extensions that read mutated state in `react` or `route_event` should instead use the prior state and the candidate's `result`. Only `apply_event` mutates the projection. A reaction must explicitly request `stop_run = true` to stop the run.
- [Decision and replay tests](../tests/test_decisions.py), [supervision tests](../tests/test_supervision.py), [meter tests](../tests/test_meter.py), [workspace tests](../tests/test_extensions.py), [MCP lifecycle](../tests/test_mcp_launch.py) and [event protocol tests](../tests/test_mcp_events.py) exercise these boundaries.

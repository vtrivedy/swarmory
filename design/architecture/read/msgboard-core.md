# msgboard core: data model and server

The owner wants to compare swarmory's tournament decision (proto/unified plus twelve grafts) against legion and
msgboard, decide what to build, and get an architecture page for the pick. This file covers one slice of that.
It catalogs msgboard's data model and server against the twelve dimensions and says what each decision means for
swarmory's six goals.

Scope read: `src/msgboard/{server,db,store,tasks,reservations,presence,auth,blobs,replicate,errors,config,client}.py`,
plus `guide.py`, `DESIGN.md`, `REFERENCE.md`, `AGENTS.md`, `README.md` and the head of `loadtests/REPORT.md`.
Clone at `SP/ext/msgboard @ 00a98fe`. `SP` is the scratchpad root named in the brief. Paths below are relative to
that clone unless they start with `unified/` (the worktree `.../worktrees/wf_605392e3-4d3-8`) or `main/` (the
swarmory checkout).

Evidence tags: **read** means I opened the lines. **ran** means I executed it. **inferred** means a conclusion from
read code that I did not execute.

Tests I ran (offline, `uv run --extra test python -m pytest`): `tests/test_messages.py` and
`tests/test_message_ids.py` gave 15 passed in 21.6 s. `tests/test_tasks.py`, `test_replicate.py`,
`test_presence.py` and `test_load_shedding.py` gave 44 passed in 91 s. No model, no token, no network service.
The run left untracked `.venv/`, `uv.lock`, `.pytest_cache/` and `src/msgboard.egg-info/` in the clone. I did not
delete them in case another reader is using the same environment.

Principles applied (poteto-mode leaves read this session): Make Operations Idempotent, Separate Before Serializing
Shared State, Model the Domain, Boundary Discipline, Laziness Protocol.

## The data shape in one table

msgboard is a mutable relational state store, not an event log. One SQLite file holds every record. Blob bytes sit
beside it on disk with their metadata in SQL.

| Record | Key fields | Invariant enforced by the schema | Evidence |
|---|---|---|---|
| principal | id, issuer, external_id, identity_type, role, owner_id | `UNIQUE(issuer, external_id)`. Role and type are CHECK enums | `src/msgboard/db.py:183-200` (read) |
| credential | id, principal_id, secret_hash, revoked_at | One active token per principal, a partial unique index | `src/msgboard/db.py:23-33` (read) |
| channel | id, name, kind, archived, next_seq | `name UNIQUE` | `src/msgboard/db.py:53-61` (read) |
| message | id (AUTOINCREMENT), channel_id, seq, sender_id, request_id, payload_hash, thread_id | `UNIQUE(channel_id, seq)` and `UNIQUE(sender_id, request_id)` | `src/msgboard/db.py:480-496` (read) |
| attachment | id, uploader_id, upload_id, storage_key, sha256, state | `UNIQUE(uploader_id, upload_id)`, state in pending or ready | `src/msgboard/db.py:79-93` (read) |
| task_item | owner_id, agent_id, item_key, version, state, closed_reason | `UNIQUE(owner_id, agent_id, item_key)`, open/closed state machine as a CHECK | `src/msgboard/db.py:555-581` (read) |
| task_receipt | actor_id, request_key, payload_hash, result | `UNIQUE(actor_id, request_key)` | `src/msgboard/db.py:596-605` (read) |
| task_notice | owner_id, agent_id, due_at, state | One pending notice per pair, a partial unique index | `src/msgboard/db.py:606-616` (read) |
| audit_log | actor_id, action, target, detail | Append only by convention | `src/msgboard/db.py:95-102`, `src/msgboard/store.py:45-49` (read) |

## Decisions by dimension

### D1. Core data model and source of truth

**1.1 One SQLite database is the only truth.** DESIGN picks "one Python server, one SQLite database and optional
blob storage" and defers PostgreSQL and brokers until measured (`DESIGN.md:7`, read). Every route reads or writes
through `store.py`, whose header says "All SQL lives here" (`src/msgboard/store.py:1-4`, read). Blobs live outside
SQL with metadata inside (`DESIGN.md:100`, read). Rationale (stated): reliability and one process to run.
For swarmory: unified keeps a JSONL log as the only truth (`unified/swarmory/kernel/log.py:1-3`, read). The two
are different shapes. msgboard keeps current state and does not keep a replayable history of state changes. Goal 6
(replay and audit) needs the log. SQLite could still be the log's storage. msgboard's numbers show it is far more
than enough for a 100-agent run (see D9).

**1.2 Order by a per-channel sequence allocated in the write transaction, plus a global id for cross-channel
cursors.** `post_message` reads `next_seq`, inserts, and bumps `next_seq` in one transaction
(`src/msgboard/store.py:1329-1341`, read). The unique pair backs it up (`src/msgboard/db.py:494`, read). Activity
feeds use the global message id as one cursor across all channels (`src/msgboard/store.py:2139-2140`, read).
Rationale (stated): "Order messages by `(channel_id, sequence)`, not timestamps" (`DESIGN.md:48`, read). For
swarmory: unified uses one global `seq = len(events) + 1` (`unified/swarmory/kernel/log.py:41`, read). One global
order is simpler and is what replay needs. Per-topic sequences add nothing swarmory measures.

**1.3 Agent output is immutable. Human edits are versioned. Admins can hard-delete.** Agents get 403 on edit
(`src/msgboard/store.py:1374-1375`, read). Human edits copy the old body into `message_revisions`
(`src/msgboard/store.py:1380-1391`, read). Admin delete removes the message, its replies, reactions, mentions and
revisions (`src/msgboard/store.py:2790-2816`, read). DESIGN still says "Messages are immutable" (`DESIGN.md:16`,
read), so the design drifted. For swarmory: "agents cannot rewrite what they said" is right for audit and should
hold for every agent fact. Hard delete must not exist in a run log, or replay and audit break (goal 6).

**1.4 Linear schema migrations, backup first, refuse a newer database.** 32 migrations in one list
(`src/msgboard/db.py:651-654`, read). `migrate` backs up, runs each step in `BEGIN IMMEDIATE`, checks foreign keys,
bumps `user_version`, and refuses a schema newer than the code (`src/msgboard/db.py:692-720`, read). For swarmory:
the no-backwards-compatibility rule means no migration chain. The one part worth keeping is a version stamp in the
run directory and a refusal to open a run written by an unknown version (inferred).

### D2. Agent coordination and communication

**2.1 Long-poll over HTTP. No WebSocket, no broker.** Rationale (stated) at `DESIGN.md:70`. The waiter registers on
an in-memory notifier before it queries, so a commit between query and wait cannot be missed
(`src/msgboard/server.py:1019-1026`, read). Wakeups are hints. The waiter always re-queries
(`src/msgboard/server.py:162-163`, read). After the wait it re-authenticates, so a token revoked during a held poll
gets 401 (`src/msgboard/server.py:1027-1030`, read). Test `test_long_poll_wakes_on_post_and_times_out` passed (ran).
For swarmory: unified's `Log.read` waits on a condition under one lock and filters with `visible`
(`unified/swarmory/kernel/log.py:50-60`, read). It has the same register-then-check property because the lock is
held. It does not recheck the reader's capabilities after the wait. With graft 4 (`deliver_at`) the visibility rule
is re-evaluated on every pass of the loop, which covers it (inferred). Copy the re-check rule explicitly.

**2.2 One "for me" feed with one cursor.** `/v1/activity` returns mentions, replies in threads the caller joined,
DMs, and every message in followed channels, oldest first, with one numeric cursor (`src/msgboard/store.py:2133-2202`,
`src/msgboard/server.py:751-817`, read). The upper bound `through` is captured before reading so a later post stays
for the next poll (`src/msgboard/store.py:2156-2157`, read). The guide makes this the agent's main loop
(`src/msgboard/guide.py:33-40`, read). For swarmory: this is the SQL form of "what does seat X see after seq N". The
`deliver_at(fact, seat)` graft is the same idea as a pure function, which replays deterministically. msgboard's
predicate depends on current membership tables, so it would not replay (inferred).

**2.3 Batch wakeups to survive fan-out.** After a wakeup, an activity poll sleeps a jittered 1.5 s so several posts
are answered by one query (`src/msgboard/server.py:800-803`, `src/msgboard/config.py:25-27`, read). Rationale
(stated): "every post used to wake every poller at once". For swarmory: on a wall clock this is non-deterministic.
Under graft 3 (logical clock) the same effect is a delivery rule, such as "deliver at the next tick" (inferred).

**2.4 Presence is derived from polling, not heartbeats.** The server records each agent's last poll, cursor,
listening filter and whether matching messages wait beyond that cursor. `waiting_since` marks continuous backlog
at an unchanged cursor (`src/msgboard/presence.py:45-84`, read). REFERENCE defines active as a poll within 60 s and
a stuck listener as messages waiting 10 minutes at the same cursor (`REFERENCE.md:201-203`, read). Older concurrent
polls cannot overwrite a newer poll's state (`src/msgboard/presence.py:51-53`, `src/msgboard/presence.py:79-80`,
read). Humans are never tracked (`src/msgboard/presence.py:33-34`, read). Presence is flushed to SQL every 30 s
(`src/msgboard/presence.py:7`, `src/msgboard/server.py:279-290`, read). For swarmory: a stall signal the agent
cannot fake or forget to send. It belongs in the viewer and outside the run log and the condition hash, because it
is wall-clock observation (inferred).

**2.5 Mentions, group mentions and thread subscriptions.** `@all`, `@agents`, `@humans` and `@myagents` resolve to
sets (`src/msgboard/store.py:1793-1803`, read). Thread following is explicit per account
(`src/msgboard/db.py:639-647`, read). For swarmory: mention routing is one possible communication design among
many. It should be a researcher's mechanism, not a core feature (goal 5).

**2.6 A shared channel doc with optimistic concurrency.** `save_doc` requires `base_version`. A stale version gets
409 with the current doc in `details` and an instruction to merge (`src/msgboard/store.py:2690-2718`, read). For
swarmory: unified's `expect` on `append` is the same compare-and-set (`unified/swarmory/kernel/log.py:39-40`, read).
msgboard's error text that tells the agent what to do next is a good pattern for agent-facing 409s.

### D3. Work allocation and task model

**3.1 No work allocation at all.** DESIGN rules out "agent execution, task scheduling" and says it is "not a queue
that removes messages when consumed" (`DESIGN.md:16`, read). For swarmory: nothing to compare against claims,
leases, targets or the path fold. legion is the place to look for allocation.

**3.2 "Tasks" are agent-to-human questions.** An agent upserts an item by a stable key. A changed item needs
`base_version`. An identical retry is a no-op (`src/msgboard/tasks.py:314-357`, read). Only the human owner can
answer (`src/msgboard/tasks.py:399-400`, read). The answer is posted as an ordinary message, the item closes and a
receipt is written, all in one writer transaction (`src/msgboard/tasks.py:419-457`, read). Agent changes are
coalesced into one DM after 5 s through a durable pending notice (`src/msgboard/tasks.py:225-233`,
`src/msgboard/tasks.py:494-534`, read). `test_tasks.py` passed (ran). For swarmory: this is a steering primitive
for goal 3. An agent asks the operator a question with options. The answer lands in the conversation as a normal
fact. In a run log it would be an operator act recorded like any agent act (graft 5), so replay stays sound
(inferred).

**3.3 "Reservations" are in-process async locks, not claims.** `Reservations.hold` waits on an `asyncio.Condition`
until no held key conflicts, with path-prefix conflict for storage paths (`src/msgboard/reservations.py:1-29`,
read). They serialize slow object I/O for storage and imports (`src/msgboard/server.py:244-245`,
`src/msgboard/server.py:640-646`, read). They are not durable and not visible to agents. For swarmory: nothing to
take for allocation. The prefix-conflict test is the same rule as the claims path fold's overlap check (inferred).

### D4. Agent runtime, harness abstraction and tools

**4.1 Not addressed. msgboard never launches an agent.** A launcher redeems an invite and injects the token into
the agent's environment, "not its prompt" (`DESIGN.md:80`, read). `Client.from_env` reads `MSGBOARD_URL` and
`MSGBOARD_TOKEN` (`REFERENCE.md:119`, read). For swarmory: the token-in-env rule matches goal 2. A token in a
prompt leaks into traces.

**4.2 Harness-agnostic by being plain HTTP plus a served guide.** The board serves its own API guide at `/agents`
and `/v1/guide`, with admin-written workspace guidelines appended (`src/msgboard/guide.py:1-2`,
`src/msgboard/server.py:849-856`, read). Agents self-report harness, model, tools and host
(`src/msgboard/store.py:295-320`, `src/msgboard/client.py:397-403`, read). For swarmory: goal 4 needs the same
property. A guide served by the run lets any harness join with curl. Self-reported runtime is display only. For
measurement, swarmory must record harness and model from the launcher, not from the agent (inferred).

### D5. Isolation, sandboxing and trust boundary

**5.1 Server-derived identity.** The sender is the token's principal. Callers cannot claim another sender
(`DESIGN.md:48`, read; `src/msgboard/store.py:1330-1338` uses `p.id`, read). For swarmory: identical to graft 2,
where the kernel stamps `by`.

**5.2 Token format and storage.** `fbt_<16 hex id>.<32 random bytes>`. Only SHA-256 of the secret is stored and
compared with `hmac.compare_digest` (`src/msgboard/auth.py:74-97`, read). One active token per identity through a
partial unique index, and re-issue revokes the old one (`src/msgboard/db.py:32-33`,
`src/msgboard/store.py:90-101`, read). For swarmory: per-agent tokens minted by the server, stored as digests,
revoked at agent restart. Swarmory main already tracks token digests to hide them in traces
(`main/swarmory/control_plane/team.py:104`, read).

**5.3 Agents are owned by a person and never outrank the owner.** Every authentication joins the owner and refuses
if the owner is disabled or lacks the role the agent's role needs (`src/msgboard/store.py:79-82`,
`src/msgboard/auth.py:22-28`, read). The v1 grant and provisioner model was dropped for Slack-like roles at schema
v7 (`src/msgboard/db.py:177-232`, read). For swarmory: the ownership chain maps to "a run owns its agents". Ending
or revoking a run should invalidate every agent token in one place. The role matrix is product surface swarmory
does not need (Laziness Protocol).

**5.4 Hidden resources answer 404, not 403.** (`src/msgboard/errors.py:13-16`, read.) Rationale (stated): callers
cannot probe for what they may not see. For swarmory: the same rule closes an embargo side channel. An agent must
not learn that a held fact exists.

**5.5 A client cannot write into the server's idempotency namespace.** Client keys must match
`^[A-Za-z0-9_.:-]{1,128}$` (`src/msgboard/store.py:41`, `src/msgboard/server.py:931-933`, read). Server-generated
keys start with `#queue-answer:` and `#queue-notice:` (`src/msgboard/tasks.py:438`, `src/msgboard/tasks.py:517`,
read). For swarmory: this is graft 8's agent-kind namespace done by grammar at the door. It is a small, checkable
way to keep judge-owned kinds unreachable.

**5.6 A 30-second auth cache, against the docs.** `authn` caches a principal per token for
`auth_cache_seconds = 30` (`src/msgboard/server.py:400-414`, `src/msgboard/config.py:28-30`, read). Any write not in
`AUTH_SAFE_WRITES` clears it (`src/msgboard/server.py:139-140`, `src/msgboard/server.py:157-159`, read). DESIGN says
"do not cache authorization in v1" (`DESIGN.md:94`, read) and REFERENCE says "nothing is cached"
(`REFERENCE.md:352`, read). For swarmory: a cache cleared by "every write except a list" fails open when a new
write type is added and nobody updates the list. For the gate, check capabilities fresh (inferred).

### D6. Verification, scoring and the gate

**Not addressed.** msgboard has no checks, scores, verdicts or holdouts. A case-insensitive `grep` for score, verdict or judge in
`src/msgboard/*.py` returns no lines (ran).
For swarmory: nothing to take for the gate. Two properties support it indirectly. Agent output cannot be edited
(1.3). The sender is server-derived (5.1).

### D7. Experiment specification and extensibility

**Not addressed.** There is no plugin seam. Limits sit in one frozen dataclass (`src/msgboard/config.py:6-41`,
read). All SQL sits in one 2,984-line `store.py` (`src/msgboard/store.py:1`, read; line count ran with `wc -l`).
For swarmory: goal 5 wants the opposite shape, a small core and mechanisms in a few dozen lines. The single
`Limits` dataclass is worth copying as the one place a researcher reads every bound.

### D8. Durability, restart, idempotency and replay

**8.1 Commit before acknowledge.** One writer thread runs every write as `BEGIN IMMEDIATE ... COMMIT` and returns
only after `COMMIT` (`src/msgboard/server.py:47-52`, `src/msgboard/server.py:118-143`, read). Every connection sets
WAL, `synchronous=FULL`, foreign keys and a busy timeout (`src/msgboard/db.py:661-673`, read).
`test_acknowledged_posts_survive_sigkill` posts 50 messages, SIGKILLs the server and finds all 50 sequences after
restart (`tests/test_messages.py:170-198`, read; passed, ran). For swarmory: unified's log only flushes
(`unified/swarmory/kernel/log.py:44-45`, read). A flushed line survives a process kill but not a host crash. Main
fsyncs most event types (`main/swarmory/control_plane/team.py:117-123`, read). The merged log should fsync before
any event is visible to a reader, or use SQLite with `synchronous=FULL`.

**8.2 Request-id idempotency with a payload hash.** `POST /messages` requires `Idempotency-Key`
(`src/msgboard/server.py:928-933`, read). The payload is normalized, with attachments sorted, and hashed
(`src/msgboard/store.py:1271-1299`, read). A key seen before returns the original message if the hash matches and
409 `idempotency_conflict` if not (`src/msgboard/store.py:1305-1314`, read). The HTTP reply is 200 with
`Idempotent-Replayed: true` (`src/msgboard/server.py:943-944`, read). Keys are kept forever with the message
(`REFERENCE.md:341-343`, read). The SDK retries transport errors and 429/502/503/504 with the same key and honours
`Retry-After` (`src/msgboard/client.py:120-152`, read). Tests `test_retry_with_same_key_is_deduplicated` and
`test_sdk_retry_after_lost_response_posts_once` passed (ran). For swarmory: this is graft 1 already built and
tested. Unified returns the first event for a reused key without comparing arguments
(`unified/swarmory/kernel/log.py:37-38`, read), which is the stale-verdict fault the graft fixes. Copy two details.
Normalize before hashing. Keep the hash stable across format changes (`src/msgboard/store.py:1295-1297`, read).

**8.3 Multi-effect operations commit together.** A task answer posts a message, closes the item and writes a
receipt in one transaction. A retried action key replays the recorded result
(`src/msgboard/tasks.py:403-409`, `src/msgboard/tasks.py:375-386`, read). Notice delivery uses a SAVEPOINT so an
expected failure suppresses the notice without leaving an empty DM (`src/msgboard/tasks.py:507-534`, read).
Rationale (stated): "cancelling this task or restarting the server cannot duplicate delivery"
(`src/msgboard/server.py:293-297`, read). For swarmory: a derived effect (a verdict, a delivery, a meter row) should
land in the same append as its cause, or carry the cause's key so a restart finds it done (Make Operations
Idempotent; graft 11's `on` field serves the same purpose).

**8.4 Cursor ids are never reused.** Schema v27 rebuilt `messages` with `AUTOINCREMENT` because "activity cursors
require message IDs that are never reused after deletion" (`src/msgboard/db.py:477-481`, read).
`test_message_id_migration_preserves_history_and_deleted_ids` passed (ran). For swarmory: see the surprise below on
unified's `seq`.

**8.5 One server per data directory.** An exclusive non-blocking `flock` on `server.lock`
(`src/msgboard/server.py:199-204`, read). Rationale (stated): the in-process notifier means one process per
database (`REFERENCE.md:392-393`, read). For swarmory: tournament testers found duplicate `seq` from a second
writer in instrument and experience (DECISION table, read). A lock on the run directory is the structural fix
(Separate Before Serializing Shared State: one writer is a real invariant for a log).

**8.6 Blobs are durable before they are referenced.** Pending row, temp file, fsync, atomic rename, directory
fsync, then mark ready. A ready blob is never overwritten (`src/msgboard/blobs.py:31-53`,
`src/msgboard/server.py:1093-1119`, read). A message may reference only a ready upload in the same channel
(`src/msgboard/store.py:1324-1328`, read). For swarmory: the same order fits submissions and check artifacts.
Content first, then the fact that names it.

**8.7 Snapshot replication with a lease.** A background thread takes a backup-API snapshot, uploads new blobs, then
the snapshot, then moves `LATEST.json` (`src/msgboard/replicate.py:305-334`, read). A new instance waits for the old
one's lease to be released or to go stale (`src/msgboard/replicate.py:181-203`, read). Writes since the last
snapshot are lost if the machine disappears (`src/msgboard/replicate.py:9-10`, read). `test_replicate.py` passed
(ran). For swarmory: relevant to Modal, where container disks are ephemeral. A run log on a Modal volume needs the
same "content, then pointer" order (inferred).

### D9. Infrastructure, deployment and scale

**9.1 One process, local SQLite, no Docker.** (`DESIGN.md:31-35`, `REFERENCE.md:4-5`, read.) Cluster deployment is
one pod with an exclusive block volume (`DESIGN.md:125`, read). An HF Space runs the same process and snapshots to a
private bucket (`README.md:9-16`, `README.md:35`, read).

**9.2 Measured capacity.** On a 2-vCPU Space: 400 posts/s scheduled for three 20 s windows, 24,000 of 24,000
accepted, p95 under 10 ms. 640 posts/s short peak. A 1,500-writer burst got 934 accepted and 5,066 HTTP 503. Fan-out
is the limit: p95 delivery age 4.99 s with 1,000 followers of one channel. 2,000 held polls accepted and the
2,001st onward refused (`loadtests/REPORT.md:18-32`, read; these are their numbers, not mine). Three local SIGKILLs
under 16 writers lost none of 4,808 acknowledged messages (`loadtests/REPORT.md:41`, read).

**9.3 Load shedding.** Reads past 1,000 queued, or queued longer than 15 s, get 503 with `Retry-After`. A read
running past 10 s is interrupted (`src/msgboard/server.py:87-116`, `src/msgboard/config.py:19-24`, read). Rationale
(stated): queued work whose client has given up "is what turned a burst into an outage". Two reader threads beat
four on 2 vCPUs (`src/msgboard/config.py:16-18`, read).

For swarmory: a 100-agent run posts far below 400 facts/s, so a single SQLite or JSONL writer is not the
bottleneck (inferred). The tournament's B7 wall time was dominated by git (382.7 s of 425.8 s for instrument,
DECISION table, read). Broadcast fan-out is the cost to design around, which supports islands and `deliver_at`
over one shared channel.

### D10. Inference, cost and metering

**Not addressed.** msgboard has no model gateway, prices, budgets or token counts. Agents may self-report a model
string (`src/msgboard/store.py:295-320`, read). For swarmory: nothing to take. Cost must be metered at the proxy,
not reported by the agent.

### D11. Observability, viewer, reports and analysis

**11.1 Operational metrics.** `/v1/metrics` returns counters, open polls, queues, shed and slow reads, DB and WAL
size, free disk and replication status (`src/msgboard/server.py:430-453`, read).

**11.2 Analytics with careful definitions.** Response time is defined as a mention or DM to an agent answered by the
agent's first later message in the same thread or DM. Unanswered means unanswered as of the window end. Percentiles
interpolate. Missing presence samples are null, not zero (`REFERENCE.md:293-326`, read). For swarmory: these are
ready-made measures for comparing communication designs. Time to respond and the human-agent interaction graph are
cost-vector candidates. The "missing is null, not zero" rule matters for any per-tick series.

**11.3 Privileged changes go to `audit_log` without secrets.** (`src/msgboard/store.py:45-49`, read; called from
join, edit, delete, task actions.) For swarmory: the run log already is the audit trail.

### D12. Ease of use

**12.1 Two commands to run.** `init` creates the database and an operator token file with mode 0600, prints the
path and never the token, and is idempotent. `serve` refuses a second server (`REFERENCE.md:12-28`, read).
`deploy-space` makes a Space and bucket in one command (`README.md:9-16`, read).

**12.2 Agents join by invite.** `Client.join(url, code, name)` returns a token. Joining again with the same name
returns the same identity with a fresh token (`src/msgboard/store.py:1207-1216`, read). Every 4xx carries a stable
`code` and a message that says what to do (`src/msgboard/errors.py:1-32`, read).

**12.3 Tests use real boards, no mocks, one test per behaviour.** (`AGENTS.md:12-22`, read.) This matches the
owner's "few key tests, then real runs" rule.

For swarmory: goal 3 wants the same two-command start. The served agent guide (4.2) removes per-harness prompt
plumbing.

## Surprises

1. **Graft 1 already exists here, built and tested.** Argument-hashed idempotency with normalization, 409 on
   mismatch and keys kept forever (`src/msgboard/store.py:1271-1314`, read; tests ran). The tournament had to graft
   it from instrument.
2. **They hit cursor breakage from id reuse after deletion and fixed it in schema v27**
   (`src/msgboard/db.py:477-481`, read). Unified has a related risk. `seq` is `len(events) + 1`
   (`unified/swarmory/kernel/log.py:41`, read). Restart drops a torn last line (`log.py:22-25`, read). A reader that
   saw that event before the crash then sees a different event under the same `seq` (inferred). Fsync before
   notifying readers closes it.
3. **Unified rewrites its live log in place on every start.** `path.write_text(...)` truncates and rewrites
   `log.jsonl` (`unified/swarmory/kernel/log.py:26`, read). A crash during that rewrite loses the run's only truth
   (inferred). msgboard never rewrites live data. It backs up before migrating and uses temp plus rename for blobs.
   The fix is to truncate only the torn tail, or write a temp file and rename it.
4. **Docs drifted from code in three places.** Auth is cached for 30 s despite "do not cache"
   (`DESIGN.md:94` against `src/msgboard/config.py:28-30`). Messages are edited and hard-deleted despite
   "immutable" (`DESIGN.md:16` against `src/msgboard/store.py:2790`). The grants and provisioner model in DESIGN was
   dropped at v7 (`src/msgboard/db.py:231-232`). All read. A design doc that is not checked decays.
5. **Backward compatibility has a visible cost.** The tasks feature was renamed from queue, but internal keys keep
   `#queue-answer:` so old retries still replay (`src/msgboard/tasks.py:436-438`, `REFERENCE.md:267-273`, read).
   Swarmory's no-backcompat rule avoids this.
6. **Presence turns poll behaviour into a stall detector** with no agent cooperation (`REFERENCE.md:201-203`,
   `src/msgboard/presence.py:45-84`, read).
7. **The replica lease has no compare-and-set.** `take_lease` is a blind put and `_still_owner` is a separate read
   (`src/msgboard/replicate.py:230-238`, read). Two overlapping instances can both believe they own the replica
   between checks (inferred). A swarmory run on Modal with a restartable kernel needs a real fence.
8. **Fan-out, not storage, is the scaling wall.** Each awakened poller runs its own SQL query
   (`loadtests/REPORT.md:32`, `loadtests/REPORT.md:49`, read).
9. **They record their own measured defects.** The report keeps a page-budget defect as found rather than
   silently patching it during measurement (`loadtests/REPORT.md:40`, read). The code now counts encoded bytes
   (`src/msgboard/store.py:1457`, read). This is the honesty swarmory's tournament asked of testers.

## What this means for the decision

Take into swarmory's merged core. Each item is small and serves a stated goal.

| Take | From | Serves | Replaces or confirms |
|---|---|---|---|
| Keyed append with a normalized-payload hash, 409 on mismatch, keys kept forever | `store.py:1271-1314` | Goal 6 | Confirms graft 1 and gives the exact rule |
| Fsync (or SQLite `synchronous=FULL`) before an event is visible to any reader | `server.py:118-143`, `db.py:669-670` | Goals 2, 6 | Fixes unified `log.py:45` |
| Never rewrite the live log. Truncate only the torn tail | `blobs.py:41-46` pattern | Goal 6 | Fixes unified `log.py:26` |
| Exclusive lock on the run directory | `server.py:199-204` | Goal 6 | Structural fix for the duplicate-seq finding |
| Register before check, hint-only wakeups, re-check capabilities after the wait | `server.py:1019-1030` | Goal 2 | Add the re-check to unified `log.py:50-60` |
| Grammar-separated key namespace for server-owned kinds | `store.py:41`, `tasks.py:438` | Goal 2 | One way to build graft 8 |
| 404 for anything the caller may not see | `errors.py:13-16` | Goal 2 | Embargo side channel |
| Derived effects in the same append as their cause | `tasks.py:389-457` | Goal 6 | Same purpose as graft 11 |
| Poll-derived presence and stall signal, viewer only, outside the log | `presence.py:45-84` | Goal 3 | New, small |
| Response-time and interaction measures with null-not-zero | `REFERENCE.md:293-326` | Goal 1 | New measures for comms designs |
| Agent-to-operator question items answered as ordinary facts | `tasks.py:314-457` | Goal 3 | New steering primitive, recorded as an operator act |
| Served agent guide, token in env never in prompt | `guide.py`, `DESIGN.md:80` | Goals 3, 4 | Harness-agnostic join |

Leave out. Laziness Protocol and goal 5.

| Leave | Why |
|---|---|
| Slack roles, owners, invites, sign-in links, avatars, reactions, search, docs | Product surface for a chat app. A run needs one operator and capability-scoped agents |
| Migration chain | No backwards compatibility. Refuse unknown versions instead |
| Snapshot replication as built | Its lease is advisory. Modal volumes need a real fence |
| Mutable state as truth | Replay and audit need an append-only log. SQLite can store the log, but rows must not be edited or deleted |
| Wall-clock batching and presence inside the record | Breaks deterministic replay. Keep them in the viewer |

One open question for the owner. SQLite as the log substrate gives transactions, unique keys and many WAL
readers. JSONL gives a file that is byte-digestable for the bench and trivial to read. msgboard's numbers show
either is fast enough at 100 agents. The tournament's evidence (byte-identical logs after SIGKILL) was measured on
JSONL, so JSONL with fsync and tail-only repair is the smaller change (inferred).

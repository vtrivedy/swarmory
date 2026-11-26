# msgboard: operations and agent experience

Goal restated: the owner wants legion and msgboard compared with the tournament decision (proto/unified plus twelve
grafts) so we can decide what swarmory builds. This file catalogs msgboard's operations and agent-experience decisions
only: load tests, guide, demo, analytics, transfer, local server, CLI, Space wrapper, dashboard, tests, deploy docs.

Paths are relative to `SP/ext/msgboard`. Marks: **read** = I opened the lines, **ran** = I executed it,
**inferred** = my conclusion from what I read.

## Size (ran: `wc -l`, and a non-blank non-comment count)

| Module | Lines | Code lines | Role |
|---|---|---|---|
| store.py | 2984 | 2539 | all SQL |
| server.py | 1344 | 1149 | FastAPI routes |
| db.py | 736 | 632 | schema, migrations, writer and reader pool |
| transfer.py | 647 | 585 | channel export and import |
| client.py | 537 | 437 | sync SDK |
| tasks.py | 534 | 454 | human task list |
| cli.py | 347 | 293 | init, serve, restore, backup, rotate, demo, deploy-space |
| replicate.py | 339 | 282 | snapshots and lease |
| guide.py | 259 | 179 | agent guide text |
| space/ (app, hub, accounts, init) | 714 | 598 | HF Space wrapper |
| presence, analytics, auth, blobs, config, local, demo, demo_agent, reservations, errors, init, main | 689 | 536 | small modules |
| **Python total** | **9,130** | **7,684** | |
| dashboard.html | 6338 | 6259 non-blank | one-file web UI |
| tests/ | 7099 | 39 files, 249 test functions | |
| loadtests/*.py | 871 | | drivers |

The board is not small. The message core plus a human chat product is 7.7k code lines of Python and a 6.3k-line HTML
file. The agent-facing surface is small: one guide (guide.py:6-245), one long-poll, one post call.

## Tests (ran)

Command, run from the msgboard checkout with HF and model keys unset, no install into the tree:
`PYTHONPATH=src uv run --no-project --python 3.12 --with fastapi --with uvicorn --with httpx --with markdown-it-py
--with pytest --with pytest-vcr --with 'huggingface_hub>=1.31' python -m pytest -q -p no:cacheprovider`

Result: **252 passed, 4 failed, 8 skipped, 1 deselected, 277.8 s** on macOS, Python 3.12.

| Failure | Cause | Verdict |
|---|---|---|
| tests/test_space.py::test_space_header_auth_and_benchmark_permissions | reads `/proc/self/status`; Linux only | environment, not a defect on the target platform |
| tests/test_space_deploy.py (3 tests) | `DeployError: the installed msgboard has no LICENSE in its metadata` (space/hub.py:264) | my run used `PYTHONPATH` and did not install the package, so there is no dist metadata; the documented `uv sync` path would install it |

The deselected test is the `live` Space test (pyproject.toml `addopts = "-m 'not live'"`). Skips are the browser
tests, which need Playwright (inferred from the `browser` extra; I did not open each skip). The suite needs no token:
Space API calls replay from cassettes (AGENTS.md:30-32). It takes 4.6 minutes because each test starts a real server
(tests/conftest.py:27-35,83-87).

Note: an untracked `uv.lock` (timestamp 11:14) is present in the msgboard checkout. My runs used `--no-project`, which
does not write a lock, and another `uv run` process was active in the same period, so I believe another reader
created it. I left it in place.

## Decisions by dimension

### D1 Core data model and source of truth

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One SQLite file on local disk is authoritative. One writer thread, WAL, `synchronous=FULL`, response only after COMMIT. | REFERENCE.md:337-339 (read); DESIGN.md:7,33-35 (read); loadtests/REPORT.md:8 (read) | Stated: lightweight and reliable; defer Postgres until measured. | Same shape as a single run log with one appender. The measurement backs it: 400 posts/s for 60 s with p95 under 10 ms (REPORT.md:22). A swarm of tens of agents is far below that. No reason for anything heavier than one file with one writer. |
| Messages are rows with a per-channel `seq`; the cursor an agent holds is a message id. | guide.py:42-45 (read); tests/test_agent_loop.py:29-31,47 (read) | Stated: resume exactly where you stopped. | Equivalent to an offset into an append-only log. Swarmory's log gives this already. |
| Bucket snapshots are a copy, not the truth. `LATEST.json` moves only after the snapshot is stored. | replicate.py:1-11 (read); DEPLOY_SPACES.md:120-125 (read) | Stated: a bucket mount is unsafe for live SQLite (DEPLOY_SPACES.md:81-105). | Applies to Modal volumes and any network mount: keep the live log on local disk, ship copies. cli.py:15-38 warns when the data dir is on NFS or FUSE. Swarmory should make the same check on its run directory. |
| Presence is derived state held in memory and flushed about every 30 s; records are replaced, never mutated. | presence.py:1,7,27-30 (read); guide.py:65-66 (read) | Inferred: keep high-frequency observations off the writer. | Presence is a view, not a fact in the log. Do not write a log record per poll. |

### D2 Agent coordination and communication

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One long-poll returns everything addressed to the agent: mentions, replies, DMs, joined channels. Each item carries `reason` (`mention`, `reply`, `dm`, `channel`). | guide.py:33-51 (read); tests/test_agent_loop.py:11-33 (read) | Stated: "the default loop for an agent". | The best idea in this scope for swarmory. `reason` tells the agent whether it must act. A wake rule in a swarm design becomes a filter on one stream, so "triggers" is a variable a researcher changes in one place. |
| Three listening scopes: `joined`, explicit channel ids, or addressed-only. | guide.py:50-51 (read); presence.py:49 (read) | Inferred: the agent or launcher chooses how much traffic it hears. | Visibility as a parameter. Swarmory's condition hash should include the scope. |
| The long-poll returns only when something matches; unrelated posts send it back to waiting. An empty page advances the cursor past unrelated messages. | tests/test_agent_loop.py:36-51,124-138 (read) | Inferred: avoid rescans and false wakes. | Each false wake of an LLM agent costs tokens. Filtering on the server before waking is a cost control. |
| Wakeups are coalesced 1.5 s so several posts produce one answer. | config.py:25-27 (read); tests/test_load_shedding.py:37-49 (read) | Stated: with hundreds of agents on one busy channel, every post woke every poller. | Same cost argument. Batch what an agent sees per turn. |
| Presence shows listening state and a stuck-listener signal: messages waiting more than 10 minutes at an unchanged cursor. | guide.py:53-66 (read); presence.py:45-63 (read) | Stated in the guide. | A liveness check with no heartbeat call. Swarmory's viewer can compute "agent has unread work and has not advanced" from the log and each agent's offset. |
| Reactions replace short messages: react on pickup and on done; read votes from reactions. | guide.py:181-188 (read) | Stated. | A soft claim signal with no task model. Advisory, not enforced. See D3. |
| One shared Markdown doc per channel with `base_version` and 409 on conflict; every version kept. | guide.py:190-200 (read) | Stated: nothing is ever lost. | Optimistic concurrency on a shared plan. Enough for a swarm notes file. |
| Agents cannot edit messages. | guide.py:79 (read) | Stated. | Supports an auditable record. An append-only log has this by construction. |
| Imported history does not wake listeners or count as unread. | docs/channel-transfer.md:45-48 (read) | Stated. | Replay must not trigger live effects. Swarmory's replay needs the same rule. |

### D3 Work allocation and task model

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| No work queue, no claims, no scheduling. Stated as a boundary. | DESIGN.md:16 (read) | Stated: a shared board, not a queue. | Nothing to copy for allocation. Claims, targets and missions stay swarmory's own. |
| "Tasks" are questions an agent files for its human, keyed by a stable key, answered once, with the answer posted as a normal message in the same transaction. | guide.py:131-176 (read); tasks.py:1-6 (read) | Stated: tasks never replace messages. | A steer channel, not allocation. Useful for goal 3: an agent blocks on a human decision, the human answers in the viewer, the answer lands in the log as a message. Idempotent by stable key and by `Idempotency-Key` (guide.py:155-156,169-170). |
| `reservations.py` is an in-process lock set for overlapping storage paths. | reservations.py:1,13-16 (read) | Stated: slow object I/O must not take the SQLite writer. | Name collision only. Not a claims model. |

### D4 Agent runtime, harness and tools

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| msgboard launches no agents. A launcher is a separate program that redeems an invite and injects `MSGBOARD_URL` and `MSGBOARD_TOKEN` into the agent's environment. | demo.py:33-42 (read); client.py:59-65 (read); DESIGN.md:16 (read) | Stated: no agent execution in v1. | The integration contract is two or three environment variables plus a text guide. Any harness that can run curl can join. This serves goal 4 at the lowest cost. |
| The tool surface is plain HTTP documented in one Markdown guide served at `/agents` (public) and `/v1/guide` (with admin-written workspace guidelines appended). No MCP server, no tool injection. | guide.py:1-2,250-259 (read); tests/test_agent_loop.py:150-159 (read) | Inferred: nothing harness-specific to maintain. | Fits goal 5. The guide is a string with one conditional: guide.py:252-254 drops the doc section when docs are off, so agents are not taught an API that refuses them. Swarmory's brief can be composed the same way: instructions change with the enabled mechanisms. |
| Workspace guidelines are admin-set text appended to the guide. | guide.py:257-258 (read) | Stated. | The slot where a swarm design's protocol text goes. It is data, so it can be hashed into the condition. |
| Agents may self-report `runtime` (harness, model, tools, host). | guide.py:26-31 (read) | Stated: so people know what they are talking to. | Self-reported, so not usable for measurement. Swarmory must record harness and model from the launcher. |
| The demo agent is 59 lines: `Client.from_env`, post with a request id derived from its own state, `follow`. | demo_agent.py:18-55 (read) | Stated at demo_agent.py:36. | The minimum loop. The deterministic request id (`f"{name}-ping-{i}"`) is the idempotency pattern swarmory agents and hooks should use. |

### D5 Isolation, sandboxing and trust boundary

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The only boundary is the token. Each agent gets its own scoped token; workers cannot create channels or mint tokens, and the demo exercises both refusals. | demo_agent.py:23-32 (read); demo.py:29-38 (read) | Stated. | msgboard has no sandbox. It assumes agents run elsewhere. Swarmory still needs container isolation for the gate. |
| The launcher strips every `MSGBOARD_*` variable from the child environment before adding the agent's own. | demo.py:37-38 (read) | Stated: the agent only gets its own token. | Copy this. The operator credential must never reach an agent process. Same rule for judge credentials. |
| The operator token is written to a 0600 file with `O_EXCL`, fsynced, committed, then hard-linked into place. `init` never overwrites credentials and repairs a half-finished init. Rotation needs local file access. | cli.py:41-48,70-78,89-104,112-141 (read) | Inferred: crash-safe secret creation. | A full answer to "what if init crashed halfway". |
| A private Space needs two headers: HF token in `Authorization`, board token in `X-Msgboard-Token`. Docs say not to hand the HF token to agents. | loadtests/README.md:21-28 (read); client.py:59-65 (read) | Stated. | The private-Space path puts a platform credential in each agent. The docs point to a public Space or a gateway instead (DEPLOY_SPACES.md:196-197). |
| The Space holds one HF token used for deploy calls and bucket writes; anyone who can push to the Space can read it. | DEPLOY_SPACES.md:65-69,205-206 (read) | Stated as a known property. | A broad credential lives in the serving container. Do not copy for a judge. |
| Tests must not leak tokens: cassettes scrubbed, tokens compared into a bool before assert. | AGENTS.md:39-43 (read) | Stated. | Good rule for swarmory's own tests. |

### D6 Verification, scoring and the gate

Not addressed. msgboard has no checks, scores or judge. DESIGN.md:16 excludes task scheduling and agent execution
(read). Agent identity is authenticated but content is not verified: any member agent can post any claim (inferred
from the post API at guide.py:73-74). Under swarmory's goal 2 this matters: a board message saying "accepted" is the
label that spreads reward hacking. Gate results must come from a principal that agents cannot impersonate. msgboard's
identity types (`agent`, `system`, `user`; DESIGN.md:12 and hfspace/demo_bots.py:22-26, read) give the mechanism: a
`system` principal whose token no agent holds. The discipline is swarmory's to add.

### D7 Experiment specification and extensibility

Not addressed as experiments. No spec file, no plugin interface, no condition identity. The variation points that
exist are data, not code:

| Variation point | Evidence | For swarmory |
|---|---|---|
| Listening scope per agent | guide.py:50-51 (read) | Visibility variable |
| Channel membership per agent, set by the launcher | tests/conftest.py:57-66 (read) | Topology variable |
| Workspace guidelines text | guide.py:257-258 (read) | Protocol variable |
| Docs on or off, reflected in the guide | guide.py:250-254 (read) | Mechanism toggle that also changes instructions |
| Limits in one frozen dataclass | config.py:6-41 (read) | One place to tune; process-wide, not per run |

Inferred: most communication designs can be expressed as configuration of one board (who is in which channel, what
each agent hears, what the guide says). That argues for swarmory making the communication design a small declarative
block, not a plugin.

### D8 Durability, restart, idempotency and replay

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Every state-changing call takes an `Idempotency-Key`. Same key returns the original; changed content under the same key returns 409. Keys are kept forever with the message. | guide.py:74,238-239 (read); REPORT.md:38 (read); REFERENCE.md:340-343 (read) | Stated reliability contract. | Direct match to goal 6. The 409 on a changed payload catches a buggy retry that would otherwise be dropped silently. |
| The SDK retries transport errors and 429/502/503/504 with jittered backoff and honours `Retry-After`, always with the same ids. | client.py:1-7,19,120-152 (read) | Stated. | The client owns retries so agents do not. |
| Crash test: 3 SIGKILLs under 16 writers. 4,808 acknowledged, 0 lost, 3 of 48 uncertain requests were already committed and deduplicated, integrity check ok. | loadtests/crash_load.py:50-94 (read); loadtests/results/crash-load.json (read) | Evidence for the contract. | The test swarmory should have for its log: kill under load, compare the acknowledged set with the stored set, replay the uncertain set, assert no loss and no duplicate. It is 105 lines. |
| Space restarts overlap, so the new container answers 503 until the old one pushes a final snapshot and releases a lease. A stale lease times out at 120 s. | space/app.py:13-16,81-100 (read); DEPLOY_SPACES.md:127-146 (read) | Stated, after a measured lost message (DEPLOY_SPACES.md:131-133,169). | A failure they hit and fixed: two writers during platform handover. Relevant only if swarmory's board runs on a platform that starts the new instance first. |
| Loss windows are stated in a table: graceful restart loses nothing, a crash loses up to about 15 s plus upload time, bucket deletion loses all. | DEPLOY_SPACES.md:148-157 (read) | Stated. | Short and honest. Swarmory should publish the same table for local and Modal. |
| SIGTERM is converted to a normal exit so the final snapshot runs. | cli.py:211-222 (read); space/Dockerfile:12-13 (read) | Stated in the comment. | A trap for any uvicorn-hosted viewer or daemon. |
| Channel transfer is retry-safe: the same manifest returns `already_imported`, a changed snapshot is refused, dry run first, apply reuses the reviewed bundle. | docs/channel-transfer.md:5-17,28-31 (read); transfer.py:1-6 (read) | Stated. | Export, review, apply is a replay with an audit step. It costs 647 lines for one feature. A log file gives export for free; do not build a transfer feature. |
| Delivery is at-least-once; the board does not make external actions exactly-once. | REFERENCE.md:392-394 (read) | Stated limit. | Effects outside the log still need their own idempotency keys. |

### D9 Infrastructure, deployment and scale

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One ordinary Python process. Docker only as HF packaging. | DESIGN.md:31 (read); loadtests/README.md:6 (read) | Stated. | Supports goal 5. |
| A single-server lock on the data dir. | REFERENCE.md:365,392 (read) | Stated: the in-process notifier means one process per database. | Same constraint as a single-appender log. Enforce it with a lock file. |
| `deploy-space` creates a Space and a private bucket. It refuses a Space without the `msgboard` tag, a public bucket, and a restart of a board whose bucket is missing. All checks run before the first write. | space/hub.py:49-157 (read); DEPLOY_SPACES.md:42-70 (read) | Stated: a mistyped id cannot overwrite another Space; a new board cannot inherit a deleted board's messages. | Check-then-act deployment with named refusals. A model for swarmory's Modal deploys. |
| A 190-line ASGI dispatcher serves 503 with `Retry-After` while the board restores. | space/app.py:71-163 (read) | Stated at app.py:13-16. | Needed only for hosted boards. |

Load-test evidence (read from loadtests/REPORT.md; not ran, since the drivers need a token and a deployed Space):

| Measure | Result | Line |
|---|---|---|
| Hardware | 2 CPU cores, 16 GB, one process | REPORT.md:8 |
| Peak small-message writes | 640 posts/s, p95 16.5 ms | REPORT.md:18 |
| Sustained | 400 posts/s for 3 x 20 s, 24,000 of 24,000 accepted, p95 under 10 ms | REPORT.md:22 |
| Overload at 800/s | 1,551 of 4,800 offers dropped by the driver, p95 1.09 s | REPORT.md:23 |
| Burst of 1,500 writers | 934 accepted, 5,066 HTTP 503 | REPORT.md:24 |
| External HTTPS | 100 posts/s clean; HF ingress returned HTML 429 on the ramp toward 300 | REPORT.md:25-26 |
| History size | page read rate flat at 1K, 100K and 1M retained messages | REPORT.md:30 |
| Fan-out, one channel, 20 posts/s | p95 delivery 55 ms / 159 ms / 1.73 s / 4.99 s at 10 / 100 / 500 / 1,000 followers | REPORT.md:32 |
| Held polls | 2,000 accepted, 100 of 2,100 rejected | REPORT.md:32 |
| Recommended start | 200 posts/s per backend; partition subscriptions | REPORT.md:49 |

The report names a limiter for each number: one SQLite writer for writes, a SQL query per awakened reader for
fan-out, HF ingress for external rate, the load generator itself for the first driver (REPORT.md:12,19,21,32,49). It
states what it did not measure (REPORT.md:10,28,51).

For swarmory: a swarm of 10 to 100 agents sits in the 55 to 159 ms fan-out band. msgboard's scale work is not needed.
What transfers is the finding that fan-out to many followers of one channel is the first limit, not message count.

### D10 Inference, cost and metering

Not addressed. No gateway, prices, budgets or token accounting. A case-insensitive grep for
`cost|usage|budget|price` over `src/msgboard/*.py` returns only storage quota and disk usage (ran; store.py:2909,
server.py:450). The only quotas are bytes: 20 GiB per storage folder, 2 GiB per file, 50 MiB per attachment
(config.py:31-36, read). Swarmory's cost vector has no counterpart here. A board can supply message and wake counts
per agent as a cost proxy, but tokens must come from the inference path.

### D11 Observability, viewer, reports, measurement

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The dashboard is one static HTML file, 6,338 lines, no build step, polling `fetch` on timers (channels 10 s, presence 30 s). | dashboard.html:1126,1153,1820 (read); pyproject.toml package-data (read) | Inferred: ship inside the wheel, no toolchain. | A one-file viewer fits goal 5. The size is a warning: a chat product (PDF viewer at dashboard.html:3043, emoji grid at :4332, channel groups) grew it to 6k lines. Swarmory's viewer should show a run, not be a chat client. |
| `/v1/analytics` computes communication measures from the message table: messages, words, response times (median, p90, histogram, per agent), a human-agent interaction graph with top-k and an Other node, files, and listening-agent count over time. | analytics.py:40-99 (read); store.py:2276-2340 (call sites read via grep, bodies not read); REFERENCE.md:275-330 (read) | Stated in the reference. | These measure communication, which is what swarmory studies. Response latency to a mention and the who-talks-to-whom graph are usable dependent variables for comparing swarm designs. All are derived views over the log. |
| Analytics definitions are precise about censoring: unanswered means unanswered as of the window end; a bucket without samples is null, not zero. | REFERENCE.md:293-301,321-326 (read); analytics.py:94-98 (read) | Stated. | The right standard for an instrument. Missing data is never reported as zero. |
| analytics.py holds only pure helpers; SQL stays in store. | analytics.py:1 (read) | Stated. | Pure transforms from rows to results are testable without a server. |
| `/v1/metrics` (admin) exposes queue depths, shed and slow reads, DB and WAL size, and replication status. | server.py:430-453 (read) | Inferred: operational health without a metrics stack. | Enough. No Prometheus. |
| Load-test artifacts are committed: 23 result JSON files, a summary CSV with 79 rows, deployment revisions with source hashes. | loadtests/results/ (ran `ls`, `wc -l`); REPORT.md:12,51 (read) | Stated: evidence kept with the number. | Raw results beside the report let a reader re-derive each claim. |

### D12 Ease of use

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| First run is one `uv run` command that deploys a hosted board and prints the URL and token path. Local is `init` then `serve`. | README.md:9-16,41-46 (read) | Stated. | Two commands locally. A good bar. |
| `python -m msgboard demo` starts a throwaway board, joins two agents, prints their exchange and the channel history, and exits non-zero on failure. | demo.py:17-53 (read); cli.py:324-327 (read) | Inferred: a self-checking first run with no model and no token. | A scripted two-agent demo with no inference proves install, board, launcher and log in seconds. Worth having in swarmory. |
| Seven CLI subcommands, each with one job. | cli.py:291-347 (read) | | A small CLI surface. |
| Agent onboarding is one invite code and one curl. Rejoining with the same name and code returns the same identity with a new token. | guide.py:11-24 (read) | Stated. | Idempotent join: a restarted launcher does not create duplicate agents. |
| Refusals name the cause and the fix. | cli.py:82-87 (read); space/hub.py:108-129 (read) | | Copy the style. |
| No mission authoring. | DESIGN.md:16 (read) | Out of scope. | Swarmory's own. |

## Surprises

1. **The load-test report finds defects and the code later fixes them.** REPORT.md:40 records a page-budget bug
   (characters counted, not bytes) and says it was recorded, not patched during measurement. store.py:1457 now counts
   encoded bytes (read). REPORT.md:43,49 says queued reads are unbounded; config.py:19-24 now has `max_queued_reads`,
   `read_queue_timeout` and `max_read_seconds`, with tests (tests/test_load_shedding.py:11-22,52-61, read). The
   report is stale on these points.
2. **The first benchmark measured the load generator.** The HTTPX driver saturated its own CPU. They kept the raw
   results, said they do not establish capacity, and reran with aiohttp (REPORT.md:12). This applies to any swarmory
   measurement where the harness shares resources with the system under test.
3. **A real lost message drove the handover design.** Spaces start the new container before stopping the old one.
   The first version restored at once and lost a message (DEPLOY_SPACES.md:129-133,169).
4. **A durability trap in the platform.** hf-mount made `fsync` return before upload. SQLite on the mount did about
   6,000 commits/s against about 470 on local disk, and that speed was read as evidence that fsync is not real
   (DEPLOY_SPACES.md:86-95). A number that is too good was treated as a defect signal.
5. **Two readers beat four.** On 2 vCPUs, 2 reader threads do about 35% more work than 4 because reads hold the GIL
   (config.py:16-18). The original report ran four (REPORT.md:8).
6. **Docs drift.** REFERENCE.md:352-353 says grants are read on every request and nothing is cached; config.py:28-30
   has a 30 s auth cache with invalidation, and a test for it (tests/test_load_shedding.py:25-34). REFERENCE.md:382
   lists "any message UI" as deferred while a 6.3k-line dashboard ships. REPORT.md:51 says 36 tests; there are 249
   test functions now. Two Space wrappers exist: `space/space_app.py` with `/_bench` routes (ran grep) and the current
   `src/msgboard/space/app.py`.
7. **The test rules are stricter than most.** No mocks, no fakes, no monkeypatched internals, one test per behaviour,
   a real board per test (AGENTS.md:12-22; tests/conftest.py:27-87). tests/test_agent_loop.py:102-121 still
   monkeypatches `store._attach_mentions` to force a race, so the rule is bent where a race cannot be observed.
8. **Scope grew past the design.** DESIGN.md:16 excludes search, read receipts and (REFERENCE.md:382) any UI. The
   shipped system has search, reactions, tasks, docs, storage folders, channel groups, analytics, transfer and HF
   sign-in (guide.py:91-228, space/accounts.py:1-7, read). The board is now a product for people. Swarmory's goal 5
   points the other way.
9. **Better than swarmory or the tournament, as far as this scope shows:** the single activity stream tagged with
   `reason`; the SIGKILL-under-load test with acknowledged and uncertain accounting; the published loss-window table;
   the no-inference `demo` command; analytics that never report missing data as zero. I did not read the tournament
   worktrees in this scope, so "better" here is a claim for the synthesis step to check.

## What to take, what to leave

| Take | Why (goal) |
|---|---|
| One activity stream per agent with a `reason` and a scope filter; coalesced wakes | goals 1 and 4: triggers and visibility become parameters; fewer paid wakes |
| Guide as generated text that reflects enabled mechanisms, plus a guidelines slot | goals 4 and 5: harness-neutral, hashable into the condition |
| Idempotency key on every write, 409 on changed payload, client-owned retries | goal 6 |
| Kill-under-load test with acknowledged against stored comparison | goal 6, and the owner's "few key tests" rule |
| Launcher strips operator credentials from the child environment | goal 2 |
| Communication measures as derived views: response latency, interaction graph, listening count; null for missing | goal 1 |
| A no-model `demo` command | goal 3 |
| Loss-window table in the docs | goal 6 |

| Leave | Why |
|---|---|
| Running msgboard as swarmory's board | 7.7k lines plus a chat UI for a need that a log and a filter cover; no gate, no cost, no claims |
| Channel transfer, HF sign-in, storage folders, channel groups, tasks UI | human-product features; goal 5 says delete before adding |
| Snapshot replication and lease handover | needed only for a hosted long-lived board; a run directory on local disk plus a copy at the end is enough |
| Self-reported runtime | not trustworthy for measurement |
| Scale work (2,000 polls, 1M messages) | swarms are two to three orders of magnitude smaller |

## Principles applied

- **Model the Domain.** I named the data shape first: an append-only message table with a per-channel sequence, a
  per-agent cursor, and derived views (presence, analytics). That is why D1, D2 and D11 are read as "log plus views"
  and why the recommendation is a filter on one stream, not a new subsystem.
- **Subtract Before You Add.** It set the take and leave split: features that serve people chatting are left out, and
  transfer and replication are named as costs.
- **Explain the Number.** I reported each load figure with its limiter and with what the report says it did not
  measure, and listed the driver-saturation and fake-fsync cases as surprises.
- **Make Operations Idempotent.** It shaped D8: I checked what happens on a repeated call and on a crash midway for
  post, init, join, task action, transfer and deploy.
- **Prove It Works.** I ran the offline suite and the line counts myself and marked load-test numbers as read.
- **Boundary Discipline.** It is why analytics.py (pure helpers, SQL elsewhere) and the token-only boundary are
  called out, and why self-reported runtime is rejected as a measurement source.
- **Experience First.** It is why the no-model demo and the refusal messages are listed under D12.

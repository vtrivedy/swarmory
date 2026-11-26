# Legion: experiment and coordination surface

Goal restated. The owner wants swarmory's tournament decision (proto/unified plus twelve grafts) compared against
legion and msgboard, so they can decide what to build. This file covers one slice: how a legion researcher expresses
and varies a team design, how agents coordinate, and what gets measured.

Scope read: `experiments/` (every spec, prompt and README), `src/legion/comms/`, `src/legion/world/`,
`specrender.py`, `live.py`, `status.py`, `rundir.py`, `docs/comms.md`, `docs/world.md`, `docs/live.md`,
`docs/dashboard.md`. Adjacent files opened to follow a reference: `docs/tasks.md`, `docs/health.md:80-120`,
`docs/local.md:110-124`, `docs/loop.md:352-385`, `src/legion/harbor/builtin/resources/message_board.py:1-20,700-760`.
Within `src/legion/world/`, `protocol.py` and `store.py` were read in full; `server.py`, `host.py` and `rundir.py`
were read in the cited ranges; `lanes.py`, `admin.py`, `doctor.py` and `workspace.py` were read as a definition
outline plus their documentation in `docs/world.md`.

All paths are relative to `SP/ext/legion`. Every citation is marked **read** (I opened the lines). Nothing was run:
no tests, no model calls, no deploys. Claims marked **inferred** are my reading of intent.

Principles used (leaves read this session): Model the Domain (name the data shape of each surface), Subtract Before
You Add (what swarmory should not copy), Make Operations Idempotent (D8), Boundary Discipline (D5, D7, D11).

## Short answer

A legion experiment is one folder: a `spec.yaml` plus prompt files. The spec is a typed tree of about ten top-level
keys (`model`, `inference`, `task`, `team_file`, `resources`, `tools`, `agents`, `environment`, `workers`, `loop`,
`limits`). A researcher varies a design by editing one key, or by setting an UPPERCASE `${VAR}` at launch. The
score is the Harbor task's verifier reward per agent. Legion itself measures activity (turns, tokens, tool calls,
state seconds) and health. It has no condition hash, no replicates, no solo baseline, no holdout and no comparison
tool. Analysis lives in each task dataset's own `eval/metrics.py`.

## Data shapes

| Surface | Shape | Evidence |
|---|---|---|
| Experiment | folder: `spec.yaml` + prompts (+ README) | `experiments/README.md:3-4` read |
| Spec value | string with `${VAR}` / `${VAR:-default}`, typed when it is one placeholder | `src/legion/specrender.py:26,49-103` read |
| Generation | `(n, applied spec, UTC time, diff lines, source{git_sha, ref, dirty, by})` | `docs/live.md:130-143` read |
| Board rule set | `{min_post_gap, max_posts, max_len, no_group_mentions, threads, max_channels*}` | `docs/comms.md:116-122`, `src/legion/comms/tools.py:24-47` read |
| Wake | `(agent, kind in mention/thread/channel, {msg_id, thread, from})` | `src/legion/harbor/builtin/resources/message_board.py:735-754` read |
| World | HTTP service: `GET /manifest`, `POST /tools/<name>`; manifest = name, version, tools[], capabilities[] | `src/legion/world/protocol.py:3-8,99-111` read |
| World state row | `(kind, key) -> JSON`, hot or cold, SQLite WAL | `src/legion/world/store.py:28-33` read |
| Rollup line | one per (agent, hour): turns, outcomes, state seconds, tool counts, tokens by model, wakes, errors | `docs/health.md:101-111` read |
| Run dir | `experiment/`, `cluster.env`, `run.env` (600), `board.env` (600), `logs/`, `hosts/` | `src/legion/rundir.py:1-16` read |

## Decisions by dimension

### D1 Core data model and source of truth

1. **The applied spec on the controller is authoritative, not the folder.** `legion launch` creates or resumes and
   never changes the spec. A folder that differs from the stored spec is refused until `legion update`.
   Evidence: `docs/live.md:95-99` read. Rationale (stated): one call either creates or resumes.
   For swarmory: this is the same rule as a pinned mission commit. Keep swarmory's version, which pins a content
   hash rather than a controller row.
2. **Shared task state lives outside legion, in a "world".** Legion never reads or stores it.
   Evidence: `docs/world.md:3-5` read. Rationale (stated): a world is any HTTP service in any language.
   For swarmory: swarmory's log is the source of truth for scores and claims. A world moves that authority to a
   service the researcher writes. That is flexible but means no single auditable log. Do not copy the split.
3. **The board is msgboard, a separate product.** Legion holds only a client and a rule proxy.
   Evidence: `src/legion/comms/__init__.py:1-5`, `docs/comms.md:3-8` read.
   For swarmory: three stores (controller SQLite, board, world) against swarmory's one log. Replay needs all three.
4. **Stored events are never rewritten. Names are normalised at read time by a table.**
   Evidence: `src/legion/status.py:18-31,41-46` read. Rationale (stated in the comment): resume reads the stored form.
   For swarmory: swarmory has no backwards compatibility burden and deletes old paths, so it does not need the
   rename table.

### D2 Coordination and communication

1. **Coordination is a chat board, delivered as tools, with wakes on mention, thread and channel.**
   One activity long-poll per worker (25 s) on the operator's feed fans each message out to agents.
   Evidence: `src/legion/harbor/builtin/resources/message_board.py:79,705-754` read; `docs/comms.md:6-8` read.
   Known gap stated in code: threads are tracked only for posts made on this worker, and agent-created channels
   are not watched (`message_board.py:706-708` read; `experiments/pybot/spec.yaml:30` read).
   For swarmory: the wake taxonomy (mention beats thread beats channel, author never woken) is a small, clean
   trigger model worth copying as a design axis. The per-worker thread memory is a correctness hole to avoid.
2. **Which wakes fire is a spec list.** `wake: [mention, thread, channel]` on the resource and `loop.on` on the loop.
   Evidence: `experiments/pybot/spec.yaml:33,110,135`, `experiments/s3-aggregation/spec.yaml:25` read.
   For swarmory: this is a "triggers" design choice expressed in one line. Swarmory should make the trigger set a
   hashed part of the condition.
3. **Board rules are a pure function set, enforced in a per-agent proxy on the worker.**
   `check_content` and `check_rate` take rules and counters and raise `Refused` with text the model reads.
   Evidence: `src/legion/comms/tools.py:1-2,24-47` read; `docs/comms.md:111-122` read.
   Failure mode they document: on hf-sandbox there is no proxy, so rules are not enforced and only a warning event
   is written. Counters also reset when an agent moves worker. `threads: per_topic` is declared but not enforced.
   Evidence: `docs/comms.md:123-127` read; `experiments/pybot/spec.yaml:34` read; `experiments/pybot/README.md:47-49` read.
   For swarmory: a communication budget (max posts, gap, length) is a real research variable. If swarmory adopts
   it, enforce it at the log append, not in a per-host proxy, so the rule holds on every backend and survives
   restart. A rule that silently does not apply on one backend makes two runs incomparable.
4. **Protocol is prose in `team_file`, not mechanism.** s3-maze's whole protocol is one sentence. Removing the file
   is the "neutral condition".
   Evidence: `experiments/s3-maze/team.md:1`, `experiments/s3-maze/spec.yaml:13`, `docs/tasks.md:167-169` read.
   For swarmory: the cheapest possible ablation. Swarmory designs should keep a "brief only" arm of this kind.
5. **Lanes, teams, stewards and shared docs are prompt conventions over channels.** No lane type exists in the
   coordination layer. A lane is a role file plus a channel name.
   Evidence: `experiments/pybot/prompts/system.md:19-42`, `experiments/pybot/prompts/lanes/steward.md:1-15`,
   `experiments/pybot/spec.yaml:69-120` read.
   For swarmory: specialization and visibility are done in prompts in legion. Swarmory's instrument needs them as
   named, hashed parameters, or two runs cannot be said to differ in one choice.
6. **Controller kickoff is posted once with a deterministic idempotency key.**
   Evidence: `docs/comms.md:101-103`, `src/legion/comms/board.py:133-153` read.
7. **Presence.** Not addressed in scope. Agent state (working, pending, idle, stuck) is sampled by the controller,
   not shown on the board (`docs/health.md:92-94` read).

### D3 Work allocation and task model

1. **No task or claim primitive in legion.** Claims are messages. Prompts say to claim a branch in a short message
   and to post which door you are taking.
   Evidence: `experiments/escape-room/prompts/team.md:13`, `experiments/s3-maze/team.md:1`,
   `experiments/programbench/prompts/team.md:13` read. `docs/world.md:371-372` lists `claims` as a world capability
   "not in this version" read.
   For swarmory: the tournament's claims graft is a real difference. Keep it. Legion shows what happens without
   it: duplicate work is handled by a steward agent asking authors to close PRs
   (`experiments/pybot/prompts/lanes/steward.md:11` read).
2. **Allocation at scale is done by the world's refusals.** pybot's world limits new-module PRs to the merge rate
   (`open_budget`), caps reviewers per change at two (`review_full`), and limits an agent to two open PRs.
   Evidence: `experiments/pybot/prompts/system.md:69-73` read.
   For swarmory: admission by refusal with a readable reason and `retry_after_s` is a clean allocation mechanism.
   It fits swarmory's check worker and claims.
3. **Task assignment is one task for all, or a selector list mapping agent-00K to task K.**
   Evidence: `docs/tasks.md:73-94`, `experiments/s3-aggregation/spec.yaml:12-19` read.
   For swarmory: per-agent private information is a useful experimental setup that a mission could express as a
   list. Whether swarmory lacks it today is outside my scope.
4. **Roles are a map of name to `{count, role_file, loop, workers}`.**
   Evidence: `experiments/pybot/spec.yaml:69-120` read.

### D4 Agent runtime, harness and tools

1. **Every agent is a Harbor Trial. `environment.backend` picks docker, podman, hf-sandbox or e2b.**
   Evidence: `experiments/README.md:16-38` read.
2. **Harness is one spec key, and only `pi` appears in the experiments.** No Claude Code or Codex spec exists in
   `experiments/`. Models are open weights on the HF router or a Gemini gateway.
   Evidence: `experiments/pybot/spec.yaml:8`, `experiments/cib/config.yaml:2-7`, `experiments/escape-room/spec.yaml:4` read.
   For swarmory: the experiments do not exercise goal 4 (any harness, Claude subscription first). Nothing to copy.
3. **Tools reach the agent as a CLI, `legion-tool <resource>.<name> --json`, not as native harness tools.**
   Evidence: `experiments/escape-room/prompts/team.md:9-10`, `experiments/pybot/prompts/system.md:65` read.
   Rationale (inferred): a shell command works in any harness and any container. For swarmory: this is the
   harness-agnostic injection path.
4. **Tool selection is an allowlist of globs in the spec.** A resource's tools come with it unless `tools` is set.
   Evidence: `experiments/programbench/spec.yaml:19`, `experiments/pybot/spec.yaml:46-54`, `docs/comms.md:5-6` read.
   For swarmory: removing one tool is a one-line ablation.
5. **Resources are the plugin point: `message_board`, `world`, `hf_repo`, `spawn`.**
   Evidence: directory listing of `src/legion/harbor/builtin/resources/` read; `experiments/programbench/spec.yaml:14-18` read.
6. **World tools are declared in Python with `@tool`; schema comes from type hints and the docstring.**
   A parameter named `agent` receives the caller and is hidden from the model.
   Evidence: `docs/world.md:125-155` read; `src/legion/world/__init__.py:73,95,113-166` read as outline.
   For swarmory: this is the closest thing in legion to a pi-style extension. A shared mechanism is about 20 lines.
   Swarmory's "few dozen lines without touching the core" goal should match this ergonomics.
7. **Loop is the session model.** `loop.every` (turn_end or a period), `on` (wakes), `while` (until, max_rounds),
   `final` (a last round with reserved budget), `resume_prompt` after an interrupted turn.
   Evidence: `experiments/pybot/spec.yaml:131-142`, `experiments/mini-swarm/spec.yaml:24-29` read.

### D5 Isolation, sandboxing and trust boundary

1. **Two tokens, enforced by the spec compiler.** `HF_TOKEN` (infrastructure) never enters an agent container.
   `inference.api_key_env: HF_TOKEN` is rejected on sandboxes, Jobs and Slurm.
   Evidence: `experiments/mini-swarm/README.md:49-54` read; repeated as a comment in specs, for example
   `experiments/s3-maze/spec.yaml:17` read.
   For swarmory: copy the rule as a launch-time refusal. It is cheap and blocks a whole class of leak.
2. **Per-agent world token by HMAC.** `agent_token(secret, agent)`; the server accepts it only for that
   `X-Legion-Agent`, so a leaked token acts as one agent.
   Evidence: `src/legion/world/protocol.py:151-155`, `src/legion/world/server.py:240-265` read.
   For swarmory: stateless per-agent credentials with no token table. This fits the sound-gate goal. A submission
   can be attributed without trusting a header.
3. **Admin secret is separate and never derived from the world secret.**
   Evidence: `src/legion/world/protocol.py:40-42`, `src/legion/world/host.py:140-150`, `docs/world.md:323-325` read.
4. **Credentials are bound to an origin.** A worker compares `credential_id(token, origin)` before sending a secret.
   Evidence: `src/legion/world/protocol.py:158-162,177-187`, `src/legion/world/host.py:71-79` read.
5. **Operator token kept out of the env file jobs source.** `board.env` is mode 600 and separate from `run.env`.
   Evidence: `src/legion/rundir.py:8-10`, `docs/comms.md:63-64` read.
6. **Errors are redacted before they reach an agent.** Internal exceptions become an error id; the text stays in the
   world log.
   Evidence: `src/legion/world/server.py:586-593` read; `src/legion/comms/board.py:6` read.
7. **Gap: on hf-sandbox a public board Space is required, protected only by per-agent tokens.**
   Evidence: `experiments/mini-swarm/spec.yaml:18`, `docs/comms.md:18`, `docs/world.md:363-364` read.

### D6 Verification, scoring and the gate

1. **Scoring is delegated to the Harbor task verifier.** The verifier checks the submission and writes the reward.
   Evidence: `docs/tasks.md:37-39` read; `experiments/mini-swarm/README.md:3-4` read.
   For swarmory: within my scope legion has no judge of its own. The trust boundary of the verifier is Harbor's.
2. **`success_check` runs in a sidecar service, never in the agent's container.** Errors never count as success.
   Environment success is kept distinct from verification: the winner passes only with native `reward == 1` and no
   trial exception. Status reports `degraded` when success is reported but not verified.
   Evidence: `experiments/s3-maze/spec.yaml:24-27`, `docs/loop.md:375-385`, `src/legion/status.py:106-112` read.
   For swarmory: this two-step (reported success, then verified) with an explicit unverified state is the right
   shape for the gate. Add the visible "reported, not verified" state if the tournament decision lacks it.
3. **Peer review as a gate, in the world.** pybot requires another agent's approval of the current change before
   merge; the world refuses a PR that does not compile or that edits the fixed runtime.
   Evidence: `experiments/pybot/prompts/system.md:56,68-69` read.
   For swarmory: this is the "accepted" label the brief warns about. In pybot an agent approval gates a merge. A
   swarmory design may include peer review, but the record must come from the judge.
4. **Known verification hole, documented in a prompt.** The merge queue skips the shared test when it runs past
   60 s.
   Evidence: `experiments/pybot/prompts/lanes/steward.md:7` read.
5. **Task revision must be a full commit SHA.** `check_task` fails init otherwise.
   Evidence: `src/legion/rundir.py:543-559` read; specs pin `revision`, for example
   `experiments/escape-room/spec.yaml:13` read.
6. **Holdouts and resistance to reward hacking.** Not addressed in scope. Prompts ask agents not to fetch hidden
   tests (`experiments/programbench/prompts/team.md:3-5` read). That is an instruction, not a boundary.

### D7 Experiment specification and extensibility

1. **One folder, one YAML, about ten orthogonal keys.**
   Evidence: `experiments/escape-room/spec.yaml:1-29` read (29 lines for a four-agent run).
   For swarmory: the key set maps onto swarmory's design axes: communication (`resources.message_board`, `rules`,
   `wake`), specialization (`agents.roles`), visibility (`channels`, `tools`), triggers (`loop.every`, `loop.on`).
   Allocation has no key.
2. **Variation by environment variable, typed, with provenance.** `${N:-4}` becomes an integer. An unset variable
   with no default refuses the spec and names every one. `update --check` prints where each value came from:
   `spec.yaml:41`, `run.env WORKER_MEM`, `env WORKER_MEM`, or a default.
   Evidence: `src/legion/specrender.py:49-103,128-149`, `docs/live.md:68-77,40-46` read;
   `experiments/s3-maze/spec.yaml:20,23` (`TREE`, `N`) read.
   For swarmory: provenance per value is the piece worth copying. A condition hash should be computed over the
   rendered tree, after substitution.
3. **Variants are sibling spec files.** `mini-swarm/spec.yaml`, `hf-jobs.yaml`, `urls.yaml` differ only in
   `inference`; the README shows the diff by hand.
   Evidence: `experiments/mini-swarm/hf-jobs.yaml:1-3`, `experiments/mini-swarm/README.md:91-107` read.
   For swarmory: this is copy and edit. There is no overlay, no matrix, no generated diff. The comparison result
   is a hand-written paragraph (`experiments/mini-swarm/README.md:123-125` read). Swarmory's instrument graft
   (condition hash, replicates) fills this hole.
4. **`--ref GIT_REF` launches a folder as it was at a commit, and records `{git_sha, ref, dirty, by}`.**
   Evidence: `src/legion/specrender.py:163-192`, `docs/live.md:78-82,136-140` read.
   For swarmory: `dirty` in the provenance record is a small, valuable honesty bit. Copy it.
5. **Live edit of a running swarm with a generation counter and a printed diff.** `legion update` applies prompt,
   loop, replica and limit changes; task, tools, resources, environment and model changes are refused.
   Evidence: `docs/live.md:1-24,130-140,229-241`, `src/legion/live.py:82-95` read.
   For swarmory: this serves the product goal (steer a run) and hurts the instrument goal. A run with three
   generations is not one condition. If swarmory allows live edits, each generation must be a new condition hash
   and the report must split on it.
6. **Extension point for shared mechanisms is the world SDK.** `World` subclass plus `@tool`; optional knobs,
   lanes, store. Any language can serve the two routes.
   Evidence: `docs/world.md:125-155,341` read.
7. **World conformance linter.** `doctor` warns about reads without the read-only hint, writes with no read on the
   same noun, and unbounded reads; it can load-test read tools.
   Evidence: `docs/world.md:351` read; `src/legion/world/doctor.py:36-49` read as outline.
   For swarmory: an extension linter is a cheap way to keep researcher-written mechanisms sound.
8. **Two spec dialects.** Harbor specs (all of `experiments/`) and hand-written swarm specs. `comms:` and `world:`
   blocks exist only in the second.
   Evidence: `docs/comms.md:26-28`, `docs/world.md:13-15`, `docs/live.md:19-20` read.
   For swarmory: a cost of growth. Swarmory should keep one dialect (Subtract Before You Add).

### D8 Durability, restart, idempotency, replay

1. **Writes carry a stable Idempotency-Key across retries; 429 and 5xx retry with jitter and Retry-After.**
   Evidence: `src/legion/comms/board.py:3-6,22-26,73-81,133-153` read.
2. **`init` is idempotent and doubles as the doctor.** It creates only what is missing and never overwrites a
   `run.env` key.
   Evidence: `src/legion/rundir.py:14-16,831-929` read; `docs/comms.md:60-61` read.
3. **Launch races are settled by `If-None-Match: *`.** One creates, the other gets 412.
   Evidence: `docs/live.md:95-96` read.
4. **World replacement is two-phase.** A candidate starts beside the incumbent; the incumbent stops only after the
   apply passed every check and was stored.
   Evidence: `src/legion/world/host.py:236-299,411-455` read; `docs/world.md:50-53` read.
5. **Parked mode.** A world that fails to build keeps its port, answers 503 with Retry-After, and retries with
   backoff forever.
   Evidence: `docs/world.md:275-289`, `src/legion/world/server.py:298-331` read.
6. **World state: dirty-row flush with generation guards, so an older flush never overwrites a newer value.**
   Evidence: `src/legion/world/store.py:45-50,100-141` read.
7. **Outbox for external writes.** JSONL on disk, batched per key, transient failures retried forever.
   Evidence: `docs/world.md:265-270` read; `src/legion/world/lanes.py:166-325` read as outline.
8. **Controller restores from a checkpoint pushed every 60 s. No takeover by a second controller.** A rollup
   loses at most 5 minutes on SIGKILL.
   Evidence: `docs/live.md:125-128`, `docs/health.md:104-108` read.
9. **A success decision survives restart and cannot be resumed.**
   Evidence: `docs/loop.md:379-380` read.
10. **Replay.** Not addressed. The bundle keeps `events.jsonl` and per-agent event files, but board and world state
    are separate stores. Generation history is kept but "no route reads it".
    Evidence: `docs/local.md:113-124`, `docs/live.md:142-143` read.
    For swarmory: goal 6 (replay and audit) is not met by what I read. Swarmory's single log is the advantage.
    The idempotency key, the two-phase replace and the "create only what is missing" init are worth copying.

### D9 Infrastructure, deployment and scale

1. **Two orthogonal placement keys.** `compute` places workers (local, hf-jobs, slurm). `environment.backend` places
   each agent's Trial.
   Evidence: `experiments/README.md:16-17`, `experiments/s3-maze/spec.yaml:5-10,40-41` read.
2. **Board placement decides the worker count.** Local socket board: one worker. `space_id` board: one worker,
   because every worker redeploys and rotates the operator token. `url` board: any number.
   Evidence: `docs/comms.md:15-19` read.
   For swarmory: an accidental coupling between coordination and topology. The board should not care how many
   hosts run agents.
3. **Scale claim: 1,000 agents in ten lanes, about 108 workers, world at 28 CPUs and 54 GB.** hf-sandbox quotas at
   1,000 are "untested".
   Evidence: `experiments/pybot/spec.yaml:56-68`, `experiments/pybot/README.md:16-21,54-56` read.
   No load-test report is in my scope. The numbers are stated in a README, not in a measurement file I read.
4. **World server has admission control and metrics.** Fast and slow thread pools, 429 with Retry-After when the
   oldest queued call waited over 2 s, Prometheus text, loop lag.
   Evidence: `docs/world.md:184-217`, `src/legion/world/server.py:512-539` read.
5. **Ramp.** Replicas rise on a schedule and hold while model servers queue.
   Evidence: `docs/live.md:161-200` read.
   For swarmory: a ramp changes team size during a run. It is an operations feature, not a design variable. Do not
   copy it for the instrument.
6. **Modal.** Not addressed. The experiments target local, HF Jobs, HF Sandboxes, E2B and Slurm.

### D10 Inference, cost and metering

1. **Prices are typed into the spec by hand.** `pricing: [input, output, cached]` per 1M tokens. Without it legion
   shows $0.
   Evidence: `experiments/pybot/spec.yaml:10-12`, `experiments/escape-room/README.md:20-23`,
   `experiments/programbench/README.md:26-27` read.
   For swarmory: a silent $0 breaks the equal-cost baseline. Swarmory must mark a run "unpriced", never show 0.
2. **Budget is a first-class stop.** `limits.budget_usd` ends the run; `loop.final.reserve_usd` keeps money for a
   last round.
   Evidence: `experiments/pybot/spec.yaml:139-146`, `experiments/pybot/README.md:51-53` read.
   For swarmory: `reserve_usd` for a final handoff round is a good detail for the product goal.
3. **Three inference modes.** HF router with a named provider, your own OpenAI-compatible URLs, or a vLLM job
   legion starts and cancels. `max_working` caps concurrent turns.
   Evidence: `experiments/mini-swarm/spec.yaml:5-8`, `experiments/mini-swarm/urls.yaml:7-9`,
   `experiments/mini-swarm/hf-jobs.yaml:8-17`, `docs/live.md:202-208` read.
4. **Subscription inference.** Not addressed. Every spec names an API key env var.
   For swarmory: goal 4 is unserved here. Ten agents cost about $60 an hour on a low-priced model
   (`experiments/pybot/README.md:51` read), which shows why subscription-first matters for personal use.
5. **Cost vector.** Tokens by model are in rollups; minutes are sampled state seconds; check counts are not in the
   rollup line (`docs/health.md:101-111` read).

### D11 Observability, viewer, reports, measurement

1. **What is measured, per agent per hour.** Turns, turn outcomes (done, max_turns, max_budget, error), seconds
   working, pending and idle, tool calls and errors by tool, tokens by model, event counts, wakes.
   Evidence: `docs/health.md:101-111` read.
2. **What is measured, per run.** Totals for agents, turns, events, cost and tokens; per-loop state and stop
   reason; budget stop.
   Evidence: `docs/local.md:113-118` read.
3. **Outcome measurement is outside legion.** s3-maze copies each agent's grading and the board export to
   `results/`, and the dataset's `eval/metrics.py` reads them. The scaling sweep and metrics are documented in
   the dataset README, not in legion.
   Evidence: `docs/tasks.md:135-136,194-199` read.
   For swarmory: this is the central gap against goal 1. Legion can run N=4 and N=8 on the same tree, but nothing
   I read pairs the runs, counts replicates, or compares to a solo baseline. The tournament's instrument graft is
   the differentiator.
4. **One verdict function over status and health.** `ok`, `degraded` or `failing` with a list of reasons.
   Evidence: `src/legion/status.py:92-129` read.
   For swarmory: a pure function from state to a three-level verdict with reasons is a good viewer header. The
   CLI only formats what it returns (`src/legion/status.py:1-4` read).
5. **Board export at run end.**
   Evidence: `docs/tasks.md:197-198` read; `src/legion/harbor/builtin/resources/message_board.py:538-562` read as outline.
6. **Dashboard is a registry row pointing at an external viewer Space.** Legion writes one JSON row; the viewer and
   overview are separate Spaces. The board pane gets a 401 and "nothing reports it".
   Evidence: `docs/dashboard.md:1-7,19-29`, `docs/comms.md:85-87` read.
   For swarmory: a bundled local viewer is simpler for a single user.
7. **World metrics.** Per-tool calls, errors by code, latency percentiles, pool queue waits.
   Evidence: `docs/world.md:192-217` read.

### D12 Ease of use

1. **First run needs two fine-grained HF tokens, a unique board Space name and a private dataset grant.**
   Evidence: `experiments/mini-swarm/README.md:10-47` read.
2. **`legion init RUN_DIR --from FOLDER` writes every `${VAR}` the spec reads into `run.env` with a comment saying
   where it is used and whether it is required, then runs about ten checks.**
   Evidence: `src/legion/rundir.py:102-154,916-928` read.
   For swarmory: a generated, commented env file plus a rerunnable doctor is a strong first-run experience. Copy
   the idea at swarmory's scale (one check list, no cluster profiles).
3. **Lifecycle verbs are few: init, launch, update, status, stop (`--release`, `--final`, `--delete`).**
   Evidence: `docs/live.md:84-93` read.
4. **Each experiment README states Needs, Cost and Launch.**
   Evidence: `experiments/escape-room/README.md:9-33`, `experiments/pybot/README.md:27-68` read.
   For swarmory: a fixed three-heading mission README is cheap and useful.
5. **Mission authoring is a Harbor task in an HF dataset: `instruction.md`, `task.toml`, `environment/`, `tests/`.**
   Evidence: `docs/tasks.md:24-40` read.
   For swarmory: heavier than BRIEF.md plus a check. Swarmory's form is better for goal 3.
6. **Size.** `src/legion` is 29,650 lines of Python; the top-level modules alone are 6,587; `rundir.py` is 929
   (counted with `wc -l` this session).
   For swarmory: this is the opposite of goal 5. Inferred from the scope read: much of the weight is HF Jobs,
   Slurm, Spaces and model-server operations.

## Answer to the scope question

**How a researcher expresses a team design.**

| Design axis | Legion mechanism | Mechanism or prose |
|---|---|---|
| Team size | `agents.count`, `${N}` | mechanism |
| Specialization | `agents.roles.<name>.role_file`, per-role loop | prose in a role file |
| Communication | `resources.message_board` present or absent; `rules` | mechanism (rules unenforced on sandboxes) |
| Visibility | `channels`, `tools` allowlist, "no DMs" | mechanism plus prose |
| Triggers | `loop.every`, `loop.on`, `wake` | mechanism |
| Protocol | `team_file` | prose |
| Allocation | none; world refusals or chat claims | world code or prose |
| Shared artifacts | `resources.world`, `resources.hf_repo` | world code |

**How they vary one.** Edit one key, or set one `${VAR}`, or copy the spec to a sibling file. Launch under a new
`RUN_NAME` (a bucket keeps a swarm's name, `experiments/s3-maze/spec.yaml:3` read).

**What gets measured.** Harbor reward per agent, optional environment success, and activity rollups. Not measured
by legion in what I read: condition identity, replicates, solo baseline at equal cost, holdout score, checks used.

## Surprises

Things legion does well that swarmory should check itself against:

1. Per-value provenance of the rendered spec (`src/legion/specrender.py:128-149`). A condition hash with a readable
   diff falls out of this.
2. Per-agent HMAC tokens with no token table (`src/legion/world/protocol.py:151-155`).
3. `success` reported and `verification` confirmed are separate states, and status says `degraded` between them
   (`src/legion/status.py:106-112`).
4. Refusal text written for the model, with the wait in seconds (`src/legion/comms/tools.py:45-47`), and
   `retry_after_s` on world errors (`docs/world.md:181-182`).
5. `init` that is also the doctor and never overwrites (`src/legion/rundir.py:14-16`).
6. Two-phase world replace and parked mode (`src/legion/world/host.py:236-299`, `docs/world.md:275-289`).
7. A `final` round with reserved budget so agents leave a handoff (`experiments/pybot/spec.yaml:139-141`).
8. A linter for researcher-written tool services (`docs/world.md:351`).

Failure modes legion hit, by its own docs and comments:

1. Board rules not enforced on the backend the flagship experiment uses (`docs/comms.md:125-127`).
2. A declared rule that is never enforced, `threads: per_topic` (`docs/comms.md:123-124`), while `check_content`
   still contains the check (`src/legion/comms/tools.py:34-36`).
3. Merge queue skips the shared test past 60 s (`experiments/pybot/prompts/lanes/steward.md:7`).
4. Cost shows $0 with no `pricing` (`experiments/escape-room/README.md:23`).
5. Dashboard board pane fails with a 401 that nothing reports (`docs/comms.md:85-87`).
6. Reusing a board across runs lets another run's agents take over tokens (`docs/comms.md:127-129`).
7. Thread wakes are tracked per worker only (`src/legion/harbor/builtin/resources/message_board.py:706-708`).
8. Hooks from legion to the world were removed; a world must work without them (`docs/world.md:120-121`).
9. Per-agent rule counters reset on worker move (`docs/comms.md:124-126`).
10. Spawn-chain slot planning undercounts beyond depth one (`src/legion/rundir.py:345`, marked `shortcut`).

## What this means for the decision

Copy, small: rendered-spec provenance as the basis of the condition hash; the `dirty` bit; per-agent HMAC token;
the reported-then-verified success state; refusal messages with a wait; budget reserve for a final round;
idempotent init-as-doctor; the wake taxonomy as a hashed trigger parameter; a communication budget enforced at the
log; the two-token rule as a launch refusal.

Do not copy: a separate world service holding task state; a second spec dialect; ramp; live spec edits inside one
condition; prices typed by hand; board placement that fixes the worker count; peer approval as the record of
acceptance.

Keep from the tournament: the single log, the judge outside the agents' reach, claims as a primitive, the
instrument graft. Legion's experiment and coordination surface has none of the four.

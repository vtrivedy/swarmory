# legion: controller and lifecycle, design decisions

Reader scope: `ext/legion/src/legion/controller/` (store, state, reconcile, api, loop, spawn, health, jobs,
local, localrun) plus `README.md`, `AGENTS.md`, `docs/design.md`, `docs/loop.md`, `docs/spawn.md`,
`docs/health.md` and the text of `docs/architecture.svg`. Clone at `e04645b`.

The owner's goal: compare legion and msgboard with the tournament decision (proto/unified plus twelve grafts), keeping
swarmory's unique goals in view, and decide what to build. This file covers legion's control plane only.

Paths below are relative to `SP/ext/legion/` unless they start with `SP/`. Tags: **read** means I opened the code or
doc at that line. **inferred** means a conclusion drawn from read code that I did not execute. Nothing was run. No
model, token, Hub, Modal or Slurm call was made.

## The data shape in one paragraph

legion's controller is a desired-state reconciler. The authoritative state is a set of mutable SQLite rows (swarms,
types, agents, workers, commands, pending_prompts, loops, loop_agents, swarm_flags, controls, agent_tokens; 18 tables
at `src/legion/controller/store.py:30-207`, read). Beside it sits one append-only JSONL file per agent and one per
swarm, indexed by a line count so a cursor is a line offset (`store.py:1-7`, `store.py:969-1011`, read). The events
are observational: nothing is folded from them on restart. A reconcile pass every 5 s turns the stored spec into
agent rows, worker slots and job launches (`reconcile.py:216-255`, `reconcile.py:1061-1080`, read). A loop engine
ticks every second and writes prompts through the bulk-prompt path (`loop.py:594-636`, read). Workers long-poll for
commands and push heartbeats every 30 s; heartbeats are the truth for agent state (`design.md:49-56`,
`design.md:279-285`, read). The whole controller scope is 10,179 lines (`wc -l`, read). Unified's core is 717
(`SP/protos/DECISION.md:54`, read).

## Catalog

### D1. Core data model and source of truth

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 1.1 | SQLite in WAL mode, one connection guarded by an RLock, is the source of truth. Rows are updated in place. | `store.py:1-7`, `store.py:228-262` (read) | One process, small, shared by request handlers and the reconcile thread (stated `store.py:3-4`). | legion is state-sourced, so it cannot replay or audit a run from its log. The tournament chose a log that is the only write, with keyed append-if-absent (`SP/protos/DECISION.md:75-76`). Keep the log. Nothing here replaces it. |
| 1.2 | Per-agent append-only JSONL event files, a `event_index` line count, cursors as line offsets. Events never drive state. | `store.py:133-137`, `store.py:972-1011` (read) | Cheap long-poll cursors and a stream the bucket can hold verbatim (`design.md:287-291`, read). | Matches the shape of swarmory's per-agent transcript. In swarmory the log must also be the record; in legion it is a side channel. |
| 1.3 | Every effective apply bumps a `generation` and keeps the full spec, a diff and the source in `spec_history`. | `store.py:40-48`, `store.py:353-365`, `api.py:1001-1015` (read) | Auditable live edits (`legion update`). | A live edit changes the condition. If swarmory allows mid-run edits, the condition hash must be per generation and a replicate that spans two generations must be flagged, not pooled. |
| 1.4 | Agent and worker states are derived on read from heartbeat ages, not stored as a state machine. | `reconcile.py:118-159`, `design.md:223-236` (read) | Heartbeats are the only liveness evidence. Any route counts as "seen" because the Space edge throttles heartbeats with 429 (`reconcile.py:118-125`, read). | Deriving state from evidence on read is sound. Swarmory should derive agent state from log facts the same way. |
| 1.5 | An in-memory overlay `live` holds what the controller learned since the last heartbeat (admitted, working, idle). Lost on restart. | `api.py:725-729`, `api.py:1546-1577` (read) | Admission must not wait 30 s for a heartbeat; stated as "soft by about one heartbeat" (`api.py:1512-1513`, read). | A second, unlogged source of truth that decides who runs next. In swarmory any input to allocation must be a logged fact or a pure function of the log. |

### D2. Agent coordination and communication

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 2.1 | legion owns no messaging. The board is msgboard and shared state is a "world" HTTP service. legion "never decides what an agent should see". | `design.md:10-13` (read) | Separation: the controller schedules, others hold content. | The thing legion leaves out (who sees what, when) is swarmory's research variable. Nothing to copy; it confirms `deliver_at` belongs in swarmory's core (`SP/protos/DECISION.md:78`). |
| 2.2 | Board mentions reach the controller as worker `resource` events and become `wake(agent, "message_board.mention")`. | `api.py:762-778`, `api.py:1702-1704` (read) | One path for all wake sources (`loop.md:204-208`, read). | Wake sources as named, typed events fits graft 8 (closed verb and fact-kind schema). |
| 2.3 | Wakes coalesce: 2 s debounce, at most 10 s after the first, `wake.min_gap` 30 s, `wake.max` 10 per run. A wake is not a round by default. | `loop.md:204-226`, `loop.py:244-270` (read) | Measured failure: "in a thread of five agents each reply woke the four others ... `max_rounds` went on board chatter in minutes" (`loop.md:222-224`, read). | Real failure mode to design against. A wake rule in swarmory needs coalescing and a wake budget apart from the round budget, as a pure rule on logical time, and its parameters belong in the condition hash. |
| 2.4 | `notices: true` appends one line to the next round prompt naming mentions and replies since the last round, grouped and capped. | `loop.md:228-243` (read) | Wakes say why a prompt went out but fold into the next round under `turn_end`. | A cheap visibility arm (digest versus wake versus nothing) that swarmory can expose as one mechanism. |
| 2.5 | Long-poll via a Notifier that grabs the asyncio Event before checking, so no wake is lost; waits capped at 30 s. | `api.py:130-176`, `api.py:94` (read) | Stated "grab before checking: no lost wake" (`api.py:168`, read). | Correct pattern for swarmory's board long-poll. |
| 2.6 | Hierarchy: an agent may prompt its parent and its subtree only, through `spawn.*` tools. | `spawn.py:139-171`, `spawn.md:203-206` (read) | Leaders and children. | A ready-made "hierarchy" design arm. In swarmory it should be a capability rule, not a separate API. |
| 2.7 | Presence is not addressed in the controller beyond agent state from heartbeats. | `design.md:223-233` (read) | n/a | Not addressed. |

### D3. Work allocation and task model

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 3.1 | No task, claim or target model in the controller. Work is prompts to agent types. Each agent runs one Harbor task in its own Trial. Claims, when used, live in a world (`loop.md:14` prompt says "claim and paint"). | `design.md:8-13`, `README.md:5-8`, `loop.md:12-14` (read) | legion hosts swarms; the task decides the work. | Nothing to copy. Swarmory's claims path fold (graft 6) has no counterpart here. |
| 3.2 | Placement: fill worker slots in order, never move a placed agent, open slots on demand. A worker row is a stable slot whose job is replaced. | `reconcile.py:1-6`, `reconcile.py:550-587`, `design.md:43-45` (read) | Agents keep their workdir on one slot. | Fine for infrastructure. Placement is not a research variable in swarmory and should stay out of the core. |
| 3.3 | `max_working` admission per provider and per type, FIFO by oldest pending prompt across all workers. | `api.py:1413-1426`, `api.py:1468-1533`, `store.py:811-824` (read) | Free slots go to the oldest prompt, not to whichever worker polls first (`api.py:1504-1506`, read). | A concurrency cap changes outcomes, so it is part of the condition. Admission order must be a logged decision if it can differ between replicates. |
| 3.4 | Loop rounds: one loop prompt to one agent. Rounds count only on delivery; dropped or deferred prompts are taken back. | `loop.md:98-121`, `loop.py:694-700` (read) | `max_rounds` must mean delivered work. | Exactly the accounting an equal-cost comparison needs. Swarmory's meter should count delivered acts, not issued ones. |
| 3.5 | Spawn admission: per-type caps, depth, `limits.alive`, `spawned_total`, budget, crashloop, worker room; 409 with a closed `reason`. Repeated `key` returns the first child. | `spawn.py:42-52`, `spawn.py:177-245`, `spawn.md:45-69` (read) | Recursion ends by construction: no cycles, finite depth (`spawn.md:66-69`, read). | Spawn with an idempotency key is the same idea as graft 1. A closed refusal enum is graft 8's door. Worth copying if swarmory adds spawn as an arm. |

### D4. Agent runtime, harness abstraction and tools

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 4.1 | One harness: Harbor Trial running Pi. Adding a harness is one module plus one `HARNESSES` entry naming its wire API. | `README.md:12`, `registry.py:13-25`, `design.md:72-88` (read) | One seam the loader, controller, worker and CLI all read. | The registry shape fits goal 4. Swarmory needs Claude Code, Codex, pi and Deep Agents behind it; legion has only Pi, so it gives no evidence that the seam holds for other harnesses. |
| 4.2 | An agent is one long-lived Trial; each prompt is one Pi turn; prompts during a turn join the next turn. | `design.md:58-63`, `worker/agents.py:257-272` (read) | Keep sessions warm. | Turn joining makes "what the agent saw" depend on arrival timing. Swarmory must log the exact input of each turn as a recorded act (graft 5). |
| 4.3 | Tools are Python functions packed per run and called through `legion-tool` inside the Trial. | `README.md:160-182`, `design.md:123-133` (read) | Adding a tool needs no core change. | Same spirit as swarmory's tool injection. |
| 4.4 | Loop mode: `worker` re-prompts on turn end with no controller round trip; `controller` mode under `max_working` or a duration. Mode is recomputed every tick. | `loop.md:79-96`, `loop.py:10-17`, `loop.py:749-752` (read) | Worker mode avoids an idle gap; controller mode avoids starving queued agents (`loop.md:91-95`, read). | Two places that can emit prompts is two writers. Swarmory should keep one writer for all agent-facing acts (graft 2). |
| 4.5 | Sessions and workdirs sync to a bucket and restore on the next worker; a failed resume starts a fresh session and says so. | `design.md:92-99`, `design.md:308-309` (read) | Workers are disposable. | Useful product behavior for long runs. A fresh session after a failed resume changes the agent's state and must be visible in the record, which legion does with `session_restarted`. |

### D5. Isolation, sandboxing and trust boundary

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 5.1 | Per-agent token: HMAC of name and nonce under a key derived from the controller token. The store holds only a hash and the nonce. Removing the agent revokes it. | `spawn.py:8-12`, `spawn.py:71-114` (read) | Re-derivable on every assign without storing secrets. | Good identity primitive. |
| 5.2 | The token never enters the agent's container. Each Trial mounts its own Unix socket; "the socket, never the request, decides whose token is used". | `spawn.md:198-201`, `spawn.md:271-275` (read) | Agents cannot claim another identity. | The right shape for swarmory's capability boundary: identity bound to transport, so an agent cannot forge `by`. Pairs with graft 2 (kernel stamps the envelope). |
| 5.3 | Agent token scope is a closed `match` on (method, route): self, subtree, prompt parent. Everything else is 403. | `spawn.py:139-171`, `api.py:805-827` (read) | Small, explicit allow-list. | Copy the form: a closed table of verbs per capability, parsed at the door. |
| 5.4 | Each worker job receives the full controller token `LEGION_TOKEN` as a secret. | `reconcile.py:841`, `design.md:40-41` (read) | Workers call worker routes. | A worker compromise is controller admin. The Trial container is the only real boundary (inferred). Swarmory should give workers a scoped token, not the root one. |
| 5.5 | Fencing: each launch gets an incarnation token; requests from a replaced job get 409. A worker that sends no incarnation is trusted. | `reconcile.py:825-827`, `api.py:1408-1411`, `api.py:1602-1629` (read) | A parked poll from an old job must not take the new job's commands. | Fencing is right. The opt-out is a hole; in swarmory it should be mandatory. |
| 5.6 | Inference key enters every agent container. legion splits HF tokens so the in-container key has no Jobs, Space or bucket rights. | `README.md:50-71`, `reconcile.py:842-847` (read) | Least privilege for the key agents can read. | Conflicts with subscription-first and with metering outside the agent. Swarmory should keep the credential in a gateway the agent calls, not in the container. |
| 5.7 | Status page and `/healthz` require no auth. | `design.md:242-243` (read) | Hosting proxy may add its own. | Fine for local; not for a shared Modal run. |

### D6. Verification, scoring and the gate

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 6.1 | legion has no scoring gate of its own. Harbor's verifier gives a per-trial reward. | `docs/architecture.svg` text "TASK VERIFIER / REWARD / TRIAL RESULT" (read), `loop.md:383-386` (read) | Scoring belongs to the task. | Not addressed in the controller. Swarmory's judge is core; legion offers nothing to replace it. |
| 6.2 | `stop_on_success`: an operator-owned `success_check` runs in a trusted sidecar (not `main`), read-only, bounded, independent of agent-owned files; errors never count as success. | `loop.md:346-380` (read) | Environment success is distinct from agent claims. | Same principle as the tournament gate: the verdict comes from a process the candidate does not control (`SP/protos/DECISION.md:96`). |
| 6.3 | Success is accepted only from worker heartbeat evidence whose `trial_id` matches the agent's trial, "never model/transcript events". First success wins and is stored; the decision survives restarts and cannot be resumed. | `loop.py:431-466`, `loop.md:377-380` (read) | Forgery resistance. | Copy the rule as a test: a success fact is accepted only from the judge's channel, keyed to the attempt id. |
| 6.4 | A winner "passes verification only with native `reward == 1` and no trial exception"; failures are shown. | `loop.md:383-386`, `loop.py:454-463` (read) | Environment success and verifier success can disagree. | Two-signal reporting is good. Neither signal is a holdout. |
| 6.5 | No holdouts, no replicates, no baseline. | Not present in `design.md`, `loop.md` or `api.py` routes (`design.md:245-268`, read) | legion is a host, not an instrument. | Not addressed. Swarmory's sealed holdout and solo best-of-k baseline are unique. |

### D7. Experiment specification and extensibility

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 7.1 | A Harbor spec compiles into a `SwarmSpec`: one type per role. Inner blocks are `extra: forbid`; `SwarmSpec` and `TypeSpec` drop unknown keys. | `design.md:67-70`, `design.md:172-179` (read) | Typos refused in blocks. | Dropping unknown top-level keys lets a typo silently change nothing. Swarmory should refuse unknown keys everywhere, since a silent no-op corrupts a comparison. |
| 7.2 | Apply validates before storing: namespace, compute kind, type ownership, worker caps, tools, loop refusals, naming, fixed Harbor fields, inference pin, comms, world. `dry_run` returns the resolved spec and the agents it would delete. | `api.py:910-1019` (read) | Refuse before launching anything. | `dry_run` resembles graft 12 (`try`), but it checks infrastructure, not whether a mechanism fired. |
| 7.3 | Live re-apply: loop, budget and most type fields change at the next tick or turn boundary; a running Harbor type's task, tools and instructions are frozen. | `api.py:967-978`, `loop.md:146-159`, `design.md:282-284` (read) | Steering a long run. | Steering is goal 3. For goal 1 any live change must start a new generation in the record (see 1.3). |
| 7.4 | Extensibility seams: harness, compute backend and server starter registries; tools as functions; worlds as external HTTP services (World API v1). No in-process mechanism plugin for coordination rules. | `registry.py:1-45`, `design.md:72-88`, `design.md:128-133` (read) | Keep the controller closed; put behavior in services. | A coordination mechanism in legion is a world: a separate service with its own clock and state. The tournament measured that long-lived mechanism processes are nondeterministic and 5 to 8 times larger than pure rules (`SP/protos/DECISION.md:63-67`, `SP/protos/DECISION.md:100`). Keep swarmory's pure-rule mechanisms. |
| 7.5 | Varying one choice is editing YAML and launching again. No condition hash, no assignment, no replicate count. | `README.md:106-129` (read) | Product, not instrument. | Not addressed. Swarmory's lab (graft 10) is unique. |

### D8. Durability, restart, idempotency and replay

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 8.1 | Checkpoint: SQLite online backup plus event files to a bucket every 60 s and on SIGTERM. The final push uploads only appended bytes as tail parts. Restore runs before the store opens and deletes a stale WAL. | `state.py:1-28`, `state.py:109-146`, `state.py:176-251`, `main.py:172-175` (read) | Job-mode disk does not survive. | The loss window is the sync interval (`state.py:10-11`, read). Effects in that window are redone or lost. This fails goal 6 (no duplicated effects). Swarmory's append-if-absent log is stronger. |
| 8.2 | After restore, `repair_events` cuts each event file back to the indexed line count and drops a torn last line. | `store.py:307-324` (read) | Snapshot first, files second, so files may run ahead. | Good discipline: on restart, trust the index and trim the tail. Swarmory's log needs the same torn-line rule. |
| 8.3 | Controller restart re-adopts live jobs by label and cancels duplicates for a slot. | `reconcile.py:1018-1058` (read) | Jobs outlive the controller. | Relevant to a Modal backend: re-adopt by label, cancel extras. |
| 8.4 | Many operations are idempotent by construction: re-sent assign is a spec update; `loop_start` is idempotent; bulk prompts with `skip_pending` never stack; spawn `key`; deferred prompts roll back their round. | `reconcile.py:993-1012`, `loop.md:89-90`, `api.py:1309-1344`, `spawn.py:187-191`, `loop.md:117-121` (read) | Stated per site. | Good patterns, but each site carries its own rule. The tournament put one rule in one place (keyed append-if-absent, graft 1). Prefer that. |
| 8.5 | Commands are at-least-once: deleted in a background task after the response goes out. | `api.py:1638-1642`, `design.md:275-277` (read) | Never lose a prompt. | The worker does not dedupe by `prompt_id`; it only records the id (`worker/agents.py:263-264`, read). A lost response can redeliver a prompt (inferred). |
| 8.6 | Event batches carry no id. The worker retries the events POST on read timeouts and 5xx by default. | `models.py:1811-1830`, `worker/main.py:243-278`, `worker/main.py:302-305` (read) | n/a | A batch processed before a timed-out response is appended twice (inferred). Swarmory's keyed append avoids this. |
| 8.7 | Token counters are cumulative per agent; if a model's counters go backwards, the old values fold into a base. An empty map is "not known yet" and is not folded. | `store.py:699-731` (read) | Stated failure they hit: folding an empty map "counted every restored agent twice" (`store.py:704-706`, read). | Cumulative counters with fold-on-reset are a sound meter shape. |
| 8.8 | Interrupted turns get a `turn_interrupted` event and the type's `resume_prompt` after restore. The turn is not replayed. | `reconcile.py:773-787`, `design.md:117-121` (read) | Agents are non-deterministic; re-prompt instead. | Matches graft 5 in spirit: never re-run an agent. legion has no recorded-acts log, so it cannot reconstruct the cut turn's effects. |
| 8.9 | In-memory only: the wake queue, the admission overlay, 30 s health samples. | `loop.md:161-162`, `api.py:725-729`, `health.md:64` (read) | Cheap. | Each is state lost on restart that can change what happens next. Swarmory should log wakes as facts. |
| 8.10 | Local runs never resume: each launch is a new run directory, and local workers exit when the controller process dies. | `docs/local.md:178-182`, `localrun.py:110-116`, `local.py:150-154` (read) | No orphans. | Weaker than goal 6 for the laptop path, which is swarmory's main path. |
| 8.11 | No replay. State is overwritten rows; events are not folded. | `store.py:264-268`, `store.py:699-731` (read) | n/a | Not addressed. Replay and audit stay unique to swarmory. |

### D9. Infrastructure, deployment and scale

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 9.1 | Compute is a four-method `JobsClient` protocol (launch, inspect, cancel, list) with HF Jobs, local subprocess and Slurm implementations. Local speaks the same protocol so the reconcile loop is unchanged. | `jobs.py:104-121`, `registry.py:27-33`, `local.py:1-13` (read) | One seam. | A clean seam for swarmory's local and Modal backends. Four methods is enough. |
| 9.2 | Packing: `agents_per_worker` 50, `max_working_per_worker` 20; worker lifetime 24 h plus up to 4 h jitter; drain 10 min before deadline; relaunch at once. | `design.md:49-56`, `design.md:110-115`, `design.md:177` (read) | Spread expiries; restore cost. | Long-run product concerns. Not needed for swarmory's first research runs. |
| 9.3 | Launch rate limiting per window; one `list_jobs` instead of N inspects above 10 non-fresh workers; event ingestion capped at 8 slots with 503 and `Retry-After`. | `reconcile.py:58`, `reconcile.py:223-239`, `api.py:98-101`, `api.py:1672-1686` (read) | Backend and controller limits. | Scale evidence by construction, not a load-test report. |
| 9.4 | Measured limit: parsing a large spec on every heartbeat "saturates the controller at ~1,000 agents"; fixed with an LRU cache keyed by the stored JSON. | `store.py:23-26` (read) | Stated. | A known scale cliff. Swarmory should parse the spec once per generation. |
| 9.5 | Bootstrap mode: a stock image installs uv and the legion wheel from a bucket at job start, about 10 s. | `jobs.py:20-70` (read) | No prebuilt image. | Modal images make this unnecessary for swarmory. |

### D10. Inference, cost and metering

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 10.1 | Inference block: HF router (default), your own OpenAI-compatible `urls` with rendezvous hashing per agent, or vLLM servers legion starts on HF Jobs. Each type's model and price are pinned into the spec at apply. | `design.md:201-221` (read) | Reproducible pricing and endpoints. | Pinning model, context window and price into the stored spec is right for conditions. |
| 10.2 | Price table: unknown models are "priced high, not free" ($15/$75 per M). | `prices.py:1-40` (read) | Fail safe on budgets. | Copy. |
| 10.3 | Cost grows by the price of new tokens only; a price change applies from then on and never reprices history. | `design.md:293-297`, `store.py:724-730` (read) | Stable totals. | Sound. Swarmory should store tokens as the primary meter and derive cost, so a price fix can recompute. |
| 10.4 | Two-phase budget stop: at `budget - sum(final.reserve_usd)` loops stop and final rounds run; at `budget` every agent gets `stop` and prompts return 409. Overshoot is bounded by about one heartbeat of spend. | `loop.md:128-144`, `loop.py:638-692` (read) | Leave room to submit a final answer. "Per-call booking" is listed as not done (`loop.md:340-342`, read). | The final reserve is a good product feature. Heartbeat-granular cost is too coarse for equal-cost arms; swarmory needs per-call metering at a gateway. |
| 10.5 | Keys only. Subscription use is not addressed. | `README.md:45-75` (read) | HF-centric. | Not addressed. Goal 4's subscription-first path has no counterpart. |

### D11. Observability, viewer, reports, measurement and analysis

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 11.1 | Health sampler every 30 s: world probe, vLLM metrics, worker memory slope, tool error rates, stuck agents, ramps, tokens per hour; alerts from one snapshot body. | `health.md:1-68`, `health.py:1-20`, `health.py:706-743` (read) | Ops visibility at hundreds of agents. | Ops, not research measurement. Useful as viewer panels. |
| 11.2 | `legion status` prints a verdict first (FAILING exit 1, DEGRADED, OK) then details; `--watch`, `--json`, `--events --follow`. | `health.md:132-172` (read) | One line answers "is it working". | Copy the verdict line and exit codes into swarmory's CLI. |
| 11.3 | Hourly per-agent rollups and 5-minute state buckets as JSONL, rewritten whole for the open hour, mirrored to the bucket. | `health.md:79-121` (read) | A viewer can draw per-agent lanes. | A good shape for swarmory's viewer lanes, derived from the log rather than sampled. |
| 11.4 | Event names normalized to one schema `{name, ts, swarm, agent?, type?, worker?, data}`; stored events are never rewritten. | `health.md:167-200` (read) | Resume reads stored events. | Agrees with swarmory's envelope (graft 2). |
| 11.5 | Run bundle: `run.json` (spec with secret-looking env redacted, totals, per-agent cost) and `events.jsonl` merged by time. | `localrun.py:1-16`, `localrun.py:135-142`, `localrun.py:291-350` (read) | A portable result. | Swarmory's run record should be this plus the condition hash. Redacting by name regex is a weak guard (inferred). |
| 11.6 | No statistics, CIs, replicates or comparisons. | Not present in scope (read) | n/a | Not addressed. |

### D12. Ease of use

| # | Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|---|
| 12.1 | `uv sync`, then `legion launch spec.yaml`, `legion status`, `legion stop`. Examples folder; copy one and edit `spec.yaml`. | `README.md:24-129` (read) | One spec file. | The bar for swarmory's first run. |
| 12.2 | The headline example needs two fine-grained HF tokens, paid sandboxes and a per-run Space name. A local Docker quickstart needs fewer. | `README.md:45-100` (read) | Least privilege. | Swarmory's first run should need no account beyond the Claude login. |
| 12.3 | Refusals carry a closed `reason`; launch warns when an `on:` source can never fire. | `spawn.md:185-186`, `loop.md:224-226` (read) | Debuggability. | Copy: refuse with a reason, warn on a mechanism that cannot fire (graft 12 does this at run time). |
| 12.4 | README warns the CLI, spec and APIs change without deprecation. | `README.md:14-18` (read) | Alpha. | Same stance as swarmory (no backwards compatibility). |
| 12.5 | Test policy: no tests by default, prefer one tiny real run, no mocks of legion's own objects. | `AGENTS.md:30-53` (read) | Tests that pass when code changes are worthless. | Matches the owner's rule (few key tests, then real runs). |

## Surprises

1. Measured wake storm. Board replies woke every teammate and spent `max_rounds` in minutes. Their fix is coalescing
   plus a wake budget separate from rounds (`loop.md:222-224`, read).
2. The success rule matches swarmory's gate principle. Evidence comes only from the worker heartbeat, keyed to the
   trial id, never from transcripts (`loop.py:431-466`, read).
3. Identity is bound to a per-agent Unix socket, so no token enters the container (`spawn.md:271-275`, read). This
   is cleaner than passing a token to the agent.
4. Rounds count only on delivery, and dropped prompts are taken back (`loop.md:98-121`, read). This is the accounting
   an equal-cost comparison needs.
5. A bug they hit and fixed. Folding an empty token map counted every restored agent twice (`store.py:704-706`,
   read).
6. A scale cliff they hit. Parsing the spec per heartbeat saturated the controller near 1,000 agents
   (`store.py:23-26`, read).
7. A failure mode they hit. The Space edge throttled heartbeats with 429 while other routes passed, so liveness now
   counts any route (`reconcile.py:118-125`, read).
8. Duplicate effects are possible. Event batches have no id and are retried on read timeout (`models.py:1811-1825`,
   `worker/main.py:243-305`, read; duplication inferred). Prompts are at-least-once with no worker dedupe
   (`api.py:1638-1642`, `worker/agents.py:263-264`, read; duplication inferred).
9. Incarnation fencing is optional. A worker that sends no incarnation is trusted (`api.py:1408-1411`, read).
10. Every worker holds the full controller token (`reconcile.py:841`, read).
11. Local runs cannot resume. A killed laptop run is a new run (`docs/local.md:178-182`, read).
12. Size. The controller alone is about 10,200 lines and `api.py` is 1,752, against unified's 717-line core
    (`SP/protos/DECISION.md:54`, read). legion's complexity buys hosting at hundreds of agents across HF Jobs and
    Slurm, not research power.

## What this means for the build

Copy into swarmory, each as a small rule or seam, not as legion's code:

| Idea | legion source | Where it lands in the tournament plan |
|---|---|---|
| Wake coalescing with a wake budget apart from rounds, on logical time | `loop.md:204-226` | A pure mechanism over `deliver_at` (graft 4), parameters in the condition hash |
| Count rounds and cost only on delivery; take back undelivered ones | `loop.md:98-121` | The meter in unified's core |
| Identity bound to transport (per-agent socket), HMAC token stored as hash | `spawn.py:71-114`, `spawn.md:271-275` | Graft 2 (kernel stamps `by`) and graft 7 (box) |
| Closed (method, route) capability table per agent | `spawn.py:139-171` | Graft 8 (closed verb schema) |
| Mandatory incarnation fencing for every worker and agent process | `api.py:1408-1411` | Restart path, graft 5 |
| Success evidence only from the judge channel, keyed to the attempt id | `loop.py:431-466` | Graft 7 (judge in its own process) |
| Four-method compute protocol; re-adopt jobs by label on restart | `jobs.py:104-121`, `reconcile.py:1018-1058` | Local and Modal backends |
| Unknown models priced high; tokens primary, cost derived; final-round reserve | `prices.py:35-40`, `store.py:724-730`, `loop.md:128-144` | Meter and budgets |
| Trim a torn log tail to the index on restart | `store.py:307-324` | Log restart path |
| Status verdict line with exit codes; stuck detection | `health.md:132-145` | CLI and viewer |

Do not copy:

| Idea | Why |
|---|---|
| Mutable SQLite rows as the source of truth | No replay or audit (goal 6, goal 1) |
| Snapshot every 60 s as durability | Up to 60 s of effects redone or lost (`state.py:10-11`) |
| In-memory overlays that steer allocation | Unlogged inputs make replicates incomparable |
| Coordination behavior in external "world" services | Long-lived mechanism processes were rejected on measured nondeterminism (`SP/protos/DECISION.md:100`) |
| Inference keys inside agent containers | Conflicts with subscription-first and gateway metering (goal 4) |
| A Kubernetes-style reconciler with lifetimes, rotation, ramps and drains | Hosting features for 24-hour, 1,000-agent runs; about 10k lines against a 900-line core cap (`SP/protos/DECISION.md:71`) |

## Principles applied

- **Model the Domain.** I named legion's data shape first (mutable rows plus an observational stream) and judged each
  decision against swarmory's shape (a log folded into state). That split decides most "do not copy" rows.
- **Make Operations Idempotent.** I checked each restart path for "what if this ran twice". That surfaced the event
  retry and prompt redelivery duplicates (8.5, 8.6) and the 60 s loss window (8.1).
- **Separate Before Serializing Shared State.** legion serializes all writes through one locked SQLite connection
  (`store.py:228-262`) and has two prompt writers (worker-mode and controller-mode loops, 4.4). Swarmory's single
  kernel writer is the cleaner answer.
- **Laziness Protocol.** The "do not copy" table rejects legion's hosting layer. Each "copy" row is a rule of a few
  lines inside the planned core, not a module.

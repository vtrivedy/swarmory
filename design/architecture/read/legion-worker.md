# legion agent runtime: design decision catalog

Goal restated. The owner wants legion and msgboard compared against the tournament decision (proto/unified plus
twelve grafts) so they can decide what swarmory builds. This file covers one slice: legion's agent runtime (worker,
Harbor integration, tools, isolation, registry, models) and exactly how it uses Harbor tasks and verifiers.

Scope read: `src/legion/worker/` (main, agents, adapters, harbor, tools, loop, events and sync headers),
`src/legion/harbor/` (agent, launch, harnesses/pi, envs, networking, resources, results, spec, config, sources,
instructions, tools/, builtin/), `src/legion/isolation.py`, `src/legion/tools/`, `src/legion/registry.py`,
`src/legion/models.py` (TypeSpec, HarborSpec, Inference, Event, commands), `docs/tools.md`, `docs/tasks.md`,
`docs/local.md`. Paths below are relative to `SP/ext/legion`. Commit e04645b, 2026-11-25, 666 commits (ran `git log`).

Evidence marks: **read** = I opened the lines. **ran** = I executed a command (grep or git only; no tests, no model).
**inferred** = my conclusion, not stated in the code. Nothing here was run against a model or a container.

Principles applied (leaves read this session): Model the Domain (name each data shape before judging it), Laziness
Protocol (prefer deletion; do not import a second mechanism where one exists), Boundary Discipline (where guards
sit), Make Operations Idempotent (restart and retry behaviour), Separate Before Serializing Shared State (per-agent
copies against a shared repo).

## The one-paragraph picture

A legion worker is one OS process that hosts up to 50 agents. Each agent is one long-lived Harbor `Trial`. The
Trial's agent class is `LegionPi`, a subclass of Harbor's installed Pi agent that turns Harbor's "run once" into a
turn server: one `pi` CLI call per prompt, `--continue` after the first. Harbor owns the container, the task files,
the tool install hook and the verifier. Legion owns prompts, loops, budgets, sync and restart. The verifier runs
once, when the Trial is closed. There is one harness (Pi), one wire API (OpenAI chat completions), and no judge that
scores intermediate work.

## How Harbor tasks and verifiers are used, step by step

| Step | What happens | Evidence |
|---|---|---|
| Pin | `harbor[e2b]==0.25.0` is a hard pin. | `pyproject.toml:17` read |
| Task format | A task is `tasks/<name>/{instruction.md, task.toml, environment/Dockerfile, tests/test.sh, solution/}` in an HF dataset repo. | `docs/tasks.md:24-40` read |
| Task source | `task.repo` must be `https://huggingface.co/datasets/<org>/<name>`. Nothing else validates. | `src/legion/harbor/config.py:34-46` read |
| Resolve | The repo revision is resolved to a 40-hex commit before discovery, then the task entry's own ref is resolved too. The selector must match exactly one task. | `src/legion/harbor/sources.py:31-44`, `:47-52`, `:55-67` read |
| One task or one per agent | A string selector gives every agent the same task. A list gives agent k the k-th task, and needs `naming: consecutive-id`, no roles, and `agents.count == len(list)`. | `src/legion/harbor/sources.py:79-97`, `docs/tasks.md:76-94` read |
| Download | The worker downloads the pinned task once per worker (`HarborHost.prepare`). | `src/legion/worker/harbor.py:113-122` read |
| Trial config | `build_trial_config` fills Harbor's `TrialConfig`: task, agent `pi`, model id unparsed, base URL, key name, `openai_chat_completions`, agent env, `extra_allowed_hosts`, `extra_instructions`. | `src/legion/harbor/launch.py:75-119` read |
| Agent swap | The worker sets `import_path = "legion.harbor.agent:LegionPi"` and its own environment subclasses. | `src/legion/worker/adapters/harbor.py:335`, `:350` read |
| Start | `Trial.create(tc)`, attach Pi setup hook, attach tool setup hook, then `trial.run()` as a background task. The adapter waits for `channel.ready`. | `src/legion/worker/adapters/harbor.py:379-412` read |
| Turns | First turn sends `instruction + "\n\n" + prompt` through Harbor's `Pi.run`. Later turns call `resume`. Prompts queued during a turn are joined. | `src/legion/harbor/agent.py:158-162`, `:229-232`, `:207-212` read |
| Verifier | `LegionPi.run()` returns when the channel closes, on `trial_hours`, or after 3 failed turns. Harbor then runs the task's verifier and stops the environment. | `src/legion/harbor/agent.py:12-15`, `src/legion/worker/adapters/harbor.py:177-183` read |
| Verifier budget | Drain and unassign give the verifier 300 s, then cancel the Trial unverified. Preemption cancels at once, unverified. | `src/legion/worker/agents.py:58`, `:682`, `:689`; `src/legion/worker/main.py:917-919` read |
| Reward | The reward is Harbor's `verifier_result.rewards`. The upstream launcher copies it into `run.json`; no reward marks the participant failed. | `src/legion/harbor/launch.py:246-248`, `:279-296` read |
| Keeping results | With `LEGION_RESULTS_DIR` set, `result.json`, `config.json`, `verifier/` and `steps/*/verifier` are copied out of the worker's node-local root. | `src/legion/worker/harbor.py:36-44`, `:47-61`; `src/legion/worker/adapters/harbor.py:479-482` read |
| Early success | Optional `success_check`: a command run every 30 s in a named task sidecar, never the service `main`. Its result is `verification: pending` until the Harbor verifier returns `reward == 1` with no exception. | `src/legion/harbor/config.py:132-143`; `src/legion/worker/adapters/harbor.py:414-453`, `:466-472` read |

## D1 Core data model and source of truth

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Per-agent state is a small Pydantic record (`session_id`, turn counters, tokens by model, loop round, last summary) saved as JSON by write-then-rename. | `src/legion/worker/agents.py:70-79`, `:190-194` read | Stated: "What must survive a worker change". | Same shape swarmory needs per agent. It is a snapshot, not a log, so it cannot be replayed. |
| The event stream is telemetry in pi session format v3: a header line, then entries chained by `parentId`, ids = first 8 hex of sha256(`swarm/agent/n`). | `src/legion/worker/events.py:1-12`; `src/legion/models.py:1811-1825` read | Reuses Pi's on-disk format so one viewer reads both. | Deterministic ids are worth copying for replay. Tying the neutral event schema to one harness's format works against goal 4. |
| While a restore is in flight "the bucket copy is the truth". No push runs before setup finishes. | `src/legion/worker/agents.py:704-713`; `src/legion/worker/sync.py:31-37` read | Stated: a half-restored workdir must not overwrite the bucket. | The authority is a mutable file mirror. Swarmory's unified design keeps an append-only log as authority, which serves goal 6 better. |
| The Harbor run manifest (`run.json`) is one JSON document rewritten atomically after every participant change. | `src/legion/harbor/launch.py:183-209`, `:216-217`; `src/legion/harbor/results.py:13-16` read | Simple, crash-safe single file. | Fine for a run summary. Not a substitute for a log. |

Controller SQLite is the scheduler's authority (`docs/local.md:123` read). It is outside this scope.

## D2 Coordination and communication

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The board is not core. It is a `Resource` plugin plus a tool module, reached from the agent's shell with `legion-tool message_board.post --json ...`. | `src/legion/harbor/builtin/tools/message_board.py:28-142`; `src/legion/harbor/instructions.py:54-74` read | A shell CLI works in any container and with any harness. | Strong fit for goal 5 and goal 4. A communication design becomes one resource file plus one tool file. |
| Twelve board tools, plus `react`, `doc`, `edit_doc` in a second module. `post` takes a `request_id` for retries. `wait` is one long-poll of at most 25 s. | `src/legion/harbor/builtin/tools/message_board.py:50-60`, `:119-126`; `src/legion/harbor/builtin/tools/message_board_extra.py:20-36` read | Idempotent post, bounded poll. | Copy the idempotency key on post. |
| Wakes come from one operator-side poller per worker, not from agents polling. It classifies each message as `mention`, `thread` or `channel` and emits to the matching agents. The worker forwards it as a `resource` event and the controller turns it into a prompt. | `src/legion/harbor/builtin/resources/message_board.py:705-754`; `src/legion/worker/main.py:543-547` read | Idle agents cost no tokens. | This is the trigger axis swarmory wants to vary. The `wake:` list is a one-line design variable. |
| Board rules are enforced by a per-agent Unix-socket proxy on the worker. It opens only listed routes, checks content and rate, caps in-flight calls at 8, and holds the agent's token so it never enters the container. | `src/legion/harbor/builtin/resources/message_board.py:15-22`, `:83-92`, `:487-515`, `:756-771` read | The agent cannot name itself or reach admin routes. | Same idea as a capability proxy. Good pattern for swarmory's trust boundary. |
| Admitted gaps: rule counters reset when an agent moves workers; `threads: per_topic` is not enforced; with `transport: http` no rule is enforced. | `src/legion/harbor/builtin/resources/message_board.py:19-22`, `:779-791` read | Marked `shortcut:` in the code. | A design that claims a rule but does not enforce it corrupts a comparison. Swarmory should record "enforced: yes/no" in the condition. |
| Child agents: `spawn.spawn/prompt/status/remove` through a per-agent socket. The socket names the caller; the request cannot. `spawn` takes an idempotency `key`. | `src/legion/harbor/builtin/resources/spawn.py:1-10`; `src/legion/harbor/builtin/tools/spawn.py:35-58`; `src/legion/worker/main.py:330-351` read | Identity comes from the transport. | Copy "identity from the socket, not the payload". |

Presence: not addressed in this scope. The roster is static text in the instructions (`src/legion/harbor/instructions.py:39-49` read).

## D3 Work allocation and task model

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The unit of work is one Harbor task per agent. Each agent works on "your own isolated copy of this task". "Files are not shared." | `src/legion/harbor/instructions.py:31`, `:47-49` read | Harbor Trials are independent by construction. | This is the largest difference. Legion studies communication between agents solving parallel copies. Swarmory's product goal needs agents to build one shared result. Do not adopt this task model. |
| No issue, claim or reservation primitive in the runtime. Claiming is a convention: react to a message, or a protocol hint in `team.md`. | `src/legion/harbor/builtin/tools/message_board_extra.py:20-23`; `docs/tasks.md:167-169` read | Keeps the core free of allocation policy. | Matches goal 5. The tournament's claims graft is still needed because swarmory shares one tree. |
| Work is driven by prompts. A worker-side loop re-prompts at `turn_end` until rounds, deadline, or 3 errors. Transient failures back off with jitter up to 20 times. | `src/legion/worker/agents.py:49-65`, `:601-644` read | Agents wait for prompts by default (`docs/local.md:74-75` read). | The loop is a trigger policy. Keep it as a replaceable policy, not core. |
| Sharing code needs a separate resource (`hf_repo`: git checkouts and HF dataset PRs). Reviews there are "advisory, not access controls". | `src/legion/harbor/builtin/tools/hf_repo.py:1`; `src/legion/harbor/builtin/resources/hf_repo.py:1-22` read | Shared state is opt-in. | Confirms legion has no gate on shared work. |

## D4 Agent runtime, harness abstraction and tools

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| A five-method adapter protocol: `start(workdir, session_id, spec, env) -> session id`, `send(text)`, `stop()`, `events()`, `session_files(session_id)`. Six event kinds: `turn_started`, `message`, `usage`, `turn_ended`, `error`, `exited`. | `src/legion/worker/adapters/base.py:19-41`, `:61-89` read | Small seam; resume is a typed failure (`ResumeError`). | The right size for swarmory's harness seam. `session_files` is the piece that makes restart portable. |
| Only one harness exists. `HARNESSES` has one entry, `harbor`, and the Harbor spec's `harness` is `Literal["pi"]`. Messages are "pi-format". | `src/legion/registry.py:20-25`; `src/legion/harbor/config.py:148`; `src/legion/worker/adapters/base.py:27` read. `grep -il "claude\|codex" src/legion` matches only `controller/prices.py` (ran) | Harbor installs Pi in the task container; open models through one API. | Fails goal 4. Swarmory cannot take this runtime as is. Take the seam, write the adapters. |
| Harbor's one-shot agent is turned into a turn server by subclassing `Pi` and blocking in `run()` on a prompt queue. | `src/legion/harbor/agent.py:108`, `:136-185` read | Reuses Harbor's install, env and verifier path unchanged. | Clever, but it couples session lifetime to Trial lifetime and reaches into a private flag (`self._resume`, `agent.py:137-139`). Fragile across Harbor versions. |
| Tools are plain Python functions. The schema comes from type hints and the docstring. The bundle is a deterministic tar with pure-Python deps, hashed. It is unpacked at `/opt/legion-tools` by an `AGENT_START` hook and smoke-tested with `legion-tool --list`. | `src/legion/harbor/tools/runner.py:29-80`, `:128-153`; `src/legion/harbor/tools/bundle.py:27-123`; `src/legion/harbor/tools/setup.py:11-35` read | Stated: "Adding a tool does not require changing the controller or CLI" (`docs/tools.md:5`). | Best idea in this scope for goals 4 and 5. A shell CLI plus generated instructions needs no per-harness tool plumbing. The bundle sha is a ready input to a condition hash. |
| Tools declare `REQUIRES = ["resource"]`; launch refuses a tool whose resource is not configured. | `src/legion/harbor/tools/bundle.py:83-89`; `src/legion/harbor/resources.py:22-26` read | Fail at launch, not mid-run. | Copy. |
| Resources are one file each with a `Resource` class: `start`, `bind(agent) -> {env, mounts, allowed_hosts, metadata}`, `wait`, `export`, `stop`, and optional `add`, `remove`, `watch`. | `src/legion/harbor/resources.py:39-45`, `:62-169` read | A mechanism is a managed service plus a per-agent binding. | This is the pi-extension-like seam goal 5 asks for. `bind` returning env and mounts is harness-neutral. |
| Sessions: after each turn the Pi session files are copied to the worker with write-then-rename. On restart they are uploaded and the first turn uses `--continue`. If that fails, a fresh session starts with a prompt saying the old transcript is gone. | `src/legion/harbor/agent.py:297-319`; `src/legion/worker/agents.py:82-85`, `:337-344` read | Resume is best-effort with a defined fallback. | Copy the fallback path. Note what is lost below (D8). |
| Two tool systems coexist: `legion.harbor.tools` (module.function, shell CLI) and `legion.tools` (folder tools with an injected `Context`). | `src/legion/tools/__init__.py:1-8`; `src/legion/tools/spec.py:47-56` read | History: a swarm-spec path and a Harbor path merged (inferred). | Laziness Protocol: swarmory should have one. |

## D5 Isolation, sandboxing and trust boundary

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One container per agent, on docker, podman, HF Sandbox or E2B. One network per Trial on docker and podman, with a /24 chosen to avoid host and VPN routes. | `src/legion/harbor/config.py:112-113`; `src/legion/harbor/networking.py:38-101`; `src/legion/worker/adapters/harbor.py:366-376` read | Stated: docker's default pools run out after about 30 compose projects. | Per-agent containers suit parallel copies. For one shared tree swarmory still needs a judge outside every agent container. |
| Local container networking needs Linux. Start raises on any other platform or a remote engine. | `src/legion/harbor/networking.py:60-65` read; `docs/local.md:193-194` read ("not yet on macOS") | Uses `ip route`. | The owner works on macOS (platform darwin). Legion's docker path would not run locally for them without change. |
| The inference key is placed in the agent container's env. Remote runs refuse `HF_TOKEN` as that key so the infrastructure token never reaches a container. | `src/legion/harbor/launch.py:108-111`; `src/legion/harbor/spec.py:321-332` read | No gateway; separate the tokens instead. | Agents hold a raw provider key. Swarmory's gateway is stronger for metering (goal 1) and for subscription-first (goal 4). |
| Secrets are kept off process argv by rewriting `compose exec -e NAME=value` to `-e NAME`. | `src/legion/harbor/envs.py:23-54` read | Other users on a shared node can read argv. | Relevant only on shared hosts. |
| The harness env is an allow-list: declared secrets, `spec.env`, the inference key. The worker's own token is blanked. | `src/legion/worker/agents.py:300-316`; `src/legion/worker/main.py:598-610` read | Least privilege by construction. | Copy. |
| Error text is redacted against every env value whose name contains TOKEN, SECRET or API_KEY. | `src/legion/harbor/results.py:19-30` read | Errors go into manifests and events. | Cheap, worth copying. |
| `isolation.py` builds an unshare + chroot + capability-drop sandbox that fails closed (exit 125). `isolation.command` has no caller in `src/`; only `enabled` and `protect_supervisor` are imported, by the world server. | `src/legion/isolation.py:1-6`, `:173-189`, `:295-312`, `:377-386` read; `grep -rn isolation src/legion` (ran) | Inferred: left from pre-Harbor process harnesses. | Do not port it. Containers already cover it, and it is Linux-only. |
| Resource and tool modules are trusted code, loaded with `exec_module` in the worker process. Symlinks are refused. | `src/legion/harbor/resources.py:10-14`, `:36-40`; `src/legion/harbor/tools/runner.py:136-139` read | The experimenter writes them. | Same trust model as swarmory extensions. |

## D6 Verification, scoring and the gate

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Scoring is delegated entirely to the Harbor task verifier. It runs once per Trial, at close. | `src/legion/harbor/agent.py:12-15`; `src/legion/worker/adapters/harbor.py:14-15` read | Reuse an existing benchmark format. | There is no gate. Nothing scores a submission during the run, and no record is "accepted". Goal 2 is not served by this design. |
| Where the verifier runs is Harbor's choice. Legion keeps `verifier_environment_mode` in its result summary. | `src/legion/worker/adapters/harbor.py:103-105` read | Inferred: Harbor 0.25 can run the verifier in the agent's environment or a separate one. I did not read Harbor's source. | If the verifier shares the agent's container, the agent can touch what it reads. Swarmory's judge must stay outside. |
| `success_check` must name a sidecar service. `main` is rejected. Its failures never count as success, and its stdout is never logged because it "may contain task secrets". | `src/legion/harbor/config.py:132-143`; `src/legion/worker/adapters/harbor.py:445-452` read | Stated: "Operator-owned check in a task sidecar, never in the agent container." | The one place legion draws swarmory's line. Copy the rule: the check runs where the agent has no write access, and observed success stays `pending` until a second verifier confirms. |
| The check's output is framed with start and end markers and capped at 16 KiB, and must hold a JSON boolean. | `src/legion/worker/adapters/harbor.py:50-51`, `:417-433` read | Compose merges stderr into stdout. | Useful hardening for any check that returns over a shared stream. |
| A verifier that does not finish in 300 s is cancelled. A preempted Trial is never verified. | `src/legion/worker/agents.py:58`; `src/legion/worker/main.py:917-919` read | Bounded shutdown. | A run can end with no score for an agent. Swarmory must record "unscored" as distinct from "failed". Legion's upstream launcher does record `missing_reward_reason` (`launch.py:279-282`). |
| Token usage is parsed from `pi.txt`, a file the agent's container writes. | `src/legion/harbor/agent.py:81-105`, `:266-272` read | Harbor's Pi logs there. | Inferred: an agent with shell access could edit it. Cost from a gateway is harder to forge. This matters for the equal-cost baseline in goal 1. |
| Holdouts, replicates, baselines: not addressed. Task docs only advise testing a known good and a known bad submission before publishing. | `docs/tasks.md:55-58` read | Left to the dataset author (`eval/metrics.py` in the dataset, `docs/tasks.md:194-198`). | Swarmory's instrument graft has no counterpart here. |

## D7 Experiment specification and extensibility

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One strict YAML spec. Unknown keys are refused (`extra="forbid"`). Legion's `Spec` subclasses the upstream `Config`, so an upstream config loads unchanged. | `src/legion/harbor/config.py:20-21`, `:146-162`; `src/legion/harbor/spec.py:1-9`, `:157-172` read | Stated: "The small, deliberately strict experiment interface." | Strictness is right for an instrument: a typo cannot silently change a condition. |
| `${VAR}` and `${VAR:-default}` substitution, so one spec sweeps team size and task from the shell. | `src/legion/harbor/spec.py:272-279`, `:489-507`; `experiments/s3-maze/spec.yaml` read | Sweeps without a sweep engine. | Cheap. But the resolved values must enter the condition hash. Legion stores the resolved config in `run.json` (`launch.py:187`) and does not hash it. |
| The experiment folder is the unit: `spec.yaml`, `team.md`, role files, `tools/`, `resources/`. `tools_dir` replaces the built-ins rather than adding. | `docs/tools.md:45-58`; `src/legion/harbor/config.py:153-158`, `:189-205` read | No merge rules to reason about. | Matches the tournament's design-folder idea. Replace-not-merge is the simpler rule. |
| About 70 lines of cross-field validation refuse impossible combinations at load (backend against compute, budgets against pricing, sandbox lifetime against `trial_hours`). | `src/legion/harbor/spec.py:201-269` read | Fail before spending. | Boundary Discipline: all guards at parse time. Copy the placement, not the list. |
| The run manifest records legion and Harbor versions, Pi version, tool bundle sha256, resource records, the pinned task commit. | `src/legion/harbor/launch.py:183-196`, `:306` read | Reproducibility. | These are the inputs to swarmory's condition hash. Legion stops short of computing one. |
| Registries map a name to `"module:function"` for harness, compute and server starters; imported only when used. | `src/legion/registry.py:20-45` read | The controller never imports worker dependencies. | Small and sufficient. |

## D8 Durability, restart, idempotency and replay

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Agent state lives in a bucket mirror: workdir, session log, state JSON, harness session files. Pushes are periodic (180 s) and on drain, unassign and preempt. | `src/legion/worker/sync.py:1-9`; `src/legion/worker/main.py:116-129` read | Workers are disposable jobs with a 24 h lifetime. | Heavier than swarmory needs locally. Needed only for Modal-style disposable hosts. |
| Push safety rules: no push before restore completes; delete-mirror only from a complete baseline; restore to `.legion-part` then rename. | `src/legion/worker/sync.py:31-45`, `:18` read | Each rule answers a named corruption. | These are the idempotency rules a file mirror forces. An append-only log avoids most of them. |
| A stale worker (controller answers 404 or 409) kills its harnesses and exits without syncing, so it cannot overwrite its replacement. | `src/legion/worker/main.py:6-10` read | Fencing by incarnation. | Copy the fencing idea for any restartable runner. |
| Preemption is bounded to 20 s: interrupt every turn, sync in parallel, write a marker, exit 75. | `src/legion/worker/main.py:12-18`, `:886-935` read | Spot nodes give about 30 s. | Relevant to Modal preemption. |
| "Files in the container do not survive a new Trial." Only Pi sessions are restored. | `src/legion/worker/adapters/harbor.py:23-25` read | Harbor owns the container. | After a restart or `trial_hours` rollover the agent has its memory but not its work. This fails goal 6 for coding work unless output is pushed elsewhere. |
| `trial_hours` (default 23) rolls an agent onto a new Trial; queued prompts carry over. | `src/legion/harbor/spec.py:150-151`; `src/legion/harbor/agent.py:192-195`; `src/legion/worker/adapters/harbor.py:496-498` read | Sandboxes cap at 24 h. | A product run on swarmory is hours, not days. Not needed. |
| Trial names are reused per agent so Harbor's `compose down` cleans the old one. Admitted shortcut: two runs with one swarm name on one host collide. | `src/legion/worker/adapters/harbor.py:330-334` read | Idempotent cleanup by name. | Include a run id in every resource name. |
| A local run does not resume a previous run. | `docs/local.md:178-179` read | Each launch is a new directory. | Swarmory's goal 6 asks for more than legion gives locally. |

Replay and audit of a run: not addressed in this scope. Events are exported, not re-executed.

## D9 Infrastructure, deployment and scale

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Two independent axes: `compute` (where workers run: local, hf-jobs, slurm) and `environment.backend` (where task containers run: docker, podman, hf-sandbox, e2b). | `src/legion/registry.py:29-33`; `src/legion/harbor/envs.py:149-151`; `docs/tasks.md:103-113` read | Workers on HF Jobs cannot run containers, so sandboxes are remote. | Good separation. Swarmory's pair is local and Modal. Modal is absent here. |
| Defaults: 50 agents per worker, 20 in a turn at once. | `src/legion/models.py:900-902` read ("measured defaults") | Dense packing. | Swarmory teams are small. Not a constraint to design for. |
| Scale notes kept in code: docker pools exhaust near 30 compose projects; a Space edge throttles a 1k swarm; a corrupt bucket with ~42k missing entries took 636 s to restore; sandbox calls need a thread pool of `2 * agents + 8`. | `src/legion/worker/adapters/harbor.py:369-370`; `src/legion/worker/main.py:7`; `src/legion/worker/sync.py:21-23`; `src/legion/worker/harbor.py:100-104` read | Each was hit in a real run (inferred from the specific numbers). | Evidence that legion has been run at scale. Swarmory has no need to match it. |
| A memory relief ladder acts on the whole worker: ask for rotation, drain, then preempt. | `src/legion/worker/main.py:20-23` read | 50 agents share one cgroup. | Not needed at swarmory's size. |
| E2B template builds race across workers; one worker serializes with a lock. | `src/legion/harbor/envs.py:133-146` read | Marked `shortcut:`. | Failure mode to remember if swarmory builds images per run on Modal. |

## D10 Inference, cost and metering

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One wire API: OpenAI chat completions. Endpoints are the HF router, your own URLs, or vLLM servers legion starts on HF Jobs. | `src/legion/harbor/launch.py:107`; `src/legion/registry.py:24`; `src/legion/models.py:242-260` read | Open models. | No Anthropic path and no subscription login. Goal 4's "subscription first" has no counterpart. |
| Prices are supplied by the operator as `[input, output, cached]` USD per 1M tokens. Budgets are refused without pricing. | `src/legion/models.py:884-885`; `src/legion/harbor/spec.py:251-256`; `docs/local.md:50-51` read | The router reports no cost. | Explicit prices in the spec make cost reproducible. Worth copying into the condition. |
| Cost = tokens reported by the harness times the price table, summed per agent in `AgentState.tokens`. | `src/legion/worker/agents.py:512-517`, `:539-542` read | No proxy in the path. | See D6: the source is agent-writable. |
| A completed turn with zero reported tokens is flagged `usage_missing` and counted. | `src/legion/worker/agents.py:461-473` read | Some providers stream zeros. | Copy. An unknown cost must not read as zero in an equal-cost comparison. |
| 429, 502, 503 and timeouts are classed `model_transport` and do not count as failed turns. | `src/legion/worker/adapters/base.py:44-54`; `src/legion/harbor/agent.py:163`, `:174-175` read | A rate-limit storm is not an agent failure. | Copy the classification. It keeps infrastructure noise out of the measured outcome. |
| Admission control: `max_working` caps agents in a turn per endpoint. | `src/legion/models.py:262-264` read | Protects a shared server. | Minor for swarmory. |

## D11 Observability, viewer, reports, measurement

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Every turn emits `turn_ended` with status, error, tokens by model, tool-call count and prompt ids. | `src/legion/worker/agents.py:428-446` read | Enough to price and count a turn. | Minimum event swarmory's cost vector needs. |
| Each resource exports its own artifacts at the end (the board exports its messages) into `resources/<name>/`, with a 120 s limit and errors recorded, not raised. | `src/legion/harbor/resources.py:134-169` read | The run directory is self-contained. | Copy: every mechanism writes its own audit export. |
| Local run bundle: `run.json`, merged `events.jsonl`, per-agent event files, workdirs, logs, controller SQLite. | `docs/local.md:113-124` read | One folder per run. | Same layout idea as swarmory runs. |
| Analysis is outside the system: the dataset ships `eval/metrics.py`. | `docs/tasks.md:194-198` read | Task authors own metrics. | Swarmory wants comparison built in (goal 1). Nothing to copy here. |

Viewer and dashboard: outside this scope.

## D12 Ease of use

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Install is `uv sync`. First run is `legion launch spec.yaml`, then `legion prompt`, `status`, `stop`. Launch detaches; later commands find the run through `.legion/current`. | `docs/local.md:20-25`, `:57-66`, `:89-99` read | One spec from laptop to cluster. | The `.legion/current` pointer is a nice touch for a CLI. |
| Authoring a task means writing a Dockerfile, `task.toml`, `tests/test.sh`, publishing to an HF dataset repo and pinning its commit. A local path is not accepted in the spec. | `docs/tasks.md:22-58`; `src/legion/harbor/config.py:34-46` read | Tasks are shared benchmarks. | Too heavy for goal 3. BRIEF.md plus a check is the right mission format. Harbor tasks fit swarmory only as an import format for evals. |
| Adding a tool is one Python file with a `TOOLS` dict and a line in the spec. | `docs/tools.md:9-24` read | Lowest possible friction. | Meets the "few dozen lines" bar in goal 5. |
| Tested on Linux only. | `docs/local.md:193-194` read | Clusters are the target. | The owner's machine is macOS. |

## Surprises

1. There is no gate. Legion scores once, at the end, per agent, with the task's own verifier. Nothing is accepted or
   rejected during a run. The reward-hacking failure swarmory's goal 2 names cannot spread through an "accepted"
   label here only because there is no such label. (`src/legion/harbor/agent.py:12-15` read)
2. Agents do not share files. Every agent has its own copy of the task. Legion is an instrument for communication
   between parallel solvers, not for a team building one artifact. (`src/legion/harbor/instructions.py:31`, `:48` read)
3. One harness. The adapter protocol is general but only Pi through Harbor is implemented, and the neutral event
   format is Pi's. (`src/legion/registry.py:20-25` read)
4. Tools as a shell CLI plus generated instructions is done better than swarmory or the tournament: no MCP, no
   per-harness wiring, deterministic hashed bundle, launch-time checks. (`src/legion/harbor/tools/bundle.py:113-123`,
   `src/legion/harbor/tools/setup.py:21-32` read; the comparison to swarmory is inferred, I did not read swarmory here)
5. The `Resource` contract (`start`, `bind`, `wait`, `export`, `stop`, optional `add`, `remove`, `watch`) is a
   cleaner extension seam than a hook list. A mechanism is a service plus what each agent is bound to.
   (`src/legion/harbor/resources.py:62-169` read)
6. Per-agent Unix-socket proxies give identity from the transport and keep tokens out of containers. Used for the
   board, the world and spawn. (`src/legion/harbor/builtin/resources/spawn.py:4-9` read)
7. `success_check` refuses to run in the agent's own service and holds its result as `pending` until the verifier
   agrees. That is the same trust rule as swarmory's judge, stated in ten lines. (`src/legion/harbor/config.py:132-143` read)
8. The code is candid about gaps. `shortcut:` comments mark each unenforced rule and each known race, and one
   docstring says a kill path is "Unverified in a real container". (`src/legion/harbor/agent.py:322-323` read)
9. Failure modes they hit and wrote down: docker subnet exhaustion near 30 projects, argv leaking secrets on shared
   nodes, uid over 65535 breaking sandbox uploads, a half-restored workdir deleting bucket files, a rate-limit storm
   ending trials, Pi's 128k default context exceeding the server's. (`src/legion/worker/adapters/harbor.py:369-370`,
   `src/legion/harbor/envs.py:23-31`, `:116-120`, `src/legion/worker/sync.py:31-37`, `src/legion/harbor/agent.py:116-118` read)
10. `isolation.py` is 386 lines of namespace sandbox whose main entry has no caller in `src/`. (grep, ran)
11. Container work is lost on restart; only the conversation is restored. (`src/legion/worker/adapters/harbor.py:23-25` read)
12. Local docker networking refuses to start off Linux. (`src/legion/harbor/networking.py:64-65` read)

## What this slice says swarmory should take and leave

| Take | Leave |
|---|---|
| Five-method harness adapter with `session_files` and `ResumeError` | Pi-only implementation, pi-format as the neutral schema |
| Tools as Python functions, hashed bundle, shell CLI, generated instructions | The second tool system |
| `Resource` contract with `bind` and `export` | Bucket mirror as the authority |
| Per-agent socket proxy for identity and token custody | Raw provider key in the agent container |
| Sidecar-only check, `pending` until verified | Verifier only at Trial end |
| `usage_missing`, `model_transport` classification | Cost from an agent-writable file |
| Strict spec, guards at load, versions and pins in the manifest | Harbor task as the mission format |
| Fencing a stale runner by incarnation | One task copy per agent |

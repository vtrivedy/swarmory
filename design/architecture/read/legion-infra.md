# legion: infrastructure and cost

Reader scope: legion's inference, pricing, model servers, deployment, Slurm, preflight, buckets, secrets, home, ops,
scripts, Dockerfiles, and docs billing.md, deploy-job.md, slurm.md, open-models.md, hf-repo.md, pyproject.toml.

The goal this serves: decide what swarmory builds, given legion and msgboard, while keeping swarmory's goals in view.
Those goals are a research instrument for swarm designs, a sound gate, a product that does real work, any harness,
a small editable core, and restart and replay.

All paths are relative to `SP/ext/legion` unless they start with `/`. `SP` is
`/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad`.
Each claim is marked **read** (I opened the code or doc), **ran** (I executed it) or **inferred**.

Principles applied (leaf skills read this session): Laziness Protocol, Subtract Before You Add, Make Operations
Idempotent, Boundary Discipline, Explain the Number.

## Size and tests

### Code lines by module (ran, `src/legion`, tests excluded)

| Module | Lines |
|---|---|
| controller/ | 10,179 |
| harbor/ | 4,933 |
| worker/ | 4,326 |
| world/ | 2,728 |
| models.py | 2,207 |
| ops.py | 941 |
| rundir.py | 929 |
| cli.py | 858 |
| tools/ | 679 |
| client.py | 411 |
| isolation.py | 386 |
| comms/ | 218 |
| everything else (specrender, status, live, secrets_file, home, words, current, registry, buckets) | 853 |
| **total** | **29,650** |
| tests/ | 24,868 |
| scripts/ (shell) | 908 |

My scope's files (ran, `wc -l`): controller/servers.py 564, controller/slurm.py 478, controller/jobdeploy.py 235,
controller/hf_jobs_servers.py 222, controller/preflight.py 218, controller/inference.py 159, controller/prices.py 92,
ops.py 941, secrets_file.py 107, home.py 71, buckets.py 35. Total 3,122, plus 908 lines of shell.

For scale: unified's core is 717 lines in five files (`SP/protos/DECISION.md:31`, `:54`, read). legion's controller package
alone is 14 times that.

### Offline test suite (ran)

Command: `uv run --extra dev pytest -q -n 8 tests` with `HF_TOKEN`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`HF_INFERENCE_TOKEN`, `E2B_API_KEY` and `LEGION_LIVE_SPACES` unset. Log:
`SP/compare/read/legion-tests.log`.

| Run | Passed | Failed | Errors | Skipped | Wall |
|---|---|---|---|---|---|
| Whole suite, macOS arm64, Python 3.13.2 | 1,016 | 77 | 11 | 5 | 414 s |
| My scope's files (prices, billing, inference x3, servers, slurm, ops, controller_job, secrets_file) | 197 | 1 | 0 | 0 | 81 s |

Why the failures are not bugs I can attribute to legion (ran, from the log):

- 48 in `tests/harbor/test_adapter.py` raise "This release requires a local Linux container engine"
  (`src/legion/harbor/networking.py:65`).
- 8 errors in `tests/test_isolation.py` are `AttributeError: module 'os' has no attribute 'ST_NODEV'`, a Linux-only
  constant.
- 3 in `tests/test_slurm_scripts.py` fail with `cluster.env: stat failed`. `scripts/slurm/common.sh:38` uses GNU
  `stat -c`, which macOS lacks.
- The one in-scope failure, `test_children_and_proc_environ_never_see_file_secrets`, reads `/proc/<pid>/environ`.
- 3 errors in `tests/test_runs.py` are subprocess timeouts on tiny end-to-end runs (inferred: they wait on the same
  Linux-only pieces).

Explain the Number: the 77 failures measure the platform, not the code. The suite assumes Linux. The limiter is
`/proc`, GNU coreutils and a Linux container engine. A Linux run would be the real number. I did not run one.

## Catalog by dimension

### D1. Core data model and source of truth

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The controller's state is a SQLite `state.db`. In job mode it is pushed to an HF bucket every 60 s as an online-backup copy, plus `events/`, and restored at start | `docs/deploy-job.md:122-139` (read) | The job's disk is ephemeral (`docs/deploy-job.md:124`) | A mutable database snapshot is the authority, not an append-only log. Swarmory's goal 6 needs the log as authority. Do not copy |
| Server jobs carry their own state as labels: `swarm`, `inference` (settings hash), `replica`, `retire` (a deadline) | `src/legion/controller/servers.py:51`, `:141-157`; `src/legion/controller/hf_jobs_servers.py:154-158` (read) | A restarted controller finds and judges the jobs by their labels (`docs/open-models.md:232-235`, read) | The resource holds the fact needed to clean it up. This is the right shape for swarmory's Modal sandboxes (tags) |
| Each type pins `resolved_model` into the applied spec: the inference block, the price row and, at apply, the context window | `docs/open-models.md:80-82`, `:352-359`; `src/legion/controller/inference.py:131-159` (read) | Workers and Pi see the same window; a re-apply does not need the servers up (`inference.py:134-137`) | Pinning the measured environment into the run record serves goal 1. A condition hash should cover the resolved model and window, not only the name |
| Slurm worker settings go in an env file named by incarnation, `<worker>-<incarnation>.env`, mode 600, no secret values | `src/legion/controller/slurm.py:14-19`, `:240-243` (read) | "A job that starts late never reads the settings of the job that replaced it" (`slurm.py:15-16`) | Name every launch artifact by incarnation. Matches unified's keyed writes |
| legion's own Slurm cancels are recorded as files `<launch_dir>/cancelled/<job id>` | `slurm.py:293-300`; `docs/slurm.md:267-268` (read) | A restarted controller can tell its own cancel from a Spot reclaim | Same pattern: record intent before the effect, on durable storage |

### D2. Agent coordination and communication

Not addressed in my scope. Board deployment and comms are in `src/legion/comms/` and msgboard, which other readers
cover. `docs/hf-repo.md:100-101` (read) says agents "announce ownership and PR numbers on the board".

### D3. Work allocation and task model

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| `max_working` caps how many agents of a swarm are in a turn at once on one inference block. Prompts queue in the controller, oldest first, never rejected | `docs/open-models.md:417-443` (read) | Keep a swarm from overrunning a server it shares (`:438-441`) | An admission queue on model slots is a real design variable (allocation). For swarmory it belongs in the gateway, where calls are counted, not in turn starts |
| The cap is soft by about one heartbeat | `docs/open-models.md:436-437` (read) | Counts come from worker heartbeats corrected by events | Any cap read from heartbeats is approximate. A budget swarmory uses to equalize arms must be exact |
| `hf_repo` gives agents native Hub PRs. Reviews are advisory and "a merged collaboration PR is not task completion" | `docs/hf-repo.md:71-79`, `:100-103` (read) | Small teams; no merge queue (`:6`) | Confirms that collaboration state and the score must be separate. Swarmory already separates them |

### D4. Agent runtime, harness abstraction and tools

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One harness entry exists: `harbor`, which runs Pi in a Harbor Trial and speaks Chat Completions | `src/legion/registry.py:20-25` (read) | Adding a harness is one module plus one entry (`registry.py:1-4`) | legion is effectively single-harness. Swarmory's goal 4 (Claude Code, Codex, pi, Deep Agents) is broader. Nothing to copy beyond the registry shape |
| Preflight probes the wire API each harness speaks, taken from the registry | `src/legion/controller/preflight.py:192-206` (read) | The probe must match how the harness calls | If swarmory adds a preflight, key it by the harness's wire API (Messages, Responses, Chat Completions) |
| The context window is passed to Pi as `contextWindow`, so Pi compacts before the server refuses | `docs/open-models.md:357-358` (read) | Open models served with a short `max_model_len` | Useful for open models under any harness that takes a window setting |

### D5. Isolation, sandboxing and trust boundary

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The inference key enters every agent's container. The spec compiler refuses `HF_TOKEN` as that key on remote backends | `docs/open-models.md:92-96`, `:363-376`; `src/legion/harbor/spec.py:321-332` (read) | The infrastructure token must not reach agents | Agents hold a real model key. Swarmory main's gateway gives members a run token, never a key (`/Users/vivektrivedy/Documents/agent_projects/swarmory/swarmory/control_plane/proxy.py:1-3`, read). Swarmory's design is stronger. Keep it |
| sbatch runs with a scrubbed environment: only `PATH HOME USER ... LC_* SLURM_*`, never `--export` | `src/legion/controller/slurm.py:87-92`, `:117-125` (read) | Slurm may store the submit environment in accounting (`sacct --env-vars`) | General lesson: any scheduler may persist the launch environment. Pass secret names, not values |
| Worker secrets come from a 0600 file, read once, then removed from `os.environ`; the file is checked to be a regular file, owned by the user, no group or other bits | `src/legion/secrets_file.py:1-17`, `:59-72`, `:75-88` (read) | `/proc/<pid>/environ` shows the exec environment for the process's life (`secrets_file.py:4-5`) | A cheap, real hardening for swarmory workers on shared hosts. Copy if swarmory runs on shared Linux nodes |
| `compose exec` passes sensitive-looking env names by name only, so values stay off `ps` | `docs/slurm.md:357-360` (read) | Every user of a node can read command lines | Same lesson for any harness launch: never put a key in argv |
| The pinned task is trusted with the host's container engine; "run a task you do not trust on hf-sandbox" | `docs/slurm.md:361-363` (read) | Rootless podman on the node | legion's trust boundary is the operator's task, not a hostile agent. Swarmory's gate assumes a hostile candidate. Different threat model |
| Remote workers refuse `localhost` and private-network inference URLs | `src/legion/models.py:369-383`, `:1295-1300` (read) | The workers cannot reach them | Boundary Discipline done right: refuse at spec parse, not at the first failed call |
| Two auth paths into a job-mode controller: inside the network group a bearer legion token; outside, an HF token for the proxy plus `X-Legion-Token` | `docs/deploy-job.md:108-120` (read) | The jobs proxy consumes `Authorization` | Shows the cost of a platform proxy: it takes the auth header. Relevant if swarmory puts its server behind Modal's proxy |

### D6. Verification, scoring and the gate

Not addressed in my scope beyond these points.

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Preflight is a capability check, not grading: two non-streamed Chat Completions turns, a tool call then the tool's result, must complete | `src/legion/controller/preflight.py:1-11`, `:116-130` (read) | "Some router providers fail every turn after a tool call" (`docs/open-models.md:88-89`) | A two-turn probe catches a broken provider before a run spends. It spends two small calls per model, so it is not zero-spend |
| Preflight never passes silently: an unprobed model is `unverified`; `--strict` fails it | `docs/open-models.md:411-415`; `preflight.py:153-157` (read) | Missing evidence differs from a failed probe | The same three states (ok, failed, unverified) fit swarmory's `try` graft (DECISION.md graft 12) |
| Results land on shared disk as each Trial ends: `result.json`, `config.json`, `verifier/` | `docs/slurm.md:241-249` (read) | The worker's disk goes with the node | The verifier runs inside the worker's Trial. Other readers own whether the agent can touch it |

### D7. Experiment specification and extensibility

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Compute backends and server starters are registries: one module plus one `"module:function"` entry, imported lazily | `src/legion/registry.py:1-4`, `:27-40` (read) | The controller never imports worker-only dependencies | A string-keyed registry is the smallest extension point. Matches goal 5. Swarmory's `backends/` (local, modal) can stay this shape |
| A server group's key hashes what goes into the job (kind, model, `max_working`, namespace, block minus count and lifetime) | `src/legion/controller/servers.py:141-157` (read) | Types with the same settings share servers | This is a condition hash for infrastructure. Swarmory's condition hash should likewise exclude count and lifetime fields and include everything that changes behavior |
| Precedence for Slurm settings: defaults, then `LEGION_SLURM_*` env, then spec keys, then per-type keys; the cluster's values live in a profile env file, never in code or the spec | `src/legion/controller/slurm.py:130-147`; `docs/slurm.md:79-86` (read) | One cluster's values stay out of the experiment | Keep site configuration out of the mission and out of the condition hash |
| On resume, `keep_pins` keeps the task revision and folder paths the run pinned; a count change that would rename running agents is refused | `src/legion/ops.py:142-192` (read) | "Names never change in a run" (`ops.py:155`) | A run must not change identity mid-flight. Swarmory's equivalent: refuse edits that change the condition hash of a running run |
| Pricing is a spec field `[input, output, cached]` per run or per role; budgets require it | `src/legion/harbor/spec.py:135`, `:251-259` (read) | Router prices are not fetched (`docs/open-models.md:386-390`) | Price as an explicit spec input makes cost reproducible across runs. Swarmory main fetches LiteLLM's live table hourly (`/Users/vivektrivedy/Documents/agent_projects/swarmory/swarmory/control_plane/litellm.py:41-42`, read), so two runs a week apart can price the same tokens differently. For goal 1, pin the price table into the run record |

### D8. Durability, restart, idempotency and replay

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Controller loss window: a hard kill loses up to 60 s of writes, including queued prompts, applies, spawns and removes, which "have to be redone" | `docs/deploy-job.md:157-166` (read) | Periodic snapshot push | Fails swarmory's goal 6 by design. A log-first core with keyed appends has no such window |
| Final push runs before draining long-polls on SIGTERM, bounded to 30 s | `docs/deploy-job.md:141-149` (read) | A short platform grace period still gets the push | Order shutdown so the durable write comes first. Cheap to copy |
| Server cleanup is one rule applied every 30 s to the jobs themselves: cancel a job the applied spec does not use once its `retire` deadline has passed; deadlines are only pushed back | `src/legion/controller/servers.py:448-497`; `docs/open-models.md:232-246` (read) | The deadline sits on the job, so a restarted controller applies the same rule | Make Operations Idempotent, done well: the next run judges staleness from evidence on the resource. Swarmory's Modal sandboxes should carry a run id and a deadline tag and be swept by one rule |
| `reattach` cancels a second job for the same replica (two controllers raced) | `src/legion/controller/hf_jobs_servers.py:129-138` (read) | Converge to one job per replica | Same pattern for sandboxes per agent |
| A start refused part-way (a quota) cancels what it started; a cancel that fails is retried at the next sweep | `hf_jobs_servers.py:162-166`; `docs/open-models.md:243-244` (read) | No orphan GPU jobs | Roll back partial starts. Copy |
| A preempted Slurm worker drains in parallel per agent, writes `preempted.json`, exits 75; the controller relaunches with a fresh incarnation and the old process gets 409 | `docs/slurm.md:271-292`; `src/legion/controller/slurm.py:63-64` (read) | Spot reclaim gives about 30 s | Incarnation fencing (409 to the stale process) is the right guard against a zombie writer. Swarmory's one-writer log graft needs the same fence |
| `jobdeploy --down` deletes bucket state only after the controller ended and made its final push; it deletes nothing if the stop takes over 180 s | `src/legion/controller/jobdeploy.py:155-173` (read) | The next controller must not restore a removed swarm | Order destructive cleanup after the last durable write |
| Agents are resumed with a `resume_prompt` after a restart; sessions come back from the bucket | `docs/slurm.md:285-292` (read) | Harness sessions are files | Agents are re-run after restart. DECISION.md rejects re-running agents for replay (`SP/protos/DECISION.md:95`, read). legion has no replay |

### D9. Infrastructure, deployment and scale

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Three compute backends: `hf-jobs`, `local`, `slurm` | `src/legion/registry.py:29-33` (read) | HF's own platform plus clusters | Swarmory's targets are local and Modal. Slurm and HF Jobs do not serve its goals now |
| The controller runs as an HF Job in the workers' network group, not as a Space | `docs/deploy-job.md:6-10`, `:12-26` (read) | "The HF Spaces edge rate-limits all traffic to one Space at about 90-120 req/s" (`:8`) | A measured platform ceiling drove the design. Swarmory should measure Modal's equivalent (web endpoint concurrency) before 100-agent runs |
| No image build: a `python:3.12-slim` job installs `huggingface_hub` and uv, fetches the wheel and `harbor-deps.tar` from a bucket and installs with uv.lock's constraints | `src/legion/controller/jobdeploy.py:30-54`; `scripts/publish-wheel.sh:1-44` (read) | msgboard is a private GitHub repo a job cannot clone (`jobdeploy.py:30-32`) | One wheel per git revision (`publish-wheel.sh:5-7`) pins code per run. Swarmory on Modal gets this from image hashing already |
| Both Dockerfiles are not buildable as shipped | `Dockerfile.controller:10-13`; `Dockerfile.worker:21-23`; `docs/deploy-job.md:3-4` (read) | Private msgboard dependency | A private dependency broke two deploy paths. Keep swarmory's dependency graph public and small |
| vLLM servers on HF Jobs: one group per model, `replicas` jobs, behind the jobs proxy; `tensor_parallel_size` and `max_num_seqs` filled from the flavor and `max_working` | `src/legion/controller/hf_jobs_servers.py:40-60`, `:140-167`; `docs/open-models.md:213-286` (read) | Open models without hand-started servers | Only relevant if swarmory runs open models. Modal can serve vLLM with the same shape |
| Agents spread over several endpoints by rendezvous hashing on (run, agent, url) | `src/legion/models.py:349-356` (read) | An agent keeps its server and prefix cache; adding a server moves only the agents that must move | 8 lines. Copy if swarmory serves open models on several endpoints |
| Workers pack up to `agents_per_worker` (50) agents and `max_working_per_worker` (20) | `docs/design.md:177` (read) | Fewer jobs | Out of my scope to verify |
| Memory ladder on Slurm workers: rotate at 75%, drain at 85%, preempt at 93% of nonreclaimable memory | `docs/slurm.md:297-328` (read) | `OUT_OF_MEMORY` is a crash with backoff | Only relevant for long-lived multi-agent workers |
| Load evidence in scope: "25 agents with 0.25 s bucket calls take about 1.7 s in the test, 12.5 s one by one" | `docs/slurm.md:278-280` (read) | Parallel drain | That is a unit-test number. My scope holds no load-test report for legion. Multi-day controller jobs are "unverified" (`docs/deploy-job.md:170-172`) |

### D10. Inference, cost and metering

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| No gateway. Agents call the provider or server directly with the key in their container | `docs/open-models.md:363-376` (read) | Simplest path through Harbor's Pi | Swarmory main's gateway (`/Users/vivektrivedy/Documents/agent_projects/swarmory/swarmory/control_plane/proxy.py:1-9`, read) sees every call. That is what makes a cost vector trustworthy. Keep the gateway |
| Cost is derived from token counts the worker reports in heartbeats, priced by the controller | `src/legion/controller/reconcile.py:945-950`; `src/legion/models.py:2017` (read) | The harness reports usage | The agent's side reports its own cost. Under swarmory's goal 2 this is agent-influenceable. The gateway or unified's meter (`.../wf_605392e3-4d3-8/swarmory/kernel/meter.py:1-2`, read) must stay the only source |
| "Cost is only as good as the usage the server reports." A turn with zero tokens is flagged `usage_missing`; status counts `zero_usage_agents` with a "cost unknown" warning | `docs/open-models.md:392-395`, `:454-457`; `src/legion/controller/preflight.py:184-188` (read) | Some router providers stream zero usage | A known failure mode they hit. Swarmory's gateway should flag a zero-usage response the same way, so a cost vector never silently reads $0 |
| The built-in price table has one row: unknown models priced at $15 in and $75 out per 1M tokens, "priced high, not free"; `LEGION_PRICES` adds rows | `src/legion/controller/prices.py:1-15`, `:35-51` (read) | A missing price should not make a run look cheap | Unified's meter refuses an unpriced model outright (`.../wf_605392e3-4d3-8/swarmory/kernel/meter.py:26-27`, read). Refusal is better for comparability: a made-up price corrupts the equal-cost baseline |
| Price lookup: exact id, then the part after the first `/`, then the longest prefix, then default | `src/legion/controller/prices.py:54-65` (read) | Pi reports `provider/model` | Prefix matching can price a new model as an old one. Swarmory should match exactly and refuse otherwise |
| Cache writes are billed at the input price; reasoning tokens assumed inside output | `src/legion/controller/prices.py:8-14`, `:81-83` (read) | OpenAI-style servers report no cache writes | A simplification that misprices Anthropic cache writes. LiteLLM's table, which swarmory uses, prices them |
| GPU time for `urls` and `hf_jobs` servers is not counted; tokens are $0 unless the spec sets `pricing` | `docs/open-models.md:127-128`, `:285-286` (read) | Out of scope for legion | A cost vector for open models must include server minutes. Swarmory's cost vector already has minutes (goal 1) |
| `limits.budget_usd` is a two-phase stop run by the loop: at budget minus the final reserve, loops stop and pending prompts drop; at the budget every agent stops and prompts are refused | `src/legion/models.py:1408-1418`; `src/legion/controller/loop.py:638-690` (read) | Leave money for final rounds | The stop acts after the spend is recorded, so a run overshoots by whatever is in flight (inferred from heartbeat-driven cost). Unified's meter refuses the charge that would pass the budget (`meter.py:31-36`, read), which equalizes arms exactly. The "final reserve" idea is worth keeping as a design knob |
| Billing account selection: `namespace` picks who pays for Jobs, sandboxes and router calls; router calls get `X-HF-Bill-To`; two separately scoped tokens (infrastructure and inference) | `docs/billing.md:1-46` (read) | Personal and org billing | Swarmory's split (subscription first, keys only when needed) is a different axis. The two-token split matches swarmory's gateway holding keys while members hold run tokens |
| The context window is read from each endpoint's `GET /models` and pinned as the smallest over the servers or providers a request may reach; missing window refuses the apply | `src/legion/controller/inference.py:1-15`, `:45-59`, `:131-159` (read) | Pi needs a window to compact | Useful for open models. Not needed for Claude subscription runs |

### D11. Observability, viewer, reports, measurement and analysis

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Status shows each inference block, its endpoints, context window and `working / max_working`, and each server job's stage and uptime | `docs/open-models.md:445-452`, `:248-251` (read) | Operators debug provider problems | A per-endpoint row is a small, useful viewer addition when swarmory serves open models |
| Preflight reports per model `ok`, `tool_call_seen`, `follow_up_ok`, `usage_reported`, `latency_ms`, `error`, `warning` | `docs/open-models.md:404-408`; `src/legion/controller/preflight.py:142-189` (read) | A failed tool call says which turn failed and hints at the cause | Clear, named failure fields. Copy the shape if swarmory adds a preflight |
| Heartbeats carry `knobs_rev`, a hash of worker settings in force, so workers on an older configuration stand out | `docs/slurm.md:234-236` (read) | Live config updates | A config hash per worker is the same idea as a condition hash per arm |

### D12. Ease of use

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| `legion init RUN_DIR` creates only what is missing, never overwrites an edited copy, and re-running it is the doctor (exit 1 on a failed check) | `docs/slurm.md:55-71` (read) | One run directory per run | Idempotent setup plus doctor in one command. Good for swarmory's first run |
| Errors name the fix: an unlisted router model suggests the near spelling; a failed tool call hints at another provider or the vLLM flags | `src/legion/controller/inference.py:79-86`; `src/legion/controller/preflight.py:133-139` (read) | Fewer support loops | Copy the habit |
| `ops.py` returns results and raises `SpecError`; nothing there prints or asks; the CLI renders | `src/legion/ops.py:1-10`, `:37-43` (read) | CLI and Python callers share one path | Boundary Discipline. Swarmory's CLI should be the same thin shell |
| Deploying to HF Jobs takes a bucket, `publish-wheel.sh`, `deploy-job.sh`, two tokens, and re-exporting `LEGION_URL` after every controller restart | `docs/deploy-job.md:45-58`, `:189-190` (read) | Platform constraints | Many steps. Swarmory on Modal should stay at one command |
| `legion serve` starts a spec's model servers alone, so several runs share one server without each paying its startup | `docs/open-models.md:314-342` (read) | GPU startup is slow and billed | Relevant to equal-cost comparisons: shared servers make arm costs depend on run order unless GPU minutes are attributed |

## Surprises

1. **State lives on the resource.** The `retire` deadline label on each server job lets a restarted controller apply
   one cleanup rule with no memory of its own (`src/legion/controller/servers.py:448-497`, read). This is a cleaner
   orphan story than swarmory has for Modal sandboxes.
2. **A two-turn tool-call preflight.** It catches providers that pass turn one and fail when the tool result comes
   back (`src/legion/controller/preflight.py:116-130`, read). A one-shot ping would miss that.
3. **They hit zero usage.** Some HF router providers stream zero token usage, so cost reads $0. legion flags it and
   lists it as "not verified yet" (`docs/open-models.md:454-457`, read). Any harness-reported meter has this hole.
4. **A platform ceiling moved the architecture.** The Spaces edge caps one Space at about 90 to 120 req/s, so the
   controller moved into a Jobs network group (`docs/deploy-job.md:8-10`, read).
5. **A private dependency broke deployment.** Both Dockerfiles cannot build because msgboard is private; deployment
   goes through a wheel plus a tar of the private wheel (`Dockerfile.controller:10-13`, `jobdeploy.py:30-32`, read).
6. **Secret hygiene is thorough.** Scrubbed sbatch env, secrets via a 0600 file removed from `os.environ`, names not
   values on command lines (`slurm.py:87-92`, `secrets_file.py:1-17`, `docs/slurm.md:357-360`, read).
7. **Unknown models priced high.** A default row at $15/$75 per 1M tokens (`prices.py:39`, read). Safer than free,
   worse than refusal for comparisons.
8. **A deliberate 60 s loss window.** A hard kill loses queued prompts and applies (`docs/deploy-job.md:157-166`,
   read). legion accepts what swarmory's goal 6 forbids.
9. **The suite is Linux-only.** 77 of 1,109 tests fail on macOS from `/proc`, GNU `stat` and the container engine
   (ran). 197 of 198 in my scope pass.
10. **Budgets act after the spend.** Cost comes from heartbeats and the loop stops agents after crossing the line
    (`loop.py:657-677`, read). It cannot equalize two arms to the cent.

## What swarmory should take, and what not

| Take | Why it serves swarmory's goals | Size |
|---|---|---|
| Tag every Modal sandbox with run id and a deadline; one sweep cancels any sandbox the run no longer uses once past its deadline | Goal 6, idempotent cleanup after a crash | Small (inferred, about 30 lines) |
| Zero-usage flag at the gateway: a response with no usage marks the call and the run's cost as unknown | Goals 1 and 2, the cost vector never silently reads $0 | A few lines in `proxy.py` (inferred) |
| Pin the price table, or its hash, into each run record | Goal 1, two runs price tokens the same way | Small (inferred) |
| Refuse unpriced models (keep unified's meter), not a high default | Goal 1, equal-cost baselines stay exact | Already in unified |
| A two-turn tool-call preflight per (harness wire API, model), with ok / failed / unverified | Goal 3, fail before spend. Fits graft 12 (`try`). Costs two small calls per model, so it runs on the subscription per the owner's rule | About 100 lines (inferred from `preflight.py` at 218) |
| Secrets via a 0600 file and names-only argv on shared Linux hosts | Goal 2, agents cannot read keys from `/proc` | About 100 lines, only if swarmory runs on shared hosts |
| Rendezvous hashing over endpoints | Open models on several servers | 8 lines |

| Do not take | Why |
|---|---|
| The controller, Slurm backend, HF Jobs deployment, vLLM starter | 10,179 lines of controller alone against a 717-line core. Goal 5 and Subtract Before You Add |
| Snapshot-pushed SQLite as the source of truth | 60 s loss window. Goal 6 needs the log |
| Keys inside agent containers and harness-reported cost | Goal 2. The gateway already does better |
| Heartbeat-driven budgets | Cannot equalize arms. Unified's meter refuses before the spend |

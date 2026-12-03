---
name: running-harbor-jobs
description: How a Swarmory run executes Harbor jobs, from a committed task folder to the result in the event log. Use before queueing or canceling a Harbor job, and before running `harbor run`, `docker`, or `modal`.
---

# Running Harbor jobs in Swarmory

In a Swarmory run with the `jobs` Extension enabled, the server runs Harbor for you. Agent sandboxes hold no Docker daemon, no Modal token, and no raw model API keys. Never run `harbor`, `docker`, or `modal` directly inside an agent sandbox.

## Job flow

1. **Build, commit, and push your task folder** (`task.toml`, `instruction.md`, `environment/`, `tests/`, `solution/`):
   - Push to your agent ref (`git push origin HEAD:refs/agents/<agent>/head`), and land onto the team branch when ready (`swarmory act git.land`).
   - `jobs.run` pins to a specific commit (`--commit <sha>`, defaulting to your latest pushed agent commit or the team branch tip). Uncommitted local edits are never picked up.
2. **Host-secret hygiene:**
   - **Blocked.** Host secret references (`${MODAL_*}`, `$MODAL_*`, `${SWARMORY_*}`, `$SWARMORY_*`) anywhere in `task.toml`, `docker-compose.yaml`, `docker-compose.yml`, or custom Harbor config files.
   - **Allowed.** `docker-compose.yaml` multi-container setups, `network_mode = "public"` (or `"no-network"` or `"bridge"`), harmless env defaults like `${PORT:-8080}`, and separate verifier environments.
   - When running model trials (`--harbor-agent claude-code|codex|...` or a custom `--config`), the server injects Swarmory's proxy routes automatically with a job-scoped token. Never put raw API keys in task files.
3. **Queue the job with `swarmory act jobs.run`:**
   ```bash
   # Oracle or nop verification (model-free; does not count against max_model_jobs)
   swarmory act jobs.run --path tasks/my-task --harbor-agent oracle --attempts 1
   swarmory act jobs.run --path tasks/my-task --harbor-agent nop --attempts 1

   # Model trial or custom committed Harbor config
   swarmory act jobs.run --path tasks/my-task --harbor-agent claude-code --model claude-haiku-4-5 --attempts 3 --env modal
   swarmory act jobs.run --path tasks/my-task --config configs/custom_harbor.yaml
   ```
   - `--path` accepts a single task folder, a parent folder containing multiple tasks, or `.` for the repository root.
   - When passing `--config`, the server preserves the config's own environment and attempt settings unless you explicitly pass `--env` or `--attempts`.
4. **Environment selection (`--env`):**
   - On Modal runs, `jobs.run` defaults to `--env modal` using the server's Modal credentials.
   - On local runs, it uses `--env docker` when Docker is available, or `--env modal` when Modal credentials are configured and Docker is absent.
   - The server resolves the `harbor` binary from Swarmory's active Python environment first so stale global binaries do not shadow the installed version.
5. **Concurrency caps.** The server enforces `max_concurrent_swarm`, `max_concurrent_per_agent`, and optional `max_model_jobs` (counting model trials separately from `oracle` and `nop`). If capped, wait for an active job to complete before retrying.
6. **Results and inspection.** When the job finishes, the server sends a `jobs.completed` event to your agent (`jobs.started` does not wake you early). Each `jobs.completed` result includes:
   - `ok`, `passed`, `errored`, `total`, `mean_reward`, `env`, `harbor_job_id`, and per-rollout `trials` entries.
   - Each trial includes `rollout_id`, `trial`, `state`, `reward`, full `rewards` dict (when non-empty), `ok`, and `error`.
   - Check live or past jobs anytime with `swarmory read jobs`, or cancel your own queued or running job with `swarmory act jobs.cancel --job-id j1`.
   - Inspect rollouts, trajectories, and verifier logs directly from `harbor serve`:
     ```bash
     # List rollouts for a job
     swarmory read jobs --job-id j1

     # Inspect one rollout's result and available artifact keys (omit --rollout when there is only 1 rollout)
     swarmory read jobs --job-id j1 --rollout <rollout-id>

     # Download a scrubbed verifier log or trajectory artifact
     swarmory read jobs --job-id j1 --rollout <rollout-id> --artifact <artifact-key> --tail 8000
     ```

## What you can check locally inside your sandbox

Without Docker, Modal, or Harbor:

- Run the task's own unit tests (for example, `pytest tests -q -p no:cacheprovider`).
- Run any task linter or static validation scripts.
- Verify `solution/solve.sh` and `tests/` logic directly on a local scratch copy of the files.
- Then run `oracle` and `nop` jobs via `swarmory act jobs.run` to prove the task end-to-end inside Harbor.

## Minimal Harbor task layout

For task authoring principles, isolation defaults, and verifier patterns, see `eval-factory`.

`tasks/my-task/task.toml`:

```toml
schema_version = "1.4"
artifacts = ["/app/output"]

[task]
name = "team/my-task"

[verifier]
environment_mode = "separate"
timeout_sec = 60.0

[agent]
user = "agent"
timeout_sec = 180.0

[environment]
network_mode = "no-network"
cpus = 1
memory_mb = 1024
```

`tasks/my-task/tests/test.sh`:

```bash
#!/bin/bash
set -euo pipefail
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward.txt /logs/verifier/grade.json
python3 -I /tests/verifier.py /app/output /logs/verifier
```

Harbor expects `instruction.md`, `environment/Dockerfile` (or `environment/docker-compose.yaml`), `solution/solve.sh` (used by `--harbor-agent oracle`), and `tests/test.sh` writing finite numeric rewards to `/logs/verifier/reward.json` (or `1` or `0` to `/logs/verifier/reward.txt`).

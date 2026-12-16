---
name: running-harbor-jobs
description: How a Swarmory run executes Harbor jobs, from a committed task folder to the result in the event log. Use before queueing or canceling a Harbor job, and before running `harbor run`, `docker`, or `modal`.
---

# Running Harbor jobs in Swarmory

In a Swarmory run with the `jobs` Extension enabled, the server runs Harbor for you. Agent sandboxes hold no Docker daemon, no Modal token, and no raw model API keys. Never run `harbor`, `docker`, or `modal` directly inside an agent sandbox.

## Job flow

1. **Build, commit, and push your task folder** (`task.toml`, `instruction.md`, `environment/`, `tests/`, `solution/`):
   - Push to your agent ref (`git push origin HEAD:refs/agents/<agent>/head`), and merge onto the team branch when ready (`swarmory act git.merge`).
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
   - **Test -> inspect traces -> repair loop:** After `oracle` (`1.0`) and `nop` (`0.0`) pass, run a real model job (`--harbor-agent claude-code ...`), then inspect at least one rollout's verifier output and agent trajectory (`swarmory read jobs --job-id <id> --rollout <rid> --artifact <key>`) to catch leaks, shortcuts, or environment defects, fix the task, re-push, and re-run.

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
artifacts = ["/app/src"]

[task]
name = "team/my-task"

[verifier]
# Use "separate" ONLY when you also provide `tests/Dockerfile` (e.g. `FROM python:3.11-slim`).
environment_mode = "separate"
timeout_sec = 60.0

[agent]
user = "agent"
timeout_sec = 180.0

[environment]
# Use "public" unless `claude-code` / agent CLI is pre-installed in `environment/Dockerfile`;
# with "no-network" and a bare python image, Harbor's runtime agent installer fails on apt-get.
network_mode = "public"
cpus = 1
memory_mb = 1024
```

`tasks/my-task/tests/Dockerfile` (required when `environment_mode = "separate"`):

```dockerfile
FROM python:3.11-slim
WORKDIR /app
# Install EVERY runtime/test package needed to run or import the copied artifacts (e.g. pytest, flask).
RUN pip install --no-cache-dir pytest
```

**Important (`environment_mode = "separate"`):** The verifier container runs **alone** with only the copied `artifacts` after the solver container has shut down. There is **no** live `http://app:5000` or solver database container running. Either import and test the copied Python code directly with `pytest`, or spawn the app inside `verifier.py` on `127.0.0.1` (and terminate it in `finally:`). If your task genuinely needs a live backing database (Postgres/Redis) during verification, either use `tests/docker-compose.yaml` or `environment_mode = "shared"`.

`tasks/my-task/tests/test.sh`:

```bash
#!/bin/bash
set -euo pipefail
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward.txt /logs/verifier/grade.json
python3 -I /tests/verifier.py /app /logs/verifier
```

Harbor expects `instruction.md`, `environment/Dockerfile` (or `environment/docker-compose.yaml`), `solution/solve.sh` (used by `--harbor-agent oracle`), and `tests/test.sh` writing **numeric-only** rewards to `/logs/verifier/reward.json` (e.g. `{"reward": 1.0}`, no string fields inside `reward.json`, or `1` / `0` in `/logs/verifier/reward.txt`). Make sure `environment/Dockerfile` runs `useradd -m agent && chown -R agent:agent /app` when `[agent] user = "agent"`.

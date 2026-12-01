---
name: running-harbor-jobs
description: How a Swarmory v4 run's Harbor jobs flow, from a committed task folder to the result in the event log. Use before queueing or canceling a Harbor job, and before reaching for `harbor run`, `docker`, or `modal`.
---

# Running Harbor Jobs (Swarmory v4)

In a Swarmory run with the `jobs` extension enabled, the **server** runs Harbor for you. Seat sandboxes hold **no** Docker daemon, **no** Modal token, and **no** raw model API keys—never run `harbor`, `docker`, or `modal` directly inside a seat sandbox.

## Job Flow

1. **Build, commit, and push your task folder** (`task.toml`, `instruction.md`, `environment/`, `tests/`, `solution/`):
   - Push to your seat ref (`git push origin HEAD:refs/seats/<seat>/head`), and land onto the group branch when ready (`swarmory act git.land`).
   - `jobs.run` pins to a specific commit (`--commit <sha>`, defaulting to your latest pushed seat commit or the group branch tip) — uncommitted local edits are never picked up.
2. **Host-secret hygiene (what is allowed vs. blocked):**
   - **Blocked:** host secret references (`${MODAL_*}`, `$MODAL_*`, `${SWARMORY_*}`, `$SWARMORY_*`) anywhere in `task.toml`, `docker-compose.yaml`/`docker-compose.yml`, or custom Harbor config files.
   - **Allowed:** `docker-compose.yaml` multi-container setups, `network_mode = "public"` (or `"no-network"` / `"bridge"`), harmless env defaults like `${PORT:-8080}`, and separate verifier environments.
   - When running model trials (`--agent claude-code|codex|...` or a custom `--config`), the server injects Swarmory's proxy routes automatically with a job-scoped token—never put raw API keys in task files.
3. **Queue the job via `swarmory act jobs.run`:**
   ```bash
   # Oracle / nop verification (model-free; does not count against max_model_jobs)
   swarmory act jobs.run --path tasks/my-task --agent oracle --attempts 1
   swarmory act jobs.run --path tasks/my-task --agent nop --attempts 1

   # Model trial or custom committed Harbor config
   swarmory act jobs.run --path tasks/my-task --agent claude-code --model claude-haiku-4-5 --attempts 3 --env modal
   swarmory act jobs.run --path tasks/my-task --config configs/custom_harbor.yaml
   ```
   - `--path` may be a single task folder, a parent folder containing multiple tasks, or `.` for the repo root.
   - When passing `--config`, the server preserves the config's own environment/attempt settings unless you explicitly pass `--env` or `--attempts`.
4. **Environment selection (`--env`):**
   - On Modal runs, `jobs.run` automatically defaults to `--env modal` (using the server's Modal credentials).
   - On local runs, it uses `--env docker` when Docker is available (or `--env modal` if Modal credentials are configured and Docker is absent).
5. **Concurrency caps:** The server enforces `max_concurrent_swarm`, `max_concurrent_per_seat`, and optional `max_model_jobs` (counting model trials separately from `oracle`/`nop`). If capped, wait for an active job to complete before retrying.
6. **Results & inspection:** When the job finishes, the server sends a `jobs.completed` event to your seat (`jobs.started` does not wake you early). Each `jobs.completed` result includes:
   - `ok`, `passed`, `errored`, `total`, `mean_reward`, `env`, `rc`, and per-trial `trials` entries.
   - Each trial includes `trial`, `reward` (falling back to the first numeric reward if `"reward"` is absent), full `rewards` dict (when non-empty), `ok`, and `error`.
   - Check live or past jobs anytime with `swarmory read jobs`, or cancel your own queued/running job with `swarmory act jobs.cancel --job_id j1`.
   - Inspect saved trial transcripts, verifier logs, and `result.json` without editing the task:
     ```bash
     # List saved trials and files for a completed job
     swarmory read jobs --job_id j1

     # Read a verifier log or agent trajectory (omit --trial when there is only 1 trial)
     swarmory read jobs --job_id j1 --trial <trial-name> --file verifier/test-stdout.txt --tail 8000
     swarmory read jobs --job_id j1 --trial <trial-name> --file agent/trajectory.json --offset 0 --limit 32768
     ```
     Saved artifacts are scrubbed of inline base64 images and job secrets and bounded per file/job so transcripts stay compact and readable.

## What You Can Check Locally Inside Your Sandbox

Without Docker, Modal, or Harbor:
- Run the task's own unit tests (e.g., `pytest tests -q -p no:cacheprovider`).
- Run any task linter or static validation scripts.
- Verify `solution/solve.sh` and `tests/` logic directly on a local scratch copy of the files.
- Then run `oracle` and `nop` jobs via `swarmory act jobs.run` to prove the task end-to-end inside Harbor.

## Minimal Harbor Task Layout

`tasks/my-task/task.toml`:

```toml
version = "1.0"

[verifier]
timeout_sec = 60.0

[agent]
timeout_sec = 180.0

[environment]
cpus = 1
memory_mb = 1024
```

`tasks/my-task/tests/test.sh`:

```sh
#!/bin/sh
set -u
mkdir -p /logs/verifier
if python3 -m pytest /tests/test_outputs.py -q; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
```

Harbor expects `instruction.md`, `environment/Dockerfile`, `solution/solve.sh` (used by `--agent oracle`), and `tests/test.sh` writing `1` (pass) or `0` (fail) to `/logs/verifier/reward.txt`.

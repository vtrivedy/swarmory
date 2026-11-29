---
name: running-harbor-jobs
description: How a Swarmory v4 run's Harbor jobs flow, from a committed task folder to the result in the event log. Use before queueing or canceling a Harbor job, and before reaching for `harbor run`, `docker`, or `modal`.
---

# Running Harbor Jobs (Swarmory v4)

In a Swarmory run with the `jobs` extension enabled, the **server** runs Harbor for you. Seat sandboxes hold **no** Docker daemon, **no** Modal token, and **no** raw model API keys—never run `harbor`, `docker`, or `modal` directly inside a seat sandbox.

## Job Flow

1. **Build and commit a task folder** (`task.toml`, `instruction.md`, `environment/`, `tests/`, `solution/`), then push and land it (`git push origin HEAD:refs/seats/<seat>/head` + `swarmory act git.land`) so it is on the group's branch.
2. **Queue the job via `swarmory act jobs.run`:**
   ```bash
   # Oracle / nop verification (model-free; does not count against max_model_jobs)
   swarmory act jobs.run --path tasks/my-task --agent oracle --attempts 1
   swarmory act jobs.run --path tasks/my-task --agent nop --attempts 1

   # Model trial or custom committed Harbor config (S8)
   swarmory act jobs.run --path tasks/my-task --agent claude-code --model claude-haiku-4-5 --attempts 3 --env modal
   swarmory act jobs.run --path tasks/my-task --config configs/custom_harbor.yaml --env modal
   ```
3. **Environment selection (`--env`):**
   - On Modal runs, `jobs.run` automatically defaults to `--env modal` (using the server's Modal credentials).
   - On local runs, it uses `--env docker` when Docker is available (or `--env modal` if Modal credentials are configured and Docker is absent).
4. **Concurrency caps (S9):** The server enforces `max_concurrent_swarm`, `max_concurrent_per_seat`, and optional `max_model_jobs` (counting model trials separately from `oracle`/`nop`). If capped, wait for an active job to complete before retrying.
5. **Results:** When the job finishes, the server emits `jobs.completed` with `ok`, `passed`, `total`, `env`, and per-trial `out`, `err`, and `error` details. Check live/past jobs via `GET /view/jobs` or cancel your own queued/running job with `swarmory act jobs.cancel --job_id j1`.

## What You Can Check Locally Inside Your Sandbox

Without Docker, Modal, or Harbor:
- Run the task's own unit tests (e.g., `pytest tests -q -p no:cacheprovider`).
- Run any task linter or static validation scripts.
- Verify `solution/solve.sh` and `tests/` logic directly on a local scratch copy of the files.
- Then run `oracle` and `nop` jobs via `swarmory act jobs.run` to prove the task end-to-end inside Harbor.

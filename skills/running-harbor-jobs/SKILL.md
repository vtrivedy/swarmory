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
2. **Keep tasks sealed (network & secret hygiene):**
   - Set `network_mode = "no-network"` in `task.toml` unless the brief explicitly grants a public-network exception.
   - Do not use `${...}` secret env expansions (like `${ANTHROPIC_API_KEY}`) in `task.toml` or include `docker-compose.yaml`; the server rejects unsealed tasks.
   - When running model trials (`--agent claude-code|codex|...`), the server routes model calls through Swarmory's proxy automatically—never put API keys in task files.
3. **Queue the job via `swarmory act jobs.run`:**
   ```bash
   # Oracle / nop verification (model-free; does not count against max_model_jobs)
   swarmory act jobs.run --path tasks/my-task --agent oracle --attempts 1
   swarmory act jobs.run --path tasks/my-task --agent nop --attempts 1

   # Model trial or custom committed Harbor config (S8)
   swarmory act jobs.run --path tasks/my-task --agent claude-code --model claude-haiku-4-5 --attempts 3 --env modal
   swarmory act jobs.run --path tasks/my-task --config configs/custom_harbor.yaml --env modal
   ```
4. **Environment selection (`--env`):**
   - On Modal runs, `jobs.run` automatically defaults to `--env modal` (using the server's Modal credentials).
   - On local runs, it uses `--env docker` when Docker is available (or `--env modal` if Modal credentials are configured and Docker is absent).
5. **Concurrency caps (S9):** The server enforces `max_concurrent_swarm`, `max_concurrent_per_seat`, and optional `max_model_jobs` (counting model trials separately from `oracle`/`nop`). If capped, wait for an active job to complete before retrying.
6. **Results & inspection:** When the job finishes, the server sends a `jobs.completed` event to your seat with `ok` (verified against Harbor `result.json` rewards, not just exit code), `passed`, `total`, `env`, and per-trial `out`, `err`, and `error` details. Check live or past jobs anytime with `swarmory read jobs`, or cancel your own queued/running job with `swarmory act jobs.cancel --job_id j1`.

## What You Can Check Locally Inside Your Sandbox

Without Docker, Modal, or Harbor:
- Run the task's own unit tests (e.g., `pytest tests -q -p no:cacheprovider`).
- Run any task linter or static validation scripts.
- Verify `solution/solve.sh` and `tests/` logic directly on a local scratch copy of the files.
- Then run `oracle` and `nop` jobs via `swarmory act jobs.run` to prove the task end-to-end inside Harbor.

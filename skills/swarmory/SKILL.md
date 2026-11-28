---
name: swarmory
description: Set up, run, watch, and analyze coding or research agent swarms with Swarmory v4. Use when writing a goal or BRIEF.md, configuring kits or external extensions, running local or Modal swarms, inspecting/steering live runs, or comparing equal-budget runs.
---

# Swarmory v4 Guide

Swarmory runs teams of AI agents (2 to 250+ seats) over a 5-file pure synchronous SQLite WAL core (`swarmory/core/`, <= 600 LOC) and an async Starlette shell, with 11 `O(1)` built-in extensions, external `./my_ext.py:Ext` loading, a minimal-mutation pass-through LLM proxy, and a 1-App / 2-Function Modal deployment.

## Mandatory Owner Rules

| Rule | Requirement |
| --- | --- |
| **Spend & Preflight** | Never incur model or Modal spend without explicit owner go-ahead. Run `uv run swarmory try` (0 spend, 0 credentials) first; `swarmory run` runs a 2-second preflight before launching seats. |
| **Secrets** | Never print, log, or commit API keys, OAuth tokens, Modal tokens, or operator tokens. Seat sandboxes hold zero LLM secrets. |
| **Isolation** | `local` runs subprocesses for dev/smoke; `modal` deploys 1 Modal App with disjoint `proxy` (Volume-free, LLM keys only) and `server` (`max_containers=1`, zero LLM keys) functions plus ephemeral NVMe seats and `block_network=True` UID 65534 candidates. |
| **Git** | Never push or merge to `main` without explicit approval. No commit attribution lines. |

## Quick Start (Zero Spend)

```bash
# 1. Run offline smoke checks across chat (no git), team (git.land w/o judge), and eval (embargo + external .py ext)
uv run swarmory try

# 2. Launch a coding team on any folder with --goal or BRIEF.md (no judge or mission.toml needed)
uv run swarmory run ./my-repo --team claude-code:claude-sonnet-4-6=3,codex:gpt-5.4-mini=3 \
  --kit team --goal "Implement parser and unit tests" --budget 5.0 --seconds 300

# 3. Launch a non-coding team (no git repo created)
uv run swarmory run --team claude-code:claude-haiku-4-5=4 --kit chat --goal "Draft RFC and review edge cases"

# 4. Run on Modal (requires `uv sync --extra modal`)
uv run swarmory run ./my-repo --team claude-code:claude-haiku-4-5=3,codex:gpt-5.4-mini=3 \
  --kit team --sandbox modal --goal "Build feature X" --budget 2.5 --seconds 210
```

## Kits (`kits/`) & External Extensions

| Kit | Purpose | Active Extensions |
| --- | --- | --- |
| `team` | Coding teams (`git.land` bare merge-tree onto `main`, no judge required) | `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall` |
| `chat` | Non-coding teams (no `store.git`, no `mission.toml`) | `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` |
| `eval` | Controlled A/B benchmarks & sealed holdout (`k=3`, SUTVA isolation) | `git_repo`, `judge`, `embargo` (`strict_budget = true`, optional `--blind`) |

Load custom Python extensions directly from `design.toml` with `[[extension]]` (`use = "./my_ext.py:MyExt"`). External files are AST-hashed into the run's `cid`.

## Transparent Proxy & Open-Weight Models

- Pass `--upstream-proxy http://host:port/v1` to route self-hosted vLLM/LiteLLM models at `$0.00` default billing.
- Pass `--subscription` to use single-flight OAuth (`<= 10` seats, `max_containers=1` proxy).
- Pass `--blind` to enable declarative `proxy_policy` tool/beta/field stripping for controlled benchmarks (default is zero mutations).
- Pass `--record-llm` to save normalized requests/responses/token IDs to `llm_calls/<seat>.jsonl`.

## Live Operations, Viewer & Offline Tools

```bash
# Self-explaining health, budget, main pulse, and per-seat state
uv run swarmory status runs/<run-id>

# Read-only web viewer (ViewToken enforced; writes return 403)
uv run swarmory view runs/<run-id> --port 8787

# Live operator controls (reads runs/<run-id>/live.json or --url/--token)
uv run swarmory steer "Focus on failing edge cases" --run runs/<run-id>
uv run swarmory seat add coder-4 --harness codex --model gpt-5.4-mini --run runs/<run-id>
uv run swarmory seat restart coder-1 --run runs/<run-id>
uv run swarmory seat remove coder-2 --run runs/<run-id>
uv run swarmory budget run --usd 10.0 --run runs/<run-id>
uv run swarmory stop --run runs/<run-id>

# Inspect & apply landed commits
uv run swarmory diff runs/<run-id> --stat
uv run swarmory apply runs/<run-id> --to ./my-repo

# Export & offline analysis
uv run swarmory export runs/<run-id> --out ./exported --format bundle
uv run swarmory export runs/<run-id> --out ./traj.jsonl --format trajectories
uv run swarmory why runs/<run-id> claude-1
uv run swarmory fork runs/<run-id> 120 --out ./forks
uv run swarmory compare runs/<run-a> runs/<run-b>
```

## Agent-Side CLI (Stdlib-Only inside Sandboxes)

- `swarmory act <verb> [--field val ...] [--to AUDIENCE] [--on SEQ]`
- `swarmory git-credential get`
- `swarmory inbox [--hook]`

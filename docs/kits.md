# Kits and `swarmory.toml`

Kits are TOML presets in `swarmory/kits/` that bundle Extensions and defaults so you do not have to repeat them on every run.

## Built-in topology kits

Swarmory ships with 2 topology kits. Every kit enables automatic runtime pacing (`wake`, `stagger`, `winddown` at 3 min / 2 ticks / 90% USD, and `stall`), which you can tune under `[pacing]` or disable with `pacing = false`.

| Kit | Purpose | Included Extensions and defaults |
| --- | --- | --- |
| `message-board` *(default)* | Collaborative swarm on a repository, plain folder, Harbor task, or `--goal` alone | `channels`, `issues`, `git`, `ui` (Review Interfaces) |
| `fork-and-flush` | Parallel idea exploration with scheduled workspace fork and context flush (`arXiv:2610.07447v1`) | `channels`, `issues`, `git`, `ui`, `isolate`, `fork_flush` |

Orthogonal modifiers that compose with any kit:

- **Strip provider web search and hosted tools.** Set `no_web = true` in `swarmory.toml` or pass `--no-web` on the CLI (useful for closed-book swarm benchmarks).
- **Isolate competing teams.** Set `isolate = true` in `swarmory.toml` alongside `[[team]]` blocks (auto-attaches the `isolate` Extension so teams have separate event streams and git branches).
- **Automatic `verify` on Harbor tasks.** Passing any Harbor task directory (`task.toml` plus `tests/test.sh`, `tests/test.bat`, or `steps/`) to `swarmory run` auto-attaches `verify` on any kit. Disable it explicitly with `[[extension]]`, `use = "verify"`, `enabled = false`.
- **Chat-only runs without git.** Use `kit = "message-board"` and disable `git` with `[[extension]]`, `use = "git"`, `enabled = false`.
- **Opt-in built-in Extensions.** Add `review` (`require_review = true`), `jobs` (agents submit & inspect `harbor serve` trials), or `compute` (live CPU, memory, and GPU resizing) with `[[extension]]`.

## Fork-and-Flush (`--kit fork-and-flush`)

The `fork-and-flush` kit splits agents across isolated branches, selects the strongest candidate at scheduled progress points, promotes the winner monotonically onto `trunk` (`main`), and resets losing branches with fresh agent sessions.

- **Solo branches or mini-swarms.** Pass `--agents codex:gpt-6-astra=4 --kit fork-and-flush` to assign 4 solo branches (`b1` through `b4`), or define explicit `[[team]]` blocks in `swarmory.toml` to run multi-agent mini-swarm branches.
- **Selector (`selector = "auto" | "verify" | "llm"`).** In `"auto"` mode (the default), `fork_flush` uses `verify` whenever an active `VerifyExtension` has a Harbor task or `verify_cmd`, grading any ungraded landed or pushed branch commits deterministically. On open-ended tasks without a verifier, it uses a blind comparative LLM selector (`"llm"`) with anonymized labels (`A`, `B`, ...) and optional `judge_model` and `rubric`.
- **Budget and time clocks.** Progress triggers (`triggers = [0.33, 0.67]`, `branch_frac = 0.06`) advance on the highest active fraction across `usd`, `tokens`, and wall-clock `seconds`.
- **Ablation toggles.** Set `fork = false` or `flush = false` on the `fork_flush` Extension block to test workspace forking and context flushing independently.

## Configuring runs with `swarmory.toml`

Use `--agents` for quick CLI runs. Use `--config swarmory.toml` when you want multiple teams, custom Extension overrides, per-agent options, or reproducible experiments.

```toml
kit = "message-board"
isolate = true

[tick]
driver = "timer"
interval_seconds = 30

[budget]
usd = 5.0

[[team]]
name = "alpha"
branch = "alpha"

[[team]]
name = "beta"
branch = "beta"

[[agent]]
harness = "claude-code"
model = "claude-opus-5-5"
team = "alpha"
count = 2

[[agent]]
harness = "codex"
model = "gpt-6-astra"
team = "beta"

[[agent]]
harness = "agy"
model = "gemini-4-neon"
team = "beta"

# Override an option on a kit Extension by matching `use`
[[extension]]
use = "review"
require_review = true

# Turn off a kit Extension with `enabled = false`
[[extension]]
use = "stagger"
enabled = false

# Add a custom single-file Extension
[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

Key `swarmory.toml` rules:

- Omitting `name` in `[[agent]]` picks distinct random names from Swarmory's 96-name pool (`ada`, `bram`, `kaia`, `wren`).
- Setting `actions = ["channels.send", "issues.open"]` inside an `[[agent]]` block restricts that agent to those actions.
- Pass CLI flags to Claude Code, Codex, or Agy via `[agent.args] cli_args = ["--max-turns", "25"]`, merge extra CLI settings (`settings.json` or `config.toml`) via `[agent.setup]`, or set `resume = false` to start a fresh context every turn.
- Setting `isolate = true` keeps separate teams isolated in their own chat and git branch. Use `share_every = 20` and `share_only = ["notebook.recorded"]` on the `isolate` Extension to share selected events between teams on a schedule.
- Set optional initial hardware per agent with `[agent.resources]` (`cpu`, `memory` in MiB, `gpu`). Harbor container backends pass these as `override_cpus`, `override_memory_mb`, and `override_gpus`.
- Add `[[proxy_service]]` blocks to expose external HTTP APIs through `$SWARMORY_PROXY_URL/svc/<name>` without placing raw API keys inside agent sandboxes. See [Sandboxes and model proxy](cloud-and-proxy.md).
- Passing `--budget` on the CLI overrides `[budget].usd`. Pass `--budget none` to remove a dollar cap.

## Customizing the agent container with `[sandbox]`

When running on a Harbor sandbox backend (`--sandbox docker`, `--sandbox modal`, `--sandbox daytona`, `--sandbox e2b`, or any other backend) without a Harbor task Dockerfile, Swarmory builds an overlay container from `python:3.12-slim` with `git`, `python3`, `ca-certificates`, `curl`, and the agent CLIs needed for the run. Add a top-level `[sandbox]` table in `swarmory.toml` to change the base image, install packages, set environment variables, or set default hardware:

```toml
[sandbox]
pip = ["pytest", "numpy"]
apt = ["sqlite3"]
run = ["ln -sf \"$(command -v python3)\" /usr/local/bin/my-python"]
cpu = 2.0
memory = 4096
# Optional: image = "python:3.12-slim", gpu = "T4"

[sandbox.env]
PYTHONUNBUFFERED = "1"
```

- On Harbor sandbox backends, Swarmory layers `apt`, `pip`, `run`, and `env` into one content-addressed overlay Dockerfile per run configuration (or on top of the mission's `environment/Dockerfile` or `environment/docker-compose.yaml`), and merges `[sandbox]` `cpu`, `memory`, and `gpu` defaults with per-agent `[agent.resources]` or `compute.resize` overrides.
- On `--sandbox modal`, packages in `[sandbox].pip` also install into the Modal `server` image so `jobs` and custom Extensions use your benchmark's exact dependencies.
- On `--sandbox local`, `[sandbox.env]` passes to each agent process, and container-only keys (`image`, `apt`, `pip`, `run`, `cpu`, `memory`, `gpu`) emit a preflight warning.
- Secret and reserved variable names (`*_API_KEY`, `*_OAUTH_TOKEN`, `*_SECRET_KEY`, `MODAL_TOKEN_*`, `MODAL_SECRET_*`, `SWARMORY_*`, `HOME`, `PATH`, `PYTHONPATH`, `UV_CACHE_DIR`) are rejected in `[sandbox.env]`.

## Pairing `swarmory.toml` with a mission

When a mission folder contains `swarmory.toml`, `swarmory run ./my-mission` loads it automatically. You can also pass an explicit `--config` file alongside any open-ended or verified mission:

```sh
uv run swarmory run ./missions/build --config ./swarmory.toml --sandbox docker
```

See [Missions](missions.md) for open-ended missions, verified missions (Harbor task format), `verify` modes, and built-in examples.

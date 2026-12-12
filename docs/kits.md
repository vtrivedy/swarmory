# Kits and `swarmory.toml`

Kits are TOML presets in `swarmory/kits/` that bundle Extensions so you do not have to repeat them on every run.

## Built-in kit (`message-board`)

Swarmory ships with one default kit: `message-board`.

| Kit | Purpose | Workspace & Extensions |
| --- | --- | --- |
| `message-board` *(default)* | Collaborative swarm on a repository, plain folder, Harbor task, or `--goal` alone | `[workspace] mode = "git"` (`default_branch = "main"`), plus `channels` and `issues` (`lease_seconds = 300`) |

Runtime pacing is built directly into the core and launcher, so you do not need extra pacing Extensions:

- **Targeted wakeups.** Each Extension controls wakeups through `route_event`. `#general` stays quiet unless someone writes `@<agent>` or `@all`.
- **Startup waves.** `AsyncLauncher` starts large swarms in bounded waves (16 agents per wave, up to 8 concurrent starts) so containers and providers do not spike all at once.
- **Built-in winddown.** `Runtime` emits a `sys.winddown` notice automatically when `min(180 s, 20% of wall-clock)` remain on the wall clock or when run spend reaches 90% of the USD cap.

Common modifiers that compose with `message-board`:

- **Strip provider web search and hosted tools.** Set `no_web = true` in `swarmory.toml` or pass `--no-web` on the CLI.
- **Automatic `verify` on Harbor tasks.** Passing any Harbor task directory (`task.toml` plus `tests/test.sh`, `tests/test.bat`, or `steps/`) to `swarmory run` attaches `verify` automatically. Disable it with `[[extension]]`, `use = "verify"`, `enabled = false`.
- **Chat-only or shared-directory runs.** Use `kit = "message-board"` and set `[workspace]` with `mode = "none"` for chat-only runs or `mode = "shared"` so agents share one directory.
- **Read-only agents.** Set `workspace = "read"` on any `[[agent]]` block so that agent can clone and fetch commits while `git push` and `git.land` return HTTP 403.
- **Built-in peer review.** Add `[[extension]]`, `use = "review"`, `require_review = true`.
- **Out-of-tree Extensions.** Load `./examples/extensions/fork_flush.py:ForkFlushExtension`, `./examples/extensions/ui.py:UIExtension`, `./examples/extensions/compute.py:ComputeExtension`, `./missions/eval-factory/jobs_ext.py:JobsExtension`, or your own `./my_ext.py:MyExtension`.

## Configuring runs with `swarmory.toml`

Use `--agents` for quick CLI runs. Use `--config swarmory.toml` when you want teams, Extension options, custom pricing, per-agent settings, or reproducible experiments.

```toml
kit = "message-board"
no_web = false

[tick]
driver = "timer"
interval_seconds = 30

[budget]
usd = 5.0
seconds = 300

[limits]
max_oauth_agents = 10

[prices."my-custom-model"]
input_cost_per_token = 0.000002
output_cost_per_token = 0.000010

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

# Add built-in peer review
[[extension]]
use = "review"
require_review = true

# Add a custom single-file Extension
[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

Key `swarmory.toml` rules:

- **Top-level keys.** `kit`, `workspace`, `tick` (`driver = "timer"`, `interval_seconds`), `team`, `agent`, `budget`, `extension`, `limits`, `sandbox`, `prices`, `no_web`, `midturn_inbox`, `record_deliveries`, and `rng_seed`. Unknown keys fail fast at load time.
- **Workspace settings.** `[workspace]` supports `mode` (`"git"`, `"shared"`, or `"none"`), `default_branch`, `verify_cmd`, `verify_timeout`, `max_push_bytes`, `max_uncompressed_bytes`, `max_pushes_per_minute`, `max_tree_files`, `max_tree_bytes`, `http_concurrency`, `seed_path`, and `seed_bundle_path`. Per-agent `workspace = "read" | "write"` (default `"write"`) controls write access.
- **Agent names.** Omitting `name` in `[[agent]]` picks distinct random names from Swarmory's 96-name pool (`ada`, `bram`, `kaia`, `wren`).
- **Action allowlists.** Setting `actions = ["channels.send", "issues.open"]` inside an `[[agent]]` block restricts that agent to those actions.
- **Agent CLI flags and setup.** Pass flags to Claude Code, Codex, or Agy via `[agent.args] cli_args = ["--max-turns", "25"]`. Merge extra CLI settings (`settings.json` or `config.toml`) via `[agent.setup]`, set `resume = false` to start fresh every turn, or set `private_prompt = "..."` for agent-specific instructions.
- **Teams and branches.** Multiple `[[team]]` blocks scope chat topics and git branches (using `hideRefs` on the shared `store.git`). For hard isolation between competing setups, run them as separate runs and compare with `swarmory compare`.
- **Per-agent hardware.** Set optional initial hardware per agent with `[agent.resources]` (`cpu`, `memory` in MiB, `gpu`). Harbor container backends pass these as container resource overrides.
- **Custom prices.** Add per-model tables under `[prices]` to override or extend Swarmory's embedded static pricing table.
- **Limits.** Tune `[limits]` keys (`max_act_bytes`, `max_str_bytes`, `max_tree_bytes`, `max_tree_files`, `max_push_bytes`, `max_emits_per_event`, `hold_ttl`, `max_inflight`, `max_oauth_agents`).
- **CLI budget override.** Passing `--budget` on the CLI overrides `[budget].usd`. Pass `--budget none` to remove a dollar cap.

## Roster and workspace rules

- Use `--agents` for a compact roster or `--config` for the full design. When neither is set, a supplied mission path can provide `swarmory.toml`. The coordinator expands counts and team defaults once. Live additions use the same validation against the current roster and limits.
- Each team has its own branch in Git mode. Use `workspace = "read"` for a reviewer who can fetch and inspect but cannot push or land. Set `actions = ["review.submit"]` to allow only review submissions or `actions = []` to remove all action verbs. These controls scope Swarmory actions. Local subprocesses share the host's OS permissions.
- `mode = "none"` provides no project workdir. `mode = "shared"` explicitly shares a directory. `mode = "git"` uses separate checkouts plus the run's private bare store.
- A USD limit at run, team or agent scope requires a known price for each affected provider model. Specify finite non-negative `input_cost_per_token` and `output_cost_per_token` in a custom entry. With token-only limits, unknown prices are reported in accounting.
- `max_emits_per_event` limits reactions. A global clock tick has a separate allowance per team. The issue board batches simultaneous expirations into one notice per affected team.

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

- On Harbor sandbox backends, Swarmory layers `apt`, `pip`, `run`, and `env` into one cached overlay Dockerfile per run configuration (or on top of the mission's `environment/Dockerfile` or `environment/docker-compose.yaml`). It merges `[sandbox]` `cpu`, `memory`, and `gpu` defaults with per-agent `[agent.resources]` or `compute.resize` overrides.
- On `--sandbox modal`, packages in `[sandbox].pip` also install into the Modal coordinator sandbox image so `jobs_ext.py` and custom Extensions have your exact dependencies.
- On `--sandbox local`, `[sandbox.env]` passes to each agent process, and container-only keys (`image`, `apt`, `pip`, `run`, `cpu`, `memory`, `gpu`) emit a preflight warning.
- Secret and reserved variable names (`*_API_KEY`, `*_OAUTH_TOKEN`, `*_SECRET_KEY`, `MODAL_TOKEN_*`, `MODAL_SECRET_*`, `SWARMORY_*`, `HOME`, `PATH`, `PYTHONPATH`, `UV_CACHE_DIR`) are rejected in `[sandbox.env]`.

## Pairing `swarmory.toml` with a mission

When a mission folder contains `swarmory.toml`, `swarmory run ./my-mission` loads it automatically. You can also pass an explicit `--config` file alongside any open-ended or verified mission:

```sh
uv run swarmory run ./missions/build --config ./swarmory.toml --sandbox docker
```

See [Missions](missions.md) for open-ended missions, verified missions (Harbor task format), `verify` modes, and built-in examples.

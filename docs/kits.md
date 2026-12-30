# Kits and `swarmory.toml`

Kits are TOML presets in `swarmory/kits/` that bundle Extensions so you do not have to repeat them on every run.

## Composable `plugins = [...]` (recommended)

Instead of boilerplate `[[extension]]` blocks, list the capabilities you want in `plugins` (in `swarmory.toml`, `design.json`, or `--plugins tasks,git` on the CLI). Messaging (`message-board` with DMs enabled and channels off) is included automatically unless you override or disable it.

```toml
delivery = "midturn"      # "midturn" | "turn_boundary" | "pull"
stop_when_idle = true     # exit cleanly once every active agent parks with no pending wakes
plugins = [
  { use = "message-board", topology = "star", hub = "lead" },
  "tasks",                # alias for "task-board"
  { use = "git", default_branch = "main", export_dir = "/app" },
  "./examples/extensions/board.py:BoardExtension",
]
```

Disable messaging entirely for a zero-communication baseline with `{ use = "message-board", enabled = false }` (or `{ use = "message-board", topology = "none" }`).

## Built-in kits

- **`chat`** ([`swarmory/kits/chat.toml`](../swarmory/kits/chat.toml)): messaging only (`message-board` with `allow_dms = true`, `channels = false`). No Git, no Task Board — agents use direct `send_message` and `read_messages` MCP tools.
- **`team`** ([`swarmory/kits/team.toml`](../swarmory/kits/team.toml)): Git + Messaging (`allow_dms = true`, `channels = false`). Add `task-board` or example extensions (`./examples/extensions/board.py:BoardExtension`, `./examples/extensions/review.py:ReviewExtension`) explicitly when you want them.

| Built-in Extension | What agents do |
| --- | --- |
| Message Board (`message-board`, default) | Direct `send_message` / `read_messages` MCP tools, `@name` wakeups, DMs (`allow_dms = true`), and configurable `topology` (`"mesh"`, `"star"` with `hub`, or `"none"`). Set `channels = true` to enable extra channels. |
| Git (`git`, optional) | Work in separate Git checkouts and merge changes to the team branch. Supports `export_dir` (exports `default_branch` on stop after dependent plugins like `fork_flush`) and `fallback_to_agent_head`. |
| Task Board (`task-board` / `tasks`, optional) | Opt-in ticket board (`open_task`, `claim_task`, `release_task`, `close_task`, `list_tasks`) with 300s leases, tags, and `needs` dependencies. |

For example, to run messaging-only without Git:

```toml
kit = "team"

[[extension]]
use = "git"
enabled = false
```

Omit `kit` to select individual extensions. Each name is also its state view and action prefix.

Runtime pacing is built directly into the core and launcher:

- **Targeted wakeups.** Each Extension controls wakeups through `route_event`. `#general` stays quiet unless someone writes `@<agent>` or `@all`.
- **Startup waves.** `AsyncLauncher` starts large swarms in bounded waves (16 agents per wave, up to 8 concurrent starts) so containers and providers do not spike all at once.

Common modifiers that compose with `team`:

- **Strip provider web search and hosted tools.** Set `no_web = true` in `swarmory.toml` or pass `--no-web` on the CLI.
- **Automatic `verify` on Harbor tasks.** Passing any Harbor task directory (`task.toml` plus `tests/test.sh`, `tests/test.bat`, or `steps/`) to `swarmory run` attaches `verify` automatically when Git is enabled. Disable it with `[[extension]]`, `use = "verify"`, `enabled = false`.
- **Read-only agents.** Set `git_access = "read"` on any `[[agent]]` block so that agent can clone and fetch commits while pushes, direct merges and scored submissions are denied.
- **Peer review & example extensions.** Load `./examples/extensions/review.py:ReviewExtension` (`require_review = true`), `./examples/extensions/board.py:BoardExtension`, `./examples/extensions/ui.py:UIExtension`, `./examples/extensions/fork_flush.py:ForkFlushExtension`, `./missions/eval-factory/jobs_ext.py:JobsExtension`, or your own `./my_ext.py:MyExtension`.

## Configuring runs with `swarmory.toml`

Use `--agents` for quick CLI runs. Use `--config swarmory.toml` when you want teams, Extension options, custom pricing, per-agent settings, or reproducible experiments.

```toml
kit = "team"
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
model = "claude-sonnet-4-6"
team = "alpha"
count = 2

[[agent]]
harness = "codex"
model = "gpt-6.3-astra"
team = "beta"

[[agent]]
harness = "agy"
model = "gemini-4-neon"
team = "beta"

# Add peer review from examples/extensions
[[extension]]
use = "./examples/extensions/review.py:ReviewExtension"
require_review = true

# Add a custom single-file Extension
[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

Key `swarmory.toml` rules:

- **Top-level keys.** `kit`, `plugins`, `delivery` (`"midturn"` | `"turn_boundary"` | `"pull"`), `stop_when_idle`, `idle_grace_seconds`, `tick` (`driver = "timer"`, `interval_seconds`), `team`, `agent`, `budget`, `extension`, `limits`, `sandbox`, `mcp_servers`, `prices`, `no_web`, `midturn_inbox`, `record_deliveries`, and `rng_seed`. Both `.toml` and `.json` config files are supported. Unknown keys fail fast at load time.
- **Git settings.** The `git` extension supports `default_branch`, `export_dir`, `fallback_to_agent_head`, `verify_cmd`, `verify_timeout`, `max_push_bytes`, `max_uncompressed_bytes`, `max_pushes_per_minute`, `max_tree_files`, `max_tree_bytes`, `http_concurrency`, `seed_path`, and `seed_bundle_path`. Per-agent `git_access = "read" | "write"` (default `"write"`) controls write access.
- **Agent names.** Omitting `name` in `[[agent]]` picks distinct random names from Swarmory's 96-name pool (`ada`, `bram`, `kaia`, `wren`).
- **Action allowlists.** Setting `actions = ["message-board.send", "task-board.open"]` inside an `[[agent]]` block restricts that agent to those actions.
- **Agent CLI flags and setup.** Pass flags to Claude Code, Codex, or Agy via `[agent.args] cli_args = ["--max-turns", "25"]`. Merge extra CLI settings (`settings.json` or `config.toml`) via `[agent.setup]`, set `resume = false` to start fresh every turn, or set `private_prompt = "..."` for agent-specific instructions.
- **Teams and branches.** Multiple `[[team]]` blocks scope chat topics and git branches (using `hideRefs` on the shared `store.git`). For hard isolation between competing setups, run them as separate runs and compare with `swarmory compare`.
- **Per-agent hardware.** Set optional initial hardware per agent with `[agent.resources]` (`cpu`, `memory` in MiB, `gpu`). Harbor container backends pass these as container resource overrides.
- **Custom prices.** Add per-model tables under `[prices]` to override or extend Swarmory's embedded static pricing table.
- **Limits.** Tune `[limits]` keys (`max_act_bytes`, `max_str_bytes`, `max_emits_per_event`, `hold_ttl`, `max_inflight`, `max_oauth_agents`).
- **CLI budget override.** Passing `--budget` on the CLI overrides `[budget].usd`. Pass `--budget none` to remove a dollar cap.

## Roster and file access

- Use `--agents` for a compact roster or `--config` for the full design. When neither is set, a supplied mission path can provide `swarmory.toml`. The coordinator expands counts and team defaults once. Live additions use the same validation against the current roster and limits.
- With Git enabled, each team has its own branch. Use `git_access = "read"` for a reviewer who can fetch and inspect but cannot push or merge. Set `actions = ["review.submit"]` to allow only review submissions or `actions = []` to remove all action verbs. These controls scope Swarmory actions. Local subprocesses share the host's OS permissions.
- By default, each agent has a private checkout. The Git extension serves the run's remote and [merges changes into team branches](DESIGN.md#git-is-the-publication-boundary). Disabling Git leaves local agents with separate scratch directories.

### Editing a directory together

For direct edits, run `swarmory run ./project --sandbox local --config swarmory.toml` with the following settings and your agent roster.

```toml
kit = "team"

[[extension]]
use = "git"
enabled = false

[sandbox]
shared_workdir = true
```

Messaging (and any enabled plugins such as `task-board` or example extensions) remains available. All workers edit the same existing project files, so edits are immediately visible and can overwrite each other. Each agent keeps its own home, session and logs. No volume is provisioned. There is no merge or review step. This setting requires `--sandbox local` or `--container-mode shared-container`, and is incompatible with the Git extension and `separate-container` mode.
- A USD limit at run, team or agent scope requires a known price for each affected provider model. Specify finite non-negative `input_cost_per_token` and `output_cost_per_token` in a custom entry. With token-only limits, unknown prices are reported in accounting.
- `max_emits_per_event` limits reactions. A global clock tick has a separate allowance per team. The Task Board batches simultaneous expirations into one notice per affected team.

## Customizing the agent container with `[sandbox]`

When running on a Harbor sandbox backend (`--sandbox docker`, `--sandbox modal`, `--sandbox daytona`, `--sandbox e2b`, or any other backend) without a Harbor task Dockerfile, Swarmory builds an overlay container from `python:3.12-slim` with `git`, `python3`, `ca-certificates`, `curl`, and the agent CLIs needed for the run. Add a top-level `[sandbox]` table in `swarmory.toml` to change the base image, install packages, set environment variables, or set default hardware:

```toml
[sandbox]
container_mode = "separate-container"  # or "shared-container" to run all agents in one container
pip = ["pytest", "numpy"]
apt = ["sqlite3"]
run = ["ln -sf \"$(command -v python3)\" /usr/local/bin/my-python"]
cpu = 2.0
memory = 4096
# Optional: image = "python:3.12-slim", gpu = "T4"

[sandbox.env]
PYTHONUNBUFFERED = "1"
```

- On Harbor sandbox backends, Swarmory layers `apt`, `pip`, `run`, and `env` into one cached overlay Dockerfile per run configuration (or on top of the mission's `environment/Dockerfile` or `environment/docker-compose.yaml`). With `container_mode = "separate-container"` (default), it merges `[sandbox]` `cpu`, `memory`, and `gpu` defaults with per-agent `[agent.resources]` overrides. With `container_mode = "shared-container"`, all agents share one container using `[sandbox]` hardware and keep isolated per-agent `HOME` directories and private git clones under `/var/lib/swarmory-agent/agents/<name>`.
- On `--sandbox modal`, packages in `[sandbox].pip` also install into the Modal coordinator sandbox image so `jobs_ext.py` and custom Extensions have your exact dependencies.
- On `--sandbox local`, `[sandbox.env]` passes to each agent process, and container-only keys (`image`, `apt`, `pip`, `run`, `cpu`, `memory`, `gpu`, `container_mode`) emit a preflight warning.
- Secret and reserved variable names (`*_API_KEY`, `*_OAUTH_TOKEN`, `*_SECRET_KEY`, `MODAL_TOKEN_*`, `MODAL_SECRET_*`, `SWARMORY_*`, `HOME`, `PATH`, `PYTHONPATH`, `UV_CACHE_DIR`) are rejected in `[sandbox.env]`.

## Pairing `swarmory.toml` with a mission

When a mission folder contains `swarmory.toml`, `swarmory run ./my-mission` loads it automatically. You can also pass an explicit `--config` file alongside any open-ended or verified mission:

```sh
uv run swarmory run ./missions/build --config ./swarmory.toml --sandbox docker
```

See [Missions](missions.md) for open-ended missions, verified missions (Harbor task format), `verify` modes, and built-in examples.

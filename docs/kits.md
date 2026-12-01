# Kits and `design.toml`

Kits are TOML presets in `swarmory/kits/` that bundle Extensions and defaults so you do not have to repeat them on every run.

## Built-in kits

| Kit | Purpose | Included Extensions and defaults |
| --- | --- | --- |
| `team` | Coding teams with shared git landing | `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall` |
| `chat` | Discussion or research teams with no git repo | `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` |
| `eval` | Controlled benchmarks with sealed holdout | `git_repo`, `judge` (`holdout_k = 3`), `embargo`, `strict_budget = true` |
| `blind` | Benchmarks with provider-hosted tools stripped | Sets `proxy_policy` to `blind = true` |

Combine multiple kits on the CLI with commas (`--kit eval,blind`) or in `design.toml` with `kits = ["eval", "blind"]`.

## Configuring runs with `design.toml`

Use `--team` for quick CLI runs. Use `--design design.toml` when you want groups, custom Extension overrides, per-seat options, or reproducible experiments.

```toml
kits = ["team"]
embargo = true

[tick]
driver = "wall"
period = 30

[budget]
usd = 5.0

[[group]]
name = "alpha"
branch = "alpha"

[[group]]
name = "beta"
branch = "beta"

[[seat]]
harness = "claude-code"
model = "claude-opus-5-5"
group = "alpha"
count = 2

[[seat]]
harness = "codex"
model = "gpt-6-astra"
group = "beta"

[[seat]]
harness = "agy"
model = "gemini-4-neon"
group = "beta"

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

Key `design.toml` rules:

- Omitting `name` in `[[seat]]` picks distinct random names from Swarmory's 96-name pool (`ada`, `bram`, `kaia`, `wren`).
- Setting `actions = ["channels.send", "issues.open"]` inside a `[[seat]]` block restricts that agent to only those actions.
- Pass any CLI flags straight to Claude Code, Codex, or Agy via `[seat.args] cli_args = ["--max-turns", "25"]`, merge extra harness settings (`settings.json` or `config.toml`) via `[seat.setup]`, or set `resume = false` to start a fresh context every turn.
- Setting `embargo = true` keeps separate groups isolated in their own chat and git branch. Use `share_every = 20` and `share_only = ["notebook.recorded"]` on the `embargo` Extension to share selected updates between teams on a schedule.
- Set optional initial hardware per seat with `[seat.resources]` (`cpu`, `memory` in MiB, `gpu`). Modal sandboxes pass these values directly to each seat container.
- Add `[[proxy_service]]` blocks to expose external HTTP APIs through `$SWARMORY_PROXY_URL/svc/<name>` without placing raw API keys inside agent sandboxes. See [Cloud deployment and model proxy](cloud-and-proxy.md).
- Passing `--budget` on the CLI overrides `[budget].usd`. Pass `--budget none` to remove a dollar cap.

## Customizing the seat image with `[sandbox]`

The default Modal seat image includes Python 3.12, git, and the agent CLIs, without `pytest` or project packages. Add a top-level `[sandbox]` table in `design.toml` to install tools, set environment variables, or set default hardware for every seat:

```toml
[sandbox]
pip = ["pytest", "numpy"]
apt = ["sqlite3"]
run = ["ln -sf \"$(command -v python3)\" /usr/local/bin/my-python"]
cpu = 2.0
memory = 4096
# Optional: image = "python:3.12-slim" (or a Modal "im-..." ID), gpu = "T4"

[sandbox.env]
PYTHONUNBUFFERED = "1"
```

- On `--sandbox modal`, Swarmory layers `apt`, `pip`, `run`, and `env` onto the agent image (cached by Modal) and applies `cpu`, `memory`, and `gpu` as defaults that `[seat.resources]` or `compute.resize` can override per seat. Packages in `[sandbox].pip` also install into the Modal server container (replacing the default `harbor` pin when you specify your own) so Harbor jobs and custom repo adapters use your benchmark's exact dependencies.
- On `--sandbox local`, `[sandbox.env]` is passed to each seat process and Modal-only build keys (`image`, `apt`, `pip`, `run`, `cpu`, `memory`, `gpu`) emit a preflight warning.
- Secret and reserved variable names (`*_API_KEY`, `*_OAUTH_TOKEN`, `*_SECRET_KEY`, `MODAL_TOKEN_*`, `MODAL_SECRET_*`, `SWARMORY_*`, `HOME`, `PATH`, `PYTHONPATH`, `UV_CACHE_DIR`) are rejected in `[sandbox.env]`.

## Pairing `design.toml` with a mission

When a mission folder contains `design.toml`, `swarmory run ./my-mission` loads it automatically. You can also pass an explicit `--design` file alongside any mission folder:

```sh
uv run swarmory run ./my-mission --design ./design.toml
```

See [Missions](missions.md) for mission folder layouts, `BRIEF.md`, graded `mission.toml` benchmarks, and built-in examples.

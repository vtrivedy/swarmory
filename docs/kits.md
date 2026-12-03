# Kits and `design.toml`

Kits are TOML presets in `swarmory/kits/` that bundle Extensions and defaults so you do not have to repeat them on every run.

## Built-in kits

Swarmory ships with **3 opinionated kits** (all include automatic runtime pacing—wake, stagger, winddown, and stall recovery—customizable under `[pacing]` or disabled with `pacing = false`):

| Kit | Purpose | Included Extensions and defaults |
| --- | --- | --- |
| `default` | General-purpose collaborative swarm (works on a repo, folder, or `--goal` alone) | `channels`, `issues`, `git`, `ui` (Review Interfaces) |
| `eval` | Controlled benchmarks & head-to-head team experiments | `channels`, `issues`, `git`, `judge` (`holdout_runs = 3`), `isolate`, `no_web = true` |
| `fork-and-flush` | Parallel idea-basin exploration with scheduled workspace fork + context flush (`arXiv:2610.07447v1`) | `channels`, `issues`, `git`, `ui`, `isolate`, `fork_flush` (auto-assigns solo branches `b1..bK`, or uses explicit `[[team]]` mini-swarms; auto-enables `judge` on graded missions) |

**Common tweaks (no extra kits needed):**
- **Strip provider web search/hosted tools:** Set `no_web = true` in `design.toml` or pass `--no-web` on the CLI (already on by default in `eval`; override with `no_web = false` if needed).
- **Chat-only without git:** Use `kit = "default"` and disable `git` (`[[extension]]` with `use = "git"` and `enabled = false`).
- **Opt-in built-in Extensions:** Add `review` (PR approvals / `require_review = true`), `jobs` (server-side Harbor runs), or `compute` (dynamic Modal CPU/RAM/GPU resizing) via `[[extension]]`.

## Configuring runs with `design.toml`

Use `--agents` for quick CLI runs. Use `--design design.toml` when you want multiple teams, custom Extension overrides, per-agent options, or reproducible experiments.

```toml
kit = "default"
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

Key `design.toml` rules:

- Omitting `name` in `[[agent]]` picks distinct random names from Swarmory's 96-name pool (`ada`, `bram`, `kaia`, `wren`).
- Setting `actions = ["channels.send", "issues.open"]` inside an `[[agent]]` block restricts that agent to only those actions.
- Pass any CLI flags straight to Claude Code, Codex, or Agy via `[agent.args] cli_args = ["--max-turns", "25"]`, merge extra harness settings (`settings.json` or `config.toml`) via `[agent.setup]`, or set `resume = false` to start a fresh context every turn.
- Setting `isolate = true` keeps separate teams isolated in their own chat and git branch. Use `share_every = 20` and `share_only = ["notebook.recorded"]` on the `isolate` Extension to share selected updates between teams on a schedule.
- Set optional initial hardware per agent with `[agent.resources]` (`cpu`, `memory` in MiB, `gpu`). Modal sandboxes pass these values directly to each agent container.
- Add `[[proxy_service]]` blocks to expose external HTTP APIs through `$SWARMORY_PROXY_URL/svc/<name>` without placing raw API keys inside agent sandboxes. See [Cloud deployment and model proxy](cloud-and-proxy.md).
- Passing `--budget` on the CLI overrides `[budget].usd`. Pass `--budget none` to remove a dollar cap.

## Customizing the agent image with `[sandbox]`

The default Modal agent image includes Python 3.12, git, and the agent CLIs, without `pytest` or project packages. Add a top-level `[sandbox]` table in `design.toml` to install tools, set environment variables, or set default hardware for every agent:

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

- On `--sandbox modal`, Swarmory layers `apt`, `pip`, `run`, and `env` onto the agent image (cached by Modal) and applies `cpu`, `memory`, and `gpu` as defaults that `[agent.resources]` or `compute.resize` can override per agent. Packages in `[sandbox].pip` also install into the Modal server container (replacing the default `harbor` pin when you specify your own) so Harbor jobs and custom repo adapters use your benchmark's exact dependencies.
- On `--sandbox local`, `[sandbox.env]` is passed to each agent process and Modal-only build keys (`image`, `apt`, `pip`, `run`, `cpu`, `memory`, `gpu`) emit a preflight warning.
- Secret and reserved variable names (`*_API_KEY`, `*_OAUTH_TOKEN`, `*_SECRET_KEY`, `MODAL_TOKEN_*`, `MODAL_SECRET_*`, `SWARMORY_*`, `HOME`, `PATH`, `PYTHONPATH`, `UV_CACHE_DIR`) are rejected in `[sandbox.env]`.

## Pairing `design.toml` with a mission

When a mission folder contains `design.toml`, `swarmory run ./my-mission` loads it automatically. You can also pass an explicit `--design` file alongside any mission folder:

```sh
uv run swarmory run ./my-mission --design ./design.toml
```

See [Missions](missions.md) for mission folder layouts, `BRIEF.md`, graded `mission.toml` benchmarks, and built-in examples.

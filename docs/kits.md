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
model = "gpt-6.2-astra"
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

## Pairing `design.toml` with a mission

Pass a mission folder alongside `--design` to run a specific team and Extension setup on that mission:

```sh
uv run swarmory run ./my-mission --design ./design.toml
```

See [Missions](missions.md) for mission folder layouts, `BRIEF.md`, graded `mission.toml` benchmarks, and built-in examples.

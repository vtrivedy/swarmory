# Kits, `design.toml`, and `mission.toml`

Kits are TOML presets in `kits/` that bundle Extensions and defaults so you do not have to repeat them on every run.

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
- Setting `embargo = true` walls off groups from one another across events, reads, and git fetches. Each group gets its own branch and isolated git view.
- Passing `--budget` on the CLI overrides `[budget].usd`. Pass `--budget none` to remove a dollar cap.

## Controlled benchmarks with `mission.toml`

Most coding and chat runs only need a folder and `--goal` (or a `BRIEF.md` file). Add a `mission.toml` when you want automated grading, frozen files, and sealed holdout evaluation with the `judge` Extension.

A mission folder has this layout:

```text
my-mission/
  mission.toml
  BRIEF.md
  seed/                  # Initial repo files given to agents
  private/
    <target>.gate.jsonl     # Cases run on every `judge.submit`
    <target>.holdout.jsonl  # Sealed cases run `holdout_k` times at run end
```

Example `mission.toml`:

```toml
frozen = ["eval_spec.py"]
aggregate = "mean"

[[target]]
id = "rle"
says = "Run-length encode and decode"
paths = ["solver.py"]
landing = "replace"
metric = "fraction"
better = "higher"
runner = "python-call"
seconds = 10
```

Each line in `private/rle.gate.jsonl` and `private/rle.holdout.jsonl` is a JSON case:

```json
{"id": "enc_basic", "call": "solver:rle_encode", "args": ["aaabbc"], "want": "3a2b1c"}
```

When an agent pushes a commit and runs `swarmory act judge.submit --body '{"target":"rle","commit":"<sha>"}'`, `judge` checks that no frozen files changed, grades the commit in an isolated no-network sandbox, lands the commit if it beats the standing score, and runs the sealed holdout suite when the run ends.

Run `swarmory compare runA runB` to compare runs at equal dollar spend.

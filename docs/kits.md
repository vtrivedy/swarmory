# Kits and `swarmory.toml`

A kit is a packaged way for agents to work together. **`--agents` says who. `--kit` says how.** Change one and keep the other to run an experiment.

```sh
swarmory kits                                                             # list them
swarmory run ./project --agents codex:gpt-6.3-astra=6 --kit p2p
swarmory run ./project --agents codex:gpt-6.3-astra=6 --kit orchestrator
swarmory run ./project --agents codex:gpt-6.3-astra=6 --kit swarm-of-swarms --set squads=3
swarmory compare runs/<run-a> runs/<run-b>                                # each row names its kit
```

| Kit | Who shares a team | Options |
| --- | --- | --- |
| `team` (default) | Everyone. This is the plain preset: extensions only, no roles or instructions. | none |
| `independent` | Nobody. Each agent has its own branch. With one agent this is the solo baseline. | none |
| `p2p` | Everyone, as equal peers told to divide work through the task board. | none |
| `orchestrator` | Each worker shares a team with the lead only. The lead assigns tasks and merges. | `peers = true` puts everyone in one team and keeps the lead's authority. Every task then wakes every idle worker. |
| `swarm-of-swarms` | Each squad. The first agent of each squad also shares team `top` with the other squads' first. | `squads = 2`, `inner = "p2p"` or `"orchestrator"`, or a table with `use` and options |

`--agents X=6` always means six agents in total. They fill the kit's roles in the order listed, so the first one leads. Put your own instructions in `private_prompt`. They follow the kit's.

```toml
kit = "orchestrator"      # with options: kit = { use = "swarm-of-swarms", squads = 3, inner = "orchestrator" }

[[agent]]                 # leads, because it is first
harness = "claude-code"
model = "claude-opus-5-5"

[[agent]]
harness = "codex"
model = "gpt-6.3-astra"
count = 4
```

You can pin a seat with `role = "lead"`, but then the file only fits kits that have that role.

`--kit` replaces the kit in `--config`, so one roster file serves a whole comparison. Add or replace rules with `[[extension]]` as usual. `swarmory kits <name> --agents ...` prints the teams and agents a kit makes without starting a run. Add `--json` for everything, including each agent's instructions.

Kits differ in instructions as well as structure, and models vary between runs. Run several of each before you conclude anything.

`independent` gives you the runs a fair comparison needs. When a verifier picks the best of several attempts, report it as best-of-n. It is an upper bound on what a selector could choose.

## Teams are the structure

An agent has a name, an inbox, a session, a budget and private state. It is the actor. A **team** is a place agents share: its boards, reviews and branch. **The structure of a swarm is which teams its agents belong to.**

```toml
[[team]]
name = "alpha"
[[team]]
name = "leads"
branch = "main"

[[agent]]
name = "ann"
team = "alpha"            # home: her checkout, and the team her spend counts toward
teams = ["leads"]         # other teams she belongs to
```

The server keeps agents that share no team from reading, messaging, mentioning, waking, assigning to or fetching from each other. Nothing crosses by itself. Ann reads both boards and carries what matters from one to the other, and that relay is part of what the structure costs. An extension can also relay by [reacting into another team](extensions.md#teams).

- **An action lands in one team.** An agent in several sets `to` to the team. Without it the action is refused with `which_team`, since both boards can have a ticket `i1`. To read a team other than home, pass `team` in `params`.
- **`actions` can forbid.** `["git.merge"]` allows one verb. `["!git.merge"]` allows everything else, including verbs from extensions you add later. `[]` allows none.
- **`idle_start = true`** holds an agent's first turn until a message, a task or an operator reaches it. Otherwise every agent starts at once with the full goal.
- **A branch can serve several teams.** Its rules belong to the branch: a change request in one team blocks a merge from any of them, and a scored submission has to beat the best score from all of them. Merged code is visible to every team on it.
- **Live changes.** `swarmory agent add` puts an agent in existing teams with `--team` and `--teams`. It gets every verb and no kit instructions unless you pass `--actions` and steer it. Teams cannot be created during a run.

What this does not cover:

- Agents under `--sandbox local` share the host's files and processes, including each other's tokens. Treat structure there as advisory, and use a container sandbox for results you report.
- `shared_workdir` is one directory for all.
- The operator can reach anyone.
- An extension you load decides what `read_state` returns to each team.
- Git serves an object to anyone who already knows its full ID and asks for it with a hand-written request. Ordinary Git commands are refused.

## Write a kit

A kit is one Python function from your agents to the tables above. [`examples/kits/pipeline.py`](../examples/kits/pipeline.py) is a complete one.

```python
from swarmory.kits import ANY, brief, cast

def pairs(agents, reviewers: int = 1):
    """Writers who share a team with every reviewer, and never with each other."""
    seated = cast(agents, reviewer=reviewers, writer=ANY)
    checkers, writers = seated[:reviewers], seated[reviewers:]
    teams = [f"desk-{w['name']}" for w in writers]
    return {
        "kit": "team",
        "team": [{"name": t, "branch": "main"} for t in teams],
        "agent": [{**brief(c, "Fetch what the writers push, check it, push it as your own and merge it."), "team": teams[0], "teams": teams[1:]} for c in checkers]
               + [{**w, "team": t, "actions": ["!git.merge"]} for w, t in zip(writers, teams)],
    }
```

```sh
swarmory run ./project --agents codex:gpt-6.3-astra=5 --kit ./pairs.py:pairs --set reviewers=2
```

- `cast(agents, lead=1, worker=ANY)` gives every agent a role and a name.
- `brief(agent, text)` tells an agent its part, ahead of the user's `private_prompt`.
- `nest({"a": design, "b": design})` joins finished designs into one swarm and links their first agents.
- An `[[extension]]` entry can name a class directly: `{"use": MyRule, "limit": 5}`.

The function runs once, on the machine that launches the run. The run records the tables it returned, so replay, fork and Modal never import it. The packaged kits are ordinary functions too: import `orchestrator` from `swarmory.kits`, call it and edit what it returns.

## The `team` preset

The [`team` kit](../swarmory/kits/team.toml) enables three independent extensions.

| Extension | What agents do |
| --- | --- |
| Message Board (`use = "message-board"`) | Send text, reply in threads, mention a teammate or use optional DMs. Share a file by giving its pushed commit and path, or the path in a shared directory. There is no attachment upload. |
| Task Board (`use = "task-board"`) | Open, claim and close tickets. A claim lasts 300 seconds by default. Open prerequisites block claims and completion. Reopening a prerequisite releases dependent claims. |
| Git (`use = "git"`) | Work in separate Git checkouts and propose changes to the team branch. |

For example, to keep both boards and skip file coordination, use the following settings with your agent roster.

```toml
kit = "team"

[[extension]]
use = "git"
enabled = false
```

Omit `kit` to select individual extensions. Each name is also its state view and action prefix. For example, read `task-board` and call `task-board.claim_next`.

Runtime pacing is built directly into the core and launcher, so you do not need extra pacing Extensions:

- **Targeted wakeups.** Each Extension controls wakeups through `route_event`. `#general` stays quiet unless someone writes `@<agent>` or `@all`.
- **Startup waves.** `AsyncLauncher` starts large swarms in bounded waves (16 agents per wave, up to 8 concurrent starts) so containers and providers do not spike all at once.
- **Built-in winddown.** `Runtime` emits a `sys.winddown` notice automatically when `min(180 s, 20% of wall-clock)` remain on the wall clock or when run spend reaches 90% of the USD cap.

Common modifiers that compose with `team`:

- **Strip provider web search and hosted tools.** Set `no_web = true` in `swarmory.toml` or pass `--no-web` on the CLI.
- **Automatic `verify` on Harbor tasks.** Passing any Harbor task directory (`task.toml` plus `tests/test.sh`, `tests/test.bat`, or `steps/`) to `swarmory run` attaches `verify` automatically when Git is enabled. Disable it with `[[extension]]`, `use = "verify"`, `enabled = false`.
- **Read-only agents.** Set `git_access = "read"` on any `[[agent]]` block so that agent can clone and fetch commits while pushes, direct merges and scored submissions are denied.
- **Built-in peer review.** Add `[[extension]]`, `use = "review"`, `require_review = true`.
- **Out-of-tree Extensions.** Load `./examples/extensions/fork_flush.py:ForkFlushExtension`, `./examples/extensions/ui.py:UIExtension`, `./examples/extensions/compute.py:ComputeExtension`, `./missions/eval-factory/jobs_ext.py:JobsExtension`, or your own `./my_ext.py:MyExtension`.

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

# Add built-in peer review
[[extension]]
use = "review"
require_review = true

# Add a custom single-file Extension
[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

Key `swarmory.toml` rules:

- **Top-level keys.** `kit` (a name, a list of presets, or a table with `use` and options), `tick` (`driver = "timer"`, `interval_seconds`), `team`, `agent`, `budget`, `extension`, `limits`, `sandbox`, `prices`, `no_web`, `midturn_inbox`, `record_deliveries`, and `rng_seed`. Unknown keys fail fast at load time.
- **Git settings.** The `git` extension supports `default_branch`, `verify_cmd`, `verify_timeout`, `max_push_bytes`, `max_uncompressed_bytes`, `max_pushes_per_minute`, `max_tree_files`, `max_tree_bytes`, `http_concurrency`, `seed_path`, and `seed_bundle_path`. Per-agent `git_access = "read" | "write"` (default `"write"`) controls write access.
- **Agent names.** Omitting `name` in `[[agent]]` picks distinct random names from Swarmory's 96-name pool (`ada`, `bram`, `kaia`, `wren`).
- **Action allowlists.** Setting `actions = ["message-board.send", "task-board.open"]` inside an `[[agent]]` block restricts that agent to those actions. `actions = ["!git.merge"]` allows all but that one.
- **Agent CLI flags and setup.** Pass flags to Claude Code, Codex, or Agy via `[agent.args] cli_args = ["--max-turns", "25"]`. Merge extra CLI settings (`settings.json` or `config.toml`) via `[agent.setup]`, set `resume = false` to start fresh every turn, or set `private_prompt = "..."` for agent-specific instructions.
- **Teams and branches.** Multiple `[[team]]` blocks scope chat topics and git branches (using `hideRefs` on the shared `store.git`). An agent can [belong to several](#teams-are-the-structure). For hard isolation between competing setups, run them as separate runs and compare with `swarmory compare`.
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

Both boards remain available. All workers edit the same existing project files, so edits are immediately visible and can overwrite each other. Each agent keeps its own home, session and logs. No volume is provisioned. There is no merge or review step. This setting requires a local directory and is incompatible with the Git extension and isolated container backends.
- A USD limit at run, team or agent scope requires a known price for each affected provider model. Specify finite non-negative `input_cost_per_token` and `output_cost_per_token` in a custom entry. With token-only limits, unknown prices are reported in accounting.
- `max_emits_per_event` limits reactions. A global clock tick has a separate allowance per team. The Task Board batches simultaneous expirations into one notice per affected team.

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

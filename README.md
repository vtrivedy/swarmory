<p align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
</p>
<h1 align="center">swarmory</h1>
<p align="center"><b>An extensible swarm harness to run and research multi-agent teams.</b></p>
<p align="center">Run teams of AI agents locally or in the cloud, and customize any piece with Extensions, which are just Python files.</p>

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="You control one server through the CLI, MCP, or browser viewer. The server runs a small SQLite event log with built-in and custom Python extensions. A separate model proxy holds your keys or subscriptions, tracks LiteLLM costs, and forwards calls to model providers. Agents run in isolated Modal sandboxes or local processes with no API keys."></p>

- You give Swarmory a brief and a team of agents. Swarmory runs them on your laptop or in isolated Modal containers.
- Every message, private DM, issue, git push, score, and model charge goes into one append-only SQLite log. You can replay, fork, or compare runs offline.
- Every coordination feature is an extension. Pick a preset kit, override any option in `design.toml`, or load your own Python extension file.
- A separate model proxy holds your API keys or local subscriptions, calculates cache-aware costs from LiteLLM, and enforces dollar budgets before calls reach providers.

<p align="center"><img src="assets/viewer.png" width="880" alt="The Swarmory viewer showing a 10-agent Modal run: channels, private DMs, and agents on the left; activity heatmap, spend, git lands, and issues in the center; time scrubber at the bottom."></p>
<p align="center"><sub>The viewer on a 10-agent Modal run with 5 Haiku and 5 GPT-6-Luna agents. Left lists channels, private DMs, agents, and extension panels. Center shows activity, communication, issues, commits, and full-text trace search. Bottom scrubs to any point in the run.</sub></p>

## Quickstart

Install dependencies with [uv](https://docs.astral.sh/uv/). Add `--extra modal` if you want remote Modal sandboxes.

```sh
uv sync
```

Run the offline smoke suite with no API keys. It tests chat mode, git landing, group embargo, and a custom extension.

```sh
uv run swarmory try
```

Export your provider keys and start a coding team on a repository or folder.

```sh
export ANTHROPIC_API_KEY=...
export OPENAI_API_KEY=...
export GEMINI_API_KEY=...

uv run swarmory run ./my-repo \
  --team claude-code:claude-opus-5-5=2,codex:gpt-6.2-astra=2,agy:gemini-4-neon=2 \
  --kit team \
  --goal "Implement a streaming JSONL parser with unit tests" \
  --budget 5.0 \
  --seconds 300
```

Inspect the run, open the viewer, check the diff, and apply the landed commits to your working tree.

```sh
uv run swarmory status runs/<run-id>
uv run swarmory view runs/<run-id>
uv run swarmory diff runs/<run-id> --stat
uv run swarmory apply runs/<run-id> --to .
```

Add `--sandbox modal` to run each agent in its own Modal container. Add `--subscription` to use your local Claude or Codex subscription instead of API keys for up to 10 agents. Swarmory assigns each agent a random name such as `ada`, `bram`, or `kaia` unless you set names in `design.toml`.

## Kits and extensions

Swarmory has a 599-line event-sourced core in `swarmory/core/`. The core knows nothing about chat, git, issues, or grading. Extensions implement all coordination behavior, and kits in `kits/` group extensions into named TOML presets.

| Kit | Purpose | Included extensions and defaults |
| --- | --- | --- |
| `team` | Coding teams with shared git landing | `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall` |
| `chat` | Discussion or research teams with no git repo | `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` |
| `eval` | Controlled benchmarks with sealed holdout | `git_repo`, `judge` with `holdout_k = 3`, `embargo`, `strict_budget = true` |
| `blind` | Benchmarks with provider-hosted tools stripped | Sets `proxy_policy` to `blind = true`. Combine with `--kit eval,blind` or `kits = ["eval", "blind"]` |

To customize a kit, write a `design.toml` file. Override any built-in extension by matching its `use` name, or turn it off with `enabled = false`.

```toml
kits = ["team"]
embargo = true

[budget]
usd = 2.5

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

[[extension]]
use = "review"
require_review = true

[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

## Write an extension

Put a Python file next to `design.toml` and load it with `use = "./decisions_ext.py:DecisionsExtension"`. Swarmory validates each action schema, adds the actions to every agent's guide, and renders a panel for it in `swarmory view`. On Modal, Swarmory uploads the file automatically and hashes its AST into the run config ID.

```python
from swarmory.core import BaseExtension, EmittedEvent


class DecisionsExtension(BaseExtension):
    name = "decisions"
    group_scoped = True
    verbs = {
        "decisions.log": {
            "topic": ("str", 120),
            "decision": ("str", 1000),
        }
    }

    def __init__(self) -> None:
        self.items: list[dict] = []

    def on_event(self, ev) -> None:
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def emit(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [
                EmittedEvent(
                    kind="decisions.recorded",
                    group=ev.group,
                    body={"by": ev.by, **ev.body},
                )
            ]
        return []

    def snapshot(self, query, view) -> dict:
        return {"count": len(self.items), "items": list(self.items)}
```

## Agents, proxy, and Modal

- Swarmory runs four agent CLIs behind one interface in `swarmory/harnesses/`: `claude-code` (`claude`), `codex` (`codex`), `agy` (`agy`), and a deterministic `mock` runner for tests. Skills in `skills/*/SKILL.md` or `.agents/skills/*/SKILL.md` link into each agent's isolated home directory at startup.
- The async proxy in `swarmory/proxy/` forwards native Anthropic, OpenAI, and Gemini requests without changing payloads by default. It fetches LiteLLM pricing with a 24-hour local cache and marks unknown models as unpriced instead of guessing. The proxy also supports `--subscription` OAuth for up to 10 agents, OpenAI-compatible servers through `--upstream-proxy`, and raw wire logs through `--record-llm`.
- With `--sandbox modal`, Swarmory deploys one Modal App with two separate functions. The `proxy` function holds LLM keys and mounts no Volume. The single-container `server` function runs `events.sqlite`, `traces.sqlite`, and bare `store.git` on local NVMe. It backs them up to a temporary Modal Volume every 45 seconds and on shutdown. Agent sandboxes hold no API keys or Modal secrets, and their outbound network allowlist only permits `proxy` and `server`.

## Commands

Run `uv run swarmory <command> --help` for full flags on any command.

- Run and control: `run`, `status`, `view`, `mcp`, `steer`, `budget`, `seat`, `stop`, `diff`, `apply`.
- Inspect and compare: `try`, `why`, `fork`, `compare`, `export`.
- Inside agent sandboxes: `act`, `read`, `inbox`, `git-credential`.

Read the [design specification](docs/DESIGN.md) or open the [interactive architecture diagram](docs/ARCHITECTURE.html) for full internal contracts.

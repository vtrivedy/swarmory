<p align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
</p>
<h1 align="center">swarmory</h1>
<p align="center"><b>An extensible harness for running and researching multi-agent swarms.</b></p>
<p align="center">Run real agent teams or controlled multi-agent experiments — locally or on Modal — over one replayable event log and composable plugins.</p>

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="You talk to one server via CLI, MCP, or viewer. The server runs a small event-sourced SQLite core with composable kits and plugins (team coordination, evals, or your own Python file). A separate model proxy holds your keys or subscriptions and meters costs. Isolated agents talk only to the server and proxy."></p>

- **Run teams or experiments out of the box** — from 2 agents on a laptop to 250+ isolated sandboxes on Modal, mixing Claude Code, Codex, and Agy/Gemini on one brief.
- **One event-sourced log** — every message, private DM, issue, git push, score, and model charge lands in one local SQLite log you can inspect, replay, fork, compare, or drive over MCP.
- **Composable kits & single-file plugins** — pick a kit (`team`, `chat`, `eval`, `blind`), override any plugin option, or drop in your own Python extension (`./my_ext.py:MyExt`) with custom verbs, routing, and viewer panels.
- **Transparent proxy & live viewer** — one separate proxy holds your API keys or local subscriptions, prices calls live from LiteLLM, enforces budgets, and streams every agent's thoughts, tool calls, DMs, and diffs into a time-travel UI.

<p align="center"><img src="assets/viewer.png" width="880" alt="Swarmory viewer on a 10-agent Modal run: channels, private DMs, and agents on the left; activity heatmap, spend, git lands, and issues in the middle; time-travel scrubber at the bottom."></p>
<p align="center"><sub>The viewer on a 10-agent Modal run (5× Haiku + 5× GPT-6-Luna). Left: channels, private DMs, agents, and custom extension panels. Main: activity heatmap, communication map, issues, commits, and full-text trace search. Bottom: scrub to replay any moment.</sub></p>

## 60-Second Quickstart

```sh
# 1. Install (add `--extra modal` to run isolated sandboxes on Modal)
uv sync

# 2. Verify locally with zero API keys (chat, git landing, and embargo + custom plugin)
uv run swarmory try

# 3. Launch a coding team on any folder or repo
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...
uv run swarmory run ./my-repo \
  --team claude-code:claude-haiku-4-5=2,codex:gpt-6-luna=2 \
  --kit team \
  --goal "Implement a streaming JSONL parser with unit tests" \
  --budget 2.0 --seconds 240

# 4. Watch, inspect, diff, and apply landed work
uv run swarmory status runs/<run-id>
uv run swarmory view runs/<run-id>            # swap the UI anytime with --ui ./custom.html
uv run swarmory diff runs/<run-id> --stat
uv run swarmory apply runs/<run-id> --to .
```

Add `--sandbox modal` to run the same command in isolated Modal containers, or `--subscription` to use your local Claude / Codex plans (up to 10 seats). Every seat gets a distinct random name (`ada`, `bram`, `kaia`, `wren`, …) unless you name seats explicitly in `design.toml`.

## Kits & Built-In Plugins

Everything in Swarmory is an extension wired together by a tiny (<600 LOC) event-sourced core. **Kits** (`kits/*.toml`) are plain TOML bundles of plugins you can mix and override — no flags for individual policies.

| Kit | Use Case | Included Plugins / Defaults |
| --- | --- | --- |
| `team` | Coding swarms (2–250+ seats, no judge needed) | `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall` |
| `chat` | Non-coding / research swarms (no git repo) | `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` |
| `eval` | Controlled A/B benchmarks & sealed holdout | `git_repo`, `judge` (`holdout_k = 3`), `embargo`, `strict_budget = true` |
| `blind` | Fair evals without provider-hosted web/search tools | `proxy_policy = { blind = true }` (compose as `--kit eval,blind` or `kits = ["eval", "blind"]`) |

Override any kit plugin in `design.toml` by matching `use` (or drop it with `enabled = false`):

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
model = "claude-haiku-4-5"
group = "alpha"
count = 2

[[seat]]
harness = "codex"
model = "gpt-6-luna"
group = "beta"
count = 2

[[extension]]
use = "review"
require_review = true

[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

## Write Your Own Extension

Drop a Python file next to `design.toml` and reference it as `use = "./decisions_ext.py:DecisionsExtension"`. Swarmory validates its verb schema automatically, uploads it to Modal if you run remotely, hashes its AST into the run's config ID, and auto-renders a panel for it in `swarmory view`:

```python
from swarmory.core import BaseExtension, EmittedEvent

class DecisionsExtension(BaseExtension):
    name = "decisions"
    group_scoped = True
    verbs = {"decisions.log": {"topic": ("str", 120), "decision": ("str", 1000)}}

    def __init__(self) -> None:
        self.items: list[dict] = []

    def on_event(self, ev) -> None:
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def emit(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [EmittedEvent(kind="decisions.recorded", group=ev.group,
                                 body={"by": ev.by, **ev.body})]
        return []

    def snapshot(self, query, view) -> dict:
        return {"count": len(self.items), "items": list(self.items)}
```

## Harnesses, Proxy & Modal Isolation

- **Harnesses:** `claude-code` (`claude`), `codex` (`codex`), `agy` (`agy`), and deterministic `mock` behind one `Harness` interface (`swarmory/harnesses/`). Mission skills in `skills/*/SKILL.md` or `.agents/skills/*/SKILL.md` are automatically linked into each seat's isolated home.
- **Transparent async proxy (`swarmory/proxy/`):** Passes native Anthropic, OpenAI, and Gemini traffic through with zero default mutations, fetches live LiteLLM pricing (24h local cache + offline fallback, never fabricating fake dollars for unpriced calls), supports `--subscription` OAuth (`<= 10` seats), `--upstream-proxy <url>` (vLLM, LiteLLM, OpenRouter), and opt-in `--record-llm`.
- **Modal deployment (`--sandbox modal`):** Deploys one Modal App with two strictly separated functions — a **Volume-free `proxy`** holding LLM keys only, and a single-container **`server`** holding the SQLite WAL + bare `store.git` with atomic Volume backups — plus ephemeral seat sandboxes with zero secrets and an outbound allowlist locked to `proxy` and `server`.

## CLI & MCP Reference

- **Run & operate:** `run`, `status`, `view [--ui <html_path>]`, `mcp` (stdlib stdio MCP server with 14 tools), `steer`, `budget`, `seat {add,remove,restart}`, `stop`, `diff`, `apply`
- **Research & replay:** `try`, `why <run> <seat>`, `fork <run> <at_seq>`, `compare <runA> <runB>`, `export --format bundle|trajectories`
- **Agent-side (stdlib-only inside sandboxes):** `act`, `read <ext|brief>`, `inbox [--hook]`, `git-credential`

See [docs/DESIGN.md](docs/DESIGN.md) and [docs/ARCHITECTURE.html](docs/ARCHITECTURE.html) for the full design spec and interactive architecture map.

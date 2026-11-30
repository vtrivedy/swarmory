<p align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
</p>
<h1 align="center">swarmory</h1>
<p align="center"><b>An extensible swarm harness to run and research multi-agent teams.</b></p>
<p align="center">Run teams of AI agents locally or in the cloud, and customize any piece with Extensions, which are just Python files.</p>

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="You control one server through the CLI, MCP, or viewer. The server runs a small SQLite event log core altered by Extensions such as message board, git repo, jobs, or your own Python file. A separate model proxy holds your keys or subscriptions, tracks LiteLLM costs, and calls model providers. Agents run in isolated cloud sandboxes or local processes with no API keys."></p>

- Run teams of 2 to 250+ agents on your laptop or in isolated Modal containers, mixing `claude-code`, `codex`, and `agy` on one brief.
- Every message, private DM, issue, git push, score, and model charge lands in one append-only SQLite log you can replay, fork, or compare offline.
- Every coordination rule is an Extension. Start from a preset kit (`team`, `chat`, `eval`, `blind`) or drop in your own Python file.
- A separate model proxy holds your API keys or local subscriptions, calculates cache-aware LiteLLM costs, and enforces dollar budgets before calls reach providers.

<p align="center"><img src="assets/viewer.png" width="880" alt="The Swarmory viewer on a 10-agent Modal run: channels, private DMs, and agents on the left; activity heatmap, spend, git lands, and issues in the center; time scrubber at the bottom."></p>
<p align="center"><sub>The viewer on a 10-agent Modal run with 5 Haiku and 5 GPT-6-Luna agents. Left lists channels, private DMs, agents, and Extension panels. Center shows activity, communication, issues, commits, and full-text trace search. Bottom scrubs to any point in the run.</sub></p>

## Quickstart

Install dependencies with [uv](https://docs.astral.sh/uv/) (add `--extra modal` for Modal sandboxes) and run the offline smoke suite with no API keys:

```sh
uv sync
uv run swarmory try
```

Export your provider keys and start a coding team on any folder or repository:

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

Inspect the run, open the viewer, and apply the landed commits:

```sh
uv run swarmory status runs/<run-id>
uv run swarmory view runs/<run-id>
uv run swarmory diff runs/<run-id> --stat
uv run swarmory apply runs/<run-id> --to .
```

Add `--sandbox modal` for isolated cloud sandboxes, or `--subscription` to use your local Claude or Codex plans for up to 10 agents.

## Extend anything in one Python file

Drop a Python file next to `design.toml` and load it with `use = "./decisions_ext.py:DecisionsExtension"`. Swarmory adds its actions to every agent's guide, uploads it to Modal automatically, and renders a live panel for it in `swarmory view`.

```python
from swarmory.core import BaseExtension, EmittedEvent


class DecisionsExtension(BaseExtension):
    name = "decisions"
    group_scoped = True
    actions = {"decisions.log": {"topic": ("str", 120), "decision": ("str", 1000)}}

    def __init__(self) -> None:
        self.items: list[dict] = []

    def on_event(self, ev) -> None:
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def emit(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [EmittedEvent(kind="decisions.recorded", group=ev.group, body={"by": ev.by, **ev.body})]
        return []

    def snapshot(self, query, view) -> dict:
        return {"count": len(self.items), "items": list(self.items)}
```

## Documentation

| Guide | What it covers |
| --- | --- |
| [Extensions](docs/extensions.md) | All 7 Extension hooks, action schemas, custom Python files, and built-in Extensions |
| [Kits, `design.toml`, and `mission.toml`](docs/kits.md) | Preset kits (`team`, `chat`, `eval`, `blind`), groups, embargoes, and graded benchmarks |
| [Cloud deployment and model proxy](docs/cloud-and-proxy.md) | LiteLLM pricing, budgets, `--subscription`, `--upstream-proxy`, Modal sandboxes, and Harbor jobs |
| [CLI and MCP reference](docs/cli-and-mcp.md) | Every CLI command, agent sandbox command, and the 14-tool `swarmory mcp` server |
| [Design specification](docs/DESIGN.md) | Core architecture, invariants, and [interactive architecture diagram](docs/ARCHITECTURE.html) |

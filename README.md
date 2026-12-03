<div align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
  <h1>swarmory</h1>
  <p><b>An extensible swarm harness to run and research multi-agent systems</b></p>
  <p>Run teams of AI agents locally or in the cloud, and customize any piece with Extensions, which are just Python files.</p>
  <p>
    <a href="https://swarmory.dev"><img src="https://img.shields.io/badge/Website-swarmory.dev-0033CC?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Website"></a>
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12+">
    <a href="skills/swarmory/SKILL.md"><img src="https://img.shields.io/badge/Agent_Skill-SKILL.md-FF7900?style=for-the-badge" alt="Agent Skill"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0F766E?style=for-the-badge" alt="MIT License"></a>
  </p>
</div>

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="You control one server through the CLI, MCP, or viewer. The server runs a small SQLite event log core altered by Extensions such as message board, git repo, jobs, or your own Python file. A separate model proxy holds your keys or subscriptions, tracks LiteLLM costs, and calls model providers. Agents run in isolated cloud sandboxes or local processes with no API keys."></p>

> [!NOTE]
> Swarmory is a research project in active development and is changing fast. APIs, config formats, and features may evolve rapidly.

- **Mission-driven runs:** Put `BRIEF.md` and starting files in one folder, or add `mission.toml` for graded benchmarks with hidden holdouts.
- **Any mix of agents:** Run 2 to 250+ `claude-code`, `codex`, and `agy` agents locally or on Modal.
- **One replayable log:** Every message, git push, score, and charge lands in SQLite to replay, fork, or compare.
- **Extensible by default:** Start from 3 clean kits (`default`, `eval`, or `fork-and-flush`), add built-ins (`review`, `jobs`, `compute`), or drop in your own Python Extension.
- **Review Interfaces:** Swarms capture grounded facts (`ui.fact`) and publish versioned, task-tailored HTML/Markdown Review Interfaces (`ui.publish`) with a safe `window.swarmory` bridge for live state, evolution history, and human-confirmed actions.
- **Zero keys in agents:** A separate model proxy holds API keys or OAuth plans and enforces dollar budgets.

<p align="center"><img src="assets/viewer.png" width="880" alt="Swarmory viewer showing channels, private DMs, Extension events, issues board, custom decisions Extension panel, git diff, spend, and replay scrubber."></p>
<p align="center"><sub>Everything lands in one replayable viewer: channels, private DMs, issues, git diffs, custom Python Extension panels, spend, and full-text trace search.</sub></p>

## Install

Install the CLI globally with [uv](https://docs.astral.sh/uv/) (add `[modal]` for Modal cloud sandboxes):

```sh
uv tool install git+https://github.com/vtrivedy/swarmory
# With Modal cloud support:
uv tool install "git+https://github.com/vtrivedy/swarmory[modal]"
```

Or run directly from a clone:

```sh
git clone https://github.com/vtrivedy/swarmory && cd swarmory
uv sync                  # add --extra modal for Modal sandboxes
```

Give your coding agent the Swarmory skill so it knows how to configure missions, write Extensions, launch runs, and steer teams:

```sh
npx skills add vtrivedy/swarmory --skill swarmory -g -y
```

Or point any agent directly at [`skills/swarmory/SKILL.md`](skills/swarmory/SKILL.md).

## Quickstart

Verify the install offline with zero API keys:

```sh
swarmory check
```

Export your provider keys and launch a team on any mission folder (or try a built-in graded mission like `./missions/golf --kit eval`):

```sh
export ANTHROPIC_API_KEY=...
export OPENAI_API_KEY=...
export GEMINI_API_KEY=...

swarmory run ./my-mission \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2,agy:gemini-4-neon=2 \
  --budget 5.0 \
  --seconds 300
```

Inspect the run, open the viewer, and apply the landed commits:

```sh
swarmory status runs/<run-id>
swarmory view runs/<run-id>
swarmory diff runs/<run-id> --stat
swarmory apply runs/<run-id> --to .
```

Add `--sandbox modal` for isolated cloud sandboxes (customize packages with `[sandbox]` in `design.toml`), `--subscription` to use your local Claude or Codex plans for up to 10 agents (`--budget` still counts list-price dollars; pass `--budget none` to uncap), or connect your agent through MCP with `swarmory mcp`.

## Extend anything in one Python file

Drop a Python file next to `design.toml` and load it with `use = "./decisions_ext.py:DecisionsExtension"`. Swarmory adds its actions to every agent's guide, uploads it to Modal automatically, and renders a live panel for it in `swarmory view`.

```python
from swarmory.core import BaseExtension, EmittedEvent


class DecisionsExtension(BaseExtension):
    name = "decisions"
    team_scoped = True
    actions = {"decisions.log": {"topic": ("str", 120), "decision": ("str", 1000)}}

    def __init__(self) -> None:
        self.items: list[dict] = []

    def on_event(self, ev) -> None:
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def emit(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [EmittedEvent(kind="decisions.recorded", team=ev.team, body={"by": ev.by, **ev.body})]
        return []

    def snapshot(self, query, view) -> dict:
        return {"count": len(self.items), "items": list(self.items)}
```

## Documentation

| Guide | What it covers |
| --- | --- |
| [Missions](docs/missions.md) | Open-ended `BRIEF.md` missions, graded `mission.toml` benchmarks, hidden holdouts, and included examples |
| [Extensions](docs/extensions.md) | All 7 Extension hooks, action schemas, custom Python files, and built-in Extensions |
| [Kits and `design.toml`](docs/kits.md) | The 3 kits (`default`, `eval`, `fork-and-flush`), `no_web`, `[pacing]`, teams, isolation, and Extension overrides |
| [Recipes: other swarm setups](docs/recipes.md) | Formal verification + conferences, scaling swarms & matched-budget benchmarks, and lightweight chat/voting |
| [Cloud deployment and model proxy](docs/cloud-and-proxy.md) | LiteLLM pricing, budgets, `--subscription`, `--upstream-proxy`, Modal sandboxes, and Harbor jobs |
| [CLI and MCP reference](docs/cli-and-mcp.md) | Every CLI command, agent sandbox command, and the 14-tool `swarmory mcp` server |
| [Design specification](docs/DESIGN.md) | Core architecture, invariants, and [interactive architecture diagram](docs/ARCHITECTURE.html) |

## Citation

```bibtex
@misc{swarmory2026,
  author = {Trivedy, Vivek},
  title  = {Swarmory: An Extensible Swarm Harness for Multi-Agent Systems},
  year   = {2026},
  url    = {https://github.com/vtrivedy/swarmory},
}
```

## License

MIT. See [LICENSE](LICENSE).

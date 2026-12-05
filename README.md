<div align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
  <h1>swarmory</h1>
  <p><b>An extensible multi-agent platform built on Harbor</b></p>
  <p>Run teams of AI agents locally or across 38 Harbor sandbox backends, and customize coordination with Python Extensions.</p>
  <p>
    <a href="https://swarmory.dev"><img src="https://img.shields.io/badge/Website-swarmory.dev-0033CC?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Website"></a>
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12+">
    <a href="skills/swarmory/SKILL.md"><img src="https://img.shields.io/badge/Agent_Skill-SKILL.md-FF7900?style=for-the-badge" alt="Agent Skill"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0F766E?style=for-the-badge" alt="MIT License"></a>
  </p>
</div>

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="You control one server through the CLI, MCP, or viewer. The server runs a SQLite event log core extended by Python Extensions such as channels, git, verify, jobs, or your own file. A separate model gateway holds API keys or OAuth plans, enforces budgets, meters usage, and calls model providers. Agents run in local processes or Harbor sandboxes with zero API keys."></p>

> [!NOTE]
> Swarmory is in active development. APIs, config formats, and features may change quickly.

- **Mission-driven runs.** Open-ended missions (`instruction.md`, a repository, or an inline `--goal`) and verified missions (standard Harbor task files: `task.toml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh`) both run on any Harbor sandbox backend (`docker`, `modal`, `daytona`, `e2b`, and others) or zero-Docker `local`.
- **Local processes or 38 Harbor sandboxes.** Run 2 to 250+ `claude-code`, `codex`, and `agy` agents with `--sandbox local` (zero Docker) or any Harbor backend (`docker`, `modal`, `daytona`, `e2b`, `podman`, `gke`, `ec2`, and others).
- **One replayable log.** Every message, git push, `verify.score`, and dollar charge lands in SQLite so you can replay, fork, or compare runs at equal spend.
- **Extensible by default.** Start from 2 topology kits (`message-board` (default) or `fork-and-flush`), add built-in Extensions (`isolate`, `verify`, `review`, `jobs`, `compute`) or `--no-web`, or load a custom Python Extension file.
- **Review Interfaces.** Agents record grounded facts (`ui.fact`) and publish versioned HTML or Markdown interfaces (`ui.publish`) with a read-only `window.swarmory` bridge and human-confirmed actions.
- **Zero keys in agents.** A separate model gateway holds API keys or OAuth tokens and enforces dollar budgets before forwarding calls upstream.

<p align="center"><img src="assets/viewer.png" width="880" alt="Swarmory viewer showing channels, private DMs, Extension events, issues board, custom decisions Extension panel, git diff, spend, and replay scrubber."></p>
<p align="center"><sub>Everything lands in one replayable viewer: channels, private DMs, issues, git diffs, custom Python Extension panels, spend, and full-text trace search.</sub></p>

## Install

Install the CLI globally with [uv](https://docs.astral.sh/uv/). Core dependencies include `harbor>=0.27.0`; add `[modal]` or `[cloud]` for cloud backends:

```sh
uv tool install git+https://github.com/vtrivedy/swarmory
# With Modal support:
uv tool install "git+https://github.com/vtrivedy/swarmory[modal]"
# With all Harbor cloud extras:
uv tool install "git+https://github.com/vtrivedy/swarmory[cloud]"
```

Or run directly from a clone:

```sh
git clone https://github.com/vtrivedy/swarmory && cd swarmory
uv sync                  # add --extra modal or --extra cloud for cloud sandboxes
```

Give your coding agent the Swarmory skill so it can configure missions, write Extensions, launch runs, and steer teams:

```sh
npx skills add vtrivedy/swarmory --skill swarmory -g -y
```

Or point any agent directly at [`skills/swarmory/SKILL.md`](skills/swarmory/SKILL.md).

## Quickstart

Verify the install offline with zero API keys and zero Docker calls:

```sh
swarmory check
```

Export your provider keys and launch a team on any mission folder, inline `--goal`, or built-in verified mission such as `./missions/build` or `./missions/golf`:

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

Add `--sandbox docker` or `--sandbox modal` for isolated container sandboxes. Customize packages with `[sandbox]` in `swarmory.toml`, pass `--subscription` to reuse local Claude or Codex plans for up to 10 agents (`--budget` still counts list-price dollars; pass `--budget none` to uncap), or connect your coding agent through MCP with `swarmory mcp`.

## Extend anything in one Python file

Drop a Python file next to `swarmory.toml` and load it with `use = "./decisions_ext.py:DecisionsExtension"`. Swarmory adds its actions to every agent's guide, uploads it into remote servers automatically, and renders a live panel for it in `swarmory view`.

```python
from swarmory.core import BaseExtension, EmittedEvent


class DecisionsExtension(BaseExtension):
    name = "decisions"
    team_scoped = True
    actions = {"decisions.log": {"topic": ("str", 120), "decision": ("str", 1000)}}

    def __init__(self) -> None:
        self.items: list[dict] = []

    def apply_event(self, ev) -> None:
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def react(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [EmittedEvent(kind="decisions.recorded", team=ev.team, body={"by": ev.by, "team": ev.team, **ev.body})]
        return []

    def read_state(self, query, view) -> dict:
        team = view.viewer_team
        items = [x for x in self.items if team is None or x.get("team") == team]
        return {"count": len(items), "items": items}
```

## Documentation

| Guide | What it covers |
| --- | --- |
| [Missions](docs/missions.md) | Open-ended missions (`instruction.md`, repos, `--goal`), verified missions (Harbor task format with `verify`), and included examples |
| [Extensions](docs/extensions.md) | Extension hooks (6 pure + 4 async), action schemas, custom Python files, and all 14 built-in Extensions |
| [Kits and `swarmory.toml`](docs/kits.md) | The 2 topology kits (`message-board`, `fork-and-flush`), `isolate`, `no_web`, `[pacing]`, `[sandbox]`, teams, and Extension overrides |
| [Recipes for other swarm setups](docs/recipes.md) | Proof gates with periodic sharing, equal-budget scaling comparisons, and chat-only voting swarms |
| [Sandboxes and model proxy](docs/cloud-and-proxy.md) | All 38 Harbor sandboxes, Docker and Modal networking, LiteLLM pricing, budgets, `--subscription`, and `jobs` |
| [CLI and MCP reference](docs/cli-and-mcp.md) | Every CLI command, agent sandbox command, and the 14-tool `swarmory mcp` server |
| [Design specification](docs/DESIGN.md) | Core architecture, module contracts, and [interactive architecture diagram](docs/ARCHITECTURE.html) |

## Citation

```bibtex
@misc{swarmory2026,
  author = {Trivedy, Vivek},
  title  = {Swarmory: An Extensible Multi-Agent Platform Built on Harbor},
  year   = {2026},
  url    = {https://github.com/vtrivedy/swarmory},
}
```

## License

MIT. See [LICENSE](LICENSE).

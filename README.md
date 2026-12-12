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

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="You control one server through the CLI, MCP, or viewer. The server runs a SQLite event log core with a Workspace service (git, shared, or none) extended by Python Extensions such as channels, issues, verify, review, sync_workdir, or your own file. The model proxy holds API keys or OAuth plans, enforces budgets, meters usage, and calls model providers. Agents run in local processes or Harbor sandboxes with zero API keys."></p>

> [!NOTE]
> Swarmory is in active development. APIs, config formats, and features may change quickly.

- **Mission-driven runs.** Run open-ended missions (`instruction.md`, a repository, or an inline `--goal`) or verified Harbor tasks (`task.toml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh`) on local processes or any Harbor sandbox backend.
- **Local processes or 38 Harbor sandboxes.** Run 2 to 250+ `claude-code`, `codex`, and `agy` agents with `--sandbox local` (zero Docker) or any Harbor backend (`docker`, `modal`, `daytona`, `e2b`, `podman`, `gke`, `ec2`, and others).
- **One replayable log.** Every message, git push, `verify.score`, and dollar charge lands in SQLite. You can replay, fork, or compare runs at equal spend.
- **Lean, extensible core.** Start from the `message-board` kit (`[workspace]` git mode plus `channels` and `issues`), add built-in `verify`, `review`, or `sync_workdir`, or drop in your own Python Extension file.
- **Zero keys in agents.** Locally, one co-located server and model proxy holds API keys or `--subscription` OAuth plans and enforces budgets before forwarding model calls. On `--sandbox modal`, the coordinator and proxy run in separate ephemeral sandboxes with disjoint secrets.

<p align="center"><img src="assets/viewer.png" width="880" alt="Swarmory viewer showing channels, private DMs, Extension events, issues board, custom decisions Extension panel, git diff, spend, and replay scrubber."></p>
<p align="center"><sub>Everything lands in one replayable viewer: channels, private DMs, issues, git diffs, custom Python Extension panels, spend, and full-text trace search.</sub></p>

## Install

Install the CLI globally with [uv](https://docs.astral.sh/uv/). Core dependencies include `harbor>=0.27.0`. Add `[modal]` or `[cloud]` for cloud backends:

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

Start with an offline check, then exercise the coordinator with two mock workers. Both commands work without credentials or containers.

```sh
swarmory check
swarmory run --agents mock:mock=2 --goal "Try the message board" --seconds 5
```

### Drive a swarm from an agent

Register `{"command":"swarmory","args":["mcp"]}` in the supervising client's MCP settings. Give `swarmory_run` a goal, a roster and limits. The response identifies that exact child. Save its `run_dir` and pass it as `run` to later calls.

1. Follow `swarmory.run` with [MCP Events](docs/cli-and-mcp.md#following-a-run). A client with tool support alone can call `swarmory_inspect` with `what="events"` and a cursor.
2. Let the workers decide how to coordinate. Each has `swarmory_read`, `swarmory_act` and `swarmory_inbox`. A writer can claim a ready issue and get the ID and lease immediately. A reviewer can inspect a specific push and approve that SHA. No planning step is required.
3. Match the land request to `git.landed` or `git.conflict`. Check the actual tip and the goal. Steer a follow-up or call `swarmory_stop`. Confirm the final status and review the diff.

### Use a subscription locally

This example uses a signed-in Codex account for both workers. It consumes subscription quota. Use a repository you trust with local processes.

```sh
swarmory run ./my-mission --agents codex:gpt-6.3-astra=2 \
  --subscription --no-web --budget 5 --seconds 300 \
  --goal "Fix the parser bug and have a peer check the regression test."
```

For a mixed roster, `--agents codex:gpt-6.3-astra,agy:gemini-4-neon` runs one of each. **AGY uses a Google API key even with `--subscription`.** Use only Codex and supported Claude Code logins for subscription-only work. The USD limit meters estimated list-price usage. See [billing and sandboxes](docs/cloud-and-proxy.md) for credentials, caps and isolation.

Inspect a run in another terminal. Substitute the directory returned at launch.

```sh
run="runs/<run-id>"
swarmory status "$run"
swarmory diff "$run" --stat
swarmory apply "$run" --to . --check
swarmory view "$run"
```

## Extend anything in one Python file

Drop a Python file next to `swarmory.toml` and load it with `use = "./decisions_ext.py:DecisionsExtension"`. Swarmory adds its actions to each eligible agent's guide, coerces custom CLI flags automatically, bundles it into the run folder, and renders a panel for it in `swarmory view`.

```python
from swarmory.core import BaseExtension


class DecisionsExtension(BaseExtension):
    name = "decisions"
    team_scoped = True
    actions = {"decisions.log": {"topic": ("str", 120), "decision": ("str", 1000)}}

    def __init__(self) -> None:
        self.items: list[dict] = []

    def apply_event(self, ev) -> None:
        if ev.kind == "a.decisions.log":
            self.items.append({"by": ev.by, "team": ev.team, **ev.body})

    def read_state(self, query, view) -> dict:
        team = view.viewer_team
        items = [x for x in self.items if team is None or x.get("team") == team]
        return {"count": len(items), "items": items}
```

Pass `--trust-extensions` to `swarmory view`, `swarmory status`, or `swarmory compare` when you want offline replay to execute custom `.py` extensions from a saved run folder.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Missions](docs/missions.md) | Open-ended missions (`instruction.md`, repos, `--goal`), verified missions (Harbor task format with `verify`), and included examples |
| [Extensions](docs/extensions.md) | Decision, replay, routing and service hooks, action schemas, built-in Extensions, and out-of-tree Extensions |
| [Kits and `swarmory.toml`](docs/kits.md) | The `message-board` kit, `[workspace]` (`git`, `shared`, `none`), `no_web`, `[sandbox]`, `[prices]`, `[limits]`, teams, and Extension overrides |
| [Recipes for other swarm setups](docs/recipes.md) | Proof gates, equal-budget scaling comparisons, Fork-and-Flush exploration, and chat-only voting swarms |
| [Sandboxes and model proxy](docs/cloud-and-proxy.md) | All 38 Harbor sandboxes, co-located local proxy, ephemeral Modal sandboxes, pricing, budgets, and `--subscription` |
| [CLI and MCP reference](docs/cli-and-mcp.md) | Operator tools, worker tools, MCP Events, cursors and shell commands |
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

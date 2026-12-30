<div align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
  <h1>swarmory</h1>
  <p><b>An extensible multi-agent research harness built on Harbor.</b></p>
  <p>Spawn configurable swarms from the CLI or as a 5-tool MCP server. Mix models and harnesses, customize coordination with Python extensions, and steer live or replay later.</p>
  <p>
    <a href="https://swarmory.dev"><img src="https://img.shields.io/badge/Website-swarmory.dev-0033CC?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Website"></a>
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12+">
    <a href="skills/swarmory/SKILL.md"><img src="https://img.shields.io/badge/Agent_Skill-SKILL.md-FF7900?style=for-the-badge" alt="Agent Skill"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0F766E?style=for-the-badge" alt="MIT License"></a>
  </p>
</div>

<p align="center"><img src="assets/how-it-works.svg" width="880" alt="The control plane records actions in SQLite. Each agent has a private checkout and calls models through the proxy."></p>

Start a run through the CLI or MCP. Swarmory keeps the base harness minimal — agents in their native CLIs (or your own `./my_harness.py:MyHarness`) plus messaging — and composes capabilities with `plugins` (`message-board`, `task-board`, `git`, `verify`, `sync_workdir`, or any custom `.py` file such as `examples/extensions/board.py:BoardExtension` or `review.py:ReviewExtension`). The default [`team` kit](swarmory/kits/team.toml) enables Messaging and a shared Git repository where each agent edits a private checkout, pushes to a personal ref, and merges to the team branch. Use `kit = "chat"` for lightweight runs without Git.

Run agents as local processes or in [Harbor sandboxes](docs/cloud-and-proxy.md) (`separate-container` per agent by default, or `--container-mode shared-container` to run the whole swarm inside a single Docker or Modal container). All LLM calls route through Swarmory's metering proxy, which holds credentials and records raw traces to `llm_calls/` by default (`--no-record-llm` to disable). Add `--stop-when-idle` so runs finish cleanly as soon as every agent parks with no pending wakes.

Add [peer review or verification](docs/extensions.md) to gate merges, vary communication physics (`delivery = "midturn" | "turn_boundary" | "pull"`, `topology = "mesh" | "star" | "none"`), or write a Python extension to define actions, record decisions, or display a panel in the viewer.

> [!IMPORTANT]
> This release changes the configuration and event format. Start a new run with `kit = "team"`. Use the version that created an older run to replay it.

## Install

Use [uv](https://docs.astral.sh/uv/) to install the CLI. Choose one command for your environment.

```sh
uv tool install git+https://github.com/vtrivedy/swarmory
# For Modal
uv tool install "git+https://github.com/vtrivedy/swarmory[modal]"
# For all Harbor cloud extras
uv tool install "git+https://github.com/vtrivedy/swarmory[cloud]"
```

To work on Swarmory itself, clone the repository.

```sh
git clone https://github.com/vtrivedy/swarmory && cd swarmory
uv sync
uv run pytest
```

## Try a local run

Check the installation. Then start two mock agents. Neither command needs credentials or Docker.

```sh
swarmory check
swarmory run --agents mock:mock=2 --goal "Try the message board" --seconds 5
```

The check reports which tests passed. After five seconds, the mock run prints its ID and `reason=timeout`. Swarmory saves the run in `runs/<run-id>`.

### Drive a swarm from an agent

Give your agent the [Swarmory skill](skills/swarmory/SKILL.md) or install it with the following command.

```sh
npx skills add vtrivedy/swarmory --skill swarmory -g -y
```

Register `{"command":"swarmory","args":["mcp"]}` in your MCP client. The operator MCP server exposes 5 tools (`swarmory_run`, `swarmory_inspect`, `swarmory_steer`, `swarmory_agent`, `swarmory_stop`):

1. Call `swarmory_run` with a goal, a roster (plus optional `plugins`, `delivery`, `stop_when_idle`), and limits. Save the returned `run_dir`.
2. Wait for quiescence with `swarmory_inspect(run, wait_idle=true, after_seq=...)`, check summaries/diffs (`what="summary" | "diff" | "events" | "ext"`), or stream `swarmory.run` with [MCP Events](docs/cli-and-mcp.md#following-a-run).
3. Pass the saved directory as `run` to `swarmory_steer`, `swarmory_agent` (`add` / `restart` / `remove`), or `swarmory_stop`.

Workers receive only clean native MCP tools generated from the enabled plugins (`send_message`, `read_messages`, `open_task`, `claim_task`, `release_task`, `close_task`, `list_tasks`, `git_merge`, `git_status`, plus `<ext>_<verb>` and `read_<ext>` for custom plugins). You can also attach any standard external MCP server run-wide or per-agent via `[mcp_servers.<name>]` in `swarmory.toml`. They decide how to divide the work.

### Use a subscription locally

This example uses a signed-in Codex account for both workers. It consumes subscription quota. Use a repository you trust with local processes.

```sh
swarmory run ./my-mission --agents codex:gpt-6.3-astra=2 \
	--subscription --no-web --budget 5 --seconds 300 \
	--goal "Fix the parser bug and have a peer check the regression test."
```

For a mixed roster, `--agents codex:gpt-6.3-astra,agy:gemini-4-neon` runs one of each. **AGY uses a Google API key even with `--subscription`.** Use only Codex and supported Claude Code logins for subscription-only work. The USD limit meters estimated list-price usage. See [billing and sandboxes](docs/cloud-and-proxy.md) for credentials, caps and isolation.

## Inspect the result

Replace `<run-id>` with the ID from the run summary. The `--check` option checks whether the patch applies without changing your files.

```sh
run="runs/<run-id>"
swarmory inspect "$run"            # outcomes, messages, board, git, traces, llm_calls completeness
swarmory status "$run"
swarmory diff "$run" --stat
swarmory apply "$run" --to . --check
swarmory view "$run"
```

<p align="center"><a href="assets/viewer.png"><img src="assets/viewer.png" width="880" alt="The viewer shows one completed ticket, one merge, and a message from the writer."></a></p>

In this run, the writer fixed a parser and the reviewer approved the commit. Open **Code** and select a commit to [inspect the diff](assets/viewer-diff.png). The viewer flags calls with no known price, so the displayed cost can be incomplete.

For custom extensions, read [Write and load a custom extension](docs/extensions.md#write-and-load-a-custom-extension). Use `--trust-extensions` only if you trust the run directory. This option runs the saved Python code during replay.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Missions](docs/missions.md) | Open-ended missions (`instruction.md`, repos, `--goal`), verified missions (Harbor task format with `verify`), and included examples |
| [Extensions](docs/extensions.md) | Decision, replay, routing and service hooks, action schemas, built-in extensions, and custom extensions |
| [Kits and `swarmory.toml`](docs/kits.md) | The `team` kit, Git and shared directories, `no_web`, `[sandbox]`, `[prices]`, `[limits]`, teams, and extension settings |
| [Recipes for other swarm setups](docs/recipes.md) | Proof gates, equal-budget scaling comparisons, Fork-and-Flush exploration, shared-container Harbor/Terminal-Bench runs, and chat-only voting swarms |
| [Sandboxes and model proxy](docs/cloud-and-proxy.md) | Local processes, Harbor sandboxes, model credentials, budgets, and `--subscription` |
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

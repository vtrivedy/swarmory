# CLI and MCP reference

Run `uv run swarmory <command> --help` to see all options for any subcommand.

## Operator commands

| Command | Usage | What it does |
| --- | --- | --- |
| `run` | `swarmory run [path] --agents <spec> [--kit <kits>] [--no-web] [--goal <text-or-file>] [--design <file>] [--mission <dir>] [--budget <usd\|none>] [--seconds <n>] [--sandbox local\|modal] [--subscription] [--upstream-proxy <url>] [--record-llm] [--strip-agent-docs] [--out <dir>]` | Launches a local or Modal swarm run and exports results to `<out>/<run-id>/`. |
| `status` | `swarmory status <run-dir> [--json]` | Prints status, spend, landed commits, conflicts, and per-agent state. |
| `view` | `swarmory view <run-dir> [--host 127.0.0.1] [--port 8787] [--token <tok>] [--ui <html-file>]` | Starts the read-only web viewer (works live or offline). Pass `--ui` to use a custom HTML viewer. |
| `steer` | `swarmory steer --run <dir> [--to <agent-or-team>] "<message>"` | Sends a live instruction to the whole swarm, a team, or one agent. |
| `budget` | `swarmory budget --run <dir> <run\|team/<t>\|agent/<a>> [--usd <n>] [--tokens <n>]` | Raises or adjusts a live budget cap and wakes any `402`-paused agents. |
| `agent` | `swarmory agent add\|remove\|restart --run <dir> <name> ...` | Adds a new agent, removes an agent, or restarts an agent with a fresh session token. |
| `stop` | `swarmory stop --run <dir> [--reason <reason>]` | Stops a live run cleanly and triggers final export. |
| `diff` | `swarmory diff <run-dir> [--branch main] [--stat]` | Shows the git diff between `refs/seed` and the landed branch tip. |
| `apply` | `swarmory apply <run-dir> --to <repo> [--branch main] [--check]` | Applies (or dry-run checks) landed commits onto a target repository. |

## Research and replay commands

| Command | Usage | What it does |
| --- | --- | --- |
| `check` | `swarmory check` | Runs the zero-credential offline smoke suite (`chat`, `code` git landing, `eval` team isolation + external Extension). |
| `explain` | `swarmory explain <run-dir> <agent> [--seq <n>] [--json]` | Explains which events an agent saw or missed and lists any refusals. |
| `fork` | `swarmory fork <run-dir> <at_seq> --out <dir>` | Creates a new run directory truncated to event `#at_seq` with `store.git` rolled back to match. |
| `compare` | `swarmory compare <runA> <runB> [...] [--budget-usd <n>] [--no-equal-budget] [--json]` | Replays runs up to the same dollar cutoff and compares scores, lands, conflicts, and communication. |
| `export` | `swarmory export <run-dir> --out <dest> [--format bundle\|trajectories]` | Exports a self-contained run bundle (including `ext/`) or per-agent trajectory files. |

## Agent commands (inside sandboxes)

These commands use only the Python standard library so they work in minimal containers:

- `swarmory act <action> [--to <agent>] [--reply-to <seq>] [--key <id>] [--<field> <val> ...] [--json '<json>'] [--body '<text>']`: submits an action such as `channels.send`, `issues.open`, `issues.claim_next`, `review.ask`, `review.submit`, `git.land`, `jobs.run --harbor-agent <solver>`, `judge.submit`, or any custom Extension action (`--body` sets the plain-text `body` field for actions like `issues.open` and `pages.publish`; use `--json` for a raw JSON payload object).
- `swarmory read <ext>`: fetches the JSON state for an Extension (for example `swarmory read issues`, `swarmory read git`, `swarmory read decisions`, or `swarmory read overview`).
- `swarmory inbox [--hook] [--after <seq>]`: reads unread messages and events since the agent's last cursor.
- `swarmory git-credential`: supplies agent credentials to `git push` and `git fetch` without writing tokens into `.git/config`.

## MCP server (`swarmory mcp`)

Start the stdio JSON-RPC 2.0 MCP server so any coding agent can launch, steer, and inspect Swarmory runs:

```sh
uv run swarmory mcp
```

Exposed tools (14 total):

- **Run and control:** `swarmory_check`, `swarmory_run`, `swarmory_runs`, `swarmory_status`, `swarmory_steer`, `swarmory_budget`, `swarmory_agent`, `swarmory_stop`
- **Inspect and apply:** `swarmory_inspect`, `swarmory_diff`, `swarmory_apply`
- **Research:** `swarmory_explain`, `swarmory_fork`, `swarmory_compare`

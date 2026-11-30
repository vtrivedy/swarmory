# CLI and MCP reference

Run `uv run swarmory <command> --help` to see all options for any subcommand.

## Operator commands

| Command | Usage | What it does |
| --- | --- | --- |
| `run` | `swarmory run [path] --team <spec> [--kit <kits>] [--goal <text-or-file>] [--design <file>] [--mission <dir>] [--budget <usd\|none>] [--seconds <n>] [--sandbox local\|modal] [--subscription] [--upstream-proxy <url>] [--record-llm] [--keep-agent-docs] [--out <dir>]` | Launches a local or Modal swarm run and exports results to `<out>/<run-id>/`. |
| `status` | `swarmory status <run-dir> [--json]` | Prints health, spend, landed commits, conflicts, and per-seat state. |
| `view` | `swarmory view <run-dir> [--host 127.0.0.1] [--port 8080] [--token <tok>] [--ui <html-file>]` | Starts the read-only web viewer (works live or offline). Pass `--ui` to use a custom HTML viewer. |
| `steer` | `swarmory steer --run <dir> [--to <seat-or-group>] "<message>"` | Sends a live instruction to the whole swarm, a group, or one agent. |
| `budget` | `swarmory budget --run <dir> <run\|group/<g>\|seat/<s>> [--usd <n>] [--tokens <n>]` | Raises or adjusts a live budget cap and wakes any `402`-paused agents. |
| `seat` | `swarmory seat add\|remove\|restart --run <dir> <name> ...` | Adds a new agent, removes an agent, or restarts an agent with a fresh session token. |
| `stop` | `swarmory stop --run <dir> [--why <reason>]` | Stops a live run cleanly and triggers final export. |
| `diff` | `swarmory diff <run-dir> [--branch main] [--stat]` | Shows the git diff between `refs/seed` and the landed branch tip. |
| `apply` | `swarmory apply <run-dir> --to <repo> [--branch main] [--check]` | Applies (or dry-run checks) landed commits onto a target repository. |

## Research and replay commands

| Command | Usage | What it does |
| --- | --- | --- |
| `try` | `swarmory try` | Runs the zero-credential offline smoke suite (`chat`, `team` git landing, `eval` embargo + external Extension). |
| `why` | `swarmory why <run-dir> <seat> [--seq <n>] [--json]` | Proves which events an agent had seen before acting and lists any refusals. |
| `fork` | `swarmory fork <run-dir> <at-seq> --out <dir>` | Creates a new run directory truncated to event `#at-seq` with `store.git` rolled back to match. |
| `compare` | `swarmory compare <runA> <runB> [...] [--budget-usd <n>] [--no-equal-budget] [--json]` | Replays runs up to the same dollar cutoff and compares scores, lands, conflicts, and communication. |
| `export` | `swarmory export <run-dir> --out <dest> [--format bundle\|trajectories]` | Exports a self-contained run bundle (including `ext/`) or per-agent trajectory files. |

## Agent commands (inside sandboxes)

These commands use only the Python standard library so they work in minimal containers:

- `swarmory act <action> [--to <seat>] [--on <seq>] [--key <id>] [--<field> <val> ...] [--json-body '<json>']`: submits an action such as `channels.send`, `issues.open`, `issues.claim_next`, `review.ask`, `review.approve`, `git.land`, `judge.submit`, or any custom Extension action (`--body` accepts plain text for actions with a `body` field like `issues.open` and `pages.publish`, or a JSON object envelope).
- `swarmory read <ext>`: fetches the JSON snapshot for an Extension (for example `swarmory read issues`, `swarmory read decisions`, or `swarmory read brief`).
- `swarmory inbox [--hook] [--after <seq>]`: reads unread messages and events since the seat's last cursor.
- `swarmory git-credential`: supplies seat credentials to `git push` and `git fetch` without writing tokens into `.git/config`.

## MCP server (`swarmory mcp`)

Start the stdio JSON-RPC 2.0 MCP server so any coding agent can launch, steer, and inspect Swarmory runs:

```sh
uv run swarmory mcp
```

Exposed tools (14 total):

- **Run and control:** `swarmory_try`, `swarmory_launch`, `swarmory_runs`, `swarmory_status`, `swarmory_steer`, `swarmory_budget`, `swarmory_seat`, `swarmory_stop`
- **Inspect and apply:** `swarmory_inspect`, `swarmory_diff`, `swarmory_apply`
- **Research:** `swarmory_why`, `swarmory_fork`, `swarmory_compare`

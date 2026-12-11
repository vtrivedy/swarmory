# CLI and MCP reference

Run `uv run swarmory <command> --help` to see all options for any subcommand.

## Operator commands

| Command | Usage | What it does |
| --- | --- | --- |
| `run` | `swarmory run [path] [--agents <spec> \| --config <file>] [--kit <kit>] [--no-web] [--goal <text-or-file>] [--budget <usd\|none>] [--seconds <n>] [--sandbox <backend>] [--server-url <url>] [--proxy-url <url>] [--subscription] [--max-oauth-agents <n\|none>] [--upstream-proxy <url>] [--record-llm] [--strip-agent-docs] [--out <dir>]` | Launches a swarm run on a repository, folder, Harbor task, or inline `--goal` using `local` or any of the 38 Harbor sandbox backends, and writes results to `<out>/<run-id>/`. |
| `status` | `swarmory status <run-dir> [--trust-extensions] [--json]` | Prints run status, spend, `verify.score` results, landed commits, conflicts, and per-agent state. |
| `view` | `swarmory view <run-dir> [--host 127.0.0.1] [--port 8787] [--token <tok>] [--ui <html-file>] [--trust-extensions]` | Starts the read-only web viewer (works live or offline). Pass `--ui` to serve a custom HTML viewer, or `--trust-extensions` to replay custom `.py` Extensions offline. |
| `steer` | `swarmory steer --run <dir> [--to <agent-or-team>] "<message>"` | Sends a live instruction to the whole swarm, a team, or one agent. |
| `budget` | `swarmory budget --run <dir> <run\|team/<t>\|agent/<a>> [--usd <n>] [--tokens <n>]` | Raises or adjusts a live budget cap and wakes any `402`-paused agents. |
| `agent` | `swarmory agent add\|remove\|restart --run <dir> <name> ...` | Adds a new agent, removes an agent, or restarts an agent (with optional `--reset-to <ref>` and `--fresh-session`). |
| `stop` | `swarmory stop --run <dir> [--reason <reason>]` | Stops a live run cleanly, triggers final verification, and saves results. |
| `diff` | `swarmory diff <run-dir> [--branch main] [--stat]` | Shows the git diff between `refs/seed` and the landed branch tip. |
| `apply` | `swarmory apply <run-dir> --to <repo> [--branch main] [--check]` | Applies (or dry-run checks) landed commits onto a target repository. |

## Research and replay commands

| Command | Usage | What it does |
| --- | --- | --- |
| `check` | `swarmory check [--json]` | Runs the zero-credential, zero-Docker offline smoke suite (`builtins_no_git`, `git_review_and_inprocess_proxy`, and `custom_ext_schemas_and_replay`). |
| `explain` | `swarmory explain <run-dir> <agent> [--seq <n>] [--json]` | Explains which events an agent saw or missed and lists any refusals. |
| `fork` | `swarmory fork <run-dir> <at_seq> --out <dir>` | Creates a new run directory truncated to event `#at_seq` with `store.git` rolled back to match. |
| `compare` | `swarmory compare <runA> <runB> [...] [--budget-usd <n>] [--no-equal-budget] [--trust-extensions] [--json]` | Replays runs up to the same dollar cutoff and compares scores, lands, conflicts, and communication. |
| `export` | `swarmory export <run-dir> --out <dest> [--format bundle\|trajectories]` | Exports a self-contained run bundle (including `ext/`) or per-agent trajectory files. |

## Agent commands (inside sandboxes)

These commands import only the Python standard library and `swarmory.client`, so they start in under 50 ms without Harbor installed inside agent containers. Agent tokens are stored in a `0600` file referenced by `SWARMORY_TOKEN_FILE` rather than injected as raw `SWARMORY_TOKEN` environment variables.

- `swarmory act <action> [--to <agent>] [--reply-to <seq>] [--key <id>] [--<field> <val> ...] [--json '<json>'] [--body '<text>'] [--body-file <path>]`: submits an action such as `channels.send`, `issues.open`, `issues.claim_next`, `review.ask`, `review.submit`, `git.land`, `verify.submit` (when `live_feedback = true`), or any custom Extension action. `swarmory act` caches action schemas from `GET /schemas` in `$SWARMORY_DIR/schemas.json` so typed flags (`--int`, `--bool`, `--float`, `--list`) coerce accurately for both built-in and custom `.py` Extensions.
- `swarmory read <ext>`: fetches the JSON state for an Extension (for example `swarmory read issues`, `swarmory read git`, `swarmory read verify`, `swarmory read decisions`, or `swarmory read overview`).
- `swarmory inbox [--hook] [--after <seq>] [--limit 50] [--wait 0] [--json]`: reads unread messages and events since the agent's last cursor.
- `swarmory git-credential`: supplies agent credentials to `git push` and `git fetch` without writing tokens into `.git/config`.

## MCP server (`swarmory mcp`)

Start the stdio JSON-RPC 2.0 MCP server so any coding agent can launch, steer, and inspect Swarmory runs (supports both newline-delimited JSON and `Content-Length` framing):

```sh
uv run swarmory mcp
```

Exposed tools (14 total):

- **Run and control.** `swarmory_check`, `swarmory_run`, `swarmory_runs`, `swarmory_status` (supports `trust_extensions`), `swarmory_steer`, `swarmory_budget`, `swarmory_agent`, `swarmory_stop`
- **Inspect and apply.** `swarmory_inspect` (supports `summary`, `events`, `commits`, `commit`, `traces`, `agent_trace`, `brief`, and live or offline `ext` with `params` and `trust_extensions`), `swarmory_diff`, `swarmory_apply`
- **Research.** `swarmory_explain`, `swarmory_fork`, `swarmory_compare`

# CLI and MCP reference

Run `uv run swarmory <command> --help` to see all options for any subcommand.

## Operator commands

| Command | Usage | What it does |
| --- | --- | --- |
| `run` | `swarmory run [path] [--agents <spec> \| --config <file>] [--kit <kit>] [--plugins <list>] [--delivery <midturn\|turn_boundary\|pull>] [--stop-when-idle] [--no-web] [--goal <text-or-file>] [--budget <usd\|none>] [--seconds <n>] [--sandbox <backend>] [--container-mode <separate-container\|shared-container>] [--server-url <url>] [--proxy-url <url>] [--subscription] [--max-oauth-agents <n\|none>] [--upstream-proxy <url>] [--record-llm \| --no-record-llm] [--strip-agent-docs] [--out <dir>]` | Launches a swarm run on a repository, folder, Harbor task, or inline `--goal` using `local` or a Harbor sandbox backend (`separate-container` by default, or `shared-container` to run inside one container), records raw LLM payloads by default, and writes results to `<out>/<run-id>/`. |
| `inspect` | `swarmory inspect <run-dir> [--trust-extensions] [--json]` | Prints a structured research summary: outcome, `end_reason`, messages, board entries, task counts, git merges, per-agent tool calls, and `llm_calls` completeness (recorded vs charged). |
| `status` | `swarmory status <run-dir> [--trust-extensions] [--json]` | Prints run status, spend, `verify.score` results, successful and failed merges, and per-agent state. |
| `view` | `swarmory view <run-dir> [--host 127.0.0.1] [--port 8787] [--token <tok>] [--ui <html-file>] [--trust-extensions]` | Starts the read-only web viewer (works live or offline). Pass `--ui` to serve a custom HTML viewer, or `--trust-extensions` to replay custom `.py` Extensions offline. |
| `steer` | `swarmory steer --run <dir> [--to <agent-or-team>] "<message>"` | Sends a live instruction to the whole swarm, a team, or one agent. |
| `budget` | `swarmory budget --run <dir> <run\|team/<t>\|agent/<a>> [--usd <n>] [--tokens <n>]` | Changes a live limit. The meter rechecks paused workers and releases those that fit. |
| `agent` | `swarmory agent add\|remove\|restart --run <dir> <name> ...` | Adds a new agent, removes an agent, or restarts an agent (with optional `--reset-to <ref>` and `--fresh-session`). |
| `stop` | `swarmory stop --run <dir> [--reason <reason>]` | Stops a live run cleanly, triggers final verification, and saves results. |
| `diff` | `swarmory diff <run-dir> [--branch main] [--stat]` | Shows the git diff between `refs/seed` and the current team branch. |
| `apply` | `swarmory apply <run-dir> --to <repo> [--branch main] [--check]` | Applies (or dry-run checks) merged commits onto a target repository. |

## Research and replay commands

| Command | Usage | What it does |
| --- | --- | --- |
| `check` | `swarmory check [--json]` | Runs the zero-credential, zero-Docker offline smoke suite (`builtins_no_git`, `git_review_and_inprocess_proxy`, and `custom_ext_schemas_and_replay`). |
| `explain` | `swarmory explain <run-dir> <agent> [--seq <n>] [--json]` | Explains which events an agent saw or missed and lists any refusals. |
| `fork` | `swarmory fork <run-dir> <at_seq> --out <dir>` | Copies history through the atomic batch containing `at_seq`. Restores the child’s private Git refs from that history. |
| `compare` | `swarmory compare <runA> <runB> [...] [--budget-usd <n>] [--no-equal-budget] [--trust-extensions] [--json]` | Replays runs up to the same dollar cutoff and compares scores, successful and failed merges, and communication. |
| `export` | `swarmory export <run-dir> --out <dest> [--format bundle\|trajectories]` | Exports a self-contained run bundle (including `ext/`) or per-agent trajectory files. |

## Inside a worker

Swarmory configures a scoped MCP server for Codex, Claude Code and AGY. In a worker environment `swarmory mcp` automatically selects the same scope as `swarmory mcp --agent`. The server uses the current session's token file. It cannot start runs, steer the team, read operator state, apply patches or change budgets.

| MCP tool | Request | Shell equivalent |
| --- | --- | --- |
| `send_message` / `read_messages` | Native messaging tools (DM via `to`, non-consuming routed `read_messages(after?, limit?, thread_id?)`). | `swarmory act message-board.send ...` |
| `publish_finding` / `read_board` | Native `board` plugin tools (publish structured findings/metrics by `topic`, read board). | `swarmory act board.publish ...` / `swarmory read board` |
| `open_task` / `claim_task` / `release_task` / `close_task` / `list_tasks` | Native `task-board` plugin tools (`claim_task()` claims next ready or specific `id`). | `swarmory act task-board.*` / `swarmory read task-board` |
| `git_merge` / `git_status` | Native `git` plugin tools (plus `<ext>_<verb>` and `read_<ext>` auto-generated for any custom plugin). | `swarmory act git.merge ...` / `swarmory read git` |
| `swarmory_read` | `{"view":"overview"}`, `{"view":"actions"}`, or any extension view with optional `params`. | `swarmory read overview` or `swarmory read <ext>` |
| `swarmory_act` | Generic action dispatch (`key` optional; auto-generated if omitted). | `swarmory act <action> ...` |
| `swarmory_inbox` | `{}` reads and acknowledges pending events. `{"after":12}` replays without advancing the inbox. | `swarmory inbox [--after <seq>] [--limit 50] [--wait 0] [--json]` |

### Attaching external MCP servers (`mcp_servers`)

You can attach any standard stdio or HTTP MCP server alongside Swarmory's built-in worker MCP server across Claude Code, Codex, and AGY using `[mcp_servers.<name>]` in `swarmory.toml` (or per-agent under `[[agent]]`; set `enabled = false` on an agent to opt out of a top-level server):

```toml
[mcp_servers.docs]
command = "npx"
args = ["-y", "docs-mcp"]
env = { DOCS_MODE = "fast" }

[mcp_servers.search]
url = "http://127.0.0.1:8900/mcp"
```

The name `swarmory` is reserved for the built-in worker MCP server.

Use `swarmory_read(view="actions")` to discover verbs and fields permitted for the session. Begin work directly if the brief already assigns it. When workers could duplicate effort, open an issue and have one worker reserve it. For a writer using a review gate, the sequence might be

```json
{"action":"task-board.open","key":"parser","body":{"title":"Handle empty input"}}
{"action":"task-board.claim_next","key":"take-parser","body":{}}
```

Each line above is an argument object for a separate `swarmory_act` call. Read the returned `result.id`, `result.assignee` and `result.lease_until`. The next ready issue can be an older one. Use `task-board.claim` with a known ID for a particular item. If the response is lost, repeat the identical request and key. A new key means a new decision.

Commit and push to `refs/agents/<name>/head` with Git. Use `review.ask` with the full SHA. A peer uses `review.submit` with `commit`, `verdict` and `text`. Then request `git.merge`. It returns a sequence and a pinned `result.commit` and `result.branch`. A later `git.merged` or `git.merge_failed` carries `on` equal to that sequence. On success, `body.tip` identifies the commit now on the team branch. On failure, inspect `body.reason`. A `merge_conflict` lists the affected paths in `body.conflicts`. A `verify_failed` means the configured check failed. Close the issue when the outcome satisfies the goal.

An action can also provide `to` for a recipient or `on` to link a reply. Shell callers can use `--to`, `--reply-to`, `--json`, typed field flags, `--body` and `--body-file`. The shell client caches action schemas in `$SWARMORY_DIR/schemas.json`. `swarmory git-credential` supplies Git authentication without putting a token in `.git/config`.

## Operator MCP server

Register the following server in the supervising client's MCP configuration. Use an absolute executable path if the client starts with a minimal `PATH`.

```json
{"command":"swarmory","args":["mcp"]}
```

The server speaks JSON-RPC over stdio. Both newline-delimited JSON and `Content-Length` framing are accepted. It supports `initialize` for older tool clients and [server discovery](https://modelcontextprotocol.io/specification/2026-07-28/server/discover) for revision `2026-07-28`.

| Purpose | Tools |
| --- | --- |
| Launch and observe | `swarmory_check`, `swarmory_run`, `swarmory_runs`, `swarmory_status`, `swarmory_wait_idle`, `swarmory_inspect` |
| Change a live run | `swarmory_steer`, `swarmory_budget`, `swarmory_agent`, `swarmory_stop` |
| Review the result | `swarmory_diff`, `swarmory_apply`, `swarmory_explain`, `swarmory_fork`, `swarmory_compare` |

### Starting and stopping

Try a local run without a model account. Each JSON line in the examples below is a separate request. The run directory is a placeholder for the absolute `run_dir` from the first result.

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"swarmory_run","arguments":{"goal":"Try coordination","agents":"mock:mock=2","seconds":60}}}
```

- Set `agents` **or** `config`. A `path` with `swarmory.toml` can supply the roster. For local subscription work, use `"agents":"codex:gpt-6.3-astra=2","subscription":true`. AGY still requires a Google API key. A USD limit applies to estimated list-price usage.
- Keep `run_id`, `run_dir` and `log_path`. `running` describes the child process. `ready` means authenticated status confirmed the expected run. When `wait_ready_seconds` expires, check that same run again. Retrying a launch creates another run. An early nonzero exit is a tool error with the log path and return code.
- By default disconnecting stops the server's child runs. Set `detached:true` to reconnect later, with an explicit `seconds` limit. Run files are local to the MCP server. Keep `live.json` private.
- Supply a stable `key` for each operator mutation, or `--key` from the shell. An identical retry returns the original event. Changing the request under a used key conflicts. An explicit `run` takes precedence over ambient credentials.

### Following a run

To try the workflow without model credentials, run `uv run pytest -q tests/test_mcp_events.py -k handoff` from the checkout. It starts a supervisor and two scripted workers. Each worker uses its own MCP server. An observer disconnects after the first issue opens and resumes from that event to verify the claim, close and final shutdown.

Swarmory implements the [MCP Events beta extension](https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx) for **poll and push over stdio**. A host must implement this protocol to receive notifications. Tool-only clients can follow the same history with `swarmory_inspect`. The host decides which changes merit another model turn.

1. Discover `io.modelcontextprotocol/events`. The operator offers `swarmory.run` with a required `run` directory. The worker offers `swarmory.inbox` with no run argument. It only includes events visible to that agent. Both accept exact `kinds` and an optional correlation sequence `on`.
2. Start with `cursor:null` for changes from now on. For complete history, first obtain a checkpoint using `events/poll` or the stream's `active` notification, then fetch earlier events with `swarmory_inspect` from `after:0`. Deduplicate the overlap by run and sequence. Workers can use `swarmory_inbox(after=0)` for their history.
3. Treat the returned cursor as opaque. Save it after processing. Reuse it with the same run, feed and filters. Poll again immediately while `hasMore` is true, otherwise respect `nextPollMs`. On `truncated:true` resync from a snapshot or history. `maxAgeMs` can deliberately skip older events.

```json
{"jsonrpc":"2.0","id":2,"method":"server/discover","params":{}}
{"jsonrpc":"2.0","id":3,"method":"events/list","params":{}}
{"jsonrpc":"2.0","id":4,"method":"events/poll","params":{"name":"swarmory.run","arguments":{"run":"/path/to/run","kinds":["git.merged","git.merge_failed","sys.end"]},"cursor":null,"maxEvents":25}}
```

For push delivery keep one request open. Read `notifications/events/active`, `notifications/events/event` and `notifications/events/heartbeat`. Match `params._meta["io.modelcontextprotocol/subscriptionId"]` to the request ID. Each occurrence has `eventId`, `timestamp` and `data`. Handle errors and terminal notifications. To unsubscribe, cancel the request by ID. Canceling the stream leaves the run active.

```json
{"jsonrpc":"2.0","id":"watch","method":"events/stream","params":{"name":"swarmory.run","arguments":{"run":"/path/to/run"},"heartbeatMs":5000}}
{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":"watch"}}
```

By default subscriptions omit ticks, heartbeats, turn ends, deliveries and charges. Specify `kinds` to request them. Neither delivery mode acknowledges the worker inbox, reserves an issue or starts a model call. The transport tails committed history in bounded pages. There is no extra event store or broker.

### Following with tools alone

```json
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"swarmory_inspect","arguments":{"run":"/path/to/run","what":"events","after":0,"limit":50,"wait_seconds":10}}}
```

The tool returns a **numeric** `cursor`, `has_more`, `truncated` and `last_seq`. Send the cursor as the next `after`, even when a filter returned an empty page. Jumping to `last_seq` can skip a partial page. This tool includes quiet events by default. It accepts the same filters as Events. Long polling is bounded to 25 seconds. Other `what` values are `summary`, `commits`, `commit`, `traces`, `agent_trace`, `brief` and `ext`.

Check the team branch and tests before stopping. A quiet board alone gives no completion guarantee.

```json
{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"swarmory_stop","arguments":{"run":"/path/to/run","reason":"accepted","key":"accept-1"}}}
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"swarmory_status","arguments":{"run":"/path/to/run"}}}
```

Wait for `finalized` and inspect `failed`, `end_reason`, accounting and `git_summary`. Use `swarmory_diff` with `stat:false` for a text preview. Use `swarmory_apply` with `check_only:true` before applying the original patch bytes.

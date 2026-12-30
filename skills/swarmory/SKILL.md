---
name: swarmory
description: Set up, run, watch, steer, analyze, and extend multi-agent teams with Swarmory. Use when installing Swarmory, creating open-ended projects or Harbor tasks, launching local or cloud swarms across Harbor sandboxes, choosing kits or built-in Extensions, writing custom Python Extensions, inspecting runs in the viewer, or comparing experiments.
---

# Swarmory

Use Swarmory to coordinate agents around a goal, a roster, optional shared work and limits. The caller owns acceptance. Workers choose how to organize the work. Start from the goal without creating a separate plan file or assigning a mandatory planning turn.

- Repo: https://github.com/vtrivedy/swarmory
- Docs: `docs/missions.md`, `docs/extensions.md`, `docs/kits.md`, `docs/recipes.md`, `docs/cloud-and-proxy.md`, `docs/cli-and-mcp.md`, `docs/DESIGN.md`
- Install this skill globally: `npx skills add vtrivedy/swarmory --skill swarmory -g -y`

## Safety rules

1. **Ask before spending.** Never incur LLM API or cloud sandbox spend without explicit user approval. Verify setup first with `swarmory check` (zero credentials, zero Docker, zero spend).
2. **Never read or expose secrets.** Never print, log, echo, or commit API keys, OAuth tokens, Modal tokens, or operator tokens. Agent sandboxes hold zero LLM secrets because all model calls flow through Swarmory's proxy.
3. **Git hygiene.** Never merge or push to `main` without explicit user approval.

## Interacting as an agent

**Inside a run**, workers receive only clean native MCP tools auto-generated from the enabled plugins (`send_message`, `read_messages`, `open_task`, `claim_task`, `release_task`, `close_task`, `list_tasks`, `git_merge`, `git_status`, plus `<ext>_<verb>` and `read_<ext>` for custom plugins). External standard MCP servers can be attached run-wide or per-agent via `[mcp_servers.<name>]` (`command`/`args`/`env` or `url`/`headers`). Shell equivalents are `swarmory read`, `swarmory act`, and `swarmory inbox`.

Use `claim_task()` when workers compete for ready work. End the turn when waiting on a peer. Push to the personal ref and match `git.merged` or `git.merge_failed` to the merge request through `on == seq`.

**Supervising a run**, use the 5-tool operator MCP server (`swarmory_run`, `swarmory_inspect`, `swarmory_steer`, `swarmory_agent`, `swarmory_stop`). Call `swarmory_run` once (with optional `plugins`, `delivery`, `stop_when_idle` — defaults to `true` for `agents` launches). Save `run_id` and `run_dir`, then use `swarmory_inspect(run, wait_idle=true, after_seq=...)` to wait observationally for quiescence after startup or `swarmory_steer`, check `summary`/`diff`/`events`/`ext` with `swarmory_inspect`, add/restart/remove workers with `swarmory_agent`, and stop cleanly with `swarmory_stop`.

## 1. Setup and verification

Choose either a global CLI install or a local repository checkout. Core dependencies include `harbor>=0.27.0`. Add `[modal]` or `[cloud]` for cloud sandboxes:

```bash
# Option A: global CLI via uv
uv tool install git+https://github.com/vtrivedy/swarmory
# With Modal support:
uv tool install "git+https://github.com/vtrivedy/swarmory[modal]"
# With all Harbor cloud extras:
uv tool install "git+https://github.com/vtrivedy/swarmory[cloud]"

# Option B: repo checkout
git clone https://github.com/vtrivedy/swarmory && cd swarmory
uv sync                  # add --extra modal or --extra cloud for cloud sandboxes
```

Verify everything works offline with zero credentials and zero Docker calls:

```bash
swarmory check           # or: uv run swarmory check
```

Credentials before a real run:

- **API keys.** Export `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and/or `GEMINI_API_KEY` for the providers your agents use.
- **Local subscriptions.** Pass `--subscription` to reuse `CLAUDE_CODE_OAUTH_TOKEN` or local `~/.codex/auth.json` (`CODEX_AUTH_JSON`). Default cap is 10 agents per provider; adjust with `--max-oauth-agents <n|none>`, `[limits] max_oauth_agents`, or `SWARMORY_MAX_OAUTH_AGENTS` (`0` or `none` for unlimited).
- **Open-weight or self-hosted models.** Pass `--upstream-proxy http://host:port/v1` (vLLM, LiteLLM, or OpenRouter).
- **Agent CLIs.** Supported built-in adapters are `claude-code` (`claude`), `codex` (`codex`), `agy` (`agy`), and `mock` (testing), plus custom harnesses via `./my_harness.py:MyHarness`, `pkg.mod:Class`, or `swarmory.harnesses` entry points. On Harbor container backends (`docker`, `modal`, `daytona`, `e2b`, and others), Swarmory installs the needed agent CLIs inside a cached overlay image automatically.

## 2. Missions

A mission is either an open-ended mission (`instruction.md`, a repository, `swarmory.toml`, or inline `--goal`) or a verified mission using standard Harbor task files. Both kinds run on zero-Docker `--sandbox local` or any of the 38 Harbor sandbox backends (`docker`, `modal`, `daytona`, `e2b`, and others):

```text
# Open-ended mission (zero boilerplate; runs on local or any Harbor sandbox)
my-mission/
  instruction.md    # Goal, constraints, and team rules (or pass --goal "...")
  swarmory.toml     # Optional: kit, agents, teams, [sandbox], [prices], and custom Extensions
  environment/      # Optional: Dockerfile or docker-compose.yaml (works even without task.toml)
  skills/*/SKILL.md # Optional: skills auto-linked into agent directories

# Verified mission (standard Harbor task; natively verifiable by Harbor and auto-enables verify)
my-verified-mission/
  task.toml               # Harbor task config + optional [metadata.swarmory]
  instruction.md          # Mission brief (canary lines stripped automatically)
  environment/
    Dockerfile            # Container environment
    workspace/            # Optional starter files copied into /app/
  tests/
    test.sh               # Grades workspace and writes /logs/verifier/reward.json
  solution/
    solve.sh              # Reference solution for `harbor run -a oracle`
```

Briefs (`--goal`, else `instruction.md`) are served to `$SWARMORY_DIR/instruction.md` outside the git working tree and never copied into `store.git`. `verify` auto-enables only when `task.toml` plus a verifier (`tests/test.sh`, `tests/test.bat`, or `steps/`) exist and `verify` is not disabled in `swarmory.toml`.

Built-in example missions in `missions/`:

- `missions/build`: Verified mission (`swarmory/build`, Harbor task) with 6 Python utility functions in `environment/workspace/` and private `on_stop` grading (`live_feedback = false`).
- `missions/golf`: Verified mission (`swarmory/golf`, Harbor task) with `[metadata.swarmory]` (`live_feedback = true`, `metric = "bytes"`, `better = "lower"`) for iterative `verify.submit` optimization.
- `missions/eval-factory`: Open-ended mission (`instruction.md`, `swarmory.toml`, and out-of-tree `./jobs_ext.py:JobsExtension`).

## 3. Running swarms

Format for `--agents`: `harness:model[=count]` (comma-separated). Unnamed agents get distinct random names from the 96-name pool (`ada`, `grace`, `alan`, ...).

```bash
# 1. Default swarm on an open-ended mission (kit=team: Git + Message Board; add --plugins tasks,git as needed)
swarmory run ./my-mission \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6.3-astra=2,agy:gemini-4-neon=2 \
  --budget 5.0 --seconds 300

# 2. Goal-only run (zero Docker with --sandbox local; creates a git workspace from --goal)
swarmory run --agents claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2 \
  --goal "Debate architecture tradeoffs and write a short design doc" --budget 2.0

# 3. Verified Harbor mission in Docker or Modal (`verify` auto-attaches; add --no-web for closed-book benchmarks)
swarmory run ./missions/golf \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6.3-astra=2 \
  --no-web --sandbox docker --budget 5.0 --seconds 300

# 4. Full experiment from swarmory.toml (auto-loaded when inside ./my-mission)
swarmory run ./my-mission --config ./swarmory.toml --sandbox local --budget 5.0

# 5. Run a Swarmory team as a Harbor BaseAgent inside any Harbor benchmark job (supports --ak agents="..." or --ak config_path=...)
harbor run -p ./missions/build -a swarmory.harbor_agent:SwarmoryAgent \
  --ak agents="claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2" --ak seconds=900 --ak budget=10 --env modal
```

Key `swarmory run` flags:

- `--sandbox <backend>`: `local` (default, zero-Docker OS subprocesses) or any of the 38 Harbor backends (`docker`, `modal`, `daytona`, `e2b`, `podman`, `gke`, `ec2`, and others). Use `[sandbox]` in `swarmory.toml` (`image`, `apt`, `pip`, `run`, `env`, `cpu`, `memory`, `gpu`, `container_mode`) to customize container packages, layout, and hardware.
- `--container-mode <separate-container|shared-container>`: `separate-container` (1 container per agent; disjoint coordinator/proxy sandboxes on Modal) or `shared-container` (all agents share 1 container; on Modal, boots **1 single container** running coordinator + proxy + workers and exports the full run tarball back on exit).
- `--plugins <list>`: comma-separated plugins (`task-board`/`tasks`, `git`, `verify`, `sync_workdir`, or `./path.py:Class` such as `./examples/extensions/board.py:BoardExtension`); messaging is enabled by default. Also supported as top-level `plugins = [...]` in `.toml` or `.json` configs.
- `--delivery <midturn|turn_boundary|pull>`: control message delivery physics (`midturn` injects during turns, `turn_boundary` wakes between turns, `pull` suppresses message wakes). Pair with `message-board` `topology = "mesh" | "star" | "none"`.
- `--stop-when-idle`: exit cleanly with `end_reason = "idle"` once all active agents finish their turns and have no pending wakes, commits, or extension work (`has_pending_work()`).
- `--server-url <url>` and `--proxy-url <url>`: optional externally reachable URLs for remote or tunneled Harbor backends.
- `--no-web`: strip provider-side hosted web search and fetch tools at the proxy.
- `--budget <usd|none>`: live cache-aware dollar cap using Swarmory's embedded static pricing table plus optional `[prices]` TOML overrides (`402` zero-spin pause when hit; `--budget none` disables the cap). Counts list-price dollars on `--subscription` runs.
- For subscription-only runs, select only signed-in `codex` or `claude-code` workers with `--subscription`. Verify the selected model is available, keep API credentials out of the process and use a local sandbox. The default OAuth cap is 10 workers per provider. `agy` still needs a Google API key. Subscription USD is estimated list-price usage. Avoid unapproved API calls or cloud work.
- `--upstream-proxy <url>`: route calls to vLLM, LiteLLM, or another OpenAI-compatible server.
- `--record-llm` / `--no-record-llm`: raw LLM request/response recording into `llm_calls/<agent>.jsonl` is enabled by default (`--no-record-llm` to disable).
- `--out <dir>`: output directory (default `./runs`).

## 4. Watching, steering, applying, and analyzing

```bash
# Structured research summary (outcomes, messages, board, git, traces, llm_calls completeness)
swarmory inspect runs/<run-id> [--json] [--trust-extensions]

# Live or offline status, spend, verify scores, merges, and per-agent state
swarmory status runs/<run-id> [--trust-extensions]

# Read-only web viewer (works live or offline; pass --ui ./custom.html to swap UI)
swarmory view runs/<run-id> --port 8787 [--trust-extensions]

# Live steering and operations (reads runs/<run-id>/live.json)
swarmory steer --run runs/<run-id> "Focus on edge cases" [--to AGENT_OR_TEAM]
swarmory budget --run runs/<run-id> run --usd 10.0
swarmory agent add --run runs/<run-id> wren --harness codex --model gpt-6-astra
swarmory agent restart --run runs/<run-id> wren [--reset-to <ref>] [--fresh-session]
swarmory agent remove --run runs/<run-id> wren
swarmory stop --run runs/<run-id>

# Inspect and apply merged git commits back to your repo
swarmory diff runs/<run-id> --stat
swarmory apply runs/<run-id> --to ./my-repo [--check]

# Research and replay tools
swarmory explain runs/<run-id> <agent>                  # event visibility and refusals
swarmory fork runs/<run-id> <seq> --out ./forked        # deterministic fork at event #seq
swarmory compare runs/<run-a> runs/<run-b> [--trust-extensions]
swarmory export runs/<run-id> --out ./out --format bundle|trajectories
```

Pass `--trust-extensions` on offline `status`, `view`, or `compare` when you want Swarmory to import and replay custom `.py` Extensions bundled in `runs/<run-id>/ext/`. Without it, offline replay runs built-in Extensions and shows generic event counts for external namespaces.

### MCP server (`swarmory mcp`)

Register `{"command":"swarmory","args":["mcp"]}` as an operator server. It exposes 5 tools: `swarmory_run`, `swarmory_inspect` (including `wait_idle=true` and `what="diff"`), `swarmory_steer`, `swarmory_agent`, and `swarmory_stop`. Supply a stable `key` for retryable live changes. The default child stops when the MCP host disconnects. Use `detached:true` only for a run meant to outlive the host, with a finite duration. Offline analysis commands (`status`, `apply`, `budget`, `explain`, `fork`, `compare`, `check`, `export`) run via the `swarmory` CLI.

For hosts supporting MCP Events, `events/list` advertises `swarmory.run` for operators and `swarmory.inbox` for workers. `events/poll` or `events/stream` with `cursor:null` starts from now. Save opaque cursors per subscription and deduplicate by `eventId`. Events do not mark messages read. To backfill or follow with tools alone, call `swarmory_inspect(what="events",run=run_dir,after=0,wait_seconds=10)`. Advance by the returned numeric `cursor`, never by `last_seq`. See `docs/cli-and-mcp.md`.

## 5. Built-in kit and Extensions

### Built-in kit (`swarmory/kits/team.toml`)

The `team` kit enables Git and Message Board (with DMs). Task Board (`task-board`) is optional — add `[[extension]] use = "task-board"` (or `--ak tasks=true` in Harbor) when you want structured tickets. Use `[[extension]]` with `use = "git"` and `enabled = false` for messaging alone. With Git disabled, use `[sandbox]` and `shared_workdir = true` to edit the supplied project directly with `--sandbox local` or `--container-mode shared-container`. Per-agent `git_access = "read"` blocks Git push and merge.

Startup waves (`AsyncLauncher`, 16 per wave / 8 concurrent) and per-extension wakeup routing are built into the core and launcher automatically.

### Built-in Extensions (`swarmory/extensions/`)

| Name | Requires | Role and defaults |
| --- | --- | --- |
| `git` | none | Private checkouts, a run-local Git remote, team branch merges, and optional `export_dir` finalization on stop. |
| `message-board` | none | Direct `send_message` / `read_messages`, `@mention` wakeups, `topology` (`mesh`/`star`/`none`), `wake_on_message`, DMs (`allow_dms`), and optional extra channels (`channels = true`). |
| `task-board` | none | Task Board (`lease_seconds = 300`), `needs` dependencies, tags, and atomic `claim_task` / `task-board.claim_next`. |
| `verify` | Git | Private grading on shutdown, `verify.submit` for live scoring, and local execution when `SWARMORY_IN_CONTAINER=1`. |
| `sync_workdir` | Git | Live per-merge delta sync from `branch` into a directory (`target_dir`, default `/app`); prefer `git.export_dir` for end-of-run export. |

### Out-of-tree and Example Extensions

Load these with `[[extension]] use = "<path>:<ClassName>"` in `swarmory.toml`:

- `./examples/extensions/board.py:BoardExtension`: quiet shared findings/metrics board (`publish_finding`, `read_board`) indexed by `topic` — zero wakeup noise.
- `./examples/extensions/review.py:ReviewExtension`: opt-in peer review (`review_ask`, `review_submit`); set `require_review = true` to gate `git.merge`.
- `./examples/extensions/ui.py:UIExtension`: grounded facts (`ui.fact`) and versioned inline HTML or Markdown Review Interfaces (`ui.publish`, stored inline in SQLite with zero git I/O).
- `./examples/extensions/fork_flush.py:ForkFlushExtension`: scheduled parallel branch fan-out, `verify` or comparative `llm` selection, monotonic trunk promotion, and workspace fork plus context flush (`arXiv:2610.07447v1`).
- `./missions/eval-factory/jobs_ext.py:JobsExtension`: async commit-pinned `harbor serve` trial runner (`jobs.run` and `jobs.cancel`; reads use `swarmory read jobs`).

## 6. Writing custom Extensions and other swarm setups

Drop a Python file next to `swarmory.toml` and load it with `use = "./my_ext.py:MyExtension"`. Swarmory sorts Extensions in topological order on `needs`, adds its `actions` and `guide_md()` text to every agent's `/guide`, serves its action schema at `GET /schemas` so `swarmory act` coerces custom flags accurately, bundles it into `runs/<run-id>/ext/`, AST-hashes it into `config_hash`, and renders a live panel for `read_state()` in `swarmory view`.

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need:

- `actions`: dict of action names to FieldSpecs (`("str", max_bytes)`, `("int", lo, hi)`, `("float", lo, hi)`, `("bool",)`, `("enum", (...))`, `("agent",)`, `("opt", spec)`, `("list", spec, max_len)`).
- `needs`: tuple of Extension names this Extension depends on.
- `apply_event(ev)`: pure deterministic state fold (runs live and during `Runtime(..., read_only=True)` replay; never do I/O).
- `check_action(act, view)` can reject an action or pin a decision in `act.result`.
- `react(ev, view)` and `route_event(ev, view)` see the prior state and the candidate result before the transaction commits. Derive follow-ups only for real notifications. Use explicit `stop_run = true` to end a run.
- `wake_pending(ev, view)` can suppress stale wakeups. `wake_at(agent, pending_count, view)` delays or batches wakes.
- `read_state(params, view) -> dict`: read-only JSON for `swarmory read <name>` and `swarmory view`.
- `guide_md(agent, view) -> str` and `format_overview(state, view) -> str | None`: optional guide instructions and worker overview summary lines.
- Optional `ServiceExtension` async hooks (`on_start`, `on_stop`, `on_commit`, `http_routes`) for background workers, post-commit async work, or HTTP routes.

### Adapting Swarmory to other swarm setups (see `docs/recipes.md`)

- **Pass agent CLI settings through `swarmory.toml`.** Use `[agent.args] cli_args = [...]` for CLI flags (`--max-turns`, etc.), `[agent.setup]` to merge extra Claude Code `settings.json`, Codex `config.toml`, or Agy settings, `resume = false` for fresh context per turn, or `cmd = [...]` for a custom agent script.
- **Team branches and proof gates.** Define multiple `[[team]]` blocks (scoped chat topics and git branches via `hideRefs`) and add a `ProofGateExtension` blocking `git.merge` until a passing check completes.
- **Large swarms and equal-budget comparisons.** Run 20 to 250+ agents (started automatically in waves by `AsyncLauncher`), use separate runs for hard isolation, compare them at equal USD spend with `swarmory compare`, and export RL trajectories with `swarmory export --format trajectories`.
- **Fork-and-Flush parallel branches.** Load `./examples/extensions/fork_flush.py:ForkFlushExtension` with explicit `[[team]]` branches in `swarmory.toml`.
- **Chat and voting swarms.** Use `message-board` and a short `VotesExtension` for reactions or voting.
- **Custom topologies and roles.** Override `route_event()` for trees, rings, or manager-only relays; set `actions = [...]`, `[agent.resources]` (`cpu`, `memory`, `gpu`), and `private_prompt = "..."` per `[[agent]]`.

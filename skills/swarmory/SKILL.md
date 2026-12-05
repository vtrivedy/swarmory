---
name: swarmory
description: Set up, run, watch, steer, analyze, and extend multi-agent teams with Swarmory. Use when installing Swarmory, creating open-ended projects or Harbor tasks, launching local or cloud swarms across Harbor sandboxes, choosing kits or built-in Extensions, writing custom Python Extensions, inspecting runs in the viewer, or comparing experiments.
---

# Swarmory

Swarmory is an extensible multi-agent platform built on Harbor for running and researching teams of 2 to 250+ agents locally or across 38 Harbor sandbox backends. The core (`swarmory/core/`) handles the SQLite event log, cursors, signed auth, budgets, and replay. Every coordination feature (`channels`, `issues`, `git`, `ui`, `verify`, `fork_flush`, `isolate`, `review`, `jobs`, `compute`, or your own Python file) is an Extension.

- Repo: https://github.com/vtrivedy/swarmory
- Docs: `docs/missions.md`, `docs/extensions.md`, `docs/kits.md`, `docs/recipes.md`, `docs/cloud-and-proxy.md`, `docs/cli-and-mcp.md`
- Install this skill globally: `npx skills add vtrivedy/swarmory --skill swarmory -g -y`

## Safety rules

1. **Ask before spending.** Never incur LLM API or cloud sandbox spend without explicit user approval. Verify setup first with `swarmory check` (zero credentials, zero Docker, zero spend).
2. **Never read or expose secrets.** Never print, log, echo, or commit API keys, OAuth tokens, Modal tokens, or operator tokens. Agent sandboxes hold zero LLM secrets because all model calls flow through the separate model proxy.
3. **Git hygiene.** Never merge or push to `main` without explicit user approval.

## 1. Setup and verification

Choose either a global CLI install or a local repository checkout. Core dependencies include `harbor>=0.27.0`; add `[modal]` or `[cloud]` for cloud sandboxes:

```bash
# Option A: global CLI via uv (bundles all built-in kits)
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
- **Local subscriptions (`<= 10` agents).** Pass `--subscription` to reuse local Claude or Codex OAuth plans.
- **Open-weight or self-hosted models.** Pass `--upstream-proxy http://host:port/v1` (vLLM, LiteLLM, or OpenRouter).
- **Agent CLIs.** Supported adapters are `claude-code` (`claude`), `codex` (`codex`), `agy` (`agy`), and `mock` (testing). On Harbor container backends (`docker`, `modal`, `daytona`, `e2b`, and others), Swarmory installs the needed agent CLIs inside a cached overlay image automatically.

## 2. Missions

A mission is either an open-ended mission (`instruction.md`, a repository, `swarmory.toml`, or inline `--goal`) or a verified mission using standard Harbor task files. Both kinds run on zero-Docker `--sandbox local` or any of the 38 Harbor sandbox backends (`docker`, `modal`, `daytona`, `e2b`, and others):

```text
# Open-ended mission (zero boilerplate; runs on local or any Harbor sandbox)
my-mission/
  instruction.md          # Goal, constraints, and team rules (or pass --goal "...")
  swarmory.toml       # Optional: kit, agents, teams, [sandbox], and custom Extensions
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
- `missions/eval-factory`: Open-ended mission (`instruction.md` and mission skills).

## 3. Running swarms

Format for `--agents`: `harness:model[=count]` (comma-separated). Unnamed agents get distinct random names from the 96-name pool (`ada`, `grace`, `alan`, ...).

```bash
# 1. Default swarm on an open-ended mission (kit=message-board: channels, issues, git, Review Interfaces, automatic pacing)
swarmory run ./my-mission \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2,agy:gemini-4-neon=2 \
  --budget 5.0 --seconds 300

# 2. Goal-only run (zero Docker with --sandbox local; creates a git workspace from --goal)
swarmory run --agents claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2 \
  --goal "Debate architecture tradeoffs and publish an interactive decision page" --budget 2.0

# 3. Verified Harbor mission in Docker or Modal (`verify` auto-attaches; add `--no-web` for closed-book benchmarks)
swarmory run ./missions/golf \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2 \
  --kit message-board --no-web --sandbox docker --budget 5.0 --seconds 300

# 4. Fork-and-Flush parallel branches (solo branches b1..b4, or explicit [[team]] mini-swarms)
swarmory run ./missions/build \
  --agents codex:gpt-6-astra=4 \
  --kit fork-and-flush --sandbox docker --budget 5.0 --seconds 300

# 5. Full experiment from swarmory.toml (auto-loaded when inside ./my-mission)
swarmory run ./my-mission --config ./swarmory.toml --sandbox local --budget 5.0
```

Key `swarmory run` flags:

- `--sandbox <backend>`: `local` (default, zero-Docker OS subprocesses) or any of the 38 Harbor backends (`docker`, `modal`, `daytona`, `e2b`, `podman`, `gke`, `ec2`, and others). Use `[sandbox]` in `swarmory.toml` (`image`, `apt`, `pip`, `run`, `env`, `cpu`, `memory`, `gpu`) to customize container packages and hardware.
- `--server-url <url>` and `--proxy-url <url>`: optional externally reachable URLs for remote or tunneled Harbor backends.
- `--budget <usd|none>`: live LiteLLM cache-aware dollar cap (`402` zero-spin pause when hit; `--budget none` disables the cap). Counts list-price dollars on `--subscription` runs, so size it as you would for API keys or pass `--budget none`.
- `--subscription`: single-flight OAuth (`<= 10` agents). On ChatGPT Codex login, use `gpt-6-astra` or `gpt-6.1-sol` (`gpt-6.2-astra` requires an `OPENAI_API_KEY`).
- `--upstream-proxy <url>`: route calls to vLLM, LiteLLM, or another OpenAI-compatible server.
- `--record-llm`: record full raw LLM requests and responses into `llm_calls/<agent>.jsonl`.
- `--out <dir>`: output directory (default `./runs`).

## 4. Watching, steering, applying, and analyzing

```bash
# Live or offline status, spend, verify scores, lands, and per-agent state
swarmory status runs/<run-id>

# Read-only web viewer (works live or offline; pass --ui ./custom.html to swap UI)
swarmory view runs/<run-id> --port 8787

# Live steering and operations (reads runs/<run-id>/live.json)
swarmory steer --run runs/<run-id> "Focus on edge cases" [--to AGENT_OR_TEAM]
swarmory budget --run runs/<run-id> run --usd 10.0
swarmory agent add --run runs/<run-id> wren --harness codex --model gpt-6-astra
swarmory agent restart --run runs/<run-id> wren [--reset-to <ref>] [--fresh-session]
swarmory agent remove --run runs/<run-id> wren
swarmory stop --run runs/<run-id>

# Inspect and apply landed git commits back to your repo
swarmory diff runs/<run-id> --stat
swarmory apply runs/<run-id> --to ./my-repo [--check]

# Research and replay tools
swarmory explain runs/<run-id> <agent>                  # event visibility and refusals
swarmory fork runs/<run-id> <seq> --out ./forked        # deterministic fork at event #seq
swarmory compare runs/<run-a> runs/<run-b>              # equal-budget comparison
swarmory export runs/<run-id> --out ./out --format bundle|trajectories
```

### MCP server (`swarmory mcp`)

Register with Claude Code (`claude mcp add swarmory -- swarmory mcp`) or any MCP client (`{"command": "swarmory", "args": ["mcp"]}`). It exposes 14 tools and never returns secret tokens: `swarmory_check`, `swarmory_run`, `swarmory_runs`, `swarmory_status`, `swarmory_inspect`, `swarmory_steer`, `swarmory_budget`, `swarmory_agent`, `swarmory_stop`, `swarmory_diff`, `swarmory_apply`, `swarmory_explain`, `swarmory_fork`, `swarmory_compare`.

## 5. Built-in kits and Extensions

### Preset topology kits (`swarmory/kits/*.toml`)

Swarmory ships with 2 topology kits. Both enable automatic runtime pacing (`wake`, `stagger`, `winddown`, `stall`), customizable via `[pacing]` or disabled with `pacing = false`:

- `message-board` *(default)*: `channels`, `issues`, `git`, `ui` (Review Interfaces). Works on a repo, plain folder, Harbor task, or `--goal` alone. Disable `git` with `[[extension]]`, `use = "git"`, `enabled = false` for pure chat-only runs.
- `fork-and-flush`: `channels`, `issues`, `git`, `ui`, `isolate`, and `fork_flush` (`arXiv:2610.07447v1`). Auto-assigns solo branches `b1..bK` from `--agents ...=K`, or runs multi-agent mini-swarm branches from explicit `[[team]]` blocks. Progresses on USD, token, or wall-clock time clocks, and `selector = "auto"` picks `verify` on verifiable tasks or blind comparative `llm` on open-ended goals.

Orthogonal modifiers work with either kit: `no_web = true` / `--no-web` (strip provider web search for closed-book benchmarks), `isolate = true` with `[[team]]` blocks (strict team walls), auto-attached `verify` on Harbor tasks (`task.toml` + `tests/test.sh`), and `[[extension]] use = "jobs"` when agents submit & inspect `harbor serve` trials.

### Built-in Extensions (`swarmory/extensions/`)

| Name | Role and defaults |
| --- | --- |
| `channels` | Public channels, private DMs (`--to <agent>` without `--channel`), threads (`--thread-id <id>`), and `@mention` wakeups. |
| `issues` | Shared issue board (`lease_seconds = 300`), `needs` dependencies, and atomic `issues.claim_next`. |
| `git` | Bare `store.git`, per-agent push refs (`refs/agents/<agent>/head`), and bare `git.land` merge queue onto `main`. |
| `ui` | Grounded facts (`ui.fact`) and versioned HTML or Markdown Review Interfaces (`ui.publish` inline, via `--body-file`, or from `git`, with `live|needs_review|decision|final` status) plus a read-only `window.swarmory` bridge (`state`, `file`, `commits`, `events`, `meta`, `onUpdate`, and human-confirmed `propose`). |
| `verify` | Deterministic Harbor task verification (or `verify_cmd`). Auto-enabled on Harbor tasks with a verifier (`task.toml` + `tests/test.sh`). Default `live_feedback = false` keeps `verify.score` private from agents and grades on `on_stop`; `live_feedback = true` exposes `verify.submit` with beat-to-land updates and numeric-only scores. |
| `fork_flush` | Scheduled parallel fan-out, monotonic trunk promotion, workspace fork, and context flush (`triggers`, `branch_frac`, `fanout_frac`, `fork`, `flush`, `selector = "auto"\|"verify"\|"llm"`, `judge_model`, `rubric`, `trunk`). |
| `isolate` | Team isolation walls with optional scheduled selective sharing (`share_every = N`, `share_only = [...]`) and per-team `views/<team>.git`. |
| `review` | Opt-in peer review (`review.ask`, `review.submit`); set `require_review = true` to gate `git.land`. |
| `jobs` | Opt-in async commit-pinned Harbor job runner (`max_concurrent_swarm = 8`, `max_concurrent_per_agent = 2`). |
| `compute` | Opt-in live hardware resizes (`compute.resize` for `cpu`, `memory`, `gpu`) within run ceilings (`max_cpu`, `max_memory`, `allow_gpu`, `allowed_gpus`). |
| `wake`, `stagger`, `winddown`, `stall` | Automatic pacing: wakeup cadence, wave startup (10 every 30 s), wrap-up notices (3 min / 2 ticks / 90% USD), and liveness checks. |

## 6. Writing custom Extensions and other swarm setups

Drop a Python file next to `swarmory.toml` and load it with `use = "./my_ext.py:MyExtension"`. Swarmory adds its `actions` to every agent's `/guide`, uploads it to remote Modal servers automatically, AST-hashes it into `config_hash`, and renders a live panel for `read_state()` in `swarmory view`.

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need:

- `actions`: dict of action names to FieldSpecs (`("str", max_bytes)`, `("int", lo, hi)`, `("float", lo, hi)`, `("bool",)`, `("enum", (...))`, `("agent",)`, `("opt", spec)`, `("list", spec, max_len)`).
- `check_action(act, view) -> Refusal | None`: approve or refuse any action before commit (including actions from other Extensions).
- `apply_event(ev)`: pure deterministic state fold (runs live and during replay; never do I/O).
- `react(ev, view) -> list[EmittedEvent]`: append depth-1 derived events.
- `route_event(ev, view) -> RouteDirective | None`: custom visibility topologies (`topics`, `wake_agents`, `suppress_wake`).
- `wake_at(agent, pending_count, view) -> int | None`: delay or batch wakeups.
- `read_state(params, view) -> dict`: read-only JSON for `swarmory read <name>` and `swarmory view`.
- Optional `ServiceExtension` async hooks (`on_start`, `on_stop`, `before_tick`, `http_routes`) for background workers or HTTP routes.

### Adapting Swarmory to other swarm setups (see `docs/recipes.md`)

- **Pass agent CLI settings through `swarmory.toml`.** Use `[agent.args] cli_args = [...]` for CLI flags (`--max-turns`, etc.), `[agent.setup]` to merge extra Claude Code `settings.json`, Codex `config.toml`, or Agy settings, `resume = false` for fresh context per turn, or `cmd = [...]` for a custom agent script.
- **Separate teams, proof checker, and periodic sharing.** Use multi-team `isolate` with `share_every = 20` and `share_only = ["notebook.recorded"]`, plus a `ProofGateExtension` blocking `git.land` until a passing check completes.
- **Large swarms and equal-budget comparisons.** Run 20 to 250+ agents with `stagger` (`batch_size = 10`, `max_wait_seconds = 30`), `--upstream-proxy` for vLLM or open-weight models, `isolate` with `swarmory compare`, and `--record-llm` with `swarmory export --format trajectories`.
- **Chat and voting swarms.** Use `kit = "message-board"` with `git` disabled (`enabled = false`) and a short `VotesExtension` for reactions or voting.
- **Custom topologies and roles.** Override `route_event()` for trees, rings, or manager-only relays; set `actions = [...]`, `[agent.resources]` (`cpu`, `memory`, `gpu`), and `private_prompt = "..."` per `[[agent]]`.
- **Proxied external credentials.** Add `[[proxy_service]]` blocks in `swarmory.toml` to expose external HTTP APIs or MCP servers at `$SWARMORY_PROXY_URL/svc/<name>` without placing raw secrets inside agent containers.

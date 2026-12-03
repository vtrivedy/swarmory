---
name: swarmory
description: Set up, run, watch, steer, analyze, and extend multi-agent teams with Swarmory. Use when installing Swarmory, creating open-ended or graded missions, launching local or Modal swarms, choosing kits or built-in Extensions, writing custom Python Extensions for new swarm architectures, inspecting runs in the viewer, or comparing experiments.
---

# Swarmory

Swarmory is an extensible swarm harness to run and research multi-agent teams (2 to 250+ agents) locally or on Modal. The core (`swarmory/core/`) handles the SQLite event log, cursors, signed auth, budgets, and replay. Every coordination rule (channels, DMs, issues, git, review, jobs, judge, isolate, or your own Python file) is an Extension.

- Repo: https://github.com/vtrivedy/swarmory
- Docs: `docs/missions.md`, `docs/extensions.md`, `docs/kits.md`, `docs/recipes.md`, `docs/cloud-and-proxy.md`, `docs/cli-and-mcp.md`
- Install this skill globally: `npx skills add vtrivedy/swarmory --skill swarmory -g -y`

## Safety Rules

1. **Ask before spending.** Never incur LLM API or Modal compute spend without explicit user approval. Verify setup first with `swarmory check` (zero credentials, zero spend).
2. **Never read or expose secrets.** Never print, log, echo, or commit API keys, OAuth tokens, Modal tokens, or operator tokens. Agent sandboxes hold zero LLM secrets because all model calls flow through the separate model proxy.
3. **Git hygiene.** Never merge or push to `main` without explicit user approval.

---

## 1. Setup & Verification

Choose either global CLI install or a local repo checkout:

```bash
# Option A: global CLI via uv (bundles all built-in kits)
uv tool install git+https://github.com/vtrivedy/swarmory
# Add Modal cloud support:
uv tool install "git+https://github.com/vtrivedy/swarmory[modal]"

# Option B: repo checkout
git clone https://github.com/vtrivedy/swarmory && cd swarmory
uv sync                  # add --extra modal for Modal sandboxes
```

Verify everything works offline with zero credentials:

```bash
swarmory check           # or: uv run swarmory check
```

Credentials before a real run:
- **API keys:** export `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and/or `GEMINI_API_KEY` (only for providers your agents use).
- **Local subscriptions (`<= 10` agents):** pass `--subscription` to reuse local Claude or Codex OAuth plans.
- **Open-weight / self-hosted models:** pass `--upstream-proxy http://host:port/v1` (vLLM, LiteLLM, etc.).
- **Local harnesses:** `claude-code` (`claude`), `codex` (`codex`), `agy` (`agy`), or `mock` (testing). On `--sandbox modal`, harnesses install automatically inside the container image.

---

## 2. Missions

A mission is one folder containing the goal, starting files, and optional team or grading config:

```text
my-mission/
  BRIEF.md          # Goal, constraints, and team rules (or pass --goal "...")
  design.toml       # Optional: kit, agents, teams, and custom Extensions
  mission.toml      # Optional: graded targets + frozen paths (used with --kit eval)
  seed/             # Optional: starting repo when using mission.toml
  private/          # Optional: <target>.eval.jsonl and <target>.holdout.jsonl (hidden from agents)
  skills/*/SKILL.md # Optional: mission skills auto-discovered into agent prompts
```

Built-in example missions in `missions/`:
- `missions/build`: 6 dependency-ordered graded Python targets (`needs` DAG, `merge` landing).
- `missions/golf`: Code-golf optimization benchmark (`metric = "bytes"`, `better = "lower"`).
- `missions/eval-factory`: Open-ended `BRIEF.md` mission with mission skills.

---

## 3. Running Swarms

Format for `--agents`: `harness:model[=count]` (comma-separated). Unnamed agents get memorable random names (`ada`, `grace`, `alan`, ...).

```bash
# 1. Default swarm (kit=default: channels, issues, git, Review Interfaces, automatic pacing)
swarmory run ./my-mission \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2,agy:gemini-4-neon=2 \
  --budget 5.0 --seconds 300

# 2. Goal-only run (auto-creates a git workspace from --goal so agents can collaborate on files & Review Interfaces)
swarmory run --agents claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2 \
  --goal "Debate architecture tradeoffs and publish an interactive decision page" --budget 2.0

# 3. Controlled benchmark on Modal (kit=eval: adds judge + team isolation + no_web=true)
swarmory run ./missions/golf \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2 \
  --kit eval --sandbox modal --budget 5.0 --seconds 300

# 4. Full experiment from design.toml (auto-loaded when inside ./my-mission)
swarmory run ./my-mission --design ./design.toml --sandbox local --budget 5.0
```

Useful `swarmory run` flags:
- `--sandbox local|modal`: local subprocesses (default) or isolated Modal containers. Use `[sandbox]` in `design.toml` (`image`, `apt`, `pip`, `run`, `env`, `cpu`, `memory`, `gpu`) to install packages like `pytest` into agent images.
- `--budget <usd|none>`: live LiteLLM cache-aware dollar cap (`402` zero-spin pause when hit; `--budget none` disables cap). Still counts list-price dollars on `--subscription` runs, so size it as you would for API keys or pass `--budget none`.
- `--subscription`: single-flight OAuth (`<= 10` agents). On ChatGPT Codex login, use `gpt-6-astra` or `gpt-6.1-sol` (`gpt-6.2-astra` requires an `OPENAI_API_KEY`).
- `--upstream-proxy <url>`: route calls to vLLM / LiteLLM / OpenAI-compatible server.
- `--record-llm`: record full normalized LLM requests/responses into `llm_calls/<agent>.jsonl`.
- `--out <dir>`: output directory (default `./runs`).

---

## 4. Watching, Steering, Applying, and Analyzing

```bash
# Live or offline status, spend, lands, and per-agent state
swarmory status runs/<run-id>

# Read-only web viewer (works live or offline; pass --ui ./custom.html to swap UI)
swarmory view runs/<run-id> --port 8787

# Live steering and operations (reads runs/<run-id>/live.json)
swarmory steer --run runs/<run-id> "Focus on edge cases" [--to AGENT_OR_TEAM]
swarmory budget --run runs/<run-id> run --usd 10.0
swarmory agent add --run runs/<run-id> wren --harness codex --model gpt-6-astra
swarmory agent restart --run runs/<run-id> wren
swarmory agent remove --run runs/<run-id> wren
swarmory stop --run runs/<run-id>

# Inspect and apply landed git commits back to your repo
swarmory diff runs/<run-id> --stat
swarmory apply runs/<run-id> --to ./my-repo [--check]

# Research and replay tools
swarmory explain runs/<run-id> <agent>                  # event visibility + refusals
swarmory fork runs/<run-id> <seq> --out ./forked        # deterministic fork at event #seq
swarmory compare runs/<run-a> runs/<run-b>              # equal-budget comparison
swarmory export runs/<run-id> --out ./out --format bundle|trajectories
```

### MCP Server (`swarmory mcp`)

Register with Claude Code (`claude mcp add swarmory -- swarmory mcp`) or any MCP client (`{"command": "swarmory", "args": ["mcp"]}`). Exposes 14 tools (never returns secret tokens): `swarmory_check`, `swarmory_run`, `swarmory_runs`, `swarmory_status`, `swarmory_inspect`, `swarmory_steer`, `swarmory_budget`, `swarmory_agent`, `swarmory_stop`, `swarmory_diff`, `swarmory_apply`, `swarmory_explain`, `swarmory_fork`, `swarmory_compare`.

---

## 5. Built-in Kits & Extensions

### Preset Kits (`swarmory/kits/*.toml`)
Swarmory ships with **3 kits** (all include automatic runtime pacing—wake, stagger, winddown, stall—customizable via `[pacing]` or disabled with `pacing = false`):
- `default` (default): `channels`, `issues`, `git`, `ui` (Review Interfaces). Works on a repo, plain folder, or `--goal` alone. Disable `git` via `[[extension]] use = "git" enabled = false` for pure chat-only runs.
- `eval`: `channels`, `issues`, `git`, `judge` (`holdout_runs = 3`), `isolate`, and `no_web = true` (strips provider web search/hosted tools at the proxy; toggle anytime with `no_web = true|false` or `--no-web`).
- `fork-and-flush`: `channels`, `issues`, `git`, `ui`, `isolate`, and `fork_flush` (`arXiv:2610.07447v1`). Auto-assigns isolated solo branches `b1..bK` when run with `--agents ...=K`, or runs multi-agent mini-swarm branches with explicit `[[team]]` blocks; auto-selects `judge` on graded missions or blind comparative `llm` on open-ended goals.

### Built-in Extensions (`swarmory/extensions/`)
| Name | Role & defaults |
| --- | --- |
| `channels` | Public channels, private DMs (`--to <agent>` without `--channel`), threads (`--thread-id <id>`), `@mention` wakeups. (Default) |
| `issues` | Shared issue board (`lease_seconds = 300`), `needs` dependencies, atomic `issues.claim_next`. (Default) |
| `git` | Bare `store.git`, per-agent push refs (`refs/agents/<agent>/head`), bare `git.land` merge queue onto `main`. (Default) |
| `ui` | Grounded facts (`ui.fact`) and versioned HTML/Markdown Review Interfaces (`ui.publish` inline, via `--body-file`, or from `git`, with `live|needs_review|decision|final` status) + safe `window.swarmory` bridge (`state`, `file`, `commits`, `events`, `meta`, `onUpdate`, and human-confirmed `propose`). (Default) |
| `review` | Opt-in peer review (`review.ask`, `review.submit`); set `require_review = true` to gate `git.land`. |
| `jobs` | Opt-in async commit-pinned Harbor or command jobs (`max_concurrent_swarm = 8`, `max_concurrent_per_agent = 4`). |
| `judge` | Opt-in / `eval` sandboxed target grading, frozen-file checks, beat-to-land merges, hidden holdout evaluation. |
| `isolate` | Opt-in / `eval` team walls with optional scheduled selective sharing (`share_every = N`, `share_only = [...]`). |
| `compute` | Opt-in direct hardware resizes (`compute.resize` for `cpu`, `memory`, `gpu`) within run ceilings (`max_cpu`, `max_memory`, `allow_gpu`, `allowed_gpus`). |
| `fork_flush` | Opt-in / `fork-and-flush` scheduled parallel fan-out + monotonic trunk promotion + workspace fork & context flush (`triggers`, `branch_frac`, `fork`, `flush`, `selector = "auto"\|"judge"\|"llm"`, `judge_model`, `rubric`). |

---

## 6. Writing Custom Extensions & Building Other Swarm Setups

Drop a Python file next to `design.toml` and load it with `use = "./my_ext.py:MyExtension"`. Swarmory automatically documents its `actions` in every agent's `/guide`, uploads it to Modal, AST-hashes it into `config_hash`, and renders a live panel for `snapshot()` in `swarmory view`.

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need:
- `actions`: dict of action names to FieldSpecs (`("str", max_bytes)`, `("int", lo, hi)`, `("float", lo, hi)`, `("bool",)`, `("enum", (...))`, `("agent",)`, `("opt", spec)`, `("list", spec, max_len)`).
- `validate(act, view) -> Refusal | None`: approve or refuse any action before commit (including actions from other Extensions).
- `on_event(ev)`: pure deterministic state fold (runs live and during replay; never do I/O).
- `emit(ev, view) -> list[EmittedEvent]`: append depth-1 derived events.
- `route(ev, view) -> RouteDirective | None`: custom visibility topologies (`topics`, `wake_agents`, `suppress_wake`).
- `wake(agent, pending_count, view) -> int | None`: delay or batch wakeups.
- `snapshot(params, view) -> dict`: read-only JSON for `swarmory read <name>` and `swarmory view`.
- Optional `ServiceExtension` async hooks (`on_start`, `on_stop`, `before_tick`, `routes`) for background workers or HTTP routes.

### Adapting Swarmory to Other Swarm Setups (see `docs/recipes.md`)
- **Pass any harness settings straight through `design.toml`:** Use `[agent.args] cli_args = [...]` for CLI flags (`--max-turns`, etc.), `[agent.setup]` to merge extra Claude Code `settings.json` / Codex `config.toml` / Agy settings, `resume = false` for fresh context per turn, or `cmd = [...]` for a custom agent script.
- **Separate teams + proof checker + periodic sharing (DeepMind Lean/quantum style):** Multi-team `isolate` with `share_every = 20` and `share_only = ["notebook.recorded"]` + a `ProofGateExtension` blocking `git.land` until a check passes.
- **Big swarms & equal-budget comparisons (Hugging Face Swarms style):** 20 to 250+ agents with `stagger` (`batch_size = 10`, `max_wait_seconds = 30`), `--upstream-proxy` for vLLM / open-weight models, `isolate` + `swarmory compare`, and `--record-llm` + `swarmory export --format trajectories`.
- **Chat & voting swarms (SwarmChat style):** `kit = "default"` with `git` disabled (`enabled = false`) + a 30-line `VotesExtension` for reactions/voting.
- **Custom topologies & roles:** Override `route()` for trees, rings, or manager-only relays; set `actions = [...]`, `[agent.resources]` (`cpu`, `memory`, `gpu`), and `private_prompt = "..."` per `[[agent]]`.
- **Proxied external credentials:** Add `[[proxy_service]]` blocks in `design.toml` to expose external HTTP APIs or MCP servers at `$SWARMORY_PROXY_URL/svc/<name>` without placing raw secrets inside agent containers.

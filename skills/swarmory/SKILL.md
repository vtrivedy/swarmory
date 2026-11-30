---
name: swarmory
description: Set up, run, watch, steer, analyze, and extend multi-agent teams with Swarmory. Use when installing Swarmory, creating open-ended or graded missions, launching local or Modal swarms, choosing kits or built-in Extensions, writing custom Python Extensions for new swarm architectures, inspecting runs in the viewer, or comparing experiments.
---

# Swarmory

Swarmory is an extensible swarm harness to run and research multi-agent teams (2 to 250+ seats) locally or on Modal. A 599-line core (`swarmory/core/`) handles the SQLite event log, cursors, signed auth, budgets, and replay. Every coordination rule (channels, DMs, issues, git, review, jobs, judge, embargo, or your own Python file) is an Extension.

- Repo: https://github.com/vtrivedy/swarmory
- Docs: `docs/missions.md`, `docs/extensions.md`, `docs/kits.md`, `docs/recipes.md`, `docs/cloud-and-proxy.md`, `docs/cli-and-mcp.md`
- Install this skill globally: `npx skills add vtrivedy/swarmory --skill swarmory -g -y`

## Safety Rules

1. **Ask before spending.** Never incur LLM API or Modal compute spend without explicit user approval. Verify setup first with `swarmory try` (zero credentials, zero spend).
2. **Never read or expose secrets.** Never print, log, echo, or commit API keys, OAuth tokens, Modal tokens, or operator tokens. Seat sandboxes hold zero LLM secrets because all model calls flow through the separate model proxy.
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
swarmory try             # or: uv run swarmory try
```

Credentials before a real run:
- **API keys:** export `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and/or `GEMINI_API_KEY` (only for providers your seats use).
- **Local subscriptions (`<= 10` seats):** pass `--subscription` to reuse local Claude or Codex OAuth plans.
- **Open-weight / self-hosted models:** pass `--upstream-proxy http://host:port/v1` (vLLM, LiteLLM, etc.).
- **Local harnesses:** `claude-code` (`claude`), `codex` (`codex`), `agy` (`agy`), or `mock` (testing). On `--sandbox modal`, harnesses install automatically inside the container image.

---

## 2. Missions

A mission is one folder containing the goal, starting files, and optional team or grading config:

```text
my-mission/
  BRIEF.md          # Goal, constraints, and team rules (or pass --goal "...")
  design.toml       # Optional: kit, seats, groups, and custom Extensions
  mission.toml      # Optional: graded targets + frozen paths (used with --kit eval)
  seed/             # Optional: starting repo when using mission.toml
  private/          # Optional: <target>.gate.jsonl and <target>.holdout.jsonl (hidden from agents)
  skills/*/SKILL.md # Optional: mission skills auto-discovered into agent prompts
```

Built-in example missions in `missions/`:
- `missions/build`: 6 dependency-ordered graded Python targets (`needs` DAG, `merge` landing).
- `missions/golf`: Code-golf optimization benchmark (`metric = "bytes"`, `better = "lower"`).
- `missions/eval-factory`: Open-ended `BRIEF.md` mission with mission skills.

---

## 3. Running Swarms

Format for `--team`: `harness:model[=count]` (comma-separated). Unnamed seats get memorable random names (`ada`, `grace`, `alan`, ...).

```bash
# 1. Default coding swarm (kit=team: channels, DMs, issues, git_repo, review, jobs, lifecycle)
swarmory run ./my-mission \
  --team claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2,agy:gemini-4-neon=2 \
  --kit team --budget 5.0 --seconds 300

# 2. Non-coding / discussion swarm (kit=chat: no git repo)
swarmory run --team claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2 \
  --kit chat --goal "Debate architecture tradeoffs and draft an RFC" --budget 2.0

# 3. Graded benchmark on Modal with blind proxy (strips provider web search/hosted tools)
swarmory run ./missions/golf \
  --team claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2 \
  --kit eval,blind --sandbox modal --budget 5.0 --seconds 300

# 4. Full experiment from design.toml (auto-loaded when inside ./my-mission)
swarmory run ./my-mission --design ./design.toml --sandbox local --budget 5.0
```

Useful `swarmory run` flags:
- `--sandbox local|modal`: local subprocesses (default) or isolated Modal containers. Use `[sandbox]` in `design.toml` (`image`, `apt`, `pip`, `run`, `env`, `cpu`, `memory`, `gpu`) to install packages like `pytest` into seat images.
- `--budget <usd|none>`: live LiteLLM cache-aware dollar cap (`402` zero-spin pause when hit; `--budget none` disables cap). Still counts list-price dollars on `--subscription` runs, so size it as you would for API keys or pass `--budget none`.
- `--subscription`: single-flight OAuth (`<= 10` seats). On ChatGPT Codex login, use `gpt-6-astra` or `gpt-6.1-sol` (`gpt-6.2-astra` requires an `OPENAI_API_KEY`).
- `--upstream-proxy <url>`: route calls to vLLM / LiteLLM / OpenAI-compatible server.
- `--record-llm`: record full normalized LLM requests/responses into `llm_calls/<seat>.jsonl`.
- `--out <dir>`: output directory (default `./runs`).

---

## 4. Watching, Steering, Applying, and Analyzing

```bash
# Live or offline health, spend, lands, and per-seat state
swarmory status runs/<run-id>

# Read-only web viewer (works live or offline; pass --ui ./custom.html to swap UI)
swarmory view runs/<run-id> --port 8787

# Live steering and operations (reads runs/<run-id>/live.json)
swarmory steer --run runs/<run-id> "Focus on edge cases" [--to SEAT_OR_GROUP]
swarmory budget --run runs/<run-id> run --usd 10.0
swarmory seat add --run runs/<run-id> wren --harness codex --model gpt-6-astra
swarmory seat restart --run runs/<run-id> wren
swarmory seat remove --run runs/<run-id> wren
swarmory stop --run runs/<run-id>

# Inspect and apply landed git commits back to your repo
swarmory diff runs/<run-id> --stat
swarmory apply runs/<run-id> --to ./my-repo [--check]

# Research and replay tools
swarmory why runs/<run-id> <seat>                       # causal inbox + refusals
swarmory fork runs/<run-id> <seq> --out ./forked        # deterministic fork at event #seq
swarmory compare runs/<run-a> runs/<run-b>              # equal-budget comparison
swarmory export runs/<run-id> --out ./out --format bundle|trajectories
```

### MCP Server (`swarmory mcp`)

Register with Claude Code (`claude mcp add swarmory -- swarmory mcp`) or any MCP client (`{"command": "swarmory", "args": ["mcp"]}`). Exposes 14 tools (never returns secret tokens): `swarmory_try`, `swarmory_launch`, `swarmory_runs`, `swarmory_status`, `swarmory_inspect`, `swarmory_steer`, `swarmory_budget`, `swarmory_seat`, `swarmory_stop`, `swarmory_diff`, `swarmory_apply`, `swarmory_why`, `swarmory_fork`, `swarmory_compare`.

---

## 5. Built-in Kits & Extensions

### Preset Kits (`swarmory/kits/*.toml`)
- `team` (default): `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall`.
- `chat`: `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` (no git repo).
- `eval`: `git_repo`, `judge` (`holdout_k = 3`), `embargo`, `strict_budget = true`.
- `blind`: sets `[proxy_policy] blind = true` (compose via `--kit eval,blind` or `kits = ["eval", "blind"]`).

### Built-in Extensions (`swarmory/extensions/`)
| Name | Role & defaults |
| --- | --- |
| `channels` | Public channels, private DMs (`--to <seat>` without `--channel`), threads (`--on <seq>`), `@mention` wakeups. |
| `issues` | Shared issue board (`lease_seconds = 300`), `needs` dependencies, atomic `issues.claim_next`. |
| `git_repo` | Bare `store.git`, per-seat push refs (`refs/seats/<seat>/head`), bare `git.land` merge queue onto `main`. |
| `review` | Peer review (`review.ask`, `review.approve`); set `require_review = true` to gate `git.land`. |
| `jobs` | Async commit-pinned Harbor or command jobs (`max_concurrent_swarm = 8`, `max_concurrent_per_seat = 4`). |
| `judge` | Sandboxed target grading, frozen-file checks, beat-to-land merges, sealed holdout evaluation. |
| `embargo` | Keeps separate teams isolated in their own chat and git branch; set `share_every = N` and `share_only = [...]` to share chosen events on a schedule. |
| `wake` | Wakeup cadence (`settle = 0`). |
| `stagger` | Startup wave ramp-up (`batch_size = 10`, `max_wait_seconds = 30`, auto-dormant when `N <= batch_size`). |
| `winddown` | Wrap-up notices near wall time (`60s`), tick (`2`), or budget (`0.9`) limits. |
| `stall` | Flags silent or crashed seats (`heartbeat_timeout = 120`, `activity_timeout_ticks = 10`). |
| `pages` | Opt-in agent-owned HTML/Markdown review pages (`pages.publish` inline or from `git_repo`) rendered in a sandboxed iframe in `swarmory view`. |
| `compute` | Opt-in direct hardware resizes (`compute.resize` for `cpu`, `memory`, `gpu`) within run ceilings (`max_cpu`, `max_memory`, `allow_gpu`, `allowed_gpus`). |

---

## 6. Writing Custom Extensions & Building Other Swarm Setups

Drop a Python file next to `design.toml` and load it with `use = "./my_ext.py:MyExtension"`. Swarmory automatically documents its `actions` in every agent's `/guide`, uploads it to Modal, AST-hashes it into the run ID (`cid`), and renders a live panel for `snapshot()` in `swarmory view`.

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need:
- `actions`: dict of action names to FieldSpecs (`("str", max_bytes)`, `("int", lo, hi)`, `("float", lo, hi)`, `("bool",)`, `("enum", (...))`, `("seat",)`, `("opt", spec)`, `("list", spec, max_len)`).
- `validate(act, view) -> Refusal | None`: approve or refuse any action before commit (including actions from other Extensions).
- `on_event(ev)`: pure deterministic state fold (runs live and during replay; never do I/O).
- `emit(ev, view) -> list[EmittedEvent]`: append depth-1 derived events.
- `route(ev, view) -> RouteDirective | None`: custom visibility topologies (`topics`, `wake_seats`, `suppress_wake`).
- `wake(seat, pending_count, view) -> int | None`: delay or batch wakeups.
- `snapshot(params, view) -> dict`: read-only JSON for `swarmory read <name>` and `swarmory view`.
- Optional `ServiceExtension` async hooks (`on_start`, `on_stop`, `before_tick`, `routes`) for background workers or HTTP routes.

### Adapting Swarmory to Other Swarm Setups (see `docs/recipes.md`)
- **Pass any harness settings straight through `design.toml`:** Use `[seat.args] cli_args = [...]` for CLI flags (`--max-turns`, etc.), `[seat.setup]` to merge extra Claude Code `settings.json` / Codex `config.toml` / Agy settings, `resume = false` for fresh context per turn, or `cmd = [...]` for a custom agent script.
- **Separate teams + proof checker + periodic sharing (DeepMind Lean/quantum style):** Multi-group `embargo` with `share_every = 20` and `share_only = ["notebook.recorded"]` + a `ProofGateExtension` blocking `git.land` until a check passes.
- **Big swarms & equal-budget comparisons (Hugging Face Swarms style):** 20 to 250+ seats with `stagger` (`batch_size = 10`, `max_wait_seconds = 30`), `--upstream-proxy` for vLLM / open-weight models, `embargo` + `strict_budget = true` + `swarmory compare`, and `--record-llm` + `swarmory export --format trajectories`.
- **Chat & voting swarms (SwarmChat style):** `kit = "chat"` (channels, private DMs, threads, `$0` idle sleep, no git repo) + a 30-line `VotesExtension` for reactions/voting.
- **Custom topologies & roles:** Override `route()` for trees, rings, or manager-only relays; set `actions = [...]`, `[seat.resources]` (`cpu`, `memory`, `gpu`), and `private_prompt = "..."` per `[[seat]]`.
- **Proxied external credentials:** Add `[[proxy_service]]` blocks in `design.toml` to expose external HTTP APIs or MCP servers at `$SWARMORY_PROXY_URL/svc/<name>` without placing raw secrets inside seat containers.

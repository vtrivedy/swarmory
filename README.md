# Swarmory (`0.5.0`)

Run teams of coding or research agents on one mission — from 2 agents on a laptop to 250+ agents on Modal — over one pure synchronous event-sourced core and an async Starlette shell.

## 60-Second Quickstart

```bash
# 1. Install dependencies (add `--extra modal` for Modal sandboxes)
uv sync

# 2. Run the zero-credential offline smoke suite (chat, team git.land, eval embargo + external extension)
uv run swarmory try

# 3. Launch a coding team on a folder, goal, or BRIEF.md (no judge or mission.toml required)
uv run swarmory run ./my-repo --team claude-code:claude-sonnet-4-6=3,codex:gpt-5.4-mini=3 \
  --kit team --goal "Implement streaming JSONL parser and unit tests" --budget 5.0 --seconds 300

# 4. Inspect, view, diff, and apply landed work
uv run swarmory status runs/<run-id>
uv run swarmory view runs/<run-id>            # add --ui ./custom.html to swap UI
uv run swarmory diff runs/<run-id> --stat
uv run swarmory apply runs/<run-id> --to .
```

## Architecture at a Glance

- **Tiny 5-file pure synchronous core (`swarmory/core/`, `<= 600` LOC, 0 semicolons):** knows nothing about git, grading, channels, issues, or HTTP.
  - `event_log.py` — Local NVMe SQLite WAL (`synchronous=NORMAL`, OS `flock`), idempotent `(by, kind, key)` events, `event_topics(topic, visible_seq, event_seq) WITHOUT ROWID` cursor index, atomic `sqlite3.Connection.backup()`, JSONL export/import.
  - `auth.py` — Session-fenced HMAC tokens (`seat.session.sig` with domain separation) and generic verb validation (`str`, `int`, `float`, `bool`, `enum`, `seat`, `opt`, `list<=256`, bounded `meta`).
  - `budgets.py` — `O(1)` incremental in-memory per-call holds (60 s TTL sweep) + durable `meter.charge` on `usd`, `tokens`, `unpriced` call tracking, and extension-registered numeric axes + outage pauses (`meter.pause`).
  - `extensions.py` — Exactly 2 protocols (`Extension` + optional `ServiceExtension`), depth-1 emit guard, `O(1)` SUTVA-scoped `RunView`, topic routing.
  - `runtime.py` — Serialized sync coordinator wired to the async Starlette server (`swarmory/server.py`) via a per-topic/per-seat `asyncio.Event` wakeup hub.
- **Memorable random seat names (`swarmory/config.py`):** `--team harness:model=N` assigns distinct memorable names shuffled per run from a 96-name pool (e.g. `ada`, `turing`, `hopper`, `noether`), while explicit `design.toml` seat names are preserved and reserved names (`all`, `channel`, `general`, `operator`, `sys`, etc.) are rejected.
- **11 `O(1)` built-in extensions (`swarmory/extensions/`):**
  - **Team coordination:** `channels` (threads, `@mentions`, optional `--channel` DMs, quiet non-waking `#general`), `issues` (300 s min-heap leases, atomic `claim_next`, `needs` DAG), `git_repo` (bare `store.git`, static `seed.bundle`, 1 mutable ref/seat `refs/seats/<seat>/head`, bare `git merge-tree --write-tree` `git.land` + optional sandboxed `verify_cmd`), `jobs` (commit-pinned Harbor / verification runner with sealed-task validation & concurrency caps), `review` (peer review gate on `git.land`), `stall`, `wake`, `stagger`, `winddown`.
  - **Benchmark & isolation:** `judge` (target grading + sealed holdout `k=3`, emits standard `judge.score`) and `embargo` (cross-group SUTVA wall + isolated per-group git views).
- **Zero-friction external extensions (`use = "./my_ext.py:MyExt"`):**
  ```python
  from swarmory.core import BaseExtension, EmittedEvent

  class Scorer(BaseExtension):
      name = "s3"
      group_scoped = True
      verbs = {"s3.answer": {"val": ("float", 0.0, 1.0)}}

      def __init__(self, target: float = 0.8):
          self.target, self.by_group = float(target), {}

      def on_event(self, ev):
          if ev.kind == "s3.score":
              self.by_group.setdefault(ev.group or "all", []).append(ev.body["score"])

      def emit(self, ev, view):
          if ev.kind == "a.s3.answer":
              s = round(1.0 - abs(ev.body["val"] - self.target), 4)
              return [EmittedEvent(kind="s3.score", body={"seat": ev.by, "score": s}, group=ev.group)]
          return []
  ```
  Reference it in `design.toml` as `[[extension]]` with `use = "./s3_scorer.py:Scorer"` — loaded relative to `design.toml` via `swarmory/registry.py` and AST-hashed into the run's `cid`.

## Kits (`kits/`)

| Kit | Purpose | Active Extensions |
| --- | --- | --- |
| `kits/team.toml` | Coding teams (2–250+ seats, no judge required) | `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall` |
| `kits/chat.toml` | Non-coding teams (no `store.git`, no `mission.toml`) | `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` |
| `kits/eval.toml` | Controlled A/B benchmarks & sealed holdout | `git_repo`, `judge`, `embargo` (`strict_budget = true`, optional `blind` `proxy_policy`) |

## Harnesses & Transparent LLM Proxy

- **Harnesses (`swarmory/harnesses/`):** `claude-code`, `codex`, `agy`, and deterministic `mock` behind a clean `Harness` protocol (`setup`, `env`, `cmd`, `parse`, `terminal_error`, `used_tokens`, `inbox`).
- **Minimal-mutation async proxy (`swarmory/proxy/`):** Starlette + `httpx.AsyncClient` (`http2=False`), zero field whitelists, zero default tool-stripping, declarative 8-key `proxy_policy`, native `anthropic`/`openai`/`gemini` routes + `--upstream-proxy` override for self-hosted/OpenAI-compatible routers (LiteLLM, vLLM, OpenRouter), single-source async LiteLLM pricing (`usage.py` + compact `FALLBACK_PRICES`, tracking `unpriced` calls without fabricating dollars), incremental SSE/JSON usage extraction, Volume-free single-flight OAuth (`<= 10` seats), and opt-in `--record-llm`.

```bash
# Route any OpenAI-compatible upstream (vLLM / LiteLLM / OpenRouter) transparently
uv run swarmory run --team codex:openai/Qwen3-Coder-30B=8 --kit team \
  --upstream-proxy http://127.0.0.1:8000/v1 --goal "Refactor parser"
```

## 1-App / 2-Function Modal Deployment (`swarmory/sandboxes/modal.py`)

Launch directly with `uv run swarmory run [path] --sandbox modal ...` (add `--subscription` for `<= 10` OAuth seats). One Modal App deploys two strictly disjoint `@app.asgi_app` functions:
1. **`proxy`** — Autoscaling, **Volume-free**, holds **LLM API keys + `gw_auth` only** (zero `SWARMORY_SECRET`, zero `MODAL_TOKEN_*`).
2. **`server`** — `max_containers=1`, local NVMe SQLite WAL (`events.sqlite` + `traces.sqlite` FTS5) with periodic atomic `sqlite3.Connection.backup()` to Modal Volume, holds **`SWARMORY_SECRET` + `MODAL_TOKEN_*` + `gw_auth` only** (zero LLM keys).
3. **Ephemeral NVMe seat sandboxes** — Zero Modal Secrets, zero RW Volume mounts, `outbound_domain_allowlist` restricted to `proxy` and `server`, running stdlib-only `swarmory` agent CLI (`act`, `read`, `git-credential`, `inbox --hook`). Candidate grading runs with `block_network=True` and `setpriv --reuid=65534`.

## CLI & MCP Reference (`swarmory/cli.py`, `swarmory/mcp.py`)

- **Run & Operate:** `run` (`--budget <usd|none>`, `--keep-agent-docs`), `status`, `view [--ui <html_path>]`, `mcp` (stdlib stdio JSON-RPC 2.0 server), `steer`, `stop`, `seat {add,remove,restart}`, `budget`, `diff`, `apply`
- **Inspect & Research:** `try`, `export --format bundle|trajectories`, `why`, `fork`, `compare`
- **Agent-side (stdlib-only):** `act`, `read <ext|brief>`, `git-credential`, `inbox [--hook]`

See [docs/DESIGN.md](docs/DESIGN.md) and the interactive diagram in [docs/ARCHITECTURE.html](docs/ARCHITECTURE.html) for full contracts.

# Swarmory (`0.5.0`) — Canonical Architecture & Contracts

This document specifies the implemented Swarmory architecture (`swarmory`, package version `0.5.0`).

## 1. Design Principles

1. **One uniform path from 2 to 250+ agents:** No dual-mode credit leases, no group-commit writer threads, no speculative merge-bisect state machines, and no split Modal apps.
2. **Pure synchronous core + async Starlette shell:** `swarmory/core/` (no imports of `git`, `judge`, `starlette`, `uvicorn`, `httpx`, `launcher`, or `pricing`) guarantees deterministic replay and eliminates async TOCTOU bugs; `swarmory/server.py` serves hundreds of concurrent `/deliver` long-polls via an `asyncio.Event` hub without thread explosion.
3. **Two extension protocols + external loading:** All coordination, git hosting, grading, and isolation live outside core behind `Extension` and optional `ServiceExtension`, with AST-hashed external `./my_ext.py:Ext` loading resolved relative to `design.toml`.
4. **Minimal-mutation pass-through LLM proxy:** Zero field whitelists and zero default tool stripping. Declarative `proxy_policy` mutates requests only when explicitly configured. Single-source async LiteLLM pricing with explicit `unpriced` call tracking (never fabricating dollars).
5. **Strict secret & team isolation:** Separate VM boundaries on Modal (`proxy` vs `server` vs ephemeral agents vs network-blocked candidates), seed repo secret stripping (`.env*`, `*.pem`, `*.key`, out-of-tree symlinks, target `AGENTS.md`/`CLAUDE.md`/`GEMINI.md`), and structural per-team isolation under `isolate`.

---

## 2. Core Modules (`swarmory/core/`)

| File | Responsibility |
| --- | --- |
| `__init__.py` | Re-exports public core symbols. |
| `event_log.py` | Local SQLite WAL (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `temp_store=MEMORY`), `RLock`, OS `fcntl.flock` on `server.lock`. Stores `events(seq, ts, tick, by, kind, key, on_seq, to_agent, team, body_json, meta_json, payload_hash)` with `UNIQUE(by, kind, key)` (`KeyMismatch` on payload hash conflict) and `event_topics(topic, team_seq, event_seq) WITHOUT ROWID`. Provides atomic `backup_to()` via `sqlite3.Connection.backup()` + `os.replace`, and `export_jsonl()` / `import_jsonl()`. |
| `auth.py` | Session-fenced HMAC-SHA256 tokens (`agent.session.sig` with domain `"agent"` or `"proxy"`), strict `AGENT_NAME_RE` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z`, no `..`), and generic action schema validation (`str`, `int`, `float`, `bool`, `enum`, `agent`, `opt`, `list<=256`, bounded `meta <= 2048 B`). Reserves only `sys.`, `budget.`, `op.`. |
| `budgets.py` | Constant-time incremental in-memory per-call holds (`300 s` TTL sweep), durable `budget.charge` on `usd`, `tokens`, and extension-registered numeric axes (`register_axis`, `check`, `charge`), and outage pauses (`budget.pause`). Hierarchy scopes: `run`, `team/<t>`, `agent/<a>`. |
| `extensions.py` | Protocols `Extension`, `ServiceExtension`, convenience `BaseExtension`, dataclasses `Act`, `RouteDirective`, `EmittedEvent`, team-isolation-enforced `RunView`, and `ExtensionHost` (dependency validation, deterministic refusal sorting, topic routing including cross-team global `op.steer`, depth-1 emit validation, wake composition). |
| `runtime.py` | Pure sync `Runtime` with constructor-injected `config` & `secrets`. Implements `append` (depth-1 emit guard), `act`, `deliver` (topic cursor, `budget_spent` detection + wakeup on `op.budget`, strips `meta`, opt-in `record_deliveries`), in-memory `heartbeat`, `turn_end`, `op` (`steer`, `stop`, `add`, `remove`, `restart`, `budget`), `internal_{boot,hold,charge,pause}`, `charge_axis`, `maybe_advance` (lockstep `before_tick`), `end`, `backup_to`, and post-commit wakeup callback `on_commit(events, wake_topics, wake_agents)`. |

### Extension Protocols

```python
class Extension(Protocol):
    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    team_scoped: bool           # Internal fold partitioned by ev.team (team isolation)

    def on_event(self, ev: Event) -> None: ...
    def validate(self, act: Act, view: RunView) -> Refusal | None: ...
    def route(self, ev: Event, view: RunView) -> RouteDirective | None: ...
    def wake(self, agent: str, pending_count: int, view: RunView) -> int | None: ...
    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]: ...
    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]: ...

class ServiceExtension(Protocol):
    async def on_start(self, rt: ServerRuntime) -> None: ...
    async def on_stop(self, rt: ServerRuntime, reason: str) -> None: ...
    def before_tick(self, rt: Runtime) -> bool: ...
    def routes(self, rt: ServerRuntime) -> list[Route]: ...
```

### Delivery Checkpoints & Team Isolation

- **Zero-row provenance:** `AgentClient` stamps `meta: {"seen_cursor": N, "turn": T}` onto `POST /act` and `POST /turn-end`. Core persists `meta` in SQLite and strips it before agent delivery (`to_dict(include_meta=False)`). `sys.deliver` rows are off by default (`record_deliveries=False`).
- **Team isolation under `isolate`:** `Runtime.act()` restricts `agents` and `audiences` passed to `parse_act()` strictly to the caller's team; `RunView` enforces `viewer_team` across `agents`, `teams`, `team()`, `remaining()`, `spent()`, `limit()`, and `ext_state()`; `GET /status` scopes agent responses to their own team and team spend; `git` exposes isolated bare `views/<team>.git` repos only when `isolate` is active.

---

## 3. Built-In Extensions (`swarmory/extensions/`)

All 13 built-in Extensions maintain incremental state in `on_event()` (zero full-log rescans):

- **`channels.py`** (`team_scoped=True`): channels, `thread_id`, `@mentions`, non-waking `#general` (`suppress_wake=True` unless `@mention`/`@all`), `woke_count`, bounded late-join history.
- **`issues.py`** (`team_scoped=True`): `open`, `claim`, `claim_next`, `release`, `comment`, `close`, `reopen`; `needs` DAG + tags; 300 s min-heap leases with branch-pruned DFS expiry and deterministic replay-consistent renewal on logged agent activity.
- **`git.py`** (`ServiceExtension`): shared bare `store.git`, static `GET /seed.bundle`, `gc.auto=0`, `gc.pruneExpire=never`, `receive.unpackLimit=1`, `pack.threads=1`, `asyncio.Semaphore(16)` on `git http-backend`, 1 mutable ref/agent (`refs/agents/<agent>/head`), immutable `git.push` records, pre-receive path/mode/collision guards via `swarmory/paths.py`, bare `git merge-tree --write-tree` + atomic `update-ref` `git.land` (plus optional off-lock sandboxed `verify_cmd`), mounts `/git/*` and `/seed.bundle`.
- **`jobs.py`** (`ServiceExtension`): async Harbor and command execution (`harbor_agent`, `max_concurrent_per_agent`) with per-agent and per-swarm (per-team under `isolate`) concurrency caps and replay non-re-execution.
- **`review.py`** (`team_scoped=True`): peer commit/branch reviews (`review.ask`, `review.submit`) gating `a.git.land` via `validate()` when `require_review=True` (blocks self-review and `request_changes`).
- **`pages.py`** (`team_scoped=True`): agent-owned HTML/Markdown review pages (`pages.publish`) rendered safely in `swarmory view`.
- **`compute.py`**: opt-in live hardware resizes (`compute.resize`, `max_resizes_per_agent`) within configured `cpu`, `memory`, and `gpu` ceilings.
- **`stall.py`**, **`wake.py`**, **`stagger.py`**, **`winddown.py`**: generic liveness (`stalled_agents`, `agent_idle_seconds`), targeted wakeups (`settle_ticks`, `cooldown_ticks`, `max_turns`, `wake_channels`), wave ramp-up, and wall-clock/budget wrap-up notices (`warn_seconds_left`, `budget_threshold`).
- **`judge.py`** (`ServiceExtension`, `needs=("git",)`): target grading worker via `swarmory/sandboxes/`, landing on beat via `git.advance_branch()`, lockstep `before_tick()`, optional hidden holdout (`holdout_runs = 3`) on `on_stop()`, emits `judge.score` and `judge.holdout`.
- **`isolate.py`**: cross-team routing wall (`share_every`, `always_shared`, `isolate.share`), contiguous per-team `team_seq` cursors, enables isolated `views/<team>.git`.

---

## 4. Async Server, Traces & Read-Only Web Viewer

- **`swarmory/server.py`:** Starlette shell wrapping `Runtime` with `WakeupHub` (`loop.call_soon_threadsafe` bridging sync commits to per-topic/per-agent `asyncio.Event`s), timer `step_tick()` loop (working identically locally and on Modal), periodic + async `op.stop` + shutdown `backup_to()`, `op_callback` (`AsyncLauncher.reconcile_op`), and routes:
  - Agent (`agent` token): `POST /act`, `GET /deliver?after=&limit=50&wait=25` (blocks cleanly on `budget_spent` until `op.budget`; skips waking on quiet `#general` posts), `POST /heartbeat`, `POST /turn-end`, `POST /traces/append`, `GET /guide`, `GET /brief.md`, `GET /state/overview`, `GET /state/{ext}`, `GET /status` (team-scoped under `isolate`), plus `ServiceExtension.routes()`.
  - Operator (`op` token): `POST /op`.
  - Viewer (`view` or `op` token, strictly read-only — writes return `403`, blocking git/SQLite calls offloaded via `asyncio.to_thread`): `GET /`, `GET /api/meta`, `GET /api/brief`, `GET /api/summary`, `GET /api/status`, `GET /api/events`, `GET /api/commits`, `GET /api/commit?sha=`, `GET /api/traces`, `GET /api/agent/{agent}/trace`, `GET /api/state/overview`, `GET /api/state/{ext}`.
  - Internal (`proxy_auth` only): `GET|POST /internal/boot`, `POST /internal/hold`, `POST /internal/charge`, `POST /internal/pause`.
- **`swarmory/traces.py`:** Local JSONL + SQLite full-text trace store (`traces.sqlite`) with in-memory `(count, bytes)` per-agent quota cache, true `read_only=True` mode for offline viewers (zero disk mutation on read-only directories), strict `ERR_FILE_RE` + `is_relative_to()` path-traversal guard, cross-agent `search(q, agent, kind, limit)`, chronological `agent_trace()`, and `export_trajectories()`.
- **`swarmory/reader.py` & `swarmory/viewer/`:** Single unified read-only SQLite event reader & offline state folder shared by `cli.py`, `viewer/server.py`, `tools/explain.py`, and `tools/compare.py` (folding `judge` lands, `unpriced` counts, and lease expirations); 2.5 s TTL cached `ViewerState` (live or offline run directory, with `--ui <html_path>` override) and a zero-build single-file `view.html` featuring activity & communication heatmaps, public vs. private DM separation, time-travel replay, per-agent Did/Saw/Session Trace views, commit diff drawer, full-text trace search, and auto-rendered custom extension panels.

---

## 5. Minimal-Mutation LLM Proxy (`swarmory/proxy/`)

- **Zero field whitelists & zero default tool-stripping.** Only minimal protocol fixes run unconditionally: `stream_options.include_usage=True` on streaming `chat/completions`, `store=False` on Codex OAuth backend, stripping client auth headers and Gemini `?key=`, and stripping `content-encoding`/`content-length` on `aiter_bytes()` relay.
- **Canonical 8-key `proxy_policy`** (shared between `config.py:load_proxy_policy()` and `proxy/server.py`): `strip_tool_prefixes`, `strip_gemini_tool_keys`, `allowed_anthropic_betas`, `strip_betas`, `strip_fields`, `strip_headers`, `force_store_false`, `no_hosted_tools` (preset expansion).
- **Auth before signing:** `POST /internal/hold` verifies the client's `proxy` token *before* any OAuth refresh or upstream signing; post-hold errors cleanly release the hold.
- **Single-source async LiteLLM pricing & streaming accounting:** Non-blocking async LiteLLM pricing refresh (`usage.py` via `httpx.AsyncClient` + `SWARMORY_PRICING_URL` override + compact `FALLBACK_PRICES`), tracking `usd: None, unpriced: True` for unknown models without fabricating spend. Incremental `UsageExtractor` parses Anthropic split `message_start`+`message_delta` (5m/1h cache + `web_search`), OpenAI/compat, and Gemini (`?alt=sse` + JSON streams), committing via `asyncio.shield(post_charge)` before downstream EOF.
- **Routes & OAuth:** Native `anthropic`, `openai` (with keyless or `SWARMORY_UPSTREAM_PROXY_KEY` `--upstream-proxy` override for vLLM/LiteLLM/OpenRouter), and `gemini` (`GEMINI_API_KEY` or `GOOGLE_API_KEY`). Single-flight `asyncio.Lock` OAuth refresh strictly scoped to `<= 10` agents with `0600` local/container-`/tmp` persistence (Volume-free) and `~/.codex/auth.json` fallback.

---

## 6. Harnesses, Sandboxes, Launcher, CLI & MCP

- **`swarmory/config.py`, `swarmory/harnesses/`, `worker.py`, `client.py`:** Memorable shuffled agent names (`NAMES` 96-name pool, reserved-name enforcement); `claude-code`, `codex`, `agy`, `mock` harnesses; stdlib-only `AgentClient` (`fcntl.flock` + atomic `os.replace` cursor) and stdlib-only agent CLI (`act`, `read <ext|overview>`, `git-credential`, `inbox --hook`); `AgentWorker` runs git-free unless `SWARMORY_HAS_GIT=1`, sleeps at `$0` on self-authored or non-waking events, streams normalized `harness.parse()` JSONL traces live every 2 s, uploads `.err` tails on failure, and preserves sessions across transient `429`/`5xx`/quota outages.
- **`swarmory/sandboxes/`, `launcher.py`, `selftest.py`:** `LocalSandbox` + 1-App/2-Function `ModalSandbox` + `run_modal_swarm()` (`proxy` Volume-free w/ LLM keys only; `server` `max_containers=1` w/ local SQLite + Volume backup & zero LLM keys; ephemeral agent containers; `block_network=True` + `setpriv --reuid=65534` candidates). `preflight(..., verify_keys=True)` validates sandbox, agents, harnesses, routes, credentials, and OAuth `<= 10` agent / `max_containers=1` limits in < 2 s; `AsyncLauncher` supervises wave startup, heartbeats, live `reconcile_op()`, and 0-leak teardown; `selftest.py` powers zero-credential `swarmory check`.
- **`swarmory/cli.py`, `swarmory/mcp.py`, `swarmory/tools/`:** Quiet CLI (`run`, `status`, `view [--ui]`, `mcp`, `steer`, `stop`, `agent`, `budget`, `diff`, `apply`, `export`, `explain`, `fork`, `compare`, `check`, plus stdlib agent `act`, `read`, `git-credential`, `inbox`), stdlib JSON-RPC 2.0 MCP server (`version 0.5.0`) with deterministic child subprocess reaping on EOF/exit/signals, and offline research tools (`explain.py`, `fork.py`, `compare.py`).

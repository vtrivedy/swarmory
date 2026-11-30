# Swarmory v4 (`0.5.0`) — Canonical Architecture & Contracts

This document specifies the implemented Swarmory v4 architecture (`swarmory-v4`, package version `0.5.0`).

## 1. Design Principles

1. **One uniform path from 2 to 250+ agents:** No dual-mode credit leases, no group-commit writer threads, no speculative merge-bisect state machines, and no split Modal apps.
2. **Pure synchronous 5-file core + async Starlette shell:** `swarmory/core/` (`<= 600` LOC, `0` semicolons, `0` imports of `git`, `judge`, `starlette`, `uvicorn`, `httpx`, `launcher`, or `pricing`) guarantees deterministic replay and eliminates async TOCTOU bugs; `swarmory/server.py` serves hundreds of concurrent `/deliver` long-polls via an `asyncio.Event` hub without thread explosion.
3. **Two extension protocols + external loading:** All coordination, git hosting, grading, and isolation live outside core behind `Extension` and optional `ServiceExtension`, with AST-hashed external `./my_ext.py:Ext` loading resolved relative to `design.toml`.
4. **Minimal-mutation pass-through LLM proxy:** Zero field whitelists and zero default tool stripping. Declarative `proxy_policy` mutates requests only when explicitly configured. Single-source async LiteLLM pricing with explicit `unpriced` call tracking (never fabricating dollars).
5. **Strict secret & SUTVA isolation:** Separate VM boundaries on Modal (`proxy` vs `server` vs ephemeral seats vs network-blocked candidates), S10 seed repo stripping (`.env*`, `*.pem`, `*.key`, out-of-tree symlinks, target `AGENTS.md`/`CLAUDE.md`/`GEMINI.md`), and structural per-group isolation under `embargo`.

---

## 2. Core Modules (`swarmory/core/`, `<= 600` LOC)

| File | LOC | Responsibility |
| --- | ---: | --- |
| `__init__.py` | 6 | Re-exports public core symbols. |
| `event_log.py` | 105 | Local NVMe SQLite WAL (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `temp_store=MEMORY`), `RLock`, OS `fcntl.flock` on `server.lock`. Stores `events(seq, ts, tick, by, kind, key, on_seq, to_seat, group_name, body_json, meta_json, payload_hash)` with `UNIQUE(by, kind, key)` (`KeyMismatch` on payload hash conflict) and `event_topics(topic, visible_seq, event_seq) WITHOUT ROWID`. Provides atomic `backup_to()` via `sqlite3.Connection.backup()` + `os.replace`, and `export_jsonl()` / `import_jsonl()`. |
| `auth.py` | 59 | Session-fenced HMAC-SHA256 tokens (`seat.session.sig` with domain `"seat"` or `"proxy"`), strict `SEAT_NAME_RE` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z`, no `..`), and generic action schema validation (`str`, `int`, `float`, `bool`, `enum`, `seat`, `opt`, `list<=256`, bounded `meta <= 2048 B`). Reserves only `sys.`, `meter.`, `op.`. |
| `budgets.py` | 78 | `O(1)` incremental in-memory per-call holds (`60 s` TTL sweep, `held_by_node`, `inflight_by_seat`), durable `meter.charge` on `usd`, `tokens`, and extension-registered numeric axes (`register_axis`, `check`, `charge`), and outage pauses (`meter.pause`). Hierarchy nodes: `run`, `group/<g>`, `seat/<s>`. |
| `extensions.py` | 146 | Protocols `Extension`, `ServiceExtension`, convenience `BaseExtension`, dataclasses `Act`, `RouteDirective`, `EmittedEvent`, SUTVA-enforced `O(1)` `RunView`, and `ExtensionHost` (dependency validation, deterministic refusal sorting, topic routing including cross-group global `op.steer`, depth-1 emit validation, wake composition). |
| `runtime.py` | 203 | Pure sync `Runtime` with constructor-injected `config` & `secrets`. Implements `append` (depth-1 emit guard), `act`, `deliver` (`O(1)` topic cursor, `budget_spent` detection + wakeup on `op.budget`, strips `meta`, opt-in `record_deliveries`), in-memory `heartbeat`, `turn_end`, `op` (`steer`, `stop`, `add`, `remove`, `restart`, `budget`), `internal_{boot,hold,charge,pause}`, `charge_axis`, `maybe_advance` (lockstep `before_tick`), `end`, `backup_to`, and post-commit wakeup callback `on_commit(events, wake_topics, wake_seats)`. |

### Extension Protocols

```python
class Extension(Protocol):
    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    group_scoped: bool          # Internal fold partitioned by ev.group (SUTVA-safe)
    seat_routing: bool          # Opt-in per-seat visibility

    def on_event(self, ev: Event) -> None: ...
    def validate(self, act: Act, view: RunView) -> Refusal | None: ...
    def route(self, ev: Event, view: RunView) -> RouteDirective | None: ...
    def wake(self, seat: str, pending_count: int, view: RunView) -> int | None: ...
    def emit(self, ev: Event, view: RunView) -> list[EmittedEvent]: ...
    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]: ...

class ServiceExtension(Protocol):
    async def on_start(self, rt: ServerRuntime) -> None: ...
    async def on_stop(self, rt: ServerRuntime, why: str) -> None: ...
    def before_tick(self, rt: Runtime) -> bool: ...
    def routes(self, rt: ServerRuntime) -> list[Route]: ...
```

### Causal Watermarks & SUTVA Isolation

- **Zero-row causal provenance:** `SeatClient` stamps `meta: {"seen_cursor": N, "turn": T}` onto `POST /act` and `POST /turn-end`. Core persists `meta` in SQLite and strips it before agent delivery (`to_dict(include_meta=False)`). `sys.deliver` rows are off by default (`record_deliveries=False`).
- **SUTVA under `embargo`:** `Runtime.act()` restricts `seats` and `audiences` passed to `parse_act()` strictly to the caller's group; `RunView` enforces `viewer_group` across `seats`, `groups`, `group()`, `remaining()`, `spent()`, `limit()`, and `ext_state()`; `GET /status` scopes seat responses to their own group and group spend; `git_repo` exposes isolated bare `views/<group>.git` repos only when `embargo` is active.

---

## 3. Built-In Extensions (`swarmory/extensions/`)

All 11 built-ins maintain `O(1)` incremental state in `on_event()` (zero full-log rescans):

- **`channels.py`** (`group_scoped=True`): channels, `thread_id`, `@mentions`, non-waking `#general` (`suppress_wake=True` unless `@mention`/`@all`), `woke_count`, bounded late-join history.
- **`issues.py`** (`group_scoped=True`): `open`, `claim`, `claim_next`, `release`, `comment`, `close`, `reopen`; `needs` DAG + tags; 300 s min-heap leases with branch-pruned DFS expiry and deterministic replay-consistent renewal on logged seat activity.
- **`git_repo.py`** (`ServiceExtension`): shared bare `store.git`, static `GET /seed.bundle`, `gc.auto=0`, `gc.pruneExpire=never`, `receive.unpackLimit=1`, `pack.threads=1`, `asyncio.Semaphore(16)` on `git http-backend`, 1 mutable ref/seat (`refs/seats/<seat>/head`), immutable `git.push` records, pre-receive path/mode/collision guards via `swarmory/paths.py`, bare `git merge-tree --write-tree` + CAS `update-ref` `git.land` (plus optional off-lock sandboxed `verify_cmd`), mounts `/git/*`, `/seed.bundle`, `/internal/push`.
- **`jobs.py`** (`ServiceExtension`): async command execution with per-seat and per-swarm (per-group under `embargo`) concurrency caps and replay non-re-execution.
- **`review.py`** (`group_scoped=True`): peer commit/branch reviews gating `a.git.land` via `validate()` when `require_review=True` (blocks self-review and `request_changes`).
- **`stall.py`**, **`wake.py`**, **`stagger.py`**, **`winddown.py`**: generic liveness, targeted wakeups, wave ramp-up, and wall-clock/90%-budget wrap-up notices (zero `judge` coupling).
- **`judge.py`** (`ServiceExtension`, `needs=("git_repo",)`): target grading worker via `swarmory/sandboxes/`, landing on beat via `git_repo.advance_branch()`, lockstep `before_tick()`, optional sealed holdout `k=3` on `on_stop()`, emits standard `judge.score`.
- **`embargo.py`**: cross-group SUTVA routing wall, contiguous per-group visible display IDs, enables isolated `views/<group>.git`.

---

## 4. Async Server, Traces & Read-Only Web Viewer

- **`swarmory/server.py`:** Starlette shell wrapping `Runtime` with `WakeupHub` (`loop.call_soon_threadsafe` bridging sync commits to per-topic/per-seat `asyncio.Event`s), wall-clock `step_tick()` loop (working identically locally and on Modal), periodic + async `op.stop` + shutdown `backup_to()`, `op_callback` (`AsyncLauncher.reconcile_op`), and routes:
  - Agent (`seat` token): `POST /act`, `GET /deliver?after=&limit=50&wait=25` (blocks cleanly on `budget_spent` until `op.budget`; skips waking on quiet `#general` posts), `POST /heartbeat`, `POST /turn-end`, `POST /traces/append`, `GET /guide`, `GET /brief.md`, `GET /view/brief`, `GET /view/{ext}`, `GET /status` (group-scoped under `embargo`), plus `ServiceExtension.routes()`.
  - Operator (`op` token): `POST /op`.
  - Viewer (`view` or `op` token, strictly read-only — writes return `403`, blocking git/SQLite calls offloaded via `asyncio.to_thread`): `GET /`, `GET /api/meta`, `GET /api/brief`, `GET /api/summary`, `GET /api/status`, `GET /api/events`, `GET /api/commits`, `GET /api/commit?sha=`, `GET /api/traces`, `GET /api/agent/{seat}/trace`, `GET /api/view/brief`, `GET /api/view/{ext}`.
  - Internal (`gw_auth` only): `GET|POST /internal/boot`, `POST /internal/hold`, `POST /internal/charge`, `POST /internal/pause`.
- **`swarmory/traces.py`:** Local NVMe JSONL + SQLite FTS5 (`traces.sqlite`) with `O(1)` in-memory `(count, bytes)` per-seat quota cache, true `read_only=True` mode for offline viewers (zero disk mutation on read-only directories), strict `ERR_FILE_RE` + `is_relative_to()` path-traversal guard, cross-seat `search(q, seat, kind, limit)`, chronological `seat_trace()`, and `export_trajectories()`.
- **`swarmory/reader.py` & `swarmory/viewer/`:** Single unified read-only SQLite event reader & offline state folder shared by `cli.py`, `viewer/server.py`, `tools/why.py`, and `tools/compare.py` (folding `judge` lands, `unpriced` counts, and lease expirations); 2.5 s TTL cached `ViewerState` (live or offline run directory, with `--ui <html_path>` override) and a zero-build single-file `view.html` featuring patterns & communication heatmaps, public vs. private DM separation, time-travel replay, per-agent Did/Saw/Session Trace views, commit diff drawer, FTS5 search, and auto-rendered custom extension panels.

---

## 5. Minimal-Mutation LLM Proxy (`swarmory/proxy/`)

- **Zero field whitelists & zero default tool-stripping.** Only minimal protocol fixes run unconditionally: `stream_options.include_usage=True` on streaming `chat/completions`, `store=False` on Codex OAuth backend, stripping client auth headers and Gemini `?key=`, and stripping `content-encoding`/`content-length` on `aiter_bytes()` relay.
- **Canonical 8-key `proxy_policy`** (shared between `config.py:load_proxy_policy()` and `proxy/server.py`): `strip_tool_prefixes`, `strip_gemini_tool_keys`, `allowed_anthropic_betas`, `strip_betas`, `strip_fields`, `strip_headers`, `force_store_false`, `blind` (preset expansion).
- **Auth before signing:** `POST /internal/hold` verifies the client's `proxy` token *before* any OAuth refresh or upstream signing; post-hold errors cleanly release the hold.
- **Single-source async LiteLLM pricing & streaming accounting:** Non-blocking async LiteLLM pricing refresh (`usage.py` via `httpx.AsyncClient` + `SWARMORY_PROXY_PRICES` override + compact `FALLBACK_PRICES`), tracking `usd: None, unpriced: True` for unknown models without fabricating spend. Incremental `UsageExtractor` (O(single-event) RAM) parses Anthropic split `message_start`+`message_delta` (5m/1h cache + `web_search`), OpenAI/compat, and Gemini (`?alt=sse` + JSON streams), committing via `asyncio.shield(post_charge)` before downstream EOF.
- **Routes & OAuth:** Native `anthropic`, `openai` (with keyless or `SWARMORY_UPSTREAM_PROXY_KEY` `--upstream-proxy` override for vLLM/LiteLLM/OpenRouter), and `gemini` (`GEMINI_API_KEY` or `GOOGLE_API_KEY`). Single-flight `asyncio.Lock` OAuth refresh strictly scoped to `<= 10` seats with `0600` local/container-`/tmp` persistence (Volume-free) and `~/.codex/auth.json` fallback.

---

## 6. Harnesses, Sandboxes, Launcher, CLI & MCP

- **`swarmory/config.py`, `swarmory/harnesses/`, `worker.py`, `client.py`:** Memorable shuffled seat names (`NAMES` 96-name pool, reserved-name enforcement); `claude-code`, `codex`, `agy`, `mock` harnesses; stdlib-only `SeatClient` (`fcntl.flock` + atomic `os.replace` cursor) and stdlib-only agent CLI (`act`, `read <ext|brief>`, `git-credential`, `inbox --hook`); `SeatWorker` runs git-free unless `SWARMORY_HAS_GIT=1`, sleeps at `$0` on self-authored or non-waking events, streams normalized `harness.parse()` JSONL traces live every 2 s, uploads `.err` tails on failure, and preserves sessions across transient `429`/`5xx`/quota outages.
- **`swarmory/sandboxes/`, `launcher.py`, `selftest.py`:** `LocalSandbox` + 1-App/2-Function `ModalSandbox` + `run_modal_swarm()` (`proxy` Volume-free w/ LLM keys only; `server` `max_containers=1` w/ NVMe SQLite WAL + Volume backup & zero LLM keys; ephemeral NVMe seats; `block_network=True` + `setpriv --reuid=65534` candidates). `preflight(..., verify_keys=True)` validates sandbox, seats, harnesses, routes, credentials, and OAuth `<= 10` seat / `max_containers=1` limits in < 2 s; `AsyncLauncher` supervises wave startup, heartbeats, live `reconcile_op()`, and 0-leak teardown; `selftest.py` powers zero-credential `swarmory try`.
- **`swarmory/cli.py`, `swarmory/mcp.py`, `swarmory/tools/`:** Quiet CLI (`run`, `status`, `view [--ui]`, `mcp`, `steer`, `stop`, `seat`, `budget`, `diff`, `apply`, `export`, `why`, `fork`, `compare`, `try`, plus stdlib agent `act`, `read`, `git-credential`, `inbox`), stdlib JSON-RPC 2.0 MCP server (`version 0.5.0`) with deterministic child subprocess reaping on EOF/exit/signals, and offline research tools (`why.py`, `fork.py`, `compare.py`).

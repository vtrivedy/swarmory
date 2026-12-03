# Swarmory (`0.5.0`) architecture and contracts

This document specifies the implemented Swarmory architecture (`swarmory`, package version `0.5.0`).

## 1. Design principles

1. **One uniform path for 2 to 250+ agents.** Swarmory uses no dual-mode credit leases, no group-commit writer threads, and no split Modal apps.
2. **Pure synchronous core with an async Starlette shell.** `swarmory/core/` imports zero `git`, `harbor`, `verify`, `starlette`, `uvicorn`, `httpx`, `launcher`, or `pricing` modules, keeping replay deterministic and eliminating async race conditions. `swarmory/server.py` serves hundreds of concurrent `/deliver` long-polls through an `asyncio.Event` hub without spawning a thread per client.
3. **Two extension protocols and external file loading.** Coordination, git hosting, Harbor verification, Review Interfaces, Fork-and-Flush, and isolation live outside core behind `Extension` and optional `ServiceExtension`, with AST-hashed external `./my_ext.py:Ext` loading resolved relative to `swarmory.toml`.
4. **Harbor execution and verification with zero-Docker local fallback.** `HarborSandbox` wraps Harbor's `EnvironmentFactory` across all 38 registered backends (`docker`, `modal`, `daytona`, `e2b`, `podman`, `gke`, `ec2`, and others) while `LocalSandbox` runs OS subprocesses with zero Docker calls. `swarmory/verifier.py` runs deterministic delta-synced verification through `harbor.verifier.Verifier` (plus `verify_cmd` for non-Harbor commands).
5. **Minimal-mutation pass-through LLM proxy.** There are zero field whitelists and zero default tool stripping. Declarative `proxy_policy` mutates requests only when configured. Single-source async LiteLLM pricing tracks `unpriced` calls explicitly without fabricating dollars.
6. **Strict secret and team isolation.** Agent containers hold zero LLM keys and zero cloud secrets. On Modal, `proxy` (Volume-free, LLM and `proxy_service` keys only) and `server` (`max_containers=1`, Volume-backed, zero LLM keys) run in separate ASGI functions. Seed staging strips `.env*`, `*.pem`, `*.key`, and out-of-tree symlinks, and `isolate` enforces structural per-team separation.

## 2. Core modules (`swarmory/core/`)

| File | Responsibility |
| --- | --- |
| `__init__.py` | Re-exports public core symbols. |
| `event_log.py` | Local SQLite WAL (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `temp_store=MEMORY`), `RLock`, and OS `fcntl.flock` on `server.lock`. Stores `events(seq, ts, tick, by, kind, key, on_seq, to_agent, team, body_json, meta_json, payload_hash)` with `UNIQUE(by, kind, key)` (`KeyMismatch` on payload hash conflict) and `event_topics(topic, team_seq, event_seq) WITHOUT ROWID`. Provides atomic `backup_to()` via `sqlite3.Connection.backup()` and `os.replace`, plus `export_jsonl()` and `import_jsonl()`. |
| `auth.py` | Session-fenced HMAC-SHA256 tokens (`agent.session.sig` with domain `"agent"` or `"proxy"`), strict `AGENT_NAME_RE` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z`, no `..`), and generic action schema validation (`str`, `int`, `float`, `bool`, `enum`, `agent`, `opt`, `list<=256`, bounded `meta <= 2048 B`). Reserves only `sys.`, `budget.`, and `op.`. |
| `budgets.py` | Constant-time incremental in-memory per-call holds (`300 s` TTL sweep), durable `budget.charge` on `usd`, `tokens`, and extension-registered numeric axes (`register_axis`, `check`, `charge`), and outage pauses (`budget.pause`). Hierarchy scopes: `run`, `team/<t>`, and `agent/<a>`. |
| `extensions.py` | Protocols `Extension` and `ServiceExtension`, convenience `BaseExtension`, dataclasses `Act`, `RouteDirective`, and `EmittedEvent`, team-isolation-enforced `RunView`, and `ExtensionHost` (dependency validation, deterministic refusal sorting, topic routing including cross-team global `op.steer`, depth-1 emit validation, and wake composition). |
| `runtime.py` | Pure sync `Runtime` with constructor-injected `config` and `secrets`. Implements `append` (depth-1 emit guard), `act`, `deliver` (topic cursor, `budget_spent` detection and wakeup on `op.budget`, strips `meta`, opt-in `record_deliveries`), in-memory `heartbeat`, `turn_end`, `op` (`steer`, `stop`, `add`, `remove`, `restart`, `budget`), `internal_{boot,hold,charge,pause}`, `charge_axis`, `maybe_advance` (lockstep `before_tick`), `end`, `backup_to`, and post-commit wakeup callback `on_commit(events, wake_topics, wake_agents)`. |

### Extension protocols

```python
class Extension(Protocol):
    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    team_scoped: bool           # Internal fold partitioned by ev.team (team isolation)

    def apply_event(self, ev: Event) -> None: ...
    def check_action(self, act: Act, view: RunView) -> Refusal | None: ...
    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None: ...
    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None: ...
    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]: ...
    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]: ...

class ServiceExtension(Protocol):
    async def on_start(self, rt: ServerRuntime) -> None: ...
    async def on_stop(self, rt: ServerRuntime, reason: str) -> None: ...
    def before_tick(self, rt: Runtime) -> bool: ...
    def http_routes(self, rt: ServerRuntime) -> list[Route]: ...
```

### Delivery checkpoints and team isolation

- **Zero-row provenance.** `AgentClient` stamps `meta: {"seen_cursor": N, "turn": T}` onto `POST /act` and `POST /turn-end`. Core persists `meta` in SQLite and strips it before agent delivery (`to_dict(include_meta=False)`). `sys.deliver` rows stay off by default (`record_deliveries=False`).
- **Team isolation under `isolate`.** `Runtime.act()` restricts `agents` and `audiences` passed to `parse_act()` strictly to the caller's team. `RunView` enforces `viewer_team` across `agents`, `teams`, `team()`, `remaining()`, `spent()`, `limit()`, and `ext_state()`. `GET /status` scopes agent responses to their own team and team spend, and `git` exposes isolated bare `views/<team>.git` repos only when `isolate` is active.

## 3. Built-in extensions (`swarmory/extensions/`)

All 14 built-in Extensions maintain incremental state in `apply_event()` with zero full-log rescans:

- **`channels.py`** (`team_scoped=True`): channels, `thread_id`, `@mentions`, non-waking `#general` (`suppress_wake=True` unless `@mention` or `@all`), `woke_count`, and bounded late-join history.
- **`issues.py`** (`team_scoped=True`): `open`, `claim`, `claim_next`, `release`, `comment`, `close`, and `reopen`; `needs` DAG and tags; 300 s min-heap leases with branch-pruned DFS expiry and deterministic replay-consistent renewal on logged agent activity.
- **`git.py`** (`ServiceExtension`): shared bare `store.git`, static `GET /seed.bundle`, `gc.auto=0`, `gc.pruneExpire=never`, `receive.unpackLimit=1`, `pack.threads=1`, `asyncio.Semaphore(16)` on `git http-backend`, 1 mutable ref per agent (`refs/agents/<agent>/head`), immutable `git.push` records, pre-receive path/mode/collision guards via `swarmory/paths.py`, bare `git merge-tree --write-tree` and atomic `update-ref` `git.land` (plus optional off-lock `verify_cmd`), mounting `/git/*` and `/seed.bundle`.
- **`ui.py`** (`team_scoped=True`): grounded swarm facts (`ui.fact`) and versioned HTML or Markdown Review Interfaces (`ui.publish` inline, via `--body-file`, or from git) rendered safely in `swarmory view` with a read-only `window.swarmory` bridge and human-confirmed actions.
- **`verify.py`** (`ServiceExtension`, `needs=("git",)`): deterministic Harbor task verification via `swarmory/verifier.py` (or `verify_cmd`). Ordered before `fork_flush` so `fork_flush.on_stop` promotes the winning branch before `verify.on_stop` drains `git` and grades only the promoted trunk (reusing cached commit scores). Default `live_feedback=False` exposes zero agent actions, routes `verify.score` with `RouteDirective(topics=(), suppress_wake=True)`, redacts agent `read_state()` to `{"mode": "private"}`, and grades each team's landed tip (or latest pushed commit fallback) in `on_stop()`. `live_feedback=True` exposes `verify.submit`, checks optional `frozen` paths, advances the branch on beat (`better="higher"|"lower"`, `min_improvement`), and emits numeric-only `verify.score`.
- **`fork_flush.py`** (`ServiceExtension`, `needs=("git",)`): scheduled Fork-and-Flush (`arXiv:2610.07447v1`) across solo branches (`b1..bK`) or explicit `[[team]]` mini-swarms, progressing on `usd`, `tokens`, or wall-clock `seconds`. Supports `selector="auto"|"verify"|"llm"`, monotonic trunk promotion, branch parking, and `op.restart(reset_to, fresh_session)`.
- **`isolate.py`**: cross-team routing wall (`share_every`, `always_shared`, `isolate.share`), contiguous per-team `team_seq` cursors, and isolated `views/<team>.git`.
- **`review.py`** (`team_scoped=True`): peer commit and branch reviews (`review.ask`, `review.submit`) gating `a.git.land` via `check_action()` when `require_review=True` (blocks self-review and `request_changes`).
- **`jobs.py`** (`ServiceExtension`): async commit-pinned Harbor job execution (`harbor_agent`, `max_concurrent_per_agent`, `max_concurrent_swarm`, `max_model_jobs`) resolving the active venv `harbor` binary first, with replay non-re-execution.
- **`compute.py`**: opt-in live hardware resizes (`compute.resize`, `max_resizes_per_agent`) within configured `cpu`, `memory`, and `gpu` ceilings.
- **`stall.py`**, **`wake.py`**, **`stagger.py`**, and **`winddown.py`**: liveness tracking (`stalled_agents`, `agent_idle_seconds`), targeted wakeups (`settle_ticks`, `cooldown_ticks`, `max_turns`, `wake_channels`), wave ramp-up, and wall-clock or budget wrap-up notices (`warn_seconds_left = 180`, `budget_threshold = 0.9`).

## 4. Async server, traces, and read-only web viewer

- **`swarmory/server.py`.** Starlette shell wrapping `Runtime` with `WakeupHub` (`loop.call_soon_threadsafe` bridging sync commits to per-topic and per-agent `asyncio.Event` instances), timer `step_tick()` loop, periodic and shutdown `backup_to()`, `op_callback` (`AsyncLauncher.reconcile_op`), and routes:
  - Agent (`agent` token): `POST /act`, `GET /deliver?after=&limit=50&wait=25` (blocks cleanly on `budget_spent` until `op.budget`; skips waking on quiet `#general` posts), `POST /heartbeat`, `POST /turn-end`, `POST /traces/append`, `GET /guide`, `GET /instruction.md`, `GET /state/overview`, `GET /state/{ext}`, `GET /status` (team-scoped under `isolate`), plus `ServiceExtension.http_routes()`.
  - Operator (`op` token): `POST /op`.
  - Viewer (`view` or `op` token, strictly read-only so writes return `403`, blocking git and SQLite calls offloaded via `asyncio.to_thread`): `GET /`, `GET /api/meta`, `GET /api/brief`, `GET /api/summary`, `GET /api/status`, `GET /api/events`, `GET /api/commits`, `GET /api/commit?sha=`, `GET /api/traces`, `GET /api/agent/{agent}/trace`, `GET /api/state/overview`, `GET /api/state/{ext}`.
  - Internal (`proxy_auth` only): `GET|POST /internal/boot`, `POST /internal/hold`, `POST /internal/charge`, `POST /internal/pause`.
- **`swarmory/traces.py`.** Local JSONL and SQLite full-text trace store (`traces.sqlite`) with in-memory `(count, bytes)` per-agent quota cache, true `read_only=True` mode for offline viewers (zero disk mutation on read-only directories), strict `ERR_FILE_RE` and `is_relative_to()` path-traversal guard, cross-agent `search(q, agent, kind, limit)`, chronological `agent_trace()`, and `export_trajectories()`.
- **`swarmory/reader.py` and `swarmory/viewer/`.** Unified read-only SQLite event reader and offline state folder shared by `cli.py`, `viewer/server.py`, `tools/explain.py`, and `tools/compare.py` (folding `*.score` outcomes, `unpriced` counts, and lease expirations). Serves a 2.5 s TTL cached `ViewerState` (live or offline run directory, with `--ui <html_path>` override) and a single-file `view.html` with Overview, Review Interfaces, Issues, Code diffs, Messages, private DM separation, Agents, Metrics, full-text trace search, time-travel replay, and custom extension panels.

## 5. Minimal-mutation LLM proxy (`swarmory/proxy/`)

- **Zero field whitelists and zero default tool stripping.** Only protocol fixes run unconditionally: `stream_options.include_usage=True` on streaming `chat/completions`, `store=False` on the Codex OAuth backend, stripping client auth headers and Gemini `?key=`, and stripping `content-encoding` and `content-length` on `aiter_bytes()` relay.
- **Canonical 8-key `proxy_policy`** (shared between `config.py:load_proxy_policy()` and `proxy/server.py`): `strip_tool_prefixes`, `strip_gemini_tool_keys`, `allowed_anthropic_betas`, `strip_betas`, `strip_fields`, `strip_headers`, `force_store_false`, and `no_hosted_tools`.
- **Auth before signing.** `POST /internal/hold` verifies the client's `proxy` token before any OAuth refresh or upstream signing; post-hold errors release the hold.
- **Single-source async LiteLLM pricing and streaming accounting.** Non-blocking async LiteLLM pricing refresh (`usage.py` via `httpx.AsyncClient`, `SWARMORY_PRICING_URL` override, and compact `FALLBACK_PRICES`), tracking `usd: None, unpriced: True` for unknown models without fabricating spend. Incremental `UsageExtractor` parses Anthropic split `message_start` and `message_delta` (5m and 1h cache plus `web_search`), OpenAI and compatible endpoints, and Gemini (`?alt=sse` and JSON streams), committing via `asyncio.shield(post_charge)` before downstream EOF.
- **Routes, OAuth, and `[[proxy_service]]`.** Native `anthropic`, `openai` (with keyless or `SWARMORY_UPSTREAM_PROXY_KEY` `--upstream-proxy` override for vLLM, LiteLLM, or OpenRouter), `gemini` (`GEMINI_API_KEY` or `GOOGLE_API_KEY`), and `/svc/<name>/*` credential-injected external HTTP APIs. Single-flight `asyncio.Lock` OAuth refresh is scoped to `<= 10` agents with `0600` local or container-`/tmp` persistence (Volume-free) and `~/.codex/auth.json` fallback.

## 6. Agent adapters, sandboxes, verifier, CLI, and MCP

- **`swarmory/config.py`, `swarmory/harnesses/`, `worker.py`, `client.py`.** Shuffled agent names (`NAMES` 96-name pool, reserved-name enforcement); `claude-code`, `codex`, `agy`, and `mock` agent CLI adapters; stdlib-only `AgentClient` (`fcntl.flock` and atomic `os.replace` cursor) and stdlib-only agent CLI (`act`, `read <ext|overview>`, `git-credential`, `inbox --hook`). `AgentWorker` stores fetched `instruction.md` at `$SWARMORY_DIR/instruction.md`, initializes git in place inside `SWARMORY_WORKDIR` while recording pre-existing untracked entries in `.git/info/exclude`, sleeps at `$0` on self-authored or non-waking events, streams normalized trace JSONL every 2 s, uploads `.err` tails on failure, and preserves sessions across transient `429`, `5xx`, and quota outages.
- **`swarmory/sandboxes/` and `swarmory/verifier.py`.**
  - `base.py`: `Sandbox` protocol (`start`, `stop`, `poll_exit`, `list_live`, `run_cmd`) plus fail-closed `validate_net`, `check_agent_env`, `parse_resources`, and `filter_sandbox_env`.
  - `local.py`: zero-Docker subprocess `LocalSandbox`.
  - `harbor.py`: `HarborSandbox` across all 38 Harbor `EnvironmentFactory` backends with content-addressed overlay Dockerfiles (recognizing `environment/Dockerfile` or `environment/docker-compose.yaml` on any mission folder even without `task.toml`), fast stdlib upload to `/opt/swarmory`, non-root `agent.user` and workdir ownership handling, merged `[sandbox]` and per-agent resources, `NetworkPolicy(ALLOWLIST)` (fail-closed when `no_web=True`, warning fallback to `PUBLIC` when `no_web=False` and unsupported), Docker/Podman `host.docker.internal` URL rewriting and Linux compose `extra_hosts`, and `bootstrap_task_seed()` for container-seeded missions.
  - `modal_cloud.py`: thin Modal deployment for `--sandbox modal` without `--server-url`, running disjoint `proxy` and `server` ASGI functions with `bootstrap_task_seed`, `AsyncLauncher`, and guaranteed `stop_extensions` inside `server` lifespan (`SWARMORY_AUTO_LAUNCH=1`).
  - `verifier.py`: frozen `VerifyResult`, progressive Mission inspection (`is_harbor_task`, `has_harbor_env`, `has_harbor_verifier`, `read_task_toml`, `read_swarmory_metadata`), delta-synced `verify_commit()` (`git diff-tree` handling `A`/`M`/`D`/`T` into a fresh no-network `BaseEnvironment` honoring `verifier.user` and running `harbor.verifier.Verifier.verify()`), and `verify_cmd_commit()`.
- **`swarmory/launcher.py`, `selftest.py`, `cli.py`, `mcp.py`, `tools/`.** `preflight(..., verify_keys=True)` checks sandbox, agents, model routes, credentials, and OAuth `<= 10` agent limits in under 2 s. `AsyncLauncher` supervises wave startup, heartbeats, live `reconcile_op()`, and teardown. `selftest.py` powers zero-credential, zero-Docker `swarmory check`. `cli.py` uses lazy host imports so agent-side commands start in under 50 ms on stdlib only. `mcp.py` exposes the 14-tool stdlib JSON-RPC 2.0 MCP server, and `tools/` provides offline `explain.py`, `fork.py`, and `compare.py`.

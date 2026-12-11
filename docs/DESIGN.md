# Swarmory (`0.5.0`) architecture and contracts

This document specifies the Swarmory architecture (`swarmory`, package version `0.5.0`).

## 1. Design principles

1. **One uniform path for 2 to 250+ agents.** Swarmory runs one SQLite WAL event log and one Starlette server. There are no dual-mode credit leases, no group-commit writer threads, and no deployed Modal ASGI apps.
2. **Pure synchronous core with a Workspace service and an async Starlette shell.** `swarmory/core/` imports zero `git`, `harbor`, `verify`, `starlette`, `uvicorn`, `httpx`, `launcher`, or `pricing` modules. Replay stays deterministic and free of async races. `swarmory/workspace.py` owns the run's workspace (`mode = "git" | "shared" | "none"`), while `swarmory/server.py` handles hundreds of concurrent `/deliver` long-polls through an `asyncio.Event` hub.
3. **Lean extension contract and safe external replay.** Built-in Extensions (`channels`, `issues`, `verify`, `review`, `sync_workdir`) live outside core behind `Extension` and optional `ServiceExtension`, with zero special cases outside `swarmory/extensions/`. Custom `./my_ext.py:Ext` files resolve relative to `swarmory.toml`, get AST-hashed into `config_hash`, and bundle into `<run-dir>/ext/`. Offline replay runs through `Runtime(..., read_only=True)` and imports external `.py` files only when `--trust-extensions` is set.
4. **Co-located local proxy, split-secret cloud proxy.** Locally, `swarmory run` mounts `ProxyServer` directly onto the Starlette server using `InProcessMeter(rt)` with zero loopback HTTP. On `--sandbox modal`, the coordinator and proxy run in separate ephemeral `modal.Sandbox` instances with disjoint secrets, talking over `HttpMeter`.
5. **Harbor execution and verification with zero-Docker local fallback.** `HarborSandbox` wraps Harbor's `EnvironmentFactory` across all 38 registered backends (`docker`, `modal`, `daytona`, `e2b`, `podman`, `gke`, `ec2`, and others). `LocalSandbox` runs OS subprocesses with zero Docker calls. `swarmory/verifier.py` grades commits inside fresh no-network verifier containers (or runs `verify_cmd`).
6. **Minimal-mutation proxy and static pricing.** Requests pass through unchanged unless `no_web = true` (or `--no-web`) is set, which strips provider-side hosted search and fetch tools. Pricing uses an embedded static table (`FALLBACK_PRICES`) with per-run `[prices]` TOML overrides. Unknown models record `usd: null` and `unpriced: true` without guessing.

## 2. Core modules (`swarmory/core/`)

| File | Responsibility |
| --- | --- |
| `__init__.py` | Re-exports public core symbols (`Runtime`, `BaseExtension`, `Extension`, `ServiceExtension`, `Act`, `EmittedEvent`, `RouteDirective`, `RunView`, `Refusal`, `Event`, `EventLog`, `Budgets`, `OverBudget`). |
| `event_log.py` | Local SQLite WAL (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `temp_store=MEMORY`), `RLock`, and OS `fcntl.flock` on `server.lock`. Stores `events(seq, ts, tick, by, kind, key, on_seq, to_agent, team, body_json, meta_json, payload_hash)` with `UNIQUE(by, kind, key)` (`KeyMismatch` on payload hash conflict) and `event_topics(topic, event_seq) WITHOUT ROWID` using global `seq` cursors. Supports `read_only=True` (no lock mutation, `immutable=1` fallback on read-only directories), `export_jsonl()`, and `import_jsonl()`. |
| `auth.py` | Session-fenced HMAC-SHA256 tokens (`agent.session.sig` with domain `"agent"` or `"proxy"`), scoped proxy tokens (`scoped_proxy_token`), strict `AGENT_NAME_RE` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z`, no `..`), and generic action schema validation (`str`, `int`, `float`, `bool`, `enum`, `agent`, `opt`, `list<=256`, bounded `meta <= 2048 B`). Reserves `sys.`, `budget.`, and `op.`. |
| `budgets.py` | Constant-time incremental per-call holds (`300 s` TTL sweep), durable `budget.charge` on `usd`, `tokens`, and extension-registered numeric axes (`register_axis`, `check`, `charge`), and outage pauses (`budget.pause`). Hierarchy scopes: `run`, `team/<t>`, and `agent/<a>`. |
| `extensions.py` | Protocols `Extension` and `ServiceExtension`, `BaseExtension`, dataclasses `Act`, `RouteDirective`, and `EmittedEvent`, team-scoped `RunView`, and `ExtensionHost`. Automatically sorts extensions in stable topological order on `needs` (raising `ValueError` on missing dependencies or cycles), exports JSON-serializable `action_schemas()`, sorts refusals deterministically, routes topics, validates depth-1 emits, and composes wakeups. |
| `runtime.py` | Pure sync `Runtime(folder, config, secrets=None, extensions=None, *, workspace=None, on_commit=None, view_factory=None, read_only=False, max_usd=None, events=None)`. Attaches `rt.workspace` (and `view.workspace` on `RunView`), supports context manager use (`with Runtime(...) as rt:`) and `read_only=True` for unified offline replay. Implements `append`, `act`, `deliver`, `heartbeat`, `turn_end`, `op` (`steer`, `stop`, `add`, `remove`, `restart`, `budget`), `internal_{boot,hold,charge,pause}`, `scoped_proxy_token`, `action_schemas`, `step_tick` (with built-in `sys.winddown` at `min(180 s, 20% of wall-clock)` left or 90% USD spend), `bind_service_loop` / `flush_commits` for async `ServiceExtension.on_commit`, and `end`. |

### Extension protocols

```python
class Extension(Protocol):
    name: str
    needs: tuple[str, ...]
    actions: dict[str, dict[str, FieldSpec]]
    team_scoped: bool

    def apply_event(self, ev: Event) -> None: ...
    def check_action(self, act: Act, view: RunView) -> Refusal | None: ...
    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None: ...
    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None: ...
    def react(self, ev: Event, view: RunView) -> list[EmittedEvent]: ...
    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]: ...
    def guide_md(self, agent: dict[str, Any], view: RunView) -> str: ...
    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None: ...

class ServiceExtension(Protocol):
    async def on_start(self, rt: ServerRuntime) -> None: ...
    async def on_stop(self, rt: ServerRuntime, reason: str) -> None: ...
    async def on_commit(self, events: list[Event], srt: ServerRuntime) -> None: ...
    def http_routes(self, rt: ServerRuntime) -> list[Route]: ...
```

### Delivery checkpoints and team scoping

- **Zero-row provenance.** `AgentClient` stamps `meta: {"seen_cursor": N, "turn": T}` onto `POST /act` and `POST /turn-end`. Core saves `meta` in SQLite and strips it before agent delivery (`to_dict(include_meta=False)`). `sys.deliver` rows stay off by default (`record_deliveries=False`).
- **Team scoping.** Multiple `[[team]]` blocks scope topics (`team:<name>`), `RunView` reads, and git branch visibility on the shared `store.git` (using `-c uploadpack.hideRefs` and `-c receive.hideRefs`). For strict isolation between competing runs, launch separate runs and compare them with `swarmory compare`.

## 3. Core Workspace service and Extensions

### Core Workspace (`swarmory/workspace.py` and `swarmory/workspace_client.py`)

`Workspace` is a first-class core service attached to `Runtime.workspace` and `RunView.workspace`, configured via `[workspace]` in `swarmory.toml`:

- **`mode = "git"`** (default in the `message-board` kit): shared bare `store.git` via `swarmory/gitutil.py`, static `GET /seed.bundle`, `hideRefs` team branch scoping, 1 mutable push ref per agent (`refs/agents/<agent>/head`), pre-receive path/mode/size guards, and bare `git merge-tree --write-tree` `git.land` (plus optional `verify_cmd`). Mounts `/git/*` and `/seed.bundle`, and starts before Extensions (`on_start`) and stops after Extensions (`on_stop`).
- **`mode = "shared"`**: agents work directly in one shared directory (`SWARMORY_WORKDIR`) with no bare git store.
- **`mode = "none"`**: chat-only runs with no shared git store or workspace routes.
- **Per-agent access (`workspace = "read" | "write"`, default `"write"`):** read-only agents can clone and fetch, while HTTP `git-receive-pack` and `git.land` refuse them with HTTP 403 (`unauthorized_action`).
- **`workspace_client.py`**: stdlib-only agent-side git clone, credential helper wiring, in-place container checkout, reset, and `setup.sh` runner called by `worker.py` when `SWARMORY_WORKSPACE_MODE == "git"`.

### Built-in Extensions (`swarmory/extensions/`)

All Extensions maintain incremental state in pure `apply_event()` with zero full-log rescans and zero special cases outside `swarmory/extensions/`.

- **`channels.py`** (`team_scoped=True`): public channels, quiet `channels.create --members` and `channels.invite`, `thread_id` threads, `@mention` wakeups, quiet `#general` (`suppress_wake=True` unless `@mention` or `@all`), scrollable history (`--before <seq>`), and optional private 1-to-1 DMs (`allow_dms=False` by default).
- **`issues.py`** (`team_scoped=True`): `open`, `claim`, `claim_next`, `release`, `comment`, `close`, and `reopen`; `needs` DAG and tags; 300 s min-heap log-time leases with replay-consistent renewal on logged agent activity.
- **`verify.py`** (`ServiceExtension`, requires `workspace.mode == "git"`): deterministic Harbor task verification via `swarmory/verifier.py` (or `verify_cmd`). Default `live_feedback=False` exposes zero agent actions, routes `verify.score` with `RouteDirective(topics=(), suppress_wake=True)`, redacts agent `read_state()` to `{"mode": "private"}`, and grades each team's landed tip (or latest pushed commit fallback) in `on_stop()`. `live_feedback=True` exposes `verify.submit`, checks optional `frozen` paths, advances the branch on beat (`better="higher"|"lower"`, `min_improvement`), emits `git.landed`, and reports numeric-only `verify.score`.
- **`review.py`** (`team_scoped=True`, requires `workspace.mode == "git"`): peer commit reviews (`review.ask`, `review.submit`) gating `a.git.land` via `check_action()` when `require_review=True` (blocks self-review and `request_changes`).
- **`sync_workdir.py`** (`ServiceExtension`, requires `workspace.mode == "git"`): pure-replay Extension that listens in `on_commit()` for `git.landed` events and applies commit deltas (`extract_tree_to_dir` + symlink-safe deletions) into a live directory (`target_dir`), draining `workspace` and falling back to the latest pushed agent head in `on_stop()`.

### Out-of-tree Extensions

These live outside `swarmory/extensions/` and load via `<path>:<ClassName>` in `swarmory.toml`:

- **`missions/eval-factory/jobs_ext.py:JobsExtension`** (`ServiceExtension`): async commit-pinned `harbor serve` trial runner (`jobs.run` and `jobs.cancel`; reads use `swarmory read jobs`) with swarm, per-agent, and model-job caps.
- **`examples/extensions/fork_flush.py:ForkFlushExtension`** (`ServiceExtension`): scheduled Fork-and-Flush (`arXiv:2610.07447v1`) with `selector="auto"|"verify"|"llm"`, monotonic trunk promotion, and `op.restart(reset_to, fresh_session)`.
- **`examples/extensions/ui.py:UIExtension`** (`team_scoped=True`): grounded swarm facts (`ui.fact`) and versioned inline HTML or Markdown Review Interfaces (`ui.publish`, stored inline in SQLite with zero git I/O).
- **`examples/extensions/compute.py:ComputeExtension`** (`ServiceExtension`): opt-in live hardware resizes (`compute.resize`) within `cpu`, `memory`, and `gpu` ceilings, exposing `resources_for(agent)` to `AsyncLauncher`.

## 4. Async server, traces, and read-only web viewer

- **`swarmory/server.py`.** Starlette shell wrapping `Runtime` with `WakeupHub` (bridging sync commits to per-topic and per-agent `asyncio.Event` instances), one timer `step_tick()` loop, `runtime.bind_service_loop(loop, srt)`, `flush_commits()` before `stop_extensions()` on shutdown, optional co-located proxy via `create_app(rt, proxy=proxy)` (`mount_proxy(app, proxy)` + `proxy.aclose()` on shutdown), and `op_callback` (`AsyncLauncher.reconcile_op`). Routes:
  - Agent (`agent` token): `GET /healthz`, `GET /guide`, `GET /schemas`, `GET /instruction.md`, `POST /act`, `GET /deliver?after=&limit=50&wait=25`, `POST /heartbeat`, `POST /turn-end`, `POST /traces/append`, `GET /state/overview`, `GET /state/{ext}`, `GET /status`, plus `ServiceExtension.http_routes()`.
  - Operator (`op` token): `POST /op`.
  - Viewer (`view` or `op` token, strictly read-only so writes return `403`, blocking git and SQLite calls offloaded via `asyncio.to_thread`): `GET /`, `GET /api/meta`, `GET /api/brief`, `GET /api/summary`, `GET /api/status`, `GET /api/events`, `GET /api/commits`, `GET /api/commit?sha=`, `GET /api/file`, `GET /api/traces`, `GET /api/agent/{agent}/trace`, `GET /api/state/overview`, `GET /api/state/{ext}`.
  - Internal (`proxy_auth` only): `GET|POST /internal/boot`, `POST /internal/hold`, `POST /internal/charge`, `POST /internal/pause`.
  - Co-located proxy (when mounted locally): `/anthropic/{path:path}`, `/openai/{path:path}`, `/gemini/{path:path}`, `/google/{path:path}`, `/model/{path:path}`, `/v1/{path:path}`.
- **`swarmory/traces.py`.** Local JSONL and SQLite full-text trace store (`traces.sqlite`) with transactional append, per-agent quota cache, true `read_only=True` mode for offline viewers, strict path-traversal guard, cross-agent `search()`, chronological `agent_trace()`, and `export_trajectories()`.
- **`swarmory/reader.py` and `swarmory/viewer/`.** Unified offline state folder (`fold_run_state(run_dir, max_usd=..., trust_extensions=False)`) built directly on `Runtime(..., read_only=True)`. Built-in extensions replay automatically; external extensions replay only when `trust_extensions=True` (otherwise falling back to generic namespace counts). `ViewerState` adds a locked 2.5 s TTL cache, UTF-8-safe patch truncation, and serves `view.html` (or `--ui <html_path>`).

## 5. Model proxy (`swarmory/proxy/`)

- **Pluggable `Meter` protocol (`server.py`).** Four async methods: `boot()`, `hold(req)`, `charge(req)`, `pause(req)`.
  - `InProcessMeter(runtime)` runs in the local co-located server via `asyncio.to_thread` with zero loopback HTTP.
  - `HttpMeter(server_url, proxy_auth, client)` calls `/internal/{boot,hold,charge,pause}` over HTTPS in split-secret cloud mode.
- **Minimal mutation and `no_web`.** Only protocol fixes run unconditionally (`stream_options.include_usage=True` on streaming `chat/completions`, `store=False` on Codex OAuth, stripping client auth headers and Gemini `?key=`, and stripping `content-encoding`/`content-length` on streamed relay). When `no_web = true` (or `--no-web`), the proxy strips provider-side hosted search and fetch tools.
- **Auth before signing.** `hold()` verifies the client's `proxy` token before any OAuth refresh or upstream signing; post-hold errors release the hold.
- **Static pricing with `[prices]` overrides (`usage.py`).** `FALLBACK_PRICES` covers ~19 active Anthropic, OpenAI, and Gemini models (including 5-minute and 1-hour cache writes and >200k long-context tiers). Per-run overrides in `[prices]` replace model entries atomically. Unknown models record `usd: None, unpriced: True` without fabricating spend. Incremental `UsageExtractor` parses JSON and SSE streams and commits charges via `asyncio.shield` before downstream EOF.
- **OAuth subscriptions (`credentials.py`).** Supports Anthropic (`CLAUDE_CODE_OAUTH_TOKEN`) and OpenAI Codex (`~/.codex/auth.json` or `CODEX_AUTH_JSON`) with single-flight `asyncio.Lock` token refresh and `0600` persistence. `resolve_max_oauth_agents(env, limit=...)` enforces the default cap of 10 agents per provider with strict precedence: explicit `--max-oauth-agents` or `[limits] max_oauth_agents` > `SWARMORY_MAX_OAUTH_AGENTS` > default 10 (`0` or `none` means unlimited).

## 6. Agent adapters, sandboxes, verifier, CLI, and MCP

- **`swarmory/config.py`, `harnesses/`, `worker.py`, `workspace_client.py`, `client.py`, `gitutil.py`.**
  - `config.py`: strict TOML loader (`load_design`, `load_workspace`, `load_limits`, `load_sandbox`, `expand_kits`, `expand_agents`, `parse_agents_spec`), 96-name pool (`NAMES`), timer-only `[tick]`, `[workspace]`, and `[prices]` support, plus backwards-compatible translation of legacy `[[extension]] use = "git"`.
  - `harnesses/`: `claude-code`, `codex`, `agy` (alias `antigravity`), and `mock` adapters. Each adapter owns its container `install_snippet` and respects explicit `home=` in `setup()` without modifying global `Path.home()`.
  - `worker.py`, `workspace_client.py`, and `client.py`: stdlib-only `AgentClient` (including `schemas()` for `GET /schemas`). `AgentWorker` delegates git setup to `workspace_client.py` only when `SWARMORY_WORKSPACE_MODE == "git"`, keeps `SWARMORY_TOKEN` out of subprocess env when `SWARMORY_TOKEN_FILE` is set, stores `instruction.md` at `$SWARMORY_DIR/instruction.md`, renders generic extension overview lines from `ext.format_overview()`, streams trace JSONL every 2 s, and preserves sessions across real upstream outages.
  - `gitutil.py`: shared git subprocess helpers (`run_git`, `build_tree`, `commit_tree`, `extract_tree_to_dir`, `validate_land_tree`, `read_git_blob_checked`).
- **`swarmory/sandboxes/` and `swarmory/verifier.py`.**
  - `base.py`: `Sandbox` protocol (`start`, `stop`, `poll_exit`, `list_live`, `run_cmd`, `close`) plus `validate_net`, `check_agent_env`, `parse_resources`, and `filter_sandbox_env`.
  - `local.py`: zero-Docker `LocalSandbox` subprocess backend (with loopback-only `NO_PROXY` when `no_web=True`).
  - `harbor.py`: `HarborSandbox` across all 38 Harbor backends with lock-protected content-addressed overlay Dockerfiles, `harness_install_commands()` from `swarmory.harnesses`, multi-distro `container_bootstrap_cmd()` (`apt-get`, `dnf`, `apk`), lean staged package upload (`stage_container_package`, host-only modules excluded), `NetworkPolicy(ALLOWLIST)`, Docker/Podman `host.docker.internal` rewriting, and `bootstrap_task_seed()`.
  - `harbor_agent.py`: Harbor `BaseAgent` adapter (`swarmory.harbor_agent:SwarmoryAgent`) that installs Swarmory inside a Harbor task container, runs a local multi-agent swarm with `sync_workdir` syncing landed commits into the task workdir, and populates Harbor `AgentContext` cost and split token usage (`input`, `cache`, `output`) from `events.sqlite`.
  - `modal_cloud.py`: ephemeral `modal.Sandbox` control plane (`run_modal_swarm`) using `encrypted_ports` and tunnel URLs. Runs disjoint coordinator and proxy sandboxes by default, uploads one inputs tarball, checkpoints SQLite WAL on stop, downloads one run tarball, and terminates both sandboxes on exit.
  - `verifier.py`: `VerifyResult`, `evaluate_rewards()`, progressive Mission inspection (`is_harbor_task`, `has_harbor_env`, `has_harbor_verifier`, `read_swarmory_metadata`), delta-synced `verify_commit()`, and `verify_cmd_commit()`.
- **`swarmory/launcher.py`, `selftest.py`, `cli.py`, `mcp.py`, `tools/`.**
  - `launcher.py`: `preflight()` checks sandbox, agents, credentials, and OAuth caps; `AsyncLauncher` supervises bounded startup waves (`wave_size=16`, `wave_concurrency=8`), generic `ext.resources_for(agent)` hooks, heartbeats, and live `reconcile_op()`.
  - `selftest.py`: zero-credential `swarmory check` covering `builtins_no_git`, `git_review_and_inprocess_proxy`, and `custom_ext_schemas_and_replay`.
  - `cli.py`: stdlib-only fast path for agent commands (`act`, `read`, `inbox`, `git-credential`). `swarmory act` loads schemas from `$SWARMORY_DIR/schemas.json` or `GET /schemas` so built-in and custom extensions coerce flags accurately.
  - `mcp.py`: 14-tool stdlib JSON-RPC 2.0 MCP server over stdio supporting both JSONL and `Content-Length` framing.
  - `tools/`: offline `explain.py`, `fork.py`, and `compare.py`.

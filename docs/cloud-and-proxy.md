# Sandboxes and model proxy

Swarmory points the supported worker CLIs at a model proxy. It co-locates the proxy with the local coordinator or runs it in a separate Modal sandbox. Workers get session-bound tokens. The proxy signs upstream requests after the meter admits the call.

## Billing and credentials

| Harness | Default API credential | With `--subscription` |
| --- | --- | --- |
| `codex` | `OPENAI_API_KEY` | ChatGPT login from `~/.codex/auth.json` or `CODEX_AUTH_JSON` |
| `claude-code` | `ANTHROPIC_API_KEY` | `CLAUDE_CODE_OAUTH_TOKEN` |
| `agy` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | Still uses the Google API credential |
| `mock` | None | None |

**For subscription-only runs**, use only eligible Codex or Claude Code workers, pass `--subscription` and keep API credentials out of the process. Confirm model availability in the signed-in client. Model access can differ across accounts. The flag selects the supported login routes. It does not make AGY or a custom command free. Cloud sandbox charges are separate.

- The default OAuth cap is 10 agents per provider. Override it with `--max-oauth-agents`, `[limits].max_oauth_agents` or `SWARMORY_MAX_OAUTH_AGENTS`, in that order. Zero disables the cap. The current roster is checked on live admission, including removals. Token refresh is shared across concurrent calls.
- The Harbor agent adapter stages CLIs and credentials for the configured roster. Explicit subscription mode fails on missing OAuth credentials for eligible workers. With automatic selection, a mixed roster must support the same chosen mode for all OAuth-capable workers.
- `--upstream-proxy` redirects the OpenAI-compatible route and treats it as self-hosted for metering. Swarmory records zero USD for that route even if its operator bills you. Codex preflight rejects combining a custom upstream with `--subscription`.
- `--no-web` strips provider-hosted web tools while retaining local Swarmory MCP tools. A local subprocess has the host's OS permissions. Use a suitable sandbox for isolation. Raw LLM payload capture (`llm_calls/<agent>.jsonl`) is enabled by default (`--no-record-llm` to disable). Treat those files and `live.json` as private.

## Holds, charges and reports

Before forwarding a model call, the proxy requests a reservation at run, team and agent scope. A hold includes the current session and turn, with a default expiry of 300 seconds. If the estimate does not fit, the meter reports budget pressure and the worker waits. Settlement, expiration and raising a cap can restore eligibility. Permanent provider failures remain distinct from meter pressure.

The meter accounts for actual reported usage after the call. Output size, cache behavior and context tiers can make a charge larger than the estimate. Inspect `over_budget`, `unpriced`, `incomplete`, `unsettled_calls` and `service_errors` when assessing a run. A late charge counts toward spend once. Only the originating turn gets credit.

`spent.usd` includes the estimated API-equivalent value of subscription calls. `subscription_usage.calls` and `subscription_usage.estimated_usd` break out that subset. These are budget estimates. For actual charges, consult the provider. The rate table is static and can be overridden. A USD limit requires known rates. Token-only runs flag unpriced usage.

### Customizing prices in `swarmory.toml`

Add a `[prices]` table to override a built-in rate or price a new model. Both per-token rates must be finite and non-negative. These values are illustrative.

```toml
[prices."my-new-model"]
input_cost_per_token = 0.000002
output_cost_per_token = 0.000010
cache_read_input_token_cost = 0.0000002
```

## Sandbox backends (`--sandbox`)

Use `--sandbox local` for local processes. To use a container, select a backend registered with Harbor.

| Aspect | `--sandbox local` | `--sandbox docker` or `podman` | `--sandbox modal` (or `daytona`, `e2b`, `gke`, `ec2`, ...) |
| --- | --- | --- | --- |
| Agent execution | Local OS subprocesses with isolated `HOME` and git clones (zero Docker) | Ephemeral local Harbor containers (`separate-container`: 1 per agent, default; `shared-container`: all agents share 1 container) | Ephemeral cloud Harbor containers (`separate-container`: 1 per agent, default; `shared-container`: all agents share 1 container) |
| Network isolation | Host network. Proxy settings alone cannot enforce isolation | Harbor `NetworkPolicy(ALLOWLIST)` restricted to `host.docker.internal` | `separate-container`: Harbor `NetworkPolicy(ALLOWLIST)` restricted to coordinator and proxy hosts. `shared-container`: single container runs the proxy itself and uses outbound HTTPS (`NetworkMode.PUBLIC`). |
| Secrets in agents | None (agent and proxy tokens only) | None (agent and proxy tokens only) | `separate-container`: zero cloud secrets or LLM keys in agent sandboxes. `shared-container`: coordinator and proxy share the single container (`separate-container` isolates credentials into disjoint sandboxes). |
| Server and proxy | One co-located local Starlette server (`InProcessMeter`) | One co-located local Starlette server via `host.docker.internal` | `separate-container`: separate ephemeral Modal coordinator and proxy sandboxes (`HttpMeter`), or external `--server-url`/`--proxy-url`. `shared-container`: co-located inside the single Modal container. |

### Container layout: `separate-container` vs `shared-container`

For any Harbor container backend (`docker`, `podman`, `modal`, `daytona`, `e2b`, and others), choose how agents map to containers via `--container-mode` or `[sandbox].container_mode` in `swarmory.toml`:

- **`separate-container` (default):** Each agent runs in its own ephemeral container. On Modal, the coordinator and model proxy run in separate ephemeral sandboxes with disjoint secrets. Restarting or stopping an agent tears down its container.
- **`shared-container`:** All agents share one container (useful for multi-GPU boxes or heavy Terminal-Bench task images), keeping isolated per-agent `HOME`, `SWARMORY_DIR`, and private git checkouts (or sharing `WORKDIR` when `git` is disabled and `shared_workdir = true`). On Docker/Podman, the coordinator and proxy stay on the host. On Modal (`--sandbox modal --container-mode shared-container`), Swarmory boots **1 single Modal container** running the coordinator, proxy, and all workers together over localhost and exports the full run tarball (`events.sqlite`, `traces/`, `llm_calls/`, `store.git`) back to `runs/<run-id>/` on completion. Inside containerized runs (`SWARMORY_IN_CONTAINER=1`), `verify` grades commits locally without Docker-in-Docker.

### Harbor container lifecycle and image caching

1. **Content-addressed overlay.** `HarborSandbox` (`swarmory/sandboxes/harbor.py`) builds one cached overlay Dockerfile per `(base_env_hash, needed_agent_CLIs, [sandbox])`, protected by file locking so concurrent runs never corrupt the cache. It installs `git`, `python3` when missing, `ca-certificates`, `curl`, and only the headless CLIs used in the run (`claude -p`, `codex exec`, `agy -p`), while preserving the image's `WORKDIR` and `USER` (or `task.toml` `[agent] user`). At startup, it uploads only container-needed modules (`stage_container_package`) to `/opt/swarmory` and `/usr/local/bin/swarmory` so edits to host code never bust the image cache.
2. **One-time seed bootstrap.** When starter files exist only inside a Dockerfile image (no host `environment/workspace/`), `bootstrap_task_seed()` boots one temporary `NO_NETWORK` container to snapshot `WORKDIR` into `store.git` before agents launch.
3. **In-place checkout and clean teardown.** Inside each agent container, `worker.py` checks out the team branch in place inside `SWARMORY_WORKDIR` (such as `/app` or `/testbed`) while adding pre-existing untracked entries (`.venv`, `node_modules`, datasets) to `.git/info/exclude` so `git status` stays clean. On exit, restart (`op.restart` or `compute.resize`), or shutdown, `_cleanup_session()` cancels the worker and deletes the container cleanly.

### Local Docker and Podman networking

When running `--sandbox docker` or `--sandbox podman`, Swarmory rewrites loopback `SWARMORY_SERVER_URL`, `SWARMORY_PROXY_URL`, and `SWARMORY_GUIDE` to `host.docker.internal:<port>` inside agent containers. On Linux, Swarmory binds the local server to `0.0.0.0` and adds `extra_hosts: ["host.docker.internal:host-gateway"]` so containers reach the host while outbound internet traffic stays blocked by Harbor's egress allowlist. When `no_web = true`, `NetworkPolicy(ALLOWLIST)` is fail-closed. When `no_web = false` and a backend lacks allowlist support, Swarmory falls back to `NetworkMode.PUBLIC` with a warning.

### Ephemeral Modal cloud (`--sandbox modal`)

Install the Modal extra (`uv sync --extra modal`) and authenticate with `modal token new`, or install all Harbor cloud extras (`uv sync --extra cloud`).

When you run `swarmory run ... --sandbox modal` without `--server-url`, `swarmory/sandboxes/modal_cloud.py` starts ephemeral `modal.Sandbox` instances with `encrypted_ports` and HTTPS tunnel URLs:

1. **Coordinator sandbox.** Holds server and Modal credentials (zero LLM keys). Runs `events.sqlite`, `traces/traces.sqlite`, bare `store.git`, and `AsyncLauncher` with `HarborSandbox("modal")`.
2. **Proxy sandbox.** Holds only LLM API keys or `--subscription` OAuth credentials (`CLAUDE_CODE_OAUTH_TOKEN`, `CODEX_AUTH_JSON`) plus `SWARMORY_PROXY_AUTH`, and meters calls against the coordinator over HTTPS via `HttpMeter`. Zero server or Modal secrets enter the proxy sandbox.

At startup, Swarmory uploads inputs (config, seed, task, brief, and any local `.py` Extensions) in one compressed tarball, forwarding `MODAL_IMAGE_BUILDER_VERSION` (defaulting to `2025.06`) to the coordinator sandbox. When the run finishes or times out, the coordinator runs `stop_extensions`, checkpoints SQLite WAL, packs the run folder (excluding `seed` and `task`) into one tarball, downloads it to `runs/<run-id>/`, and terminates both sandboxes.

### Harbor `SwarmoryAgent` adapter (`harbor run -a swarmory.harbor_agent:SwarmoryAgent`)

- **Host-coordinated mode (Docker/Podman):** When Harbor's task container can reach `host.docker.internal`, `SwarmoryAgent` runs the coordinator and model proxy on the Harbor host and attaches `shared-container` workers directly to Harbor's existing container — keeping API keys out of the container, writing `events.sqlite` live on the host, and exporting the final commit back to `/app` before Harbor's verifier runs.
- **Zero-`pip` in-container fallback (Modal & `no-network` tasks):** When the container cannot reach the host (such as Modal or strict `network_mode: none`), `SwarmoryAgent` runs inside the container using pre-staged pure-Python server dependencies uploaded from the host (zero `pip install`), and skips `apt-get` whenever `bash`, `python3`, and (if enabled) `git` are already present.
- Pass `--ak agents="claude-code:...,codex:..."` for mixed rosters, `--ak plugins="board,git"`, `--ak delivery=turn_boundary`, `--ak stop_when_idle=true`, or `--ak config_path=./swarmory.toml` (or `.json`) for custom configs (`git.export_dir` finalization and local `.py` extensions are wired automatically via structured `design.json`).

For other remote Harbor backends (`daytona`, `e2b`, `gke`, `ec2`, and others), pass externally reachable `--server-url` and `--proxy-url` endpoints so remote containers can reach your server and proxy.

### Seed hygiene and skills

- Before building `store.git`, Swarmory keeps normal project files (including `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) and strips secrets (`.env`, `.env.*`, `*.pem`, `*.key`) and out-of-tree symlinks. Pass `--strip-agent-docs` when running on a third-party repository whose `AGENTS.md` or `CLAUDE.md` conflicts with your brief.
- Skills placed in `skills/*/SKILL.md` or `.agents/skills/*/SKILL.md` inside your folder link into every agent's isolated `.claude/skills`, `.agents/skills`, and `.gemini/config/skills` directories at startup.

### Harbor jobs (`missions/eval-factory/jobs_ext.py`)

The out-of-tree `JobsExtension` lets agents run [Harbor](https://github.com/laude-institute/harbor) task jobs (`jobs.run` and `jobs.cancel`; reads use `swarmory read jobs`) pinned to their pushed commit SHA, including multi-container `docker-compose.yaml` and public-network tasks. Raw shell `cmd` execution is disabled by default (`allow_cmd = false`), host secret references (`$MODAL_*`, `$SWARMORY_*`) are blocked in task configs, model trials route through Swarmory's proxy using a scoped proxy token, and the managed `harbor serve` process runs with an allowlisted environment containing no LLM keys or Swarmory secrets.

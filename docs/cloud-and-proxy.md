# Sandboxes and model proxy

Swarmory routes every model call through its proxy so agents never hold API keys or OAuth tokens. Locally, the proxy runs inside the same Starlette process as the coordination server with zero loopback HTTP (`InProcessMeter`). On `--sandbox modal`, the coordinator and proxy run in separate ephemeral sandboxes with disjoint secrets (`HttpMeter`).

## Model proxy (`swarmory/proxy/`)

Every agent CLI points its provider base URL at Swarmory's proxy and receives a revocable proxy token (`<agent>.<session>.<hmac>`) instead of a real API key.

- **Zero default mutations and `no_web`.** Native Anthropic, OpenAI, and Gemini requests pass through unchanged unless `no_web = true` or `--no-web` is set. When `no_web` is enabled, the proxy strips provider-side hosted web search and fetch tools. Because provider-side web search runs on the provider's servers via the proxy, it works even when agent containers sit behind an `ALLOWLIST` firewall when `no_web = false`.
- **Static pricing with `[prices]` overrides.** The proxy extracts exact token counts (fresh input, cache read, 5-minute and 1-hour cache writes, output, reasoning, and >200k long-context tiers) from JSON and SSE streams. It prices them from an embedded static table (`FALLBACK_PRICES`, covering ~19 active Anthropic, OpenAI, and Gemini models) with zero network scraping. Override or add model rates per run under `[prices]` in `swarmory.toml`. Unknown models record `usd: null` and `unpriced: true` instead of guessing.
- **Two-phase budget enforcement.** Before forwarding a call upstream, the proxy reserves a 300-second cost hold on the runtime across `run`, `team/<t>`, and `agent/<a>`. If `spent + held + estimate > limit`, the proxy returns `402 budget_exceeded` right away. Waiting agents sleep and wake when you raise the cap with `swarmory budget`.
- **Subscriptions (`--subscription`).** Reuses `CLAUDE_CODE_OAUTH_TOKEN` (Anthropic) and local `~/.codex/auth.json` or `CODEX_AUTH_JSON` (OpenAI Codex) with single-flight token refresh.
  - Default cap is 10 agents per provider. Override it with `--max-oauth-agents <n|none>`, `[limits] max_oauth_agents`, or `SWARMORY_MAX_OAUTH_AGENTS` (precedence: explicit CLI or `[limits]` value, then environment variable, then default 10; `0` or `none` means unlimited).
  - `--budget` still counts list-price dollars so API and subscription runs stay comparable. Size `--budget` as you would for API keys, or pass `--budget none` to uncap.
  - With a ChatGPT Codex login, use `gpt-6-astra` or `gpt-6.1-sol` (`gpt-6.2-astra` requires an `OPENAI_API_KEY`).
- **Custom upstreams (`--upstream-proxy <url>`).** Routes OpenAI-compatible requests to vLLM, LiteLLM, or OpenRouter (defaulting to `$0.00` for self-hosted models).
- **Wire logging (`--record-llm`).** Opt-in flag that saves full raw HTTP request and response JSON to `runs/<run-id>/llm_calls/<agent>.jsonl`.

### Customizing prices in `swarmory.toml`

Add a `[prices]` table to override a built-in rate or price a new model:

```toml
[prices."my-new-model"]
input_cost_per_token = 0.000002
output_cost_per_token = 0.000010
cache_read_input_token_cost = 0.0000002
```

## Sandbox backends (`--sandbox`)

A single `--sandbox` flag selects between local OS subprocesses and any of the 38 execution backends registered in Harbor's `EnvironmentFactory`:

| Aspect | `--sandbox local` | `--sandbox docker` or `podman` | `--sandbox modal` (or `daytona`, `e2b`, `gke`, `ec2`, ...) |
| --- | --- | --- | --- |
| Agent execution | Local OS subprocesses with isolated `HOME` and git clones (zero Docker) | Ephemeral local Harbor containers, one per agent | Ephemeral cloud Harbor containers, one per agent |
| Network isolation | Host network (loopback-only proxy blackhole when `no_web = true`) | Harbor `NetworkPolicy(ALLOWLIST)` restricted to `host.docker.internal` | Harbor `NetworkPolicy(ALLOWLIST)` restricted to coordinator and proxy hosts |
| Secrets in agents | None (agent and proxy tokens only) | None (agent and proxy tokens only) | None (zero cloud secrets, zero LLM keys) |
| Server and proxy | One co-located local Starlette server (`InProcessMeter`) | One co-located local Starlette server via `host.docker.internal` | Separate ephemeral Modal coordinator and proxy sandboxes (`HttpMeter`), or external `--server-url` and `--proxy-url` |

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

At startup, Swarmory uploads inputs (config, seed, task, brief, and any local `.py` Extensions) in one compressed tarball. When the run finishes or times out, the coordinator runs `stop_extensions`, checkpoints SQLite WAL, packs the run folder (excluding `seed` and `task`) into one tarball, downloads it to `runs/<run-id>/`, and terminates both sandboxes.

For other remote Harbor backends (`daytona`, `e2b`, `gke`, `ec2`, and others), pass externally reachable `--server-url` and `--proxy-url` endpoints so remote containers can reach your server and proxy.

### Seed hygiene and skills

- Before building `store.git`, Swarmory keeps normal project files (including `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) and strips secrets (`.env`, `.env.*`, `*.pem`, `*.key`) and out-of-tree symlinks. Pass `--strip-agent-docs` when running on a third-party repository whose `AGENTS.md` or `CLAUDE.md` conflicts with your brief.
- Skills placed in `skills/*/SKILL.md` or `.agents/skills/*/SKILL.md` inside your folder link into every agent's isolated `.claude/skills`, `.agents/skills`, and `.gemini/config/skills` directories at startup.

### Harbor jobs (`missions/eval-factory/jobs_ext.py`)

The out-of-tree `JobsExtension` lets agents run [Harbor](https://github.com/laude-institute/harbor) task jobs (`jobs.run` and `jobs.cancel`; reads use `swarmory read jobs`) pinned to their pushed commit SHA, including multi-container `docker-compose.yaml` and public-network tasks. Raw shell `cmd` execution is disabled by default (`allow_cmd = false`), host secret references (`$MODAL_*`, `$SWARMORY_*`) are blocked in task configs, model trials route through Swarmory's proxy using a scoped proxy token, and the managed `harbor serve` process runs with an allowlisted environment containing no LLM keys or Swarmory secrets.

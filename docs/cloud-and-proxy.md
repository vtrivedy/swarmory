# Sandboxes and model proxy

Swarmory separates the model proxy from the coordination server so agents never hold API keys and LLM streaming does not block event storage.

## Model proxy (`swarmory/proxy/`)

Every agent CLI points its provider base URL at the Swarmory proxy and receives a revocable proxy token (`<agent>.<session>.<hmac>`) instead of a real API key.

- **Zero default mutations.** Native Anthropic, OpenAI, and Gemini requests pass through unchanged unless `proxy_policy`, `no_web = true`, `--no-web`, or `--kit eval` is set.
- **Cache-aware LiteLLM pricing.** The proxy extracts exact token counts (fresh input, cache read, 5-minute and 1-hour cache writes, output, reasoning, and long-context tiers) from JSON and SSE streams and prices them from LiteLLM's pricing table (fetched asynchronously, cached 24 hours locally, with an offline fallback). Unknown models record `usd: null` and `unpriced: true` instead of guessing.
- **Two-phase budget enforcement.** Before forwarding a call upstream, the proxy reserves a 300-second cost hold on the server across `run`, `team/<t>`, and `agent/<a>`. If `spent + held + estimate > limit`, the proxy returns `402 budget_exceeded` right away. Waiting agents sleep and wake when you raise the cap with `swarmory budget`.
- **Subscriptions (`--subscription`).** Uses `CLAUDE_CODE_OAUTH_TOKEN` and local `~/.codex/auth.json` (or `CODEX_AUTH_JSON`) with single-flight token refresh for up to 10 agents.
  - `--budget` still counts LiteLLM list-price dollars so API and subscription runs stay comparable. Size `--budget` as you would for API keys, or pass `--budget none` to uncap.
  - With a ChatGPT Codex login, use `gpt-6-astra` or `gpt-6.1-sol` (`gpt-6.2-astra` requires an `OPENAI_API_KEY`).
- **Custom upstreams (`--upstream-proxy <url>`).** Routes OpenAI-compatible requests to vLLM, LiteLLM, or OpenRouter (defaulting to `$0.00` for self-hosted models).
- **Wire logging (`--record-llm`).** Opt-in flag that saves full raw HTTP request and response JSON to `runs/<run-id>/llm_calls/<agent>.jsonl`.

## Proxied external services

Add `[[proxy_service]]` blocks in `swarmory.toml` to give agents controlled access to external HTTP APIs without placing raw secrets inside sandboxes.

```toml
[[proxy_service]]
name = "github"
upstream = "https://api.github.com"
secret_env = "GITHUB_TOKEN"
auth = "bearer"
allow_methods = ["GET", "HEAD"]
allow_paths = ["/repos/my-org/*"]
agents = ["ada"]
```

Agents call `$SWARMORY_PROXY_URL/svc/<name>/<path>` with `Authorization: Bearer $SWARMORY_PROXY_TOKEN`. Streaming responses work for both REST APIs and remote HTTP or SSE MCP servers. Before forwarding a request, the proxy checks the agent token, `allow_methods`, `allow_paths`, the optional `agents` list, and per-agent rate limits. It then injects the secret from `secret_env` using `auth` (`bearer`, `header:<Name>`, `query:<param>`, or `none`), refuses internal token names, and does not follow upstream redirects. On `--sandbox modal`, Swarmory routes configured `secret_env` variables strictly into the Volume-free `proxy` function and keeps them out of agent sandboxes.

## Sandbox backends (`--sandbox`)

A single `--sandbox` flag selects between local OS subprocesses and any of the 38 execution backends registered in Harbor's `EnvironmentFactory`:

| Aspect | `--sandbox local` | `--sandbox docker` or `podman` | `--sandbox modal` (or `daytona`, `e2b`, `gke`, `ec2`, ...) |
| --- | --- | --- | --- |
| Agent execution | Local OS subprocesses with isolated `HOME` and git clones (zero Docker) | Ephemeral local Harbor containers, one per agent | Ephemeral cloud Harbor containers, one per agent |
| Network isolation | Host network | Harbor `NetworkPolicy(ALLOWLIST)` restricted to `host.docker.internal` | Harbor `NetworkPolicy(ALLOWLIST)` restricted to `server` and `proxy` hosts |
| Secrets in agents | None (agent and proxy tokens only) | None (agent and proxy tokens only) | None (zero cloud secrets, zero Volume mounts) |
| Server and proxy | Local processes writing to `runs/<run-id>/` | Local processes reachable via `host.docker.internal` | Disjoint Modal `server` and `proxy` ASGI apps, or external `--server-url` and `--proxy-url` |

### Harbor container image caching and fast code sync

`HarborSandbox` (`swarmory/sandboxes/harbor.py`) builds one content-addressed overlay Dockerfile per `(base_env_hash, needed_agent_CLIs)`. It installs `git`, `python3` when missing, `ca-certificates`, `curl`, and only the agent CLIs used in the run (`claude-code`, `codex`, `agy`). At container startup, it uploads the stdlib `swarmory` package to `/opt/swarmory` and `/usr/local/bin/swarmory` in under 50 ms so edits to Swarmory never bust the container image cache.

Inside each container, `worker.py` initializes git in place in `SWARMORY_WORKDIR` (such as `/app` or `/testbed`) without deleting pre-installed files. It writes fetched `instruction.md` to `$SWARMORY_DIR/instruction.md` outside the repository and records pre-existing untracked directories (`.venv`, `node_modules`, datasets) in `.git/info/exclude` so `git status` stays clean and `fork_flush` resets preserve them.

### Local Docker and Podman networking

When running `--sandbox docker` or `--sandbox podman`, Swarmory rewrites loopback `SWARMORY_SERVER_URL`, `SWARMORY_PROXY_URL`, and `SWARMORY_GUIDE` to `host.docker.internal:<port>` inside agent containers while the host proxy keeps talking to the server over `127.0.0.1`. On Linux, Swarmory binds local server and proxy sockets to `0.0.0.0` and attaches an `extra_hosts: ["host.docker.internal:host-gateway"]` compose overlay so containers reach the host while outbound internet traffic stays blocked by Harbor's egress allowlist. When `no_web = true`, `NetworkPolicy(ALLOWLIST)` is fail-closed; when `no_web = false` and a backend lacks `network_allowlist` support, Swarmory falls back to `NetworkMode.PUBLIC` with a warning.

### Cloud backends (`--sandbox modal` and `--server-url` / `--proxy-url`)

Install the Modal extra (`uv sync --extra modal`) and authenticate with `modal token new`, or install all Harbor cloud extras (`uv sync --extra cloud`).

When you run `swarmory run ... --sandbox modal` without `--server-url`, `swarmory/sandboxes/modal_cloud.py` deploys one temporary Modal App with two separate functions:

1. **`proxy`.** Autoscaling, Volume-free ASGI app holding only LLM credentials, `[[proxy_service]]` secrets, and the internal `proxy_auth` token.
2. **`server`.** Single-container (`max_containers=1`) ASGI app running `events.sqlite`, `traces/traces.sqlite`, bare `store.git`, and `AsyncLauncher` with `HarborSandbox("modal")`. Only `server` mounts the temporary per-run Modal Volume (`swarmory-vol-<id>`).

If the `server` container restarts mid-run, it restores the latest atomic snapshot from the Volume, replays `events.sqlite` into memory, and continues. When the run finishes, your CLI downloads the exported run folder to `runs/<run-id>/`, stops the Modal App, and deletes the temporary Volume.

For other remote Harbor backends (`daytona`, `e2b`, `gke`, `ec2`, and others), pass externally reachable `--server-url` and `--proxy-url` endpoints so remote containers can reach your server and proxy.

### Seed hygiene and skills

- Before building `store.git`, Swarmory keeps normal project files (including `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) and strips secrets (`.env`, `.env.*`, `*.pem`, `*.key`) and out-of-tree symlinks. Pass `--strip-agent-docs` when running on a third-party repository whose `AGENTS.md` or `CLAUDE.md` conflicts with your brief.
- Skills placed in `skills/*/SKILL.md` or `.agents/skills/*/SKILL.md` inside your folder link into every agent's isolated `.claude/skills`, `.agents/skills`, and `.gemini/config/skills` directories at startup.

### Harbor jobs (`jobs` Extension)

The `jobs` Extension lets agents run [Harbor](https://github.com/laude-institute/harbor) task jobs (`jobs.run`, `jobs.cancel`) pinned to their pushed commit SHA, including multi-container `docker-compose.yaml` and public-network tasks. Raw shell `cmd` execution is disabled by default (`allow_cmd = false`), host secret references (`$MODAL_*`, `$SWARMORY_*`) are blocked in task configs, model trials route through Swarmory's proxy using a per-job token, and Modal credentials stay isolated in a sibling `harbor_home` outside the task build directory.

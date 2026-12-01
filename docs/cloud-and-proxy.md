# Cloud deployment and model proxy

Swarmory separates the model proxy from the coordination server so agents never hold API keys and heavy LLM streaming does not block event storage.

## Model proxy (`swarmory/proxy/`)

Every agent CLI points its provider base URL at the Swarmory proxy and receives a revocable proxy token (`<agent>.<session>.<hmac>`) instead of a real API key.

- **Zero default mutations:** Native Anthropic, OpenAI, and Gemini requests pass straight through unchanged unless a `proxy_policy` (or `no_web = true` / `--no-web` / `eval` kit) is configured.
- **Cache-aware LiteLLM pricing:** The proxy extracts exact token counts (fresh input, cache read, 5-minute and 1-hour cache writes, output, reasoning, and long-context tiers) from JSON and SSE streams and prices them from LiteLLM's table (fetched asynchronously, cached 24 hours locally, with an offline fallback). Unknown models record `usd: null` and `unpriced: true` instead of guessing.
- **Two-phase budget enforcement:** Before forwarding a call upstream, the proxy reserves a 300-second cost hold on the server across `run`, `team/<t>`, and `agent/<a>`. If `spent + held + estimate > limit`, the proxy returns `402 budget_exceeded` immediately. Waiting agents sleep cleanly and wake automatically if you raise the cap with `swarmory budget`.
- **Subscriptions (`--subscription`):** Uses `CLAUDE_CODE_OAUTH_TOKEN` and local `~/.codex/auth.json` (or `CODEX_AUTH_JSON`) with single-flight token refresh for up to 10 agents. Note two subscription details:
  - `--budget` still counts LiteLLM list-price dollars so API and subscription runs stay comparable; size `--budget` as you would for API keys, or pass `--budget none` to uncap.
  - With a ChatGPT Codex login, use `gpt-6-astra` or `gpt-6.1-sol` (`gpt-6.2-astra` requires an `OPENAI_API_KEY`).
- **Custom upstreams (`--upstream-proxy <url>`):** Routes OpenAI-compatible requests to vLLM, LiteLLM, or OpenRouter (defaulting to `$0.00` for self-hosted models).
- **Wire logging (`--record-llm`):** Opt-in flag that saves full raw HTTP request and response JSON to `runs/<run-id>/llm_calls/<agent>.jsonl`.

## Proxied external services

Add `[[proxy_service]]` blocks in `design.toml` to give agents controlled access to external HTTP APIs without exposing raw secrets inside sandboxes.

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

Agents call `$SWARMORY_PROXY_URL/svc/<name>/<path>` with `Authorization: Bearer $SWARMORY_PROXY_TOKEN` (streaming responses work for both REST APIs and remote HTTP/SSE MCP servers). Before forwarding a request, the proxy checks the agent token, `allow_methods`, `allow_paths`, the optional `agents` list, and per-agent rate limits. It then injects the secret from `secret_env` using `auth` (`bearer`, `header:<Name>`, `query:<param>`, or `none`), refuses internal token names, and does not follow upstream redirects. On `--sandbox modal`, Swarmory routes configured `secret_env` variables strictly into the Volume-free `proxy` function and blocks them from agent sandboxes.

## Local vs Modal sandboxes

| Aspect | `--sandbox local` | `--sandbox modal` |
| --- | --- | --- |
| Agent execution | Local OS subprocesses with isolated `HOME` and git clones | Ephemeral Modal Sandboxes, one container per agent |
| Network isolation | Host network | `outbound_domain_allowlist` locked to `proxy` and `server` only |
| Secrets in agents | None (agent and proxy tokens only) | None (zero Modal Secrets, zero Volume mounts) |
| Server storage | `runs/<run-id>/` on local disk | Local container storage with atomic backups to a temporary Modal Volume every 45 seconds and on shutdown |

### How `--sandbox modal` deploys

Install the Modal extra (`uv sync --extra modal`) and authenticate once with `modal token new`.

When you run `swarmory run ... --sandbox modal`, Swarmory deploys one temporary Modal App with two separate functions:

1. **`proxy`:** Autoscaling, Volume-free ASGI app holding only LLM credentials and the internal proxy token (`proxy_auth`).
2. **`server`:** Single-container (`max_containers=1`) ASGI app running `events.sqlite`, `traces/traces.sqlite`, and bare `store.git` on fast local storage. Only `server` mounts the temporary per-run Modal Volume (`swarmory-vol-<id>`).

If the `server` container restarts mid-run, it restores the latest atomic snapshot from the Volume, replays `events.sqlite` into memory, and continues. When the run finishes, your CLI downloads the exported run folder to `runs/<run-id>/`, stops the Modal App, and deletes the temporary Volume.

### Seed hygiene and skills

- Before building `store.git`, Swarmory keeps all normal project files (including `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) and strips only secrets (`.env`, `.env.*`, `*.pem`, `*.key`) and out-of-tree symlinks. Pass `--strip-agent-docs` if running on a third-party repo whose `AGENTS.md`/`CLAUDE.md` conflicts with your brief.
- Skills placed in `skills/*/SKILL.md` or `.agents/skills/*/SKILL.md` inside your repo link automatically into every agent's isolated `.claude/skills`, `.agents/skills`, and `.gemini/config/skills` directories at startup.

### Harbor jobs (`jobs` Extension)

The `jobs` Extension lets agents run [Harbor](https://github.com/laude-institute/harbor) verification tasks (`jobs.run`, `jobs.cancel`) pinned to their pushed commit SHA, including multi-container `docker-compose.yaml` and public-network tasks. Raw shell `cmd` execution is disabled by default (`allow_cmd = false`), host secret references (`$MODAL_*`, `$SWARMORY_*`) are blocked in task configs, model trials route through Swarmory's proxy using a per-job token, and Modal Harbor credentials stay isolated in a sibling `harbor_home` outside the task build directory.

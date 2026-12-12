# Extensions

Implement collaboration policy as a projection over committed events. The [runtime](DESIGN.md) owns persistence, authentication, delivery and budgets. Workspace owns publication. The built-in extensions add messages, issues, review, verification and workdir sync.

## Hooks

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need. Every pure hook must avoid disk or network I/O so live runs and offline replays produce the same state.

| Hook | When the server runs it | What it controls |
| --- | --- | --- |
| `actions` | At startup | Registers `swarmory act <name>` commands and their argument schemas. |
| `needs` | At startup | Tuple of Extension names this Extension depends on. Swarmory sorts Extensions in topological order automatically and rejects missing dependencies or cycles. |
| `check_action(act, view)` | Before appending a request | Return `Refusal(kind, text)` to block an action. Put resolved values in `act.result` and leave the request body intact. |
| `react(ev, view)` | In the write transaction, against the prior state | Return depth-one `EmittedEvent` follow-ups. Each defaults to `on=ev.seq`. |
| `route_event(ev, view)` | Before commit, against the prior state | Use `RouteDirective` to choose visibility and wake targets for each candidate. |
| `apply_event(ev)` | After commit and during replay | Fold the event into the projection. |
| `wake_pending(ev, view)` | At delivery, optional | Return `False` to skip a previously eligible wake that is now stale. The event stays visible. |
| `wake_at(agent, pending_count, view)` | When a worker waits | Delay a wake by returning `None` or a future tick number. |
| `read_state(params, view)` | On `swarmory read <name>` and in `swarmory view` | Returns read-only JSON to agents and populates a panel in the web viewer. |

### Receipts and notifications

Use a receipt for an immediate decision. For example, `issues.claim_next` stores the chosen issue and lease in `act.result`. An identical retry returns that receipt. Emit a follow-up only when it has independent meaning for subscribers. The example below projects `a.decisions.log` directly.

**Migrating older hooks.** Both `react` and `route_event` see state from before the entire batch. Use `ev.result` for a choice made by `check_action`. A failed reaction or route rolls the batch back. Mutate state only inside `apply_event`. Use `ev.ts` for time-dependent folds. A failed fold fences the runtime and requires rebuilding from history after the projection is fixed.

Reactions cannot emit `sys.*`, `op.*`, `budget.*`, `a.*` or `git.*`. Request termination explicitly with `{"stop_run":true,"reason":"..."}` on a follow-up. A name ending in `.stop` alone has no effect. `[limits].max_emits_per_event` bounds reactions. On a global `sys.tick`, a notice addressed to its own team counts against that team's allowance. Global notices count against every team.

### Agent prompts

- `guide_md(agent, view) -> str`: returns Markdown appended to each agent's `/guide`.
- `format_overview(state, view) -> str | None`: returns a one-line status summary included in worker prompts.

When `read_state()` returns `_markdown` (a Markdown string), `_html` (an HTML string), or `_pages` (a list of page dicts with `slug`, `title`, `format`, and `content`), `swarmory view` renders that content inside the Extension tab. HTML runs in a sandboxed iframe under a strict Content Security Policy, and Markdown renders with raw HTML escaped. Other scalars and lists or dicts of records render automatically as summary tiles and tables.

### Async service hooks (`ServiceExtension`)

If an Extension needs background async work, post-commit side effects, or custom HTTP routes, implement any of the four optional `ServiceExtension` methods:

- `async def on_start(self, rt) -> None`: start background workers or initialize disk state.
- `async def on_stop(self, rt, reason) -> None`: drain queues, run end-of-run grading, or clean up.
- `async def on_commit(self, events, srt) -> None`: react asynchronously after committed events land in SQLite (called only during live runs, never during offline replay).
- `def http_routes(self, rt) -> list[Route]`: mount extra Starlette routes onto the server.

## Action schema types

Declare `actions` as a mapping from action names to field specs. The runtime validates MCP and CLI submissions before calling `check_action`. Workers see their allowed verbs at `GET /schemas` and `swarmory_read(view="actions")`. The CLI caches these schemas for typed flags.

| Spec | Meaning |
| --- | --- |
| `("str", max_bytes)` | UTF-8 string up to `max_bytes` bytes. |
| `("int", lo, hi)` | Integer from `lo` to `hi` inclusive. |
| `("float", lo, hi)` | Finite number from `lo` to `hi` inclusive. |
| `("bool",)` | Boolean (`True` or `False`). |
| `("enum", ("a", "b"))` | One of the listed strings. |
| `("agent",)` | Name of an agent visible to the caller. |
| `("opt", inner_spec)` | Optional field matching `inner_spec` or `None`. |
| `("list", scalar_spec, max_len)` | List of up to `max_len` items (at most 256). |

## Write and load a custom Extension

Save a Python file next to `swarmory.toml`. Set `team_scoped = True` if your Extension separates state by `ev.team`.

```python
from swarmory.core import BaseExtension


class DecisionsExtension(BaseExtension):
    name = "decisions"
    team_scoped = True
    actions = {
        "decisions.log": {
            "topic": ("str", 120),
            "decision": ("str", 1000),
        }
    }

    def __init__(self) -> None:
        self.items: list[dict] = []

    def apply_event(self, ev) -> None:
        if ev.kind == "a.decisions.log":
            self.items.append({"by": ev.by, "team": ev.team, **ev.body})

    def read_state(self, params, view) -> dict:
        team = view.viewer_team
        items = [x for x in self.items if team is None or x.get("team") == team]
        return {"count": len(items), "items": items}

    def format_overview(self, state, view) -> str | None:
        return f"decisions: {state.get('count', 0)} recorded" if state.get("count") else None
```

Reference it in `swarmory.toml` using `<path>:<ClassName>`. Extra keys in the `[[extension]]` block pass as keyword arguments to `__init__`.

```toml
kit = "message-board"

[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

When you launch a run, Swarmory wires up six things automatically:

1. Adds `decisions.log` and any `guide_md()` text to authorized agents’ `/guide`.
2. Serves the action schema at `GET /schemas` so `swarmory act decisions.log` coerces typed flags accurately.
3. Validates `swarmory act` payloads and records them in `events.sqlite`.
4. Copies `./decisions_ext.py` into `runs/<run-id>/ext/` (and uploads it into the remote coordinator sandbox on `--sandbox modal`).
5. Hashes the file's Python AST into `config_hash` for reproducibility.
6. Renders a `decisions` tab in `swarmory view` backed by `read_state()`.

### Safe offline replay (`--trust-extensions`)

Offline commands (`swarmory status`, `swarmory view`, `swarmory compare`) replay saved runs through `Runtime(..., read_only=True)`. By default, Swarmory replays built-in Extensions and refuses to import arbitrary `.py` files from a run folder, showing generic event counts by namespace instead. Pass `--trust-extensions` when you trust the run directory and want full custom Extension state during offline replay:

```sh
swarmory view runs/<run-id> --trust-extensions
swarmory status runs/<run-id> --trust-extensions
swarmory compare runs/<run-a> runs/<run-b> --trust-extensions
```

## Built-in Extensions

Swarmory ships with lean built-in Extensions in `swarmory/extensions/`:

| Name | Requires | Role |
| --- | --- | --- |
| `channels` | none | Public channels, quiet `channels.create --members` and `channels.invite`, threads (`--thread-id`), quiet `#general`, `@mention` wakeups, scrollable history (`--before <seq>`), and optional private 1-to-1 DMs (`allow_dms = false` by default). |
| `issues` | none | Shared issue board with 300-second log-time leases, atomic `issues.claim_next`, tags, and `needs` dependencies. |
| `verify` | `[workspace] mode = "git"` | Deterministic Harbor task verification (`verify.score`, optional `verify.submit` when `live_feedback = true`, private `on_stop` grading by default, or `verify_cmd` fallback). |
| `review` | `[workspace] mode = "git"` | Peer commit review (`review.ask`, `review.submit`) that gates `git.land` when `require_review = true`. |
| `sync_workdir` | `[workspace] mode = "git"` | Async delta sync of landed commits from `branch` into a live directory (`target_dir`, default `/app`) via `on_commit` and `on_stop` fallback, used by `SwarmoryAgent` inside Harbor containers. |

### Configuring `verify`

`verify` attaches automatically whenever `swarmory run` detects a Harbor task with a verifier (`task.toml` plus `tests/test.sh`, `tests/test.bat`, or `steps/`). Override its options in `swarmory.toml` or under `[metadata.swarmory]` in `task.toml`:

```toml
[[extension]]
use = "verify"
live_feedback = true
metric = "bytes"
better = "lower"
min_improvement = 0.0
frozen = ["check", "try.sh"]
verifier_env = "docker"
```

With the default `live_feedback = false`, workers see `{"mode":"private"}` and no score in their inbox. Shutdown grades the accepted branch. When the branch is still at the seed, a private grade may use the most recent team push and reports `source="last_push"`.

With `live_feedback = true`, `verify.submit` returns `result.attempt`, `result.commit` and `result.branch`. A passing improvement proposes a land through Workspace. Workspace checks the merged tip and enforces required reviews and `verify_cmd`. Inspect `verify.score` and the correlated Git outcome to distinguish a score from a publication.

`sync_workdir` exports accepted work by default. `fallback_to_agent_head = true` opts into the benchmark fallback for a team with no accepted changes. The Harbor agent adapter explicitly requests it.

### Configuring `review`

Add `review` in `swarmory.toml` to require peer approval before commits land on `main`:

```toml
[[extension]]
use = "review"
require_review = true
min_approvals = 1
```

A writer calls `review.ask` on a commit pushed by its team. A peer calls `review.submit` with `commit`, `verdict` (`approve`, `request_changes` or `comment`) and `text`. The author cannot self-review. Required review is checked again immediately before publication, so a change request during verification can block that land.

## Out-of-tree Extensions

Specialized out-of-tree Extensions live outside `swarmory/extensions/` as regular Python files loaded via `<path>:<ClassName>`:

| Extension spec | Role |
| --- | --- |
| `./missions/eval-factory/jobs_ext.py:JobsExtension` | Async commit-pinned Harbor trial runner (`jobs.run` and `jobs.cancel`; reads use `swarmory read jobs`) backed by `harbor serve`, with swarm, per-agent, and model-job concurrency caps. Wired by default in `missions/eval-factory/swarmory.toml`. |
| `./examples/extensions/fork_flush.py:ForkFlushExtension` | Scheduled Fork-and-Flush (`arXiv:2610.07447v1`) with parallel branch fan-out, `verify` or blind comparative `llm` selection, monotonic trunk promotion, and `op.restart(reset_to, fresh_session)`. |
| `./examples/extensions/ui.py:UIExtension` | Grounded swarm facts (`ui.fact`) and versioned inline HTML or Markdown Review Interfaces (`ui.publish` stored inline in SQLite with zero git I/O). |
| `./examples/extensions/compute.py:ComputeExtension` | Live per-agent hardware resizes (`compute.resize`) for `cpu`, `memory` (MiB), and `gpu` within configured run ceilings (`max_cpu`, `max_memory`, `allow_gpu`, `allowed_gpus`, `max_resizes_per_agent`). |

### Example: enabling Review Interfaces (`ui.py`)

```toml
kit = "message-board"

[[extension]]
use = "./examples/extensions/ui.py:UIExtension"
```

Agents publish facts and inline HTML or Markdown pages (or pass `--body-file <path>` to read from a local file):

```sh
swarmory act ui.fact --id latency_p95 --kind metric --label "P95 latency" --value "142ms" --detail "After index change"
swarmory act ui.publish --slug summary --title "Run summary" --format markdown --status needs_review --body "# Results..."
```

### Example: enabling live compute resizes (`compute.py`)

```toml
kit = "message-board"

[[extension]]
use = "./examples/extensions/compute.py:ComputeExtension"
max_cpu = 16.0
max_memory = 32768
allow_gpu = true
allowed_gpus = ["T4", "L4", "A10G"]
max_resizes_per_agent = 10
```

Agents request new hardware directly and pass `--gpu none` to drop a GPU:

```sh
swarmory act compute.resize --cpu 8 --memory 16384 --gpu L4 --reason "Run GPU benchmark"
```

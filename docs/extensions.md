# Extensions

Implement collaboration policy as a projection over committed events. The [runtime](DESIGN.md) owns persistence, authentication, delivery and budgets. The default `team` kit enables messaging and Git; add `board`, `task-board`, `review`, `verify`, or custom plugins via `plugins = [...]`. Review, verification, and workdir sync depend on Git.

## Hooks

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need. Every pure hook must avoid disk or network I/O so live runs and offline replays produce the same state.

| Hook | When the server runs it | What it controls |
| --- | --- | --- |
| `actions` | At startup | Registers `swarmory act <name>` commands and their argument schemas. |
| `needs` | At startup | Tuple of Extension names this Extension depends on. Swarmory sorts Extensions in topological order automatically and rejects missing dependencies or cycles. |
| `allows_action(agent, action)` | When listing or authorizing actions | Return whether this agent can use a verb owned by your extension. The runtime also enforces the agent’s allowlist. Use `view.can_act(name, verb)` for guide text and wake targets. |
| `replay_fields` | When recording `sys.boot` | Optional tuple of public constructor settings that an event-only reader needs. Never include credentials, paths or callables. |
| `check_action(act, view)` | Before appending a request | Return `Refusal(kind, text)` to block an action. Put resolved values in `act.result` and leave the request body intact. |
| `react(ev, view)` | In the write transaction, against the prior state | Return depth-one `EmittedEvent` follow-ups. Each defaults to `on=ev.seq`. |
| `route_event(ev, view)` | Before commit, against the prior state | Use `RouteDirective` to choose visibility and wake targets for each candidate. |
| `apply_event(ev)` | After commit and during replay | Fold the event into the projection. |
| `wake_pending(ev, view)` | At delivery, optional | Return `False` to skip a previously eligible wake that is now stale. The event stays visible. |
| `wake_at(agent, pending_count, view)` | When a worker waits | Delay a wake by returning `None` or a future tick number. |
| `has_pending_work()` | When `stop_when_idle` checks quiescence | Return `True` while background rounds, timers, or deferred orchestration remain (default `False`). |
| `read_state(params, view)` | On `swarmory read <name>` and in `swarmory view` | Returns read-only JSON to agents and populates a panel in the web viewer. |

### Receipts and notifications

Use a receipt for an immediate decision. For example, `task-board.claim_next` stores the chosen issue and lease in `act.result`. An identical retry returns that receipt. Emit a follow-up only when it has independent meaning for subscribers. The example below projects `a.decisions.log` directly.

**Hook ordering.** Both `react` and `route_event` see state from before the entire batch. Use `ev.result` for a choice made by `check_action`. A failed reaction or route rolls the batch back. Mutate state only inside `apply_event`. Use `ev.ts` for time-dependent folds. A failed fold fences the runtime and requires rebuilding from history after the projection is fixed.

Each extension can emit reactions only in its own namespace. For example, `decisions` can emit `decisions.recorded`. The runtime reserves `sys.*`, `op.*`, `budget.*` and `a.*`. Request termination explicitly with `{"stop_run":true,"reason":"..."}` on a follow-up. A name ending in `.stop` alone has no effect. `[limits].max_emits_per_event` bounds reactions. On a global `sys.tick`, a notice addressed to its own team counts against that team's allowance. Global notices count against every team.

### Agent prompts

- `guide_md(agent, view) -> str`: returns Markdown appended to each agent's `/guide`.
- `format_overview(state, view) -> str | None`: returns a one-line status summary included in worker prompts.

When `read_state()` returns `_markdown` (a Markdown string), `_html` (an HTML string), or `_pages` (a list of page dicts with `slug`, `title`, `format`, and `content`), `swarmory view` renders that content inside the Extension tab. HTML runs in a sandboxed iframe under a strict Content Security Policy, and Markdown renders with raw HTML escaped. Other scalars and lists or dicts of records render automatically as summary tiles and tables.

### Async service hooks (`ServiceExtension`)

If an Extension needs background async work, post-commit side effects, or custom HTTP routes, implement any of the four optional `ServiceExtension` methods:

- `async def on_start(self, rt) -> None`: start background workers or initialize disk state.
- `async def on_stop(self, rt, reason) -> None`: drain queues, run end-of-run grading, or clean up.
- `async def on_commit(self, events, srt) -> None` runs after the transaction succeeds. The server binds the event loop. Callbacks can overlap, so read current state before writing to an external system. Use `on_start` to resume unfinished work after a restart. Offline readers call only the fold and read hooks.
- `def http_routes(self, rt) -> list[Route]`: mount extra Starlette routes onto the server.

## Action schema types

Declare `actions` as a mapping from local names to **standard JSON Schema objects** (`{"type": "object", "properties": {...}, "required": [...]}`) — the exact same format used by MCP `inputSchema`. Compact legacy tuple specs are also supported.

```python
actions = {
	"log": {
		"type": "object",
		"description": "Record a team decision.",
		"required": ["topic", "decision"],
		"properties": {
			"topic": {"type": "string", "maxLength": 120},
			"decision": {"type": "string", "maxLength": 1000},
			"tags": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
		},
	}
}
```

For example, `log` on `decisions` registers `decisions.log` and automatically exposes `decisions_log` as a native MCP tool (with its description and JSON Schema preserved verbatim). The runtime validates MCP and CLI submissions before calling `check_action`, and workers see their allowed schemas at `GET /schemas` and `swarmory_read(view="actions")`.

Legacy tuple specs (`("str", max_bytes)`, `("int", lo, hi)`, `("float", lo, hi)`, `("bool",)`, `("enum", (...))`, `("agent",)`, `("opt", inner)`, `("list", item, max_len)`) remain supported for existing plugins.

## Write and load a custom extension

Save a Python file next to `swarmory.toml`. Import shared helpers from `swarmory.core`. For a separate data structure per team, subclass `TeamScopedExtension` and pass a state factory to its constructor.

```python
from swarmory.core import BaseExtension


class DecisionsExtension(BaseExtension):
	name = "decisions"
	team_scoped = True
	actions = {
		"log": {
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
kit = "team"

[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

Swarmory copies the extension into the run directory. On Modal, it also uploads the file to the coordinator. The configuration hash includes the Python syntax tree.

Workers with access to `decisions.log` see the action in their guide. They can inspect the schema with `swarmory_read` and submit a decision with `swarmory_act`. The viewer reads the same decisions through `read_state`.

### Safe offline replay (`--trust-extensions`)

An event-only archive records the team branches, enabled extension names and public replay settings in `sys.boot`. The reader can rebuild built-in views from this record alone. Custom code still needs a trusted configuration and its source.

Offline commands (`swarmory status`, `swarmory view`, `swarmory compare`) replay saved runs through `Runtime(..., read_only=True)`. By default, Swarmory replays built-in extensions and refuses to import arbitrary `.py` files from a run folder, showing generic event counts by namespace instead. Pass `--trust-extensions` when you trust the run directory and want full custom Extension state during offline replay:

```sh
swarmory view runs/<run-id> --trust-extensions
swarmory status runs/<run-id> --trust-extensions
swarmory compare runs/<run-a> runs/<run-b> --trust-extensions
```

## Built-in extensions

The [registry](../swarmory/extensions/__init__.py) loads these built-ins.

| Name | Requires | Role |
| --- | --- | --- |
| [Git](../swarmory/extensions/git.py) (`git`) | none | Serve a private remote, merge approved changes into team branches, and optionally export `default_branch` to `export_dir` on stop (runs after dependent extensions like `fork_flush`). |
| Message Board (`message-board`) | none | Direct `send_message` / `read_messages`, `@mention` wakeups, `topology` (`"mesh"`, `"star"` with `hub`, or `"none"`), `wake_on_message` (`delivery = "pull"`), DMs (`allow_dms`), and optional extra channels (`channels = true`). |
| Findings Board (`board`) | none | Quiet structured findings/metrics board (`board.publish` / `publish_finding`, `read_board`) indexed by `topic` with optional `metrics` and `commit` — zero wakeup noise. |
| Task Board (`task-board`) | none | Tickets (`open_task`, `claim_task`, `release_task`, `close_task`, `list_tasks`) with 300-second log-time leases, atomic `claim_next`, tags, and `needs` dependencies. |
| `verify` | Git | Deterministic Harbor task verification (`verify.score`, optional `verify.submit` when `live_feedback = true`, private `on_stop` grading by default, local execution when `SWARMORY_IN_CONTAINER=1`, or `verify_cmd` fallback). |
| `review` | Git | Peer commit review (`review.ask`, `review.submit`) that gates `git.merge` when `require_review = true`. |
| `sync_workdir` | Git | Live per-merge delta sync from `branch` into a directory (`target_dir`, default `/app`); for end-of-run export only, prefer `git` with `export_dir`. |

Every action registered by a built-in or custom plugin is automatically exposed as a typed native MCP tool inside workers (`publish_finding`, `claim_task`, `git_merge`, or `<ext>_<verb>` for custom plugins), and every plugin implementing `read_state()` automatically exposes a native read MCP tool (`read_board`, `list_tasks`, `git_status`, `read_<ext>`, or a custom `read_tool = {"name": ..., "description": ..., "inputSchema": ...}` spec) alongside `swarmory_act` and `swarmory_read`.

Use the same extension name in `use`, `needs`, `view.ext()`, state reads and actions. For example, a merge policy declares `needs = ("git",)` and checks `git.merge`. The Git extension resolves the full commit before the policy runs. See [how publication works](DESIGN.md#git-is-the-publication-boundary).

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

With `live_feedback = true`, `verify.submit` returns `result.attempt`, `result.commit` and `result.branch`. A passing improvement proposes a merge through Git. Git checks the merged tip and enforces required reviews and `verify_cmd`. Inspect `verify.score` and the correlated Git outcome to distinguish a score from a publication. If a combined tree fails grading, `git.merge_failed.rejected_tip` identifies it. The score records that tree in `commit` and the original proposal in `candidate`. The branch stays at its previous tip.

`sync_workdir` exports accepted work by default. `fallback_to_agent_head = true` opts into the benchmark fallback for a team with no accepted changes. The Harbor agent adapter explicitly requests it.

To require scored submissions, give the writer Git write access and include `verify.submit` in its allowed actions while omitting `git.merge`. The writer can push and submit. Git rechecks the original permission, review policy and branch tip before publishing. A read-only reviewer can fetch and approve without being able to push, submit for scoring or merge.

### Configuring `review`

Add `review` in `swarmory.toml` to require peer approval before merging into `main`.

```toml
[[extension]]
use = "review"
require_review = true
min_approvals = 1
```

A writer calls `review.ask` on a commit pushed by its team. A peer calls `review.submit` with `commit`, `verdict` (`approve`, `request_changes` or `comment`) and `text`. The author cannot self-review. Required review is checked again immediately before publication, so a change request during verification can block that merge.

## External extensions

Specialized out-of-tree Extensions live outside `swarmory/extensions/` as regular Python files loaded via `<path>:<ClassName>`:

| Extension spec | Role |
| --- | --- |
| `./missions/eval-factory/jobs_ext.py:JobsExtension` | Async commit-pinned Harbor trial runner (`jobs.run` and `jobs.cancel`; reads use `swarmory read jobs`) backed by `harbor serve`, with swarm, per-agent, and model-job concurrency caps. Wired by default in `missions/eval-factory/swarmory.toml`. |
| `./examples/extensions/fork_flush.py:ForkFlushExtension` | Scheduled Fork-and-Flush (`arXiv:2610.07447v1`) with parallel branch fan-out, `verify` or blind comparative `llm` selection, monotonic trunk promotion, and `op.restart(reset_to, fresh_session)`. |
| `./examples/extensions/ui.py:UIExtension` | Grounded swarm facts (`ui.fact`) and versioned inline HTML or Markdown Review Interfaces (`ui.publish` stored inline in SQLite with zero git I/O). |
| `./examples/extensions/compute.py:ComputeExtension` | Live per-agent hardware resizes (`compute.resize`) for `cpu`, `memory` (MiB), and `gpu` within configured run ceilings (`max_cpu`, `max_memory`, `allow_gpu`, `allowed_gpus`, `max_resizes_per_agent`). |

### Example: enabling Review Interfaces (`ui.py`)

```toml
kit = "team"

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
kit = "team"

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

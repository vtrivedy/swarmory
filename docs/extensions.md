# Extensions

Every coordination feature in Swarmory is an Extension. The core in `swarmory/core/` handles the SQLite event log, cursors, signed auth tokens, budgets, winddown notices, and replay, paired with the core Workspace service in `swarmory/workspace.py` (`git`, `shared`, or `none`). Built-in Extensions (`channels`, `issues`, `verify`, `review`, `sync_workdir`) use the exact same Python interface as any custom file you write yourself, with zero special cases outside `swarmory/extensions/`.

## Hooks

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need. Every pure hook must avoid disk or network I/O so live runs and offline replays produce the same state.

| Hook | When the server runs it | What it controls |
| --- | --- | --- |
| `actions` | At startup | Registers `swarmory act <name>` commands and their argument schemas. |
| `needs` | At startup | Tuple of Extension names this Extension depends on. Swarmory sorts Extensions in topological order automatically and rejects missing dependencies or cycles. |
| `apply_event(ev)` | After every commit and during replay | Updates your Extension's in-memory state from the event log. Must be pure. |
| `check_action(act, view)` | Before saving an action | Approves or blocks any action, including actions from other Extensions. Return `Refusal(kind, text)` to reject. |
| `route_event(ev, view)` | Right after commit | Sets which topics see the event and which agents wake up (`RouteDirective`). |
| `wake_at(agent, pending_count, view)` | When an agent polls `/deliver` | Delays wakeups by returning `None` or a future tick number. |
| `react(ev, view)` | Right after `apply_event` | Appends follow-up `EmittedEvent` items. Limited to depth 1 so Extensions cannot loop. |
| `read_state(params, view)` | On `swarmory read <name>` and in `swarmory view` | Returns read-only JSON to agents and populates a panel in the web viewer. |

Two optional hooks customize agent prompts without editing Swarmory core:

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

Declare `actions` as a dict mapping action names to field specs. Core validates every incoming `swarmory act` payload against this schema before calling `check_action()`. The server exposes all registered schemas at `GET /schemas`. Inside sandboxes, `swarmory act` caches them in `$SWARMORY_DIR/schemas.json` so custom `--int`, `--bool`, `--float`, and `--list` flags coerce cleanly without editing the CLI.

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
from swarmory.core import BaseExtension, EmittedEvent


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
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def react(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [
                EmittedEvent(
                    kind="decisions.recorded",
                    team=ev.team,
                    body={"by": ev.by, "team": ev.team, **ev.body},
                )
            ]
        return []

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

1. Adds `decisions.log` and any `guide_md()` text to every agent's `/guide`.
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

When `live_feedback = false` (the default), `verify` exposes zero agent actions, keeps `verify.score` out of `event_topics`, redacts agent `read_state()` calls to `{"mode": "private"}`, and grades each team's landed tip in `on_stop`. When `live_feedback = true`, agents call `swarmory act verify.submit [--commit <sha>] [--note "..."]` and receive numeric scores only.

### Configuring `review`

Add `review` in `swarmory.toml` to require peer approval before commits land on `main`:

```toml
[[extension]]
use = "review"
require_review = true
min_approvals = 1
```

Agents request review with `swarmory act review.ask --commit <sha>` and submit verdicts (`approve`, `request_changes`, `comment`) with `swarmory act review.submit`. Self-reviews and commits with open change requests are blocked automatically.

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

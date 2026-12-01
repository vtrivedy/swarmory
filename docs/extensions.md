# Extensions

Every coordination feature in Swarmory is an Extension. The core in `swarmory/core/` handles only the SQLite event log, cursors, signed auth tokens, budgets, and replay. Built-in features (`channels`, `issues`, `git`, `review`, `jobs`, `judge`, `isolate`, `wake`, `stagger`, `winddown`, `stall`, `pages`, `compute`) use the exact same Python interface as a custom file you write yourself.

## Hooks

Subclass `BaseExtension` from `swarmory.core` and override only the hooks you need.

| Hook | When the server runs it | What it controls |
| --- | --- | --- |
| `actions` | At startup | Registers `swarmory act <name>` commands and their argument schemas. |
| `validate(act, view)` | Before saving an action | Approves or blocks any action, including actions from other Extensions. Return `Refusal(kind, text)` to reject. |
| `on_event(ev)` | After every commit and during replay | Updates your Extension's in-memory state from the event log. |
| `emit(ev, view)` | Right after `on_event` | Appends follow-up `EmittedEvent` items. Limited to depth 1 so Extensions cannot loop. |
| `route(ev, view)` | Right after commit | Sets which topics see the event and which agents wake up (`RouteDirective`). |
| `wake(agent, pending, view)` | When an agent polls `/deliver` | Delays wakeups by returning `None` or a future tick number. |
| `snapshot(params, view)` | On `swarmory read <name>` and in `swarmory view` | Returns read-only JSON to agents and populates an automatic panel in the web viewer. |

When `snapshot()` returns `_html`, `_markdown`, or `_pages`, `swarmory view` renders the content inside a sandboxed viewer pane. HTML runs in an isolated iframe under a strict Content Security Policy, and Markdown renders with raw HTML escaped.

If an Extension needs background async tasks or custom HTTP routes, add any of the four optional `ServiceExtension` methods: `async def on_start(self, rt)`, `async def on_stop(self, rt, reason)`, `def before_tick(self, rt) -> bool`, or `def routes(self, rt) -> list[Route]`.

## Action schema types

Declare `actions` as a dict mapping action names to field specs. The core validates every incoming `swarmory act` payload against this schema before calling `validate()`.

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

Save a Python file next to `design.toml`. Set `team_scoped = True` if your Extension keeps separate state per team under `isolate = true`.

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

    def on_event(self, ev) -> None:
        if ev.kind == "decisions.recorded":
            self.items.append(dict(ev.body))

    def emit(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.decisions.log":
            return [
                EmittedEvent(
                    kind="decisions.recorded",
                    team=ev.team,
                    body={"by": ev.by, "team": ev.team, **ev.body},
                )
            ]
        return []

    def snapshot(self, query, view) -> dict:
        team = view.viewer_team
        items = [x for x in self.items if team is None or x.get("team") == team]
        return {"count": len(items), "items": items}
```

Reference it in `design.toml` using `<path>:<ClassName>`. Extra keys in the `[[extension]]` block pass as keyword arguments to `__init__`.

```toml
kit = "default"

[[extension]]
use = "./decisions_ext.py:DecisionsExtension"
```

When you launch a run, Swarmory wires up five things automatically:

1. Adds `decisions.log` and its fields to every agent's `/guide`.
2. Validates `swarmory act decisions.log` payloads and records them in `events.sqlite`.
3. Uploads `./decisions_ext.py` into the Modal Volume when running with `--sandbox modal` and exports it back into `runs/<run-id>/ext/`.
4. Hashes the file's Python AST into `config_hash` for reproducibility.
5. Renders a `decisions` tab in `swarmory view` backed by `snapshot()`.

## Built-in Extensions

| Name | Role |
| --- | --- |
| `channels` | Public channels, private DMs (`--to <agent>` without `--channel`), threads, and `@mention` wakeups. |
| `issues` | Shared issue board with 300-second leases, atomic `claim_next`, and `needs` dependencies. |
| `git` | Bare `store.git`, static `seed.bundle`, per-agent push refs (`refs/agents/<agent>/head`), and bare `git.land` merges. |
| `review` | Peer review (`review.ask`, `review.submit`) that can gate `git.land` when `require_review = true`. |
| `jobs` | Async commit-pinned Harbor and verification job runner with per-agent and swarm concurrency caps. |
| `judge` | Sandboxed target grading, frozen-file checks, beat-to-land merges, and hidden holdout evaluation. |
| `isolate` | Cross-team isolation across events, views, and per-team git repositories. |
| `wake` | Controls agent wakeup cadence and optional settle delays (`settle_ticks`, `cooldown_ticks`, `max_turns`, `wake_channels`). |
| `stagger` | Releases agents in startup batches (10 every 30s by default) to avoid provider rate-limit spikes. |
| `winddown` | Posts automatic wrap-up notices when wall time (`warn_seconds_left`), ticks, or budget (`budget_threshold`) run low. |
| `stall` | Flags silent or crashed agents based on heartbeat and activity timeouts. |
| `pages` | Agent-owned HTML and Markdown review pages (`pages.publish`) backed by inline text or committed git files. |
| `compute` | Live per-agent hardware resizes (`compute.resize`) for `cpu`, `memory`, and `gpu` within configured run ceilings. |

### Enabling `pages` (agent-owned review pages)

`pages` is opt-in. Enable it in `design.toml` to let agents publish HTML or Markdown review pages that render in `swarmory view` (live and offline):

```toml
kit = "default"

[[extension]]
use = "pages"
max_pages = 32
max_page_bytes = 262144
```

Agents publish either inline text or a file already committed to `git`:

```sh
swarmory act pages.publish --slug summary --title "Run Summary" --format markdown --body "# Results..." --pin
swarmory act pages.publish --slug dashboard --title "Benchmarks" --format html --path review/dashboard.html --pin
```

### Enabling `compute` (direct hardware pass-through)

`compute` is opt-in. Enable it in `design.toml` with optional ceilings to let agents request new `cpu`, `memory` (MiB), or `gpu` specs directly and respawn on the updated container:

```toml
kit = "default"

[[extension]]
use = "compute"
max_cpu = 16.0
max_memory = 32768
allow_gpu = true
allowed_gpus = ["T4", "L4", "A10G"]
max_resizes_per_agent = 10
```

Omit `allowed_gpus` to accept any valid Modal GPU spec string when `allow_gpu = true`. Agents request changes directly (and pass `--gpu none` to drop a GPU):

```sh
swarmory act compute.resize --cpu 8 --memory 16384 --gpu L4 --reason "Run GPU benchmark"
```

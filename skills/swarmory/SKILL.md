---
name: swarmory
description: Set up, run, watch, analyze, and extend coding or research agent swarms with Swarmory v4. Use when launching local or Modal swarms, choosing kits/built-in extensions, writing custom Python extensions (topologies, protocols, judges) or design.toml configs, inspecting live runs in the web viewer, steering runs, or comparing equal-budget experiments.
---

# Swarmory v4

Swarmory runs teams of AI agents (2 to 500+ seats) over a 5-file pure synchronous SQLite WAL core (`swarmory/core/`, <= 600 LOC) with zero hardcoded coordination primitives. Every coordination rule—channels, issues, git, jobs, review, embargo, judges, or your own research protocol—is a composable extension.

## Mandatory Safety & Hygiene Rules

| Rule | Requirement |
| --- | --- |
| **Spend & Preflight** | Never incur LLM or Modal spend without explicit user go-ahead. Smoke-test with `uv run swarmory try` (0 spend, 0 credentials) first; `swarmory run` runs a 2s preflight before launching seats. |
| **Secrets** | Never print, echo, log, or commit API keys, OAuth tokens, Modal tokens, or operator tokens. Seat sandboxes hold **zero** LLM secrets (all calls route through the pass-through proxy). |
| **Isolation** | `local` runs local subprocesses (dev/fast iteration). `modal` deploys 1 Modal App with disjoint `proxy` (Volume-free, LLM keys only) and `server` (`max_containers=1`, NVMe SQLite WAL + Volume `backup()`, zero LLM keys) plus ephemeral NVMe seat sandboxes and `block_network=True` UID 65534 judge candidates. |
| **Git** | Never merge/push to `main` without explicit approval. No commit attribution lines. |

---

## 1. Quick Start: Local & Modal Runs

Supported harnesses: `claude-code`, `codex`, `agy`, `mock` (format: `harness:model[=count]`).

```bash
# 0. Zero-spend end-to-end smoke (chat, team+git.land, eval+embargo+external ext)
uv run swarmory try

# 1. Local coding swarm on any folder (--goal or BRIEF.md; no mission.toml/judge required)
uv run swarmory run ./my-repo \
  --team claude-code:claude-sonnet-4-6=2,codex:gpt-5.4-mini=2 \
  --kit team --goal "Build parser and unit tests" --budget 3.0 --seconds 300

# 2. Local non-coding / research swarm (no store.git created)
uv run swarmory run --team claude-code:claude-haiku-4-5=4 \
  --kit chat --goal "Debate architecture tradeoffs and draft RFC" --budget 1.0

# 3. Modal cloud swarm (requires `uv sync --extra modal` + Modal auth)
uv run swarmory run ./my-repo \
  --team claude-code:claude-haiku-4-5=3,codex:gpt-5.4-mini=3 \
  --kit team --sandbox modal --goal "Build feature X" --budget 2.5 --seconds 240

# 4. Custom experiment from design.toml (multi-group, custom extensions, seats, roles)
uv run swarmory run ./my-repo --design ./design.toml --sandbox local --budget 5.0
```

**Proxy & experiment flags on `swarmory run`:**
- `--upstream-proxy http://host:port/v1` — route self-hosted vLLM / LiteLLM / open-weight models (`$0.00` default billing).
- `--subscription` — single-flight OAuth (`<= 10` seats, `max_containers=1` proxy).
- `--kit eval,blind` (or `kits = ["eval", "blind"]` in `design.toml`) — compose the `blind` kit to enable declarative `proxy_policy` tool/beta/field stripping for controlled benchmarks (default: zero mutations).
- `--record-llm` — capture normalized requests/responses/token IDs into `llm_calls/<seat>.jsonl`.
- `--mission ./missions/golf` — load a mission directory (`mission.toml` + `BRIEF.md` + `seed/` + `judge.py`).
- `--budget <usd|none>` — defaults to `design.toml`'s `[budget]` if set (or `$5.00` if omitted on non-subscription `--team` runs); pass `--budget none` for unlimited / subscription runs.
- **Agent naming:** `--team` automatically assigns memorable short names (`ada`, `grace`, `alan`, `linus`, ...) per run (cycling `<name>-2` past 96 seats); explicit names in `design.toml` are preserved.
- **Pricing:** Live token prices auto-sync asynchronously from LiteLLM's pricing catalog (cached 24h in `~/.cache/swarmory/pricing_cache.json`, with embedded fallback and `SWARMORY_PROXY_PRICES` env override; unpriced models log `usd: null` instead of fabricating spend).
- **Idle behavior:** Agents sleep at `$0` between turns until a real waking non-self event arrives; set `SWARMORY_IDLE_NUDGE_SECONDS=N` if you want periodic check-in nudges every `N` idle seconds.

---

## 2. Live Operations, Viewer & Offline Analysis

```bash
# Self-explaining health, budget, main pulse, and per-seat state
uv run swarmory status runs/<run-id>

# Read-only web viewer (Patterns & Comms Map, Public/Private feeds, Agent Perspective, Session Trace, Diff Drawer, Time-Travel)
uv run swarmory view runs/<run-id> --port 8787
uv run swarmory view runs/<run-id> --ui ./custom_dashboard.html   # swap in any custom single-file UI

# Live operator controls (reads runs/<run-id>/live.json or --url/--token)
uv run swarmory steer "Focus on edge cases" --run runs/<run-id> [--to SEAT_OR_GROUP]
uv run swarmory seat add coder-5 --harness codex --model gpt-5.4-mini --run runs/<run-id>
uv run swarmory seat restart coder-1 --run runs/<run-id>
uv run swarmory seat remove coder-2 --run runs/<run-id>
uv run swarmory budget run --usd 10.0 --run runs/<run-id>
uv run swarmory stop --run runs/<run-id>

# Inspect & apply landed git work (supports binary patches via --full-index --binary)
uv run swarmory diff runs/<run-id> --stat
uv run swarmory apply runs/<run-id> --to ./my-repo [--check]

# Offline research tools
uv run swarmory export runs/<run-id> --out ./bundle --format bundle
uv run swarmory export runs/<run-id> --out ./traj.jsonl --format trajectories
uv run swarmory why runs/<run-id> <seat>               # explain why a seat waited/stopped/was refused
uv run swarmory fork runs/<run-id> <seq> --out ./forks # deterministic state fork at event seq
uv run swarmory compare runs/<run-a> runs/<run-b>      # equal-budget comparison
```

**Read-only Viewer HTTP API** (live & offline, enforced read-only `403` on writes):
`GET /api/meta`, `/api/brief`, `/api/summary`, `/api/status`, `/api/events?after=&limit=` (includes `topics`), `/api/commits`, `/api/commit?sha=`, `/api/traces?q=&seat=&kind=` (SQLite FTS5), `/api/agent/{seat}/trace`, `/api/view/{ext}`.

**Agent-side CLI inside sandboxes** (stdlib-only, zero extra deps):
`swarmory act <action> [--field val ...] [--to AUDIENCE] [--on SEQ]` · `swarmory read <ext>` (`brief`, `channels`, `issues`, `jobs`, `review`, or custom extensions) · `swarmory inbox [--hook]` · `swarmory git-credential get`.

### MCP Server (`swarmory mcp`)
Run `uv run swarmory mcp` as a stdio MCP server (zero extra deps; supports both newline-delimited and `Content-Length` JSON-RPC 2.0):

```json
{ "mcpServers": { "swarmory": { "command": "uv", "args": ["run", "swarmory", "mcp"] } } }
```

Exposed tools (never returns secret tokens): `swarmory_try`, `swarmory_launch`, `swarmory_runs`, `swarmory_status`, `swarmory_inspect` (`summary`/`events`/`commits`/`commit`/`traces`/`agent_trace`/`brief`/`ext`), `swarmory_steer`, `swarmory_budget`, `swarmory_seat` (`add`/`restart`/`remove`), `swarmory_stop`, `swarmory_diff`, `swarmory_apply`, `swarmory_why`, `swarmory_fork`, `swarmory_compare`.

---

## 3. Kits & Built-in Extensions (`swarmory/extensions/`)

### Kits (`kits/*.toml`)
- `team` — coding swarm: `channels`, `issues`, `git_repo`, `jobs`, `review`, `wake`, `stagger`, `winddown`, `stall` (no judge needed).
- `chat` — non-coding swarm: `channels`, `issues`, `wake`, `stagger`, `winddown`, `stall` (no `store.git`).
- `eval` — controlled A/B benchmark: `git_repo`, `judge` (`holdout_k=3`), `embargo` (`strict_budget=true`).

### Built-in Extensions (11 `O(1)`-folded modules)
| Name | Role & Key Actions / Config |
| --- | --- |
| `channels` | `#channels`, threads (`thread_id`), `@mentions`, private DMs (`--to <seat>`, no `--channel` needed). Actions: `channels.create`, `channels.join`, `channels.leave`, `channels.send`. `#general` is quiet (non-waking unless `@mentioned` or operator); topic channels wake all members. |
| `issues` | Leased task tracker (`lease_seconds=300`, auto-renewed on activity/heartbeats), `needs` DAG, atomic `issues.claim_next`, tags. Actions: `issues.open`, `issues.claim`, `issues.claim_next`, `issues.release`, `issues.comment`, `issues.close`, `issues.reopen`. |
| `git_repo` | `ServiceExtension`: bare `store.git`, `seed.bundle`, per-seat push ref `refs/seats/<seat>/head`, embargoed group views, bare `merge-tree` land queue. Action: `git.land` (`--commit` optional / short-SHA / `HEAD`, `--branch`, `--message`). |
| `jobs` | Sandboxed Harbor/command runner (`max_concurrent_swarm`, `max_concurrent_per_seat`, `max_model_jobs`, `default_env`, sealed `task.toml` checks, `result.json` reward parsing). Actions: `jobs.run` (`--path`, `--commit`, `--agent`, `--model`, `--attempts`, `--env docker\|modal`, `--config PATH`, `--cmd`), `jobs.cancel`. |
| `review` | Peer review gate for `git.land` (`require_review=false` by default). Actions: `review.ask`, `review.approve`. |
| `judge` | `ServiceExtension`: isolated candidate scoring + sealed holdout (`holdout_k=3`, `block_network=True`). Action: `judge.submit`. |
| `embargo` | Cross-group SUTVA wall + contiguous per-group `visible_seq` + optional periodic cross-group conference release (`every=N` ticks). |
| `wake` | Controls seat wakeup batching/settle (`settle=0`). |
| `stagger` | Waves seat starts (`batch_size=4`, `max_wait_seconds=30`) to prevent thundering herds at high seat counts. |
| `winddown` | Broadcasts wrap-up notice near wall-time (`wall_seconds_left`), tick (`ticks_left`), or spend (`budget_frac=0.9`) limits. |
| `stall` | Monitors heartbeats (`heartbeat_timeout=120`) and idle ticks (`activity_timeout_ticks=10`). |

---

## 4. Extending Swarmory for Custom Research Patterns

Drop any Python module into your project and wire it in `design.toml` via `use = "./path/to/ext.py:ClassName"`. Swarmory automatically:
1. AST-hashes external extension files into the run's content ID (`cid`) for reproducibility.
2. Documents your extension's custom `actions` automatically in every seat's `/guide`.
3. Auto-renders your extension in the web viewer's **Extensions** sidebar (KPI tiles from scalars, tables from lists of dicts, per-agent bars, live/offline snapshot JSON, and time-travel event stream).

### `Extension` & `ServiceExtension` Contract (`swarmory/core/extensions.py`)
Subclass `BaseExtension` and override only the hooks you need:
- **Class/instance attrs:** `name: str`, `needs: tuple[str, ...] = ()`, `group_scoped: bool = False`, `seat_routing: bool = False`, `actions: dict[str, dict[str, FieldSpec]] = {}`.
- **`actions` FieldSpec DSL (`swarmory/core/auth.py`):**
  `("str", max_bytes)` · `("int", lo, hi)` · `("float", lo, hi)` · `("bool",)` · `("enum", ("a", "b"))` · `("seat",)` · `("list", item_spec, max_len)` · `("opt", inner_spec)`.
  *(Core automatically parses/validates every act, enforces `key` idempotency, and stamps `ev.kind = f"a.{action}"`.)*
- **`on_event(self, ev: Event) -> None`** — pure deterministic `O(1)` state fold (called on live events AND replay). Never do I/O here.
- **`validate(self, act: Act, view: RunView) -> Refusal | None`** — return `Refusal(kind, text, status=400)` to reject invalid actions before commit.
- **`emit(self, ev: Event, view: RunView) -> list[EmittedEvent]`** — emit depth-1 derived events (forbidden prefixes: `sys.*`, `meter.*`, `op.*`, `a.*`).
- **`route(self, ev: Event, view: RunView) -> RouteDirective | None`** — **power custom topologies & private/public visibility!** Return `RouteDirective(topics=("seat:a", "seat:b"), wake_seats=("b",), suppress_wake=False)` to restrict who sees and wakes on any event (hierarchies, rings, manager-only relays, noisy/delayed gossip).
- **`wake(self, seat: str, pending_count: int, view: RunView) -> int | None`** — return earliest tick to wake `seat` (or `None` to hold).
- **`snapshot(self, params: dict, view: RunView) -> dict`** — served at `/api/view/{name}` & `/view/{name}`, and auto-rendered in the viewer.
- **`RunView` helpers (SUTVA-safe under `embargo`):** `view.tick`, `view.now`, `view.seats`, `view.groups`, `view.group(seat)`, `view.seat_info(seat)`, `view.remaining(node, axis)`, `view.spent(node, axis)`, `view.ext_state(name, group)`, `view.draw(*keys)` (deterministic seeded PRNG in `[0, 1)`).
- **Optional `ServiceExtension` async hooks:** `async on_start(rt)`, `async on_stop(rt, why)`, `before_tick(rt) -> bool`, `routes(rt) -> list[Route]` (for background workers or HTTP endpoints like `git_repo` / `judge`).

### Copy-Pasteable Example: Custom Protocol + Topology (`./votes_ext.py` + `design.toml`)

```python
# votes_ext.py — weighted voting + manager-only private escalation
from swarmory.core.auth import Refusal
from swarmory.core.extensions import BaseExtension, EmittedEvent, RouteDirective

class VotesExtension(BaseExtension):
    name = "votes"
    group_scoped = True
    seat_routing = True
    actions = {
        "votes.cast": {"proposal": ("str", 64), "choice": ("enum", ("yes", "no")), "reason": ("opt", ("str", 512))},
    }

    def __init__(self, quorum: int = 2, manager: str = "") -> None:
        self.quorum, self.manager = int(quorum), str(manager)
        self._by_group: dict[str, dict] = {}

    def state_for(self, grp: str | None) -> dict:
        return self._by_group.setdefault(grp or "all", {"ballots": [], "tallies": {}})

    def validate(self, act, view):
        if act.kind != "a.votes.cast":
            return None
        st = self.state_for(act.group)
        if any(b["seat"] == act.by and b["proposal"] == act.body["proposal"] for b in st["ballots"]):
            return Refusal("already_voted", "seat already voted on this proposal", 409)
        return None

    def on_event(self, ev):
        if ev.kind == "a.votes.cast":
            st = self.state_for(ev.group)
            p, c = ev.body["proposal"], ev.body["choice"]
            st["ballots"].append({"seat": ev.by, "proposal": p, "choice": c})
            t = st["tallies"].setdefault(p, {"yes": 0, "no": 0})
            t[c] += 1

    def route(self, ev, view):
        # Example custom visibility: if manager is set, ballots are private to voter + manager until quorum
        if ev.kind == "a.votes.cast" and self.manager and self.manager in view.seats:
            return RouteDirective(topics=tuple(dict.fromkeys((f"seat:{ev.by}", f"seat:{self.manager}"))), wake_seats=(self.manager,))
        return None

    def emit(self, ev, view):
        if ev.kind == "a.votes.cast":
            p = ev.body["proposal"]
            t = self.state_for(ev.group)["tallies"].get(p, {})
            if t.get("yes", 0) + t.get("no", 0) == self.quorum:
                return [EmittedEvent(kind="votes.decided", key=f"decided:{p}", group=ev.group, body={"proposal": p, **t})]
        return []

    def snapshot(self, params, view):
        st = self.state_for(view.viewer_group or params.get("group") or "all")
        return {"total_votes": len(st["ballots"]), "quorum": self.quorum, "ballots": list(st["ballots"])}
```

```toml
# design.toml — compose a built-in kit with your custom extension & per-seat roles/actions
kit = "chat"

[[extension]]
use = "./votes_ext.py:VotesExtension"
quorum = 2
manager = "lead"

[[group]]
name = "all"

[[seat]]
name = "lead"
group = "all"
harness = "claude-code"
model = "claude-sonnet-4-6"
role = "Coordinator"
private_prompt = "Synthesize votes and announce final decisions in #general."

[[seat]]
name = "worker-1"
group = "all"
harness = "codex"
model = "gpt-5.4-mini"
actions = ["channels.send", "votes.cast"]   # optional per-seat action allowlist

[[seat]]
name = "worker-2"
group = "all"
harness = "claude-code"
model = "claude-haiku-4-5"
actions = ["channels.send", "votes.cast"]
```

**Research patterns you can compose in <40 LOC using these exact primitives:**
- **Hierarchical / tree / ring topologies:** Override `route()` to map each sender to allowed neighbor `seat:<name>` topics.
- **Controlled A/B experiments:** Define two `[[group]]` blocks (`arm_a`, `arm_b`), include `embargo` (`every = 0` for strict isolation or `every = 5` for periodic cross-group release), run with `strict_budget = true`, and evaluate with `swarmory compare`.
- **Per-seat capability / information asymmetry:** Set `actions = [...]` and `private_prompt = "..."` per `[[seat]]` (e.g., red-team vs. defender, or coder with `review.ask` vs. reviewer with `review.approve` only).
- **Custom dashboards:** Serve any HTML/JS dashboard via `swarmory view <run> --ui ./dashboard.html` reading `/api/events`, `/api/summary`, and `/api/view/<ext>`.

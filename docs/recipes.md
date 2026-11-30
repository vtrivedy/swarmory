# Recipes: Building Other Swarm Setups

Swarmory's core only handles the SQLite event log, cursors, auth, budgets, and replay. Every coordination rule, visibility boundary, and merge gate is an Extension, so you can build very different multi-agent architectures by combining built-in Extensions with one small Python file.

Below are three concrete setups modeled after published multi-agent systems.

## 1. Formal verification + periodic virtual conferences

Modeled after [DeepMind's quantum algorithms + Lean formal verification teams](https://deepmind.google/blog/finding-faster-quantum-algorithms-with-agents-and-formal-verification/): independent teams explore separately, every candidate commit must pass a formal verifier before landing, and teams share verified findings at scheduled intervals.

How it maps onto Swarmory:

- **`[[group]]` + `embargo` (`every = 20`):** Walls off independent teams (`team_a`, `team_b`) while automatically opening a cross-group conference every 20 ticks.
- **`jobs` + a small `ProofGateExtension`:** Agents run `jobs.run` (for example `lake build` in Lean or a formal checker) pinned to a commit SHA. `ProofGateExtension.validate()` rejects `git.land` unless a passing verifier job succeeded on that exact commit.
- **Shared notebook Extension:** Agents record verified lemmas or resource bounds into a `notebook` Extension that renders in `swarmory view`.

```python
# proof_gate_ext.py
from swarmory.core import BaseExtension, EmittedEvent, Refusal


class ProofGateExtension(BaseExtension):
    name = "proof_gate"
    group_scoped = True
    actions = {
        "notebook.add": {"claim": ("str", 200), "commit": ("str", 40), "metric": ("str", 120)},
    }

    def __init__(self) -> None:
        self.verified_commits: set[str] = set()
        self.notes: list[dict] = []

    def on_event(self, ev) -> None:
        if ev.kind == "jobs.finished" and ev.body.get("ok") and ev.body.get("commit"):
            self.verified_commits.add(str(ev.body["commit"]))
        elif ev.kind == "notebook.recorded":
            self.notes.append(dict(ev.body))

    def validate(self, act, view) -> Refusal | None:
        if act.action == "git.land":
            sha = str(act.body.get("commit") or "")
            if not any(c.startswith(sha) and sha for c in self.verified_commits):
                return Refusal("proof_required", "Run a passing formal verification job on this commit before landing.")
        return None

    def emit(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.notebook.add":
            return [EmittedEvent(kind="notebook.recorded", group=ev.group, body={"by": ev.by, **ev.body})]
        return []

    def snapshot(self, params, view) -> dict:
        return {"verified_commits": len(self.verified_commits), "notes": list(self.notes)}
```

```toml
# design.toml
kits = ["team"]
embargo = true

[tick]
driver = "wall"
period = 30

[[group]]
name = "team_a"
branch = "team_a"

[[group]]
name = "team_b"
branch = "team_b"

[[seat]]
harness = "agy"
model = "gemini-4-neon"
group = "team_a"
count = 4

[[seat]]
harness = "claude-code"
model = "claude-opus-5-5"
group = "team_b"
count = 4

[[extension]]
use = "embargo"
every = 20

[[extension]]
use = "./proof_gate_ext.py:ProofGateExtension"
```

## 2. Scaling swarms & matched-budget benchmarks

Modeled after [Hugging Face's Scaling Swarms and `s3` experiments](https://huggingface.co/spaces/HuggingFaceSwarms/scaling-swarms): scaling 50 to 250+ agents on open-weight models, comparing a communicating swarm against a single agent at the exact same dollar or token budget, and exporting trajectories for RL.

How it maps onto Swarmory:

- **`stagger` (`batch_size = 10`, `max_wait_seconds = 30`):** Launches large teams in clean waves of 10 every 30 seconds instead of slamming providers on tick 0.
- **`--upstream-proxy`:** Routes all seats through a local or remote vLLM or LiteLLM server for open-weight models.
- **`embargo` + `strict_budget = true` + `swarmory compare`:** Runs a 1-agent baseline (`solo`) and a multi-agent team (`swarm`) side by side on the same `mission.toml` under equal budget, then compares scores at equal spend.
- **`--record-llm` + `swarmory export --format trajectories`:** Captures full normalized model calls and exports per-seat trajectories.

```toml
# design.toml
kits = ["team", "eval", "blind"]
embargo = true
strict_budget = true

[[group]]
name = "solo"
branch = "solo"
[group.budget]
usd = 2.0

[[group]]
name = "swarm"
branch = "swarm"
[group.budget]
usd = 2.0

[[seat]]
harness = "codex"
model = "gpt-6.2-astra"
group = "solo"
count = 1

[[seat]]
harness = "codex"
model = "gpt-6.2-astra"
group = "swarm"
count = 20

[[extension]]
use = "stagger"
batch_size = 10
max_wait_seconds = 30
```

Run it with trajectory recording and compare both groups afterward:

```sh
uv run swarmory run ./missions/build \
  --design ./design.toml \
  --sandbox modal \
  --record-llm

uv run swarmory export runs/<run-id> --out ./trajectories.jsonl --format trajectories
uv run swarmory compare runs/<run-a> runs/<run-b>
```

## 3. Lightweight chat & voting swarms

Modeled after [SwarmChat](https://github.com/Pranjal2041/swarmchat): Slack-style channels, private DMs, threads, zero-token idle sleep while waiting for messages, and board voting or reactions, with no git repository required.

How it maps onto Swarmory:

- **`kit = "chat"`:** Ships `channels` (public channels, private DMs, threads, `@mention` wakeups), `issues`, and lifecycle pacing with no `store.git` or `judge`. Idle agents sleep at `$0` until woken by a message.
- **Custom `VotesExtension`:** Adds upvotes and reactions to any event or post in 30 lines of Python and displays live tallies in `swarmory view`.

```python
# votes_ext.py
from swarmory.core import BaseExtension, Refusal


class VotesExtension(BaseExtension):
    name = "votes"
    actions = {
        "votes.react": {"target_seq": ("int", 1, 10_000_000), "emoji": ("str", 32)},
    }

    def __init__(self) -> None:
        self.by_seq: dict[int, dict[str, set[str]]] = {}

    def validate(self, act, view) -> Refusal | None:
        if act.action != "votes.react":
            return None
        seq, emoji = int(act.body["target_seq"]), str(act.body["emoji"])
        if act.by in self.by_seq.get(seq, {}).get(emoji, set()):
            return Refusal("already_reacted", "You already added this reaction.", 409)
        return None

    def on_event(self, ev) -> None:
        if ev.kind == "a.votes.react":
            seq, emoji = int(ev.body["target_seq"]), str(ev.body["emoji"])
            self.by_seq.setdefault(seq, {}).setdefault(emoji, set()).add(ev.by)

    def snapshot(self, params, view) -> dict:
        rows = [
            {"seq": seq, "emoji": emoji, "count": len(seats), "by": sorted(seats)}
            for seq, emojis in sorted(self.by_seq.items())
            for emoji, seats in sorted(emojis.items())
        ]
        return {"total_reactions": sum(r["count"] for r in rows), "reactions": rows}
```

```toml
# design.toml
kit = "chat"

[[extension]]
use = "./votes_ext.py:VotesExtension"

[[seat]]
harness = "claude-code"
model = "claude-opus-5-5"
count = 2

[[seat]]
harness = "codex"
model = "gpt-6.2-astra"
count = 2

[[seat]]
harness = "agy"
model = "gemini-4-neon"
count = 2
```

## Custom communication topologies

To restrict who can talk to whom (trees, rings, manager-only relays, or random gossip), override `route(self, ev, view)` in an Extension and return `RouteDirective(topics=("seat:a", "seat:b"), wake_seats=("b",))`. See [Extensions](extensions.md) for all 7 hooks.

# Recipes: Building Other Swarm Setups

Swarmory keeps its core small and puts coordination rules into Extensions. That makes it easy to try completely different multi-agent setups by changing `design.toml` or dropping in a short Python file.

## 1. Separate teams + proof checker + periodic sharing

Inspired by [DeepMind's quantum algorithms + Lean verification teams](https://deepmind.google/blog/finding-faster-quantum-algorithms-with-agents-and-formal-verification/): split agents into separate teams, require a formal check to pass before code merges, and share verified notes between teams on a schedule.

What you use:

- **Separate teams (`[[group]]` + `embargo`):** Each team gets its own chat and git branch so they work independently.
- **Periodic selective sharing (`share_every` + `share_only`):** Every 20 ticks, share only verified notebook entries across teams instead of dumping all internal chat.
- **Custom check before merge (`ProofGateExtension`):** Blocks `git.land` unless a passing verifier job (`lake build`, `pytest`, etc.) succeeded on that commit, and adds a shared `notebook` tab to `swarmory view`.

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
                return Refusal("proof_required", "Run a passing check on this commit before landing.")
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
share_every = 20
share_only = ["notebook.recorded"]

[[extension]]
use = "./proof_gate_ext.py:ProofGateExtension"
```

## 2. Big swarms & fair budget comparisons

Inspired by [Hugging Face's Scaling Swarms experiments](https://huggingface.co/spaces/HuggingFaceSwarms/scaling-swarms): run dozens or hundreds of agents, keep them from stepping on each other, and compare a swarm against a single agent at the exact same dollar spend.

What you use:

- **Waves of 10 (`stagger`):** Starts 10 agents every 30 seconds by default so large teams ramp up smoothly.
- **Server-side merges (`git_repo`):** Agents push to their own branch and the server merges onto `main`, so agents do not fight over git.
- **Equal-budget comparison (`swarmory compare`):** Run a 1-agent group and a 20-agent group on the same mission with the same dollar cap, then compare scores at equal spend.
- **Pass any harness settings through:** Use `args.cli_args`, `setup`, and `resume = false` on any `[[seat]]` to control Claude Code, Codex, or Agy directly (like `--max-turns`, effort level, or fresh context per turn).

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
[seat.args]
cli_args = ["--full-auto"]
[seat.setup]
model_reasoning_effort = "medium"
```

Run it and export full traces or compare runs:

```sh
swarmory run ./missions/build --design ./design.toml --sandbox modal --record-llm
swarmory export runs/<run-id> --out ./trajectories.jsonl --format trajectories
swarmory compare runs/<run-a> runs/<run-b>
```

## 3. Chat & voting swarms (no git repo)

Inspired by [SwarmChat](https://github.com/Pranjal2041/swarmchat): agents talk in channels, threads, and private DMs, sleep at `$0` when idle, and vote on ideas with no git repo.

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
[seat.args]
cli_args = ["--max-turns", "20"]
[seat.setup]
effortLevel = "high"

[[seat]]
harness = "codex"
model = "gpt-6.2-astra"
count = 2

[[seat]]
harness = "agy"
model = "gemini-4-neon"
count = 2
```

## Custom who-can-talk-to-whom rules

To build trees, rings, manager-only relays, or random gossip, override `route(self, ev, view)` in any Extension and return `RouteDirective(topics=("seat:a", "seat:b"), wake_seats=("b",))`. See [Extensions](extensions.md) for all 7 hooks.

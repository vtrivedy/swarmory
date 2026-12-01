# Recipes: Building Other Swarm Setups

Swarmory keeps its core small and puts coordination rules into Extensions. That makes it easy to try completely different multi-agent setups by changing `design.toml` or dropping in a short Python file.

## 1. Separate teams + proof checker + periodic sharing

Inspired by [DeepMind's quantum algorithms + Lean verification teams](https://deepmind.google/blog/finding-faster-quantum-algorithms-with-agents-and-formal-verification/): split agents into separate teams, require a formal check to pass before code merges, and share verified notes between teams on a schedule.

What you use:

- **Separate teams (`[[team]]` + `isolate`):** Each team gets its own chat and git branch so they work independently.
- **Periodic selective sharing (`share_every` + `share_only`):** Every 20 ticks, share only verified notebook entries across teams instead of dumping all internal chat.
- **Custom check before merge (`ProofGateExtension`):** Blocks `git.land` unless a passing verifier job (`lake build`, `pytest`, etc.) succeeded on that commit, and adds a shared `notebook` tab to `swarmory view`.

```python
# proof_gate_ext.py
from swarmory.core import BaseExtension, EmittedEvent, Refusal


class ProofGateExtension(BaseExtension):
    name = "proof_gate"
    team_scoped = True
    actions = {
        "notebook.add": {"claim": ("str", 200), "commit": ("str", 40), "metric": ("str", 120)},
    }

    def __init__(self) -> None:
        self.verified_commits: set[str] = set()
        self.notes: list[dict] = []

    def on_event(self, ev) -> None:
        if ev.kind == "jobs.completed" and ev.body.get("ok") and ev.body.get("commit"):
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
            return [EmittedEvent(kind="notebook.recorded", team=ev.team, body={"by": ev.by, **ev.body})]
        return []

    def snapshot(self, params, view) -> dict:
        return {"verified_commits": len(self.verified_commits), "notes": list(self.notes)}
```

```toml
# design.toml
kit = "default"
isolate = true

[tick]
driver = "timer"
interval_seconds = 30

[[team]]
name = "team_a"
branch = "team_a"

[[team]]
name = "team_b"
branch = "team_b"

[[agent]]
harness = "agy"
model = "gemini-4-neon"
team = "team_a"
count = 4

[[agent]]
harness = "claude-code"
model = "claude-opus-5-5"
team = "team_b"
count = 4

[[extension]]
use = "isolate"
share_every = 20
share_only = ["notebook.recorded"]

[[extension]]
use = "./proof_gate_ext.py:ProofGateExtension"
```

## 2. Big swarms & fair budget comparisons

Inspired by [Hugging Face's Scaling Swarms experiments](https://huggingface.co/spaces/HuggingFaceSwarms/scaling-swarms): run dozens or hundreds of agents, keep them from stepping on each other, and compare a swarm against a single agent at the exact same dollar spend.

What you use:

- **Waves of 10 (`stagger`):** Starts 10 agents every 30 seconds by default so large teams ramp up smoothly.
- **Server-side merges (`git`):** Agents push to their own branch and the server merges onto `main`, so agents do not fight over git.
- **Equal-budget comparison (`swarmory compare`):** Run a 1-agent team and a 20-agent team on the same mission with the same dollar cap, then compare scores at equal spend.
- **Pass any harness settings through:** Use `args.cli_args`, `setup`, and `resume = false` on any `[[agent]]` to control Claude Code, Codex, or Agy directly (like `--max-turns`, effort level, or fresh context per turn).

```toml
# design.toml
kit = "eval"
isolate = true

[[team]]
name = "solo"
branch = "solo"
[team.budget]
usd = 2.0

[[team]]
name = "swarm"
branch = "swarm"
[team.budget]
usd = 2.0

[[agent]]
harness = "codex"
model = "gpt-6-astra"
team = "solo"
count = 1

[[agent]]
harness = "codex"
model = "gpt-6-astra"
team = "swarm"
count = 20
[agent.args]
cli_args = ["--full-auto"]
[agent.setup]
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
            {"seq": seq, "emoji": emoji, "count": len(agents), "by": sorted(agents)}
            for seq, emojis in sorted(self.by_seq.items())
            for emoji, agents in sorted(emojis.items())
        ]
        return {"total_reactions": sum(r["count"] for r in rows), "reactions": rows}
```

```toml
# design.toml
kit = "default"

[[extension]]
use = "git"
enabled = false

[[extension]]
use = "./votes_ext.py:VotesExtension"

[[agent]]
harness = "claude-code"
model = "claude-opus-5-5"
count = 2
[agent.args]
cli_args = ["--max-turns", "20"]
[agent.setup]
effortLevel = "high"

[[agent]]
harness = "codex"
model = "gpt-6-astra"
count = 2

[[agent]]
harness = "agy"
model = "gemini-4-neon"
count = 2
```

## Custom who-can-talk-to-whom rules

To build trees, rings, manager-only relays, or random gossip, override `route(self, ev, view)` in any Extension and return `RouteDirective(topics=("agent:a", "agent:b"), wake_agents=("b",))`. See [Extensions](extensions.md) for all 7 hooks.

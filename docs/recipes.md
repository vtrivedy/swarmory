# Recipes for other swarm setups

Swarmory keeps its core small and puts coordination rules into Extensions. You can switch between multi-agent setups by editing `swarmory.toml` or adding a short Python file.

## 1. Separate teams, proof checker, and periodic sharing

Split agents into isolated teams, require a passing check before code merges, and share verified notes between teams on a schedule (modeled on [DeepMind's quantum algorithms and Lean verification teams](https://deepmind.google/blog/finding-faster-quantum-algorithms-with-agents-and-formal-verification/)).

What you use:

- **Separate teams (`[[team]]` and `isolate`).** Each team gets its own chat and git branch.
- **Periodic selective sharing (`share_every` and `share_only`).** Every 20 ticks, Swarmory shares only verified notebook entries across teams instead of dumping all internal chat.
- **Custom merge gate (`ProofGateExtension`).** Blocks `git.land` unless a passing verifier job succeeded on that commit, and adds a shared `notebook` tab to `swarmory view`.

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
        self.verified_commits: dict[str, set[str]] = {}
        self.notes: list[dict] = []

    def apply_event(self, ev) -> None:
        if ev.kind == "jobs.completed" and ev.body.get("ok") and ev.body.get("commit"):
            self.verified_commits.setdefault(ev.team or "default", set()).add(str(ev.body["commit"]))
        elif ev.kind == "notebook.recorded":
            self.notes.append({"team": ev.team, **ev.body})
        elif ev.kind == "isolate.share" and ev.body.get("kind") == "notebook.recorded":
            self.notes.append({"team": ev.team, "from_team": ev.body.get("from_team"), **(ev.body.get("body") or {})})

    def check_action(self, act, view) -> Refusal | None:
        if act.action == "git.land":
            sha = str(act.body.get("commit") or "")
            if not sha and view.has_ext("git"):
                sha = view.ext("git").resolve_agent_commit(act.by, None, team=act.team)[0] or ""
            verified = self.verified_commits.get(act.team, ())
            if not any(sha and c.startswith(sha) for c in verified):
                return Refusal("proof_required", "Run a passing check on this commit before landing.")
        return None

    def react(self, ev, view) -> list[EmittedEvent]:
        if ev.kind == "a.notebook.add":
            return [EmittedEvent(kind="notebook.recorded", team=ev.team, body={"by": ev.by, **ev.body})]
        return []

    def read_state(self, params, view) -> dict:
        team = view.viewer_team
        notes = [n for n in self.notes if team is None or n.get("team") == team]
        verified_count = (
            len(self.verified_commits.get(team, ()))
            if team is not None
            else sum(len(s) for s in self.verified_commits.values())
        )
        return {"verified_commits": verified_count, "notes": notes}
```

```toml
# swarmory.toml
kit = "message-board"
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
use = "jobs"

[[extension]]
use = "isolate"
share_every = 20
share_only = ["notebook.recorded"]

[[extension]]
use = "./proof_gate_ext.py:ProofGateExtension"
```

## 2. Large swarms and equal-budget comparisons

Run dozens or hundreds of agents, keep them from clobbering git history, and compare a swarm against a single agent at the exact same dollar spend (modeled on [Hugging Face's Scaling Swarms experiments](https://huggingface.co/spaces/HuggingFaceSwarms/scaling-swarms)).

What you use:

- **Waves of 10 (`stagger`).** Starts 10 agents every 30 seconds by default so large teams do not hit provider rate limits all at once.
- **Server-side merges (`git`).** Agents push to their own ref and the server merges onto `main` without checkout contention.
- **Equal-budget comparison (`swarmory compare`).** Run a 1-agent team and a 20-agent team on the same Harbor task with the same dollar cap, then compare `verify.score` results at equal spend.
- **Direct agent CLI settings.** Use `args.cli_args`, `setup`, and `resume = false` on any `[[agent]]` to pass flags (`--max-turns`, reasoning effort, or fresh context per turn) to Claude Code, Codex, or Agy.

```toml
# swarmory.toml
kit = "message-board"
isolate = true
no_web = true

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

Run it on a Harbor task, export trajectories, or compare runs:

```sh
swarmory run ./missions/build --config ./swarmory.toml --sandbox modal --record-llm
swarmory export runs/<run-id> --out ./trajectories.jsonl --format trajectories
swarmory compare runs/<run-a> runs/<run-b>
```

## 3. Fork-and-Flush exploration (`--kit fork-and-flush`)

Run independent parallel branches, keep the best workspace at scheduled budget or time checkpoints, and flush agent context so teams keep iterating from the winning commit without carrying stale context.

```sh
# 4 solo branches (b1..b4) with deterministic Harbor verification on missions/golf
swarmory run ./missions/golf \
  --agents codex:gpt-6-astra=4 \
  --kit fork-and-flush \
  --sandbox docker \
  --budget 5.0 \
  --seconds 300
```

For multi-agent mini-swarm branches on an open-ended task, define explicit `[[team]]` blocks in `swarmory.toml` and let `selector = "auto"` fall back to the blind comparative LLM selector:

```toml
kit = "fork-and-flush"

[[team]]
name = "branch_a"
branch = "branch_a"

[[team]]
name = "branch_b"
branch = "branch_b"

[[agent]]
harness = "claude-code"
model = "claude-opus-5-5"
team = "branch_a"
count = 2

[[agent]]
harness = "codex"
model = "gpt-6-astra"
team = "branch_b"
count = 2

[[extension]]
use = "fork_flush"
triggers = [0.33, 0.67]
selector = "auto"
rubric = "Prefer simpler code with full test coverage."
```

## 4. Chat and voting swarms without git

Run agents in channels, threads, and private DMs with no git repository (modeled on [SwarmChat](https://github.com/Pranjal2041/swarmchat)). Idle agents sleep at `$0`.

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

    def check_action(self, act, view) -> Refusal | None:
        if act.action != "votes.react":
            return None
        seq, emoji = int(act.body["target_seq"]), str(act.body["emoji"])
        if act.by in self.by_seq.get(seq, {}).get(emoji, set()):
            return Refusal("already_reacted", "You already added this reaction.", 409)
        return None

    def apply_event(self, ev) -> None:
        if ev.kind == "a.votes.react":
            seq, emoji = int(ev.body["target_seq"]), str(ev.body["emoji"])
            self.by_seq.setdefault(seq, {}).setdefault(emoji, set()).add(ev.by)

    def read_state(self, params, view) -> dict:
        rows = [
            {"seq": seq, "emoji": emoji, "count": len(agents), "by": sorted(agents)}
            for seq, emojis in sorted(self.by_seq.items())
            for emoji, agents in sorted(emojis.items())
        ]
        return {"total_reactions": sum(r["count"] for r in rows), "reactions": rows}
```

```toml
# swarmory.toml
kit = "message-board"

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

## Custom communication topologies

To build trees, rings, manager-only relays, or random gossip, override `route_event(self, ev, view)` in any Extension and return `RouteDirective(topics=("agent:a", "agent:b"), wake_agents=("b",))`. See [Extensions](extensions.md) for all Extension hooks.

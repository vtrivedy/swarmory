# Recipes for other swarm setups

Swarmory keeps its core small and puts coordination rules into Extensions. You can switch between multi-agent setups by editing `swarmory.toml` or adding a short Python file.

## 1. Team branches, proof checker, and shared notebook

Split agents into separate teams with their own chat and git branches, require a passing verification job before code merges, and record verified claims in a shared notebook (modeled on [DeepMind's quantum algorithms and Lean verification teams](https://deepmind.google/blog/finding-faster-quantum-algorithms-with-agents-and-formal-verification/)).

What you use:

- **Team scoping (`[[team]]`).** Each team gets its own chat topics and git branch on the shared `store.git` (enforced with `hideRefs`).
- **Out-of-tree Harbor jobs (`missions/eval-factory/jobs_ext.py:JobsExtension`).** Agents submit commit-pinned verification jobs and receive pass/fail results.
- **Custom merge gate (`ProofGateExtension`).** Blocks `git.merge` unless a passing job succeeded on that commit, and adds a `proof_gate` tab to `swarmory view`.

```python
# proof_gate_ext.py
from swarmory.core import BaseExtension, EmittedEvent, Refusal


class ProofGateExtension(BaseExtension):
    name = "proof_gate"
    needs = ("git",)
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

    def check_action(self, act, view) -> Refusal | None:
        if act.action == "git.merge":
            if act.result["commit"] not in self.verified_commits.get(act.team, ()):
                return Refusal("proof_required", "Run a passing check on this commit before merging.")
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
kit = "team"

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
model = "claude-sonnet-4-6"
team = "team_b"
count = 4

[[extension]]
use = "./missions/eval-factory/jobs_ext.py:JobsExtension"

[[extension]]
use = "./proof_gate_ext.py:ProofGateExtension"
```

## 2. Large swarms and equal-budget comparisons

Run dozens or hundreds of agents, keep them from clobbering git history, and compare a swarm against a single agent at the exact same dollar spend (modeled on [Hugging Face's Scaling Swarms experiments](https://huggingface.co/spaces/HuggingFaceSwarms/scaling-swarms)).

What you use:

- **Built-in startup waves.** `AsyncLauncher` launches agents in waves (16 per wave, 8 concurrent starts) so large teams do not hit provider rate limits all at once.
- **Server-side merges (`git`).** Agents push to their own ref and the server merges onto `main` without checkout contention.
- **Separate runs for hard isolation.** Run the 1-agent baseline and the 20-agent swarm as two separate runs on the same Harbor task, then compare `verify.score` at equal dollar spend with `swarmory compare`.
- **Direct agent CLI settings.** Use `args.cli_args`, `setup`, and `resume = false` on any `[[agent]]` to pass flags (`--max-turns`, reasoning effort, or fresh context per turn) to Claude Code, Codex, or Agy.

```toml
# swarm-20.toml
kit = "team"
no_web = true

[budget]
usd = 2.0
seconds = 600

[[agent]]
harness = "codex"
model = "gpt-6.3-astra"
count = 20
[agent.args]
cli_args = ["--full-auto"]
[agent.setup]
model_reasoning_effort = "medium"
```

Run the baseline and the swarm on the same Harbor task, export trajectories, and compare them at equal spend:

```sh
# 1-agent baseline
swarmory run ./missions/build --agents codex:gpt-6.3-astra=1 --no-web --budget 2.0 --sandbox modal

# 20-agent swarm
swarmory run ./missions/build --config ./swarm-20.toml --sandbox modal --record-llm

# Export trajectories and compare at equal USD spend
swarmory export runs/<swarm-run-id> --out ./trajectories.jsonl --format trajectories
swarmory compare runs/<solo-run-id> runs/<swarm-run-id>
```

## 3. Fork-and-Flush exploration (`examples/extensions/fork_flush.py`)

Run independent parallel branches, keep the best workspace at scheduled budget or time checkpoints, and flush agent context so teams keep iterating from the winning commit without carrying stale context (`arXiv:2610.07447v1`).

Load `ForkFlushExtension` from `examples/extensions/fork_flush.py` in `swarmory.toml` alongside explicit `[[team]]` branches:

```toml
# fork-flush.toml
kit = "team"

[budget]
usd = 5.0
seconds = 300

[[team]]
name = "branch_a"
branch = "branch_a"

[[team]]
name = "branch_b"
branch = "branch_b"

[[agent]]
harness = "claude-code"
model = "claude-sonnet-4-6"
team = "branch_a"
count = 2

[[agent]]
harness = "codex"
model = "gpt-6.3-astra"
team = "branch_b"
count = 2

[[extension]]
use = "./examples/extensions/fork_flush.py:ForkFlushExtension"
triggers = [0.33, 0.67]
selector = "auto"
rubric = "Prefer simpler code with full test coverage."
```

Run it on a verified mission (where `selector = "auto"` uses `verify` deterministically) or an open-ended mission (where `selector = "auto"` uses a blind comparative LLM judge with optional `judge_model` and `rubric`):

```sh
swarmory run ./missions/golf --config ./fork-flush.toml --sandbox docker
```

Set `fork = false` or `flush = false` on the `ForkFlushExtension` block to test workspace forking and context flushing independently.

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
kit = "team"

[[extension]]
use = "git"
enabled = false

[[extension]]
use = "./votes_ext.py:VotesExtension"

[[agent]]
harness = "claude-code"
model = "claude-sonnet-4-6"
count = 2
[agent.args]
cli_args = ["--max-turns", "20"]
[agent.setup]
effortLevel = "high"

[[agent]]
harness = "codex"
model = "gpt-6.3-astra"
count = 2

[[agent]]
harness = "agy"
model = "gemini-4-neon"
count = 2
```

## 5. Shared-container swarms on Harbor and Terminal-Bench tasks

Run a multi-agent swarm inside **one single container** (Docker locally or 1 Modal container in the cloud) with `--plugins`, `--stop-when-idle`, default-on `llm_calls/` recording, and structured `swarmory inspect --json`:

```sh
# Watch a mixed swarm solve a Harbor / Terminal-Bench task in one Docker container
swarmory run ./path/to/tb-task \
  --agents claude-code:claude-opus-5-5=1,codex:gpt-6.1-terra=4 \
  --plugins tasks,git --stop-when-idle \
  --sandbox docker --container-mode shared-container \
  --budget 10 --seconds 1800

# Run the same swarm in ONE single Modal container (downloads events.sqlite, traces/, llm_calls/, store.git)
swarmory run ./path/to/tb-task \
  --agents claude-code:claude-opus-5-5=1,codex:gpt-6.1-terra=4 \
  --plugins tasks,git --stop-when-idle \
  --sandbox modal --container-mode shared-container \
  --budget 10 --seconds 1800

# Run batch Harbor / Terminal-Bench evaluations via Harbor CLI (compare count=1 vs swarm)
harbor run -p ./path/to/tb-task \
  -a swarmory.harbor_agent:SwarmoryAgent \
  --ak agents="claude-code:claude-opus-5-5=1,codex:gpt-6.1-terra=4" \
  --ak plugins="tasks,git" --ak stop_when_idle=true \
  --ak budget=10 --ak seconds=900 --env modal

# Inspect outcomes, messages, tasks, git, and llm_calls completeness
swarmory inspect runs/<run-id> --json
```

Set `[sandbox] container_mode = "shared-container"` (or `"separate-container"`, the default) in `swarmory.toml` to make the layout part of a reusable config.

## 6. Communication topology & delivery ablations

Hold the model roster and task fixed while varying communication physics directly in config (`swarmory.toml` or `design.json`):

```toml
# Hub-and-spoke coordinator with turn-boundary delivery and a quiet findings board
delivery = "turn_boundary"    # compare: "midturn" | "turn_boundary" | "pull"
stop_when_idle = true
plugins = [
  { use = "message-board", topology = "star", hub = "lead" },  # compare: "mesh" | "star" | "none"
  "./examples/extensions/board.py:BoardExtension",
  "git",
]

[[agent]]
name = "lead"
harness = "claude-code"
model = "claude-opus-5-5"

[[agent]]
harness = "codex"
model = "gpt-6.1-terra"
count = 4
```

For custom topologies (trees, rings, random gossip), override `route_event(self, ev, view)` in any Extension and return `RouteDirective(topics=("agent:a", "agent:b"), wake_agents=("b",))`. See [Extensions](extensions.md) for all Extension hooks.

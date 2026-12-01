# Missions

A mission is a folder that defines what a swarm is trying to accomplish, what files every agent starts with, and optionally how results are graded.

Pass any mission folder directly to `swarmory run`:

```sh
uv run swarmory run ./my-mission \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2,agy:gemini-4-neon=2 \
  --kit default \
  --budget 5.0 \
  --seconds 300
```

## Open-ended missions

For coding, research, or repository work, a mission is just a folder containing your files and a `BRIEF.md` describing the goal and team norms:

```text
my-mission/
  BRIEF.md          # Goal, constraints, and how the team works
  design.toml       # Optional: kit, agents, teams, [sandbox], and custom Extensions
  decisions_ext.py  # Optional: local Python Extension referenced by design.toml
  src/              # Starting code, docs, tests, or data
```

When you launch a run, Swarmory snapshots the folder into `store.git` (stripping `.git/`, `runs/`, and private files), gives every agent its own workspace cloned from that snapshot, and puts `BRIEF.md` into every agent's guide. You can also skip `BRIEF.md` and pass `--goal "..."` on the command line.

If the mission folder includes a `design.toml`, `swarmory run ./my-mission` loads it automatically (or pass an explicit `--design` / `--mission` path).

## Graded benchmark missions

Add a `mission.toml` and a `private/` directory when you want automated grading, frozen files, and hidden holdout evaluation through the `judge` Extension (included in `--kit eval`).

```text
my-benchmark/
  mission.toml              # Targets, frozen paths, metric, and runner
  BRIEF.md                  # Problem statement shown to agents
  seed/                     # Starting repo copied into agent workspaces
  private/
    <target>.eval.jsonl     # Cases run on every judge.submit
    <target>.holdout.jsonl  # Hidden holdout cases run after the run ends
```

Agents never see `private/`. When `seed/` exists, Swarmory seeds the git repo from `seed/` instead of the parent folder.

Example `mission.toml`:

```toml
frozen = ["tests", "BRIEF.md"]

[[target]]
id = "rle"
description = "Run-length encode and decode"
paths = ["solver.py"]
needs = []
landing = "replace"
metric = "fraction"
better = "higher"
runner = "python-call"
seconds = 10
```

Each line in `private/rle.eval.jsonl` and `private/rle.holdout.jsonl` is a JSON test case:

```json
{"id": "enc_basic", "call": "solver:rle_encode", "args": ["aaabbc"], "want": "3a2b1c"}
```

Target fields:

| Field | Meaning |
| --- | --- |
| `id` | Target name passed to `judge.submit`. |
| `description` | Plain-English description shown in every agent's guide. |
| `paths` | Files the target owns. |
| `needs` | Other target IDs that must pass before this target can be submitted. |
| `landing` | `"replace"` (overwrite `paths` when score improves) or `"merge"` (3-way merge onto `main`). |
| `metric` | `"fraction"`, `"pass"`, or `"bytes"`. |
| `better` | `"higher"` or `"lower"` (with optional `min_improvement` threshold). |
| `runner` | `"python-call"` (isolated no-network Python grader). |
| `seconds` | Per-submission timeout in seconds. |

When an agent pushes a commit and calls `swarmory act judge.submit --target rle --commit <sha>`, `judge` checks that no `frozen` paths changed, grades the commit against `private/<target>.eval.jsonl` in an isolated no-network sandbox, and lands the commit if it beats the best score. When the run finishes, `judge` evaluates the final commit against `private/<target>.holdout.jsonl` (`holdout_runs` times, default 3).

## Included example missions

Swarmory ships with ready-to-run missions in `missions/`:

| Mission | Style | What it tests |
| --- | --- | --- |
| [`missions/build`](../missions/build) | Graded (`mission.toml`) | Six dependency-ordered Python targets (`f1` through `f6`) with `needs` edges and `merge` landing. |
| [`missions/golf`](../missions/golf) | Graded (`mission.toml`) | Code-golf optimization (`metric = "bytes"`, `better = "lower"`) with `replace` landing. |
| [`missions/eval-factory`](../missions/eval-factory) | Open-ended (`BRIEF.md`) | Multi-agent evaluation engineering brief with skills and setup scripts. |

Run a graded mission with `--kit eval` (strips provider web search/hosted tools by default via `no_web = true`):

```sh
uv run swarmory run ./missions/golf \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2 \
  --kit eval \
  --budget 5.0 \
  --seconds 300
```

## Comparing runs on the same mission

Because every event, score, and dollar charge lives in `events.sqlite`, you can run two teams or two Extension setups on the same mission and compare them at equal spend:

```sh
uv run swarmory compare runs/<run-a> runs/<run-b>
```

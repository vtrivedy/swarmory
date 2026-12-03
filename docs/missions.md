# Missions and Harbor tasks

Swarmory runs on two kinds of inputs with the same command: open-ended project folders (or an inline `--goal`), and standard Harbor tasks for deterministic verification.

Pass any folder directly to `swarmory run`:

```sh
uv run swarmory run ./my-project \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2,agy:gemini-4-neon=2 \
  --kit default \
  --budget 5.0 \
  --seconds 300
```

## Open-ended folders and `--goal`

For coding, research, or repository work, point `swarmory run` at any folder or repository. Add a `BRIEF.md` file to state the goal and team rules, or pass `--goal "..."` on the command line with no folder at all.

```text
my-project/
  BRIEF.md          # Goal, constraints, and team rules
  design.toml       # Optional: kit, agents, teams, [sandbox], and custom Extensions
  decisions_ext.py  # Optional: local Python Extension referenced by design.toml
  src/              # Starting code, docs, tests, or data
```

When you launch a run on an open-ended folder:

1. Swarmory snapshots the folder into bare `store.git`, stripping `.git/`, `runs/`, `.env*`, `*.pem`, `*.key`, and out-of-tree symlinks.
2. Each agent clones that snapshot into its own working directory and receives `BRIEF.md` at `$SWARMORY_DIR/BRIEF.md` outside the git working tree.
3. If the folder contains `design.toml`, `swarmory run ./my-project` loads it automatically. Pass `--design <file>` to use a different config file.
4. Open-ended folders do not enable the `verify` Extension and require zero Docker containers when run with `--sandbox local`.

## Harbor tasks and `verify`

For verifiable benchmarks and optimization tasks, use a standard [Harbor](https://github.com/laude-institute/harbor) task folder containing `task.toml`:

```text
my-task/
  task.toml               # Harbor task config plus optional [metadata.swarmory]
  instruction.md          # Task statement (canary lines stripped automatically)
  environment/
    Dockerfile            # Container environment for agents and verifier
    workspace/            # Optional starter files copied into /app/
  tests/
    test.sh               # Runs inside a fresh verifier container and writes /logs/verifier/reward.json
  solution/
    solve.sh              # Reference oracle solution for `harbor run -a oracle`
```

When `swarmory run <path>` detects `task.toml`, Swarmory does four things automatically:

1. Reads `instruction.md` with canary lines stripped as the brief when `--goal` is unset.
2. Seeds `store.git` directly from `environment/workspace/` on the host when `--sandbox local` is used, or extracts the container working directory from `environment/Dockerfile` or `docker_image` once before starting agents.
3. Auto-enables the `verify` Extension unless you disable it in `design.toml` (`[[extension]]` with `use = "verify"` and `enabled = false`).
4. Reads optional verifier settings from `[metadata.swarmory]` in `task.toml`.

### Private benchmark mode (`live_feedback = false`)

By default, `verify` runs in private benchmark mode (`live_feedback = false`). Agents never see `tests/`, cannot call `verify.submit`, and receive `{"mode": "private"}` from `swarmory read verify`. Any `verify.score` event writes to `events.sqlite` for the viewer and CLI with empty `event_topics` so it never enters `/deliver` or `inbox`.

When the run ends, `verify` runs `tests/test.sh` inside a fresh no-network Harbor verifier container against each team's landed branch tip (falling back to the latest pushed commit if nothing landed). Swarmory syncs only the git delta (`git diff-tree`) from `refs/seed` to the candidate commit, handling file additions, modifications, deletions, and type changes without requiring `git` inside the verifier image.

### Iterative optimization mode (`live_feedback = true`)

For optimization problems where agents need numeric scores to iterate, set `live_feedback = true` in `[metadata.swarmory]` inside `task.toml` (or on the `verify` Extension block in `design.toml`):

```toml
[task]
name = "swarmory/golf"

[metadata.swarmory]
live_feedback = true
metric = "bytes"
better = "lower"
min_improvement = 0.0
frozen = ["tests"]
```

When `live_feedback = true`:

- Agents gain `swarmory act verify.submit [--commit <sha>] [--note "..."]`.
- `verify` checks optional `frozen` paths against `refs/seed`, grades the commit in a fresh no-network Harbor verifier container, and reads `rewards[metric]` from `/logs/verifier/reward.json`.
- If the submission passes and beats the current best score under `better` (`"higher"` or `"lower"`) by at least `min_improvement`, `verify` advances the team branch to that commit.
- `verify.score` reports numeric scores and pass/fail state only. It never leaks `test.sh` or verifier stdout to agents.

### Verifier backend (`verifier_env`)

When you run a Harbor task with `--sandbox local`, `verify` defaults `verifier_env` to `"docker"` because Harbor `test.sh` writes to `/logs/verifier/`. When you run with any Harbor sandbox (`docker`, `modal`, `daytona`, `e2b`, or another backend), `verifier_env` defaults to that same backend. You can override `verifier_env` on the `verify` Extension in `design.toml`.

For lightweight local checks without a Harbor task, configure `verify_cmd = ["pytest", "-q"]` on the `verify` Extension instead.

## Included example missions

Swarmory ships with three ready-to-run folders in `missions/`:

| Folder | Format | What it tests |
| --- | --- | --- |
| [`missions/build`](../missions/build) | Harbor task (`swarmory/build`, private `live_feedback = false`) | Six Python utility functions in `environment/workspace/`, graded on `on_stop` by `tests/test.sh`. |
| [`missions/golf`](../missions/golf) | Harbor task (`swarmory/golf`, `live_feedback = true`, `metric = "bytes"`, `better = "lower"`) | Code-golf optimization with `verify.submit` and beat-to-land branch updates. |
| [`missions/eval-factory`](../missions/eval-factory) | Open-ended (`BRIEF.md` + mission skills) | Multi-agent evaluation engineering workflow with Review Interfaces and `jobs`. |

Run a Harbor task with `--kit eval` (`no_web = true`, `isolate`, and `verify`):

```sh
uv run swarmory run ./missions/golf \
  --agents claude-code:claude-opus-5-5=2,codex:gpt-6-astra=2 \
  --kit eval \
  --sandbox docker \
  --budget 5.0 \
  --seconds 300
```

Validate any Harbor task directly with Harbor's own CLI before running a swarm:

```sh
uv run harbor lint ./missions/build
uv run harbor run -p ./missions/build -a oracle --env docker
uv run harbor run -p ./missions/build -a nop --env docker
```

## Comparing runs on the same task

Because every event, `verify.score`, and dollar charge lives in `events.sqlite`, you can run two teams or two Extension configs on the same task and compare them at equal spend:

```sh
uv run swarmory compare runs/<run-a> runs/<run-b>
```

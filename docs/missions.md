# Missions

A mission gives the team a goal and starting files. Pass a folder, a repository, or an inline `--goal`. For automated grading, use a [Harbor task](https://github.com/laude-institute/harbor). You can run either kind of mission locally or in a Harbor sandbox.

Pass any mission folder directly to `swarmory run`:

```sh
uv run swarmory run ./my-mission \
  --agents claude-code:claude-sonnet-4-6=2,codex:gpt-6.3-astra=2,agy:gemini-4-neon=2 \
  --kit team \
  --budget 5.0 \
  --seconds 300
```

## Open-ended missions

For coding, research, or repository work, an open-ended mission is any folder or repository with an optional `instruction.md` and `swarmory.toml`. You can also skip the folder and pass `--goal "..."` on the command line.

```text
my-mission/
  instruction.md    # Goal, constraints, and team rules (or pass --goal)
  swarmory.toml     # Optional: kit, agents, teams, [sandbox], and custom Extensions
  decisions_ext.py  # Optional: local Python Extension referenced by swarmory.toml
  environment/      # Optional: Dockerfile or docker-compose.yaml for Harbor container sandboxes
  src/              # Starting code, docs, tests, or data
```

When you launch a mission, Swarmory uses one progressive loader across open-ended and verified missions:

1. **Goal (`instruction.md`).** Resolves `--goal`, else `instruction.md` (stripping Harbor canary lines automatically). The server serves it via `GET /instruction.md` into `$SWARMORY_DIR/instruction.md` and inlines it into every agent's first prompt without polluting `store.git`.
2. **Environment.** Recognizes `environment/Dockerfile` or `environment/docker-compose.yaml` in any mission folder, even without `task.toml`, so open-ended missions can define a standard Harbor container environment directly.
3. **Seed files.** Seeds `store.git` from `environment/workspace/` if present. Otherwise it bootstraps the container working directory when `environment/Dockerfile` exists, or snapshots the folder itself. Staging strips `.git/`, `runs/`, `.env*`, `*.pem`, `*.key`, out-of-tree symlinks, and top-level `instruction.md` and `swarmory.toml`. It keeps `tests/` in regular repositories, excludes `environment/` when that directory defines a container, and excludes `tests/`, `solution/`, `steps/`, and `task.toml` when `task.toml` is present.
4. **Config and verification.** Loads `swarmory.toml` automatically when present (or use `--config <file>`). Open-ended missions do not auto-enable `verify`. They run with zero Docker calls on `--sandbox local`, or inside containers on `--sandbox docker`, `modal`, `daytona`, `e2b`, or any other Harbor backend.

## Verified missions (Harbor task format)

Verified missions use standard Harbor task files (`task.toml`, `instruction.md`, `environment/`, `tests/`, `solution/`). Because they follow Harbor's task specification, both Harbor (`harbor lint`, `harbor run`) and Swarmory can run and verify them on any sandbox backend.

```text
my-verified-mission/
  task.toml               # Harbor task config plus optional [metadata.swarmory]
  instruction.md          # Mission brief (canary lines stripped automatically)
  environment/
    Dockerfile            # Container environment for agents and verifier
    workspace/            # Optional starter files copied into /app/
  tests/
    test.sh               # Runs inside a fresh verifier container and writes /logs/verifier/reward.json
  solution/
    solve.sh              # Reference oracle solution for `harbor run -a oracle`
```

When `swarmory run <path>` detects `task.toml` with a verifier (`tests/test.sh`, `tests/test.bat`, or `steps/`), Swarmory auto-enables the built-in `verify` Extension unless you disable it in `swarmory.toml` (`[[extension]]` with `use = "verify"` and `enabled = false`). It also reads optional verifier settings from `[metadata.swarmory]` in `task.toml`.

### Private benchmark mode (`live_feedback = false`)

By default, `verify` runs in private benchmark mode (`live_feedback = false`). Agents never see `tests/`, cannot call `verify.submit`, and receive `{"mode": "private"}` from `swarmory read verify`. Any `verify.score` event writes to `events.sqlite` for the viewer and CLI with empty `event_topics`, so it never enters `/deliver` or `inbox`.

When the run ends, `verify` runs `tests/test.sh` inside a fresh no-network Harbor verifier container against the latest commit on each team's branch (labeled `source="branch"`, or `source="last_push"` for a fallback to the most recent team push if the branch has no accepted changes). Swarmory syncs only the git delta (`git diff-tree`) from `refs/seed` to the candidate commit. This handles file additions, modifications, deletions, and type changes without needing `git` inside the verifier image.

### Live scoreboard mode (`live_feedback = true`)

For optimization missions where agents need numeric scores to iterate, set `live_feedback = true` in `[metadata.swarmory]` inside `task.toml` (or on the `verify` Extension block in `swarmory.toml`):

```toml
[task]
name = "swarmory/golf"

[metadata.swarmory]
live_feedback = true
metric = "bytes"
better = "lower"
min_improvement = 0.0
frozen = ["check", "try.sh"]
```

When `live_feedback = true`:

- Workers can submit `verify.submit` via the native `verify_submit` MCP tool or `swarmory act verify.submit [--commit <sha>] [--note "..."]`. The receipt pins the attempt ID, commit and target branch.
- `verify` checks optional `frozen` paths against `refs/seed`, grades the commit in a fresh no-network Harbor verifier container, and reads `rewards[metric]` from `/logs/verifier/reward.json`.
- If the submission passes and improves the score under `better` and `min_improvement`, `verify` asks the Git extension to merge it. Git enforces the same peer approvals and branch checks as a direct merge. A changed merge tip must also pass grading. Follow `git.merged` or `git.merge_failed` for the result.
- `verify.score` reports numeric scores and pass/fail state only. It never leaks `test.sh` or verifier stdout to agents.

### Verifier backend (`verifier_env`)

When you run a verified mission with `--sandbox local`, `verify` defaults `verifier_env` to `"docker"` because Harbor `test.sh` writes to `/logs/verifier/`. When you run with any Harbor sandbox (`docker`, `modal`, `daytona`, `e2b`, or another backend), `verifier_env` defaults to that same backend. You can override `verifier_env` on the `verify` Extension in `swarmory.toml`.

For lightweight local checks on an open-ended mission without a Harbor task, configure `verify_cmd = ["pytest", "-q"]` on the `verify` Extension instead.

## Included example missions

Swarmory ships with three ready-to-run missions in `missions/`:

| Mission | Type | What it tests |
| --- | --- | --- |
| [`missions/build`](../missions/build) | Verified mission (Harbor task, private `live_feedback = false`) | Six Python utility functions in `environment/workspace/`, graded on `on_stop` by `tests/test.sh`. |
| [`missions/golf`](../missions/golf) | Verified mission (Harbor task, `live_feedback = true`, `metric = "bytes"`, `better = "lower"`) | Code-golf optimization with `verify.submit` and beat-to-merge branch updates. |
| [`missions/eval-factory`](../missions/eval-factory) | Open-ended mission (`instruction.md`, `swarmory.toml`, `jobs_ext.py`) | Multi-agent evaluation engineering workflow using `./jobs_ext.py:JobsExtension` and `examples/extensions/review.py:ReviewExtension`. |

Run a verified Harbor mission (`verify` attaches automatically; add `--no-web` for closed-book benchmarks):

```sh
uv run swarmory run ./missions/golf \
  --agents claude-code:claude-sonnet-4-6=2,codex:gpt-6.3-astra=2 \
  --kit team \
  --no-web \
  --sandbox docker \
  --budget 5.0 \
  --seconds 300
```

Validate any verified mission directly with Harbor's own CLI before running a swarm:

```sh
uv run harbor lint ./missions/build
uv run harbor run -p ./missions/build -a oracle --env docker
uv run harbor run -p ./missions/build -a nop --env docker
```

You can also run a Swarmory team inside any Harbor benchmark job using Harbor's `-a` agent flag (`swarmory.harbor_agent:SwarmoryAgent`). It stages Swarmory and its pure-Python server dependencies directly from the host (zero `pip install` inside the task container). On local Docker/Podman containers that can reach the host, it runs the coordinator and model proxy on the host (keeping LLM credentials out of the container, streaming live logs to the host, and exporting the final merged commit back into `/app`). On remote backends such as Modal or strict `no-network` containers, it runs in-container with `git.export_dir` finalization and reports spend and split token counts back to Harbor:

```sh
# Homogeneous team
uv run harbor run -p ./missions/build \
  -a swarmory.harbor_agent:SwarmoryAgent \
  -m anthropic/claude-haiku-4-5 \
  --ak count=4 --ak seconds=900 --ak budget=10 \
  --env docker

# Mixed-model / multi-harness team (or pass --ak config_path=./swarmory.toml; git.export_dir attaches automatically)
uv run harbor run -p ./path/to/tb-task \
  -a swarmory.harbor_agent:SwarmoryAgent \
  --ak agents="claude-code:claude-opus-5-5=2,agy:gemini-4-neon=2" \
  --ak seconds=900 --ak budget=10 \
  --env modal
```

## Comparing runs on the same mission

Because every event, `verify.score`, and dollar charge lives in `events.sqlite`, you can run two teams or two Extension configs on the same mission and compare them at equal spend:

```sh
uv run swarmory compare runs/<run-a> runs/<run-b>
```

Add `--trust-extensions` if either run uses a custom `.py` Extension whose state you want replayed during comparison.

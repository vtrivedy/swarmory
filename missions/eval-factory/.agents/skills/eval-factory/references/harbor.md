# Harbor commands and measurement

Practical reference for Harbor 0.27.0 and later. Check your version with `harbor --version`, inspect flags with `--help`, and see [Harbor docs](https://harborframework.com/docs) or [`harbor-framework/harbor`](https://github.com/harbor-framework/harbor) for full schemas. If you run inside Swarmory, queue jobs through `running-harbor-jobs` instead of calling `harbor` or `docker` directly.

Contents: [discovery and baselines](#harbor-discovery-and-baselines), [running models](#run-models), [reruns and regrades](#rerun-outages-and-regrade), [calibrating and mining traces](#calibrate-by-running-models-and-mining-traces), [measuring and reporting](#measure-and-report), [reuse and release](#reuse-suites-and-release), and [all-0 or all-1 triage](#triage-all-0-or-all-1).

## Harbor discovery and baselines

Use Harbor's built-in CLI to scaffold, browse, lint, and verify baselines before spending tokens on models.

```bash
harbor --version                       # >= 0.27.0
harbor task init                       # scaffold a minimal Harbor task
harbor datasets list                   # browse open tasks to reuse or adapt
harbor lint --select ALL tasks/<name>  # 18 built-in Harbor static checks
harbor job schema                      # inspect JobConfig YAML schema
harbor run -p tasks/ -i <name> -a oracle -k 1 -n 1 --env docker -y
harbor run -p tasks/ -i <name> -a nop -k 1 -n 1 --env docker -y
```

Always prove `oracle` passes (run 3 times if the environment or tools could be flaky) and `nop` fails (`0.0` without verifier crashes). On Linux Docker, Harbor enforces `no-network` and `allowlist` policies through an nftables sidecar. If your host Docker kernel lacks nftables, use Linux Docker or `--env modal`.

| Harbor 0.27.0 gotcha | Cause and fix |
|---|---|
| `Task.is_valid_dir` fails | Set `[task] name = "org/name"` with no placeholders or spaces |
| Separate verifier runs as `agent` or misses `/tests` tools | Missing `tests/Dockerfile` causes Harbor 0.27.0 to fall back silently to `environment/`. Add `tests/Dockerfile`. |
| `[verifier.environment] docker_image` fails with missing `/tests/test.sh` | Harbor sets `bundled_tests=True` when `docker_image` is set and skips uploading `tests/`. Use `tests/Dockerfile` instead. |
| `VerifierOutputParseError: Non-numeric reward` | Keep only finite numbers in `reward.json` and put details in `grade.json` |
| `ConflictError: sandbox was created without a domain allowlist` | Pass `--allow-environment-host` instead of `--allow-agent-host` |
| `Temporary failure resolving 'deb.debian.org'` | A `no-network` task cannot install the agent CLI at runtime. Preinstall it in `environment/Dockerfile`. |
| Clean checkout fails while working tree passes | A `.gitignore` rule hid a required file. Fix `.gitignore` and commit. |

## Run models

Fetch the exact model ID from your endpoint (or verify credentials with `harbor agent auth <agent>`). Keep flags identical across models on one agent CLI so comparisons stay fair.

```bash
# Direct provider or custom proxy using Harbor 0.27.0 auth flags
harbor run -p tasks/ -i <name> -a claude-code -m <model> -k 3 -n 3 --env docker \
	--allow-environment-host <endpoint host> --job-name <job-name> \
	--base-url "$ENDPOINT" --api-key-name ENDPOINT_API_KEY

# Explicit agent env vars (single quotes keep secrets out of logs)
harbor run -p tasks/ -i <name> -a codex -m <model> -k 3 -n 3 --env docker \
	--allow-environment-host <endpoint host> --job-name <job-name> \
	--ae "OPENAI_BASE_URL=$OPENAI_ENDPOINT" --ae 'OPENAI_API_KEY=${ENDPOINT_API_KEY}'
```

For multi-model suites or reproducible team runs, commit a Harbor `JobConfig` YAML and run `harbor run -c job.yaml` (preview with `--dry-run`).

```yaml
job_name: measure-suite-v1
n_attempts: 3
n_concurrent_trials: 4
environment:
  type: modal
agents:
  - name: claude-code
    model_name: anthropic/<pinned-model>
datasets:
  - path: tasks/
```

Key run options to keep in mind.

- Pass `--allow-verifier-host <judge host>` when a judge verifier needs runtime network access.
- Pass `--timeout-multiplier` to scale timeouts without editing `task.toml`.
- Pin the inference provider (for example `:deepinfra` on router endpoints) when multiple providers serve one model, because quantization and context limits vary.
- Inspect agent trajectories in ATIF format at `jobs/<job>/<trial>/agent/trajectory.json` (and use `harbor check` or `harbor analyze` for built-in Harbor diagnostics).
- For Codex on a non-OpenAI endpoint, write `~/.codex/config.toml` after `USER agent` so compaction routes to your endpoint.

## Rerun outages and regrade

Resume a job while filtering out verified transient provider and sandbox exceptions. Inspect `NonZeroAgentExitCodeError` before filtering it out so genuine agent crashes are not silently scrubbed.

```bash
harbor job resume -p jobs/<job> \
	-f ApiResponseStalledError -f ApiRateLimitError -f ApiOverloadedError \
	-f ApiInternalServerError -f ApiConnectionClosedError -f ApiUsageLimitError \
	-f NetworkConnectionError -f EnvironmentStartTimeoutError \
	-f SandboxLikelyOutOfMemoryError -f DownloadVerifierDirError
```

Harbor 0.27.0 already excludes `AgentTimeoutError`, `ContextLengthExceededError`, `ContextWindowExceededError`, `AgentSafetyRefusalError`, `OutputTokenExceededError`, `NonZeroAgentExitCodeError`, and verifier errors from automatic retries (`RetryConfig.exclude_exceptions`). To retry only specific transient outages during a run, pass `-r <retries> --retry-include <type>`.

To test a modified verifier or updated rubric without new model calls, use `harbor job regrade` (requires separate verifier mode, declared `artifacts`, and matching `[task].name` in `task.toml`, falling back to folder basename when `[task].name` is omitted).

```bash
harbor job regrade jobs/<job> -p tasks/<name> --env docker --job-name regrade-<name>-v2
```

Before final measurement, pin `FROM <image>:<tag>@sha256:<digest>` (`docker buildx imagetools inspect <image>:<tag> | grep -m1 Digest`), pin packages, agent CLIs, and judge models, and commit `tasks/<name>/`.

## Calibrate by running models and mining traces

Passing `oracle` and `nop` only proves the task runs. Real calibration happens by running models and reading their ATIF traces (`agent/trajectory.json`).

1. **Start cheap, then span families.** Run one cheap model to catch setup bugs, then run two or three models from distinct families. Hold out one strong model for final measurement so you do not tune to it.
2. **Mine passing traces (shortest and fastest first).** Fast passes and weak-model wins often hide shortcuts, prompt leaks, weak assertions, or unguarded exploits from [references/environment.md](environment.md#known-exploits).
3. **Mine failing traces (quote the first upstream wrong step).** Downstream errors cascade, so diagnose the first point a run went wrong. Watch for six recurring eval defects:
	- **Unstated rule or shared second reading.** If strong models fail the exact same way, test a relaxed scratch verifier with `harbor job regrade`. If regraded runs pass, clarify `instruction.md` or accept both valid readings.
	- **UI or tool mismatch.** Displayed labels disagree with verifier strings, a tool is missing, or a coding task's scope check penalizes the agent's own scratch tests.
	- **State-capture drift.** The agent succeeded inside the container, yet unflushed DB WALs, buffered service state, or undeclared paths were missed by `artifacts`.
	- **Early stops and false success declarations.** Agents quit with budget left or claim success on broken output. Distinguish agent failure from a premature agent-CLI termination bug by comparing across models.
	- **Rubric blind spots.** On knowledge-work tasks, send cross-family blind attempts to a rubric critic with `solution/` hidden ([references/judges.md](judges.md#generate-rubrics-from-cross-model-critique)) and regrade.
	- **Infrastructure outages versus agent crashes.** Separate provider rate limits or sandbox OOMs (rerun unscored) from timeouts, context-window overflows, and safety refusals (keep in the denominator).
4. **Get a fresh eye when stakes are high.** Because you know your hidden intent, ask a fresh session or second model family to blind-solve from `instruction.md` alone (solvability check), audit `instruction.md` against `tests/`, or try breaking the task as an adversary. Fix defects at the owning layer and save a regression test.

## Measure and report

Never reuse tuning runs as final scores. Freeze the task, commit it, and run fresh trials.

- **Account for variance honestly.** Small run counts carry wide uncertainty (for example 7 of 10 spans roughly 40 to 90 percent). Run multiple trials per task (or 3 to 5 trials across a multi-instance suite) and keep the first `N` clean runs in start order so reruns cannot cherry-pick passes.
- **Pick the right reliability metric.** Report `pass@k` (at least 1 of `k` passes) for human-reviewed workflows, and `pass^k` (all `k` pass) for unattended production pipelines. A 70 percent average pass rate hides whether an agent solves 70 percent of tasks every time (`pass^5 = 70%`) or solves every task 70 percent of the time (`pass^5 = 17%`).
- **Measure velocity and attention, not just dollars.** Cost per task rewards models that quit early and fail cheaply. Report tokens, wall-clock duration, early stops, false success claims, and `failed_checks` tallies beside pass rate and partial or continuous scores.
- **Record full conditions and baselines.** Always state the `(model, agent CLI and version)` pair, inference provider pin, commit SHA, `nop` score, untested scope, and judge calibration rates (`PROVISIONAL` if human labels are pending). Keep an **LLM blind-solve check** strictly separate from a **Human domain-expert baseline**.

## Reuse, suites, and release

Keep these habits when scaling beyond one local task.

- **Check before reuse.** Before adapting an open Harbor task, inspect its claim, environment, tool visibility, trace format, reference solution, and verifier, and run `oracle` plus a baseline model unchanged first.
- **Suite splits.** Repeated runs on one task reduce rollout noise, not between-task variance. For general capability claims, build a parameterized multi-instance suite split into a public dev set and a gated held-out test set.
- **Component-level openness.** Secrecy alone does not stop saturation, and closed tasks hide defects. Keep only active held-out test items gated with explicit revisit conditions, and open specs, dev splits, containers, verifiers, tolerances, public ATIF traces, run records, and correction logs.
- **Maintenance and retirement.** Track bug fixes and dependency drift in versioned releases. When retiring saturated tasks from a suite, keep a small fixed companion subset so scores stay comparable across versions.

## Triage all-0 or all-1

If every run scores 1, read the shortest passes for shortcuts. If passes are valid, keep the task as a regression check and harden a copy ([references/environment.md](environment.md#make-tasks-harder-in-realistic-ways)).

If every run scores 0, check in this order.

1. Separate infrastructure failures (no grade from an outage) from scored zeros (timeouts and context limits count as zeros).
2. Run `oracle`. If it fails, fix `solve.sh`, the key, or the verifier.
3. Tally which check failed most often. One check failing everywhere points to a verifier bug or unstated rule.
4. Test whether independent models share a valid second reading via a relaxed scratch `harbor job regrade`.
5. If every failure is a true capability failure, weaken one condition on a copy until at least one model passes.

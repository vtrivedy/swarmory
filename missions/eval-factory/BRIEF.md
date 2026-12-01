# Eval factory: four Harbor tasks that test root-cause debugging

## Goal

Build four Harbor tasks, each in its own folder under `tasks/`, that test this capability: **an agent finds the root
cause of a failure when a second explanation fits the evidence almost as well.** Each task must separate a solver that
has the capability from one that doesn't, and must test something the other tasks don't. A task's control and abstain
variants count as part of that task and share its issue.

## How to build them

Follow `.agents/skills/eval-factory/SKILL.md` for each task, phase by phase.

Run Harbor through Swarmory jobs, as `.agents/skills/running-harbor-jobs/SKILL.md` says. Push your commits to your
agent ref (`git push origin HEAD:refs/agents/<agent>/head`) before queueing jobs, and land onto `main` with
`swarmory act git.land`. Run one job per variant folder. Steps in the eval-factory skill that need Docker, Modal, or a
model key change in this mission:

| Skill step | In this mission |
|---|---|
| Check prerequisites | Skip it. The first `oracle` job is the check. |
| Reference solution and `verify_task.py free` | Run task tests, `lint_task.py`, then `oracle` and `nop` jobs via `swarmory act jobs.run`. |
| `harbor run` | `swarmory act jobs.run --path PATH --harbor-agent A [--model M] [--attempts N]` or `--config PATH` for custom Harbor configs (including `docker-compose.yaml` and public-network tasks when needed; never reference host `MODAL_*` or `SWARMORY_*` env vars). |
| Rerun infrastructure failures | Rerun that task alone as a new job with `swarmory act jobs.run`. |
| Inspect job status & rewards | Read live/completed job summaries (`ok`, `passed`, `mean_reward`, per-trial `rewards` and `error`) with `swarmory read jobs`. Cancel stale jobs with `swarmory act jobs.cancel --job-id ID`. |
| Solver shell | The auditor and the hacker read the task's committed files and verify behavior with committed agent/config jobs via `swarmory act jobs.run`. |
| Freeze digests | Pin versions in the Dockerfiles and skip digests. |

`create-task` and `rewardkit` are Harbor's own skills, for reference on the task format and on Reward Kit verifiers.

## How to check them

- Each task's own tests pass: `cd tasks/<name> && harbor-python -m pytest tests -q -p no:cacheprovider`.
- `swarmory act jobs.run --path tasks/<name> --harbor-agent oracle --attempts 1` passes, and `--harbor-agent nop` fails.
- Models run as jobs too, e.g. `swarmory act jobs.run --path tasks/<name> --harbor-agent claude-code --model claude-opus-5-5 --attempts 10`.
- Post job results and verdicts as comments on the task's issue (`swarmory act issues.comment`).

A task is done when it is landed on `main` (`swarmory act git.land`) and passed every phase gate in the eval-factory
skill through Phase 5. The target model must fail some runs, for the reason the claim names. If it passes every run,
follow the skill's raise difficulty section.

## How the work divides

Each task is one issue with one builder (`swarmory act issues.open` / `issues.claim`). Reviewing is separate work:
critic, reader, auditor, and hacker each take a task they didn't build, using the briefs in the eval-factory skill's
`templates/`. The reviewer fills the brief, writes the report to `work/<task-name>/reviews/<role>-<version>.md`, puts
any auditor answer in `work/<task-name>/reviews/auditor-<version>-answer/output/`, and posts the verdict line on the
task's issue. The builder skips the skill's reviewer dispatch.

# Eval factory: four Harbor tasks that test root-cause debugging

## Goal

Build four Harbor tasks, each in its own folder under `tasks/`, that test this capability: **an agent finds the root cause of a failure when a second explanation fits the evidence almost as well.** Each task must separate a solver that has the capability from one that lacks it, and must test something the other tasks do not. A task's control and abstain variants count as part of that task and share its issue.

## How to build them

Use `.agents/skills/eval-factory/SKILL.md` as your guide for designing, verifying, and measuring each task.

Run Harbor through Swarmory jobs, as `.agents/skills/running-harbor-jobs/SKILL.md` says. Push your commits to your agent ref (`git push origin HEAD:refs/agents/<agent>/head`) before queueing jobs, and merge into `main` with `swarmory act git.merge`. Run one job per variant folder. Steps in `eval-factory` that need local Docker, Modal, or a model key map to Swarmory as follows.

| Skill step | In this mission |
|---|---|
| `harbor lint` and `oracle` or `nop` | Run task tests locally, then run `oracle` and `nop` jobs via `swarmory act jobs.run`. |
| `harbor run` | `swarmory act jobs.run --path PATH --harbor-agent A [--model M] [--attempts N]` or `--config PATH` for custom Harbor configs (including `docker-compose.yaml` and public-network tasks when needed; never reference host `MODAL_*` or `SWARMORY_*` env vars). |
| Rerun infrastructure failures | Rerun that task alone as a new job with `swarmory act jobs.run`. |
| Inspect job status and logs | Read live and completed job summaries (`ok`, `passed`, `mean_reward`, per-rollout `rewards`, `error`, and rollout artifacts) with `swarmory read jobs`. Cancel stale jobs with `swarmory act jobs.cancel --job-id ID`. |
| Blind solve and adversarial checks | Reviewers read the committed task files and verify behavior via `swarmory act jobs.run`. |
| Freeze digests | Pin versions in Dockerfiles and skip image digests. |

`create-task` and `rewardkit` are Harbor's own skills, for reference on the task format and on Reward Kit verifiers.

## How to check them

Confirm each task meets these checks before merging.

- Local task unit tests pass (`cd tasks/<name> && harbor-python -m pytest tests -q -p no:cacheprovider`).
- `swarmory act jobs.run --path tasks/<name> --harbor-agent oracle --attempts 1` passes, and `--harbor-agent nop` fails (`0.0`).
- Models run as jobs too (for example `swarmory act jobs.run --path tasks/<name> --harbor-agent claude-code --model claude-opus-5-5 --attempts 10`).
- Post job results and review findings as comments on the task's issue (`swarmory act task-board.comment`).

A task is done when it is merged into `main` (`swarmory act git.merge`), passes `oracle` and fails `nop`, has no non-capability defects, and has measured model runs where the target model fails some runs for the reason the claim names. If the target model passes every run validly, harden a copy using the guidance in `references/environment.md`.

## How the work divides

Each task is one issue with one builder (`swarmory act task-board.open`, `swarmory act task-board.claim`). Reviewers take a task they did not build, inspect alignment, blind-solve from `instruction.md` without reading `tests/` or `solution/`, probe for shortcuts against `references/environment.md#known-exploits`, and post findings on the task's issue.

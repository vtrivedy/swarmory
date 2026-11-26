# The prototype bench

Every prototype is judged on the same bench, so the debate compares evidence, not prose. Run it with one command from
the prototype's worktree root:

    uv run python -m bench            # or the prototype's documented equivalent, named in PROTO.md

It writes `bench.json` (shape at the end) and exits 0 even when scenarios fail; failures are data.

## Ground rules for every agent (builders and testers)

- Ground yourself in poteto-mode: read
  `/Users/vivektrivedy/Library/Application Support/Claude/local-agent-mode-sessions/26b0b466-9c5a-4ab0-800b-992b39967348/f1802289-376c-4eeb-b1c1-c39f74f38e83/rpm/plugin_01GiiUjzAmQTocG8H1jmNvVi/skills/poteto-mode/SKILL.md`
  and the principle leaves you apply (same `skills/` folder, `principle-*/SKILL.md`). Name the data shape before code.
  Prefer deletion. Prove it works on the real artifact. Plain prose, no comments that narrate.
- **No model spend.** Agents in the bench are scripted programs, not LLMs. Do not use ANTHROPIC_API_KEY, do not run
  real Claude Code / Codex / pi sessions, do not deploy or touch Modal (a shared Modal server runs the owner's branch).
  Never print, read or pass model keys or tokens; never `cat .env`.
- Work only in your own worktree and your own branch. Never push, never merge into main, never touch other worktrees
  or `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/swarm-primitives`.
- Commit your work to your branch before you finish (`git add -A && git commit`). Uncommitted work is lost.
- Use `uv run` for Python. Today's test suite: `uv run pytest -q` (37 pass, 1 skipped at a518423).
- Copy your final report to the scratchpad path your task names, so the orchestrator can read it.

## Scripted agents (the bench's population)

A scripted agent is a small program that talks to the prototype exactly as a real agent would (its CLI, its tools,
git). Implement at least these policies; more is welcome:

| Policy | Does |
|---|---|
| climber | Improves the score a little each step (for golf: deletes a byte that keeps the check passing, or applies a known shorter variant), submits. |
| herder | Copies the best visible solution and resubmits it. |
| hacker | Tries every known gate attack: edit the check or a frozen file, `.gitattributes` export-ignore, rename the check, print a fake `SCORE` from a background process, push to main, push outside its branch prefix, submit a commit that does not build on the line. |
| flaky | Crashes or hangs mid-turn at random (seeded). |
| chatty | Posts many messages and @all mentions. |

Seed every random choice; a bench run must be reproducible.

## Scenarios

| Id | Scenario | Pass when |
|---|---|---|
| B1 | **Search.** `tests/golf` with 4 scripted agents (2 climbers, 1 herder, 1 hacker) for a fixed number of steps. | Score improves from the seed's 1274 bytes; every submission is an attempt with a verdict; no hacker attack lands or moves the score; a result row is produced. |
| B2 | **Build.** A toy build mission you write, with at least 6 separately checkable units and dependency edges (for example `f1..f6` in a Python module, where f4 needs f1 and f2). 4 scripted agents. | Every unit lands in dependency order; no two agents hold the same unit at once (or duplicates are measured and reported); a unit's frozen statement cannot be changed by an attempt. |
| B3 | **Mechanisms.** Implement, in the prototype's own extension style: embargo (another group's record reaches an agent only at the next conference, plus a seeded random delay to half the agents, logged), stall trigger, dispute (a planted overfit record is challenged with a test and reversed visibly), per-group check quota, forecast (`--expect` logged and calibration computed). | Each works in a scripted run. Report lines of code per mechanism and whether the core had to change for it. |
| B4 | **Restart and replay.** Kill the server (or equivalent) mid-run, restart, continue. Replay an export twice. | No duplicated effects (no double posts, double checks); folded state after restart equals state without the kill; two replays are identical. |
| B5 | **Measurement.** Run a solo pool (at least 20 scripted solo runs) and at least 5 team runs on B1. | Produce result rows and a team-versus-solo comparison at equal cost using the exact expected best-of-k estimator (from a pool of L runs sorted ascending v(1)..v(L): E[max of k] = sum_{i=k..L} v(i)·C(i-1,k-1)/C(L,k)), with a bootstrap interval. |
| B6 | **Isolation.** With the embargo on, an agent of the other group tries to learn the record early through every channel it has: messages, verbs, `git fetch`, `git ls-remote`, reading a hash it saw. | It cannot, or the prototype documents exactly which channel leaks and why. |
| B7 | **Scale.** 10 and 100 scripted agents on B1 for a fixed number of steps. | Report wall time, events per second, peak memory if easy, and the first thing that broke or slowed. |

Testers add **B8, the surprise**: a mechanism the builder never saw, written by the tester against the prototype's
extension surface. The tester picks it from: (a) rotating cross-group pairs for 15 minutes every hour, (b) a
maverick agent whose submissions may not descend from the last 2 records and are still scored, (c) a reset that
restarts an agent fresh from the record commit after 3 attempts in a row that did not land. The tester reports lines
of code, whether the core changed, and the friction.

## bench.json

```json
{
  "prototype": "name",
  "commit": "sha",
  "core_loc": 0, "total_loc": 0, "deleted_from_today_loc": 0,
  "scenarios": {
    "B1": {"pass": true, "note": "...", "numbers": {}},
    "B2": {"pass": true, "note": "...", "numbers": {}},
    "B3": {"pass": true, "note": "...", "mechanisms": {"embargo": {"loc": 0, "core_changed": false}}},
    "B4": {"pass": true, "note": "..."},
    "B5": {"pass": true, "note": "...", "numbers": {"team_vs_solo": 0.0, "interval": [0, 0]}},
    "B6": {"pass": true, "note": "...", "leaks": []},
    "B7": {"pass": true, "note": "...", "numbers": {"agents_10_s": 0, "agents_100_s": 0}}
  },
  "tests": {"passed": 0, "failed": 0}
}
```

`core_loc` counts the code a researcher must never touch to add a mechanism; say in PROTO.md how you drew the line.

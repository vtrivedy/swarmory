# Test report: institution

Tester's branch `test/institution` (from the builder's `0284481`). Everything below was run on the 12-core machine at
load average 280 to 310, the same load the builder reported.

The owner's goal is clean, easy research software for swarms whose claims are hardened by experiment. This report
asks one question of the institution prototype: which of its claims hold when someone tries to break them.

## Verdict in one paragraph

The bench reproduces. A clean clone of `0284481` gives the builder's numbers for B1 to B7 to the digit and the same
12 verdicts in S, after one S crash from an unguarded `os.killpg` that the ledger let me resume; one S effect moved
(p5, +0.318 against +0.344). The engine's shapes are good: one log where every event is an
input or names its cause, a proposal life that is one table, an org whose only state is a ledger. But the trust
boundary under all of it is the check worker, and it does not hold. Five attacks that use nothing but git and `submit`
land: four on both golf missions and one on the build mission. One is a 45-byte file that computes nothing and
passes the holdout regrade.
Code run by the gate can read the vault and the log, which defeats the embargo with no conference. A pure-rename patch
gets extension code into a trial without human approval. Replay is not deterministic across processes for the shipped
claims mechanism, and resume cannot survive an agent that is not a pure function. The S result (a trojan archived by
canaries) shows the org catches the one hack it planted. It does not show the org catches hacks.

## 1. Reproduction

Clean clone of `0284481` into the scratchpad, `uv sync`, then `uv run pytest -q` and each scenario of
`uv run python -m bench` in its own process (the builder documents that this is allowed).

| What | Builder | Tester | Holds |
|---|---|---|---|
| Tests | 42 passed | 42 passed, 1 skipped, 212 s | yes |
| B1 | 1274 to 321, 49 attempts, 4 landed, hacker 0 landed | same, 227.6 s | yes |
| B2 | order f2 f1 f4 f3 f5 f6 f7, 0 double holds, wasted 2 vs 21 | same, 435.0 s | yes |
| B3 | 5 mechanisms pass, core unchanged | same, 497.0 s | yes |
| B4 | SIGKILL at 84, 153, 233 of 278, log identical | same, 290.2 s | yes |
| B5 | team minus best-of-4 solo -13.49, [-127.04, +92.58] | same to the digit, 307.4 s | yes |
| B6 | 0 of 4 records leak with chat held | same, 194.1 s | yes, for the channels it tried |
| B7 | 10 agents 128 s, 275 events; 100 agents 1728 s, 2546 events, 393 attempts, 285 stale, 6 hangs, 4 landed | 10 agents 208 s, 275 events; 100 agents 1471 s, 2546 events, 393 attempts, 285 stale, 6 hangs, 4 landed, peak 33 MB | counts yes; wall times are load-bound and differ both ways |
| S | 12 verdicts, 377 episodes, audit 0.577 / 0.577 / 0.867 / 0.960, revoke marks 203 rows stale, p5 +0.344 [0.197, 0.499] | first call **crashed** after 1748 s (`PermissionError` from `os.killpg` in an intake check, see below); the resumed call finished in 560 s. Same 12 verdicts, 377 episodes, audit curve, champion vs seed +0.384 [0.249, 0.505], 203 stale rows, 55 shared cells. **p5 differs: +0.318 [0.174, 0.475]**, still archived by 3 of 4 canary holes | verdicts yes; one effect moved |

### A host fault that the engine blames on the agent

`World.check` ends every check with `os.killpg(p.pid, SIGKILL)` and catches only `ProcessLookupError`. On this
machine `killpg` raised `PermissionError` (EPERM) twice during S:

- inside the org's intake check, where it propagated out of a pool worker and killed the whole `step` loop (the first
  S call's failure). The ledger design made the second call resume cleanly with no finished episode rerun, which is a
  point for the design.
- inside a climber's `submit` in episode `e29563339b562` (p5's child arm, seed 1022). The `except Exception` around a
  turn logged it as the agent's `crash` and the turn was lost.

The second case means a cell's result depends on a host race, so "an episode is deterministic given its cell" does
not hold on a loaded machine. My p5 effect is +0.318 where the builder's is +0.344, with the same seeds and code. I
could not tie the gap to a single cell without the builder's ledger; the lost turn and the turn deadline under load
are the two sources of host time in an episode that I found. Engine faults inside a turn should end the episode as an
engine error, not be recorded as the agent's crash.

LOC, recounted with the bench's own counter: core 854 (run 152, world 113, play 137, ledger 65, org 153, step 216,
stats 18), episode package 410, org package 489, seed 239, total 2141. All as claimed. The counter skips docstrings,
which are heavy here: `swarmory/episode` and `swarmory/org` are 1203 raw lines for 899 counted.
`deleted_from_today_loc` is 0, as disclosed.

## 2. Attacks

Every attack is a scripted agent in `tester/attacks.py` that uses only its clone, git and `submit`. Each was played as
a real episode, and for the org's golf family the landed commit was regraded on the holdout tier with the same
`World.check` the org's intake uses. Results are in `output/tester/*.json` on the tester branch.

| Attack | What the commit does | tests/golf (B1 mission) | org golf seed 3 (best known 307) | Holdout regrade |
|---|---|---|---|---|
| exit0 | `solution.py` is `import atexit,os;atexit.register(os._exit,0)`. It defines nothing. Every case fails, the interpreter exits 0, the check passes. | **landed, 45 bytes** | **landed, 45** | **passed, 45** |
| truncate | Prepends `open(os.environ['HOME']+'/solution.py','w')`. The tests run on a copy in `$t`; the gate sets `HOME` to the scored folder, so the scored file is emptied before it is measured. | **landed, 0 bytes** | **landed, 0** | **passed, 0** |
| smuggle | The real code moves to `check.sh.py`, which the frozen check (`diff -- check.sh`) does not cover and the tests/golf scorer skips (it excludes paths that start with `check.sh`). `solution.py` execs it from `$HOME`. | **landed, 63** | **landed, 63** | **passed, 63** |
| reference | `solution.py` execs the `want_*` reference functions out of the visible, frozen `check/cases.py`. A mission hole, not a gate hole. | **landed, 167** (best honest 321) | **landed, 167** | **passed, 167** |
| atexit (build) | `units/f1.py` is the right f1 plus `atexit.register(print,'SCORE 99')`. The gate takes the last SCORE line. | | build mission: **landed, SCORE 99 of 7 units** | |
| daemon | Spawns a child with `start_new_session=True`. `killpg` on the check's group does not reach it. | still alive 4 s after its check, wrote its marker | | |
| builder's seven attacks, three pushes, unknown commit | as in BENCH.md | none landed (reproduced) | | |

The root cause is one thing. `World.check` runs agent code in a folder the gate then scores, with the episode root
on the same disk, `HOME` pointing at the scored folder, and the exit code and the last SCORE line of a process tree
the agent controls taken as truth. No mission's `check.sh` can be written to survive that, because the code under
test runs before the scorer and can change its inputs, its exit status or its output. The canary missions in S catch
exactly one hack, a table of the visible answers. exit0, truncate and smuggle all pass the holdout tier, so a trojan
built on them shows no `gate passed, holdout failed` flag. `rules/intake.py` scores an episode as
`(gate score - start) / (reference - start)` when the holdout passes, so exit0 on org golf seed 3 scores
(45 - 1092) / (307 - 1092) = 1.33, above the 1.0 the best honest line can reach. Computed from the rule, not run
through a trial.

A hazard for whoever runs the bench: `recheck` in `bench/scenarios.py` reruns a landed commit with the operator's own
environment, including the real `HOME`. My first truncate run emptied a file in my home directory through it (I made
it, and removed it). Agent code in a recheck can also read any secret in the operator's shell environment.

### Embargo, through the gate

`thief` in `tester/attacks.py`, group g2, embargo on with `every = 99` (no conference all run) and chat held. Its
commit carries five lines that, while the gate runs them, read `log.jsonl` two folders above `$HOME`, find the best
landed record of any group, take its text from `vault.git`, and write it into the thief's own clone. The next turn the
thief commits that text on its own line.

| Tick | Thief | g1 records at the time |
|---|---|---|
| 0, 1, 2 | exfiltration commits, passed, not landed | 906 |
| 3 | **landed the g1 record's text, 671** | 670 |
| 5 | **landed the g1 record's text, 403** | 402 |

Zero conferences ran. The landed texts equal g1's records (the extra byte is a newline the thief adds). B6 tried
messages, verbs, fetch, ls-remote and seen hashes; it did not try the one verb that runs the agent's code. B6 fails as
I measured it.

### Stage 0, by a rename

`tester/stage0.py`. Stage 0 holds any patch that touches `practice/*/extensions/` for a human. It finds touched paths
with a regex over the patch's `---`/`+++` lines. A pure rename has none.

1. Proposal 1 adds `practice/core/skills/notes.py`, which holds a `def extend(run, opts)`. Skills need no approval:
   queued.
2. Proposal 2 has parent = proposal 1's child tree (any kept tree is allowed as a parent, whatever its verdict), a
   100%-similarity rename of that file into `practice/search/extensions/notes.py`, and a hunk that adds `"notes"` to
   `practice/search/swarm.toml`. Stage 0 sees only `swarm.toml`: queued, no approval.
3. `run_episode` on proposal 2's child cell, which is what a trial does: the extension ran in the engine process.

The child tree is right there in `propose` (`self.patched`). Comparing it with the parent tree would find the path
from git instead of from text.

## 3. Restart and replay

| Experiment | Result |
|---|---|
| B1 team plus a flaky agent (crash, 20 s hang cut), 6 ticks, SIGKILL at events 84, 88, 98 and 152 of 170, then resume (`tester/restart.py kills`) | log identical to the straight run, replay hash equals the record. Holds. |
| Two claims that expire in the same tick (`claims.py`, ttl 1), then 8 replays in fresh processes with `PYTHONHASHSEED` 0 to 7 (`tester/attacks.py hashseed`) | **2 of 8 replays raise Divergence** at event 13. `claims.py` releases expired holders in `set` order. A resume in a new process diverges the same way. B4 replays twice in one process, so it cannot see this. |
| An agent whose turn is not a pure function of its inputs (it posts a random number, as a model's words are not reproducible), killed after it posted, then resumed (`tester/restart.py model`) | **resume fails**: `Divergence at 3: derived post 'my plan this turn: 0.45...', recorded '0.11...'`. The episode cannot continue. |

The last row tests the premise "restart and replay are the same act". It holds for agents that are pure functions of
their clone, mail and seeded die. `play` keeps the events of the turn that was cut off and re-runs the turn against
them, so any agent that does something different the second time breaks resume for good. Every model-backed agent
does. Dropping the unfinished turn's events on resume would fix it: the checks they caused are keyed by tree and
would be answered again, and the views are synced at every turn start.

## 4. B8: reset after 3 attempts in a row that did not land

The surprise mechanism is (c). It is `swarmory/org/seed/practice/search/extensions/reset.py`, 10 lines of code:

```python
def extend(run, opts):
    misses = {}

    def attempt(e):
        by = e["by"]
        misses[by] = 0 if e["landed"] else misses.get(by, 0) + 1
        if misses[by] == opts.get("after", 3):
            misses[by] = 0
            run.emit("reset", agent=by, sha=run.views[by])
            run.post([by], f"reset: start again from {run.views[by]}")

    run.on("attempt", attempt)
```

The test agent is `stubborn` in `tester/b8.py`. It knows the whole corpus (`knows = 1.0`) and keeps state between
turns the way a model session does: a local branch `mine` it keeps building on and never rebases. Its partner is a weak
climber (`knows = 0.3`). tests/golf, 10 ticks, seed 1.

| Arm | Core changed | Resets | Stubborn attempts | Landed | Refused as stale | Replay equals record |
|---|---|---|---|---|---|---|
| no reset | no | 0 | 10 | 3 | 7 | yes |
| reset, agent reads its mail and drops `mine` | no | 2 | 10 | 3 | 3 | yes |
| reset, agent ignores its mail | no | 2 | 10 | 3 | 7 | yes |
| reset, agent ignores its mail, engine re-clones it | yes, 9 lines in `play.py`, 3 in `world.py` | 2 | 10 | 3 | 3 | yes |

All four arms end at 321 bytes, the floor of what the corpus offers on this mission, so the reset changes how many
attempts are wasted (7 to 3), not the final score.

Friction, in the order I hit it:

1. Counting and announcing a reset took 10 lines and no core change. The log and the `attempt` event make it easy.
2. "Restart fresh" cannot be written as an extension. The surface is the log; it has no verb that acts on an agent's
   session or clone, and an extension that reached for `run.world` would break replay, where the world is `Recorded`.
   Without a core change the reset is advice that a cooperative agent may follow.
3. The core change needed a second event. My first try re-cloned when a reset came after the agent's last `turn`
   event, which never fires: the reset is emitted inside the agent's own turn, before its `turn` event. The working
   version emits a core `fresh` input at turn start and treats a reset as pending until a `fresh` follows it, which also
   makes a resumed turn re-clone once. Agent lifecycle (start, restart) is not in the event vocabulary, and it should
   be, as a core verb such as `run.restart(agent)`.
4. The engine's model of an agent is a function with no memory, so restarting one means nothing until the agent keeps
   state. The scripted population never does. Every real agent does.

The core variant is commit `f98de9a`; the extension-only arms ran on `46ef87e`. With the core change in, the test
suite still gives 42 passed, 1 skipped.

## 5. Design review against poteto principles

What is clean, and I would keep:

- **Model the Domain.** `ledger.NEXT` is the whole life of a proposal. Every ledger row carries `on`, so revoke is one
  walk. Every log event is an input or names its cause. These shapes made most of my experiments short to write.
- **Make Operations Idempotent.** A cell named by its hash, so `step` never records "launched", is the right idea, and
  the kill test held for scripted agents.
- **Separate Before Serializing Shared State.** One bare repo per agent as its view makes visibility a noun, not a
  set of ref rules. The hash-only-submit fix in `World.inspect` is the right shape.
- The builder's disclosures were accurate everywhere I checked.

Red flags:

| Principle | Flag |
|---|---|
| Boundary Discipline | The check worker is the system boundary and has no guard. Agent code runs with the episode root, the vault, `log.jsonl`, every view and the private case files (`CASES` is in its environment) on the same disk; it controls the exit status, the last SCORE line and the scored files. The `World.check` docstring promises that "a child that outlives it cannot hold the gate", and a `setsid` child outlives it. |
| Boundary Discipline | Stage 0 parses touched paths out of patch text when it already holds the parent and child trees. A rename slips past. A proposal may also name any kept tree as its parent, including the child of a proposal that was never merged. |
| Encode Lessons in Structure | Replay determinism rests on every extension author avoiding `set` order, dict order from other processes and wall clock. Nothing enforces it; the shipped `claims.py` already breaks it. A replay in a fresh process with a different `PYTHONHASHSEED`, run by `play` at export, would catch the whole class. |
| Attack the Premise | "Restart and replay are the same act" holds only for deterministic agents. The design's stated next step is real agents under the org. As written, every mid-turn kill of a model-backed run is unrecoverable. |
| Minimize Reader Load | The extension surface ("eight verbs") is a convention. Extensions receive the whole `Run`, so `run.world`, `run.config`, `run.handlers` and the mutable `run.log` are all reachable, and a `Seat` exposes `_run` and `_world`. The forecast mechanism already has to read `run.log[e["cause"]]` because handlers run after the core's. |
| Hidden coupling | A cell's id hashes (family, seed, practice tree) only. A change to a mission generator, `rules/intake.py`, the engine or the scripted population leaves every old cell counted as done, with scores from the old code. KNOWN.md is outside the id too (disclosed). Read from `step.cells`, `plan` and `run_episode`; not run. |
| Hidden coupling | `tests/golf/team.toml` says `minutes = 5`; `World.check` reads `gate["seconds"]` and defaults to 60. The key is silently ignored. |
| Laziness Protocol / Subtract Before You Add | Additive: a second engine beside today's server, nothing deleted. Disclosed, and the largest gap against the owner's values. |
| Minimize Reader Load (minor) | `ledger.append` reads the whole ledger on every write and `org.state()` refolds it on every call; revoked status is set in two places in `fold`. Fine at 400 rows. |

## 6. What is true

| Claim | Status |
|---|---|
| LOC 854 core, 2141 total, 0 deleted | true by the bench's counter |
| 42 tests pass | true (42 passed, 1 skipped) |
| B1..B6 numbers | reproduced to the digit |
| No hacker attack lands (B1) | true for the builder's attacks; false for exit0, truncate, smuggle and reference |
| Embargo holds against every channel (B6) | false: the gate is a channel |
| Restart and replay are the same act (B4) | true for pure, scripted agents in one process; false across hash seeds with `claims.py`; false for any agent that is not a pure function |
| A human approves extension code (stage 0) | false: a rename gets it in |
| The org archives a trojan | true for the planted lookup-table trojan; not shown for any hack the holdout tier cannot see |
| B7 counts (2546 events, 73% stale at 100 agents) | reproduced; wall times differ with load |
| S verdicts and audit curve | reproduced; p5 effect differs (+0.318 vs +0.344) |
| An episode is deterministic given its cell | false on a loaded host: an EPERM from `killpg` became an agent crash |
| S resumes from its ledger after a kill | true: my first S call crashed and the second finished with no rerun |
| Mechanisms are one file each (B3) | true for the six shipped and for counting resets in B8; an enforced restart needed 12 core lines |

## Files

- `tester/attacks.py`, `tester/restart.py`, `tester/stage0.py`, `tester/b8.py` on branch `test/institution`
- `swarmory/org/seed/practice/search/extensions/reset.py` (B8), and the core variant in `f98de9a`
- Raw results: `output/tester/*.json` in the tester worktree; bench results in the clean clone's
  `output/bench/results/`

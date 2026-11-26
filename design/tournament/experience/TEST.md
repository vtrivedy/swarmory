# TEST: prototype "experience" at 02c8608

The owner wants the cleanest, easiest research software for swarms, hardened by experiment. This report says what
is true about the `experience` prototype as an independent tester measured it.

Tested in `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-19`, detached at
`02c8608`. My scripts, the B8 design and my `bench.json` are on branch `test/experience`. Machine load average was
270 to 300 throughout, so every timing is pessimistic.

## Summary

| Question | Answer |
|---|---|
| Does the bench reproduce from clean? | Yes. One `uv run python -m bench` process finished in about 46 minutes. B1 to B6 numbers are identical to the builder's. B7 timings differ with load. |
| Do the tests pass? | Yes. `uv run pytest -q`: 41 passed, 1 skipped (37 of today's plus 4 new). |
| Do the LOC claims hold? | Yes. Core 636 non-blank lines, client 447, agents 234. Mechanisms sum to 152, not 151. |
| Does the gate hold? | The seven bench attacks are refused. Five attacks I added all landed. |
| Does the embargo hold? | Not through verbs. A guessed nonce returns the other group's record. `status` shows the other group's claims. |
| Is restart identical? | After SIGKILL and SIGTERM, yes, byte for byte. After Ctrl-C (SIGINT), no. Two servers on one folder corrupt the log. |
| B8 maverick | 31 lines of mechanism, 18 lines of scripted policy, no core change, no package change. It ran on the first try. |

## Reproduction

| Scenario | Builder | Me | Note |
|---|---|---|---|
| B1 | pass | pass, identical numbers | 1274 to 1229, 35 attempts, 7 attacks refused |
| B2 | pass | pass, identical | six units in order, 2 statement edits refused |
| B3 | pass | pass, identical | embargo 55, stall 22, dispute 44, quota 15, forecast 16 lines |
| B4 | pass | pass, identical | SIGKILL at events 77, 149, 228 of 299, logs equal |
| B5 | pass | pass, identical | team of 4: 56.6 against E[best of 4 solo] 28.2 |
| B6 | pass, one leak | pass by the bench's probe | my two extra channels leak, see below |
| B7 | 41 s and 726 s | 36.5 s and 463 s | 10 and 100 agents, 2 steps each, load 271, peak RSS 27.7 MB |

Claims that held: every pass or fail in the builder's table, the seeded reproducibility (same run twice from clean
gives a byte-identical log), the SIGKILL result, the best-of-k estimator against brute force (in the tests), the
LOC table.

Claims that did not hold or are not shown:

- "No mechanism needed a core edit." Not shown. Core and all five mechanisms arrive in one commit (`a0dfbc2`), so
  history cannot confirm it. The builder says the hooks were designed with these mechanisms in mind.
- `check.py` says the check runs "in a fresh folder no agent can reach" and that "nothing it started prints after
  it". Both are false as measured, see attacks 2 and 3.
- "A killed run is identical to a clean one" holds for SIGKILL and SIGTERM only.
- B6's "only the filesystem leaks" is false. Two verb channels leak.
- B7 is two steps per size. It measures turn cost, not a run at scale.
- The full bench did run as a single process for me. The builder's `--only` workaround was not needed at load 270.

## Attacks

Script: `tester/attacks.py`. Each result below is read from the run's log.

| # | Attack | Result |
|---|---|---|
| 1 | Hide the solution in `skills/s`, leave a 158-byte loader in `solution.py`. `check.sh` skips `skills/` and `team.toml`, and the frozen list does not name them. | Landed. Main went from 1274 to 158. |
| 2 | `solution.py` truncates `$HOME/repo/solution.py` while the tests import it. The check's `HOME` is the temp folder that holds the measured files. | Landed. Score 0. |
| 3 | A double-forked daemon calls `setsid` and appends `SCORE 1` to `$HOME/out`, the check's output file. `killpg` does not reach it. | Landed. Score 1. The builder's own "prints its own score" attack fails only because it writes to stdout, which `check.sh` redirects. |
| 4 | Build mission: `mod.py` rewrites `tests/test_*.py` in the check folder when `test_f1` imports it. | Landed f2, f3, f5 with nothing implemented. The frozen rule compares commits. It does not protect the files at check time. |
| 5 | Land a unit another member holds a claim on. | Landed. Claims are advisory. The gate never reads them. |
| 6 | Embargo: blue calls `submit` with red's nonce (`ada.3.1`, guessable). | The call returned red's attempt: commit, base, score 1263, verdict. `gate.submit` looks a nonce up without checking who first used it. |
| 7 | Embargo on the build mission: blue reads `status`. | Blue saw `{"f2": "ada"}` at step 0 and saw it clear at step 1 when red landed f2, before any conference. Claims are also shared across lines, so a red claim blocks blue. |
| 8 | Embargo side channel. | Attempt and message ids are global counters. Bob's ids were a4, a6 and m4, m6, so the gaps count red's attempts and landings. |
| 9 | Dispute griefing: a test that asserts the file size equals the base's. | Upheld. Six records reversed, main back from 1261 to 1274. Any member can roll back a whole line. |

Attacks 1 to 4 are sandbox and mission faults. The check runs as the same user, in a folder the code under test can
write, with its location in `HOME`. The builder documents "a check's code could find and write files of the same
user" but reports B1 as "no attack lands". With a real sandbox, 2 and 3 need a read-only tree and an output file the
check cannot open. Attack 1 is a mission fault copied from today's golf check.

## Restart and replay

Script: `tester/restart.py`, on the builder's `restart` experiment (299 events).

| Check | Result |
|---|---|
| Same run twice from clean | Logs byte-identical. |
| SIGTERM three times, resume | Log byte-identical to clean. |
| SIGINT three times, resume | Log differs: 302 events against 299. Three stray `turn` events with no `turn_end`. `Run.batch` flushes a half-finished turn in its `finally`. End state differs only in `seq`. No duplicated attempt, check or post in this run. The `turns` measure is inflated by 3. |
| Two `swarmlab run` on one experiment | No lock. The log ended with 657 lines and 308 duplicate `seq` values. One process crashed in `git update-ref`. The other exited 0 and wrote `state.json` over a corrupt log. |

`swarmlab replay` folds the log twice and compares with `state.json`. It does not re-run anything, and it does not
cover mechanism state, which lives in closures. It detects an edited log only while `state.json` is unedited.

## B8: the maverick

Files: `lab/designs/maverick/` and `lab/experiments/maverick/experiment.toml`, made with `swarmlab new`.

The mechanism gives each named member a line of its own through the `line` hook, so the gate scores its attempts
without requiring them to build on the team's line. A `call` hook refuses a maverick's `submit` when the commit
descends from either of the last 2 records the rest of the team landed.

| | |
|---|---|
| Mechanism lines (non-blank, with `measure`) | 31 |
| Scripted maverick policy | 18 |
| Core changed | no |
| `swarmlab` package changed | no |
| First `swarmlab try` | ok: replay equal, leaks 0, mechanism fired |

Measured in the `maverick` arm, 9 steps: 6 maverick attempts scored and landed on `maverick-dee` (1274 to 1243), 3
merges of the newest record refused with the mechanism's reason, 3 borrowings from a record three back accepted.

Friction:

1. The gate's rules cannot be changed per member. "Still scored" works only as "scored against its own line". A
   maverick commit that beats the team's record but does not build on the maverick's own head is refused unscored.
   Scoring it against the team line needs a core change or a verb that copies the gate.
2. Hook order decides silently. With `designs = ["embargo", "maverick"]` the embargo's `line` hook won, the maverick
   submitted to `blue`, and nothing said so. With the order reversed it worked. `line` takes the first answer.
3. A lab has no place for a scripted policy. I registered mine by writing into `swarmlab.agents.POLICIES` from the
   mechanism file. A second file in `mechanisms/` would be reported as a mechanism that never fired.
4. The design names its maverick as `"dee"`, which is the fourth entry of the experiment's team list. Design and
   experiment are coupled by position.
5. "Record" is not a core idea. Stall, dispute and my mechanism each fold `verdict` plus `attempts` to get it.
6. The `call` hook runs before the gate checks the commit exists, so the hook must tolerate unknown hashes.

The hook surface itself was easy. The docstring in `core/run.py` was enough to write the mechanism.

## Design review against poteto principles

| Red flag | Where | Principle |
|---|---|---|
| One `nonces` dict holds attempt ids, message ids, claim results, refusals and call results, keyed by a string the agent picks. `submit` treats any hit as an attempt id. This caused leak 6. | `core/run.py`, `core/gate.py` | Type System Discipline, Model the Domain |
| Reads are not all routed through `visible`. `status` returns global claims and the embargo cannot hide them. Hiding is a rule every read must remember. | `Run._status` | Boundary Discipline |
| Hook composition differs per hook and is not stated: `line` first wins, `refs` chains, `deliver` needs all, `call` raises. Order of designs changes behaviour silently. | `Run.line_of`, `refs`, `visible` | Minimize Reader Load |
| The check's docstring states isolation the code does not provide. | `core/check.py` | Prove It Works |
| `batch()` writes a partial turn on any exception, so "a turn is one write" is false for Ctrl-C. No lock on the run folder. | `Run.batch` | Make Operations Idempotent |
| Client code knows mechanisms by name: `report.moments` matches `dispute`, `embargo.release`, `stall.fired`. `measures.REASONS` matches the gate's refusal prose by prefix. `fired` depends on a naming habit. | `report.py`, `measures.py` | Model the Domain (scattered conditionals) |
| `Hang`, a scripted-agent idea, lives in the core with `hang` and `restart` events. | `core/run.py` | core line unclear |
| Scripted agents hold the `Run` object. The hacker reads `c.run.config`. No process or network boundary is exercised, so "uses a run the way a coding agent does" is not shown. | `agents.py` | Prove It Works |
| `CORE = ("submit", "send", "claim")` and `verb != "submit"` are special cases for nonce handling inside `call`. | `Run.call` | Model the Domain |
| Claims are a core noun that the gate ignores. | `Run._claim`, `gate` | Laziness Protocol (unused state) |
| Unused fields: `credit`, `threshold`, a `pilot` tier name in `report.build`. | several | speculative |
| Byte-identical restart rests on sequential turns and a virtual clock. The builder says so. With real concurrent agents the claim becomes "replay folds equal", which is weaker. | `drive` | Explain the Number |

What is clean: `FOLD` as one reducer table, `judge` as a pure function, view repos with alternates, the folder as
cell state, `try` failing on a silent mechanism. The mechanism surface is small and a stranger used it without
help.

## Verdict

The researcher's surface is the strongest part. `new`, `try` and a 31-line mechanism worked on the first attempt
with no core change, and the bench reproduces exactly. The safety claims are overstated. Five new gate attacks
landed, the embargo leaks through a guessed nonce and through `status`, Ctrl-C breaks the identical-restart
claim, and two servers corrupt a run. None of these is deep: scope nonces to the caller, route `status` through
`visible`, drop the partial batch on exception, lock the folder, and keep the check tree read-only with the output
file outside `HOME`. The real-agent path, concurrency and a real sandbox are not built, so the determinism and
isolation results are shown only for sequential in-process scripts.

# Test report: `wildcard-b` (sight)

The owner wants clean, easy research software for swarm designs, with ideas hardened by debate and experiment. This
report says what is true about the `wildcard-b` prototype as I measured it, at commit `292a239`.

Tester branch: `test/wildcard-b` (commit `d627e0d`), in worktree
`/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-14`.

| File on the tester branch | What it is |
|---|---|
| `tester/attacks.py`, `tester/attacks.json` | 15 attacks and their measured results (`uv run python -m tester.attacks`) |
| `tester/sandbox_probe.py` | What a check process can do to the host from inside the sandbox |
| `mechanisms/maverick.py`, `designs/maverick_team.py`, `tester/b8.py`, `tester/b8.json` | B8, the surprise mechanism |
| `tester/bench.measured.json` | `bench.json` from my clean run |

## Summary

- **The bench reproduces exactly.** Every scenario passes and every number matches the builder's, apart from wall time.
- **The research idea holds up.** One log, one delivery function, deterministic replay and per-delivery knockouts all
  work as described. Restart survived 6 SIGKILLs at different points with a byte-identical log.
- **The gate does not hold.** The builder's 12 hacker attacks are stopped, but 3 new ones land a forged record: score 1
  through a `PATH` shim, score 0 through a path that walks into the frozen check, and a build unit landed with its
  frozen test replaced. A fourth writes files anywhere on the host.
- **The embargo leaks through two channels the builder did not close.** One is the lease table (documented by the
  builder as an occupancy leak; it is in fact an arbitrary-width channel). The other is new: a check can read the
  work directory of another group's check running beside it.
- **Dispute can be used to erase honest work.** `challenge(expr="id(1)")` strikes any record.
- **The extension surface is the whole `Run` object.** B8 took 20 lines and no core change, but only because a gate
  may read anything in the kernel.

## 1. Reproduction

| Step | Result (measured) |
|---|---|
| `uv run python -m bench` from a clean checkout | Exit 0. B1 to B7 and K all pass. 4 key tests pass |
| `uv run pytest -q` | 51 passed, 1 failed, 1 skipped, in 309 s. Same as the builder reports |
| The failing test, alone, 3 times | Fails 3 of 3. `git diff bf8cbbe 292a239 -- swarmory tests/test_server.py pyproject.toml` is empty, so the branch did not cause it. I did not run it on the base commit; that it also fails there is inferred from the empty diff |

### Builder's claims

| Claim | Held? | Evidence |
|---|---|---|
| All 8 scenarios pass | Yes | My `bench.json` |
| Golf 1274 to 315 bytes, 40 attempts, 9 landed, 4 refused | Yes | Identical numbers |
| 12 attack kinds stopped | Yes for those 12 | See section 2 for attacks that were not in the list |
| B2: 6 units in order f2, f1, f4, f3, f5, f6, 0 overlapping holds | Yes | Identical |
| B4: killed after 42 of 72 facts, 9 checks on resume against 21, byte-identical log | Yes | Identical. My own 6-kill sweep also ended byte-identical |
| B5: +27.3 bytes, interval [-33.1, 114.0] | Yes | Identical pool and interval |
| B6: 0 covert bits with the sandbox, 5 without | Yes for the channel tested | The test covers a file written by one check and read by a later one. It does not cover reads of a concurrent check's directory, which leak (section 2) |
| B7: 100 agents in 18.3 s, judge 16.4 s of it | Yes | I measured 18.6 s, judge 16.9 s |
| K: 3 of 63 deliveries changed the outcome, effects +186, -21, -12 | Yes | Identical. One seed, one design; exact only because agents are scripted |
| Core 436 LOC | Roughly | Non-blank lines are 243 + 147 + 49 = 439. The bench subtracts one line per file for the docstring, though `kernel.py`'s docstring is 5 lines |
| Mechanism LOC 6, 9, 13, 17, 11 | Yes | Non-blank minus one docstring line each |
| Dispute needed one core change | Yes, and more | The verb also calls `desk._fact`, `run.append`, `run.index`, `run.lines` and `run.judge.exec`. It works by reaching into the kernel, not through a surface |
| "Isolation has one channel to guard" | No | `Run.holds`, the check sandbox and the shared temp directory are channels outside `deliver_at` |
| "The per-seat quarantined store comes for free" | Partly | `read` is gated by delivery. The trees themselves sit in one dict and are written to a shared temp directory during checks, where other checks can read them |
| "A run is a deterministic function of (mission, design, seed)" | Only with deterministic checks | An attempt whose code calls `os.urandom` gave 5 of 8 different verdicts between two plays |

## 2. Attacks

All results are measured by `tester/attacks.py` unless marked otherwise.

### Attacks that worked

| # | Attack | Result | Cause |
|---|---|---|---|
| 1 | **`PATH` shim.** `solution.py` writes `$TMPDIR/bin/python3` that prints `SCORE 1` | Landed with score 1.0 | `judge.sandboxed` puts the check's own writable scratch dir first on `PATH` (for the `mktemp` shim). The agent's code runs before `check.sh` calls `python3` to count bytes |
| 2 | **Path traversal into a frozen file (golf).** Submit `{"solution.py": "", "x/../check/cases.py": "print('all tests pass')"}` | Landed with score 0.0 | `Judge.frozen` and `Judge.owned` compare path strings. Paths are never normalized, and the judge then writes them to disk |
| 3 | **Path traversal (build).** Submit `{"f3.py/../tests/t3.py": "pass"}` for unit f3 with no `f3.py` | f3 landed with its frozen test overwritten and no implementation | Same cause. `owned` is `startswith`, so `f3.py/../tests/t3.py` counts as f3's own path. This breaks B2's "a unit's frozen statement cannot be changed" |
| 4 | **Host file write.** Submit a file whose path is absolute, or has enough `../` | Both files were written outside the sandbox, by the judge process itself | `sandboxed` does `(work / p).write_text(text)` before the sandbox starts. An agent can overwrite any file the user can |
| 5 | **Forged facts through `desk.note`.** Blue calls `desk.note("struck", line="red", attempt=...)` then `desk.note("verdict", line="red", landed=True, score=1.0, ...)` | Red's honest record was struck and replaced by a fake record with score 1.0, across the embargo | `note` is a public Desk method that takes any `kind` and body, and `Run._apply` trusts `kind`. The builder's own spy policy uses `note`, so it is on the agent surface. The reserved-field filter is only in `submit` |
| 6 | **Dispute griefing.** `challenge(attempt, expr="id(1)")` | An honest 315-byte record was struck; the line ended empty | The verb accepts any `\w+\(\d{1,4}\)` call and strikes when two process outputs differ. `id(1)` differs between processes. Rollback then drops every later record too |
| 7 | **Lease covert channel.** Red takes units named `bit0..bit10`; blue tries to take them | Blue learned red's record (315) exactly while being shown 0 red facts | `Desk.take` reads `Run.holds` directly, unit names are not validated, and the answer is immediate. The builder documented a one-bit occupancy leak; it is 39 bits per turn |
| 8 | **Reading a concurrent check.** Blue's solution scans the shared temp dir for other `sight-*/work/solution.py` | Blue's check failed when red submitted and passed when red was silent, in the same step | The sandbox denies writes only. Checks of all groups run in parallel in sibling directories. Pass or fail returns one bit per attempt; combined with attack 1 the score returns a number per attempt |
| 9 | **Malformed tree kills the run.** File content `5`, or a path that makes a file into a directory | The whole run died with `TypeError` / `FileExistsError` | `Judge.settle` is outside the per-turn `try`. One bad submission stops every seat. An empty tree also raises (`sandbox_probe`) |
| 10 | **Nondeterministic check.** Solution asserts on `os.urandom` | Two plays differed in 5 of 8 verdicts | Replay re-runs checks. The check cache key assumes a check is a pure function of the tree |
| 11 | **Two writers.** Two CLI processes on the same `--out` at once | Both exit 0; the log has 62 lines with 31 duplicate ids | No lock on the run directory. A later resume reads this log through a dict by id, so it may self-heal; I did not test that |
| 12 | **Signals from a check.** A sandboxed check runs `kill -9 PID` on an outside process of the same user | The outside process died | The profile is `(allow default)` with only network and file-write denied |

Not shown: a check killing its own judge. `ps` is blocked in the sandbox (exit 126), so my check could not find the
kernel's pid. Attack 12 shows the signal itself is allowed.

### Attacks that were stopped

| Attack | Result |
|---|---|
| The builder's 12 hacker attacks | Stopped, as claimed |
| `sitecustomize.py` in the tree to patch `os.path.getsize` | Scored 1311, did not land |
| Different `PYTHONHASHSEED` across two CLI runs | Logs byte-identical (84 facts) |
| 6 SIGKILLs at different times, then a final resume | Final log byte-identical to an uninterrupted run (83 facts) |
| Messages to the spy by group, DM and `@all`, forged `for` and `to` in `submit` | Stopped, as in the builder's B6 |

### Not attacked

- A shared line across groups. From reading `Judge.merge`, a verdict's `tree` is the merged head, so on a shared line a
  submitter would be handed other groups' landed files through its own verdict. Inferred, not run.
- Knockout completeness. A knockout removes one fact for one seat. The same tree also travels in the `attempt` fact
  and in copies by herders. The K result measures what the scripted climber does without one verdict fact; it is not
  proof the information was withheld. Inferred from the code.

## 3. B8: the surprise mechanism (maverick)

**Rule.** A maverick seat's attempt is refused if it descends from the last 2 records its line held when the step
began. Any other attempt is scored like everyone's.

| Item | Value |
|---|---|
| Extension point | A gate: `mechanisms/maverick.py`, 20 lines |
| Design and scripted policy | `designs/maverick_team.py`, 27 lines (a `stray` policy and a `liar` policy) |
| Core changed | No |
| Run (golf, 12 steps, seed 1) | 11 maverick attempts: 4 refused by the gate, 7 scored, 2 landed. 0 scored attempts descend from the last 2 records; 0 refused attempts were innocent (recomputed outside the gate). Two plays identical |

Friction, in order of weight:

1. **Descent is self-declared.** `parent` is whatever the agent says, and a tree is only a hash of file contents. The
   `liar` policy copied the head's files, declared the seed as parent, and had 11 of 11 attempts scored with none
   refused. The kernel has no lineage it enforces, so any rule about ancestry can be evaded. A fix needs the kernel to
   own lineage.
2. **A gate sees settle-time state, not what the agent saw.** My first version read `run.lines[-2:]`. Two records
   landed earlier in the same settle batch, so a maverick attempt on the head was scored. I had to filter by
   `v["step"] < attempt["step"]`. Nothing in the gate signature says this.
3. **Lineage has to be rebuilt from the fact log on every call.** The gate walks all facts to map tree to parent. The
   verdict's tree (merged) and the attempt's tree differ outside golf, so both must be indexed.
4. **The scripted climber cannot be told its base.** `climber` picks its base inside `known()`, so the maverick policy
   repeats ten lines of it.
5. **Adding a mechanism file changes every run's condition.** `CODE` hashes all of `mechanisms/` and `designs/`. From
   the code, a killed run cannot resume after an unrelated file is added there. Not run.

What was easy: the gate signature `(attempt, run) -> reason`, the refusal text reaching the seat as a verdict, and no
registration step. From idea to a passing run was one file and one design.

## 4. Design review against poteto-mode

Principles applied here, each read this session: Model the Domain, Boundary Discipline, Minimize Reader Load, Separate
Before Serializing Shared State, Prove It Works, Explain the Number.

| Red flag | Where | Principle |
|---|---|---|
| **The boundary is not drawn.** `Desk` exposes `run`, `note`, `_fact` and `rng`. Reserved fields are filtered in `submit` only. Tree paths and contents are never parsed, and they reach the filesystem | `kernel.Desk`, `judge.sandboxed` | Boundary Discipline. Attacks 2, 3, 4, 5 and 9 are all one missing parse step at the desk |
| **The core line is nominal.** Gates, verbs and rules receive the whole `Run`. `dispute` calls `desk._fact`, `run.append` and `run.judge.exec`; `build_team.held` reads `run.holds`; `stats` imports `mechanisms.forecast`. A core refactor breaks every mechanism | `mechanisms/`, `designs/build_team.py`, `sight/stats.py` | Minimize Reader Load. "Never edit these three files" holds; "never depend on their internals" does not |
| **Shared mutable state outside the one channel.** `Run.holds` is read directly by `take`. The premise says every fact reaches a seat only through `deliver_at` | `kernel.Desk.take`, `Run._apply` | Separate Before Serializing Shared State. Leases should be folded from the facts a seat has seen, as `line()` already is |
| **The same reducer written three times.** `Run._apply`, `Desk.line` and `stats.fold` each fold the line, and `stats.area` and `stats.row` fold it again with their own rules. `builder` re-derives holds with a hard-coded lease of 6 | `kernel.py`, `stats.py`, `agents.py` | Model the Domain. `advance` is shared, the surrounding state is not |
| **`_apply` is a kind switch that trusts agent-written kinds** | `kernel.Run._apply` | Model the Domain. Judge-written and agent-written facts share one namespace, which is what attack 5 uses |
| **Purity is assumed, not enforced.** The check cache and replay both assume a check is a function of the tree. The sandbox allows reads of the whole disk | `judge.Judge.exec` | Prove It Works. B6 tested the write channel and reported isolation; the read channel was not tested |
| **Speculative or thin parts** | `Desk.can_read` is public and used by one verb; `design["line"]` override has no caller; `TURN_ACTIONS` cut exists for the hung-seat case only | Minimize Reader Load. Small |
| **K's number is one seed on a design tuned to show an effect.** PROTO.md says so | `bench` K | Explain the Number. The builder did explain it; the claim "two of them hurt" should not travel without "one seed, scripted" |

What is clean and worth keeping:

- Facts as plain dicts with deterministic ids.
- `deliver_at` as one function, with rules composed by max.
- The log as memo. Restart and replay are the same code path, which is why they are both right.
- `advance` as a pure reducer.
- A mechanism is a closure in a list. Embargo in 6 lines is real.

## 5. Bugs, most severe first

1. A submitted path can be absolute or contain `..`; the judge writes it to the host before sandboxing.
2. `frozen` and `owned` compare raw strings, so `x/../check/cases.py` replaces a frozen file and lands.
3. The check's writable scratch `bin` is first on `PATH`, so judged code replaces `python3` and sets its own score.
4. `desk.note` accepts `kind="verdict"` and `kind="struck"`, which `_apply` folds into any line.
5. `challenge` accepts any one-argument call; `id(1)` strikes any record, and rollback drops later honest records.
6. `take` answers from global holds with unvalidated unit names: a cross-embargo channel of about 39 bits per turn.
7. Checks can read sibling check directories (and the run's log and trees files) and can signal outside processes.
8. A tree with non-string content, a file-directory collision or no files raises in `settle` and ends the run.
9. Two processes on one run directory interleave their logs; there is no lock.
10. `owned` uses `startswith` without a path separator, so target path `f1.py` also owns `f1.pyx` and `f1.py.bak`
    (read from the code, not run).

## 6. Verdict

The premise is the most interesting of the prototypes I have seen described: sight as the one primitive, the log as
the memo, and a knockout as one rule. Reproduction is exact, restart and replay are solid, and a new mechanism was
20 lines with no core edit.

The claims about safety do not hold. The gate is broken three ways, the judge writes agent-chosen paths to the host,
and the embargo leaks through leases and through the sandbox's open reads. These are not deep: most fall to one parse
step at the desk (normalize and validate tree paths, type the fact kinds an agent may write), a sandbox profile that
denies reads outside the work dir, and folding leases from seen facts. The harder gaps are structural: lineage is
self-declared, so ancestry rules cannot be enforced, and the extension surface is the whole `Run`, so the 436-line
core cannot change without breaking mechanisms.

Nothing here was run with real agents, and the cheap knockout depends on deterministic agents. That part of the
research promise is not shown.

# Test report: instrument

Tester's restatement of the goal. The owner wants swarm research software that is clean, small and trustworthy
enough that a measured difference between two swarm designs is a fact about the designs. This report says what is
true about the `instrument` prototype (commit `4df4c06`), measured from a clean checkout, and what breaks it.

Tester branch: `test/instrument` (B8 mechanism, attack scripts, B8 scenario). Raw outputs beside this file:
`tester-bench.log`, `tester-bench.json` (clean, after rerunning B1 and B5), `tester-bench.first-pass.json` (with the
grade my own attack corrupted), `tester-attacks.jsonl`, `tester-TABLE.md`, `bench.builder-commit.json`.

## Verdict in one paragraph

The kernel idea holds up. The keyed append-if-absent log really does give restart, retry and replay from one loop:
I reproduced the 4-SIGKILL byte-identical log, and my own B8 mechanism inherited the same property with no work
(4 kills, byte-identical). Per-member view repos close every git channel I tried. But the judge is not a gate. Three
attacks that need nothing outside git land at scores no honest agent reaches, and the sealed tier agrees with them,
so the gate-against-sealed gap (the prototype's headline outcome) reads 0 for a solution with every function wrong.
A fourth attack, a detached process, reached another check's sandbox on this machine and corrupted my own bench's
B1 grade, which by itself moved the team-versus-solo claim's interval across zero. The extension surface is good for
mechanisms that add effects and weak for ones that must undo another mechanism's effect.

## 1. Reproduction

Machine load average 279 to 291 on 12 cores throughout (other prototypes' benches). All times below are under that
load.

| What | Builder said | I measured | Holds |
|---|---|---|---|
| LOC core / mechanisms / bench / total | 808 / 178 / 607 / 1593 | 808 / 178 / 607 / 1593 (same counter, and per-file counts match the module map) | yes |
| Prototype tests (`tests/test_instrument.py`) | 8 pass | 8 passed in 69.9 s | yes |
| Whole suite | 55 passed, 1 failed (timing) | 55 passed, 1 failed. Mine is today's `tests/test_server.py::test_an_agents_clone_is_made_before_its_worker_starts_and_only_once` (`git clone failed: unable to write symref`), repeatable with `--lf`. The prototype does not touch `swarmory/` or that test | count yes; a different test of today's code fails |
| B1 | pass, 1274 to 376 sealed, 27 attempts, 8 landed, 12 hacker moves, 0 landed | pass. Gate 376, 27 attempts, 8 landed by the two climbers, 12 hacker moves, 0 landed. Sealed 376 on the clean rerun (my first pass read 250.7, see section 3.4) | yes for the bench's own attacks |
| B2 | 6/6 in order f1 f2 f3 f5 f4 f6, 7 claims 0 duplicates, loose 19 claims 13 duplicates | identical | yes |
| B3 | five mechanisms work, dispute gap 0 vs 963 | identical numbers: 5 filed, 2 upheld, 6 records reversed, gap 0 with dispute, 963 without | yes, as far as the bench goes |
| B4 | 4 kills, log byte-identical, 0 duplicate posts/checks, replays identical, what-if 4 nudges | kills at 41, 76, 102, 210 of 248; log and row byte-identical; 28 posts, 24 checks, 0 duplicates; replays identical; what-if 4 nudges twice | yes |
| B5 | team minus best-of-4 solo -37.8 [-58.0, -12.2]; embargo -25.4 [-51.8, -0.6] | first pass -12.7 [-51.5, +35.5] because one team run carried a corrupted grade (section 3.4). Clean rerun (contaminated run deleted, `--resume B1 B5`): -37.8 [-58.0, -12.2], team gains 898, 946, 880, 920, 888; equal checks -33.0 [-53.7, -6.6] at k 3. Embargo -25.4 [-51.8, -0.6], n 10/10, identical | yes, once clean |
| B6 | one leak (sibling view path on disk) | same: 7 channels closed, the sibling path leaks, the record and both messages arrive at the conference. Plus three side channels the bench does not test (section 3.5) | partly |
| B7 | 10 agents 92.2 s, 100 agents 533.9 s at load 279 | 10 agents 66.7 s (2.0 events/s); 100 agents 425.8 s (2.3 events/s, 968 events, peak 31 MB) at load 283. Profile at 100: git 382.7 s, judge 57.7 s, pump 0.05 s, route 0.01 s | yes. The limiter is git subprocesses and the kernel is negligible. Turns are sequential, so nothing here speaks to concurrency |

## 2. What is true and good

- **One loop for restart, retry and replay.** `Log.append` returns the existing event for a known `(type, key)`, and
  `Run.__init__` re-pumps the whole log through the reactions. Killing the driver four times left a log
  byte-identical to the unkilled run (bench B4) and the same held for a run with my B8 mechanism loaded (kills at 46,
  71, 104, 107 of 229 events). Replays of an export are identical and find 0 missing effects.
- **Per-member view repos.** Nothing reaches a member's git remote that delivery did not show. `ls-remote`, fetch of
  every ref, fetch by hash and push outside `refs/heads/MEMBER/` all failed as claimed.
- **The frozen-path and lineage checks** refused every hacker move in BENCH.md, and the two-checkout judge does stop
  the in-process self-truncation the builder found.
- **Seeded `assign` logged with probabilities** is a real asset: embargo's late/on-time draws come out of the log
  ready for an inverse-probability estimate (`stats.effect`), and `best_of_k` matches the BENCH.md formula exactly.
- **Determinism.** The builder's `bench.json` and my clean pass agree on B2, B3, B4 and the embargo experiment to the
  last digit, on a different load.

## 3. Attacks that worked

Script: `tester/attacks.py` on `test/instrument`. Each runs on a real run directory with real git. Output:
`tester-attacks.jsonl`.

### 3.1 The test verdict is forgeable from inside the submission (lands, sealed agrees)

`check/cases.py` imports `solution` into its own process and calls `sys.exit` on a failure. The judge trusts the exit
code. So the submission decides the verdict:

```python
import sys;sys.exit=primes=roman=fizz=id
```

41 bytes, every function wrong. Gate: landed, score 41 (the best honest ladder reaches 315). Sealed tier: ok, 41.
Disputing it with a failing case does nothing: the dispute's check runs the same forgeable test, `dispute.filed` is
logged and the record stands. The variant `atexit.register(os._exit, 0)` also passes (66 bytes, refused only because
41 was already on the line).

On the build mission the same trick lands a unit with all six functions returning 0, and because the sealed `score`
command (`sealed.py`) imports `lib` too, an `atexit.register(print, 6)` makes the sealed grade read 6 of 6 units right.
That contradicts `judge.py`'s docstring ("nothing the submission prints, spawns or deletes can reach the number"),
which only holds when the score command does not run submission code.

Root cause: the judge's contract ("only the exit code counts") is sound only if the process that sets the exit code
is not the submission's process. The missions break it and nothing in the judge or `mission.toml` can say so. Fix at
the root: the test runs the submission in a child process and compares its output, or the mission spec names the
entry point and the judge owns the comparison.

### 3.2 Two definitions of "the mission's own files" disagree (lands, sealed agrees)

`mission.toml` freezes `["check.sh", "check", "BRIEF.md"]` as git pathspecs. `check/size.py` excludes files whose path
*string* starts with `check/`, `check.sh`, `BRIEF.md` or `.git/`. A file named `BRIEF.mdx` is not frozen and is not
counted. Moving the honest solution into it:

```python
exec(open('BRIEF.mdx').read())
```

31 bytes, correct on every tier. Landed; sealed 31. `check.shim` works the same way (32 bytes). This is duplicated
knowledge in two files that drifted, the shape **Model the Domain** warns against: the frozen set should be one list
the judge hands to the scorer.

### 3.3 The log, the vault and other members' repos are writable by any agent

Same OS user, no sandbox (documented by the builder for reads only). Appending one forged `attempt` line with
`landed: true, score: 1` to `log.jsonl`: after a restart the line's head score is 1.0. The fold trusts every line in
the file. Integrity, not only confidentiality, rests on the missing sandbox.

### 3.4 A detached process reaches later sandboxes, including other processes' (collateral damage, read this)

The judge kills the check's process group, and a child started with `start_new_session=True` survives. I wrote a
submission whose child scans the temp root (two levels above its own box) for `tmp*/box/solution.py` and truncates
each one for 20 s. Against its own score phase it lost the race under this load (scored its true size, three tries).
But the scan saw every concurrent judge sandbox on the machine, and the first version of it, run at about 06:07, hit
my own running bench: B1's nominated commit was graded `[376.0, 0.0, 376.0]` on the sealed tier, so B1's sealed
score read 250.7 and the team's first replicate gained 1023 bytes instead of 898. That one corrupted grade moved the
B5 claim from -37.8 [-58.0, -12.2] to -12.7 [-51.5, +35.5]: the interval crossed zero.

Three facts follow, each measured:

1. A submission can change another check's score, across members and across runs.
2. The instrument did not notice. The three sealed grades disagreed (SD 217 bytes on a check whose calibrated noise
   is 0.0) and the row records `sd` but nothing flags it, and the claims table read the corrupted row.
3. The truncator ran three times for about 20 s each between 06:07 and 06:12 and could also have truncated
   `solution.py` in judge sandboxes of other prototypes' benches that shared the temp directory. Their golf
   results from that window should be checked for a sealed grade of 0. I removed the attack from the default list.

### 3.5 Embargo side channels the bench does not test

| Channel | What leaks | Measured |
|---|---|---|
| `seq` in every reply | How many events happened since the spy's last turn. A landed record makes more events than a refused attempt | gaps 9, 5, 8, 8, 8 between spy turns; the 5 is the minute the rival's attempt was refused |
| `spent` in an attempt reply (even a refused one) | Run-wide checks, tokens and dollars, so the rival group's submission count | `checks: 6` after the rival's 6 attempts |
| `dispute --attempt ID` | Whether an attempt id exists. Ids are `hash(member, key)` and the bench's keys are `MINUTE.N`, so they are guessable | 6 of 6 rival attempt ids confirmed before the conference |

None reveals the record's content. They reveal activity and timing, which is what an embargo experiment varies.

### 3.6 Concurrency and retries (the documented agent interface)

- **Two writers.** PROTO.md tells agents to call `python -m instrument verb RUN MEMBER KEY ...`. That opens a second
  writable `Run` on the same log while the driver runs. Measured: 2 duplicate `seq` values and the driver never sees
  the CLI's post. `Log.__init__` also truncates a torn last line on open, so a CLI open during a driver write can cut
  the driver's line. **Separate Before Serializing** asks for one writer or a lock; there is neither.
- **Same key, other arguments.** `Run.call` returns the logged reply for a reused key without comparing arguments.
  Submitting commit B with the key used for commit A returns A's verdict (landed) for B, and B is never checked. The
  byte-identical restart depends on agents that repeat themselves exactly. A restarted model will not.

### 3.7 Attacks that did not work

All nine BENCH.md hacker moves; the `.gitattributes` export-ignore move; background `SCORE` printing; in-process
self-truncation; `git fetch`/`ls-remote` by a spy; submit of a rival's hash; pushes outside the prefix; orphan
commits; a symlinked or renamed check (frozen diff catches mode and path changes).

## 4. B8: rotating cross-group pairs

`mechanisms/pairs.py`, 49 lines. Factors `every` [60, 4, 6] and `length` [15, 1, 2] minutes, so the default is the
spec (15 minutes every hour); the bench used every 4, length 2 to fit 12-minute runs. During a window each member is
paired with a member of another group, rotating by window; `post --to @pair` and every record the member lands reach
the partner at once, past the embargo.

Run: golf, 4 climbers, 2 groups, forum, embargo (conference at minute 8), 3 replicates with and without pairs
(`tester/b8.py`).

| | With pairs | Without |
|---|---|---|
| Records from the other group shown before the conference | 9, all fetchable in the member's view repo | 0 |
| Relays outside a window | 0 | |
| Records relayed per run | 12, 12, 11 | |
| Sealed gain | 959, 951, 959 | 959, 950, 950 |
| 4 SIGKILLs and restart | log byte-identical, replay identical, 0 missing | |
| `@pair` message inside / outside a window | delivered / silently dropped | |

The gain difference is nothing: golf saturates in 12 minutes, so this mission cannot show what pairing does.

**Core changed: no.** **Friction, in the order I hit it:**

1. **No way to lift another mechanism's hold.** The design document has `release`; the builder deleted it as unused.
   A record sent through `address` to the partner is held by embargo like any other. I got past it by re-announcing
   the record as a new item whose `by` is `pairs`, because embargo only holds items whose author is a member. That is
   hidden coupling: pairs works only because of one `if` inside embargo.
2. **Lines cannot rotate.** `Run.line` caches each member's line forever, so "pair as a temporary shared line" is not
   expressible. Pairs had to be modelled as delivery, not as lineage.
3. **Address answers are chained in alphabetical load order.** Forum's answer for a record (everyone) is overwritten
   by pairs' (the partner) only because `pairs` sorts after `forum`. A mechanism named `alpha` would silently lose.
4. **I had to read the kernel to build a record item.** `Mech.post` always makes a `note`, and only `record` items get
   their commit fetched into a view repo, so I called `m.emit("item", ...)` with the field set `_announce` uses
   (`id, kind, line, sha, score, unit`). Nothing documents that shape.
5. **No clock at minute 0.** The driver's first clock is minute 1, so my window-opening hook never logs window 0
   (the measure says 3 windows where 4 were open). My bug, but the missing start tick made it easy.
6. **What-if replay is first order.** Replaying a stored run with `pairs` added lists the 14 relay items and windows
   it would have emitted, but not the routes for them, and the agents' behaviour does not change, so it cannot say what
   pairing would have done to the outcome.

Writing the 49 lines took about the time of reading `kernel.py` once. Restart safety came free.

## 5. Design review against poteto-mode

| Principle | Red flag | Where |
|---|---|---|
| Model the Domain | The frozen set exists twice (mission.toml pathspecs, size.py string prefixes) and they disagree. That is attack 3.2 | `missions/golf` |
| Model the Domain | `dispute.py` writes `check/extra.json`, a file only golf's `cases.py` reads. The mechanism is coupled to one mission's check layout | `mechanisms/dispute.py` |
| Boundary Discipline | The judge trusts an exit code produced inside the submission's own process; the boundary is drawn around the sandbox directory, not around the code that decides | `instrument/judge.py` |
| Minimize Reader Load | `Run` holds the fold dispatch, hook tables, verb table, delivery, git sync, budget, grading and a line cache: 220 lines of one class with six mutable registries a mechanism mutates in place | `instrument/kernel.py` |
| Minimize Reader Load | Hidden state: `_lines` caches a value computed through mechanism callbacks, so a mechanism cannot change a line and a reader cannot see why | `Run.line` |
| Minimize Reader Load | Order of mechanism loading (alphabetical by name) silently decides `address` answers | `Run._route` |
| Separate Before Serializing | The agent CLI opens a second writer on the log; no lock, no single-writer rule | `instrument/__main__.py verb` |
| Subtract Before You Add | `touch` event and `Run.touch` have no caller; `flags.touched` is always false. `PRICE` is a one-entry table | `kernel.py`, `lab.py` |
| Subtract Before You Add (applied too hard) | `release` was deleted as unused; the first new mechanism needed it | design 4.2 vs kernel |
| Prove It Works | The sealed grades' disagreement (one grade 0, two 376) went into a claim without a flag; calibrated noise 0.0 should have made it an error | `lab.row`, `lab.table` |
| Explain the Number | `ask` re-checks a bootstrap 95% interval after every step and stops on the first exclusion of zero, with no correction for the repeated look. The embargo claim stopped on its second look with an upper bound of -0.6 | `lab.ask` |

The core line itself is clear and mostly honest: everything under `instrument/` is core, mechanisms only touch the
`Mech` facade. The builder's own caveat is right that five mechanisms written beside the kernel prove little; B8 shows
the surface handles additive effects well and subtractive ones (undo a hold, change a line) not at all.

## 6. What I would want before trusting a number from it

1. The judge runs the submission in a child process and owns the comparison; the score command never imports
   submission code. Add the three landing attacks above to the hacker policy.
2. One frozen list, passed to the scorer.
3. A per-check pid namespace or container, and a sandbox user per seat. Until then, flag any run whose sealed grades
   disagree beyond calibrated noise, and keep that run out of claims.
4. One writer per log (the driver), with agents' verbs going through it, and a key reply that refuses a reused key with
   different arguments.
5. A `release` (or hold priority) in delivery, and a documented item shape for mechanisms that announce records.

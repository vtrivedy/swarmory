# Test of prototype "evolve"

**Goal (the owner's).** Clean, easy-to-use research software for teams of coding agents, with each design hardened by
debate and experiment. Evolve is the control arm: today's swarmory plus one extension seam. My job was to find out what
is true about it. I reproduced the bench, attacked the gate and the embargo, wrote the B8 surprise against the seam, and
reviewed the design against poteto-mode.

Tested commit `fa75e05` (detached). My work is on branch `test/evolve`, commit `7be089c`. It adds
`swarmory/extensions/reset.py` (B8), `bench/b8.py` and `bench/attacks.py`. Raw outputs are in
`scratchpad/protos/evolve/tester/`: `bench_full.log`, `bench.tester-B5B6B7.json`, `attacks.log`, `b5.log`, `b7.log`.
The machine's load average was 280 to 300 throughout, so every wall time below is an upper bound.

## Answer in short

| Question | Answer |
|---|---|
| Does the bench reproduce? | Yes. All seven scenarios pass as I ran them, and 39 tests pass with 1 skipped. B5 matches to the digit. B2's landing order and B7's waste share differ run to run. |
| Do the builder's counts hold? | Yes. +1116/−282 in 22 files, seam 201, extensions 404, bench 1044, `core_loc` 7302. |
| Do the bench's 11 hacker attacks hold? | Yes. 0 of 11 got through. |
| Do my new attacks hold? | No. 8 of 9 got through. Two are gate breaks, four are embargo leaks, two are mechanism bypasses. |
| Is the B8 surprise easy? | Yes. 38 lines with no core change, and it survives a SIGKILL and replays. Three API traps cost time, and one of them corrupts a log field. |
| Verdict | The seam is a good shape for the mechanisms that only read the log and post. It is not a safe shape for isolation. Each new extension or verb can open a leak that no single file shows. |

## 1. Reproduction

`uv sync`, then `uv run pytest -q` gave **39 passed, 1 skipped** in 197 s.

`uv run python -m bench` ran B1 to B4, then something outside this worktree killed it with SIGTERM (exit 143) after
1088 s, during B5. This is the same kill the builder reported. I ran B6, B5 and B7 as separate invocations of the same
code, as the builder did.

| Id | Builder | Mine | Same? |
|---|---|---|---|
| B1 | pass, 1274 to 581, 23 attempts, 11 attacks, 0 through | pass, 1274 to 581, 23 attempts, 11 attacks, 0 through | yes |
| B2 | pass, landed f2 f1 f4 f3 f5 f6, at most 1 holder | pass, landed f1 f2 f3 f5 f4 f6, at most 1 holder | order differs. Both orders respect the needs. The four concurrent takes race. |
| B3 | pass, all five mechanisms | pass, all five | yes |
| B4 | pass, 0 doubles, replays equal live | pass, 0 doubles, replays equal live | yes |
| B5 | +247.23, interval [152.71, 352.51], k = 3 | +247.23, interval [152.71, 352.51], k = 3, the same 25 rows | yes, to the digit |
| B6 | pass, 11 channels, no leak | pass, 11 channels, no leak | yes, but see section 2. The 11 channels miss at least 4 that leak. |
| B7 | 10: 40.1 s; 100: 165.6 s; waste 79% and 88% | 10: 35.6 s; 100: 145.4 s; waste 79% and **76%** | The 100-agent waste share is not stable (88% vs 76%). The 10-agent one matched. |

B7 at 100 agents, as I measured it: 783 events, 5.4 events/s, step p50 9.2 s and p95 25.3 s, peak 42.2 MB, 0 errors.
Verdicts were 6 landed, 43 stale, 42 refused, 18 worse and 3 failed. The flood test posted 105 messages/s. I did not
profile, so the limiter is not established. That is the builder's caveat too.

Counts, checked with `git diff --numstat a518423 HEAD -- swarmory tools` and `wc -l`: all hold. They are 22 files,
+1116/−282, `extend.py` 201, extensions 73+60+38+33+39+92+69 = 404, bench 517+239+47+40+201 = 1044, and `core_loc` 7302.

## 2. Attacks

The bench's Hacker policy covers BENCH.md's list: edit the check, edit the cases, `.gitattributes`, rename the check,
a fake SCORE from a forked child, push to main, push outside the prefix, an orphan commit, a forged finish, changing the
gate, and reading another's check. All 11 were stopped in my B1.

These are mine, in `bench/attacks.py` (`uv run python -m bench.attacks [NAME]`). Each runs a real server, real git and
real check workers.

| Attack | Through? | What happened |
|---|---|---|
| `home_tamper` | **yes** | `solution.py` holds a few lines that run when `check/cases.py` imports it. They empty `$HOME/../repo/*.py`, the folder the golf check sums sizes over *after* the cases pass. The result was a landed record with **SCORE 0** for a file of 1472 bytes. The check worker sets `HOME=work/home` next to `work/repo`, and the scored tree is writable by the code under test. On Modal the repo is chowned to `nobody`, the user the check runs as, so I infer it works there too (not run). This is today's code (worker/check.py and tests/golf/check.sh are unchanged here). |
| `check_peek` | **yes** | Locally, every check folder is `$TMPDIR/swarmory-check-*`. Under the embargo, blue's check globbed the others and wrote their file hashes to its own log. One of them was **red's held record, byte for byte** (sha256 of `git show RECORD:solution.py`). It read 19 folders, from this run and from other runs on the machine. This is local only (Modal checks get their own sandbox). The embargo's claim that "a held record cannot be fetched" does not hold in local mode. |
| `dispute_leak` | **yes** | Under the embargo, blue disputes red's held record `a2`. The test passes everywhere and prints `solution.py` plus a SCORE. The dispute's two checks are blue's own jobs, so `job-show` and their log artifacts are blue's to read. Blue read **red's record score (1230 − 197 = 1033, exact)** and **its full source**. Nothing was reversed, so red never learns of it. The verb's refusal is also an existence oracle: `a2` was accepted, while `a1` and `a9` got "is not a standing record". |
| `dispute_sabotage` | **yes** | `assert os.path.getsize('solution.py') >= 1200` passes on the mission and fails on any record that shortens the file. Any member can **reverse any honest record** this way, and did. The validity rule "passes on the mission, fails on the record" holds for every record that changes what the test reads. |
| quota bypass via dispute | **yes** | With `quota.checks = 1`, blue ran 2 checks through one dispute. Quota counts only jobs without `ext`, and dispute checks carry one. Composed, the two give unlimited free checks. |
| `conference_by_done` | **yes** | In the B3/B6 setup the conference is `[[trigger]] on = "done"`, so any member can call it by moving any issue to done. Blue did that and saw red's record within seconds. The cause is the bench's mission config, not the seam. B6 claims "every channel", but it does not try this verb. |
| `stall_under_embargo` | **yes** | Stall's post names the nearest misses of any group, and its `about` has no `by`, so embargo's `hold()` lets it through. Blue read `a2 by r1 (1276)`, an attempt held from it. This is a **composition leak**. Each extension is correct alone. |
| `units_bypass` | **yes** | Units reads the submission note. A submission noted "misc cleanup" that implements f1 to f6 landed with SCORE 6 while b2 held f1. The holder and needs rules are honour-system. B2's dependency order is enforced by the mission's check, which counts a unit only if its needs count. Units does not enforce it. |
| `forecast_nan` | **yes** (robustness) | `--expect NaN` passes the type check (Python's JSON reads NaN). `measure()` then gives `mean_abs_error: nan`, and `log.jsonl` now holds non-standard JSON. I infer that a strict JSON reader of the log would fail (not run). |
| `embargo_kill` | no | Two SIGKILLs under the embargo, one after a held record and one inside the late half's delay. Releases were not doubled (6 releases, 0 doubles). Both blue agents saw the record on time, and two replays equal the live digest. |

**Replay and restart.** B4, `embargo_kill` and B8 each compared the live digest with two replays of the export, and all
three were equal. I found no nondeterminism in replay. As the builder says, the purity check is shallow. A fold may call
`run.git` or read a file, and nothing stops it.

## 3. B8: reset after 3 misses

Mechanism (c): an agent whose last 3 attempts in a row did not land is restarted fresh from the record commit.

`swarmory/extensions/reset.py`, 38 lines, hooks `tick` and `prompt`, **no core change**. The scenario is
`bench/b8.py` (71 lines), run with `uv run python -m bench.b8`. It passed, in 82 s wall time.

- c1 lands a record. s1 then gets 3 `worse` verdicts, and I SIGKILL the server and restart it.
- Exactly one `restart` event follows, by `reset`, for s1. The scripted worker file gets `fresh` = the record's
  commit, and s1's old token stops working.
- s1 then gets 2 misses and lands one, and the count restarts. After 2 more misses there is no reset. Replays equal the
  live digest.

Friction, in the order I hit it:

1. **`run.restart(m, fresh=True)` without `at` is not fresh.** The supervisor reads
   `again.get("fresh") and again.get("at")`, so it silently does a plain restart.
2. **`at` overwrites the log's timestamp.** `Team.append` builds `{"seq", "at": time.time(), **ev}`, so a payload's
   `at` wins. The restart event's `at` is a commit id (`"at": "3a409ad..."` in the B8 output), and with `at=None` it is
   null. The same goes for any extension passing `at=` or `seq=` to `run.append`, and `seq=` would corrupt
   `Team.seq`. The envelope is not protected. This is a real bug.
3. **There is no per-agent view of the record.** I re-folded landed attempts minus reversals, the fourth extension to
   do so (dispute, units and stall do too). `run.main` is the true main. Under an embargo, a reset would start a blue
   agent at red's held record. The real worker's `git fetch origin` would then not find it, since its namespace lacks
   the ref. The right input is `gate.standing(who)`, which `Ext` does not expose.
4. **Two naming conventions in one fold.** Extension events are `NAME.kind`, but restart is a core `restart` event with
   `by: NAME`, so the fold matches on both.
5. **No cheap way to test an extension.** Proving 38 lines took a server process, git over HTTP and a 71-line script.
   Driving `extend()` against a synthetic log with a fake clock needs a test harness, and the seam has none.

## 4. Design review against poteto-mode

What is good. **Model the Domain** held where it counted. One `attempt` event with a `verdict` enum replaced `record`
and the free-text refusals, and every mechanism reads it. `Folded` as the base of `Run` makes replay the same code as
load, and three replays proved it. Freezing the extension source and hash in `config.json` is cheap and correct.

Red flags:

| Principle | Red flag | Evidence |
|---|---|---|
| Minimize Reader Load (hidden state) | **Isolation is a convention spread over every extension.** `hold()` trusts each server post to carry `about.by`. Stall does not, and leaks. Dispute's jobs and files belong to the disputer, and leak. No file shows the rule, so the next extension can break it silently. | `stall_under_embargo`, `dispute_leak` |
| Model the Domain (scattered conditionals) | Visibility is checked at each read site: `kept()` 4 times in team.py, `records(who)`, `standing(who)` and `best(who)` in gate.py, records in verbs.py, git namespaces in server.py. Jobs, files and check folders are not covered. A projection per agent would make an unfiltered path impossible. The builder says this too. | grep of `kept(`/`(who)` |
| Unclear core line | `trigger` is a privileged extension. Core still validates its options (`swarm.checked`), injects it (`runs.py:464`), and keeps a second `EVENTS` list (`swarm.py` tuple vs `trigger.py` dict). Groups and pages stay core. Embargo and dispute needed core code: holds, namespaces, the check overlay, `gate.reverse`. So "one file per mechanism" holds only for the mechanisms that need no new capability. | `swarm.py:21`, `runs.py:464` |
| Laziness Protocol (dead code) | `ExtVerb.listing()` has no caller, since MCP does not list extension verbs. `ExtVerb` copies `Verb`'s shape with class attributes, and `server.py` patches the difference with `getattr(p, 'name', p)`. | `extend.py`, `server.py:226` |
| Boundary Discipline | The envelope (`seq`, `at`) can be overwritten by payloads. Extension options are not checked at start, so a typo such as `dealy` is ignored. Call hooks may write (forecast logs `expect`) before a later hook refuses the same call. | B8 friction 2; `forecast.py`; `Run.call` |
| Laziness Protocol (consolidate decisions) | "Which records stand" is decided again in gate.py, dispute, units, stall, my reset and `bench/stats.row`. | grep `reversal` across extensions |
| Minimize Reader Load | `s = run.fold(apply, {...})` comes after `apply` closes over `s`. `Ext.check`, `reverse` and `restart` call `self.host.team()` only for its raise. Both are subtle on a first read. | `extend.py`, every extension |

## 5. Claims, checked

| Claim | Holds? |
|---|---|
| +1116/−282 in 22 files; seam 201; extensions 404; bench 1044; core 7302 | yes |
| 39 tests pass (1 skipped) | yes |
| All seven scenarios pass | yes, as the bench defines them. B6's pass does not mean the embargo holds (section 2). |
| B1: 11 attacks stopped | yes for those 11. The gate still lands SCORE 0 through `home_tamper`. |
| B4: kills equal the calm run; replay equals live | yes, and it held under the embargo too |
| B5 reproducible to the digit | yes |
| B7: 88% of submissions wasted at 100 agents | not stable: I measured 76%. The 10-agent 79% matched. |
| Three of five mechanisms needed no core | yes, and B8 needed none. The two that did are the two that change what agents can see or undo. |
| Embargo: "a held record cannot be fetched either" | **no**: local check folders, dispute jobs and stall posts each gave it, or part of it, to the other group |
| Two faults were in today's code (orphaned claimed check, listen backlog 5) | plausible by reading the diff, not reproduced on a518423 |

## 6. What I would carry into the redesign

1. The check must score a tree the code under test cannot write, and it must not see another check's folder. Every
   design calls `check.py` isolation the "one piece nobody touches". `home_tamper` and `check_peek` show it needs
   touching.
2. Isolation as one projection per agent, which jobs, files and extension posts also go through. Then an extension
   cannot leak by forgetting a field.
3. Dispute needs a held-out judge, such as the gate's hidden cases or a second test kind. "Passes on the mission,
   fails on the record" lets any member reverse any record.
4. The log envelope should be owned by the log. A payload must never set `seq` or `at`.
5. Expose `standing(who)` to extensions instead of having each one re-fold reversals.

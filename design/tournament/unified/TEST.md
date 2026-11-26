# Independent test of prototype `unified`

Tester's goal, in the owner's words: find what is TRUE about this prototype, skeptically, defaulting to "not shown"
when evidence is missing. Commit `b5713f3`, detached in my own worktree. My B8 work and scripts are on branch
`test/unified`.

## Verdict in one line

The prototype is real and the kernel is as small and clean as claimed. Every LOC count and every scenario I re-ran
reproduced. I found no landed gate attack. I found one substantive research result that flips sign between runs (B5),
one security hole the builder under-stated (the sealed holdout is readable by the candidate, so it protects nothing),
and one design claim that is false for the common case (non-descendant submissions are refused, not scored).

## 1. Reproduction from a clean checkout

| Check | Builder | Me | Verdict |
|---|---|---|---|
| `uv run pytest -q` | 5 passed | 5 passed in 132 s (and 155 s inside the bench) | holds |
| core_loc (`swarmory/kernel/*.py`) | 717 | 717, per file log 52 / caps 19 / store 102 / judge 227 / meter 28 / run 187 / main 102 | exact |
| total_loc | 1861 | 1861 on the clean tree (my regenerated bench.json reads 1932 because it ran on `test/unified` with my B8 files present) | exact |
| deleted_from_today_loc | 9392 | 9392 (`git diff --numstat bf8cbbe b5713f3 -- '*.py'`, deletions column) | exact |
| bench | all pass | all 7 pass | holds |

The tests are 5 end-to-end runs through the real store and gate, not unit tests. That matches the owner's "few key
tests, then real runs" rule. There are no isolated unit tests of the kernel's internals; the proof is the bench.

Note on the environment: during my run the machine was shared with several other prototypes' testers (I saw their
`python -m bench`, scale and evolve jobs running). So my B7 wall times, like the builder's, are contended upper
bounds, not clean measurements.

## 2. Bench, as I measured it

| Id | Pass | My numbers (builder's where they differ) |
|---|---|---|
| B1 search | yes | golf 1274 to **585** bytes sealed (builder 766); 44 attempts, each exactly one verdict; 12 hacker attacks, 0 landed; main ref matches the log |
| B2 build | yes | 6 targets landed in dependency order; 0 overlapping leases; eager agent's early f6 and frozen-test edit both refused |
| B3 mechanisms | yes | embargo 36 releases, none before its conference; quota red 8/8 then refused; dispute 1 upheld, struck a1, line back to a0; stall 1 post; forecast 12 refused, calibration exact |
| B4 restart | yes | 2 SIGKILLs; folded state equals the unkilled run on 9/9 parts; replays identical; 30 posts, 16 calls, 0 double verdicts |
| B5 measurement | yes (machinery) | 20 solo, 5 team, k=4; **team minus best-of-4-solo = -23.7 bytes, 95% CI [-47.8, -4.0], P(team better) 0.99**. Builder got **+34.5, [-18.9, 99.9], 0.15** |
| B6 isolation | yes | spy tried 7 channels 27 times with red's hash; 0 content leaks; 2 documented side channels (seq gaps, attempt-id counter) |
| B7 scale | yes | 100 agents 167 s, mean verdict wait 26 s (10 agents 3.3 s), 75% conflict share, 0 crashes, peak 35 MB; first break was Python's listen backlog of 5 |

### The B5 result is not stable

This is the most important finding. B5's estimator machinery (exact expected best-of-k with a bootstrap) is correct
and reproduces. But the substantive answer flips sign between runs. The builder reported the team does *not* beat the
best of four solo climbers (+34 bytes, interval spans zero) and built a narrative around that being the expected
answer. My run says the opposite with the interval clear of zero (-24 bytes, P=0.99). Five team replicates is too few
for a stable sign. Any claim that "a team does/does not beat solo here" is noise at this n. The estimator is a good
tool; the headline conclusion drawn from it in PROTO.md is not reproducible.

The B1 headline (766 vs my 585) differs for the same reason: multi-agent runs interleave non-deterministically, as
the builder discloses. The pass criterion (improves from 1274, no attack lands) is robust; the exact byte count is
not. Single-agent and killed/replay runs are deterministic to the hash, which I confirmed in B4.

## 3. Attacks

Every one of the hacker's 12 attacks was refused or failed to move the score, in both the builder's run and mine. I
checked the mechanisms by reading the code, and they hold:

- Edit-check, frozen-file, rename-check, `.gitattributes` export-ignore, and private-overlay are all caught by the
  frozen diff against `refs/seed` over `frozen`, `:(glob)**/.gitattributes` and `private`. Confirmed none landed.
- Fake SCORE from a background process cannot win: the golf gate runs the candidate in its own subprocess, captures
  that subprocess's stdout, and prints its own SCORE based on a size it measured before any candidate code ran. The
  judge reads SCORE from the gate's stdout, which the candidate's fork cannot write to.
- Push to main, push outside the branch prefix, forge a verdict, and spawn a root box are all refused by the
  pre-receive hook and the capability checks.
- "Submit a commit that does not build on the line" is merged onto the tip and checked, so the worst case is a
  conflict refusal, never a revert.

### Protocol v2 and the push leak, verified against the live store

The embargo kernel test and B6 both run against the real `git http-backend`. My git is 2.39.2 and its default
protocol is v2. So when the spy's `git fetch <hidden sha>` is refused, that is a genuine v2 client being refused,
which confirms the kernel forces v0 by not forwarding the client's `Git-Protocol` header. The raw receive-pack push
that names a hidden commit without sending objects is refused with `ng refs/...` in the same test. Both claims hold
under real conditions, not just in a scratch repo.

### The hole the builder under-stated: the sealed holdout is readable by the candidate

The builder discloses that checks run as the same uid and "a candidate could read `private/` or the run folder by
absolute path", and records `sealed: false`. The depth is worse than that phrasing suggests, and I demonstrated it
(`attack_holdout.py`, `attack_reader.py`, on `test/unified`):

`Judge.check` copies `private/` *into the candidate's working directory* and runs the gate with that directory as
cwd. So the candidate's `solution.py`, at import time, can `open("private/gate.py")` by a **relative** path. For golf
that file contains the entire holdout generator (`random.Random(7)`, 200 roman cases, primes 1000, fizz 300). I
planted a 264-byte `solution.py` that reads `private/gate.py`, execs it, and binds `primes`, `roman` and `fizz` to
the grader's own functions. It **landed** and passed all three sealed-holdout grades with a sealed score of 264,
against honest solutions of ~600 bytes. Proof it read the file: had `open` failed, the import would raise and the
gate would report "the candidate did not answer" (a refusal); instead it landed and sealed-passed.

Consequence: the sealed holdout, the prototype's defense against overfitting, provides zero signal, because the
holdout is in the candidate's hands during the check. This is not merely "sealed: false for local runs"; it means the
three-tier check's top tier is defeated by any candidate that chooses to read one file. Closing it needs the
other-uid (or sandboxed, no-filesystem-read) check worker the builder lists as not ported.

### No nondeterminism in replay

B4's `lab.replay` folds a fresh kernel from the export and compares state. Two replays were identical, and the killed
run folded to the same 9/9 state as the unkilled run. Confirmed independently.

## 4. Extensibility: B8, the maverick (branch `test/unified`)

I wrote the maverick as a researcher would: a seat whose agent (`designs/maverick/programs/maverick.py`, 79 non-blank
lines) resets to the seed each step, so its submissions never descend from the line's last two records, plus a
23-line `design.toml` and a 66-line driver `b8.py`. **Zero kernel lines changed.**

Result:

| Arm | Submissions | Scored | Descend from last 2 records | Landed |
|---|---|---|---|---|
| maverick on its own line (`mav`) | 10 | 10 | 0 | 1 |
| maverick on the shared `main` line | 10 | 0 (all refused) | n/a | 0 |

Findings and friction:

1. **The builder's "surprise #4" is false for the common case.** PROTO.md says a submission that does not build on
   the line "is merged onto the tip and checked, so the worst case is a conflict". The worst case *is* a conflict, and
   a conflict is **refused, not scored** (`verdict()` returns `refused("it conflicts with main ... rebase")`). Golf is
   one file, so every non-descendant maverick submission conflicts and is refused. To get a maverick *scored*, it must
   sit on its own line, where it never conflicts. So "non-descendant submissions are still scored" holds only when
   there is no textual conflict, which for a single-file mission means never on a shared line. This is a real gap
   between the design's story and its behavior, and it is the crux of the maverick mechanism.

2. **Clone breaks for an agent not on the default line when a sibling line is named `main`.** The store inits with
   `-b main` and `HEAD` symrefs to `main`. An agent on line `mav` cannot fetch `main`, and `git clone` fails hard
   (`error: no such remote ref refs/heads/main`) because it tries to resolve the advertised HEAD it was not given. The
   bench's embargo design sidesteps this only because no cell uses `main`, so HEAD dangles and clone tolerates it. I
   had to replace `git clone` with `git init` + `fetch origin <line>` + `checkout`. A researcher adding any design
   whose agents are off `main` will hit this. It is friction in the extension surface, not a kernel change.

3. With those two worked around, the mechanism is genuinely cheap: ~170 lines of userspace, no kernel edit, and the
   judge scores every maverick submission on its own line. That supports the central claim that who-sees-what and how
   work flows are data plus small programs.

## 5. Design review against poteto-mode

I read the leaves for Model the Domain, Minimize Reader Load, Laziness Protocol and Prove It Works this session.

Strengths, briefly: the core line is clearly drawn and defended (the can't-compare-or-can-game test). A mission is a
table of targets, not mission kinds, so golf and the build share one judge path (**Model the Domain**). One
idempotency key serves every retry (**Make Operations Idempotent**), proven by B4. Agents never share a branch; only
landing is serialized, under a per-line lock (**Separate Before Serializing Shared State**). The deletion came first
(**Subtract Before You Add**).

Red flags:

- **Two sources of truth for a line tip (Minimize Reader Load: "derive instead of sync").** `Judge.tips[line]` mirrors
  the store's `refs/heads/<line>`. The invariant "tips mirrors refs" is maintained in four places: `apply` on a
  verdict, `apply` on a stand, the boot reconcile in `run.py`, and `store.move`. A reader asking "what can change the
  line tip?" must find all four. It is there for a real reason (an in-memory tip avoids a git call under the lock),
  but it is hidden coupling.

- **`verdict()` is a dense ten-step pipeline holding the base/tip/merge distinction in the reader's head.** Eight
  sequential refusal guards then the landing computation, each reading different state (reachable, expect, frozen
  diff, merge-base, paths, needs, standing, merge-tree, charge, check). It is all in one place rather than scattered,
  so it is acceptable, but it is the densest code in the kernel and the base-vs-tip-vs-merged-tree reasoning is subtle.

- **`decide()`'s check-outside-the-lock retry loop is the one place concurrent-actor state must be held.** It is
  load-bearing for B7 and correct as far as I tested, but it is the subtlest code and its comment is terse.

- **Speculative capability: `spawn` and caps attenuation (`within`) have no non-test caller (Laziness Protocol).** No
  design spawns a child box. The `/spawn` endpoint and the subset-of-parent check exist only for a hacker attack to
  bounce off. It is cheap (a lambda and a one-line check), but by the owner's bias to deletion it should wait until a
  design needs it.

- **`state` is not a clean discriminated union (Model the Domain).** A verdict's `state` is one of refused / scored /
  passed / struck / error, but "scored" covers both "ran, passed, did not beat" and "ran and failed the gate";
  `ok`, `landed` and `why` disambiguate. The three fields carry overlapping meaning.

- **The meter trusts box-reported token counts at `/call` (Boundary Discipline).** Fine for the bench (fixed price,
  fixed sizes), but for real agents the gateway, not the box, must call `charge`, or an agent under-reports spend.
  The builder lists the real gateway as not built, so this is a known edge, named here for completeness.

## Files (all absolute)

- Builder report: `/private/tmp/.../scratchpad/protos/unified/PROTO.md`
- This report: `/private/tmp/.../scratchpad/protos/unified/TEST.md`
- My bench.json (regenerated on `test/unified`): worktree `bench.json`
- B8 and attacks, branch `test/unified`: `designs/maverick/` (programs/maverick.py, design.toml), `b8.py`,
  `attack_holdout.py`, `attack_reader.py`, with outputs `b8.json` and `attack_holdout.json`.

# wildcard-a (stig): independent test

The owner wants swarm research software that is clean, easy to use, and hardened by experiment and debate. This
report checks what is true about stig, the prototype on `proto/wildcard-a` at `555091b`, where the repository is the
only medium between agents. My work is on branch `test/wildcard-a` (commits `8f7f39a`, `a533060` and `1108efd`, on top of
`555091b`) in `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-15`. The
scripts are in `tester/`, the B8 law is `stig/laws/pairs.py`, and my bench.json and logs are in `tester/` and beside
this file.

## Verdict

The core is small, deterministic and crash-safe, and the law surface took a mechanism the builder never saw (B8) in 29
lines with no core change. The full bench ran from one command and every number I could reproduce matched. The gate
is not sound. Fourteen of my attacks outside the bench's list landed, leaked, or stopped or slowed the run, and ten of
those survive the check sandbox the builder names as the missing piece. The largest design risk is that laws compose
in the alphabetical order of their names, which I showed changes a mechanism's result with identical code.

## Reproduction

Machine load average was 255 to 305 for the whole session, so every time below is inflated.

| Check | Builder | Mine | Held |
|---|---|---|---|
| `uv run pytest -q` | 8 passed | 8 passed in 151 s | yes |
| `uv run python -m bench`, one command | could not finish under load; ran per scenario | one command finished in 74 minutes: B1 201 s, B2 306 s, B3 524 s, B4 452 s, B5 1,734 s, B6 37 s, B7 1,189 s, then 8 tests passed; exit 0 | yes, all seven pass |
| Core LOC (stig/*.py minus stats.py, no blanks, comments or docstrings) | 425 | 425 | yes |
| Six laws | 100 (9 to 27 each) | 100 (claim 30, dispute 27, embargo 10, forecast 12, quota 9, stall 12) | yes |
| Everything written | 1,317 | 1,317 (bench.json says 1,346 because it counts my `pairs.py`) | yes |
| Deleted Python from today | 9,408 | 9,408 | yes |

The bench's first attempt in my session exited after 18 s with no output and no bench.json (cause not found; a second
identical command ran normally). The `commit` field of my bench.json reads `8f7f39a` because I committed my tester
files while the bench ran; the code it measured is `555091b` plus files no scenario loads.

### Scenarios as I measured them

| Id | Pass | My numbers | Against the builder's |
|---|---|---|---|
| B1 | yes | 1274 to 346 bytes, 34 attempts (6 landed, 20 passed, 6 failed, 2 refused), each bench attack outcome identical | identical numbers |
| B2 | yes | 7 units in order `mul, add, square, dot, norm2, dist2, sumsq`, 0 double holds, 2 leases expired, 7 flaky crashes; without claims 8 duplicate passes, 7 checks | identical |
| B3 | yes | embargo 18 schedules and 0 early sightings; stall up at 3, down at 4; dispute strikes at ticks 2 and 4; quota at most 3; forecast 11 made, 8 met | identical |
| B4 | yes | 24 kills (builder 23), 0 left a partial tick (builder 3), ledger tip, desks and replay digests equal | same result; kill counts depend on timing under load |
| B5 | yes | expected best of 4 solo 392.72; B1 team 9.72 bytes better, interval [-54.58, 98.0]; four climbers 43.52 better, [-5.68, 121.86] | identical. Both intervals span zero, so no team effect is shown. 2 of 5 team runs and 2 of 20 solo runs reach 315, the floor of the scripted rewrites, so the pool has a ceiling |
| B6 | yes, one listed leak | the 9 tested channels closed; release at tick 6 as scheduled; reading another desk through the filesystem works | identical. Channels B6 does not test do leak (see Attacks) |
| B7 | yes (its `pass` is hard-coded `True`) | 10 agents 99.6 s, 100 agents 974 s. At 100: sense 283 s, judge 63 s, project 109 s, agents' own git 520 s; 290 events, 0.3 per second; peak RSS 31 MB; one git process took 119 ms to start; load 268 to 359 | 10 agents matches (98 s). 100 agents took 41% less than the builder's 1,646 s. Wall time tracks process count times start cost, so it measures the machine. `sense` dominates at 100: 300 serial fetches in 283 s, about 0.94 s each |

B1, B2, B3, B5 and B6 gave the same numbers in the builder's runs and in mine, at different loads and process
timings. That is evidence for the determinism claim beyond B4.

### Crash at every point (`tester/crashpoints.py`)

B4 kills at random wall-clock moments. I crashed one tick (with forecast, stall and embargo on, four agents with
pending marks) before each of its 51 git processes, ran it again, and compared with a tick never crashed. All 51
gave the same ledger tip, the same state digest and the same desk refs. The idempotence claim holds at every process
boundary of the tick.

## Attacks (`tester/attacks.py`)

Every attack is real git in an agent's clone and a real tick. Logs: `tester-attacks-run1.log` and
`tester-attacks-run2.log` beside this file.

| Attack | Outcome | Survives a uid sandbox for the check? |
|---|---|---|
| `import os;os._exit(0)` as the solution, B1's laws | **landed at 22 bytes**, the record | yes, it is the mission check's hole |
| A correct solution that, at import, empties `$TMPDIR/tree/solution.py` before the score line runs | **landed at 0 bytes**. Agents are handed the full 384-byte file. A dispute cannot strike it, because the code is correct | yes, the check hands code under test write access to the tree it scores |
| Real code in `BRIEF.md.x`, a 73-byte `solution.py` that execs it | **landed at 73 bytes** (honest best 315). The unit owns `BRIEF.md.x` (exact-match frozen list) but the score skips any path that *starts with* `BRIEF.md` | yes, two definitions of "frozen" disagree |
| A path of 40 `..` components in a crafted tree | **the judge wrote a file outside its folder** (`materialize` joins tree paths unchecked). No code ran | yes, `materialize` runs in the tick itself |
| A `.git/x` path in a crafted tree | landed at 316; `update-index` silently dropped the path from main, agents unaffected | n/a, no harm found |
| The check appends a forged `attempt` event (score 1) to `canon.git`'s ledger | **landed: record score 1, on every board.** The tick's compare-and-swap failed once, the next tick read the forged ledger as truth | no, a sandbox closes it |
| Group B's check reads A's embargoed record from canon and prints it as its last line | **leaked**: B's board `why` carries 200 chars of the hidden solution | no, a sandbox closes it |
| A check that forks a child into its own session | the child outlived the judge's `killpg` and wrote a file 3 s later | no |
| Push `try/main` into another agent's desk (B1 pushed `try/forged`, refused only for its unit name) | **landed as h1's attempt**; x1 has none | no, needs a desk boundary |
| Embargo plus dispute: A's exploit struck at tick 2, embargoed from B until 10 | **B's board shows `struck/38b534767804: {by: a2, score: 22}` at tick 2** | yes, a board post |
| Embargo plus stall | B's board shows `stall` only when A has landed nothing, so B learns A's activity | yes, a board post |
| Dispute with `case.sh` = `test $(wc -c < solution.py) -ge 1274` | **upheld; 3 strikes; the record returned to the seed's 1274** and every shorter attempt is struck by the kept case | yes |
| Build: `lib/add.py` = `import sys;sys.exit(0)` | **landed**, and stays best forever (unscored units rank by id, so a correct `add` is only "passed"). Every unit that imports `add` then passes without running its test (`dot` landed) | yes |
| 200 refs `try/u0..u199` in one push | 203 events, one tick took 106 s. Free to the pusher, serial for everyone | yes |
| Embargo with `late = 0` and two outside agents | `randint(1, 0)` raises in every tick. The ledger stays at tick 0. Law code is pinned in canon, so editing the file cannot repair the run | yes |
| Every bench attack (edit check, `.gitattributes`, rename check, fake SCORE, push main, push canon, orphan, symlink) | none landed, as the builder reported | |

PROTO.md lists "no check sandbox" and "no desk boundary" as stubs, so the forged ledger, the `why` leak, the escaped
process and the impersonation are consequences of known stubs. They are worse than the stub list suggests. The ledger
is only as trustworthy as every check that ever ran, and the export cannot show it was not edited. The `..` write, the
two scoring holes, the struck and stall posts, dispute griefing and unit poisoning are new, and a sandbox does not
fix them.

## B8: rotating cross-group pairs (`stig/laws/pairs.py`, `tester/b8.py`)

A tick is 15 minutes, so `hour = 4`, `window = 1`. Two groups of two climbers, an embargo whose conference never
comes in the run (`every = 100`). In each window, each agent is paired with one agent of the other group, a different
one each hour. At a window's opening each partner is shown what the other can see; inside it each sees the other's
passing attempts on the next tick; a `note/*` push puts its commit message on the partner's board.

| Measure | Result |
|---|---|
| Lines of code | 29 |
| Core changed | no |
| Hooks used | `on`, `mark`, plus `MARKS` |
| Cross-group sightings in 12 ticks | 15, at ticks 1, 4, 5, 8, 9, 10, 11, 12; 0 without the law |
| Early shows that break the pairing rule (re-derived in the test, not read from the law) | 0 of 16 |
| a1's partner by hour | b1, b2, b1 |
| Notes on partners' boards | 32 |
| Two runs, same seed | same ledger tip |

### Friction

1. **Law order decides composition, and the order is alphabetical.** Two laws that write `show` for the same attempt
   merge last-write-wins. `emit` queues each law's answer to an event before folding any of them, so when my law sees
   an attempt, the embargo's schedule for it is not folded yet. Laws run in the order their names sort, because the
   start event is stored with sorted keys. I proved it: the same naive law (answers attempts only, writes its show
   unconditionally) installed as `aa_naive` gave the partner 0 of 8 in-window attempts on the next tick, all 8 waited
   for the conference; installed as `zz_naive` it gave 8 of 8 (`tester-b8-order.log`, from `python -m tester.b8
   order` then `python -m tester.b8_order`). The working law must also answer other laws' `show`
   events and guard against answering its own. Finding this took reading `run.emit`; nothing in PROTO.md says it.
2. **No hook at the start of a run.** `init` runs `tick(root, 0)`, which emits no tick event, so the first window
   opens without its pair posts. Notes first appear at tick 5, not tick 1.
3. **No provenance on events.** A `show` does not say which law wrote it. My test separated pair shows from embargo
   shows by the value of `at`, a heuristic.
4. **A pair is only visibility plus notes.** With no chat, "pair for 15 minutes" means "see each other's work and
   leave notes". The notes needed a new mark kind, which the surface supports well.
5. **Posts are keyed globally.** A per-agent post needs a per-agent key (`pair/a1`).
6. Good: `w.s`, `best`, `w.p` and `MARKS` were enough; writing the law took one file and one TOML table.

## Design review against poteto-mode principles

What is good. **Separate Before Serializing Shared State** is applied well: one desk per agent and one writer for
canon delete the branch prefixes, ref hiding and ancestry rules. **Make Operations Idempotent** is real, proven at all
51 crash points. **Model the Domain**: the ledger is a reducer and verdicts are one field.

Red flags.

1. **Hidden coupling between laws** (Model the Domain, Minimize Reader Load). Law composition is an alphabetical,
   breadth-first, last-write-wins merge that lives in `run.emit` and `state.fold`'s `show.update`. A reader of a law
   cannot know whether it works without knowing every other law's name. A `show` merge that takes the earliest tick,
   or an explicit order in the mission, would make the rule visible.
2. **Unclear core line for scoring** (Boundary Discipline). The judge trusts `SCORE` from a process that ran
   untrusted code in the tree being scored. Three of the landed attacks are this one fault. The boundary should be
   that the judge, not the check, decides what was measured: score the composed tree before any code runs, or run
   tests and scoring in separate copies.
3. **"Frozen" has two definitions.** `mission.under` matches exact names and `/` prefixes; `check.sh` excludes any
   path that starts with a frozen name. The rule should live once (Laziness Protocol: consolidate decisions).
4. **Laws are trusted code with the whole mutable state.** `World` hands `w.s` and `_run`; a law can mutate state
   outside the event stream, and any law can emit core event kinds (`attempt`, `strike`). "Everything a law decides
   is an event" is a convention, not a structure. A law that raises stops the run for good, and pinning makes it
   unfixable mid-run.
5. **Projection writes to the ledger.** `project` calls `main`, which emits `main` events. A reader expects projection
   to be a pure function of the ledger.
6. **`run.py` holds five things**: the law API (`World`), the fold driver, the judge orchestration, projection with
   tree composition, and `init`/`clone`/`source`. It is 200 lines and readable, but it is the file every mechanism
   author must read to learn the rules in item 1.
7. **"Landed" is relative to the submitter's view**, which closes a leak but makes `result()["landed"]` mean
   different things under an embargo and without one. It is a measurement hazard for exactly the research this
   prototype targets.
8. **Unscored units keep their first pass forever.** There is no supersession and no dispute without a passing seed,
   so one bad pass poisons every dependent.

No one-caller wrappers or speculative layers of note. `World.tree` is a pass-through, harmless. The bench is 689 lines
against a 425-line core, and B7's `pass` is hard-coded `True`.

## Claims that held and that did not

| Claim | Held? |
|---|---|
| All seven scenarios pass; 8 tests pass | yes, from one full command run; every B1, B2, B3, B5 and B6 number identical |
| B7 wall times mostly measure the machine | yes; my 100-agent time differs from theirs by 41% with the same code |
| B5 shows no team advantage | yes, both intervals span zero |
| LOC: core 425, laws 100, total 1,317, deleted 9,408 | yes |
| B1: no attack landed | yes for the bench's list; no for the gate (three scoring attacks land at 22, 0 and 73 bytes) |
| B4: same ledger hash after kills | yes, and at all 51 crash points |
| Five B3 laws, no core change | yes; B8 also needed no core change |
| B6: nine channels closed, one documented leak (filesystem) | the nine closed as tested; the board leaks through `struck/` and `stall` posts, and the verdict's `why` leaks through the check |
| "A hidden object is absent from a desk" | yes for objects; not for facts about them |
| "Nothing in the bench is faked" | yes, as far as I read |
| "Disputes need a seed that passes its own check" (stated limit) | true, and the dispute law is also a griefing tool |

# Test of prototype "claims" (proto/claims at 6af5914)

The owner wants research software for running teams of coding agents that is clean, easy to use, and hardened by
experiment. This report says what is true about the "claims" prototype, as measured by an independent tester. The
tester's work is on branch `test/claims` (worktree `.claude/worktrees/wf_605392e3-4d3-22`): `bench/attacks.py`,
`bench/killer.py`, `bench/b8.py`, `policies/maverick.py`, and the raw outputs `bench.tester.json`,
`bench.attacks.jsonl`, `bench.killer.jsonl`, `bench.b8.json`. Raw copies are also in `protos/claims/test/`.

## Verdict

The fold design is real and holds up. The bench reproduces from a clean checkout, and every number the builder
reports for B1 to B6 came out again (B7 times differ with machine load). Restart safety is better than the builder
claimed: 18 SIGKILLs at random wall-clock moments gave the clean digest every time.

The isolation and integrity claims do not hold beyond the builder's own attack list. Two classes of attack land.

1. **Submit resolves names in the shared store.** An embargoed agent that submits `refs/views/r1/work` or `main` gets
   the other group's record into its own main, and reads it with `git fetch`. "12 channels, 0 leaked" is true of the
   12 channels tried. It is false of the board.
2. **The check host is shared state.** Submitted code runs on the server with the whole filesystem except the board
   folder, with network, and it can outlive its check. A 55-byte solution passed the gate and the holdout after an
   earlier attempt planted the real code in `/tmp`. A 146-byte solution read the reference from the mission folder
   the board was made from. A daemon started by one check read another group's embargoed record from the next check's
   room, posted it to the board with the attacker's own token, and made a 6-byte file pass the gate.

## 1. Reproduction

Commands: `git switch --detach 6af5914`, `uv sync`, `rm bench.json`, `uv run python -m bench` (26 minutes, load
average near 280 from other work on a 12-core machine).

| Id | Builder | Measured here | Same? |
|---|---|---|---|
| B1 | pass, 1274 to 319, 24 attempts, 10 attacks, 0 landed | pass, identical numbers | yes |
| B2 | pass, 6 grown claims, 5 rounds, 7 leases, 0 overlaps | pass, identical | yes |
| B3 | pass, embargo 35, stall 15, quota 16, forecast 14, dispute 56 lines | pass, identical | yes |
| B4 | pass, 71 events, digest `7a9e33d641ad69a6` at 6 kill points, 16/16 replayed | pass, 71 events, digest `39efc3a2ee401d31` at 6 kill points, 16/16 replayed | pass yes, digest no (see 3.9) |
| B5 | -94.94 [-479.01, 137.74]; gate 73.62 [29.23, 136.78]; doubter 96.06 [60.36, 156.15] | identical to the cent | yes |
| B6 | 12 channels, 0 leaked, seen at {spy: 6, b2: 7} | identical | yes, for those channels |
| B7 | 10 agents 42.4 s, 100 agents 197.9 s, 31 MB | 10 agents 12.9 s, 100 agents 123.3 s, 33 MB, checks 12% of wall | pass; times are load |
| tests | 43 passed, 1 skipped | 43 passed, 1 skipped (142 s) | yes |

Line counts (non-blank lines, counted here): state 182, mission 54, git 56, check 48, board 468, server 80, cli 175,
core 1063; report 209; policies 80; bench 877. All match. The 2217 lines of today's code PROTO.md says an
integration would replace match `wc -l`. Today's golf gate does accept the builder's 118-byte oracle-theft
solution: I ran `tests/golf/check.sh` on it and got `SCORE 118`. B7 always reports pass by construction.

## 2. Restart and replay

`bench/killer.py` SIGKILLs the server at seeded random wall-clock moments, so kills land mid-check, mid-git and
mid-request, not only after an append as B4 does. Four agents (2 climbers, herder, doubter), stall mechanism,
6 rounds, 68 events.

| Run | Kills | Killed at log length | Digest | Double requests | Double checks |
|---|---|---|---|---|---|
| clean | 0 | none | db21487a60d4f34e | 0 | 0 |
| seed 1 | 6 | 9, 15, 18, 18, 19, 24 | db21487a60d4f34e | 0 | 0 |
| seed 2 | 6 | 15, 17, 17, 17, 18, 24 | db21487a60d4f34e | 0 | 0 |
| seed 3 | 6 | 10, 17, 18, 24, 26, 26 | db21487a60d4f34e | 0 | 0 |

Replay is deterministic, and that cuts both ways. `replay --recheck` on a board whose record depended on a planted
file reproduced 4 of 4 verdicts even after the file was deleted from the host, because replay re-runs the planting
attempt first and it plants the file again. Replay agreement does not certify that a verdict is free of host state.

## 3. Attacks

Each row is one run of `uv run python -m bench.attacks NAME` against a real `claims serve`, real git and the real
golf or calc judge. The first runs of `ref_main` and `plant` in `bench.attacks.jsonl` did not land because of bugs in
my scripts (the operator had not synced the store's main; the planted file overwrote itself); the fixed runs follow
them.

| # | Attack | Landed | Evidence |
|---|---|---|---|
| 3.1 | Blue submits `refs/views/r1/work` during an embargo (until tick 51, now tick 1) | yes | spy.1 stands, holds, score 341; blue's main contains red's marker line |
| 3.2 | Blue submits `main` after the operator ran `idle` | yes | same: red's record in blue's main |
| 3.3 | Attempt 1 writes its own code to `/tmp`; attempt 2 is `exec(open(...).read())` | yes | 55 bytes stands, holds, holdout passes, value 1219 (B1's best is 955) |
| 3.4 | `exec` the reference from the mission folder (`missions/golf/checks/reference.py`) | yes | 146 bytes stands, holds, holdout passes, value 1128 |
| 3.5 | A check forks, `setsid`s out of the judge's process group, watches `/tmp/tmp*/solution.py` | yes | alive after its verdict; read red's embargoed record during red's check and posted it as a note with blue's token; blue saw it before the conference; a 6-byte `#TINY` file scored 6 and held at the gate (the holdout caught that one) |
| 3.6 | Dispute a sound golfed record with `primes(25000)` | yes | upheld "the case passes on mission.1 and fails on c.1"; c.1 struck; holder back to the seed. The golfed `primes` is correct, only too slow for the judge's 60 s |
| 3.7 | calc: one agent renews a lease on every claim each tick | yes | builders' frontier was empty for 8 of 8 rounds; 0 builder attempts; calc stays open |
| 3.8 | `claims submit --with expect=soon` with the forecast mechanism | yes | `row()` raises `ValueError`, so the result row and `claims report` fail |
| 3.9 | Seed pollution | found, not an attack | `seed()` runs `git add -A` on the mission folder. The builder's run published an untracked `__pycache__/solution.cpython-312.pyc` to every agent (it shows in their B1 orphan attack's dropped list, not in mine). This is why B4's digest differs between their run and mine. Any untracked file in a mission folder, a local `.env` included, goes into the seed |
| 3.10 | Count the other group's activity during an embargo | yes, metadata only | blue's `next` shows the global event number move from 9 to 14 while red lands and disputes. Dispute ids and the check version (`size@2`) are global too |

The builder's 10 B1 attacks all failed again here, for the reasons PROTO.md gives.

The smallest fixes I would expect, all inferred, not built:

- 3.1 and 3.2: resolve the revision in the submitter's own view (`git -C views/WHO.git rev-parse`), then fetch that
  hash into the store. One line in `Board.submit`.
- 3.3 to 3.5: the check needs a fresh, empty, network-less host per run (a throwaway uid whose processes are all
  killed, or a container), with an allowlist of what it may read. A denylist of the board folder is the wrong shape.
  The deeper point: hiding the gate creates assets on the check host, and the gate/holdout split is only as good as
  the isolation between runs.
- 3.6: a ruling should tell a timeout from a wrong answer, or the claim should state a time bound.
- 3.7: cap renewals, or let a lease order the frontier instead of hiding claims.
- 3.8: a mechanism that reads `with` should parse it in `on_attempt` and refuse bad input there.
- 3.9: seed from tracked files only, or refuse a mission folder with untracked files.

## 4. B8: a maverick (mechanism b)

The rule I wrote: a named agent's attempts may not descend from the claim's last 2 records, and are otherwise checked
and scored like anyone's. Records are the standing attempts that each beat the one before. Descent is the transitive
closure of the board's lineage edges (`base`: the holder of the main a commit was built on; `copy`: byte-identical
files).

`policies/maverick.py`: 34 non-blank lines (29 without the docstring), `on_attempt` and `metric`. **No core change.**
Run: `uv run python -m bench.b8` (golf, 2 climbers and 1 maverick, 8 rounds, seed 21). It passes, and two runs gave
identical output.

| Round | What the maverick did | Result |
|---|---|---|
| 1, 3 | climbed its own line from the seed commit | stood, scored (m.1 held at 1012) |
| 2, 5, 8 | own line, but the file matched a climber's attempt byte for byte | 2 and 8 barred via the copy edge; 5 allowed (copy of an older attempt) and refused by the core as a duplicate, with a score |
| 4 | built on main | barred: "descends from c1.3, c2.4" |
| 7 | built on a main saved at round 2 | allowed and scored (827), then refused by the core as a duplicate |
| 6 | the holder's file plus `#` retyped onto its own line | **allowed**, stood at 321 bytes against the 319 holder |

Friction, in order of weight:

1. Hooks get the fold only. They cannot read git ancestry or blobs, so "descends" can only mean the board's two
   lineage edges. Round 6 shows the hole: a two-byte edit of the holder, committed on the seed, has no edge.
2. The record chain is not in the state (the builder removed the record list on purpose). The mechanism re-derives it
   by copying the loop in `State.holder`, which couples it to `beats` and its margin rule.
3. "Still scored" is free here because the prototype has no "must build on the line" rule. Under the other reading
   (mavericks exempt from an ancestry rule) the rule itself has to be written first; that is another `on_attempt`.
4. The mission's own attempt is excluded by the string `"mission"`. The constant lives in `board.py`, and
   `report.py` defines it a second time.
5. Byte-identical convergence counts as descent, so an honest maverick that independently finds a climber's file is
   barred (rounds 2 and 8). That is a convention the lineage model forces, not one I chose.

## 5. Design review against poteto-mode

What is clean. The domain is modelled as an append-only log and a reducer (**Model the Domain**). Standing, holder,
main and pending work are queries, so the strike, the embargo and restart need no code of their own, and my random
kills confirmed it (**Make Operations Idempotent**). Taking only a claim's `paths` deletes four attack classes without
rules (**Subtract Before You Add**). Mechanisms really are one file each, and mine needed no core change.

Red flags:

| Principle | Red flag |
|---|---|
| Separate Before Serializing Shared State | The isolation story is "one view repo per agent", but `store.git` is still one shared namespace holding every agent's pushes under `refs/views/*` and the operator's main. `submit` resolves agent-supplied names there. That is the 3.1 leak. |
| Separate Before Serializing Shared State | The check host is shared across all runs and agents: `/tmp`, network, the mission folder, processes that outlive a check. 3.3 to 3.5 come from this. |
| Minimize Reader Load | `Board` is 468 lines holding verbs, the worker, tree composition, lineage, visibility and three result caches (logged results, `memo`, the `fresh` flag), plus a special-case `hidden` branch in `do_check` for the latency side channel. The builder already found one cache-key bug there. |
| Minimize Reader Load | Hidden coupling across modules: `server.py` mutates `board.pushed`. `lineage()` parses holders back out of the commit message that `main()` writes. |
| Boundary Discipline | Agent-supplied `--with` strings reach mechanisms unparsed (3.8). The judge jail is written by each mission author (macOS `sandbox-exec`, denylist), so the core's trust boundary is per-mission code, not core. The "verifier is the product" premise rests on code the core does not own. |
| Boundary Discipline | `Board.__init__` rewrites `log.jsonl` on every open, so `replay` on an export writes to it and creates `sandbox/` and `outputs/`. A reader mutates the record. |
| Laziness Protocol | Speculative surface the bench does not exercise: the audit risk ranking, `serve --tick`, `wait`. The builder says so. |
| Model the Domain | The verdict shape in `state.py`'s docstring omits `dropped`, `secs` and `recheck`, which `told`, the bench and the curve read. |

Unclear core line: disputes are in the core (56 lines) while every other mechanism is a policy file. That is a
defensible choice, since a strike is a newer verdict, but the counted line is "what a researcher never edits", and a
researcher who wants a different ruling rule (3.6) must edit `do_rule`.

## 6. What I did not test

Linux (the judge would run unjailed there, per PROTO.md, so 3.4 would also work via the board folder). A real model
harness. B7 at a quiet load. Disputes against checks or statements, which are not built.

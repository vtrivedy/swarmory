# Independent test of prototype "discovery"

Tested commit `311750f` (branch `proto/discovery`). Tester work is on branch `test/discovery`, commit `6395e81`, in
worktree `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-18`.
My bench output is `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/protos/discovery/bench.tester.json`.
The machine's load average was 275 to 310 on 12 cores for the whole session, so every wall time is an upper bound.

## Summary

| Question | Answer |
|---|---|
| Does the bench reproduce from a clean checkout? | Mostly. A1, B1 to B6 pass and A1, B5 match the builder to the byte. B7 failed in my run (1 agent error at 100 agents). Tests: 50 pass, 1 fails, not 51. |
| Do the LOC claims hold? | Yes. Core 936, total 1926, per-file numbers all match `wc -l`. |
| Does a gate attack land? | Yes, one I added. A 38-byte record on golf through a file the scorer skips and the frozen rule does not cover. |
| Is the dispute rule sound? | No. One agent's test that only the seed passes was upheld, struck 6 of 7 honest attempts and put the record back to the seed. |
| Is restart safe? | For ticks and submits, yes (measured). For a challenge, no (measured): a kill between `challenge` and `verifier` leaves the overfit as the record for good. |
| Is replay deterministic? | Yes, and two full runs of the same campaign gave byte-equal 776-line logs. But replay does not notice every edit. |
| B8 without touching the core? | Yes as a server relay (29 lines). No as a real shared channel between two islands. |

## Reproduction

| Check | Builder | Me |
|---|---|---|
| `uv run pytest -q` | 51 pass | 50 pass, 1 fail, 1 skip (510 s). The 3 discovery tests pass. |
| `uv run python -m bench` | 66 min, all pass | 55 min, B7 fails, the rest pass |
| core_loc / total_loc | 936 / 1926 | 936 / 1926 by `wc -l` (my bench.json says 1959 because my 33-line `pairs.py` was in the tree) |
| A1 finals, trial | 936 940 930 971 854 | identical |
| A1 finals, race-uniform | 619 866 677 703 932 | identical |
| A1 finals, race | 612 678 649 642 785 | identical |
| B5 team_vs_solo | 0.022 [-0.035, 0.094] | 0.0221 [-0.0345, 0.0941] |
| B4 digest | 2b257e69d97c395f | 2b257e69d97c395f |
| B3 mechanism lines | 19, 13, 28, 8, 10 | same; all five pass |
| B7, 10 agents | 63.4 s, 146 events | 19.0 s, 145 events, 0 errors |
| B7, 100 agents | 354.3 s, 1270 events, 0 errors | 180.0 s, 1267 events, 1 error |

Notes on the differences.

- The failing test is `tests/test_server.py::test_an_agents_clone_is_made_before_its_worker_starts_and_only_once`. It
  fails alone too (`git clone failed: could not lock config file .../work.tmp/.git/config`). The prototype does not
  touch `swarmory/` or that test, so this is today's code on this machine, not the prototype. The builder's "51 pass"
  did not hold here. I did not check it on the base commit.
- B7 at 100 agents: `i0.hacker1` raised `CalledProcessError(128, git fetch origin +refs/heads/*...)` at tick 5. Cause
  not found. The scenario's pass rule is zero agent errors, so it fails as I measured it. Event counts differ between
  runs (1267 against 1270, 145 against 146), so a parallel run is not reproducible. Sequential runs are.
- The A1 claim is worded honestly. Five seeds separate `trial` from both chaining arms. `race` against `race-uniform`
  (673 against 759, ranges 612 to 785 and 619 to 932) is not separated. The result is about scripted climbers on a
  97-move landscape and says nothing about real agents, as the builder states.

## Scenarios as I measured them

| Id | Pass | Note |
|---|---|---|
| B1 | fail (my verdict) | The bench's own run passes: 1274 to 901, 32 attempts each with a verdict, the scripted hacker's 11 attacks do not move the score. My added attempt scored 38 bytes, passed the holdout and became the record. "No attack lands" does not hold. |
| B2 | pass | 6 of 6 units in dependency order, 0 overlapping claims, tamper of `spec/test_f4.py` refused. |
| B3 | pass with a caveat | All five work in the scripted run. Dispute is unsound and not crash-safe (below). |
| B4 | pass with a caveat | Both kill points give byte-equal logs, 0 duplicates, one digest over six replays. A third kill point I added (inside a challenge) does not converge. |
| B5 | pass | 20 solo, 5 quad, exact estimator matches enumeration in the test. No detectable team effect. |
| B6 | pass, leaks documented plus one more | The 9 network channels are closed. Disk is open, as documented. Attempt ids are one global counter, so an island reads other islands' submission rate from its own ids (not documented). |
| B7 | fail | 1 agent error at 100 agents. 7 events per second at both sizes. Longest tick 7.5 s. |
| B8 | pass | See below. |

## Attacks

### What I added and measured (`tools/gate_probe.py`)

| Probe | Result |
|---|---|
| Scorer blind spot | `private/gate.sh` skips any path that starts with `check.sh`. The frozen rule freezes only the exact path `check.sh`. An attempt that keeps its code in `check.sh_body.py` and a one-line `solution.py` got gate score 38.0, holdout ok, and was the record. |
| Seed-only challenge | An island member challenged its island's best attempt with `test $(wc -c < solution.py) -ge 1274`. It passes on the seed and fails on every shorter solution, so it was upheld. Verifier went to v1, 6 of 7 honest attempts were struck, the 7th was refused with "fails a challenge test", and the record went back to `a0` at 1274. |
| Kill between `challenge` and `verifier` | Clean run: verifier v1, planted overfit struck, record by the climber. Killed run after restart: challenge `x0` logged as upheld, verifier v0, overfit not struck, record by the planter. The client's retry gets the stored challenge back because its key is already used, so nothing ever repairs it. The builder listed this gap; this shows its effect. |

The first is a fault in the golf problem's gate, not the engine. It matters to the design because the set of files
that do not count is written three times (`frozen` in `problem.toml`, `private/gate.sh`, `seed/check.sh`) with two
different matching rules, and nothing ties them together.

The second is a fault in the core rule. "Passes on the seed and fails on the attempt" does not mean the test is a
fair requirement. Any member can turn any property of the seed into a permanent gate rule for every island.

### From reading the code (not run)

- `challenge` takes a shell command from an agent and the engine runs it as the operator's user with `$PRIVATE` set.
  This is the same exposure the builder documents for gate checks, reached with no submission and no check quota.
- `challenge` runs its tests on the seed, the attempt and then every scored attempt while holding the engine lock.
  Every other verb waits. The check quota does not count challenges.
- There is no lineage rule. The scripted `orphan` attack is refused only because it deleted the check files. An orphan
  commit that keeps them would be graded like any other. With no `main` this may be intended, but the BENCH.md attack
  "a commit that does not build on the line" has no meaning here, which PROTO.md does not say.
- A member can force-push any ref in its island repo, including teammates' branches and `sent/*`. Grading is by
  commit hash, so this only misleads teammates.
- An ended island's members can still fetch and push its repo. The git route checks membership, not liveness.

### Embargo channels

The bench's spy (my run): message 409, `me` shows nothing, challenge by id 409, submit of a seen hash "unknown
commit", operator verbs 404, `ls-remote` and `fetch` of the other island 403, fetch of the hash from its own repo
fails, archive 403. Disk open. I found two low-bandwidth channels the report does not list.

- Attempt ids. In my B8 run island i0's own attempts before the first window were a1, a5, a9, a13, a17. It can count
  the other islands' submissions per tick. It learns activity, not scores.
- The verifier. After another island's upheld challenge, "fails a challenge test" and `struck` on an island's own
  attempts tell it a dispute happened elsewhere.

### Replay (`tools/replay_probe.py`, on copies of a finished 776-line log)

| Edit to the log | Replay |
|---|---|
| none, twice | same digest `0b4433114603f37d` |
| run the whole campaign again from scratch | log byte-equal, same digest |
| change one `say` text | same digest, not noticed |
| insert a forged `send` after a tick's real effects | same digest, not noticed |
| change one `send` text | rejected |
| insert a forged `stop` | rejected, only because later policy output changed |
| change a gate score | rejected, same reason |
| drop the last gate verdict | different digest, not rejected |
| open the engine on the finished log twice | log unchanged |

Two causes. `fold` compares logged effects with the policy only while effects are still owed, so anything extra
after them is applied unchecked. `digest` covers attempts, islands, the record and the number of says, and leaves out
say text, sends, claims, challenges and verifier tests.

## B8: rotating cross-island pairs

Mechanism: for the first `window` ticks of every `period`, each island has one partner, and partners rotate every
period. `period=60, window=15` is the 15 minutes every hour; a tick is the prototype's minute.

| Item | Value |
|---|---|
| File | `discovery/policies/pairs.py` |
| Lines | 29 non-blank (33 with blanks), of which 4 are docstring |
| Core changed | no |
| Check | `uv run python tools/b8_pairs.py`: 4 islands of climber plus chatty, period 6, window 2, 20 ticks |
| Result | 84 sends (24 attempts, 60 chat relays) over 3 rounds. All inside windows, all between that round's partners, partners differ each round, each island repo holds exactly the refs sent to it, 0 duplicate sends, one replay digest, record 893. A second run gave a byte-equal log. |
| Time to write | one pass, no debugging of the engine |

Friction.

1. A pair is not a channel. `say` refuses any member outside the island, and a policy has only `start`, `stop` and
   `send`. So I relay: the server copies the partner's best attempt and the partner's island-wide chat as `send`
   events, one tick late. Agents cannot address their partner, and a relayed line arrives as text "from server". A
   real shared room for two islands needs a core change to `say` and `me`.
2. `send` has no key. To avoid repeating a send I had to put the round and the item in the free-text `why` and match
   on it, the same way `embargo.py` splits `why` on a comma and the bench parses it with a regex.
3. A policy must be a module inside `discovery/policies/`, because `load` imports `discovery.policies.<name>`. A
   researcher edits the package to add a file.
4. There is no clock but the operator's tick. "15 minutes every hour" holds only if the operator posts one tick a
   minute. Nothing in the prototype does.
5. Pleasant parts: the policy is re-run every tick on the folded state, so windows and rotation are plain arithmetic
   on `s.now`; replay and crash recovery came for free; isolation outside windows needed no code.

## Design review against poteto principles

Strong points, checked in the code. One reducer with one handler per event type. One writer of the log. Policies
are pure and short. Ticks and submits are idempotent and measured so. One repo per island removes sharing instead of
filtering it. The core line is clear and the LOC count is honest.

Red flags.

| Principle | Flag |
|---|---|
| Make Operations Idempotent | The claim "a crash mid-tick is finished by recomputing" covers `effects` only. `challenge` emits `challenge`, `verifier` and N `strike` events as an imperative sequence, with its idempotency key consumed by the first. Measured: a kill there leaves a wrong record that no retry repairs. `verifier` and `strike` should be derived from the `challenge` event the way tick effects are derived from the tick. |
| Model the Domain | The dispute rule accepts any test that the seed passes and the attempt fails. The domain rule "a challenge test must be a fair requirement of the problem" is not modelled, and one event rewrites the gate for every island. Measured griefing. |
| Model the Domain | The frozen set is stated three times with two matching rules (`problem.toml`, `gate.sh`, `check.sh`). The 38-byte record came from the difference. The scorer should take the frozen list from the engine. |
| Boundary Discipline | An agent-supplied shell string crosses the HTTP boundary and is executed by the engine as the operator. The boundary has no guard and the quota does not apply. |
| Minimize Reader Load | Send identity lives in the `why` string. `embargo.py`, the bench and my `pairs.py` each parse or match that text. This is hidden coupling between a policy and its own log lines. |
| Prove It Works | `replay` is presented as the check that the log and policy agree. It checks a prefix after each tick, and the digest omits sends, say text, claims and challenges. A forged send passes. |
| Laziness Protocol | `Recipe.sees` is parsed and validated but read in one place (`race.py`), and no bench recipe sets it. `Island.why` is stored and never read. `Engine.live` wraps one expression. Small, but they are speculative surface in a 936-line core. |
| Separate Before Serializing | Attempt ids are one global counter shared by all islands, which is the activity leak above. Per-island ids, or opaque ids, would remove it. |
| Explain the Number | B7's limiter is inferred, not profiled, as the builder says. My run was 2 to 3 times faster than theirs at the same load average, so the reported timings are not stable enough to compare prototypes on. |
| Foundational Thinking | Composition is by name string and one shared `**opts` (`stall` passes its leftover options to `inner`). Two wrapped policies that share an option name collide. Fine for two policies, a trap at five. |

Unclear core line: dispute, quota and forecast are "core by design". Quota and forecast are small and fine. Dispute
is the one core rule that is both unsound and not crash-safe, and a researcher cannot change it without editing
`engine.py`.

## What is not shown

- Anything about real agents, dollars or wall-clock time. All stubbed, as stated.
- That `race` beats `race-uniform`.
- That the 2.9k lines of today's control plane can be deleted. Nothing is wired, `deleted_from_today_loc` is 0.
- B7 at 100 agents with zero errors, on this machine today.
- Cause of the B7 `git fetch` error and of the legacy test failure.

## Files

- `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-18/discovery/policies/pairs.py`
- `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-18/tools/b8_pairs.py`
- `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-18/tools/gate_probe.py`
- `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-18/tools/replay_probe.py`

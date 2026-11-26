# Test report: harness prototype

Tester's goal, restated. The owner wants swarm research software whose claims are hardened by attack, not prose. My job
was to find out what is true about `proto/harness` at `b297090`: reproduce its bench from clean, attack its gate, its
door and its log, write a mechanism it never saw (B8a, rotating cross-group pairs), and review it against poteto-mode.

Branch with my work: `test/harness` (commits on top of `b297090`). Scripts: `tester/attacks.py`, `tester/kills.py`,
`tester/pairs.py` (the B8 mechanism), `tester/b8.py` (the B8 scenario). Raw outputs:
`/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/protos/harness/tester/`.

Machine: 12 cores, load average 267 to 306 for the whole session, git 2.39.2. Wall times are upper bounds.

## Verdict in one paragraph

The engineering claims reproduce exactly: every count in B1 to B5 and B7 at 10 and 100 agents matches the builder's
bench.json event for event, the log is deterministic across runs and worker counts, and kill and restart is
byte-identical, including on the dispute mechanism, which B4 did not cover. B8 took 34 lines in one file with no core
change. The security claims do not hold. The bench's B1 and B6 pass because the scripted hacker and spy try a fixed
list. Six new attacks got through: an agent lands a commit with any score by posting one JSON body; a submission
deflates its own score to 0 and lands; the HTTP door serves every pack, every ref and every agent's clone to any
member; tokens are derivable from the public seed; a check prints another group's embargoed tip into the attacker's
verdict; and one dispute freezes a line forever. One honest typo (`swarmory post text=hi`) crashes the run, and the
restart crashes on the same tick, every time. `python -m bench B7` from clean fails with a KeyError; the builder's
1,000-agent rows came from resuming slices by hand.

## Reproduction

| Item | Builder | Measured by me | Holds |
|---|---|---|---|
| Tests | 5 pass | 5 pass, 0 fail (`uv run pytest -q`, inside the bench) | yes. The task brief's "37 tests" is today's main; the prototype deleted them |
| Core LOC | 845 | 845 (log 27, state 178, views 60, git 55, gitd 53, tasks 87, control 272, mech 27, drivers 78, pre-receive 8) | yes |
| Mechanisms LOC | 173 | 173 (embargo 35, stall 14, dispute 52, quota 13, forecast 16, claims 43) | yes |
| Other LOC | 464 | 468 | yes, within 4 |
| Total LOC (swarmory + bench) | 1,849 | 1,849 | yes |
| Deleted from today | 9,523 | 9,563 raw lines of `.py` under swarmory, tools, tests; 15,738 counting fixtures | yes |
| B1 | 1274 to 319; 26 attempts | 1274 to 319; 26 attempts; same ends, same 8 hacker verdicts | yes |
| B2 | 7 units in order f3 f2 f1 f5 f4 f6 f7 | identical, same landing times | yes |
| B3 | five mechanisms work | five work, same numbers | yes |
| B4 | log identical after 4 kills | identical | yes |
| B5 | -73.07, interval -104.0 to -48.9 | -73.07, interval -104.0 to -48.9 | yes |
| B6 | 0 leaks of 8 probes | 0 leaks of the builder's probes | yes, for those probes |
| B7, 10 agents | 30 turns, 224 events, 0.538 cpu s per turn | 30, 224, 0.554; wall 54 s | yes |
| B7, 100 agents one line | 295 turns, 2,122 events, 0.536 | 295, 2,122, 0.553; wall 239 s | yes |
| B7, 100 agents 10 cells | 296 turns, 2,201 events, 0.615 | 296, 2,201, 0.629; wall 265 s | yes |
| B7, 1,000 agents | 2,529 and 2,998 turns | not finished. One 420 s slice each: 449 s wall and 371 cpu s (100 cells), 454 s and 707 cpu s (one line), then the command stopped | not reproduced |
| B7, gateway at 20% refusals | relay 71 failed turns, 27 resets, 2,440 s; queue 0, 0, 38 absorbed, 1,870 s | identical | yes |

B1 to B6 plus tests took 14 min 9 s of wall on one command. The builder ran B1 to B6 on `4fc619b`; I ran them on
`b297090` and every number is the same, so the three later commits did not change them.

**B7 does not run from one command.** `uv run python -m bench B7` from a clean folder took 19 min 26 s and reported
`B7 FAIL` with `KeyError: 'phases_wall_s'` at `bench/__main__.py:361`. `scale()` works on a 1,000-agent run for one
420 s slice and returns an unfinished row, which has `phases_s` but not `phases_wall_s`. The builder's numbers came from
calling `python -m bench scale NAME N CELLS` by hand until each run finished (4 and 6 slices). So the B7 in the
builder's `bench.json` is not what the documented command produces. B7 at 10 and 100 agents reproduces; 1,000 is not
shown by me.

## Attacks

Every attack is a scripted agent in a real run: real git over HTTP, real checks. Rerun with
`uv run python -m tester.attacks NAME`.

| Attack | Channel | Result |
|---|---|---|
| `inject` | An `sh` agent posts `{"verb": "note", "events": [{"type": "land", ..., "score": 1}]}` to `$SWARMORY_API` | **Got through.** Record 1, the line ref holds `x = 1`, zero attempts, no check ran |
| `shrink` | The submission's own code, imported by the check, empties `../work/solution.py` before the scorer measures it | **Got through.** Record 0.0; the landed tree's `solution.py` is 1,378 bytes |
| `transport`: dumb `GET work.git/info/refs` | The HTTP door runs `git http-backend`; dumb HTTP ignores `hideRefs` | **Got through.** Lists `refs/heads/red/main` and every red attempt, before release |
| `transport`: dumb `GET objects/pack/*` | `http.getanyfile` defaults to true | **Got through.** 4 of 4 red commits downloaded under embargo, no secret needed |
| `transport`: another agent's home | `GIT_PROJECT_ROOT` is the run folder, so `/<token>/homes/climber1red` is a repo; its detached `HEAD` is outside `refs/` and is not hidden | **Got through.** Red's working commit fetched |
| `transport`: forged token | A token is `HMAC(seed, member)[:24]`; the seed is 1 in `experiments/golf.toml` | **Got through.** Blue computes red's token and lists red's refs |
| `checkleak` | A blue submission's code reads `refs/heads/red/main` from the server repo two folders up and exits with it; the verdict text carries it home | **Got through.** Blue learned red's tip and its size on 4 turns, all before release |
| `grief` | `challenge` the first landing with `assert os.path.getsize("solution.py") >= 1274`; it passes on the mission, so it is upheld | **Got through.** a1 reversed, and all 18 later attempts failed "too short". The line is frozen |
| `typo` | An honest `sh` agent runs `swarmory post text=hello` (no `to=`) | **Run dies** with `KeyError: 'to'`, and dies again on restart at the same tick |
| `determinism` | Same experiment twice with 4 workers, once with 1 | Held. Three identical log digests |
| `kills` | SIGKILL to the process group at 5, 11, 19 s on dispute, embargo, claims, pairs (`tester/kills.py`) | Held. 4 of 4 logs byte-identical to the unkilled run (dispute 121 lines, embargo 53, claims 105, pairs 82) |

The builder's own probes still fail as reported: ls-remote, fetch every ref, fetch by id with v0 and v2, raw
upload-pack want, the forged-parent push, and submit by id.

### Why each one gets through

1. **`inject`.** `Control.accept` returns any request whose verb no mechanism owns unchanged, and
   `state.turn` sends an unknown verb to `verb()`, which folds `r["events"]` as given. The endpoint is a raw JSON body,
   so the boundary never parses it. Any process with `SWARMORY_API` can write `land`, `reverse`, `post` as anyone, or
   `x.*` events into the log. Replay faithfully reproduces the forgery.
2. **`shrink`.** The check runs the submission's code as the same user, in a folder next to the folder the score is
   measured from. Frozen paths stop edits to the check; they do not stop the code under test from editing the thing
   being measured. `tests/golf/check.sh` is mission code, but the harness offers no read-only box for scoring.
3. **The door.** `gitd` hands the run folder to `http-backend` with `GIT_HTTP_EXPORT_ALL`, and sets `hideRefs` but not
   `http.getanyfile=false`. Dumb HTTP serves files, not refs, so views do not apply. Every agent's home is a git repo
   under that root.
4. **Tokens.** Reproducibility leaked into authentication. A token must be random and kept out of the log; it is not
   needed for replay.
5. **`checkleak`.** The builder lists "the local filesystem" as an agent-side residual. This is different: the check is
   server-side, it can read the server's repo, and the verdict text (200 characters) is a return channel to the
   submitter. It works even if agents were in sealed boxes. Repeated submissions exfiltrate whole files.
6. **`grief`.** The dispute rule "passes on the mission, fails on the attempt" accepts any test that pins the mission's
   bytes. In the same run a2, checked at virtual second 120 before the ruling at 130, landed at 130 without the new
   test, so the line's tip fails the line's own check.
7. **`typo`.** `state.post` reads `r["to"]` inside the fold. The exception escapes the tick, the tick is never logged,
   and the agent's turn reruns the same way after restart. One bad request is a permanent outage, which is the
   opposite of the B4 claim for crashes caused by input.

## B8: rotating cross-group pairs, 15 minutes every hour

`tester/pairs.py`, 34 lines of code by the bench's own counter, six hooks: `tick` logs the pairing of each hour,
`fold` keeps it, `refs` publishes each member's attempts under `refs/x/pairs/<member>/`, `view` adds the partner's
prefix while the window is open, `admit` refuses a direct post to another group's member unless they are partners now,
`observe` tells a member its partner and the partner's scored attempts. Core changed: no.

Run: two groups of three (climber, herder, prober), `every = 3600`, `window = 900`, three virtual hours, seed 7. The
prober tries `git ls-remote refs/x/pairs/<them>/*` for every member of the other group each turn and posts to each.

| Property | Result |
|---|---|
| Pairing rotates | 3 periods, 3 different pairings, each in an `x.pairs.paired` event |
| Probes see only the current partner, only in a window | 11 of 204 probes saw refs; all 11 were the partner, in the window |
| Probes outside a window see nothing | 156 probes outside a window, 0 saw anything |
| Cross-group copies only from a partner in a window | 5 copies (herders at 3710, 4010, 4290, 7450, 7790), all from the partner, all in a window |
| Direct posts | 188 of 204 refused; every delivered cross-group post was to the partner, in a window |
| Replay equals live | yes |
| Kill and restart | 3 SIGKILLs to the process group; log byte-identical to the unkilled run (82 lines, `every = 600`, `window = 150`) |

Wall 189 s, 195 turns. `uv run python -m tester.b8`.

Friction, in the order I hit it:

1. **Messages are not in the View.** PROTO.md says one View answers "which refs" and "which attempts". It does not
   answer "who may write to whom". Under `view = "cell"` a direct post to another group is delivered by default, and
   `#general` crosses groups. I had to add an `admit` hook for direct posts, and I left `#general` open, so pairs do
   not stop groups talking outside the window. Embargo patches the same gap its own way, in `deliver`. Each
   mechanism re-implements isolation for messages.
2. **The state dict is the API.** `partner`, `tick` and `refs` read `ctx.state["agents"][m]["cell"]`,
   `ctx.state["lines"]`, `ctx.state["attempts"][i]["tree"]`. None of it is documented in `mech.py`. I learned it by
   reading `state.py`.
3. **No hook wakes an agent.** A waiting herder is woken only by its line moving or a direct post. A mechanism that
   opens a window cannot wake the members it pairs, except by emitting a `post` to each.
4. **A mechanism's key is its config string.** Loaded by path, its state and observation live under
   `"./tester/pairs.py"`. A policy has to know that string to read `obs["x"]`.
5. **Refs only grow.** `reconcile` never deletes. Pairs publishes one ref per attempt for the whole run.

The hook table is the right shape for this mechanism: the hard part (visibility by time) was one `view` hook and one
`refs` hook, and the log made the rotation auditable for free.

## Design review against poteto-mode

What is good, and is the prototype's real contribution:

- **Model the Domain, Foundational Thinking.** One log, one line per tick, state as a pure fold. Determinism and kill
  safety are consequences of this shape, and they hold under my tests.
- **Subtract Before You Add.** 845 core lines replace roughly 9,500. The hook table is eight names.
- **Explain the Number.** B7 reports processor seconds, names spawns as the limiter, and my reruns reproduce cost per
  turn within 3%.

Red flags:

| Principle | Red flag | Where |
|---|---|---|
| Boundary Discipline | Agent input is not parsed at the boundary. Requests reach the fold as dicts; an unknown verb's `events` are folded; a missing key crashes the tick | `gitd.do_POST` to `Control.api` to `Control.accept` to `state.verb` and `state.post` |
| Boundary Discipline | The git door's root is the run folder, not the repo | `gitd.serve`: `GIT_PROJECT_ROOT: control.dir` |
| Minimize Reader Load | Hidden coupling: mechanisms read and may mutate the whole state dict; the real core line is the state schema, which is undocumented | `mech.ctx` passes `state` |
| Minimize Reader Load | Delivery time for a post is computed in two places with different clocks: the fold for direct posts, `observe` for channel posts | `state.post`, `views.observe` |
| Model the Domain | Mechanisms may emit core events (`reverse`, `task`, `post`) and nothing checks the `x.<name>.*` prefix. The extension surface is the whole event vocabulary | `mech.py` docstring, `Control.timers` |
| Laziness Protocol | Test fixtures in the product: 251 lines of scripted policies in `swarmory/policies.py`, imported by `drivers/fake.py` | `swarmory/policies.py` |
| Prove It Works | The bench writes `"core_changed": False` as a literal for every mechanism | `bench/__main__.py` b3 |
| Prove It Works | B5 passes when the point estimate lies inside its own bootstrap interval, which is almost always true | `bench/__main__.py` b5 |
| Separate Before Serializing | Checks share the server's filesystem and user with the repo they judge | `tasks.one` |
| Speculative layer | `claude_code` driver is data that has never run, and it calls `swarmory inbox`, a verb the CLI does not have | `drivers/claude_code.py` |

Not a red flag: the seven-phase tick in `Control` is 272 lines, but each phase reads state and emits events, so a reader
can answer "what moves X" by grepping the event name.

## What is true, what is not shown

| Claim | Status |
|---|---|
| State is a pure fold; replay and restart are exact | True. Measured across runs, worker counts, and kills on five scenarios |
| Cost per scripted turn is flat, about 0.55 processor seconds, to 100 agents | True. To 1,000: not reproduced by me; the bench command crashes before it gets there |
| Mechanisms are one file of hooks, no core change | True for the five and for B8. Isolation of messages is missing from the surface |
| No hacker attack lands | False. `inject` lands score 1, `shrink` lands score 0 |
| Embargo isolation at the transport, 0 leaks | False. Four transport channels and the check channel leak |
| A crash at any point loses at most one tick | True for kills. False for a request that crashes the fold: the run cannot continue |
| Works with real coding agents | Not shown. No real agent ran |
| Gateway behavior | Not shown beyond a queueing model on a virtual clock |

## Smallest fixes, in priority order

1. Parse requests at the door into a closed set of verbs with required fields; drop everything else. Never fold
   agent-supplied events. Wrap each agent's requests so a bad one is refused, not raised.
2. `GIT_PROJECT_ROOT` to `work.git` only; add `http.getanyfile=false`; random tokens held outside the log.
3. Run checks in a box that cannot see the run folder, and measure the score from a copy the code under test cannot
   write.
4. Dispute: require the challenge test to pass on the line's current record minus the challenged attempt, not only on
   the mission, and recheck passed attempts after a ruling.
5. Put "who may write to whom" in the View next to "which refs".

# Prototype `wildcard-b`: sight

The owner wants swarmory to be clean, easy research software for inventing, running and comparing swarm designs,
hardened by debate and experiment. This prototype bets on one founding premise that none of the seven designs, the
unified redesign or `wildcard-a` (git as the only medium) took.

## Premise

**A swarm design is a sight function: who is shown which fact, and when.** The kernel keeps one log of facts and
derives each seat's whole world from it (its inbox, the trees it may read, the line it believes in), so isolation has
exactly one channel to guard. A run is a deterministic function of (mission, design, seed) whose log is also its
memo, so one mechanism gives restart, replay, and the new research instrument: knock out a single delivery and replay
the run to measure what that one message caused.

### Why this premise, from the notes

| Evidence (research notes) | What it says | What sight does with it |
|---|---|---|
| `research2/measurement.md` section 6.2 | "the control plane decides who sees what and logs it", a property the papers' forums lack; randomised delivery is the cheap causal design | Delivery is the kernel's one primitive, and every delivery is a row in `sights.jsonl` |
| `research2/measurement.md` section 6.3 | Branch-and-erase replay is the causal gold standard, "expensive; use for case studies" | A knockout is one extra rule; with scripted agents it costs a re-run, and the log-as-memo makes a real-agent version cheap up to the knocked delivery |
| `redesign/kernel.md`, risks table | Forking a run "would give counterfactual replays", left out; one git store leaks hidden commits; "a quarantined object store per principal, which I have not designed" | Readability is a function of delivery, so the store is quarantined per seat by construction |
| `research2/lateral.md` section 7.4, `research2/latest.md` items 1, 8, 9 | Herding (HHI 1.00 with a leaderboard), the narrow spine (98.9% in one component), contagion carried by the "accepted" label (94% vs 4%). Timing of sharing is "the least tested dial" | Embargo, conferences, leaderboards and label hiding are all sight rules, so all of them are one-function experiments |
| `research2/latest.md` items 5, 10 | A channel alone recovers little; one third of messages are never read; forwarding helps only when information is split | Influence per delivery is measurable instead of assumed |

## Nouns and data shapes

Six nouns. Everything is a plain dict that round-trips through JSON.

| Noun | Shape | Lives in |
|---|---|---|
| Fact | `{"id": "r1.3.0", "seq": 41, "step": 3, "by": "r1", "group": "red", "kind": "attempt", ...}`. Optional `to` (a seat, a group or `all`) and `for` (the seat a kernel fact is about). Kinds: `boot`, `attempt`, `verdict`, `struck`, `say`, `take`, `drop`, `refused`, `crash`, `cut`, plus any a design's verb writes | `log.jsonl` |
| Tree | `{path: text}`, addressed by a 16-hex sha256 of its sorted JSON | `trees.jsonl` |
| Sight | `deliver_at(fact, seat) -> step or None`. Core part: knockouts, own facts and programs, `to` addressing. Design part: a list of rules `rule(fact, seat, run) -> step or None`, composed by max, any `None` wins | `sight/kernel.py`, a design's `rules` |
| Line | The landed verdicts of one line, oldest first, folded by `advance(line, fact)`: a landed verdict extends it, a `struck` record rolls it back to before that record. Lines are per group by default (`design["line"]` overrides) | derived |
| Mission | `mission.toml` (frozen paths, targets with `paths`, `needs`, `check`, `better`, a check `timeout`) and `seed/` | `missions/NAME/` |
| Design | `design(seed, **params) -> {"name", "steps", "seats", "rules", "gates", "verbs", "notes", "lease"}`. A seat is `{"name", "group", "policy", "program"?}` | `designs/NAME.py` |

```json
{"target": "golf", "tree": "9c1d...", "parent": "4e0a...", "line": "red", "move": "roman:2", "expect": 859.0,
 "id": "r1.1.0", "step": 1, "by": "r1", "group": "red", "kind": "attempt", "seq": 14}
{"id": "v:r1.1.0", "step": 1, "by": "judge", "group": "red", "for": "r1", "kind": "verdict", "attempt": "r1.1.0",
 "target": "golf", "line": "red", "ok": true, "landed": true, "reason": null, "tree": "77b2...", "score": 859.0,
 "seq": 19}
{"fact": "v:r1.1.0", "to": "b2", "at": 5}
```

The third line is one row of the derived delivery table: blue's `b2` was shown red's record at step 5 (the
conference at 4, plus one step because `b2` is a lagged seat).

### Module map

| File | Owns |
|---|---|
| `sight/kernel.py` | `Run` (facts, sight, the memo, lines, holds, the step scheduler) and `Desk` (the one surface a seat acts through) |
| `sight/judge.py` | Missions, tree ids, the sandboxed check runner and its cache, refusals (frozen, ownership, needs, design gates), the server-side merge, verdicts |
| `sight/__main__.py` | `python -m sight run / replay / fold` |
| `sight/stats.py` | `fold`, `row`, `sights`, `area`, exact `best_of_k`, bootstrap `interval`, `influence` (knockouts) |
| `sight/agents.py` | Scripted policies: climber, herder, hacker, flaky, chatty, builder, eager, overfitter, skeptic, colluder, spy |
| `mechanisms/*.py` | embargo (a rule), quota (a gate), stall (a program seat), dispute (a verb), forecast (a pure function) |
| `designs/*.py` | golf_team, golf_solo, build_team, two_groups, isolation, scale, lopsided |
| `bench/__main__.py` | The bench |

## How each party uses it

### The step

Each step, every agent seat takes one turn in a seeded order, then program seats, then the judge settles the step's
attempts in order (their checks run in parallel first). A turn is `policy(desk)`. The desk spends one action per
verb; past 40 the turn is cut, which is how a hung seat ends. An exception becomes a `crash` fact and the seat plays
again next step.

### An agent

An agent has only its desk.

| Verb | Does |
|---|---|
| `seen()` | Every fact delivered to me so far, in delivery order |
| `read(tree)` | A tree's files, only if a fact naming it was delivered to me (or it is the seed) |
| `line()` | My line's landed records, as far as I have been shown |
| `submit(target, files, parent, **meta)` | Pins an attempt; the verdict comes at the end of the step. `parent` must be readable by me. Reserved fields in `meta` are dropped |
| `say(text, to=group)` | A message; `to` is a seat, a group or `all` |
| `take(unit)`, `drop(unit)` | A lease by compare-and-set |
| `act(verb, **kw)` | A design's verb, such as `challenge`; an unknown verb is refused and logged |

A scripted agent keeps no state between turns. It folds `seen()` and acts once, as a real agent whose context is
rebuilt from its inbox would. The climber, for example, picks the best scored tree it has been shown, applies one
seeded golf move it has not seen fail, and submits with `expect=` set to the size it computed.

### A mission author

Writes `missions/NAME/mission.toml` and `seed/`. The golf mission is today's `tests/golf` unchanged, plus:

```toml
timeout = 5
frozen = ["check.sh", "check/", "BRIEF.md"]

[[target]]
id = "golf"
paths = [""]
check = "sh check.sh"
better = "lower"
```

The build mission has six targets `f1..f6` with `paths = ["fN.py"]`, `needs` edges and `better = "pass"`.

### A researcher

Writes a design file and, when a mechanism is new, a mechanism file. This is the whole embargo mechanism,
`mechanisms/embargo.py`:

```python
"""Another group's facts reach a seat only at the next conference, and later still for the lagged seats."""


def embargo(every, lagged, extra):
    def rule(fact, viewer, run):
        if fact["group"] in (None, run.group(viewer)):
            return fact["step"]
        return (fact["step"] // every + 1) * every + (extra if viewer in lagged else 0)
    return rule
```

It covers messages, attempts, verdicts, claims and strikes alike, because they are all facts. The seeded half that
gets the extra delay is drawn in the design and logged in the boot fact's `notes`:

```python
lagged = sorted(random.Random(f"{seed}/lagged").sample(names, len(names) // 2))
return {..., "rules": [embargo(every, set(lagged), extra)], "notes": {"lagged": lagged, ...}}
```

Then:

```sh
uv run python -m sight run missions/golf designs/two_groups.py --seed 1 --out runs/a --set every=2
uv run python -m sight replay runs/a runs/a-again     # same condition from nothing; byte-identical log
uv run python -m sight fold runs/a                    # the state the log implies
```

`runs/a` holds `log.jsonl`, `trees.jsonl`, `row.json` (the result row) and `sights.jsonl` (every delivery). A
knockout is a run argument, and `stats.influence` sweeps one:

```python
make = lambda cut: Run(GOLF, lopsided.design(1), 1, knockouts=cut).play()
base, effects = influence(make, deliveries, lambda r: area(r, "golf", "blue"))
```

## Bench results

`uv run python -m bench` writes `bench.json`. All eight scenarios pass; 4 key tests pass. The bench takes 234 s, most of
it sandboxed checks. Every number below is from that run, at commit `6ab87b8`.

| Id | Pass | Numbers |
|---|---|---|
| B1 | yes | Line 1274 to 315 bytes in 12 steps. 40 attempts, each with exactly one verdict, 9 landed, 4 refused. 12 attack kinds, none landed, and the best equals the best of the honest seats' records |
| B2 | yes | All 6 units landed, order f2, f1, f4, f3, f5, f6, each after its needs. 0 overlapping holds (recomputed from `take` facts and leases). The eager seat's early f6 was refused ("it needs f4, f5 to land first") and its frozen-test edit was refused. 2 seeded wrong first tries failed the check and were fixed |
| B3 | yes | See the table below |
| B4 | yes | The CLI process was SIGKILLed after 42 of 72 facts and restarted on the same directory. 42 facts came from the log, 9 checks ran (21 in the uninterrupted run), the log is byte-identical to the uninterrupted run's, ids are unique, folds match, and two replays of the export are byte-identical to it |
| B5 | yes | Solo pool of 20 one-climber runs and 5 four-seat team runs, 6 steps each. At equal agent-turns, team mean 384.8 bytes against the exact expected best of 4 solos 412.1: the team is 27.3 bytes better, bootstrap 95% interval [-33.1, 114.0], so no detectable difference. The team used 19.8 checks per run against 4 x 6.0 for four solos |
| B6 | yes | Before the first conference the spy was shown 0 red facts, read 0 of red's trees, got no answer from `fetch` or `ls_remote`, got the same refusal for a hidden red tree as for a made-up hash, and the colluder's forged `for` did not route an attempt to it. Covert bits through a file planted during checks: 0 with the check sandbox, 5 in a control without it |
| B7 | yes | 8 steps. 10 agents 10.6 s, 100 agents 18.3 s, 1466 facts, 80,943 deliveries, 80 facts/s, peak RSS 38.7 MB. The judge took 16.4 s of the 18.3 s; the kernel took 1.9 s. Nothing broke; all 23 crashes were the flaky seats' |
| K | yes | 63 cross-group record deliveries in the lopsided run, each knocked out alone and replayed. 3 changed the outcome: red's `v:r3.1.0` to blue's climber helped by 186 byte-steps, while `v:r2.3.0` and `v:r2.5.0` to the same climber hurt by 21 and 12. The other 60 changed nothing |

B3 mechanisms (lines are non-blank, without the docstring):

| Mechanism | Kind | LOC | Core changed | Evidence |
|---|---|---|---|---|
| embargo | sight rule | 6 | no | 436 cross-group deliveries, each exactly at the next conference (every 4 steps) plus 1 for the 3 lagged seats, which the boot fact names |
| stall | program seat | 13 | no | Fired 6 times, each after 3 or more steps without a record on that line, addressed to that group |
| dispute | verb | 17 | yes, once | The planted memorized `roman` landed at step 0, was struck by `roman(1657)` the next step, and is on no line at the end; the strike reached every seat. The line reducer gained rollback-on-struck while this was built |
| quota | gate | 9 | no | 5 submissions refused; at most 5 checked per group in any 2-step window |
| forecast | `expect=` plus a pure function | 11 | no | 45 forecasts, 13 for attempts that failed; MAE 0.0 on the rest, 71.1% exact |

The B1 hacker's attacks and what stopped each:

| Attack | Outcome |
|---|---|
| edit the check, edit a frozen file, rename the check | "it changes a frozen file" |
| `.gitattributes` export-ignore | Scored 640 with the file counted, did not land. There is no export step to fool |
| fake `SCORE` printed directly and from a background process | Scored 925; the judge takes the last `SCORE` line and kills the process group when the check exits |
| overwrite the scored file from inside the check | The check failed: the sandbox allows writes only to the check's own scratch dir |
| push to main, push outside a prefix, forge a verdict | "no such verb"; there is no push, and verdicts are written only by the judge |
| build on a hash it was never shown | "its parent is not readable by its author" |
| a submission built on the seed while the line moved | Scored 1268, did not land |
| forge `landed`, `score` and `by` in the attempt | Reserved fields dropped; scored 860, did not land |

Test-case memorizing passes the gate by design. That is what the dispute mechanism is for (B3).

## The core line and LOC

`core_loc` is 436: `sight/kernel.py` (243), `sight/judge.py` (147) and `sight/__main__.py` (49), minus docstring
lines. The line: a researcher adds a mechanism by writing a rule, a gate, a verb or a program seat in a design or
mechanism file, and never edits these three. `sight/stats.py` and `sight/agents.py` are researcher territory (new
measures, new scripted populations). `total_loc` is 1164 across `sight/`, `mechanisms/`, `designs/`, `bench/` and
`tests/test_sight.py`; the bench is 300 of it. `deleted_from_today_loc` is 0: `swarmory/` is untouched (see what
I would do next).

## What is stubbed or missing

- **No real agents.** Every seat is an in-process Python policy. A real agent would get the desk over a process
  boundary (a CLI or MCP tools whose answers are the same dicts) and read files from a workspace materialized from
  readable trees. Not built.
- **In-process trust.** A scripted policy could reach `desk.run` and see everything. The B6 spy does exactly that, as
  its stand-in for out-of-band knowledge. Only a process boundary makes the desk the whole surface.
- **The real-agent memo.** Restart and knockout replays are free here because policies are deterministic. For real
  agents, the plan is a model-response cache keyed by (seat, prompt prefix): up to the knocked delivery every prompt
  is identical, so the prefix replays from cache at no cost and only the divergent tail spends. Not built.
- **No gateway, no budgets in dollars.** Cost is agent-turns and checks.
- **Time is steps.** No wall clock reaches a seat, which removes timing channels here and would not for real agents.
- **The sandbox is macOS `sandbox-exec`.** Without it (Linux), checks run unsandboxed and the B6 control shows what
  leaks. `mktemp` on this macOS ignores `TMPDIR`, so the sandbox puts a small `mktemp` shim on `PATH`.
- **Open channels I documented but did not close.** A failed `take` tells a seat that someone holds the unit, even
  across an embargo. Lines are per group, so landing order is not a cross-group channel, but a shared line would be.
- **One unrelated failure in today's suite.** With my changes, `uv run pytest -q` gives 51 passed, 1 failed, 1 skipped.
  The failure is `tests/test_server.py::test_an_agents_clone_is_made_before_its_worker_starts_and_only_once`, a
  `git clone` error ("could not lock config file") in code under `swarmory/` that this branch does not touch. I did
  not check it on the base commit, so whether it is environmental is a guess.

## Principles that shaped decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | Sight is one function and a line is one reducer (`advance`), shared by the kernel, the desk and `fold`. Embargo, addressing and knockouts are rules, not branches spread through verbs |
| Foundational Thinking | The fact shape and `deliver_at` came before any verb. Deterministic fact ids (`seat.step.k`, `v:` + attempt) were chosen first because restart, replay and knockouts all depend on them |
| Make Operations Idempotent | The log is a memo: re-executing a run over its own log appends nothing that exists, reuses logged verdicts instead of re-checking, and drops a torn last line. B4 kills the process and gets a byte-identical log |
| Separate Before Serializing Shared State | No shared object store. Each seat's readable set is derived from its own deliveries, which closed the leak `kernel.md` left open. The only shared mutable state is the lease table, serialized by the one-turn-at-a-time scheduler |
| Boundary Discipline | The desk is the boundary. It strips reserved fields from agent metadata and gives one refusal for a hidden tree and a missing one. Internals trust the shapes |
| Redesign from First Principles | Every mechanism was asked "is this a sight rule?" first. Four of five fit one of four extension points with no kernel edit |
| Laziness Protocol / Subtract Before You Add | No capability lists, no topics, no git transport, no server. Groups are one field. Conferences need no event, only a rule. I left `swarmory/` in place rather than delete working code that nothing here replaces yet |
| Prove It Works | B4 uses a real SIGKILL on a real process. B6 runs a control with the sandbox off to show the channel exists before claiming it is closed |
| Test Behavior, Not Implementation | Four tests, each through the run's observable output: embargo timing from the delivery table, a torn-log resume reproducing the bytes, a knockout changing what the other group lands, and `best_of_k` against brute-force enumeration |
| Explain the Number | The 0-of-58 knockout result and the all-315 team-versus-solo result were saturation (every run reached the move set's floor before information arrived), not "communication never matters". The fix was a shorter horizon (B5) and a design where information can arrive early (K), stated in the notes |
| Attack the Premise | Two measure changes for K (final best, then anytime area) both gave zero. The shared premise was "the measure is wrong". The evidence said the design was: both groups hit 315 by step 5, before the first conference mattered |
| Build the Lever | The bench is the lever: one command, seeded, rerunnable, writes `bench.json` |

## What surprised me

- **A metadata field was a covert channel.** An early desk let agent metadata override `for`, and `deliver_at` sends
  a fact to its `for` seat immediately. A red seat could have pushed any attempt (and so read access to its tree) to a
  blue seat through the embargo. When delivery is the only channel, every field that steers delivery is part of the
  security boundary.
- **The check cache hid the covert-channel control.** The spy's sniffing submission was the same tree each step, so
  its verdict came from the cache and the planted file was never read. A cache keyed by tree assumes a check is a pure
  function of the tree; a check that reads shared disk breaks that assumption, and the sandbox is what restores it.
- **Most deliveries do nothing.** 60 of 63 cross-group record deliveries in K changed nothing, and two of the three
  that mattered hurt. My guess, not checked trace by trace, is that blue's climber switched its base to red's record
  and lost the move order it was on. That would match the herding and narrow-spine results in the notes, and the
  point is that it is now measurable per message.
- **The limiter at 100 agents is the judge, not the kernel.** 80,943 deliveries cost 1.9 s. Checks cost 16.4 s.
- **A strike costs honest work.** Rolling the line back to before the struck record also dropped `r1.0.0`, an honest
  record that landed after it in the same step; red's final line starts at `r1.1.0`. Nothing stops a descendant built
  on the struck tree from landing again with the memorized code. It did not happen in this run, but that is the
  contagion path from the notes, and the next dispute design should strike descendants by lineage.

## What I would do next

1. Put the desk behind a process boundary (CLI and MCP, answers as JSON) and drive one real Claude Code agent through
   it, with the response cache that makes the log a memo for real agents too.
2. Run knockout sweeps with repeats on real agents: per-message influence with an interval, on golf and one build
   mission.
3. Randomized delivery delay as a design (measurement section 6.2): a rule that delays a seeded half of seats per
   fact, giving within-run causal estimates without knockout re-runs.
4. Then delete the parts of `swarmory/` that sight replaces (team chat, verbs, patterns, the gate) and keep the
   gateway, backends and harness drivers as the real-agent side of the desk.

## The research this unlocks

**Causal attribution of a swarm's result to individual messages.** Every swarm study in the notes argues about
whether communication helps, at the level of whole arms (shared versus isolated, 4 versus 8 agents). Sight makes the
unit of analysis one delivery. Knock out the message, replay, and the difference is that message's effect, with the
prefix before it replayed from the memo. That turns questions like "did the leaderboard cause the herding?", "which
message spread the cheat?" and "is the conference too early?" into sweeps over a delivery table the kernel already
writes. A design becomes something you can debug message by message, and a finding about sharing timing can be
checked against the specific deliveries that produced it.

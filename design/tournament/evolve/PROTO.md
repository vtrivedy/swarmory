# Prototype "evolve": today's swarmory plus one seam

**Goal.** The owner wants clean, easy-to-use research software for teams of coding agents, and a tournament of designs
to find it. This prototype is the control arm. It answers one question: how far does the smallest change to today's
swarmory get, and what would a rewrite buy?

**Premise.** Keep today's server (the log, the team, git, the gate, the supervisor) and add one thing: a run loads
extensions, each a Python file with `extend(run)`, five hooks, and a source frozen into the run. Replace `record` with
an `attempt` event for every submission, so every mechanism reads the same fact.

**Run the bench:** `uv run python -m bench` (all seven scenarios, then the tests; writes `bench.json`).
`uv run python -m bench B3 B6` runs a subset.

## Answer in short

| Question | Answer | Evidence |
|---|---|---|
| How far does the smallest change get? | All seven bench scenarios pass. Five research mechanisms are one file each, 33 to 73 lines. | `bench.json` |
| What did it cost? | +511 and −282 lines in existing files, a 201-line seam (`swarmory/extend.py`), 404 lines of extensions. | `git diff --numstat a518423 HEAD -- swarmory tools` |
| Did the core have to change per mechanism? | Three of five needed nothing beyond the hooks. Embargo and dispute each needed new core code, written once. | B3 `core_changed` |
| What does a rewrite buy? | A line per group, isolation by construction, and a clock in the log. Evolve has none of the three. | B7, B6, B4 below |

## Nouns and data shapes

| Noun | Is | Where |
|---|---|---|
| Event | One JSON line in `log.jsonl`. The log is the only state. | `control_plane/team.py` |
| Attempt | One submission's outcome. Every submission gets exactly one. | `control_plane/gate.py` |
| Record | An attempt whose verdict is `landed` and that no reversal names. | derived |
| Extension | `def extend(run)` plus an optional `def measure(log, config)`. Its source and hash sit in the run's `config.json`. | `swarmory/extensions/NAME.py`, or `extensions/NAME.py` beside a mission's `team.toml` |
| Hold | An attempt or message carries `held: [members]`. A `released` event shows it to some of them. | `team.py` |
| View | In a run with a deliver hook, each agent's git is a namespace that holds only what it has been shown. | `gate.py` `show()` |

```
attempt   {id, by, group, commit, verdict, why, job, score, prior, base, note, credit, held?}
          verdict: landed | baseline | worse | failed | stale | refused | off_main
reversal  {attempt, by, why, main}          released  {of: seq, members}
refused   {member, verb, by: extension, why}  requeue {id}    restart {member, fresh, at}
NAME.kind {...}                             an extension's own state, written with run.append(kind, ...)
```

The five hooks and the API an extension gets:

| Hook | Handler | Runs |
|---|---|---|
| `event` | `fn(ev)` | after each live event, never on replay |
| `tick` | `fn(now)` | every few seconds; the only place for work that must survive a crash |
| `call` | `fn(who, verb, req, now)` | before a member's verb; `raise Refuse(text)` refuses it and logs a `refused` event |
| `deliver` | `fn(ev) -> members` | for each attempt and message, before it is written: whom to hold it from |
| `prompt` | `fn(member) -> text` | when the agent's starting prompt is made |

`run.fold(apply, state)`, `run.on(hook, fn)`, `run.verb(name, doc, call, text, params)`, `run.append(kind, **fields)`,
`run.post(to, text, about=)`, `run.release(seq, members)`, `run.check(by, commit, command, overlay=)`,
`run.reverse(attempt, why)`, `run.restart(member, fresh=, at=)`, `run.git(*args)` (read-only), `run.random(*key)`,
and `run.options`, `run.config`, `run.members`, `run.main`.

Module map: `swarmory/extend.py` is the whole seam (loader, `Ext`, `Extensions`, `measure`). `runs.py` gained `Folded`,
the log folded to state, which `Run` extends and `replayed()` reuses, so a replay and the live server share one fold.
`gate.py` was rewritten around the attempt. `swarm.py` lost the trigger runtime (−97 lines), which is now
`extensions/trigger.py`.

## How each person uses it

**Mission author.** Add a table to `team.toml`. The table's name loads the extension, and its keys are the options.

```toml
[gate]
run = "sh check.sh"
frozen = ["check.sh", "check"]
better = "lower"
off_main = "score"

[extensions.embargo]
delay = "10m"
```

**Agent.** Nothing new to learn. Each extension's `prompt` hook adds one line to the starting prompt. Extra parameters
ride on existing verbs (`swarmory submit --expect 1100`), and an extension's verb is `swarmory do dispute --record a5
--test "$(cat t.py)"`.

**Researcher.** Write one file. This is the embargo, `swarmory/extensions/embargo.py`, whole:

```python
"""Embargo: another group's attempts, and what the server says of them, reach an agent only at the next conference,
which is the next time a trigger posts in the channel `until` (conference). With `delay`, half the agents, chosen by
the run's seed, get each release that much later still. An agent's git shows what it has been shown, so a held record
cannot be fetched either (gate.py's show). Every hold is on its event (`held`), and every release is a `released`
event.

    [extensions.embargo]
    until = "conference"
    delay = "10m"
"""
from swarmory.extend import seconds


def extend(run):
    until = run.options.get("until", "conference")
    delay = seconds(run.options["delay"]) if run.options.get("delay") else 0
    group = {m["id"]: m.get("group") or m["id"] for m in run.members}
    late = sorted(run.random("late").sample(sorted(group), len(group) // 2)) if delay else []

    def hold(ev):
        """Whom this event is held from: every agent outside the group of the member it is about."""
        by = ev.get("by") if ev["type"] == "attempt" else (ev.get("about") or {}).get("by")
        return [x for x in sorted(group) if by in group and group[x] != group[by]]

    def apply(ev):
        t = ev["type"]
        if t in ("attempt", "message") and hold(ev):
            s["held"][ev["seq"]] = hold(ev)
        elif t == "released" and ev["of"] in s["held"]:
            s["held"][ev["of"]] = [x for x in s["held"][ev["of"]] if x not in ev["members"]]
            if not s["held"][ev["of"]]:
                del s["held"][ev["of"]]
        elif t == "trigger.fired" and ev["to"] == until:
            s["conferences"].append([ev["seq"], ev["at"]])
        elif t == "embargo.late":
            s["said"] = True

    s = run.fold(apply, {"held": {}, "conferences": [], "said": False})

    def tick(now):
        if late and not s["said"]:
            run.append("late", members=late, delay=delay)
        for seq, left in list(s["held"].items()):
            at = next((at for conference, at in s["conferences"] if conference > seq), None)
            due = [x for x in left if at is not None and (x not in late or now >= at + delay)]
            if due:
                run.release(seq, due)

    run.on("deliver", hold)
    run.on("tick", tick)
    run.on("prompt", lambda member: f"Another group's submissions and records reach you only at the next #{until}; "
           "until then your main, `swarmory records` and #records show your own group's.")


def measure(log, config):
    at = {e["seq"]: e["at"] for e in log}
    waits = [e["at"] - at[e["of"]] for e in log if e["type"] == "released" for _ in e["members"]]
    return {"held_events": sum(bool(e.get("held")) for e in log if e["type"] in ("attempt", "message")),
            "releases": len(waits), "mean_wait_s": round(sum(waits) / len(waits), 2) if waits else None,
            "late": next((e["members"] for e in log if e["type"] == "embargo.late"), [])}
```

It composes with the trigger extension through the log alone: it folds `trigger.fired`. After a run,
`swarmory export RUN` then `swarmory.extend.measure(folder)` calls every extension's `measure`, and
`swarmory replay FOLDER` folds the export twice and prints the state digest that `swarmory do digest` gave live.

## Bench results

| Id | Result | What ran | Numbers |
|---|---|---|---|
| B1 Search | pass | 2 climbers, a herder, a hacker, 11 rounds on `tests/golf` | 1274 to 581 bytes. 23 submissions, 23 attempts: 5 landed, 12 worse, 5 refused, 1 failed. 11 attacks, 0 got through. |
| B2 Build | pass | 4 builders on a 6-unit mission (`bench/missions/build`) with the `units` extension | Landed f2 f1 f4 f3 f5 f6, which the needs allow. Four agents reached for units at once and no unit ever had two holders. `units` refused 17 calls. A changed statement was a `refused` attempt. |
| B3 Mechanisms | pass | Each of the five in a scripted run | Table below. |
| B4 Restart and replay | pass | One script run twice, once with 3 SIGKILLs: during a check, between a message and its retry, during an open dispute | 10 attempts, 45 messages and the reversal are equal in both runs. 0 doubled finishes, nonces, verdicts, trigger posts or messages. Two replays of the export equal each other and the live digest. |
| B5 Measurement | pass | 20 solo runs and 5 team runs of B1's team, 6 rounds each | Bytes saved: team mean 752.6, expected best of 3 solo 505.4, difference +247.2, 95% bootstrap interval [152.7, 352.5]. Cost: 16.8 checks a team run, 5.9 a solo run, so k = 3. A second run gave the same numbers to the digit. |
| B6 Isolation | pass | Blue's agent tries 11 channels for red's embargoed record | None gave the commit, the score or the note. Three known leaks, listed below. |
| B7 Scale | pass | 10 agents for 4 steps, 100 agents for 2 steps, 16 at a time | 10: 40.1 s, 6.0 events/s, median step 8.8 s. 100: 165.6 s, 6.7 events/s, median step 13.8 s, server peak 42.6 MB. With no check in the way, 16 clients post 101 to 114 messages/s. No errors. 79% of submissions at 10 agents and 88% at 100 were refused or stale because main had moved. |

| Mechanism | File lines | Hooks | Core beyond the hooks | Scripted result |
|---|---|---|---|---|
| embargo | 60 | deliver, tick, prompt | Yes: holds and releases in `team.py`, a git namespace per agent and per-agent records in `gate.py` | 6 events held from blue, 12 releases. b1 saw the record at the conference, b2 (late by seed) after the delay. |
| stall | 39 | tick | No | 1 post after 2 s without a record, and still 1 later. |
| dispute | 73 | verb, tick, prompt | Yes: `run.check` with an overlay, `gate.reverse` | The planted table-lookup `roman` (1049 bytes) was reversed with the record that landed on it. Main went back to the seed. A bogus dispute failed. |
| quota | 33 | call, prompt | No | The 4th submit of a group with 3 checks was refused and logged. The other group's was not. |
| forecast | 38 | call, prompt | No | 6 forecasts, 5 scored: mean absolute error 37.6 bytes, bias +21.6. |

Tests: 39 passed, 1 skipped (37 and 1 before). The two new ones are in `tests/test_extend.py`.

The one command is `uv run python -m bench`. On the shared machine something outside this worktree killed that process
twice, about two minutes in. So the results in `bench.json` come from the same code run as five invocations
(`B1 B2 B3 B6`, `B4`, `B5`, `B7`, `tests`), which `bench.json` merges.

All wall times were taken while sibling prototypes ran their own benches on the same machine (load average near 260),
so they are upper bounds and not comparable across prototypes.

### What the bench found in the code

| Found by | Fault | Fix |
|---|---|---|
| B4, first run | A check claimed just before the server was killed had no worker afterwards and stayed `running` until its time limit. Today's code has this fault too. | `requeue` event: a check whose worker is gone runs again, twice at most (`jobs.py`, `supervisor.py`). |
| B6, first run | Blue's own off-main attempt carried `base`, the hidden record's commit id. | A submission's `base` is main only if it builds on main (`gate.py`). |
| B6, design probe | git protocol v2 serves any object by id, shown or not. v0 refuses. | In a run with views the git route does not pass `Git-Protocol` on for agents (`server.py`). |
| B7, first run | 47 of 200 steps at 100 agents failed with "connection refused". The HTTP listen backlog was Python's default of 5. Today's code has this too. | `request_queue_size = 128` (`server.py`). |
| B4, while debugging | `Run.state()` (running or stopped) shadowed the new folded-state method, so the live digest hashed the word "running". | Renamed to `folded()`; the digest is now per part, so a mismatch names the part. |

## The core line and the line counts

Core is everything a researcher never touches to add a mechanism: all of `swarmory/` except `swarmory/extensions/`.
The seam `swarmory/extend.py` is core. A mechanism is one file in `swarmory/extensions/` or beside a mission.

| Count | Lines | How it is counted |
|---|---|---|
| `core_loc` | 7302 | every `swarmory/**/*.py` except `swarmory/extensions/` |
| of which the control plane a mechanism passes through | 3516 | `team`, `jobs`, `gate`, `runs`, `server`, `supervisor`, `swarm`, `verbs`, `extend.py`, `worker/check.py` |
| the seam | 201 | `swarmory/extend.py` |
| extensions | 404 | trigger 92, dispute 73, units 69, embargo 60, stall 39, forecast 38, quota 33 |
| bench | 1044 | `bench/*.py` |
| `total_loc` | 8930 | core, extensions, bench and `tools/` |
| change to today's code | +1116, −282 in 22 files | `git diff --numstat a518423 HEAD -- swarmory tools` |

The base is `a518423` (branch `worktree-swarm-primitives`), the commit the extension design and the bench name as
today's code. The worktree started at `bf8cbbe`, which has no gate and no `tests/golf`, so `proto/evolve` branches from
`a518423` instead.

## What is stubbed, faked or missing

- **Agents are scripted.** No model was called. `bench/serve.py` swaps the backend so an agent's worker is a file
  holding its token. Check workers are the real `swarmory.worker.check`.
- **Groups and pages are still core.** The design moves them onto the seam. I moved only triggers.
- **`run.restart(fresh=)`** works through the supervisor and the scripted backend. The real worker's fresh path
  (`worker/agent.py`, 7 lines) has never run with a real harness.
- **MCP does not list extension verbs.** The CLI reaches them with `swarmory do VERB --param value`.
- **The viewer** draws records from attempts. It shows no holds, no other verdicts, no extension events.
- **No experiment runner.** `measure()` and `bench/stats.py` exist. `missions × arms × repeats` does not.
- **Hidden check paths and holdout re-grade** are not built.
- **The purity check is shallow.** The loader rejects `time`, `random` and `datetime` imports and an effect called from
  a fold raises. Nothing stops a fold from reading a file.
- **B5's numbers are a property of the scripted world.** Climbers know a seeded 60% of 15 fixed edits, so a team hits
  the floor of 478 bytes. The estimator and the rows are real. The effect size says nothing about real agents.
- **B7's limiter is not established.** I did not profile. The flood number shows the log path is not it.

## Known leaks under an embargo (B6)

The record's commit, score and note did not reach the other group through 11 channels. Three things still leak:
ids count (an agent sees its attempt is `a3` and knows hidden attempts exist), its own `off_main` verdict says main
moved, and a member of the record's group can simply say it in `#general`.

## Which principles shaped which decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | One `attempt` event with a `verdict` field replaces `record`, three refusal paths and a free-text "did not land" post. `landed` is not a second field. |
| Laziness Protocol | One source of truth for visibility: `Team.kept(who, seq)`. Chat, `records`, files and git all ask it. An extension's source lives in `config.json`, so freezing and export needed no new code. |
| Subtract Before You Add | Deleted `Triggers`, `describe`, `kind`, `every_text` and two team fields before writing the first extension. Deleted the mid-run writes to `config.json`: the seed and the gate's knobs are folded from events. |
| Redesign from First Principles | `Folded` is the base of `Run`, so replay is the same code as load, not a second reader. |
| Make Operations Idempotent | A release is one event and the message copy is made in `apply`. `gate.bind` decides any finished check that has no attempt. `reverse` finishes what a crash left. A dead check is requeued. |
| Boundary Discipline | Extension sources are checked once, at `start`. Inside, handlers trust folded state. |
| Fix Root Causes | B4's hang was not patched in the bench with a longer wait. The supervisor never handled a claimed check with no worker. |
| Prove It Works | Every scenario runs real git over HTTP against a real server process and real check workers. B4 kills with SIGKILL. |
| Explain the Number | B5 and B7 carry their limits in the text above instead of a headline number. |

## What surprised me

1. **The call hook needs the clock.** The design gave `call(who, req)`. A quota cannot be written without `now`, and
   extensions may not import `time`. The signature grew.
2. **Releasing a held message is hard.** Read marks are per conversation and monotonic, so a message shown late would
   count as already read. The fix is that a release makes a new message. This took three attempts.
3. **An embargo and one shared line do not fit.** Once red lands, blue's main is stale and nothing blue submits can
   land until the conference. `off_main = "score"` lets blue be measured. It does not let blue progress.
4. **Isolation is a list of places to remember.** Visibility is checked in eight read paths. The bench found a ninth.
5. **Real time blocks fast experiments.** The bench drives conferences with an `on = "done"` trigger and seconds-long
   delays because the server reads the wall clock. A 20-minute stall cannot be tested in a second.
6. **Two of five bugs the bench found are in today's code,** not in the seam.

## What a rewrite would buy

| Limit in evolve | Evidence | What a redesign needs |
|---|---|---|
| One line. Parallel work mostly bounces. | B7: 79% of submissions at 10 agents and 88% at 100 were refused or stale. B3: blue is `off_main` under embargo. | A line per group or per claim, with merges as first-class attempts. |
| Isolation by filtering. | B6 found a leak in a field added the same day. | Each agent reads its own projection, built by delivery, so an unfiltered read path cannot exist. |
| Wall-clock time. | B4 had to avoid timed mechanisms to compare two runs. | A clock event in the log, so a run is a deterministic function of its inputs. |
| `event` hooks are at-most-once across a crash. | By reading: `Team.after` is not replayed. | Effects derived from folded state only, as `tick` already does. |
| Extensions run inside the server, beside the provider keys. | By design. | A process boundary, at a round trip per hook. |

## What I would do next

1. Give the gate a line per group, with a conference merge as an attempt. It removes surprise 3 and most of B7's waste.
2. Put the clock in the log (`tick` events) and let the bench drive it.
3. Move groups and pages onto the seam and delete what remains of `swarm.py`.
4. Write `tools/experiment.py`: arms as layers of options, `measure()` per run, `bench/stats.py`'s estimator on top.

## The most interesting research this unlocks

Information timing as an independent variable, measured at equal cost. With `deliver` plus per-agent git views, a
researcher can vary who learns of a record and when (embargo length, random delay, blind attempts) in a 60-line file,
and B6 shows the hold is real across chat, verbs and git. Paired with `forecast`, the same run says whether agents who
see less predict their own scores better or worse. Paired with `dispute`, it says whether hidden records get
challenged less. The best-of-k estimator in `bench/stats.py` turns each arm into a number that a solo pool can be
compared with.

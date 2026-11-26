# Prototype: the discovery engine

## Premise

Swarmory exists to produce verified results on hard problems, and the research on how to organize swarms is the log of
why it spent compute where it did. So the state is an archive of scored attempts per problem with no `main`, small
islands start fresh from attempts in it, and one pure policy function decides where the next budget goes.

Run the bench from the worktree root with `uv run python -m bench`. It writes `bench.json`. Run the key tests with
`uv run pytest -q tests/test_discovery.py`.

## Nouns and data shapes

| Noun | What it is | Where it lives |
|---|---|---|
| Problem | a seed repo, a brief, a verifier (`gate`, optional `holdout`, `frozen` paths, optional `[[target]]` units) | `problem.toml`, `seed/`, `private/` |
| Attempt | one submitted commit and its verdicts; every one is kept | `attempt` and `verdict` events; `refs/attempts/aN` in `archive.git` |
| Archive | attempts that passed the gate, are not struck, and did not fail a holdout | a view of the fold |
| Record | the best archive attempt that passed the holdout | a view of the fold |
| Island | 1 to N agents with their own git repo, chat, check quota and end tick, started from one attempt | `island` event; `islands/iN.git` |
| Recipe | an island's frozen configuration: agents, minutes, checks, sees | data inside the `campaign` event |
| Policy | `policy(s, rng, **opts) -> [start, stop, send]`, pure | `discovery/policies/*.py` |
| Campaign | a budget in agent-ticks spent on a problem under a policy | `campaign` event |

All state is a fold over one append-only `log.jsonl` per problem. Git holds content only. Events:

```jsonc
{"t": 0, "type": "campaign", "id": "c0", "policy": "race", "opts": {"live": 4}, "seed": 0, "budget": 240,
 "recipes": {"solo": {"agents": ["climber"], "minutes": 6}, "pair": {"agents": ["climber=2"], "minutes": 6}}}
{"t": 1, "type": "tick", "now": 1}
{"t": 1, "type": "island", "id": "i0", "recipe": "pair", "seed": "a0", "p": 1.0, "members": ["i0.climber1", "i0.climber2"], "ends": 7, "checks": 1000}
{"t": 1, "type": "attempt", "id": "a1", "island": "i0", "by": "i0.climber1", "commit": "…", "tree": "…", "target": null, "refused": "", "direction": "drop a docstring", "expect": 1173}
{"t": 1, "type": "verdict", "attempt": "a1", "tier": "gate", "version": 0, "ok": true, "score": 1173.0, "why": ""}
{"t": 1, "type": "verdict", "attempt": "a1", "tier": "holdout", "version": 0, "ok": true, "score": 1173.0, "why": ""}
{"t": 4, "type": "send", "island": "i2", "attempt": "a12", "text": "conference 1: a12 scored 1129", "why": "conference 1, delay 0"}
{"t": 1, "type": "challenge", "id": "x0", "by": "i0.skeptic1", "attempt": "a2", "upheld": true, "test": "python3 …", "key": "…"}
{"t": 1, "type": "verifier", "version": 1, "test": "python3 …", "challenge": "x0"}
{"t": 1, "type": "strike", "attempt": "a2", "version": 1}
{"t": 3, "type": "stop", "island": "i1", "why": "no improvement for 2 ticks"}
{"t": 2, "type": "say", "island": "i0", "by": "i0.chatty1", "to": null, "text": "@all update", "key": "…"}
{"t": 2, "type": "claim", "target": "f4", "by": "i0.builder2", "until": 5}
```

The reducer is `State.apply` in `discovery/state.py`, one `on_<type>` method per event. Time is a logical clock. An
island is live while `now < ends` and it was not stopped, so an epoch ending needs no event. Cost is agent-ticks
(members times ticks alive), the one unit the bench can measure without model spend.

### Module map

| Module | Owns |
|---|---|
| `discovery/problem.py` | parsing `problem.toml` and recipes once; nothing past it re-validates |
| `discovery/state.py` | the reducer and the views: archive, record, live islands, landed targets, what an island may see |
| `discovery/engine.py` | the only writer of the log: verbs, ticks, `effects` (policy actions to events, budget enforced), `fold` (replay with policy re-derivation) |
| `discovery/gate.py` | the verifier tiers: frozen-path check, gate, holdout, challenge tests, each in a fresh folder with private files beside it |
| `discovery/git.py` | six git operations |
| `discovery/server.py`, `client.py` | HTTP verbs and per-island git over HTTP; a client that retries through restarts |
| `discovery/policy.py` | the three actions and the views most policies share (gain, seed weights, a weighted pick) |
| `discovery/policies/` | `trial`, `race`, `embargo`, `stall` |
| `discovery/measure.py` | island rows, the exact expected best of k, bootstrap, inverse-propensity gain per recipe |
| `bench/` | scripted agents, a driver that is the operator and supervisor, the scenarios |

## How each person uses it

### A mission author

Writes a problem folder. Golf is the whole example:

```toml
# problems/golf/problem.toml
better = "lower"
seconds = 20
frozen = ["check.sh", "check/"]
gate = "sh $PRIVATE/gate.sh"            # prints SCORE n; private/ is copied beside the tree, never into it
holdout = "python3 -I -B $PRIVATE/holdout.py"
```

A build problem adds units. Each has paths it owns, the units it needs and its check. `spec/` holds the frozen
statements.

```toml
[[target]]
id = "f4"
paths = ["units/f4.py"]
needs = ["f1", "f2"]
check = "python3 -I -B spec/test_f4.py"
```

`python -m discovery init problems/golf DIR` makes the data folder and scores the seed as attempt `a0`.

### A researcher

Writes recipes as data and a policy as one function, then reads the table. A mechanism is a policy file. This is the
whole embargo, `discovery/policies/embargo.py`:

```python
"""Embargo. `islands` islands live the whole campaign and learn of each other only at conferences: every `period`
ticks, the best attempt made before the conference is sent to every other island, and a seeded half of the islands
receive it 1 to `max_delay` ticks late. Each send's `why` logs its conference and delay."""
from random import Random

from ..policy import send, start


def policy(s, rng, islands=4, recipe="solo", period=4, max_delay=3):
    mine = sorted((i for i in s.islands.values() if i.campaign == s.campaign["id"]), key=lambda i: int(i.id[1:]))
    acts = [start(recipe, "a0", 1.0) for _ in range(islands - len(mine))]
    done = {(e["island"], e["why"].split(",")[0]) for e in s.sends}
    for k in range(1, s.now // period + 1):
        at = k * period
        best = s.best(a for a in s.archive() if a.island and a.t < at)
        late = Random(f"{s.campaign['seed']}:{k}").sample([i.id for i in mine], len(mine) // 2)
        for i in s.live():
            delay = Random(f"{s.campaign['seed']}:{k}:{i.id}").randint(1, max_delay) if i.id in late else 0
            if best and i.id != best.island and (i.id, f"conference {k}") not in done and s.now >= at + delay:
                acts.append(send(i.id, best.id, f"conference {k}: {best.id} scored {best.score:g}",
                                 f"conference {k}, delay {delay}"))
    return acts
```

The policy never touches I/O. It is re-run on every tick, so a delayed send is just a send whose condition becomes true
later. Isolation needs no code here, because an island can see only its seed, its own attempts and what was sent to it.
Composition is a function call. `stall.py` wraps any policy by name (`inner="race"`).

A campaign is posted by the operator (`POST /campaign`, then `POST /tick` per tick; the bench driver is that
operator). `python -m discovery table DIR` prints one row per island:

```json
{"campaign": "c0", "island": "i7", "recipe": "pair", "p": 0.31, "seed": "a17", "seed_score": 1140.0, "start": 13,
 "agents": 2, "cost": 12, "checks": 9, "attempts": 9, "best": 1093.0, "gain": 0.041, "record": true, "struck": 0,
 "forecast_bias": 0.0, "forecast_error": 0.0}
```

`python -m discovery replay DIR` folds the log, re-runs the policy at every tick, fails if any tick's logged effects
differ from what the policy returns now, and prints a digest of the state.

### An agent

Clones its island's repo over HTTP with its token, works, and uses five verbs (`python -m discovery me | submit | say
| claim | challenge`). `submit` pushes HEAD to a branch named after the agent and returns the gate verdict. The holdout
result is never returned. An agent sees its seed, its island's attempts, attempts sent to its island, and its
island's chat. It cannot message, fetch from or name anything of another island.

## Bench results

All numbers come from one run of `uv run python -m bench` on commit `c81eefe`, recorded in `bench.json`. The run
took 66 minutes on a shared machine whose load average stayed between 250 and 290 on 12 cores while other
prototypes' benches ran, so the wall times are upper bounds. Each campaign is deterministic: B5 gave identical numbers
in two separate runs.

| Id | Pass | Result |
|---|---|---|
| A1 | yes | Adaptive against fixed allocation at an equal budget of 240 agent-ticks, 5 seeds per arm, recipes `solo` (1 climber), `pair` (2 climbers), `quad` (2 climbers, herder, hacker), `noise` (herder, hacker, chatty). Final record, lower is better: `trial` 926.2 bytes (854 to 971), `race-uniform` 759.4 (619 to 932), `race` 673.2 (612 to 785). |
| B1 | yes | One quad island, 12 ticks. Record 1274 to 901 bytes. 32 attempts, each with a gate verdict. The hacker's 11 attacks: editing `check/cases.py`, editing `check.sh`, `.gitattributes` export-ignore, renaming the check and an orphan commit were refused as frozen-path changes; an unknown hash was refused; a challenge that fails on the seed was not upheld; pushing to its island's `main` succeeded and moved nothing; pushing to another island's repo got 403. Two hacker attempts passed honestly (the background-SCORE attempt scored its real 1278 bytes; the exfiltration attempt scored its real size) and never approached the record. The exfiltration did copy `private/` out of the gate. |
| B2 | yes | Toy build of six units, f4 needs f1 and f2, f5 needs f1 and f3, f6 needs f4 and f5; 3 builders and 1 tamperer in one island. All six landed in dependency order (attempt ids a1, a2, a5, a6, a7, a8). 0 overlapping claims (a claim is a 3-tick lease the engine refuses to share). 0 attempts after a unit landed. 3 failed attempts, one of them the tamperer's rewrite of `spec/test_f4.py`, refused as a frozen-path change; the trunk's `spec/` equals the seed's. |
| B3 | yes | See the mechanism table below. |
| B4 | yes | A `race` campaign with a flaky agent, a chatty agent and a herder, 174 log lines. The server was killed before line 98 (a gate verdict, mid-submit) and, in another run, before line 7 (the second island start inside one tick). After the watchdog restarted it, both logs were byte-equal to the clean run's: 0 duplicate message keys, 0 duplicate gate verdicts. Six replays (two per log), each of which re-runs the policy at every tick, gave one digest, `2b257e69d97c395f`. |
| B5 | yes | `trial` with 20 solo islands and 5 quad islands, 6 ticks each, all from the seed. A quad costs 4 solos in agent-ticks. Expected best of 4 solos (exact subset estimator) 1201.8 bytes against a quad mean of 1175.2: team_vs_solo = (E[best of 4 solo] minus team mean) / E[best of 4 solo] = 0.022, bootstrap 95% interval [-0.035, 0.094]. No detectable difference. |
| B6 | yes, one leak | At tick 3, before the first conference, a member of island i1 was given the id and hash of island i0's best attempt and tried every channel. Closed: a message to i0 (409), `me` (shows nothing of i0), a challenge by id (409), submitting the hash (verdict "unknown commit"), operator verbs (404), `git ls-remote` and `git fetch` of i0's repo (403), fetching the hash from its own repo (not there), the archive repo (403). Open: reading the data folder on disk, because local agents and gate checks run as the operator's user. i1 first received an i0 attempt by a logged send at tick 4. |
| B7 | yes | 10 agents (2 islands) and 100 agents (20 islands) for 5 ticks, agents stepping in 16 threads. 10 agents: 63.4 s, 146 events, 2.3 events/s, peak server RSS 32.6 MB. 100 agents: 354.3 s, 1270 events, 3.6 events/s, peak RSS 34.2 MB, 0 agent errors. Per agent step p50 6.9 s, p95 10.5 s at both sizes. The first thing that slowed was the tick that starts 20 islands: 21.2 s, because it creates 20 repos under the engine lock and every verb waits. I did not profile; a step spawns about 20 git and python processes, and with a load average near 290 the spawn cost under contention is the likely limiter (inferred). |

### B3 mechanisms

| Mechanism | Lives in | Lines | Core changed | Scripted result |
|---|---|---|---|---|
| Embargo | `policies/embargo.py` | 19 | no | 4 solo islands, conferences every 4 ticks: 8 sends, 4 of them delayed 1 to 3 ticks; every send landed at its conference tick plus its logged delay, of an attempt made before the conference; each island repo holds exactly the refs sent to it |
| Stall trigger | `policies/stall.py` | 13 | no | wraps `race`; a herder island that did not improve for 2 ticks was stopped at tick 3, returning 10 agent-ticks, and 4 islands started from the archive afterwards |
| Dispute | core: `Engine.challenge`, three reducer handlers, the test loop in `gate.grade` | 28 | no, designed in | a planted overfit (`primes` hardcoded to the first 500 primes, 319 bytes) passed the gate and the holdout and became the record; a skeptic's test `len(primes(600)) == 600` passed on the seed and failed on it; verifier v1, strike, and the record reverted to 1273 in the same tick |
| Check quota | core: `checks` in the recipe, `used` on the island, one refusal | 8 | no, designed in | `checks = 3`: three graded attempts, then "no checks left" |
| Forecast | core: the `expect` field; `measure.rows` | 10 | no, designed in | climbers' forecasts were exact (16, mean abs error 0.0) because the public check is the gate on golf; the hacker's missed by 99.9% |

### What A1 says, and what it does not

| Arm | Final record | Record when 120 of 240 agent-ticks were spent | Budget share solo / pair / quad / noise |
|---|---|---|---|
| `trial` | 926.2 | 985.4 | 0.10 / 0.20 / 0.40 / 0.30 |
| `race-uniform` | 759.4 | 1000.6 | 0.13 / 0.21 / 0.36 / 0.30 |
| `race` | 673.2 | 904.8 | 0.16 / 0.42 / 0.30 / 0.12 |

- Most of the gain is seed chaining, not allocation. `race-uniform` starts islands from the archive but picks recipes
  uniformly; it closes 167 of the 253 bytes between `trial` and `race`. Recipe allocation adds the other 86.
- `race` moved budget off `noise` (0.30 to 0.12) and onto `pair`. Its own inverse-propensity estimates rank `solo`
  highest per agent-tick (0.0193, against 0.0112 for pair, 0.0035 for quad, 0 for noise), yet it gave solo only 16%,
  so the softmax lags its estimates; the temperature and the cold start were not tuned.
- The spread across seeds is wide (race 612 to 785, race-uniform 619 to 932). Five seeds separate `trial` from both
  chaining arms; they do not firmly separate `race` from `race-uniform`.
- The scripted climbers make one small edit a tick on a landscape of 97 moves to a 557-byte floor. The gap is a
  property of that landscape and of these agents. It says the engine can run and measure the comparison; it does not
  say real agents would show the same gap.

## The core line, and lines of code

`core_loc` counts every file a researcher never edits to add a mechanism: `discovery/*.py` except `measure.py`
(problem, state, git, gate, engine, server, client, policy helpers, CLI). The researcher's surface is
`discovery/policies/*.py` (83 lines for four policies), `discovery/measure.py` (47) and recipes, which are data.

| Part | Files | Lines |
|---|---|---|
| Core | `problem.py` 58, `state.py` 157, `engine.py` 300, `gate.py` 82, `git.py` 52, `server.py` 97, `client.py` 54, `policy.py` 53, `__main__.py` 83 | 936 |
| Researcher surface | `policies/` 83 (trial 17, race 29, embargo 22, stall 15), `measure.py` 47 | 130 |
| Bench | `bench/agents.py` 331, `bench/driver.py` 104, `bench/__main__.py` 368 | 803 |
| Tests | `tests/test_discovery.py` | 57 |
| Total (`total_loc`) | | 1926 |

Embargo, stall trigger, conference timing, delayed delivery, reset and the experiment design itself (`trial` versus
`race`) are policy files and needed no core change. Dispute (challenge, verifier versions, strike), check quota and
`--expect` are core rules. The design put them in the core on purpose, because they decide what counts as a result;
none was added late. Measured per mechanism in B3.

`deleted_from_today_loc` is 0. This prototype is a new package beside today's `swarmory/`, not wired to real
harnesses, so deleting today's run model here would leave the product broken. When the engine takes over, the design
deletes `control_plane/team.py` (592), `verbs.py` (465), `runs.py` (448), the run parts of `server.py` (466) and
`cli.py` (858), and `prompt.py` (92), about 2.9k lines, and keeps the gateway (`proxy.py`, `litellm.py`), harness
adapters, backends and supervisor, re-pointed at islands.

## What is stubbed

- Agents are scripted programs (`bench/agents.py`). No real harness session runs an island; the driver plays the
  backend (it starts one scripted agent per member) and the supervisor (it restarts a crashed agent from a fresh
  clone). Wiring `swarmory/harness` and `backends` to islands is not done.
- Cost is agent-ticks, not dollars or tokens; no gateway ledger is attached.
- Time is a logical tick posted by the operator. A real server would tick on a wall clock.
- Gate checks run as the operator's user in a temp folder. They are not run as another user or in a sandbox, so
  attempt code can read the data folder and copy the private files out (the B1 hacker's `exfiltrate` does, and B6
  lists the same channel). Modal sandboxes and a check user close it; this prototype does not.
- No regrade of noisy scores (golf is exact), no minimum improvement `delta`, no lineage parent edges, no `harden`
  campaign, no digest beyond the island view, no board or viewer.
- A crash between an upheld challenge and its strikes is not reconciled on restart. A gate verdict produced while a
  concurrent challenge raised the verifier version does not include the new test.

## Poteto principles that shaped decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | State is a reducer over typed events (`Attempt`, `Island`) with one `on_<type>` handler each. A policy's actions become events in one function, `effects`. No flag says an island ended; `live()` derives it from the clock. |
| Foundational Thinking | The event shapes and the fold were written before any verb. Every later feature (embargo, dispute, stall, targets) became a view or a policy over the same events. |
| Subtract Before You Add | No `main`, groups, channels, triggers, patterns, issue board or experiment file. Epoch ends are not events. Holdout is run by the core when an attempt would become the record, so a policy has three actions, not four. No regrade, no parent edges, no `delta`: nothing in the bench needed them. |
| Make Operations Idempotent | `submit` is keyed by (island, tree, target), `say` and `challenge` by a client key, `tick` by its number. `finish` grades only what is missing. A crash inside a tick is finished by recomputing the pure policy on the folded state and appending what is missing. B4 checks this byte for byte. |
| Separate Before Serializing Shared State | One git repo per island instead of ref filters on one store. Only the engine writes `archive.git` and the log. Private files are copied into each check's sandbox. |
| Boundary Discipline | `problem.toml` and recipes are parsed once in `problem.py`; the HTTP edge turns bad bodies into 400s; the engine trusts its types. Identity comes from the token, never the body. |
| Laziness Protocol | Cost is agent-ticks, so no turn events exist. A refusal is one field on the attempt (`refused`) that the verdict copies. |
| Explain the Number | The first bench run put every arm at the same 324-byte floor. The scripted move library held three whole-function rewrites that reached the floor in a few ticks, so the comparison measured saturation, not allocation. I replaced them with one-occurrence moves (97 moves to a 557-byte floor) and added `race-uniform`, which chains seeds but allocates recipes uniformly, to split the two effects inside `race`. |
| Prove It Works | Every scenario drives the real HTTP server and real git with scripted agents; B4 kills the real server process. |
| Test Behavior, Not Implementation | Three tests, all through the public surface: the estimator against enumeration, a campaign that must improve and refuse every attack, and a killed server that must reproduce the clean log and a replay that must reject a changed policy seed. |

## What surprised me

- Purity of the policy paid for crash recovery. I wrote `effects` as a pure function for replay; the same function
  finishes a tick the server died inside, with no journal or two-phase write.
- The embargo needed no isolation code. Because an island sees only its seed, its own attempts and what was sent to
  it, an embargo is a schedule of sends, and B6's spy found every channel closed except the shared filesystem.
- The scripted landscape decided the allocation result more than the policy did. With three big rewrites available,
  every arm reached the same floor; the comparison only means something on a problem that does not saturate within
  the budget. A real campaign has the same trap, so a campaign report should say how far the record is from where
  islands stall.
- The forecast is trivial on golf for a climber. Its local check is the gate, so `--expect` is exact. Forecast error
  instead flags the hacker, whose forecasts miss by orders of magnitude.
- My first broad `pkill -f "python -m bench"` matched the benches of other worktrees on this shared machine, and
  another session's did the same to mine. Process names are shared state too.

## What I would do next

1. Wire real islands: a backend that starts `swarmory/harness` sessions per member against the island repo, the
   gateway ledger as the cost unit, and a wall-clock tick. Then delete today's run model in the same change.
2. Run the central bet on a real problem: `trial` against `race` at equal dollars, five campaigns each, with
   `race-uniform` as the ablation, on golf and one problem that does not saturate (a kernel).
3. Gate checks as another user in a sandbox, and `harden` as a small campaign against the gate before spending.
4. Reconcile challenges on restart, and re-check a verdict when the verifier version changed while it ran.
5. A board: the archive as a tree, islands as lanes over ticks, sends as edges between lanes.

## The research this unlocks

The campaign log is an experiment by construction. Every island row carries its recipe, its seed and the probability
with which the policy chose them, so an adaptive campaign that is trying to win also yields inverse-propensity
estimates of what each recipe is worth (`weighted_gain`), and a `trial` campaign is a clean randomized experiment with
no extra machinery. That makes one question cheap to ask on any problem with a verifier. Where does the gain of a
swarm come from, the team inside an island, the seeds it starts from, or the allocation across recipes? A1 already
splits the last two with one ablation. With real agents, the same three arms answer whether "teams beat solos" is
really "chaining from good seeds beats starting over", which the published comparisons do not separate.

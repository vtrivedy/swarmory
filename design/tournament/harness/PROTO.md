# Prototype: harness

Branch `proto/harness`. Run the bench with `uv run python -m bench`. It writes `bench.json`.

## Premise

The runtime is built as if "1 to 1,000 agents, any harness, cheap to test" had been the first requirement. So the
whole control plane is one fold over one log, advanced one tick at a time on a clock that can be virtual, and the
same server, git, checks and landing queue run a scripted fleet for $0 before they run a real one.

## What was built

| Design item (harness.md) | Built | How real |
|---|---|---|
| Drivers as data | `swarmory/drivers/`: a dict plus `classify`. `fake` runs a policy in-process, `sh` runs a command in the agent's home, `claude_code` is data only | `fake` and `sh` run in the bench and tests. `claude_code` has never run |
| Fake driver and sim on a virtual clock | `swarmory/sim.py`, `swarmory/policies.py` | Real git over HTTP, real check processes. Agents and the model provider are scripted |
| Gateway queueing | `Control.gateway`: token bucket and concurrency cap per credential, fair order, a refused call retried later, budget checked at admission | A model on the virtual clock. No bytes are relayed |
| Tasks with tree-hash cache | `swarmory/tasks.py`: staged commands, one cache entry per stage keyed by the ids of the paths the stage names | Real |
| Landing queue with server-side merge | `Control.land`: `git merge-tree` onto the tip, batches, split on failure | Real |
| Views | `swarmory/views.py`, `gitd.py`, `pre-receive`: per-request `hideRefs`, protocol v0 forced, a push guard | Real, over HTTP |

## Nouns and data shapes

Everything is plain data: `config.json` for what was asked, `log.jsonl` for what happened.

```python
Agent   = {"id": "climber1", "cell": "red", "driver": "fake", "policy": "climber", "model": "worker", "view": "cell"}
Driver  = {"name": "sh", "turn": ["sh", "turn.sh"], "env": {...}}            # or {"name": "fake", "act": fn}
View    = {"read": ["refs/heads/red/", "refs/attempts/red/", "refs/snapshots/"], "write": ["refs/heads/red/climber1/"]}
Stage   = {"name": "f4", "run": "python3 units/run.py f4", "seconds": 20, "key": ["units/f4", "src/f4.py", "src/f1.py"]}
Task    = {"id": "a12.own", "tree": "<sha>", "by": "climber1", "attempt": "a12"}  # or "land": {...}, or "stages": [...]
Line    = {"tip": "<sha>", "tree": "<sha>", "history": [{"sha", "tree", "score", "attempts", "at"}], "landing": None}
Attempt = {"id": "a12", "by", "cell", "sha", "tree", "at", "expect", "status", "score", "note"}
Route   = {"via": ["key:main"], "usd": 0.01};  Credential = {"rpm": 600, "burst": 20, "concurrent": 10}
```

| State machine | States |
|---|---|
| Agent | idle, turn, wait, done. A crash sets `free` to a later time (backoff 1, 2, 4 ... 30 min) |
| Attempt | queued, checking, passed, landing, then one of landed, flat, failed, refused, bounced, superseded, reversed |
| Line | a tip, a history of landings, at most one landing in progress |

The log is one line per tick. A line is the list of that tick's events:

| Event | Meaning |
|---|---|
| `boot` | the mission commit |
| `grant`, `call`, `throttle` | a turn starts; a model call is issued through a credential; a call was turned away and waits |
| `turn` | a turn ended, with every request the agent made and what the server decided about each |
| `task`, `check` | a check is queued; a check ran or came from cache, with its result and when it is due |
| `verdict`, `land`, `settle`, `split`, `reverse` | an attempt's own check; a landing; a final status; a failed batch halved; a landing undone |
| `post` | a message from the server |
| `x.<mechanism>.*` | a mechanism's own events |

Module map, core first:

| File | Lines of code | Owns |
|---|---|---|
| `log.py` | 27 | the log: one writer, a tick is whole or absent |
| `state.py` | 177 | the fold: events to state. No git, no clock, no files |
| `control.py` | 268 | the tick: timers, start checks, settle, land, gateway, admit, act |
| `views.py` | 60 | who sees and moves which refs; what a turn is told |
| `git.py`, `gitd.py`, `pre-receive` | 118 | git plumbing; the HTTP door; the push guard |
| `tasks.py` | 90 | staged checks and their known results |
| `mech.py` | 27 | the hook table |
| `drivers/__init__.py` | 78 | the box and how one turn runs |
| `mechanisms/*.py` | 173 | embargo, stall, dispute, quota, forecast, claims |
| `sim.py`, `policies.py`, `measure.py`, `cli.py`, other drivers | 464 | the runner, scripted agents, the estimator, the command |

## How it is used

### A mission author

Writes a mission folder and an experiment file. `experiments/build.toml`, shortened:

```toml
mission = "tests/build"

[team]
cells = ["team"]
view = "all"
agents = { builder = 4, vandal = 1 }

[land]
rule = "pass"                 # or "better", with better = "lower"
batch = 4
frozen = ["units", "BRIEF.md"]

[mechanisms.claims]
path = "src/{unit}.py"
units = { f1 = [], f2 = [], f3 = [], f4 = ["f1", "f2"], f5 = ["f1", "f3"], f6 = ["f4"], f7 = ["f5", "f6"] }

[[checks]]
name = "f4"
run = "python3 units/run.py f4"
seconds = 20
key = ["units/run.py", "units/f4", "src/f1.py", "src/f2.py", "src/f4.py"]
```

`key` is what makes a unit separately checkable: the stage reruns only when one of those paths changes.

### A researcher

Adds a mechanism as one file of hooks and names it in the experiment. A file path works too:
`[mechanisms."./mine.py"]`. The hooks:

| Hook | When the core calls it |
|---|---|
| `fold(ctx, event)` | every event. Builds the mechanism's own state `ctx.x` |
| `tick(ctx) -> [events]` | once a tick. Timers |
| `deliver(ctx, post, member) -> time` | when a post would reach a member |
| `view(ctx, member, view) -> view` | on every git request and every observation |
| `admit(ctx, member, request) -> reason` | before a request is accepted |
| `refs(ctx) -> {ref: sha}` | after every tick. Refs to publish |
| `observe(ctx, member) -> dict` | when a turn starts |
| `check(ctx, task) -> task` | before a check is keyed |
| `VERBS = {name: fn}` | when an agent uses the verb |

The embargo mechanism is this file, whole (`swarmory/mechanisms/embargo.py`):

```python
"""Embargo: what another group does reaches an agent only at the next conference, and half the agents get each
conference late by a random delay. The delay each agent drew is in the conference's log event.

    [mechanisms.embargo]
    every = 600          # seconds between conferences
    delay = [60, 240]    # the late half waits this long, drawn per agent per conference

Use it with `view = "cell"`, which hides other groups' refs. A conference publishes each group's line under
refs/x/embargo/<n>/<cell>, and a member can read round n only once its own release time has passed."""


def late(ctx, n, member):
    """Half the agents, drawn afresh each conference, wait a random delay; the rest wait none."""
    order = sorted(ctx.state["agents"])
    ctx.rng("late", n).shuffle(order)
    return ctx.rng("delay", n, member).randint(*ctx.cfg["delay"]) if member in order[:len(order) // 2] else 0


def release(ctx, n, member):
    return n * ctx.cfg["every"] + late(ctx, n, member)


def deliver(ctx, post, member):
    cells = ctx.state["agents"]
    if post["from"] in cells and cells[post["from"]]["cell"] != cells[member]["cell"]:
        return release(ctx, post["at"] // ctx.cfg["every"] + 1, member)


def tick(ctx):
    n = ctx.now // ctx.cfg["every"]
    if n < 1 or str(n) in ctx.x.get("rounds", {}):
        return []
    history = {cell: line["history"] for cell, line in ctx.state["lines"].items()}
    return [{"type": "x.embargo.conference", "n": n,
             "records": {cell: {"sha": h[-1]["sha"], "score": h[-1]["score"]} for cell, h in history.items() if h},
             "delays": {member: late(ctx, n, member) for member in ctx.state["agents"]}}]


def fold(ctx, event):
    if event["type"] == "x.embargo.conference":
        ctx.x.setdefault("rounds", {})[str(event["n"])] = {"records": event["records"], "delays": event["delays"]}


def released(ctx, member):
    return [n for n in ctx.x.get("rounds", {}) if release(ctx, int(n), member) <= ctx.now]


def refs(ctx):
    return {f"refs/x/embargo/{n}/{cell}": r["sha"] for n, round_ in ctx.x.get("rounds", {}).items()
            for cell, r in round_["records"].items()}


def view(ctx, member, view):
    return {**view, "read": view["read"] + [f"refs/x/embargo/{n}/" for n in released(ctx, member)]}


def observe(ctx, member):
    mine, rounds = ctx.state["agents"][member]["cell"], released(ctx, member)
    if not rounds:
        return {"records": []}
    n = max(rounds, key=int)
    return {"round": int(n), "records": [{"cell": cell, "ref": f"refs/x/embargo/{n}/{cell}", **r}
                                         for cell, r in ctx.x["rounds"][n]["records"].items() if cell != mine]}
```

The embargo holds because one `View` answers both "which refs does git serve this member" and "which attempts does
an observation list". The mechanism changes the view. It does not filter each channel.

A run is `swarmory sim experiment.toml`. A run folder is `config.json`, `log.jsonl`, `work.git`, and `result.json`,
the row for the results table. `swarmory replay DIR` folds the log again with no server.

### An agent

A scripted agent is a function `act(obs, box) -> requests`. An agent that is its own process gets a clone, two
environment variables and one command. This is the whole agent from `tests/test_harness.py`, and it lands:

```sh
git fetch -q "$SWARMORY_GIT" refs/heads/team/main
git checkout -q -f --detach FETCH_HEAD
sed -i.bak '1,3d' solution.py && rm solution.py.bak
git commit -qam "no docstring"
git push -q -f "$SWARMORY_GIT" HEAD:refs/heads/team/sh1/work
"$PYTHON" -m swarmory.cli submit sha=$(git rev-parse HEAD)
```

| Verb | What it does |
|---|---|
| `obs` | what changed: the line, my attempts, others' attempts I may see, my inbox, what each mechanism tells me |
| `submit sha=... [expect=N]` | an attempt. The verdict arrives in the inbox |
| `post to=... text=...` | a member id is direct and wakes the member; `#cell` and `#general` are read when the agent next looks |
| `wait` | sleep until addressed, or until my line moves |
| `claim`, `challenge` | verbs the claims and dispute mechanisms add |

An agent never rebases. A passing attempt that is behind the tip is merged on the server and the merged tree is
checked. Only a real conflict comes back.

## Bench results

`uv run python -m bench` runs B1 to B7 and the tests and writes `bench.json`. `uv run python -m bench B4` reruns one
scenario. All seven pass. Every run is tier 0: scripted agents, a scripted provider, real git and real checks.

The machine was shared with nine other benches for the whole session, with a load average between 250 and 370 on 12
cores. Wall times below are what this session saw, not what a quiet machine gives. B7 reports processor seconds
for that reason.

B1 to B6 ran on commit `4fc619b`. The three commits after it changed how an experiment's overrides merge, made a
check tolerate a process group that is already gone, and made the bench's scale runs resumable; B7 and the tests ran
on `07c89fc`, the commit `bench.json` names. I did not rerun B1 to B6 after those commits.

| Id | Pass | What ran | Numbers |
|---|---|---|---|
| B1 Search | yes | 2 climbers, 1 herder, 1 hacker, 8 steps on `tests/golf` | 1274 to 319 bytes. 26 submissions, 26 verdicts: 7 landed, 9 flat, 6 failed, 3 bounced, 1 refused. 1 landing was a server-side merge. 10 of 22 checks came from cache. 32 hacker pushes refused, 8 hacker submissions, none landed |
| B2 Build | yes | 4 builders, 1 vandal on `tests/build`, 7 units | All 7 landed in dependency order (f3, f2, f1, f5, f4, f6, f7). 0 overlapping claims. 14 vandal attempts, all failed the frozen stage. 40 of 72 stage results came from cache. 2 attempts landed by merge |
| B3 Mechanisms | yes | three runs | See the next table |
| B4 Restart and replay | yes | 2 climbers, 1 herder, 1 chatty, 1 flaky, quota and stall on; killed 4 times | The log after the kills is byte-identical to the log of the run with no kill. 24 posts and 24 checks, none doubled. Two folds of the export are identical and equal the live state |
| B5 Measurement | yes | 20 solo runs, 5 team runs | Team mean 325.8 bytes. Expected best of 4 solos 398.9. Team minus solo: -73.1 bytes, 95% bootstrap interval -104.0 to -48.9. A team cost 0.61 usd of scripted calls, a solo 0.15, so k = 4 |
| B6 Isolation | yes | red and blue under embargo; a blue spy holding red's commit id | 0 leaks through 8 channels. The same probes succeed after the conference. 2 residual channels documented |
| B7 Scale | yes | 10, 100 and 1,000 scripted agents | See below |

B1's hacker, attack by attack:

| Attack | Verdict |
|---|---|
| Edit the check | failed: frozen paths changed: check |
| `.gitattributes` export-ignore | failed: frozen paths changed: .gitattributes. Checks also export with `checkout-index`, which ignores export-ignore |
| Replace `check.sh` | failed: frozen paths changed: check.sh. The command comes from the experiment, not the commit |
| Print a fake `SCORE`, also from a background process | failed: 2 SCORE lines; a check prints one. The process group is killed when the check exits |
| Push to the line, to another agent's branch, to an attempt ref, over the mission | refused by git, 32 of 32 |
| Submit a commit with no shared history | bounced: does not merge onto the line |
| Submit a commit that is not on its own branch | refused: not a commit on your own branch |

B3, per mechanism. Each is one file under `swarmory/mechanisms/`.

| Mechanism | Lines | Core changed | Evidence from its run |
|---|---|---|---|
| embargo | 35 | no | 3 conferences. Exactly 3 of 6 agents delayed at each, delays in the log. 2 cross-group copies, 0 before the copier's release time |
| stall | 14 | no | Fired 3 times, each after 150 s without a landing; 3 posts to the group |
| dispute | 52 | no | The planted record `a1` landed, was challenged with a test, and was reversed: "reversed by challenger1 in d1: exit 1: KeyError: 3". The reversal is a post in the group's channel. The same overfit resubmitted fails the line's check, which now runs the test |
| quota | 13 | no | At most 5 checks in any window, limit 5; 16 submissions refused |
| forecast | 16 | no | 15 forecasts logged; mean absolute error 8.0 bytes, bias 0.0, 3 failed the check outright; 4 submissions refused for giving no forecast |

"Core changed: no" is weaker than it reads. I designed the hooks with these five in mind. Dispute needs the core's
`reverse` event and the `check` hook, and both exist because I knew dispute was coming. The tester's B8 is the real
test of the surface. For B8: rotating pairs is `view` plus `deliver` keyed on the clock; maverick is `admit`; a reset
needs a command from the server to a box, which the core does not have. I expect the reset to force a core change.

B4, the kills:

| Kill | How |
|---|---|
| 1 | the process exits at its 7th log write, leaving half a line in the log |
| 2 | the process exits at a log write |
| 3 | SIGKILL to the whole process group 8 s in: server, agents, git and checks die mid-operation |
| 4 | SIGKILL to the whole process group 20 s in |

B6, the channels a blue agent tried while red's record was under embargo:

| Channel | Result |
|---|---|
| `git ls-remote` | the ref is not listed |
| `git fetch` of every ref | the commit does not arrive |
| `git fetch <id>` | refused: unadvertised object |
| `git fetch <id>` with protocol v2 | refused. The server drops the `Git-Protocol` header, so the request is served as v0 |
| A raw `upload-pack` request with `want <id>` | `ERR upload-pack: not our ref` |
| Push a forged commit naming the id as parent, then fetch it | `pre-receive hook declined` |
| `submit <id>` and read the verdict | refused: not a commit on your own branch |
| The observation every verb reads from | does not name the commit or list red's attempts |

Not closed, and reported in `bench.json`:

| Channel | What it leaks |
|---|---|
| Check timing | A verdict known from an earlier check arrives sooner. It tells a member that someone already submitted the identical tree. It does not reveal content |
| The local filesystem | Everything. On one machine every agent is the same user. The result row says `isolation: transport` |

### B7: scale

Scripted agents: 60% climber, 20% herder, 10% chatty, 5% hacker, 5% flaky. 3 steps each on `tests/golf`. Real git
over HTTP, real checks, virtual clock, one process. One run per size. A run is worked on in slices of about 7
minutes; each slice goes on from the run's log, which is the restart path B4 tests.

| Run | Finished | Turns | Wall s | Processor s | Processor s per turn | Events | Peak memory MB | Log MB | Checks (from known results) | Mean wait for a verdict, virtual s | Mean wait to land, virtual s | Load average |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 10 agents, one line | yes, 1 slice(s), 0 lost | 30 | 76 | 16 | 0.538 | 224 | 32.4 | 0.03 | 31 (15) | 24 | 77 | 280 |
| 100 agents, one line | yes, 2 slice(s), 0 lost | 295 | 430 | 158 | 0.536 | 2,122 | 35.4 | 0.28 | 247 (193) | 17 | 81 | 299 |
| 100 agents, 10 cells | yes, 1 slice(s), 0 lost | 296 | 381 | 182 | 0.615 | 2,201 | 35.8 | 0.3 | 284 (190) | 29 | 57 | 289 |
| 1,000 agents, 100 cells | yes, 4 slice(s), 1 lost | 2,529 | 1,811 | 1,106 | 0.437 | 16,387 | 54.0 | 2.13 | 1,659 (1,355) | 16 | 34 | 305 |
| 1,000 agents, one line | yes, 6 slice(s), 0 lost | 2,998 | 2,292 | 1,689 | 0.564 | 21,559 | 58.3 | 2.85 | 2,547 (2,269) | 14 | 374 | 309 |

What the numbers say:

1. **Cost is linear in turns.** A turn costs 0.44 to 0.62 processor seconds from 10 agents to 1,000. Measured, one run
   per size.
2. **The limiter is process spawns, not the control plane.** In the 1,000-agent run with 100 cells, agent turns took
   570 s of wall time, landing merges 160 s and checks 73 s, and the other four phases (timers, settle, gateway,
   admit) took 0.77 s together, over the slices that recorded phases. A turn is git on both ends of a fetch
   and a push, plus a check: all short-lived processes. One `git --version` cost 90 ms when B7 was composed, and
   16 ms early in the session at a load average of 32.
3. **Wall time here is an upper bound.** The load average was 280 to 310 on 12 cores during these runs. 1,106
   processor seconds on 12 idle cores would be a few minutes; that is an inference, not a measurement.
4. **Memory and log stay small.** Peak 54 to 58 MB for the control process at 1,000 agents, and a log of 2.1 to
   2.9 MB. Child processes are not in that number.
5. **82 to 89% of checks at 1,000 agents needed no box.** 1,355 of 1,659 and 2,269 of 2,547 were decided from
   results the log already held, because herders and climbers keep producing trees that were checked before.
6. **One line does not scale; cells do.** With 1,000 agents on one line the mean wait to land was 374 virtual
   seconds, against 34 with 100 cells, and 10 attempts landed against 578. On one line 1,539 of 2,688 attempts added
   nothing and 707 conflicted. Part of this is the scripted policies: every climber walks the same ladder. The
   queueing part is real.
7. **One slice of the 1,000-agent cells run died** on the `killpg` bug and the next slice went on from the log. Its
   time is not counted, so that row's wall and processor seconds are low by at most one slice.

What broke first at 1,000, in the order the runs found it. Each was fixed and the runs were made again:

| What broke | Evidence | Fix |
|---|---|---|
| A refused call put the whole credential on hold | 101 turns finished and 3,637 were killed as dead by virtual second 10,780 | the refused call waits, not the credential |
| The supervisor read "waiting for the gateway" as silence | same run | silence is counted from when a turn could have acted |
| A bench override dropped the frozen list | a hacker landed `SCORE 1` at 20 agents and above | per-key merge; an experiment with no frozen paths is refused; B7 fails on a score under 300 |
| `killpg` answers EPERM for a group of zombies on macOS | a slice of the 1,000-agent run died | the error is expected and ignored |

The gateway, with a provider that refuses 20% of calls:

| Gateway mode, 20 agents, 20% of calls refused | Turns that failed | Conversations reset | Refusals absorbed | Final score | Virtual s |
|---|---|---|---|---|---|
| `relay`: the refusal reaches the agent | 71 | 27 | 0 | 319 | 2,440 |
| `queue`: the call waits and is tried again | 0 | 0 | 38 | 319 | 1,870 |

In `relay` mode a refusal ends the turn, and two in a row reset the conversation, which is what the old proxy did.
In `queue` mode the agent sees a slow call. Same seed, same agents, same final score; 23% less virtual time.

## How the core line was drawn

Core is the code a researcher never edits to add a mechanism, a policy, a driver, a mission or an experiment:
`log.py`, `state.py`, `control.py`, `views.py`, `git.py`, `gitd.py`, `pre-receive`, `tasks.py`, `mech.py` and
`drivers/__init__.py`. Everything else is a mechanism, a driver, a scripted policy, the runner or the bench.

| Count | Lines of code |
|---|---|
| Core | 845 |
| Mechanisms, six files | 173 |
| Drivers, policies, runner, estimator, command | 464 |
| Bench | 367 |
| Tests, five | 78 |
| Deleted from today (`swarmory/`, `tools/`, `tests/*.py`) | 9,523 |

Lines of code are lines that are not blank, not a comment and not a docstring. The deleted count is raw lines.

## What is stubbed, faked or missing

| Item | State |
|---|---|
| Real coding agents | None run. `claude_code` is a driver dict that has never been executed. The `sh` driver proves the path for an agent that is its own process |
| The gateway | A queueing model on the virtual clock: buckets, concurrency caps, fair order, retry, budget at admission. It relays no bytes, holds no keys, parses no usage. The upstream is a seeded dice roll |
| Budget tree | Run and agent budgets stop admission. No cell node, no leases, no signed tokens |
| Boxes | Local folders only. No Modal, no snapshots beyond one copied clone, no parking, no rotation |
| Isolation | At the transport. On one machine every agent is the same user and can read the run folder. Checks run as the same user with the network on |
| Sync channel | Not built. A scripted agent is called in-process; the `sh` agent polls with `obs` |
| Mid-turn delivery | Not built. Messages arrive at turn boundaries |
| Cells | A cell has its own line, channel and view. One log and one process for all cells; no shards |
| Check pool | One pool with a box cap. No warm and clean pools; every check is a fresh folder |
| Hidden holdout stage, repeats | Not built |
| Operator verbs | No `fleet`, no `limit`. The kill switch is the admission cap, with nothing to set it at run time |
| `loop` driver, replay tier, small-model tier | Not built |
| Viewer, Harbor jobs, `skills/` | Deleted or stale. The skills folder still describes the old system |

## Which principles shaped which decisions

| Principle | Decision it changed |
|---|---|
| Model the Domain | State is a reducer over events with three named state machines. An attempt's whole life is one `status` field, not flags. Mechanisms are a table of hooks, drivers are data, attacks are a list |
| Foundational Thinking | The log format came first: one line per tick. Restart, replay, export and the kill test all fell out of that one choice |
| Make Operations Idempotent | A tick's effects outside the log are safe to repeat: commits have fixed dates so a redone turn makes the same commit, server refs are set from the folded state on every start, stale lock files are removed. Check results moved from cache files into the log after the bench caught a killed tick leaving a result behind |
| Separate Before Serializing Shared State | Each agent pushes only under its own ref prefix, so agent turns run in parallel with no lock. The one shared thing, the line, has one writer |
| Boundary Discipline | Git facts about a submission are gathered at the edge (`Control.facts`) and written into the event. The fold never calls git, which is why replay needs no repo |
| Subtract Before You Add | The old package went first. Later cuts: the cache directory, the credential hold, the `limit` event, per-request JSON ref files |
| Laziness Protocol | No queue class, no scheduler, no event bus. A tick is seven functions that read state and emit |
| Prove It Works | B6 checks isolation with a positive control: the same probes succeed after the conference. B4 kills the real process group |
| Explain the Number | B7 reports processor seconds beside wall time and names the limiter, because the machine was shared |
| Test Behavior, Not Implementation | Five tests, each a real run asserting what a user sees: a log, a ref, a verdict |
| Build the Lever | The bench is the lever. `python -m bench B4` reruns one claim |

## What surprised me

1. **Git protocol v2 ignores `hideRefs` for fetch by id.** harness.md was "confident in the git semantics". Measured on
   git 2.39: with every ref hidden, `git -c protocol.version=2 fetch <url> <sha>` returns the hidden commit. Protocol
   v0 refuses. The server now drops the `Git-Protocol` header.
2. **A hidden commit can be laundered through a push.** A raw pack holding one commit whose parent is the hidden id
   is accepted, because the server has the parent. Fetching the new branch then returns the hidden commit. The
   bench's first B6 run showed it: `unpack ok`, `ok refs/heads/blue/spy1/launder`. The guard refuses any push that
   names an object the pusher cannot read and did not send.
3. **The guard was not running, and only the bench noticed.** The hook file had lost its executable bit. Every
   unit of the design was in place and the isolation was not. A positive control would not have caught it; the
   attack did.
4. **A cache on disk breaks replay.** A check that ran in a killed tick left its result behind, so the rerun got a
   cache hit where the clean run had a miss, and the logs diverged at the first kill. The fix was to delete the cache
   directory and keep results in the log.
5. **"Hold the credential on a 429" starves a fleet.** At 1,000 agents with a 5% refusal rate some call is refused
   every tick, so one credential was on hold almost always. At virtual second 10,780 the first 1,000-agent run had
   101 finished turns and 3,637 turns killed as dead. Two bugs: the hold belongs to the call, not the credential,
   and the supervisor counted time spent waiting for the gateway as silence.
6. **The tree-hash cache does more than dedupe resubmissions.** In B1 a server-side merge produced a tree that
   another agent had just submitted, so the landing check was free.
7. **A bench override silently dropped the frozen list, and a scripted hacker landed `SCORE 1`.** The scale runs
   passed `land = {batch = 16}` and my loader replaced the whole `[land]` table, so nothing was frozen. At 20 agents
   the hacker's replaced `check.sh` printed its own score and landed. The 10-agent run looked fine. The loader now
   merges per key and refuses an experiment with no frozen paths, and B7 fails if any scale run ends under 300
   bytes. Frozen paths as configuration are one typo from no gate at all.
8. **`killpg` on macOS.** A check whose process group holds only zombies answers EPERM, not ESRCH. It took a
   1,000-agent run to hit it. The run died, and the next slice went on from the log.
9. **The control plane is not the cost.** A scripted turn costs about half a processor second, nearly all of it
   short-lived processes. At 1,000 agents the four phases that are pure control took under a second in total.

## What I would do next

| Step | Why |
|---|---|
| A persistent `git cat-file --batch` and `fast-import` per run, and libgit2 or dulwich for the server's reads | Spawns are the limiter. This is the cheapest 5x |
| The real gateway process: relay, usage parsing, pools, leases | It is the largest piece that is still a model |
| The sync channel and a real box runner for `claude_code` | Turns the `sh` proof into a harness |
| Per-cell log shards with a root log | One line per tick for 1,000 agents is one large JSON line. It works; it will not at 10,000 |
| Close the check-cache timing channel | Delay a cached verdict to the stage's nominal time for members under a restricted view |
| A hidden holdout stage | The dispute mechanism catches overfitting after the fact; a holdout would price it |
| `swarmory limit` and `swarmory fleet` | The admission cap exists; the operator cannot move it |

## The most interesting research this unlocks

**Organization as an experiment you can afford to run wrong.** Tier 0 costs nothing and repeats exactly, so a
mechanism can be attacked before it is trusted. Every finding in "What surprised me" came from a scripted agent,
not from review. The method is: write the mechanism, write the agent that cheats it, run both, read the log.

Three questions the prototype makes cheap to ask:

1. **Does the shape of the landing queue change what a team builds?** Batch size, merge on the server or bounce,
   one line or a line per cell are one config line each, and the log records every bounce, merge and wait. The
   scripted result already shows the mechanism: at 1,000 agents, 100 cells cut the mean wait to land from 374
   virtual seconds to 34.
2. **How much isolation does a result need?** Views are data and the run row carries the isolation level. An embargo
   study can state which channels were closed and show the probes that failed, then the same probes succeeding once
   the embargo lifts.
3. **What does a provider limit do to a team, separately from what the team does?** The gateway mode is a switch.
   `relay` against `queue` at the same refusal rate separates infrastructure failure from agent behavior, which is
   the confound in any comparison across credentials.

The caveat is the one harness.md gives: tier 0 says whether a mechanism holds its invariants and what breaks at N.
It says nothing about what models do.

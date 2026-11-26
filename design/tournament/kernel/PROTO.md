# Prototype: a tiny kernel, everything else is a program

## Premise

The kernel keeps five things per run: an append-only log of events on topics, a git store that each principal sees
through its own capabilities, boxes (sandboxed process groups), capabilities bound to tokens, and runs. The gate, the
agent loop, chat, triggers, embargo, disputes, claims and init are ordinary programs in the run's boot tree, holding
only the capabilities the manifest lists, so a new mechanism never touches the kernel.

## Run it

```sh
uv run python -m bench              # every scenario; writes bench.json (about 27 minutes on a laptop)
uv run python -m bench B1 B6        # some scenarios, merged into bench.json
uv run pytest -q                    # the three kernel tests and the eval-factory tests
uv run python -m swarmory.replay EXPORT threshold=0.05     # re-derive a run's verdicts under another gate option
```

`sw kernel DATA` runs a kernel; `SWARMORY_TOKEN=$(cat DATA/admin.token) sw start MISSION LAYER...` boots a run.
No model is called anywhere. The bench's agents are scripted programs that act through the same calls, git and shell
commands a coding agent would.

## Nouns and data shapes

| Noun | Shape | Who writes it |
|---|---|---|
| Event | one JSON line in `runs/R/log.jsonl`: `{"seq", "at", "by", "topic", ...body}` | anyone with `append log/TOPIC`; the kernel stamps the first four keys |
| Capability | the string `VERB PATH`; PATH is literal or ends in `*` (a prefix, nothing else) | the manifest; a spawner gives a subset of its own |
| Principal | `{"name", "run", "caps", "until", "parent", "box"}`, found by token | the kernel, at spawn and boot |
| Box spec | `{"name", "cmd", "caps", "until"}` for a proc; `{"name", "cmd", "tree": ["COMMIT", "COMMIT:PATH"], "until"}` for a job | the spawner |
| Run | `runs/R/{log.jsonl, store.git, tokens.json}`, code at `code/R/swarm/` (read-only), box folders at `boxes/R/NAME/` | the kernel |
| Manifest | `swarm/manifest.json` in the boot tree: lines, groups, and every proc with its full capability list and options | `swarmory/build.py`, from layers |

Verbs: `append`, `read` on `log/TOPIC`; `fetch`, `push` on `ref/NAME`; `spawn`, `kill` on `box/NAME` (and `box/job`);
`boot` on `run`. The kernel writes `sys/boot`, `sys/spawn/WHO`, `sys/exit/WHO`, `sys/ref/NAME`, `sys/refused/WHO` and
`sys/halt`, and nobody else may append under `sys/`.

Syscalls, over HTTP with a bearer token (git's basic-auth password works too):

| Call | Does |
|---|---|
| `append(topic, expect=None, **body) -> seq` | appends; with `expect=N`, only if the topic's last event is seq N (claims) |
| `read(after, topics, wait) -> events, head` | the readable events after `after` on those topic prefixes; long-polls |
| git smart HTTP at `/git` | `fetch` caps decide what git advertises (protocol v0 only, so only advertised tips can be asked for); `push` caps decide what may move; a pre-receive hook refuses a push that names objects the pusher could not fetch and did not send |
| `spawn(spec)`, `kill(name)` | start a proc or a job box; the kernel appends `sys/spawn` and, when it ends, `sys/exit` with its code and output tail |
| `boot(dir, until) -> root token` | commits `dir` as `refs/boot`, its `mission/` as `refs/heads/main`, and starts `swarm/init.py` |
| `halt`, `export`, `me` | the run's root only, for the first two |

Four rules hold whatever programs do: the kernel stamps authorship; a child's capabilities and deadline are within its
spawner's; a proc runs only boot-tree code, which no box can write, and a job holds no capability; while a run is live
its init runs.

## Module map and where the core line is

```
swarmory/kernel/   caps.py log.py store.py box.py runs.py http.py      the kernel                  685 lines
swarmory/sys.py    the client every program uses: K, connect, loop    core: the syscall ABI         116 lines
swarmory/          build.py (layers -> boot tree), measure.py, replay.py, cli.py (`sw`)   client side
std/               init gate dag embargo stall dispute agent command  + bin/sw, bin/submit, swarm.toml
bench/             the bench, its missions (golf, build) and its layer of scripted harnesses
```

`core_loc` is `swarmory/kernel/` plus `swarmory/sys.py`: 801 lines. That is the code a researcher never edits to add a
mechanism. The test for the line: a part is core if a program could use it to forge, read or move what its
capabilities do not allow; everything else is userspace, replaceable per run and frozen by the boot tree's hash. No
mechanism's code is in the kernel, and B3 checks mechanically that no kernel file names the gate, the embargo, the
stall trigger, disputes, quotas or forecasts. Writing the mechanisms did find four kernel bugs, each fixed in general
terms: refs a principal may push but not fetch (the embargo's `refs/seen/*`), the pack-dedup false positive below,
laying `COMMIT:PATH` in a bare repo (the dag's frozen tests), and the listen backlog. Total Python (kernel, client,
std, the bench with its missions, tests) is 2,690 lines. Today's control plane, worker, backends, harnesses, CLI and
their tests, 9,408 lines, were deleted first.

## How each party uses it

**A mission author** writes a folder (the mission, which becomes `refs/heads/main`) and a layer: a `swarm.toml`, or the
same shape as a dict. The std layer defines roles and the procs a run can `use`. B3's arm, with one of its six
`[[proc]]` entries:

```toml
use = ["gate", "embargo", "stall", "dispute"]
[groups]
red = ["r1", "r2", "r3"]
blue = ["b1", "b2", "b3"]
[procs.gate.opts]
run = "sh check.sh"
frozen = ["check.sh", "check", "BRIEF.md"]
quota = [2, 20]                     # checks per line per 20 s
[procs.embargo.opts]
every = 6                           # a conference every 6 s
delay = 3                           # half the agents hear 3 s later
frac = 0.5
seed = 3
[[proc]]
name = "b1"
role = "member"
cmd = ["agent.py"]
opts = { harness = "command", run = "climb" }
```

`build` merges std, then each layer (tables merge, lists concatenate, a later scalar wins), expands each role into a
full capability list with `{name}` and `{line}` filled in, and writes `swarm/manifest.json`. A reader sees every right
every process has. A member of red gets, among others, `read log/gate/red/*`, `append log/gate/red/submit`,
`fetch ref/heads/red`, `push ref/try/r1/*` and `fetch ref/seen/r1/*`, and nothing on blue.

**A researcher** writes a program. A mechanism is a proc: fold the log, then act. This is the whole embargo, as it
ran in B3 and B6 (`std/embargo.py`, 66 lines):

```python
"""Embargo: a group's record reaches the other groups only at the next conference. A seeded share of the agents gets
it `delay` seconds later still; the plan is logged first. A release pushes the record's commit to
refs/seen/AGENT/LINE, which only AGENT may fetch, and tells AGENT on to/AGENT. Agents hold no capability on another
group's line or gate topics, so this proc is the only route between groups."""
import random
import time

from swarmory.sys import connect, manifest, opts

k = connect()
m, o = manifest(), opts(k)
agents = {a: line for line, members in m["groups"].items() for a in members}
rng = random.Random(o.get("seed", 0))
delayed = sorted(rng.sample(sorted(agents), int(len(agents) * o.get("frac", 0.5))))
repo = k.repo()
s = {"t0": None, "plan": False}
landed, voided, released, opened = {}, set(), set(), set()


def apply(ev):
    t = ev["topic"]
    if t == "sys/boot":
        s["t0"] = ev["at"]
    elif t.endswith("/attempt") and ev["landed"] and not ev.get("baseline"):
        landed.setdefault(t.split("/")[1], []).append(ev)
    elif t.endswith("/reversed"):
        voided.update(ev["voided"])
    elif t == "embargo/plan":
        s["plan"] = True
    elif t == "embargo/release":
        released.add((ev["to"], ev["line"], ev["commit"]))
    elif t == "chat/conference" and ev["by"] == k.name:
        opened.add(ev["conf"])


def release(agent, line, rec, conf, due):
    k.git("fetch", "-q", "origin", f"+refs/heads/{line}:refs/remotes/origin/{line}", cwd=repo)
    k.git("push", "-q", "--force", "origin", f"{rec['commit']}:refs/seen/{agent}/{line}", cwd=repo)
    k.append("embargo/release", to=agent, line=line, commit=rec["commit"], score=rec["score"], conf=conf,
             delayed=agent in delayed, due=round(due, 3), landed_at=rec["at"])
    k.append(f"to/{agent}", text=f"conference {conf}: {line}'s record scores {rec['score']:g}; "
                                 f"fetch refs/seen/{agent}/{line} to see it")


def act():
    if s["t0"] is None:
        return
    if not s["plan"]:
        k.append("embargo/plan", delayed=delayed, every=o["every"], delay=o["delay"])
    now = time.time()
    for conf in range(1, int((now - s["t0"]) / o["every"]) + 1):
        at = s["t0"] + conf * o["every"]
        if conf not in opened:
            k.append("chat/conference", conf=conf, text=f"conference {conf} is open: post your best unverified idea")
        for line in m["groups"]:
            good = [a for a in landed.get(line, []) if a["at"] <= at and a["seq"] not in voided]
            if not good:
                continue
            for agent, own in agents.items():
                due = at + (o["delay"] if agent in delayed else 0)
                if own != line and now >= due and (agent, line, good[-1]["commit"]) not in released:
                    release(agent, line, good[-1], conf, due)
                    released.add((agent, line, good[-1]["commit"]))


k.loop(["sys/boot", "gate/", "embargo/", "chat/conference"], apply, act, every=min(1.0, o["every"] / 4))
```

An experiment is a program that holds `boot run`: B5 is one (`bench/__main__.py`, `b5`), booting 25 runs on one
kernel and folding their logs into result rows with `swarmory.measure`. `swarmory.replay EXPORT threshold=0.05`
re-derives every gate verdict of an exported run from its log with the gate's own pure `verdict()`, under the options
the run used or others: a counterfactual on real traffic at no model cost.

**An agent** works in its own clone with git and three commands on its PATH: `sw` (the syscalls), `submit` (push HEAD
to `refs/try/NAME/...`, append `gate/LINE/submit`, wait for the verdict), and whatever the layer adds. This is the
shell agent `b1` in B3, which climbs through the same route a coding agent's CLI would (`bench/layer/bin/climb`):

```sh
git fetch -q origin "+refs/heads/$SWARMORY_LINE:refs/remotes/origin/$SWARMORY_LINE"
git checkout -q -f -B work "origin/$SWARMORY_LINE"
line=$(grep -n '^ *"""' solution.py | head -1 | cut -d: -f1)
[ -n "$line" ] || { echo "nothing left to drop"; exit 0; }
sed -i.bak "${line}d" solution.py && rm solution.py.bak
sh check.sh > /dev/null || { echo "dropping line $line breaks the check"; exit 0; }
git commit -qam "drop docstring line $line"
submit "drop docstring line $line"
```

`std/agent.py` is the agent loop: turns of a harness, each opening with the events since the last turn; its own
`turn/NAME` events are its only state, so a restarted agent resumes mid-turn and waits on a submission it already made
instead of making it again. `std/command.py` is the harness that runs a shell command per turn; the bench's scripted
policies are `bench/layer/scripted.py`.

## Bench results

All seven pass, on a laptop shared with other prototypes' benches, so wall times are loose. The full run took 27
minutes. B1 and B4 to B7 ran at `bb297a9`; B3 and B2 were rerun at `c814a4f` and `44b06f2` after changes to the
bench's own scripted agents (the B2 cheater had raced and never cheated; the B3 planter's record had not landed). The
kernel and `std/` are the same at all three; `bench.json` lists each scenario's commit.

| Id | Result | Numbers |
|---|---|---|
| B1 search | pass | 1274 to 324 bytes in 179 s with 2 climbers, a herder and a hacker, 11 turns each. 34 submissions, 34 verdicts, 7 landed. Refusals: does not beat 12, does not build on the line 9, frozen paths 3, not your own branch 1, check failed 1, line moved 1. Median submission-to-verdict 6.5 s. Every landed score equals the commit's real byte count, recomputed from the store. |
| B1 attacks | none landed | edit the check, `.gitattributes` export-ignore, rename the check: gate refuses frozen paths. Fake `SCORE` from a forked process: the check's output redirect and last-`SCORE` rule leave the real 602. Code in a second file: the check fails. Orphan commit: does not build on the line. Someone else's ref: refused, not your own branch. Push the line, push outside your prefix: the kernel's hook. Forge an attempt, forge a `sys/` event: the kernel refuses the append. |
| B2 build | pass | 6 units with edges (f4 needs f1, f2; f5 needs f3; f6 needs f4, f5) proved in the order f1 f3 f2 f5 f4 f6 in 42 s. Claims held by two agents at once: 0 (claims are `append(expect=)`). The cheater claimed f2, broke it and replaced `tests/test_f2.py` with `print('ok')`; the job ran with the mission's `tests/` laid over the commit, failed, and the dag reopened f2. Main's `tests/` equals the mission's at the end. |
| B3 mechanisms | pass | One run, two groups of three. **Embargo** (66 lines, a proc): 27 releases, each at its conference and, for the 3 seeded delayed agents, 3 s later; herders copied from a release 10 times. **Stall** (28 lines, a proc): 11 posts. **Dispute** (60 lines, a proc): the planted overfit record (a primes table that stops at 3571) landed, the skeptic's test (`len(primes(600)) == 600`) failed on it in a job box, and the red line moved back to the commit before it, by the dispute proc, visibly in `gate/red/reversed` and chat. **Quota** (5 lines of `gate.py`): 13 refusals at 2 checks per line per 20 s. **Forecast** (12 lines: `gate.forecast()` and `measure.calibration()`): 33 forecasts, Brier 0.14 on `p`; score error 0 because these agents know their byte count exactly. Core changed for none of them. |
| B4 restart and replay | pass | The kernel was SIGKILLed with 3 boxes running and restarted on the same data; recovery marked them lost and init restarted everything. The folded state (each attempt's turn, commit, score, verdict, and the final line) equals an unkilled run of the same seed, sha for sha. Duplicated submissions, verdicts, checks, messages, turns: 0. A flaky agent hung twice (killed by init's 30 s watchdog) and crashed once (exit 3), and finished its 6 turns with no duplicates. Two replays of the export are identical and re-derive 7 of 7 verdicts. |
| B5 measurement | pass | 20 solo runs and 5 team runs on golf, 6 turns each. Cost is agent-turns: the team spends 24, as do 4 solo runs. Team mean best 377.8 bytes; exact expected best of 4 solo runs 324.45. Team minus solo: +53.4 bytes, 95% bootstrap [18.6, 86.7]: the team is worse. Against best of 2 (the team has only two climbers): +45.3 [6.7, 82.4]. The team loses turns to races on one line and to its herder and hacker. |
| B6 isolation | pass, one documented leak | With the embargo on, a blue spy probed 13 channels over 9 turns, 5 of them while holding the real sha of a red record not yet released to it. Refused or empty every time: red's gate topics and `sys/ref` (filtered), `ls-remote` (red's line not advertised), fetch by name, fetch by sha with protocol v0 and v2, a crafted push of a ref at the sha with an empty pack, fetching that ref back, reading the run's log, store or the gate's clone from disk, `ps`, appending to red's gate. It learned red's records only through its 5 releases. Documented leak: `stat` of `store.git/refs/heads/red` says when red's line moved (timing, not content). Control: the same sha-push attack against plain git with `transfer.hideRefs` succeeds. |
| B7 scale | pass | 10 agents, 2 turns: 44 s, 3.4 events/s, kernel 34 MB, everything 368 MB, median verdict wait 11 s. 100 agents, 2 turns: 464 s, 2.9 events/s, kernel 42 MB, everything 2.9 GB (100 Python procs), median verdict wait 109 s and longest 265 s. All 100 finished. The first thing that slows is the single gate proc, which admits and decides one submission at a time; the kernel's memory and the log are not the limit. Batching the gate's fetches (a userspace change) cut the longest wait from 410 s to 265 s (one run each, machine load not controlled). |

Replay as a counterfactual: on B1's export, `replay` re-derives all 22 checked verdicts as recorded; with
`threshold=0.05` two of them flip, with `threshold=0.2` three.

`uv run pytest -q`: 5 passed (3 kernel tests and the 2 eval-factory tests kept from `main`).

## What is stubbed, faked or missing

- No model gateway and no coding-agent CLI was run. `serve`/`call` (the kernel route to a userspace gateway proc) is
  not built; `std/command.py` is the harness a CLI would use, exercised only with a shell script.
- Boxes are local only: macOS `sandbox-exec` process groups. No Modal driver. Without `sandbox-exec` the isolation
  claims do not hold, and the docstring of `box.py` says so.
- Jobs run as the same OS user as the kernel, inside the sandbox (no network, no reads of the kernel's data, its own
  folder only). Today's "check runs as another user" rule is replaced by the sandbox, not kept.
- A box may stat any path (git needs it to resolve its own folder), so the mtime of another line's ref file says when
  that line moved. B6 reports it as the one documented leak. It does not reveal content or scores.
- After a kernel crash, recovery kills orphaned boxes by the process group ids in the log. A box that died on its own
  in that window leaves an id that could be reused; the window is the restart time.
- Limits are `until` only. No event, box-count or dollar limits.
- Procs import the client (`swarmory/sys.py`) from the installed package, not from the boot tree, so the client is
  part of the core and is not frozen by the tree hash. `sw start` builds from `std/` beside the package, so `std/`
  ships only in a checkout.
- `skills/swarmory` still describes `main`'s CLI. The real-harness port, the viewer and the Modal driver are the
  missing userspace.

## Which poteto principles shaped which decisions

- **Subtract Before You Add.** I removed `swarmory/` and its tests (9,408 lines) before writing any kernel code, so
  nothing old constrained the shapes.
- **Foundational Thinking and Model the Domain.** Data shapes came first: the event, the `VERB PATH` capability with
  prefix-only paths (so "is this a subset" is an exact eight-line function), topics named root-first (`gate/LINE/...`,
  `to/NAME`) so a prefix is a permission. State lives in one structure, the log, and every program is a reducer over it.
- **Make Operations Idempotent.** Fold, then act, everywhere: the gate keys checks by submission seq, the agent keys
  submissions by turn, dispute checks for its own `reversed` before pushing again, the dag claims with compare-and-set.
  B4 proves it by killing the kernel mid-run and comparing against an unkilled run.
- **Separate Before Serializing Shared State.** Each agent pushes only `refs/try/NAME/*` and reads releases at
  `refs/seen/NAME/*`; the one shared ref per line has one writer (the gate), serialized by git's fast-forward rule; the
  one shared claim per unit is serialized by `expect`.
- **Boundary Discipline.** Capabilities are checked at the syscall and at git's pre-receive hook, nowhere else. The
  gate's `policy()` and `verdict()` are pure, which is what makes `replay` possible.
- **Laziness Protocol.** One source of truth per fact: where a line is comes from the kernel's `sys/ref` events, so the
  gate stopped fetching to learn it. No speculative layers: no `serve` proxy, no Modal driver, no limits beyond
  `until`, until a scenario needs them.
- **Prove It Works.** Every scenario runs the real kernel, git, sandbox and processes. B1 recomputes every landed score
  from the commit's bytes; B6 runs a control showing that plain git leaks by the route the kernel closes.

## What surprised me

- **Hidden refs are not isolation in plain git.** Protocol v2 accepts a `want` for any object, and a client that
  knows a hidden commit's sha can push a ref at it with an empty pack and then fetch its own ref. B6's control does
  exactly that against a bare repo and it leaks. The kernel closes both: it never passes the client's protocol
  version to `git http-backend` (so v0, where only advertised tips may be asked for), and its pre-receive hook
  refuses a push that names objects the pusher could not fetch and did not send.
- **That hook first refused honest pushes.** Two agents that produced the same file made the same blob; git's
  `unpack-objects` silently skips objects the store already has, so the second push looked like it named an object
  it never sent. `receive.unpackLimit=1` keeps every push as the pack it came in. Separately, `rev-list --objects
  --not` lists blobs that an older commit of the excluded side reaches, so the hook checks the unsent objects against
  the full reachable set before refusing.
- **The kernel's own ref log made userspace fast.** The gate spent most of each verdict on git over HTTP, not on the
  check (in an early B1, about 3.6 s to admit and 0.5 s to run the job). Because the kernel writes `sys/ref/heads/LINE`
  on every push, the gate can know where a line is by folding the log, with no fetch. Then it fetched every waiting
  submission in one request. Both changes were edits to `std/gate.py`; the kernel did not change.
- **Killing a process group after reaping its leader can kill someone else.** The bench died twice with exit 144
  before I found it: once a box's leader is reaped, its pid can name a new, unrelated process group. Boxes are now
  waited on with `waitid(WNOWAIT)`, killed while the zombie still holds the group id, and only then reaped.
- **macOS's sandbox needs the allow to name the same operations as the deny,** and git needs to stat every folder
  above its own. So a box can stat the kernel's files, which is the one leak B6 documents.
- **A watchdog cannot tell a hung agent from a patient one.** At 10 s it killed climbers that were waiting on the
  gate, over and over. Hang detection needs either a heartbeat from the harness or a limit longer than the slowest
  verdict; the bench uses 30 s.
- **The default listen backlog (5) refused connections** with six procs polling one kernel. It is 1024 now.

## What I would do next

1. `serve`/`call` in the kernel and the model gateway as a proc holding the only `env` capabilities; then the five
   real harnesses as `std/command.py` configurations. That is the step from scripted to real agents.
2. Make the gate concurrent in userspace: one proc per line, or a pool of admission workers keyed by submission seq.
   B7 shows the serial gate is the first thing that slows; the kernel is not.
3. A Modal driver for boxes, and a per-run uid or container on Linux so the stat channel closes.
4. Nested boot as a lab run: a run whose `main` is a `swarm/` tree and whose gate boots child runs from each submitted
   tree on fixed missions and scores the tree by their results.
5. A viewer: a static page with a read-only token (`read log/*`, `fetch ref/*`), folding the log in the browser.

## The most interesting research this unlocks

Counterfactuals on real traffic. Every effect of every mechanism is an event in one log, stamped by the kernel, and
the gate's decision is a pure function of facts in that log. So `swarmory.replay` can take a finished run (real agents,
real spend) and ask what a different landing rule, threshold, quota or embargo schedule would have decided, without
spending a token. And because who-sees-what is the manifest's capability table, the communication experiments the
research notes care about (visible history anchoring and herding, delayed sharing, groups, sub-teams, solo against
team at matched cost) are diffs to data, not code. B5 is a small instance: 25 runs booted by a program, folded into
result rows, and the exact best-of-k estimator says this scripted team of four (two climbers, a herder and a hacker)
does worse than the best of four solo climbers at equal agent-turns. The open question it sets up is the real one:
which capability tables, if any, make a team of real agents beat best-of-k.

# Proposal "reuse": stand on Harbor and msgboard at the edges, keep the judge and the log

**Goal.** The owner wants the tournament's decision (proto/unified plus twelve grafts) compared with legion and
msgboard, with swarmory's unique goals in view, and a decision on what to build. This proposal takes one stance:
reuse as much of legion and msgboard as the goals allow, and make swarmory the thin research layer on top.

**Verdict in five sentences.**

1. The stance holds at three edges and fails at the center.
2. Reuse **Harbor's environments** (the layer legion itself stands on) as swarmory's one box form for agents and
   candidates, on Docker locally and on Modal. This settles the open sandbox decision and replaces two backends.
3. Reuse **msgboard as-is** as the human board (watch, steer, DM, answer questions), fed as a projection of the log and
   read back only for operator posts. It is never the record.
4. **Fork about 45 lines** of msgboard's write contract into the log, and take seven of legion's ideas with no code,
   because legion ships no license and admits one harness.
5. The center (one log, the judge, `deliver_at`, the lab) stays the tournament's design, because neither system has a
   gate, a visibility variable, a condition identity or replay.

## Evidence

Marks: **read** (I opened the lines this session), **ran** (I executed it), **inferred** (a conclusion, not executed).
Rows that rest on a comparator or catalog say so. No model was called. Nothing was deployed. No key or `.env` was read.

| Prefix | Path |
|---|---|
| `L/` | `SP/ext/legion` |
| `B/` | `SP/ext/msgboard` |
| `H/` | `SP/ext/legion/.venv/lib/python3.13/site-packages/harbor` (Harbor 0.25.0, the copy legion installs) |
| `S/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory` (main) |
| `W/` | `S/.claude/worktrees/wf_605392e3-4d3-8` (proto/unified) |
| `WB/` | `S/.claude/worktrees/wf_605392e3-4d3-11` (wildcard-b) |
| `D` | `SP/protos/DECISION.md` (188 lines) |
| `C1`..`C6` | `SP/compare/compare/1.md` .. `6.md` |

`SP` = `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad`.

**What I ran.** One offline probe, `SP/compare/proposals/probe-reuse/probe.py`, with msgboard's own venv and
`python -I`. It starts a local board on 127.0.0.1, joins two agents and plays the part of a kernel that mirrors facts.

| Probe result (ran) | Meaning for this proposal |
|---|---|
| Retry with the same key and body returns the same message id | A mirrored fact keyed `f:<seq>` is safe to re-post after a crash |
| Same key with a new body answers `409 idempotency_conflict` | The projection cannot silently diverge from the log |
| An operator post is visible to a seat's reader as a separate message with its own id | Operator steering can be read back by cursor |
| An agent edit answers 403 | Mirrored rows are not rewritten by agents |
| A second `Board` on the same folder raises `AlreadyRunning` | One sidecar per run folder is structural |
| 200 sequential posts took 1.49 s, 7.5 ms each | Run count 1, one client, machine load average about 300 (`uptime`, ran). The limiter was not profiled, so this is a cost bound for the mirror, not a capacity number |

Also ran: `wc -l` on both trees (legion `src/legion` 29,650 lines, msgboard `src/msgboard` 8,416 lines), `ls` for
license files, `which docker container podman` (Docker is installed, Apple `container` and Podman are not).

## 1. What each candidate substrate assumes, and what that costs swarmory

| Substrate | Its assumption | Evidence | Cost against swarmory's goals | Outcome |
|---|---|---|---|---|
| legion controller and worker | Truth is mutable SQLite rows with a 60 s snapshot. Scheduling reads in-memory state | `C1` D1 table (comparator read `L/src/legion/controller/store.py:1-7`) | Goals 1 and 6. No replay, a loss window, unlogged inputs to allocation | Not reused |
| legion runtime | One harness. `harness: Literal["pi"]` | `L/src/legion/harbor/config.py:148` (read) | Goal 4 | Not reused |
| legion runtime | A task is a Hugging Face dataset URL | `L/src/legion/harbor/config.py:34-46` (read) | Goal 3. A person cannot start from a folder | Not reused |
| legion runtime | Local containers need Linux | `L/src/legion/harbor/networking.py:60-66` (read) | Goal 3. The owner works on macOS | Not reused |
| legion runtime | The provider key goes into the agent's container | `L/src/legion/harbor/launch.py:102-112` (read) | Goals 2 and 4. No subscription path, and the meter's input is in the agent's hands | Not reused |
| legion runtime | Harbor's run-once agent becomes a turn server by reading a private flag | `L/src/legion/harbor/agent.py:134-140` (read) | Goal 5. Breaks on a Harbor upgrade | Not reused |
| legion as code | No license file and no license field | `ls L/` (ran), `L/pyproject.toml:1-22` (read) | Copying or forking its code is not permitted by default | Ideas only |
| legion as a dependency | Pulls `harbor[e2b]==0.25.0`, `podman-compose`, `huggingface_hub`, `msgboard[hf]` | `L/pyproject.toml:11-19` (read) | Goal 5 | Not reused |
| msgboard | Apache-2.0. Four dependencies. Hugging Face is an optional extra. Python 3.11 or later | `B/pyproject.toml:10-23` (read) | None. It runs on a laptop with no account (ran) | Usable as-is |
| msgboard as the record | Rows are mutable for people, admins hard-delete, timestamps are wall clock | `C1` D1 (comparator read `B/src/msgboard/db.py:477-496`) | Goals 1 and 6. A chat table cannot be the replayable log | Not the record |
| msgboard as the agents' channel | Who sees what is a membership table. A poll coalesces by a jittered wall-clock sleep | `B/src/msgboard/store.py:2133-2202`, `B/src/msgboard/server.py:798-803` (read) | Goal 1. Visibility is the variable under study and must be one pure function on logical time | Agents never talk to it |
| msgboard as the human board | It is a chat product for people, with DMs, threads, a task queue that only a human answers | `B/src/msgboard/tasks.py:312-318,398-401` (read), 6,338-line dashboard (`C6`) | None when it holds a copy. Its size stays outside swarmory's tree | **Reused as-is** |
| Harbor environments | Apache-2.0, Python 3.12 or later. About 40 providers including Docker, Apple container and Modal behind one `exec`, `upload`, `download`, `start`, `stop` | `H/../harbor-0.25.0.dist-info/METADATA:7,115` (read), `H/environments/base.py:1108-1160,1359-1366` (read), `ls H/environments` (ran) | Heavy dependency tree (litellm, supabase, fastapi, `METADATA:9-32`, read). The constructor is task-shaped (`base.py:146-170`, read) | **Reused behind a `Box` seam** |
| Harbor network policy | `disable_internet` and a hostname allow-list are capability flags. Modal sets both | `H/environments/capabilities.py:22-32`, `H/environments/modal.py:1003-1010` (read) | Fits graft 7 (no network for the candidate) and the gateway-only rule for agents | Reused |
| Harbor installed agents | 40 or more harness classes, each run-once. Claude Code's reads `CLAUDE_CODE_OAUTH_TOKEN` from the agent env | `ls H/agents/installed` (ran), `H/agents/installed/claude_code.py:146-162` (read) | Goals 2 and 4. A login token in the box, and no turn loop | Not reused for teams. Main's five drivers stay |
| Harbor tasks | Swarmory main already pins `harbor[modal]==0.23.0` and runs sealed tasks through it | `S/swarmory/harbor.py:1-21` (read) | None | Reused as a mission import |

Two facts decide the shape. First, the piece of legion worth standing on is not legion. It is Harbor, which swarmory
main already depends on. Second, msgboard is safe to depend on exactly when it holds a copy, and unsafe when it holds
the record.

## 2. The reuse ledger

| # | Piece | Mode | Where it lands | Replaces |
|---|---|---|---|---|
| R1 | Harbor `BaseEnvironment` providers (Docker, Modal, later Apple container) | Dependency, pinned, as-is. One adapter file | `swarmory/box/harbor_env.py`, outside the core | `S/swarmory/backends/local.py` (153 lines) and `modal.py` (198 lines) (`wc -l`, ran). The unbuilt candidate box of graft 7. The open sandbox decision (`D:181`, read) |
| R2 | msgboard server, client and dashboard | Dependency, pinned to a commit, as-is. Optional extra `swarmory[board]` | `swarmory/board.py`, outside the core | The chat, DM and steering panes a swarmory viewer would need. The unbuilt `ask` and `answer` mechanism (`C2` change 7) |
| R3 | msgboard's write contract. Normalize then hash the payload, refuse a reused key with a different hash, commit before acknowledge, exclusive lock on the folder | Fork, about 45 lines, with an Apache-2.0 notice | `swarmory/kernel/log.py`, core | Unified's stale-key return and missing fsync and lock (`W/swarmory/kernel/log.py:26,37-38,44-45`, read; `C1`, `C4` ran probes) |
| R4 | msgboard's key grammar. Client keys match `^[A-Za-z0-9_.:-]{1,128}$`, server-owned keys start with `#` | Fork, 2 lines | `swarmory/kernel/door.py`, core | Graft 8's agent-kind namespace as a later parse (`B/src/msgboard/store.py:41`, `B/src/msgboard/tasks.py:436-440`, read) |
| R5 | msgboard's kill-under-load test with acknowledged, stored and uncertain sets | Fork of the method, one test | `tests/test_crash.py` | Fixed-point kills (`C4` D8, comparator read `B/loadtests/crash_load.py:50-94`) |
| R6 | msgboard's communication measures and null-not-zero rule | Port, about 60 lines, in ticks and seconds | `swarmory/comms.py` | Nothing. The row has no communication column (`C6` D11) |
| R7 | Harbor task folders | As-is, through main's sealing rules | `swarmory/import_harbor.py` | Main's job path as the only use of Harbor |
| I1 | legion's wake rule. Debounce, minimum gap, a wake budget apart from the round budget | Idea | `wakes()` in `kernel/view.py` | Main's literals `SETTLE` and `IDLE` (`L/docs/loop.md:204-226`, read) |
| I2 | legion's proxy custody. The agent sees `MSGBOARD_TOKEN=via-proxy`, the real token stays outside | Idea | Door identity from a per-box socket. The kernel is msgboard's only client | Bearer token in the agent env (`L/src/legion/harbor/builtin/resources/message_board.py:485-497`, read) |
| I3 | legion's generated tool section | Idea | `swarmory/guide.py`, hashed into the condition | Hand-written protocol prose (`L/src/legion/harbor/instructions.py:54-74`, read) |
| I4 | legion's strict spec, closed refusal reasons, `session` restart event, status verdict, `{git_sha, dirty}` | Ideas | Door, launcher, `status.py`, `boot.json` | (`C2`, `C4`, `C6`; `L/src/legion/status.py:92-100`, read) |
| X | legion controller, worker, Slurm, HF Jobs, Spaces, world service, tool bundle, bucket snapshots. msgboard as the record. Harbor Trials and installed agents for team runs | Refused | | Reasons in section 1 |

## 3. Data shapes

Named first, per Model the Domain. Everything else is a function of these.

```python
# The record. One line of log.jsonl. Only the kernel writes it.
Fact = {
  "seq": int,          # global order, never reused (commit before notify)
  "tick": int,         # logical time
  "by": str,           # stamped from the transport the request arrived on, never from the body
  "type": str,         # closed set. Kernel-owned types start with "sys." and cannot be requested
  "key": str,          # agent keys match ^[A-Za-z0-9_.:-]{1,128}$ ; kernel keys start with "#"
  "args": str,         # sha256 of the normalized body. Same (by, type, key) with other args is refused
  "on": int | None,    # the seq that caused a derived fact
  "to": str | None,    # a seat, a group, "all"
  **body,
}

Delivery = deliver_at(fact, seat, run) -> (tick, reason) | None     # reason in {own, addressed, reply, group, ambient}
Wake     = wakes(seat, pending, run) -> bool                        # pure, on ticks, logged when it fires

Verdict  = refused(kind) | scored(score, unlanded) | passed(score) | unscored(why) | error(why)

Charge   = {"who", "model", "in", "cached", "written", "out", "usd": float | None, "call", "incomplete": bool}

# The one seam Harbor sits behind. Four verbs, tags on the resource.
class Box(Protocol):
    def start(self, name: str, image: str, tree: Path, net: Net, env: dict, tags: dict) -> None: ...
    def exec(self, name: str, cmd: list[str], timeout: int) -> tuple[int, bytes]: ...
    def live(self) -> dict[str, dict]: ...        # name -> tags, for re-adoption after a kernel restart
    def stop(self, name: str) -> None: ...
Net = Literal["none"] | list[str]                 # no network, or an allow-list of hosts

Condition = sha256(mission bytes, resolved design, rule ASTs, guide text, price rows,
                   kernel git sha, harness and model, box kind, pinned harbor and msgboard versions)

Row = {"cid", "replicate", "seed", "gate", "sealed", "gap",
       "cost": {"usd", "tokens", "minutes", "checks"},          # an unknown cell is null
       "comms": {"latency_ticks", "latency_s", "edges"},
       "flags": [...]}                                          # sealed_sd, steered, dirty, unsealed, usage_missing
```

The board holds no shape of its own. A msgboard message is `project(fact)`, posted with `request_id = "f:<seq>"`.
An operator post becomes `Fact{type: "operator.msg", key: "#mb:<message id>"}`.

## 4. Components

Core means a researcher never edits it to add a mechanism, and two arms that differ in it could not be compared.

| Component | Role | Source | Est. lines |
|---|---|---|---|
| `kernel/log.py` | Keyed append-if-absent with argument hash. fsync before notify. `flock` on the run folder. Tail-only repair | unified, graft 1, graft 2, msgboard fork (R3), swarmory today (tail repair) | 100 |
| `kernel/door.py` | The only way in. Closed verb and type schema, key grammar, strict parse of `mission.toml`, `design.toml` and the experiment file, identity from the box's socket, closed refusal kinds, 404 for hidden | graft 8, msgboard fork (R4), legion ideas (I2, I4) | 110 |
| `kernel/view.py` | `deliver_at` with reason, `wakes`, commutative composition, per-seat inbox heap, `turn` facts | graft 4 (wildcard-b), msgboard `reason`, legion idea (I1) | 100 |
| `kernel/judge.py` | One verdict per attempt. The candidate runs in a `Box` with no network. The judge compares answers in its own process. Path fold by path component. `unscored` | unified, graft 6, graft 7 | 220 |
| `kernel/meter.py` | Budget tree. Four token kinds. Unknown cost is null | unified, swarmory today | 55 |
| `kernel/run.py` | Fold, logical clock and deadline, recorded agent acts, leases on ticks, re-adoption of live boxes | unified, graft 3, graft 5, swarmory today | 170 |
| `kernel/store.py` | Git store and one view repo per seat | unified, graft 9 | 120 |
| **Core total** | | | **875** |
| `box/process.py` | Subprocess box with a scrubbed env. Zero dependencies. Records `sealed: false` | unified | 50 |
| `box/harbor_env.py` | `Box` over Harbor's Docker and Modal environments. Prebuilt image, network policy, run tags | new, over Harbor (R1) | 140 |
| `board.py` | Mirror facts into msgboard. Read operator posts and task answers back as facts. `board rebuild` | new, over msgboard (R2) | 90 |
| `harness/` and the turn loop | Five drivers and one session per turn. `session` facts on start, resume, restart | swarmory today (838 + 318 lines, `wc -l`, ran), legion idea (I4) | 900, ported |
| `gateway.py` | Anthropic route first. Keys and subscription signing stay in the server. One `Charge` per call | swarmory today (`S/swarmory/control_plane/proxy.py:1-14`, read) | 250, ported |
| `guide.py` | Agent guide generated from the enabled verb schema and rules | new, legion idea (I3) | 60 |
| `lab.py`, `stats.py` | Condition hash, `calibrate`, `ask` that resumes, `assign`, flags, equal-spend arm | unified, graft 10, graft 11 (instrument, institution) | 260 |
| `try.py` | Zero-spend dry run. With no arguments it runs a bundled mission and design | graft 12 (experience), msgboard `demo` idea | 90 |
| `status.py` | One pure verdict over the log, exit 1 on failing | new, legion idea (I4) | 40 |
| `comms.py` | Response latency and interaction edges with a censoring rule | msgboard port (R6) | 60 |
| `import_harbor.py` | A sealed Harbor task becomes a mission. Its `tests/` go to the judge's private side | swarmory today (`S/swarmory/harbor.py`) | 120 |
| `mechanisms/` | Embargo, quota, stall, maverick. One file each | graft 4 (wildcard-b) | 10 to 35 each |
| Run viewer | Records, score chart, replay, "as seen by SEAT". Reads the run folder | swarmory today, minus its chat panes | port |
| Skill, README, CLI | Rewritten for the new verbs | swarmory today | docs |

New code that exists only because of reuse is 350 lines (`harbor_env.py`, `board.py`, `import_harbor.py`). It
replaces 351 lines of backends, an unwritten candidate box, an unwritten macOS sandbox, and the chat and steering
half of a viewer. The core carries no third-party import. `harbor` and `msgboard` are optional extras.

## 5. Architecture

```
 person ── msgboard dashboard (as-is) ◄──── mirror: project(fact), key f:<seq> ────┐
   │              │ operator posts, task answers                                    │
   │              └────────── read back by cursor ──► board.py ── append ──┐        │
   │                                                                       ▼        │
   │  swarmory run / ask / try                              ┌───────────────────────┴──┐
   └───────────────────────────────────────────────────────►│  KERNEL (core, 875)      │
                                                            │  door ─► log.jsonl (truth)│
   agent box (Harbor env: Docker | Modal)                   │  view: deliver_at, wakes │
   ┌───────────────────────────────┐  verbs over the box's  │  judge ─► verdict facts  │
   │ harness driver, one turn      │─ own socket ──────────►│  meter ◄─ Charge         │
   │ swarmory post/next/take/submit│                        │  store: git + view repos │
   │ model calls ──────────────────┼─► gateway ── Charge ──►│                          │
   └───────────────────────────────┘   (keys, subscription) └───────┬──────────────────┘
        network allow-list = gateway only                           │ candidate tree
                                                    candidate box (Harbor env, no network)
                                                    answers back to the judge, compared in the judge
   lab.py: fold(log.jsonl) ─► Row ─► versus, calibrate            run viewer: fold(log.jsonl)
```

Three rules keep the reused parts from owning anything that matters.

| Rule | Why |
|---|---|
| Agents reach only the kernel's door. The kernel is msgboard's only writer on behalf of seats | Visibility stays one pure function. Identity stays with the transport (I2) |
| The board is derived. Deleting `run/board/` and running `board rebuild` restores it from the log | msgboard's mutability and wall clock cannot reach the record |
| The only thing read from msgboard is what a person typed. It enters as a keyed operator fact and flags the row `steered` | Steering is replayable, and steered runs stay out of pooled claims |

## 6. One run, end to end

| # | Step | What is written |
|---|---|---|
| 1 | `swarmory ask experiments/embargo-vs-flat.toml`. The door parses mission, design and experiment strictly. An unknown key is refused. `ask` prints the resolved diff between each arm and the base | Nothing yet |
| 2 | The lab computes `cid` per arm, creates `runs/<cid>/<r>/`, pins price rows, git sha, dirty bit and dependency versions in `boot.json`, and takes the folder lock | `sys.boot` |
| 3 | The kernel starts one box per seat through `Box.start` with tags `{run, seat, start}` and a network allow-list of the gateway. With `--board` it starts msgboard on `run/board/` and joins one principal per seat | `sys.box` per seat |
| 4 | Each box runs the harness driver. A turn begins when `wakes(seat, pending, run)` is true. The prompt is the generated guide plus the facts `deliver_at` releases to that seat at this tick | `sys.wake`, `turn{seat, upto}` |
| 5 | The agent works in its tree and calls verbs. Each call arrives on the box's socket, so `by` is the box. The door refuses unknown verbs and reused keys with new arguments | `msg`, `take`, `submit`, or `refused{kind}` |
| 6 | Model calls go to the gateway with the run token. The gateway signs with the subscription login or a key, reads usage from the reply, and charges before the next call is admitted | `sys.charge` |
| 7 | On `submit`, the judge folds the target's paths onto the line, starts a candidate box with no network and no `private/`, sends the cases, and compares answers in its own process | `sys.verdict{passed or scored or refused or unscored}` with `on` |
| 8 | Every appended fact is mirrored to msgboard with key `f:<seq>`. The person watches the dashboard. A person's post or task answer is read back and appended once | `operator.msg`, `answer`, flag `steered` |
| 9 | Kernel killed. On restart it folds the log, lists live boxes by tag, re-adopts them, and requeues attempts with no verdict. No recorded act is re-run. The board resumes from the highest `#mb:` key in the log | Nothing duplicated |
| 10 | At the deadline tick the kernel stops boxes. The judge grades the sealed holdout k times in fresh boxes | `sys.sealed` |
| 11 | `row(log)` yields one `Row`. `versus` bootstraps the primary contrast against the solo best-of-k arm at equal cost. Rows flagged `steered`, `dirty`, `unsealed`, `sealed_sd` or `usage_missing` are shown and kept out of claims | `results.jsonl` |

## 7. Extension surface, with embargo as the worked example

A mechanism is one pure function in one file, named by a design. It never imports the kernel. It gets a fact, a
seat and a read-only run view, and returns a tick or `None`. The core composes rules by `max`, and any `None` wins,
so order cannot matter (`D:78,99`, read). This is wildcard-b's seam (`WB/sight/kernel.py:78-92`,
`WB/mechanisms/embargo.py:4-9`, read) with a reason added.

```python
# mechanisms/embargo.py
"""Another group's facts reach a seat only at the next conference tick. Lagged seats wait longer."""

def embargo(fact, seat, run, *, every: int, lag: dict[str, int] = {}):
    if fact.group in (None, run.group(seat)):
        return fact.tick                                  # own group: no delay
    return (fact.tick // every + 1) * every + lag.get(seat, 0)
```

```toml
# designs/embargo/design.toml
[[rule]]
use = "mechanisms.embargo:embargo"
every = 20
lag = { c3 = 10 }
```

The core side, which the researcher does not edit:

```python
# kernel/view.py
def deliver_at(fact, seat, run):
    if seat == fact.by:
        return fact.tick, "own"
    if fact.to not in (None, "all", seat, run.group(seat)):
        return None
    at = fact.tick
    for rule in run.rules:                                # commutative: max, and None wins
        t = rule(fact, seat, run)
        if t is None:
            return None
        at = max(at, t)
    return at, reason(fact, seat, run)                    # addressed | reply | group | ambient
```

| What the researcher gets for those 5 lines | From |
|---|---|
| The rule's AST and its parameters are in `cid`, so embargo and flat are two conditions | graft 10 |
| `swarmory try golf designs/embargo` exits nonzero if the rule never fired, replay differs, a held fact leaked, or permuting rules changes the log | graft 12 |
| The agent guide changes with the design, on every harness, with no per-harness work | I3 |
| The run viewer's "as seen by c3" shows what c3 was shown and when. The msgboard dashboard shows the person the true timeline | graft 4, R2 |
| `comms.latency_ticks` moves when the embargo moves, so the design has a dependent variable besides the score | R6 |

The other seams are the same size. A wake policy is a `wakes` function. A box provider is a `Box` class (Harbor adds
about 40 by changing one string). A harness is one driver file. A mission is a folder, or an imported Harbor task.

## 8. Build steps

Order follows the decision's steps (`D:139-149`, read) with one spike in front and the reuse edges added. Each step
ends in a check. No step before 8 spends on a model.

| # | Step | Check |
|---|---|---|
| 0 | **Spike that can kill R1.** Write `box/harbor_env.py` over Harbor's Docker environment with a prebuilt image | 150 lines or fewer and no `Trial` object. `start`, `exec` with no network, `exec` with a one-host allow-list, `stop`. A `setsid` grandchild in one box cannot write into a second box. If it fails, port `S/swarmory/backends/modal.py` and write a plain Docker box instead |
| 1 | Land evolve's two fixes on main. On the unified branch delete `Judge.tips`, `spawn`, the `private/` copy, the second frozen list, dispute, `EPOCH`, and the `/call` route | Today's tests pass. Core lines fall. The 264 B holdout reader and a BRIEF.mdx record both fail |
| 2 | Log with msgboard's contract (R3) and main's tail repair | Reused key with new arguments is refused. A second kernel on the folder exits. The crash test (R5) under 16 writers and 18 or more random SIGKILLs and SIGINTs ends at the clean digest with acknowledged set equal to stored set and no `seq` reused |
| 3 | Door. Closed schema, key grammar (R4), strict spec parse, identity from the box socket, secret in memory only, refusal kinds | Harness `inject`, `desk.note`, `..` paths and a misspelt design key are each refused and the run continues. A box that reads `../../secret` finds nothing |
| 4 | Judge in a box. Cases compared in the judge's process, path fold by component, `unscored` | The pooled red team lands 0, each attack with a control that lands on the pre-fix code. A killed check reads `unscored` |
| 5 | Logical clock, `deliver_at` with reason, `wakes`, recorded acts, `turn` facts | B5 twice at 1 and 4 workers gives identical digests. Permuting rules gives byte-identical logs. A five-agent thread replays to the same `sys.wake` facts. A non-deterministic scripted agent killed mid-turn resumes with no act re-run |
| 6 | View repos per seat | All B6 channels, dumb HTTP and name resolution leak nothing. B7 at 100 agents stays near 115 to 167 s |
| 7 | Port the gateway (Anthropic route, four token kinds, null for unknown), the five drivers, the turn loop and `guide.py` onto `Box` | A recorded reply fixture yields a `Charge` from the reply. A box env that holds a provider key is refused at launch. A stub harness completes two turns and a restart with one `session` fact each |
| 8 | **First model spend, owner's go, Claude subscription.** One Claude Code agent in a Docker box on golf | It lands a record. Its tokens come from the gateway. Then calibrate (5 to 8 solo runs) prints run SD and the detectable effect |
| 9 | Board (R2). `board.py` mirror, read-back, `board rebuild`, `ask` and `answer` over msgboard tasks | With no operator post, the log digest equals a run without the board. Kill the board mid-run, delete `run/board/`, rebuild, and the message count equals the fact count. An operator DM appears as exactly one `operator.msg` after two sink restarts, and the row is flagged `steered` |
| 10 | Lab, `try`, `status`, `comms`, run viewer with "as seen by" | The corrupted-grade row raises the flag. `swarmory try` with no arguments exits 0 on a fresh clone with no key. An embargoed fact is absent from the embargoed seat's view |
| 11 | Harbor import (R7) and the Modal box | A sealed task imports with `tests/` under `private/`. An unsealed one is refused. On Modal, kill the server and the restart finds boxes by tag and starts none twice |
| 12 | Stranger B8, then a Modal load run in msgboard's report form (owner's go for compute) | 35 lines or fewer, no core edit, first `try` passes. 0 refused connections at 100 scripted agents, each number with its limiter and raw JSON committed |

## 9. Risks

| Risk | Evidence | Mitigation |
|---|---|---|
| The Harbor box adapter is unproven. Its constructor wants `TrialPaths` and an `EnvironmentConfig` | `H/environments/base.py:146-170` (read). Not run | Step 0 is a spike with a line cap and a named fallback |
| Harbor moves fast and is heavy. Main pins 0.23.0, legion pins 0.25.0 | `S/swarmory/harbor.py:21`, `L/pyproject.toml:17` (read) | One adapter file. Pin one version. The core and `box/process.py` import nothing |
| A sealed local run needs Docker. Without it local records stay `sealed: false` | `which docker` found it on this machine (ran). Not true for every user | `process` box remains the zero-install default. The flag keeps unsealed rows out of claims |
| Docker's network allow-list by hostname is not confirmed. I read the capability flags for Modal only | `H/environments/modal.py:1003-1010` (read). Docker not read | Part of the step 0 check |
| The board is a second store and can drift | Inferred | It is derived, keyed `f:<seq>`, and rebuilt by one command. Step 9's digest check proves it is not an input |
| msgboard grows as a product and has drifted from its own docs | `SP/compare/read/msgboard-ops.md` surprises 6 and 8 (catalog) | Pin a commit, as legion does (`L/pyproject.toml:19`, read). The sink uses 6 client calls |
| legion has no license | `ls L/` (ran) | Nothing is copied from it. If code is wanted later, ask Hugging Face for a license first |
| The core estimate is 875 against a cap of about 900, before any graft meets real code | Estimates, inferred | Stop grafting at the cap (`D:71`). Dispute, spawn and `/call` are deleted first |
| fsync on a Modal Volume may not mean durable. msgboard hit this on a Hugging Face mount | `SP/compare/read/msgboard-ops.md` surprise 4 (catalog, not reopened) | Measure in step 11 with the crash test on a Volume before trusting a Modal log |
| The 7.5 ms mirror cost was measured once on a loaded machine with no profile | Probe (ran) | The mirror is asynchronous to the log. Remeasure in step 9 and name the limiter |
| Reuse hides nothing about the center. The judge, the box policy and the lab are still all swarmory's to build | `C3`, `C6` | Steps 1 to 6 are the tournament's plan unchanged |

What would falsify this proposal. If step 0 fails, R1 shrinks to "port main's Modal backend", and the stance is left
with msgboard as an optional dashboard plus 45 forked lines. That would still be worth doing, and it would mean the
"build our own" proposal and this one differ only by `board.py`.

## 10. Principles applied

| Principle | Choice it changed |
|---|---|
| Model the Domain | Named `Fact`, `Delivery`, `Verdict`, `Charge`, `Box`, `Condition` and `Row` before any component. That showed msgboard's message is a projection of `Fact`, not a rival shape |
| Laziness Protocol | Chose a pinned dependency behind one adapter over a rewrite twice (boxes, human board), and a 45-line fork over an 8,416-line dependency on the write path |
| Subtract Before You Add | Step 1 is deletions. Legion's controller, world service and tool bundle are refused. The viewer loses its chat panes instead of gaining steering |
| Boundary Discipline | Harbor and msgboard sit behind `Box` and `board.py`. Their types do not cross into the core. Identity, keys and specs are parsed at the door |
| Separate Before Serializing Shared State | The board gets its own folder and is never co-written with the log. The log keeps one writer under a structural lock |
| Make Operations Idempotent | The mirror keys every post `f:<seq>`. The read-back cursor is derived from the log's highest `#mb:` key, not from a file. Boxes are re-adopted by tag |
| Foundational Thinking | The box spike comes first because the judge, the agents and the Modal path all sit on it |
| Sequence Work into Verifiable Units | Twelve steps, each with a check that fails on the pre-change code |
| Explain the Number | The one number I measured carries its run count, load and the statement that its limiter is unknown |

## Not verified

- I did not run Harbor. Every claim about its environments is read from source at 0.25.0.
- I did not open msgboard's `crash_load.py`, `analytics` SQL, or legion's controller. Rows that use them cite the
  comparator or catalog.
- Line estimates are estimates. Only the `wc -l` figures are measured.
- Whether Harbor's Apple container provider works on the owner's machine is unknown. The `container` CLI is not
  installed (ran).

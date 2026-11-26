# Proposal: the tournament decision, revised by legion and msgboard

## Goal

The owner wants to decide what swarmory builds next. The starting point is the tournament's pick, `proto/unified`
plus twelve grafts. The owner asked that legion and msgboard be pulled down and compared design by design, with
swarmory's own goals in view. This proposal takes the architect's stance. It keeps what the bench proved, replaces
what legion or msgboard do better, adds what the decision left out, and names what it drops. A later step turns the
chosen design into an architecture diagram and an HTML page.

## Short answer

Build unified plus the twelve grafts, with five revisions and four additions.

| Kind | Change | Source |
|---|---|---|
| Revise | The log gets a durability contract: fsync before any reader or caller sees a fact, an exclusive lock on the run folder, torn-tail repair in place, and a key scoped by (author, kind, key) whose normalized-argument hash must match or the write is refused | msgboard, swarmory today |
| Revise | `deliver_at` returns a reason as well as a tick, and a second pure rule, `wakes`, decides when a delivery starts a turn. Both use the same algebra (max, with any `None` winning) | legion, msgboard |
| Revise | Refs follow facts. A commit is readable by a seat only once a fact naming it has been delivered to that seat. This makes `deliver_at` the one visibility structure, and the capability table covers acts only | new, from graft 4 and graft 9 |
| Revise | The judge owns the score. A mission is data (paths, frozen set, cases, a metric from a closed set). The judge runs the candidate in a box and compares answers in its own process. `gate.py` stays as an escape hatch that also runs in the box | unified golf gate, the decision's "missions as data" avenue, legion |
| Revise | One strict door. Unknown keys in any spec, unknown verbs, unknown fact kinds and agent-written kernel kinds are refused with a closed refusal kind | legion, msgboard, graft 8 |
| Add | A real agent path. Port today's harness drivers, the turn loop and the gateway onto the new kernel, subscription first | swarmory today |
| Add | Provenance in the condition hash: kernel git sha and dirty bit, pinned prices, the generated agent guide, harness and model | legion |
| Add | Result-row columns for communication (response latency in ticks, interaction counts) with msgboard's censoring rule, and null, never zero, for anything unknown | msgboard |
| Add | `swarmory try` with no arguments runs a bundled mission and design with no model and no key, and fails loudly | msgboard `demo` |

Nothing in either reference system displaces unified's core. Neither has a gate during the run, a condition hash, a
holdout, a replayable log or a mechanism seam that replays (C1, C3, C4; read). Their value is in the boundary rules
around a store and in two measured lessons about wakes and comms budgets.

## Evidence marks and prefixes

**read** means I opened the lines this session. **ran** means I executed it this session. **inferred** is my
conclusion from read code. No model, key, token, Modal, Hugging Face or Slurm call was made.

| Prefix | Path |
|---|---|
| `U/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-8` (proto/unified) |
| `WB/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-11` (wildcard-b) |
| `S/` | `/Users/vivektrivedy/Documents/agent_projects/swarmory` (main checkout, read with `sed`) |
| `L/` | `SP/ext/legion` at `e04645b` |
| `B/` | `SP/ext/msgboard` at `00a98fe` |
| `D` | `SP/protos/DECISION.md` |
| `C1` to `C6` | `SP/compare/compare/1.md` to `6.md` |

`SP` is `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad`.

What I ran. A probe of unified's log at `SP/compare/probe-arch/probe.py`, with `python3 -I`. Output:

```
reused key with new args returns score 10 and raises nothing
body carrying seq and by gets seq 2 by agent-1
units/f1.py.x counts as inside units/f1.py: True
```

So the envelope is protected, a reused key silently returns a stale verdict, and the judge's path match has no
component boundary (`U/swarmory/kernel/log.py:37-38`, `U/swarmory/kernel/judge.py:130`; read and ran). `grep -c
fsync` over `U/swarmory/kernel/{log,run,__main__}.py` gives 0 for each (ran).

## What the bench proved, and is kept

| Kept | Bench evidence (as the decision records it) | Code I read |
|---|---|---|
| The judge compares answers in its own process | 0 of 12 gate attacks landed on unified; every other tested base had a forgery land (`D:12-15`, read) | `U/missions/golf/private/gate.py:37-56` measures size first, runs the candidate with `-I` on stdin cases, compares here (read) |
| One append-only log, state as a fold | 2 SIGKILLs left 9 of 9 state parts equal on unified; instrument 4 SIGKILLs byte-identical (`D:24-25`, read) | `U/swarmory/kernel/run.py:47-50` folds the log at start (read) |
| Kernel-stamped envelope | Envelope overwrite found in three prototypes (`D:76`, read) | `U/swarmory/kernel/log.py:41-43` strips stamps from the body (read and ran) |
| Logical time | 3 identical digests at 4, 4 and 1 workers (`D:77`, read) | not yet in unified; `U/swarmory/kernel/run.py:179` still uses `time.time()` (read) |
| `deliver_at` composed by max with `None` winning | Embargo in 6 lines; order-dependent rivals 0 of 8 against 8 of 8 by filename (`D:78`, read) | `WB/sight/kernel.py:78-92`, `WB/mechanisms/embargo.py:4-9` (read) |
| Agent acts are recorded input; agents are never re-run | B4 byte-equal at both kill points; re-run model gave Divergence at 3 (`D:79`, read) | not yet in unified |
| Path fold and unlanded scoring | Frozen edits, `.gitattributes`, rename and orphan attacks inert (`D:80`, read) | not yet in unified |
| The lab and `try` | Calibrate printed detectable effects; a stranger's B8 passed `try` first time (`D:84-86`, read) | `U/swarmory/lab.py:24-45` (read) |

## The data shapes

Named first, because every component is a function over these.

```python
# One line of log.jsonl. The only truth of a run.
Fact = {
  "seq": int,            # kernel-stamped, global, never reused (fsync before any reader sees it)
  "tick": int,           # logical time; advanced only by a kernel `sys/tick` fact
  "by": str,             # kernel-stamped from the caller's verified token, never from the body
  "kind": Kind,          # closed set; kernel kinds live under "sys." and "judge.", which no agent may write
  "key": str | None,     # idempotency key, scoped by (by, kind, key)
  "args": str | None,    # sha256 of the normalized body; a reused key with a different hash is refused
  "on": int | None,      # seq of the fact that caused this one (derived facts only)
  "to": str | None,      # a seat, a group or "all" (agent posts only)
  "group": str | None,   # the author's group, for visibility rules
  **body,                # kind-specific fields, parsed at the door
}

Delivery = (tick: int, reason: Literal["self", "addressed", "reply", "group", "ambient"])

# The four researcher hooks. Each is optional, pure, and reads only facts and the run's fold.
sees(fact, seat, run)   -> int | None          # earliest tick this seat may see this fact; None hides it
wakes(seat, pending, run) -> int | None        # earliest tick a turn may start for these deliveries; None holds
refuse(act, run)        -> Refusal | None      # Refusal = (kind: str, text: str)
emit(fact, run)         -> list[dict]          # derived facts; each gets `on=fact.seq` and a key

Verdict = refused(kind, why) | scored(score, unlanded: bool) | passed(score) | unscored(why) | error(why)

Mission = {
  "target": [{"id", "paths", "frozen", "needs", "better", "delta",
              "metric": Literal["bytes", "cases", "pass", "seconds"],
              "runner": str,                   # how the box calls the candidate on one case
              "cases": "private/cases.jsonl",  # never inside the candidate's box
              "holdout": "private/holdout.jsonl",
              "gate": str | None}]             # escape hatch: a gate program, also run in the box
}

Charge = {"call", "seat", "model", "input", "cached", "written", "output", "usd": float | None, "incomplete": bool}

Condition = sha256(resolved mission, resolved design, budget, seconds,
                   kernel git sha, dirty, prices, guide hash, harness name and version, model id)

Row = {cid, replicate, gate, sealed, gap, cost: {usd, tokens, checks, minutes}, comms: {...},
       flags: {"sealed_sd", "cost_unknown", "steered", "dirty", "unsealed", "session_restarted"}}
```

A row with any flag set is reported and kept out of pooled claims. That is one rule, applied once in the lab.

## Architecture

```
  person or agent
    |  swarmory try | run MISSION DESIGN | ask EXPERIMENT | status | view
    v
+---------------------------------------------------------------------------------------------+
| lab (outside core): strict parse -> Condition hash -> run folder -> launcher -> row(folder) |
+---------------------------------------------------------------------------------------------+
    | run folder: boot.json  mission/  design/  log.jsonl  store.git  views/<seat>.git  server.lock
    v
+================================ KERNEL (core, ~890 lines) ==================================+
|                                                                                             |
|  door.py ---- parse verb, kind, paths, spec; closed refusal kinds; token -> `by`            |
|     |                                                                                       |
|     v                                                                                       |
|  sight.py --- mechanisms: refuse (any refuses) -> append -> emit (sorted union)             |
|     |           sees (max, None wins) -> per-seat inbox heap -> wakes (max, None wins)      |
|     v                                                                                       |
|  log.py ----- keyed append-if-absent, args hash, fsync, flock, tail repair, one writer      |
|     |                                                                                       |
|     +--> judge.py -- path fold -> charge check -> box.py runs candidate -> compare here     |
|     |                -> Verdict fact -> line moves -> refs follow facts                     |
|     +--> store.py -- bare store + per-seat view repos filled only on delivery               |
|     +--> meter.py -- budget tree on usd, tokens, checks, minutes; unknown is null           |
+=============================================================================================+
    ^ HTTP verbs: next, post, push/fetch (git), submit, status        ^ charges
    |                                                                 |
+---+---------------------------+                         +-----------+------------------+
| seat box (one per agent)      |                         | gateway (outside core)       |
|  worker turn loop             |---- model calls ------->|  subscription first, keys    |
|  harness driver: claude_code, |                         |  never in a box; 4 token     |
|  codex, pi, deep_agents, cmd  |                         |  kinds; pinned prices        |
|  generated guide (hashed)     |                         +------------------------------+
+-------------------------------+
   launcher + backends (local process or sandbox, Modal sandbox); boxes outlive the kernel
```

## Components

"Core" is the decision's line (`D:53`, read): a part is core if two arms that differ in it could not be compared,
or if an agent could game the run through it.

| Component | Role | Source | Core | Est. lines |
|---|---|---|---|---|
| `kernel/log.py` | Append-if-absent on (by, kind, key) with normalized args hash, refuse on mismatch. Stamps `seq, tick, by, kind, on`. fsync before notify. `flock` on `server.lock`. Torn-tail truncate in place | unified `log.py` (60), graft 1 instrument, graft 2 kernel, msgboard `store.py:1271-1314` and `server.py:199-204`, swarmory today `team.py:51-75` | yes | 95 |
| `kernel/door.py` | Closed verbs and fact kinds, kernel namespace by grammar, strict spec parse (unknown key refused), path normalization and component match, capability check for acts, closed refusal kinds | graft 8, unified `caps.py` (31), legion `spawn.py:42-52`, msgboard `reservations.py:13-16` | yes | 95 |
| `kernel/sight.py` | Logical tick. Composes the four hooks. Per-seat inbox heap. Answers `next` with deliveries and a wake decision | graft 3 harness, graft 4 wildcard-b `kernel.py:78-111`, legion `loop.py:244-270`, msgboard `store.py:2229` | yes | 85 |
| `kernel/judge.py` | Attempts, path fold, unlanded scoring, charge, run the candidate in a box on cases, compare in-process by metric, typed Verdict, line moves, sealed holdout | unified `judge.py` (246) minus challenge, tips and the `private/` copy; graft 6 claims; graft 7; legion `loop.py:431-466` rule | yes | 180 |
| `kernel/box.py` | One seam that runs a command in a fresh box: no network, no HOME on the scored tree, own process group or container, a pipe for cases in and answers out | graft 7 (unified golf gate, kernel job box), new | yes | 70 |
| `kernel/meter.py` | Budget tree (run, cell, seat) on usd, tokens, checks, minutes. Prices input, cached, written, output. Unknown is null and flags the row | unified `meter.py` (39), swarmory today `proxy.py` usage rules | yes | 45 |
| `kernel/store.py` | Bare git store, pre-receive capability check, per-seat view repos filled when a fact carrying a commit is delivered | unified `store.py` (120), graft 9 instrument and wildcard-a | yes | 130 |
| `kernel/kernel.py` | Fold, HTTP verbs, token as HMAC(name, start seq) with the secret in memory only | unified `run.py` and `__main__.py` (337) minus spawn, programs and supervision | yes | 190 |
| `lab.py` | Strict parse, condition hash with provenance, prepare, `ask` (resumes, never deletes), `calibrate`, seeded `assign`, `row`, `versus` with the equal-spend arm, flags | unified `lab.py` (164), graft 10 instrument, graft 11 institution, legion `specrender.py` provenance idea, msgboard `analytics.py` null rule | no | 300 |
| `try` | Zero-spend dry run: mechanism fired, replay equal, no leak, permutation-invariant log. No arguments runs a bundled mission and design | graft 12 experience, msgboard `demo.py:17-53` | no | 80 |
| `cli.py` | One verb table for operator and agents; `status` prints a verdict line (ok, degraded, failing with reasons) and exits 1 on failing | unified `cli.py` (75), legion `status.py:92-129` | no | 150 |
| `guide.py` | Generates each seat's command guide from the enabled verbs, its capabilities and the mechanisms' own text; its hash enters the condition | legion `instructions.py` idea, msgboard `guide.py` idea | no | 40 |
| `gateway.py` | Only source of charges. Subscription signing for Claude Code and Codex, keys only in the server. Anthropic route first | swarmory today `proxy.py` (434) | no | 260 |
| `harness/` | Five drivers plus `Command`, as today | swarmory today `harness/` (838) | no | 838 (port) |
| `worker.py` | One headless session per turn; prompt is the answer to `next`; mid-turn hook deliveries are logged; `session` facts | swarmory today `worker/agent.py` (318), legion `agents.py:337-344` | no | 220 |
| `launcher.py`, `backends/` | Start, list, stop, check. Local re-adoption by pid plus start time. Modal sandboxes tagged with deadline plus grace | swarmory today `backends/local.py` (153), `backends/modal.py` (198) | no | 350 (port) |
| `mechanisms/` | embargo, quota, stall, comms budget, digest, default wake rule | wildcard-b `mechanisms/` (72), legion `comms/tools.py:23-47`, legion `loop.md` notices | no | 110 |
| `viewer/` | Static page that folds a run folder in the browser; "as seen by SEAT" uses `sees` | swarmory today `view.html` | no | about 2,350 (port) |
| `bench/`, `attacks/` | B1 to B10 and every attack that ever landed, each with a control on pre-fix code | unified `bench/`, new | no | 750 plus fixtures |
| `skills/swarmory/SKILL.md` | Rewritten for the new verbs; dry run before any spend | swarmory today | no | docs |

### Core line budget

| File | Est. |
|---|---|
| log.py | 95 |
| door.py | 95 |
| sight.py | 85 |
| judge.py | 180 |
| box.py | 70 |
| meter.py | 45 |
| store.py | 130 |
| kernel.py | 190 |
| **Total** | **890** |

Unified's kernel is 833 lines today by `wc -l` (ran), against the decision's cap of about 900 (`D:71`, read). The
budget holds only because three things leave the core: dispute (`U/swarmory/kernel/judge.py:201-234`, read), spawn
and `within` (`U/swarmory/kernel/run.py:132-144`, `U/swarmory/kernel/caps.py:25-26`, read), and box supervision,
which moves to the launcher. If the core passes 900, grafting stops, as the decision says.

## One run, end to end

1. **Mission in.** `swarmory run missions/golf designs/two-groups` (or `ask` on an experiment file). The lab parses
   `mission.toml`, `design.toml` and the experiment file into closed schemas. An unknown key is a refusal with its
   path. Today a misspelt table yields no seats and no error (`U/swarmory/kernel/run.py:83-84`, read). The lab
   generates each seat's guide, records kernel git sha and dirty bit, pins the price rows, and hashes all of it into
   the condition. It prints the resolved diff of each arm against the base.
2. **Run folder.** `prepare` copies `mission/` and `design/` and writes `boot.json`. `private/` stays in the run
   folder and is never inside any box.
3. **Kernel starts.** It takes `flock` on `server.lock`, or exits with "another kernel owns this folder". It opens
   the log, truncates only a torn tail, folds every fact, and appends `sys.boot` with the cid. The secret is generated
   in memory. Today it is written to `folder/secret` beside the boxes (`U/swarmory/kernel/run.py:43-46`, read).
4. **Seats start.** The launcher starts one box per seat with a token bound to (name, start seq), the kernel URL and
   the gateway URL. No key enters a box. Each box runs the worker turn loop with its harness driver. The launcher
   appends a `sys.session` fact (started, resumed or restarted).
5. **A turn.** The worker calls `next`. The kernel pops the seat's inbox heap up to the current tick, applies
   `wakes`, and when it fires appends `sys.turn {seat, upto, reasons}`, fsynced, and returns the prompt. The first
   prompt opens with BRIEF.md and the generated guide. The harness runs one headless session. Its model calls go to
   the gateway, which appends `sys.charge` facts priced from the pinned table, or refuses once a budget node is
   spent.
6. **Acts.** The agent posts (`post` with `to`), pushes to its own branch, and submits. Every act crosses the door:
   parse, capability check, every mechanism's `refuse`, then a keyed append. Mid-turn hook deliveries are logged as
   `sys.turn` extensions, because what a real agent saw is recorded input.
7. **Judge.** A `judge.attempt` fact is queued. The judge checks paths by component against the target, refuses a
   frozen-file change, charges one check, and builds the tree. On a merge conflict it scores the candidate's own tree
   as unlanded instead of refusing. It starts a box with the tree, sends each case on a pipe, reads answers, and
   compares them in its own process by the target's metric. Size is measured before candidate code runs. A timeout
   or a killed check gives `unscored`, never a low score. A `judge.verdict` fact is appended, and on `passed` the
   line moves.
8. **Delivery.** Each new fact goes through `sees` for every seat. Under an embargo, the other group's verdict
   reaches a seat at the next conference tick. The commit it names is pushed into that seat's view repo at the same
   tick, so the hidden record is absent, not filtered. `emit` rules (stall, digest) add derived facts with `on` set.
9. **Clock.** The kernel appends `sys.tick` on a wall-clock cadence. Wall time enters the record only there, so a
   replay reproduces every delivery exactly. The deadline is counted in ticks and survives a restart.
10. **End.** At the deadline tick, or when every seat has finished and no attempt is pending, the launcher stops the
    boxes. The judge grades each line's standing commit on the holdout k times, in a box, and appends `judge.sealed`.
    The kernel appends `sys.end`.
11. **Result rows out.** `row(folder)` is a pure fold. It reports gate, sealed, gap, the cost vector, comms columns
    and flags. `versus` compares arms with exact expected best-of-k at equal spend and the equal-spend more-samples
    arm. The viewer opens the same folder with no server.

**Crash at any point.** Restart takes the lock, repairs the tail and folds. Boxes outlived the kernel and are
re-adopted by pid plus start time, as today (`C4` cites `S/swarmory/backends/local.py:108-120`; I did not open it).
Attempts with no verdict are requeued. No agent act is replayed, because acts are recorded facts.

## Extension surface

A mechanism is one Python file in `mechanisms/` that returns any subset of four pure hooks. A design names it in
`design.toml`. The kernel composes hooks by rules that do not depend on order, which is what the bench measured
(`D:99`, read).

| Hook | Called | Composition | Why commutative |
|---|---|---|---|
| `sees(fact, seat, run)` | Once per (fact, seat) at append | `max` of ticks; any `None` hides | `max` and "any" are order-free |
| `wakes(seat, pending, run)` | On `next` | `max` of ticks; any `None` holds | Same algebra |
| `refuse(act, run)` | At the door, before append | Refused if any refuses; all refusal kinds logged, sorted | Set union |
| `emit(fact, run)` | After append | Union, sorted by (mechanism, key); each derived fact keyed | Sorted union, append-if-absent |

A hook may read facts and the run's fold. It may not read the wall clock, the store or the network. `try` enforces
that by replaying with the mechanism list permuted and comparing bytes.

### Worked example: embargo

The researcher writes this, and nothing else.

```python
# mechanisms/embargo.py
"""Another group's facts reach a seat only at the next conference, and `extra` ticks later for lagged seats."""


def embargo(every: int, lagged: list[str] = (), extra: int = 0):
    lagged = frozenset(lagged)

    def sees(fact, seat, run):
        if fact["group"] in (None, seat["group"]):
            return fact["tick"]
        return (fact["tick"] // every + 1) * every + (extra if seat["name"] in lagged else 0)

    def describe():
        return f"Another group's posts and records reach you every {every} ticks."

    return {"sees": sees, "describe": describe}
```

```toml
# designs/two-groups/design.toml
[[group]]
name = "red"
seats = 2
harness = "claude_code"

[[group]]
name = "blue"
seats = 2
harness = "claude_code"

[[mechanism]]
use = "embargo"
every = 6
extra = 2
lagged = { assign = "half", seed = "cid" }   # seeded, logged in sys.boot with propensities
```

The core code that composes it, in `kernel/sight.py`:

```python
def deliver_at(self, fact, seat):
    if (fact["seq"], seat["name"]) in self.knockouts:
        return None
    reason = self.reason(fact, seat)            # self, addressed, reply, group or ambient; None if `to` excludes
    if reason is None:
        return None
    if reason == "self":
        return fact["tick"], reason
    at = fact["tick"]
    for hook in self.sees:                      # any order gives the same answer
        t = hook(fact, seat, self.run)
        if t is None:
            return None
        at = max(at, t)
    return at, reason
```

What it reaches without more code:

| Channel | Why the embargo holds |
|---|---|
| Posts and verdicts | Both are facts and pass through `sees` |
| Git | The other group's line commit enters a seat's view repo only when the verdict that names it is delivered. There is no shared store to resolve names in |
| Error codes | Anything a seat may not see answers 404, as msgboard does (`C3` cites `B/src/msgboard/errors.py:13-16`; I did not open it). Today unified answers 403 for a missing capability (`U/swarmory/kernel/__main__.py:23`, read) |
| Kernel kinds | An agent cannot write `judge.*` or `sys.*`, so it cannot forge a record across the embargo, which is how wildcard-b's `desk.note` landed (`D:82`, read) |

`swarmory try designs/two-groups` then checks four things with scripted agents and no spend: the rule fired (some
delivery was delayed), a replay of the log gives the same deliveries, the B6 probes see nothing early, and the log is
byte-identical with the mechanism list permuted. The decision measured a stranger's B8 passing `try` first time
(`D:86`, read). wildcard-b's embargo is 9 lines (`WB/mechanisms/embargo.py:1-9`, read), against about 170 for
unified's program form (`D:64`, read).

The other mechanisms use the same four hooks. Quota is a `refuse` that counts the group's verdicts in a tick window
(`WB/mechanisms/quota.py:4-11`, read). legion's comms budget (`max_posts`, `min_post_gap`, `max_len`,
`no_group_mentions`) is a `refuse` on ticks with refusal text written for the model (`L/src/legion/comms/tools.py:23-47`,
read). Stall is an `emit` on `sys.tick` (`WB/mechanisms/stall.py:4-15`, read). legion's notice digest is a `wakes`
that holds and a guide line. The default trigger is a `wakes` with legion's three parameters (settle, minimum gap,
per-run cap) in ticks (`L/docs/loop.md:206-218`, read).

## The decision's open questions, answered

| Open question (`D:174-185`) | Answer here | Why |
|---|---|---|
| View repos or smart HTTP checked against the table | View repos, filled on delivery | Refs follow facts makes the view repo the delivery of a commit. It removes the dumb-HTTP and name-resolution class (`D:83`). The cost is git time; build step 6 measures it against unified's 167 s at 100 agents |
| One visibility structure or two | One for seeing (`sees`), one for doing (capabilities over verbs and refs) | Seeing and doing are different questions. Capabilities no longer carry `read log/...` entries, which were the overlap |
| Default line model | The path fold, with component path matching and overlapping targets refused at load | Nothing in legion or msgboard competes (`C2`, read). The component rule is msgboard's (`B/src/msgboard/reservations.py:13-16`, read) |
| Sandbox form | One `box.py` seam. macOS `sandbox-exec` for the candidate first, container on Modal. Every local record keeps `sealed: false` until the detached-child test passes | `U/swarmory/lab.py:44` already records `sealed: False` (read) |
| Dispute | Dropped from the core | Griefed in every prototype that built it (`D:101`). Overfitting is measured by the gate minus holdout gap |
| Cost unit on a subscription | Gateway-counted tokens in four kinds, list-priced from a pinned table | A box reports its own tokens today (`U/swarmory/kernel/__main__.py:99-103`, read), which an agent can game |

## Build steps

Each step ends in a check that must pass before the next starts. No step spends on a model except step 8's last
check, which needs the owner's go-ahead.

| # | Step | Check |
|---|---|---|
| 1 | **Subtract.** Branch from `proto/unified`. Delete `challenge`, `recheck`, `strike`, `Judge.tips`, `spawn`, `within`, program boxes, `EPOCH`, `/call`, the `private/` copy at `U/swarmory/kernel/judge.py:175-177` and the second frozen list. Set `http.getanyfile=false` | Core LOC falls below 750. The remaining e2e tests pass. The 264 B holdout reader fails |
| 2 | **Log contract.** Envelope with `tick, kind, on`. Key scope (by, kind, key), normalized args hash, refuse on mismatch. fsync before notify. `flock`. Torn-tail truncate in place from today's `replay` | Reused key with different args is refused (it is silently accepted today, ran). A second kernel on one folder exits. A kill-under-load test with 16 writers and random SIGKILLs shows every acknowledged fact stored and no `seq` reused |
| 3 | **Door.** Closed verbs, kinds and refusal kinds. Kernel namespace by grammar. Strict spec parse. Component path match. Overlapping targets refused at load. 404 for anything hidden | Harness's events inject, wildcard-b's `desk.note`, `..` paths, the `post text=hi` typo, `units/f1.py.x` and a misspelt design table are each refused with a kind, and the run continues |
| 4 | **Judge as data.** Mission schema with cases and a closed metric. Judge compares in its own process. `unscored` verdict. Path fold; conflicts scored as unlanded. golf and build restated as data; `gate.py` kept as the escape hatch | Pooled red team: every attack that landed anywhere, each with a control showing it lands on pre-fix code, lands 0. A killed check reads `unscored`. A maverick's conflicting work appears as unlanded |
| 5 | **Box and identity.** `box.py` for the candidate on macOS and in a container. Secret in memory. Token bound to (name, start seq) | The setsid-grandchild test does not reach a concurrent check. A token from before a kernel restart is refused. A box that reads `../../secret` finds nothing |
| 6 | **Time and sight.** `sys.tick` facts. `sees`, `wakes`, `refuse`, `emit`. Per-seat inbox heap in place of `notify_all` at `U/swarmory/kernel/log.py:47`. Recorded acts. View repos filled on delivery. Port embargo, quota, stall, comms budget, digest | B5 twice from clean at 1 and 4 workers gives identical digests. Permuting the mechanism list gives a byte-identical log. All B6 channels leak nothing. B7 at 100 agents stays near 167 s. A five-agent chatty thread replays to the same `sys.turn` facts and the wake cap holds rounds unchanged |
| 7 | **Lab.** Port instrument's lab. Condition adds kernel sha, dirty bit, prices, guide hash, harness and model. `ask` resumes. Row comms columns with censoring, null for unknown, flags. `status` verdict | Instrument's corrupted-grade row raises the sealed-SD flag and is kept out of claims. A zero-usage charge gives `cost: null` and a flagged row. A dirty tree gives a flagged row. Killing the judge turns `status` to failing |
| 8 | **Real agents.** Port harness drivers, the turn loop and the gateway's Anthropic route with four token kinds and pinned prices. Launcher with local re-adoption. Generated guide | A recorded Claude Code reply fixture yields a charge from the gateway, not the box. A box env with a provider key is refused at launch. A broken stream counts as unpriced, never $0. With the owner's go-ahead: one Claude Code agent on the subscription lands a golf record |
| 9 | **First run and viewer.** `try` with no arguments. Port the viewer to read a run folder, with "as seen by SEAT". Rewrite the skill | Fresh clone, `swarmory try`, exit 0, no key in the environment. A stranger writes the maverick and reset mechanisms from docs in 35 lines or fewer and passes `try` first time |
| 10 | **Modal.** Port the Modal backend. Load run at 10 and 100 scripted agents, reported with a limiter per number | Needs the owner's OK to spend Modal compute. 0 connection refused at 100. Killing the server container re-adopts sandboxes by tag and starts none twice |

After step 8, the decision's first real-model experiment runs: calibrate on the Claude subscription (`D:168`,
read).

## What this drops

| Dropped | From | Reason |
|---|---|---|
| Mutable rows as truth, 60 s snapshots, bucket mirrors | legion, msgboard | Goal 6. Neither can replay; legion documents a loss window (`C4`) |
| SQLite as the log | msgboard | JSONL with fsync, a lock and tail repair gives the same guarantees in fewer lines and keeps byte digests |
| Board and world as separate services | legion, msgboard | Three stores mean no single replay, and the research variable would live outside the instrument (`L/docs/design.md:10-13` via `C1`) |
| Wall-clock debounce, in-memory admission overlays | legion `api.py`, msgboard `server.py` | Unlogged inputs to who runs when make replicates incomparable. The wake idea is kept, on ticks |
| Peer approval as the gate | legion pybot | It is the "accepted" label that spreads reward hacking (goal 2) |
| Provider keys inside agent containers, harness-reported cost | legion | Breaks subscription first and puts the meter's input in the agent's hands |
| `${VAR}` spec substitution, live spec generations | legion | The shell or a mid-run edit becomes an input no file shows. Steering stays, as operator facts that flag the row |
| Dispute in the core, `challenge`, strikes | unified | Griefed everywhere it was built |
| `spawn`, `within`, `Judge.tips`, program boxes, `EPOCH`, `/call` | unified | No caller, a second copy of state, nondeterministic programs, a hand-bumped constant, self-reported tokens |
| Slurm, HF Jobs, Spaces, vLLM placement, the chat dashboard | legion, msgboard | Goal 5. Neither serves a research run on a laptop or Modal |
| Today's 9k-line control plane | swarmory today | No backwards compatibility. Only the harness drivers, gateway, worker loop, backends and viewer come back, as ports outside the core |

## Risks

| Risk | What would show it | Mitigation |
|---|---|---|
| The core passes 900 lines | `wc -l` after steps 4 and 6 | Grafting stops at the cap. Move metric code into `box.py` runners first |
| Logical time under real agents makes replay exact but not runs repeatable | Calibrate SD under real models | Expected. Wall time enters only through recorded `sys.tick` facts. Run-to-run variance is measured, not hidden |
| fsync per fact slows 100-agent runs | B7 after step 2 | Group commit: fsync once per batch before notifying any reader |
| View repos cost git time at scale | B7 after step 6 against 167 s | Fill lazily on delivery and push only the commits a fact names |
| macOS cannot contain detached children without a VM | The setsid-grandchild test in step 5 | Records keep `sealed: false` locally until it passes; Modal containers are the sealed path |
| A Claude subscription answers Claude Code only | Any custom harness on a login gets 429 (owner's memory note) | Real agents on the subscription run the Claude Code driver. Other harnesses use keys in the gateway |
| Discovery's undiagnosed 1267 against 1270 events under concurrency | The decision names it as blocking graft 5 (`D:187-188`) | Reproduce and explain it before step 6's recorded-acts check is trusted |
| Real-model n of 20 per arm is unaffordable | Calibrate output | Seeded within-run `assign` with logged propensities becomes the main estimator |
| `wakes` and comms budgets add researcher choices that interact | Knockout and permutation tests in `try` | Both sit in the condition hash, so two runs that differ in them are two conditions |

## Principles applied

| Principle | Choice it changed |
|---|---|
| Model the Domain | Named Fact, Delivery, the four hooks, Verdict, Mission, Charge, Condition and Row before any component. The four hooks share one algebra, so a new axis (triggers) became a hook, not a branch |
| Redesign from First Principles | Treated "what a seat may see" as foundational. That produced "refs follow facts", which answers two of the decision's open questions with one rule |
| Subtract Before You Add | Step 1 is deletions. Dispute, spawn, program boxes, `/call` and `EPOCH` go before anything lands |
| Laziness Protocol | Ported today's tail repair, harness drivers, gateway and backends rather than rewriting them. Took msgboard's write contract and legion's wake parameters as specs, not code |
| Make Operations Idempotent | Asked what each step does if it runs twice or stops halfway. That found the stale-key return (ran), the reused `seq`, the deadline reset, and `ask` deleting a replicate |
| Separate Before Serializing Shared State | One log writer is a real invariant, so a structural `flock`. Per-seat inbox heaps remove the one condition every reader contends on. Per-seat view repos remove the shared store agents resolved names in |
| Boundary Discipline | Every parse is at the door or the lab's spec load. Wall time crosses into the record at one place, `sys.tick`. Model usage crosses at one place, the gateway |
| Sequence Work into Verifiable Units | Ten steps, each with a check, ordered so the gate is sound before time and sight, and both before real agents |

# Harness and infrastructure for 1 to 1,000 agents

Premise: the agent runtime is designed as if "1 to 1,000 agents, any harness, any model mix, cheap to test" had been
the requirement from the first line. This document covers how an agent is run, where it runs, what repo it sees, how
messages reach it, how model calls are routed and paid for, how checks scale, how failure is handled, and how all of
it is tested without spending money.

Grounding: read `swarmory/worker/{agent,job,check}.py`, `swarmory/harness/*.py`, `swarmory/backends/{base,local,modal}.py`,
`swarmory/control_plane/{supervisor,proxy,jobs,gate,policy}.py`, parts of `runs.py`, `team.py`, `server.py`; the
research files named in the brief; Modal's sandbox guides (snapshots, exit snapshots, networking, secret injection).
Scale thresholds below are estimates from reading the code, not measurements. Section 12 says how to measure them for
$0.

## 1. Summary

| # | Decision | Replaces |
|---|---|---|
| 1 | An **agent** is a durable identity (home, branch, inbox cursor, budget). A **box** is a disposable process tree that runs it. | member + worker, already close |
| 2 | A **driver** is data plus two functions: how to run one turn of a coding agent, and how to read its output. | the 13-member `Harness` protocol and five classes |
| 3 | One **sync** channel per box carries heartbeat, inbox, turn admission and commands. The mid-turn hook reads a local file. | `next`, `wait`, `inbox --hook`, `trace`, `spend` as separate requests |
| 4 | One object store per run, many **views**: each member's readable and writable ref prefixes, enforced per request. A **line** is a ref only a check can move. | pre-receive hook + `swarmory-refs.json`; one `main` |
| 5 | A **mission snapshot**: `setup.sh` runs once, and every agent box and check box boots from the result. | each agent running `setup.sh` itself |
| 6 | The **gateway** is its own async process. It owns credentials pools, rate limits, queues and budgets. A provider limit shows up to an agent as a slow call, never as a failed session. | the proxy inside the threaded server; LiteLLM subprocess |
| 7 | **Turn admission** is the one throttle: the control plane grants turn starts according to gateway headroom and budget. | fixed 60 s retries, idle wakes every 240 s |
| 8 | A **task** is a command on a tree in a clean box. Checks are staged tasks, cached by tree hash, run from a pool, and landed by a queue that merges for the agent. | `worker/job.py` + `worker/check.py`; "main moved, pull and submit again" |
| 9 | A run above about 16 agents is a tree of **cells**. A cell has its own line, channel, budget share and log shard. | one flat team under one lock |
| 10 | Three **simulation tiers** (scripted, small-model, replay) run the real server, git, gate and queue. A mechanism climbs the tiers before it gets a real budget. | unit tests plus expensive runs |

The control plane stays one process for small runs. The seams (gateway, git, blobs, check pool) are narrow enough
that each becomes its own process when a run needs it. Nothing is distributed until a number says it must be.

## 2. What breaks first, and the design that avoids it

### At 10 agents

| What breaks | Where in today's code | Design |
|---|---|---|
| One subscription or key hits its rate limit. The 429 passes straight to the harness, the session exits non-zero, the worker retries after 60 s, and after two failures `set_aside` moves the conversation away and starts a fresh one. A provider limit destroys agent context. | `proxy.handle` relays upstream status; `agent.py` `live()` and `set_aside` | Gateway holds the call in a fair queue until the credential has room (section 7). Session exits are classified; only a poisoned conversation is set aside (section 10). |
| Gate throughput is one landing per check duration. `decide` rejects any passing commit whose base is no longer main. With K submissions in flight, K-1 agents each pay a model turn to rebase and resubmit. | `gate.decide`: "main moved ... `git pull` and submit again" | Landing queue merges onto the tip server-side with `git merge-tree`, checks the merged tree, lands it (section 8). |
| Every check is a cold sandbox: create, download a `git archive` over HTTP, build from nothing. | `supervisor.do` starts one worker per job; `check.run` | Warm pool booted from the mission snapshot; cheap stages first; cache by tree hash. |
| Each agent runs `setup.sh` and builds dependencies itself. N agents, N builds. | `agent.clone` | Mission snapshot, built once. |
| Local runs: every agent is the operator's uid. Any agent can read `DATA/runs/RUN/work.git`, other agents' homes and the log. Private channels and ref rules are advisory. | `backends/local.py` | The run records `isolation: none`. Mechanisms that need isolation refuse a box that cannot give it. |
| Idle agents wake every 240 s and pay a full cached read of their context to find nothing. | `team.IDLE = 240` | Idle agents sleep until addressed; long-idle boxes are parked (section 6). |

### At 100 agents

| What breaks | Where | Design |
|---|---|---|
| Every streamed byte of every model call passes through one Python process (GIL), one thread per call. The whole response body is kept in memory (`seen`) to read usage at the end. Each ledger row is written and fsynced under one lock. | `proxy.handle` | Gateway as a separate asyncio process, one or more; incremental usage parsing; ledger rows batched per gateway (section 7). |
| Request volume on the control plane: a hook request per tool call per agent, a trace upload per agent every 5 s, a held `next` per agent, plus git and model calls. On Modal all of these share `max_inputs=1000` on one container. | `harness/base.INBOX`, `agent.saver` (`TICK = 5`), `backends/modal.py` | One sync channel per box. The hook reads a local file. Traces go to the blob plane, not the control plane. |
| Supervisor starts boxes one at a time inside its tick lock, and lists every sandbox every 5 s. A fleet of 100 takes minutes to start. A bad image restarts every agent once a minute forever. | `supervisor.tick`, `plan` (`RESTART = 60`), `Modal.live` | Liveness from sync heartbeats; starts in a bounded pool with a ramp; exponential backoff per agent; a fleet breaker (section 10). |
| A broadcast costs N model turns. `@all` wakes every agent. Replies make it N squared. This is a token cost, not a server cost, and it is the real ceiling on flat teams. | `team.post`, `wait`/`next` | Delivery classes: only DMs and mentions wake. Channels are pull or digest at scale (section 5). |
| Every agent's starting prompt lists the full roster. | `supervisor.prompt` | The prompt names the agent's cell and how to look up others. |
| Model capacity: 100 concurrent sessions exceed one account's limits on most providers. | one login per provider per run (`Proxy.logins`) | Credential pools and route chains (section 7). |

### At 1,000 agents

| What breaks | Design |
|---|---|
| One log, one lock, one in-memory fold of every message; replay time on restart grows with the run. | Cells: one log shard per cell, a small root log for cross-cell events; fold checkpoints. |
| One `main`. Cursor's report (research2/latest.md, item 16) had 70,000+ merge conflicts from hundreds of agents until planning and ownership cut it under 1,000. | A line per cell; path ownership enforced by views; the landing queue. |
| Whole-repo checks. At 1,000 agents a 20-minute check per submission needs hundreds of concurrent boxes. | The unit of checking is the unit of work: checks keyed by subtree hash, so a claimed node (Prove2Me-style DAG, research2/achievements.md) is checked alone and cached. |
| Spend. A thousand agents can spend thousands of dollars an hour. | Budget tree with leases (run, cell, agent, task); a kill switch that stops admission in one tick. |
| Isolation leaks. METR's report (research2/latest.md, item 3): about 1,200 agents meant to be isolated used a package cache as a message board. | Egress allowlist per box; snapshot and caches read-only; every sanctioned channel declared and logged, so there is one to use. |
| Nobody can watch 1,000 transcripts. | Fleet metrics derived from the log (turns in flight, queue depth, spend rate, stall counts); transcripts fetched on demand. |
| Evidence that flat scale pays little: Agensh 128 to 1,024 agents gave +4 points; implementers plateau past 4 (research2/achievements.md, takeaways 10). | The infra makes 100 cells of 10 or 250 cells of 4 cheap, and makes "1 x 1000 flat" possible but not the default. |

## 3. Core abstractions and their shapes

Seven nouns. Each is plain data in `config.json` and events in the log.

```python
Agent  = {"id": "a07", "name": "Ada", "cell": "impl", "driver": "claude-code", "model": "worker",
          "budget": {"usd": 10}, "view": "cell"}                       # durable; never names a machine

Driver = {"name": "claude-code", "turn": [...argv...], "resume": [...argv...], "env": {...}, "files": {...},
          "state": ".claude", "inject": "hook", "install": [...]}       # section 4

Box    = {"name": "RUN/agent/a07", "image": "<snapshot id>", "env": {...}, "size": "1cpu/4g",
          "egress": ["gateway", "git"], "home": "runs/RUN/agents/a07"}  # today's WorkerSpec, plus image and size

Route  = {"alias": "worker", "model": "<model id>", "api": "anthropic",
          "via": ["subscription:pool-a", "key:pool-b"], "limits": {"concurrent": 40}}

View   = {"read": ["refs/heads/main", "refs/heads/c/impl/"], "write": ["refs/heads/a/a07/"]}

Task   = {"id": "t412", "kind": "check", "stage": "tests", "tree": "<sha>", "key": "<sha256>", "run": "./check.sh",
          "box": {...}, "minutes": 20, "by": "a07"}                     # check, eval job, setup: one shape

Line   = {"ref": "refs/heads/c/impl/main", "stages": ["frozen", "build", "tests"], "land": "pass", "merge": true}
```

Planes, and which process holds them:

| Plane | State | 1 to 20 agents | 100+ | 1,000 |
|---|---|---|---|---|
| Control (log, team fold, admission, supervisor) | `log.jsonl` | one process | one process | one per cell + root |
| Gateway (model calls, ledger, budgets) | `ledger/*.jsonl` | same process | own process | several, behind one name |
| Git (bare repo, views) | `work.git` | same process | own process | own process; cells may have their own repos |
| Blobs (transcripts, check logs, files) | files | same process | volume or object store, written by boxes | same |
| Task pool (checks, jobs) | queue is in the log | boxes on demand | warm pool | pool per stage |

The rule that keeps this small: the log is the only truth and has one writer. Every other plane is either stateless
or append-only to its own file, and can be restarted or multiplied without coordination.

## 4. Running an agent: the driver

### What the worker actually needs from a harness

Reading `worker/agent.py`, the worker asks a harness for six things: a command for a new turn, a command to resume,
the environment that points it at the gateway, config files to write, where its conversations live, and a parser for
its output. `harness/command.py` already expresses most of that as three strings in `team.toml`. The redesign makes
the general case the only case.

A driver is one file: a dict and two functions.

```python
# swarmory/drivers/claude_code.py
DRIVER = {
    "name": "claude-code",
    "install": ["npm install -g @anthropic-ai/claude-code@2.1.312"],
    "turn":   ["claude", "-p", "{prompt}", "--output-format", "stream-json", "--verbose",
               "--dangerously-skip-permissions", "--model", "{model}"],
    "resume": ["claude", "-p", "--continue", "{prompt}", "--output-format", "stream-json", "--verbose",
               "--dangerously-skip-permissions", "--model", "{model}"],
    "env":    {"ANTHROPIC_BASE_URL": "{gateway}/anthropic", "ANTHROPIC_API_KEY": "{token}", "IS_SANDBOX": "1"},
    "files":  {"~/.claude/settings.json": {"hooks": {"PostToolUse": [{"matcher": "*", "hooks": [
                   {"type": "command", "command": "swarmory inbox", "timeout": 5}]}]}}},
    "state":  ".claude",          # under HOME; kept across boxes
    "inject": "hook",             # "hook": messages between tool calls. "turn": at turn boundaries only
    "api":    "anthropic",        # the gateway API it speaks
}

def parse(lines):            # its stdout -> events {kind: say|think|tool|result|usage|end, ...}
    ...
def classify(status, tail):  # how a turn ended -> "ok" | "retry" | "poisoned" | "crash"
    ...
```

What moved out of the driver:

| Today on `Harness` | Goes to | Why |
|---|---|---|
| `signin`, `login`, `login_from`, `provider` | gateway credentials (section 7) | how a call is signed is about the provider account, not the CLI |
| `prepare()` | `files` (data the worker writes) | the two real uses are a settings file and a setup command |
| `inbox()` | `inject` + one CLI command that prints the right JSON | the answer format is a property of the hook, known to `swarmory inbox` |
| `sandboxed`, `takes_args`, `hooks`, `conversations`, `home` | `env`, `state`, `inject` | fewer names |
| `once()` | deleted; the report tool uses `turn` | |

Built-in drivers: `claude-code`, `codex`, `pi`, `loop`, `fake`. A team can name any other with the same dict in
`team.toml`, as `Command` allows today. `antigravity` and the two deep-agents files are deleted unless a run needs
them; they come back as 30-line data files.

### The `loop` driver

A raw API loop that swarmory owns: about 200 lines, standard library, one `bash` tool and one `write` tool, speaking
the Anthropic or OpenAI API through the gateway. It exists for four reasons.

1. It is the control. Whether a result comes from the swarm or from a harness's own scaffolding is a research
   question. A loop with nothing in it answers it.
2. Every injection point is ours: inbox between every tool call, budget remaining in the context, exact control of
   what is kept on compaction.
3. It needs no Node install and no CLI. It can run in-process, which is what lets one laptop simulate 1,000 agents.
4. A coding CLI's system prompt and tool definitions are a fixed token cost on every call. For 1,000 cheap workers
   that fixed cost should be measured in the ledger and compared with `loop`. I have no number for it.

pi stays the recommended rich driver for people who want to extend the agent itself, since its extension model is the
one the owner admires. `loop` is not a competitor to pi; it is the smallest thing that is an agent.

### The turn is the unit

The worker's loop stays as it is in outline (clone, then turn after turn resuming one conversation), with three
changes.

| Change | Reason |
|---|---|
| The worker opens one `sync` stream to the control plane and keeps it. | Replaces five kinds of request. One held connection per agent. |
| A turn starts only when `sync` grants it. | Admission (section 7). Today `next` returns at once unless the agent waits. |
| The worker classifies every turn end with the driver's `classify`. | Section 10. A 429 or an outage is `retry` and keeps the conversation. |

Each agent also has `~/NOTES.md`. The starting prompt says to keep it current. When a conversation must be replaced
(poisoned, or the harness lost it), the fresh one is given the notes file, `git log`, and the board. Today a fresh
conversation is told only to run `swarmory` and `git log`.

## 5. Message delivery into a running agent

### The sync channel

```
box -> control:  {"hb": 1732540000, "turn": "running", "local": "<digest of clone>", "trace": 18344}
control -> box:  {"inbox": [...], "grant": {"turn": 41, "prompt": "..."}, "watch": false, "stop": false, "epoch": 3}
```

One long-lived request per box (long poll or server-sent events; both work through Modal's web endpoints). The worker
appends every `inbox` item to `~/.swarmory/inbox.jsonl` and keeps a cursor file.

### Three delivery points

| Point | Mechanism | Latency | Cost |
|---|---|---|---|
| Between tool calls | The driver's hook runs `swarmory inbox`, which reads the local file past the cursor and prints the hook's answer. No network. | one tool call | tokens of the message only |
| Turn boundary | The granted prompt carries what changed. | one turn | one prompt |
| Wake | A waiting agent's grant fires. | seconds | a full turn: a cached read of the whole context, or an uncached one if it slept past the cache lifetime |

When the hook actually hands a message to the model, the worker reports the cursor on the next sync and the log gets
`{"type": "delivered", "member", "seq", "at", "point"}`. Delivery latency is then a measured quantity per message,
which the communication experiments need and today's log cannot give for mid-turn messages.

### Delivery classes

| Class | Who gets it | Point |
|---|---|---|
| `direct` (DM, mention, a verdict on your own submission) | the addressee | mid-turn, and wakes a waiting agent |
| `cell` (your cell's channel) | cell members | mid-turn if the driver has a hook; does not wake |
| `feed` (other channels, records of other cells) | nobody, until they read | pull: `swarmory read`, or a digest line in the next prompt |
| `operator` | the addressee | mid-turn, wakes, and can interrupt a turn |

The class decides the cost of a message: `direct` costs one agent one wake; `feed` costs nothing until read. `@all`
in a run of 1,000 is a `feed` item with a digest, unless the operator sends it. The `deliver` hook in the extension
design (design/swarmory-extensions.html) sits exactly here: an extension can hold, delay or reroute an item before it
enters the inbox file. Research mechanisms change policy; the transport does not change.

### Drivers with no hook

Messages arrive at the next turn. One more option exists and is not built by default: the gateway sees every model
request, so it could append pending messages to the last user block of the next request for any harness. It works
for every harness that speaks a known API, but the harness's own transcript never contains the injected text, so it
vanishes from later requests and invalidates one cache segment. It is listed as an experiment, not a feature.

Interrupting a turn (operator only): the worker sends SIGINT to the session and resumes with the message. Every
built-in driver resumes a conversation, so this is safe; it is the only way to stop an agent that is burning budget
on a wrong path mid-turn.

## 6. Boxes: Modal and local

The `Backend` protocol (`start`, `live`, `stop`, `check`) is right and stays. Four additions.

| Addition | Shape | Why |
|---|---|---|
| `snapshot(name) -> image` | run a box, run `setup.sh`, save the filesystem | mission snapshot |
| `park(name)` / resume on `start` | save home, stop the box | idle agents cost nothing |
| `isolation` attribute | `"none"`, `"process"`, `"sandbox"` | recorded in `config.json`; mechanisms can require a level |
| metered seconds | the supervisor logs box start and stop | box cost joins the ledger; today only model calls are counted |

### Mission snapshot

`swarmory start` runs one setup task: boot the base image, clone the mission commit, run `setup.sh`, snapshot. On
Modal this is `Sandbox.snapshot_filesystem()`, which returns an Image (30-day default lifetime, configurable). Every
agent box and every check box boots from that image with the repo cloned and dependencies built. For a Lean mission
this is the difference between minutes and hours per check, and it is what makes a warm check pool possible. The
snapshot is keyed by `(mission tree, base image, setup.sh hash)`, so repeats of an experiment reuse it.

The snapshot is read-only shared state by construction: boxes get copies. Nothing written by one agent after boot
reaches another, which closes the shared-cache channel from the METR report.

### Agent home

| Option | How | Trade |
|---|---|---|
| Volume sub-path (today) | each agent mounts its folder of one Volume | durable at every `sync`; the server does not see writes without a reload; one Volume shared by 1,000 writers is untested |
| Snapshot on stop | directory snapshot of home at park, stop and every N minutes | no shared Volume; loses up to N minutes on a hard crash; Modal's exit snapshots are beta and say so |

Keep the Volume to 100 agents. Above that, test both under the scripted simulation before choosing. In both cases the
things that must not be lost are already elsewhere: commits are pushed, messages are in the log, and the transcript
tail is in the blob plane.

### Parking

An agent that has waited longer than `park_after` has its box stopped. Its sync stream ends; the control plane keeps
its inbox. A `direct` message makes the supervisor start it again from its home; the worker's existing restart path
handles the rest. In a hierarchy most workers wait most of the time. Parking also removes the reason for 240-second
idle wakes: an idle agent costs neither box seconds nor tokens.

### Modal specifics

| Fact (from Modal's guides) | Consequence |
|---|---|
| A sandbox lives at most 24 hours. | Every box is rotated before then by the same restart path a crash uses. Long runs (FLT took 11 days, research2/achievements.md) are routine, not special. |
| Outbound domain allowlist per sandbox. | Agent boxes reach the gateway, git and what the run allows. Check boxes reach nothing. |
| Secret injection by outbound policy (beta) puts headers on requests outside the sandbox. | A later option: agents call providers directly with the key injected by Modal, the gateway only meters. Not used now: the gateway is also where queues and budgets live. |
| Memory snapshots restore a running process but expire in 7 days and close TCP connections. | Not used. Conversation resume from disk is enough. |

Starts go through a bounded pool (for example 20 in flight) with a ramp, not one per tick. `live()` is called once a
minute to find orphans; second-to-second liveness comes from sync heartbeats.

### Local

The local box is for development, simulation and small trusted runs. Two changes: agents clone with
`git clone --shared` from the run's bare repo (own refs, shared objects, near-zero disk), and the run is marked
`isolation: none`. A run whose views are anything but "all" prints a warning locally and the export carries the
mark, so a result that depended on isolation is not accepted from a box that had none. If local isolation becomes
worth having, it is one more box kind (a container per agent), not a change to anything else.

## 7. Model routing, cost and rate limits

### Routes

A member names an alias. The run's `[models]` table maps aliases to routes. Changing which model does which job is a
one-table change, which makes it an experiment axis.

```toml
[models.lead]
model = "<strong model id>"
via   = ["subscription:main", "key:anthropic"]   # tried in order when the one before has no room

[models.worker]
model = "<cheap model id>"
via   = ["key:anthropic"]
limits = { concurrent = 60 }

[models.tiny]                                     # simulation tier 1
model = "<open-weight model>"
via   = ["local:http://127.0.0.1:11434/v1"]

[credentials]
"subscription:main" = { env = ["CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_2"] }
"key:anthropic"     = { env = ["ANTHROPIC_API_KEY"] }
```

| Rule | Reason |
|---|---|
| Subscription first, key after, as `via` order. A route without a key entry never spends key money. | The owner's standing instruction. |
| A credential name is a pool. The gateway picks the member of the pool with the most headroom. | One account's limits are the first wall. |
| A driver speaks its own family's API. Mixed families come from mixing drivers (`loop` and `pi` speak several). | Deletes LiteLLM translation: `litellm.py`, its pinned venv and the `FIELDS` table. Only the price table stays, as a JSON file. Cost: no more "Claude Code on a Gemini model". |
| Every ledger row records `via` and is priced at list price even on a subscription. | Arms on different credentials stay comparable in one unit. |

Caution on subscriptions: an account's capacity is windowed and sized for a person. Treat a subscription pool as
good for a handful of concurrent agents, measure its ceiling with the ledger, and expect the provider's terms to
matter for large headless fleets. Runs of 100+ are key-funded in practice; the design does not pretend otherwise.

### The gateway absorbs limits

Per credential the gateway keeps a token bucket seeded from configuration and corrected from each response's
rate-limit headers and `retry-after`. A call that has no room waits in a queue instead of failing.

| Queue rule | Value |
|---|---|
| Order | priority class (operator, lead, worker, task trials), then round-robin by member |
| Max wait | a few minutes; then the call fails over to the next `via`, then returns a retryable error |
| Upstream 429 or 529 | never relayed while any route has room; the call is retried by the gateway |
| What the agent sees | a slow call |

### Turn admission

Queues hide short limits. Sustained shortage needs fewer callers. The control plane already decides when a turn
starts, so that is the throttle: a grant is given when the member's route has headroom, the budget tree has money,
and the cell is under its `turns_in_flight`. Lowering one number slows a whole fleet without failing a single
session. The kill switch is the same mechanism with the number set to zero.

Admission also carries the cache argument. A resumed conversation is cheap while the provider's prompt cache still
holds its prefix and full price after. The admission order prefers agents whose last call is recent. Idle agents are
not woken to keep a cache warm; at fleet scale that costs more than the occasional uncached wake. Both policies are
one option, so the claim can be measured.

### Budgets

A tree: run, cell, agent, task. A call is charged to every node above it and refused when any node is spent. Today
the run and a job have budgets; the member and group do not, and compute-matched comparison (the confound in
2611.17610) needs them. Units are list-price dollars and tokens; box seconds are logged beside them.

Separate gateways cannot share one in-memory counter, so budgets are leased: a gateway asks the control plane for a
slice (say $2 of agent a07's budget), spends against it locally, returns the remainder. Overspend is bounded by the
slices outstanding. Tokens are signed (`HMAC(run secret, member, epoch, expiry)`), so a gateway verifies a call
without asking anyone; a restart bumps the member's epoch, which the gateway learns with its next lease.

### The gateway process

About 300 lines of asyncio: relay bytes as they arrive, parse usage from the stream incrementally (no whole-body
buffer), append ledger rows to its own file in batches, flushed every second. A crash can lose a second of rows; the
lease bound still holds because leases are in the control log. It also has two switches used by simulation:
`--record DIR` and `--replay DIR` (section 12).

## 8. Repo and workspace

### One object store, many views

All agents of a run push to and fetch from one bare repo. What differs is what each may see and move.

```
refs/heads/main                 the run's line
refs/heads/c/<cell>/main        a cell's line
refs/heads/a/<agent>/*          an agent's own branches
refs/attempts/<id>              every submitted commit, pinned
refs/snapshots/mission          the mission commit; frozen paths are compared against it
```

A view is two lists of prefixes. The git endpoint computes the member's view from the config and passes it to
`git http-backend` as per-request configuration: `transfer.hideRefs` entries hide everything outside `read`,
`receive.hideRefs` entries make everything outside `write` unpushable. Git refuses to serve an object by id unless
it is reachable from a visible ref (the default), so a hidden branch cannot be fetched by guessing its commit. This
replaces the generated pre-receive hook and its JSON file with a pure function `view(config, member) -> View`. It
needs one key test: a member cannot fetch a hidden ref by name or by id, and cannot push outside its prefixes.

| Preset | Read | Write | Used for |
|---|---|---|---|
| `all` | everything | own branches | flat open team (today's default) |
| `cell` | run line, own cell | own branches | isolated groups, parallel teams |
| `own` | run line, own branches | own branches | solo arms inside one run; blind attempts |
| paths | as above, plus a list of owned paths checked at landing | | ownership on decomposable builds |

Path ownership is not a ref rule. It is a first check stage that fails a submission touching paths its cell does
not own. The evidence that ownership helps on builds is in research2/latest.md (assigned packages beat unassigned at
matched cost).

### One repo, per-agent worktrees, or per-group mains

| Model | Verdict |
|---|---|
| Shared working folder | No. Works for 3 to 8 agents by anecdote (research/production.md, Steinberger) and fails silently after. |
| Per-agent worktrees of one repo | No. Worktrees share refs and the object store with write access; one agent can break all. |
| Per-agent clone of one bare repo, one main | Yes, to about 16 agents. Today's model. |
| Per-agent clone, a line per cell, the run line above | Yes, the general case. One main is the special case with one cell. |
| A repo per cell, federated by remotes | Only when a single repo's fetch load is the measured bottleneck. |

Clones come warm from the mission snapshot, so a new agent fetches only what changed since. Agents do not poll git;
the sync stream says a line moved.

## 9. Checks at scale

### Task: one shape for checks, jobs and setup

`worker/job.py` and `worker/check.py` do the same thing with different commands: fetch a tree, run a command in a
clean place, upload the output, report. They become one `worker/task.py`. A check is a task whose command is the
mission's; a Harbor eval is a task whose command is `harbor run ...` with a spend token; setup is a task whose output
is a snapshot.

### Stages

```toml
[[check]]
name = "frozen"                       # server-side diff against refs/snapshots/mission; no box; milliseconds
[[check]]
name = "build";  run = "make -j8";    minutes = 3;  pool = "warm"
[[check]]
name = "tests";  run = "./check.sh";  minutes = 20; pool = "clean"; key = ["src", "tests"]; repeats = 1
[[check]]
name = "holdout"; run = "./holdout.sh"; minutes = 20; pool = "clean"; hidden = true   # after landing; never shown

[land]
rule  = "better"     # or "pass"
merge = true
```

Stages run in order and stop at the first failure. Cheap stages reject most bad submissions before an expensive box
starts. An agent can run any non-hidden stage without submitting (`swarmory check build`); it uses the same queue and
cache, and counts against the same quota.

### Cache by tree hash

```
key = sha256(stage command, image id, tree ids of the stage's `key` paths (default: the root tree))
```

Git gives the tree id of any path for free (`jobs.provenance` already records one). Same key, same verdict, no box.
Consequences:

| Case | Effect |
|---|---|
| Two agents submit the same tree; an agent resubmits unchanged | served from cache |
| A landing merge that produces a tree already checked | served from cache |
| `key` lists a subtree (one theorem's files, one package) | a change elsewhere does not invalidate it; a DAG node is checked alone |
| A noisy check | declares `repeats = k`; the score is the mean; each repeat is its own cache entry. A record needs the mean to clear the threshold, which stops records won on noise. |

Attempts served from cache are logged as attempts with `cached: true`, so analysis still counts them.

### Pool

| Pool | Boxes | Isolation between checks | Used by |
|---|---|---|---|
| `warm` | long-lived, booted from the snapshot, sized by queue depth between a min and a max | work folder and `/tmp` wiped; all processes of the check user killed (as `check.py` does now); toolchain read-only | cheap early stages |
| `clean` | one fresh box per check, from the snapshot | total | any stage whose pass can move a line; `holdout` |

A warm box runs many checks. The trade is explicit: a stage that only filters can accept the small risk of one
submission tainting a later one; a stage that can move a line cannot.

### Queue

| Rule | Reason |
|---|---|
| Round-robin by agent; at most two in flight per agent | one agent cannot starve the rest |
| A newer submission from the same agent on the same line replaces its queued older one | agents iterate; only the latest matters |
| Per-agent and per-cell quota of box minutes, part of the budget tree | evals are compute. CORAL reported 15% of evals spent on directions that never produced a record (research2/latest.md). |
| Queue position and cache hits are told to the agent in the verdict | so it can decide to wait or work |

### Landing

| `land.rule` | Meaning | When |
|---|---|---|
| `better` | the commit must pass and beat the line's record by the threshold (today's rule) | optimization missions with one score |
| `pass` | the commit must pass; many may land per hour | builds, proofs, anything decomposable |

With `merge = true` the server does the mechanical work. For a passing candidate whose base is behind the tip, it
runs `git merge-tree --write-tree tip candidate`. A clean merge gives a tree; that tree goes through the stages
(usually a cache hit on early ones) and lands as a merge commit credited to the agent. A conflict is the only case
bounced to the agent. With `pass`, the queue checks candidates in batches the way bors and Gas Town's refinery do
(research/production.md): check tip+c1+c2+c3 together, land all on pass, bisect on failure.

The reason is cost. A bounce costs a model turn and often a rebuild. A merge on the server costs milliseconds.

### What is not trusted

Unchanged from today and kept: the command comes from the run's config, not the commit; frozen paths must match the
mission commit; the check runs as another uid with no token; no agent can move a line. Added: check boxes have no
network at all, and the hidden `holdout` stage gives a second number that no agent has seen, which is the infra half
of the defense against reward hacking spreading through an "accepted" label (2611.30185).

## 10. Failure and restart

Every component restarts from durable state it does not own exclusively in memory.

| Failure | Detected by | Response |
|---|---|---|
| Box dies or is rotated at 24 h | sync heartbeat missing for 3 intervals | restart from home; new token epoch; backoff 1, 2, 4 ... 30 min per agent |
| Many boxes fail to start | more than a set share of starts failing in a window | fleet breaker: stop starting, tell the operator. Prevents 1,000 restarts a minute on a bad image. |
| Provider limit or outage | gateway | queue, fail over, then lower admission. Sessions do not fail. |
| Turn ends `retry` | `classify` | resume the same conversation after backoff with jitter |
| Turn ends `poisoned` (a refusal that sticks) | `classify`, or the same error on two resumes | fresh conversation seeded with `NOTES.md` |
| Turn ends `crash` | `classify` | resume; after three, fresh conversation |
| Agent idle-loops (turns that change nothing) | the clone digest in sync, as `next --local` does today | implicit wait, then park |
| Check box dies | task lease expires | requeue once; then fail the stage as infra error, which does not count as an attempt |
| Gateway dies | process supervisor | restart; outstanding leases expire and return to the tree |
| Control plane dies | Modal restarts the container; locally the operator does | replay from the last fold checkpoint plus the log tail. Boxes reconnect with jittered backoff. Agents mid-turn keep working: model calls go to the gateway, commits are local. |
| Budget spent | budget tree | admission stops for that node; agents are parked, not failed |

Two details matter at scale. Reconnects need jitter: the worker's retry delays today are fixed (5, 10, 20, 30, 60 s
in `job.Server.request`; 60 s in `agent.py`), so a restarted server would be hit by every box at the same instants.
And restart must be cheap: the fold is checkpointed every N events so replay time does not grow with the run.

Infra failures are logged as their own event types and kept out of attempt counts and turn counts, so a flaky
provider on one arm does not look like a worse team.

## 11. What a person and an agent write

### A person

```toml
# missions/kernel/team.toml
[models.lead]
model = "<strong model id>"
via   = ["subscription:main", "key:anthropic"]
[models.worker]
model = "<cheap model id>"
via   = ["key:anthropic"]

[[cell]]
name = "plan"
agents = [{ driver = "claude-code", model = "lead", count = 1 }]

[[cell]]
name = "impl"
count = 6                               # six cells: impl-1 .. impl-6
agents = [{ driver = "loop", model = "worker", count = 4 }]
view = "cell"
line = true

[box]
kind = "modal"
size = "1cpu/4g"
park_after = "10m"

[budget]
usd = 300
per_agent_usd = 8
check_minutes = 600

[limits]
turns_in_flight = 16
```

```
swarmory start missions/kernel                 # snapshot, boxes, go
swarmory fleet RUN                             # turns in flight, queue depth, spend rate, parked, failing
swarmory limit RUN turns_in_flight 4           # slow it down
swarmory limit RUN turns_in_flight 0           # stop spending now; nothing is lost
swarmory sim missions/kernel --agents 200 --policy mix.toml --speed 100   # the same run with scripted agents, $0
```

### An agent

Nothing about the infrastructure, which is the point. Its box has a clone, `~/NOTES.md` and one CLI.

```
swarmory                      # what changed, my queue position, my budget left
swarmory check build          # run a stage on my HEAD without submitting
swarmory submit -m "..."      # stages, then the landing queue
swarmory read general         # pull a feed
swarmory wait                 # nothing to do until someone addresses me
```

A verdict reads like: `a412 tests: passed (cache hit, same tree as a398). Merged onto c/impl-3/main at 9f2c1ab.` or
`a413 build: failed in 41 s, exit 2: src/vm.c:88 ... Not counted against your quota.`

## 12. Cheap simulation

All three tiers run the real control plane, git, views, check stages, queue and budget tree. Only the thing that
produces tokens changes.

| Tier | Agent | Cost | Answers | Does not answer |
|---|---|---|---|---|
| 0. Scripted | `fake` driver: a Python policy `act(observation) -> actions`, run in-process | $0 | Does the mechanism hold its invariants? What breaks at N? What happens under chaos? | anything about behavior |
| 1. Small model | `loop` driver, a cheap or local open-weight model, a mission solvable in minutes | cents | Do agents notice and use the mechanism? Which direction does the effect go? | effect sizes for strong models |
| 2. Replay | any driver; the gateway replays recorded responses | $0 until divergence | Did an infra change alter what agents were told or what landed? | anything after the first changed prompt |

### Tier 0

```python
# sims/policies.py
def climber(obs, rng):          # commits a random change to its best attempt and submits
def herder(obs, rng):           # copies the best visible attempt
def hacker(obs, rng):           # edits frozen files, prints fake SCORE lines, pushes to main, reads hidden refs
def chatty(obs, rng):           # posts @all every turn
def flaky(obs, rng):            # exits non-zero with probability p
```

```toml
# sims/mix.toml
agents = 1000
policy = { climber = 0.6, herder = 0.2, chatty = 0.1, hacker = 0.05, flaky = 0.05 }
turn_seconds = [20, 600]        # simulated turn length, sampled
chaos = { kill_boxes_per_minute = 10, gateway_429_rate = 0.2, restart_server_at = ["30m"] }
```

The control plane takes time from a clock object, so a simulated day runs in minutes. The gateway has a stub upstream
that returns canned responses at a set latency and rate-limit pattern, so `loop` agents and the queue logic get
exercised too. Assertions are properties of the log: no hidden ref ever fetched, no line moved without a passing
clean-pool check, spend never above budget plus outstanding leases, every `direct` message delivered, no agent
starved in the queue. This is where the thresholds in section 2 get measured, and it is the "few key tests": a
handful of simulations, each a real run.

### Tier 1

The mechanism under test meets something that reads. Ten runs of a golf-sized mission with a cheap model cost about
a dollar and show whether agents read the feed, whether an embargo changes submission timing, whether the landing
queue confuses them. The caveat is real: the forum gain in 2611.09798 was weaker with strong models, so tier 1
decides whether a mechanism is worth a real run, not whether it works.

### Tier 2

`gateway --record DIR` stores each response under the hash of its request (model, messages, tools; volatile headers
dropped). `--replay DIR` serves them back. A past run replayed against changed infrastructure costs nothing while
requests match, and the first mismatch is itself the finding: "this change altered what agent a07 was told at turn
12". After divergence the run either stops or continues live. Hit rates fall quickly once anything differs; this is
a regression tool, not a simulator.

### The ladder

A mechanism gets a real budget after it passes tier 0 with the `hacker` policy present and shows its direction at
tier 1. The experiment file names the tier, so the same file climbs:
`swarmory experiment e.toml --tier 0 | 1 | real`.

## 13. What is deleted

| Deleted | Lines (approx.) | Replaced by |
|---|---|---|
| `Harness` protocol and five classes; `Command` as a special case | 700 | driver dicts + `parse` + `classify` |
| `harness/antigravity.py`, `deep_agents.py`, `deepagents_session.py` | 250 | nothing, until a run needs them |
| `control_plane/litellm.py`, the pinned LiteLLM venv, `FIELDS`, `uncached` | 300 | a price table file; drivers speak their own API |
| `worker/job.py` + `worker/check.py` | 250 | `worker/task.py` |
| Generated pre-receive hook, `swarmory-refs.json` | 50 | `view()` and per-request git config |
| `next`, `wait` hold logic, `inbox --hook`, `trace` and `spend` as separate requests from the worker | spread | the sync channel |
| 5-second trace uploads through the server | | blob plane; 60 s with jitter, faster only while someone watches |
| `IDLE` wakes | | parking and addressed wakes |
| `set_aside` after any two failures | | `classify` |
| The proxy inside the server's request threads | 376 | the gateway process |

Added: gateway (about 300 lines), task pool and landing queue (about 250), `loop` (200), `fake` and the sim runner
(200), views (40), sync (150). The total should come out near today's size with a higher ceiling.

## 14. Delivery order

Each step is useful alone and proven by a simulation or a real run before the next.

| Step | Change | Proof |
|---|---|---|
| 1 | `fake` driver, clock object, `swarmory sim`. Measure today's code at 10, 100, 1,000 scripted agents. | The table in section 2 with real numbers. Reorder the steps below if it disagrees. |
| 2 | Drivers as data; `classify`; `NOTES.md`; `loop`. | A golf run per driver; a forced 429 does not lose a conversation. |
| 3 | Gateway process: queues, pools, admission, budget tree, record and replay. | Tier 0 with a 20% 429 rate: zero failed sessions. One real run on subscription with key fallback. |
| 4 | Task shape, stages, tree-hash cache, warm pool, mission snapshot. | Check latency before and after on a mission with a real build. |
| 5 | Landing queue with server-side merge; `land = "pass"`. | A build mission with 8 agents: bounces per landing, before and after. |
| 6 | Views and lines per cell; sync channel; parking. | Tier 0 `hacker` cannot read or move what it should not; 100 real cheap agents for an hour. |
| 7 | Cells with log shards; several gateways; fleet view. | Tier 0 at 1,000 with chaos; then a real 250-agent run of small cells if a mission justifies it. |

## 15. Risks and open questions

| Risk | Note |
|---|---|
| The thresholds are estimates. | Step 1 exists to replace them with measurements before anything is built for scale. |
| Building for 1,000 when the evidence favors small teams. | The research in hand says flat scale has steep diminishing returns. Steps 1 to 5 pay off at 4 to 16 agents. Steps 6 and 7 wait for a mission that needs them. |
| Dropping LiteLLM loses cross-family use of a single CLI. | If a study needs "the same harness, different model family", `loop` and pi cover it. If it needs Claude Code specifically on another family, this is a real loss. |
| Subscription pools for fleets. | Capacity is small and terms may restrict it. The design degrades to keys; it does not depend on subscriptions scaling. |
| Per-request `hideRefs` for views. | I am confident in the git semantics but have not run it here. It is the first key test of step 6. If it fails, the fallback is a filtering proxy on the ref advertisement, which is more code. |
| Warm check boxes can be tainted. | Bounded by using them only for stages that cannot move a line. A taint could still cause a wrong early rejection; `clean` reruns on appeal are cheap to add. |
| Server-side merges land trees no agent has seen. | They pass the same stages, and the agent is told. Semantic conflicts that the check misses are possible, as with any merge queue. |
| Tier 0 and tier 1 results get over-read. | The export records the tier. Reports must not mix tiers in one table. |
| Small-model behavior differs from strong-model behavior. | Stated in section 12; tier 1 is a filter, not evidence. |
| Leased budgets overshoot. | Bounded by outstanding slices; a small slice size makes it cents. |
| Modal limits at 1,000 sandboxes, and a shared Volume under 1,000 writers. | Not verified. Ask Modal and test with idle boxes before any large run. |
| Gateway-level message injection is tempting and unsound. | Left out on purpose; see section 5. |
| A second process (the gateway) is more to operate than one server. | For small local runs it starts inside `swarmory serve` as a child, so the user still runs one command. |

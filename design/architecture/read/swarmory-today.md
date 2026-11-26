# Swarmory on main today: design catalog

**Goal (the owner's).** Compare the tournament's decision with legion and msgboard, keep swarmory's unique goals in
view, and decide what to build. This file is one input: what swarmory on `main` decides today, on all twelve
dimensions, with evidence, and what the tournament's testers found wrong with "today's code".

**Scope and a correction.** `main` is `bf8cbbe` (ran: `git rev-parse main`). The tournament's "today's code" is not
`main`. It is `a518423` on branch `worktree-swarm-primitives`, which is 17 commits ahead of `main` and 3 behind (ran:
`git log --oneline main..a518423 | wc -l` gives 17, the reverse gives 3; `evolve/PROTO.md:204-206` says the same).
`a518423` adds the gate, the check worker, groups, triggers and pages (`gate.py` 193 lines, `swarm.py` 248,
`worker/check.py` 111; ran: `git diff --stat main a518423 -- swarmory`). `main` has none of them. So most of evolve's
TEST.md findings (home_tamper, check_peek, dispute, stall, units, embargo) are about code that is not on `main`. The
table in section 3 maps each finding to `main`.

Evidence marks: **read** (I opened the line), **ran** (I executed it), **inferred** (reasoned from read code or the
standard library, not run). Paths are relative to `/Users/vivektrivedy/Documents/agent_projects/swarmory` unless
they start with `SP/` (the scratchpad) or name `a518423`.

Principles applied (poteto-mode leaves read this session): Model the Domain, Foundational Thinking, Make Operations
Idempotent, Laziness Protocol.

## 0. Shape in one table

| Part | Size (ran: `wc -l`) | What it owns |
|---|---|---|
| `swarmory/control_plane/` | team 592, server 466, verbs 465, runs 448, proxy 434, jobs 292, litellm 245, supervisor 197, traces 138, prompt 92, policy 58 | The one server: log, team, verbs, auth table, git remote, gateway, supervisor, viewer |
| `swarmory/control_plane/view.html` | 2,121 lines, 143 KB | The viewer, one file, scripts pinned by CSP hash |
| `swarmory/harness/` | 7 files, 30 to 131 lines each | One file per coding agent, plus `Command` for any other |
| `swarmory/worker/` | agent 318, job 148, prompt.md 125 | What runs on an agent's or a job's machine, stdlib only |
| `swarmory/backends/` | local 153, modal 198, base 39 | Where workers run |
| `swarmory/cli.py` | 858 | The one command for operator and agents |
| `swarmory/harbor.py` | 219 | Harbor jobs: seal check, command, report |
| Total Python in `swarmory/` | 6,438 | |
| `tests/` | 3,377 lines incl. e2e scripts and a TLA+ model | |

The data shape: one append-only JSON-lines event log per run (`log.jsonl`) folded by one `apply()` into in-memory
maps, plus a separate spend ledger (`ledger.jsonl`), a mutable `config.json`, and a bare git repo (`work.git`). A run
is a folder (`runs.py:1-4`, read).

## 1. Decisions by dimension

### D1. Core data model and source of truth

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Team state (members, channels, DMs, issues, messages, read marks, deliveries, turns, waits, worker starts, pushes, jobs) is events in one append-only `log.jsonl`, replayed into memory at load by one `apply()` used for live writes and replay alike. | `team.py:1-3`, `team.py:117-130`, `team.py:132-188` (read) | Stated: "the file's order is the order everyone sees" (`team.py:2-3`). | Right base for goal 6 (replay) and goal 1 (audit). It is already event-sourced. What is missing is a stable event schema and a protected envelope. |
| The envelope is built as `{"seq": self.seq + 1, "at": time.time(), **ev}`, so a payload key `seq` or `at` overwrites it. | `team.py:118` (read) | None stated. | Same bug evolve's tester found (`SP/protos/evolve/TEST.md:92-95`). No caller on `main` passes `seq` or `at` today (inferred: grep of append callers, `team.py:513`, `jobs.py:219,249,268,288`), but any new mechanism can. DECISION.md row 2 fixes it in the kernel. |
| Jobs keep their events in the same log through an `also` hook; Team does not know them. | `team.py:84-86`, `team.py:185-186`, `jobs.py:132-153` (read) | Stated: "Jobs keeps its events (job, claim, finish, cancel) in the team's log" (`jobs.py:11-12`). | One log, two folds. Fine. A second subsystem already needs a fold hook, which is the seam the tournament generalised. |
| Spend is a second log, `ledger.jsonl`, written by the gateway under its own lock and fsynced per call. | `proxy.py:214-227`, `proxy.py:418-430` (read) | Stated: "budgets are counted from the ledger: a crash must not forget a call" (`proxy.py:430`). | Two logs with two orders. A cost vector per condition (goal 1) must join them by time. Acceptable, but a single log would give one order. |
| `config.json` is mutable state outside the log: `stopped` is written into it. Deadline, budget, team, grants live there too. | `runs.py:132-136`, `runs.py:303-307` (read) | Atomic write by rename (`runs.py:303-307`). | A second source of truth for run state. A stop is not an event, so replaying the log alone does not say when the run stopped. |
| Code is authoritative in git (`work.git`), main only. The log records pushes as events "for no one", but git decides. | `server.py:275-278`, `team.py:509-513`, `runs.py:57-64` (read) | Stated: pushes are "logged before the answer, so a pusher that reads the log sees it" (`server.py:275-276`). | Git as the artifact store is right. There is no record event: nothing in the log says which commit scored what. That is the gate's job, absent on `main`. |
| Tokens are kept only as SHA-256 digests; the log carries digests, and export and feed strip every key ending in `sha256`. | `policy.py:44-46`, `team.py:137-142`, `runs.py:74-79` (read) | Stated: "A token's digest, which is all the server keeps of it" (`policy.py:45`). | Good. Keep it. |
| Some event types are not fsynced (`read`, `delivered`, `turn`, `wait`). | `team.py:122-123` (read) | Stated: "a crash that loses one only replays a turn or wait" (`team.py:122`). | A deliberate at-least-once delivery. Fine for coordination. A research log that counts turns would undercount after a crash (inferred). |
| One `threading.Lock` per run covers every Team write and most reads. | `team.py:88`, `team.py:353`, `team.py:392` and every verb (read) | Stated: "One lock covers every write" (`team.py:2`). | Simple and correct at small n. Member auth is a linear scan under that lock (`team.py:351-355`, read), so cost grows with team size (inferred). |

### D2. Agent coordination and communication

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Channels (general for all, members can make more), DMs (`dm:a:b`), and issue threads are one "conversation" type. | `team.py:238-262`, `team.py:422-436` (read) | One address space for `send`. | A good minimal model. |
| Addressing is computed once at post and logged as `recipients`: DM partner, @mentions, @all, @channel/@here, the replied-to author, issue subscribers. | `team.py:21`, `team.py:219-222`, `team.py:273-294` (read) | Logged so replay needs no re-derivation (`team.py:199-200`). | Logged recipients make delivery replayable. Keep. |
| Visibility: any member may read any channel and any issue; only DMs between two others are hidden, and the operator sees them. The view link sees everything. | `team.py:264-266`, `team.py:372-378`, `policy.py:19` (read) | Stated: "the viewer polls, which holds every DM" (`policy.py:19`). | No groups, no private channels, no embargo. A design that varies visibility (goal 1) has nothing to vary on `main`. a518423 adds groups and `reads` (`a518423:swarmory/control_plane/swarm.py:5-6`, read). |
| Delivery has three paths: the turn prompt (`next`), a mid-turn hook after each tool call (`inbox`), and explicit `read`. Each moves read marks only up to the first unread message not shown. | `team.py:517-526`, `team.py:546-554`, `team.py:329-341`, `harness/base.py:15-18` (read) | Modelled in TLA+ (`tests/model/Delivery.tla:1-6`, read; README:209-210). | Strong. A checked delivery model is rare. The hook is per harness, so a `Command` agent sees messages only at its next turn (`command.py:4-5`, read). |
| Wake and long-poll: `wait` and `next` hold a request up to HOLD = 120 s, settle 10 s so a burst is one turn, and an idle agent's next turn starts after 240 s anyway. Only the newest held call per member answers. | `swarmory/__init__.py:12`, `team.py:26-27`, `team.py:528-589` (read) | Stated: HOLD stays under Modal's 150 s web limit (`__init__.py:12`). | Sound. Each held call is a server thread (`modal.py:171` allows 1000 inputs), so n agents hold n threads (inferred). |
| Presence is the worker's state in `status` (running, down, waiting for main), not a chat presence. | `runs.py:138-154` (read) | Operator-facing only. | Agents cannot see who is live. Fine for now. |
| No server-posted triggers, schedules, conferences or roles beyond a one-line `role` string in the prompt. | `prompt.py:76-92`, `verbs.py:352-465` (read: no such verb) | Stated in the skill: coordination lives in BRIEF.md and team.toml (`skills/swarmory/references/research.md:3-4`, read). | The coordination mechanism is prose. For goal 1 this is the gap: a researcher cannot vary a mechanism except by editing the brief. |

### D3. Work allocation and task model

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The board: issues with status `todo/doing/done/canceled`, assignees, subscribers, and an activity line in the thread for each change. | `team.py:23`, `team.py:158-172`, `team.py:296-300`, `team.py:463-507` (read) | GitHub-like, familiar to agents. | Fine as a product feature. |
| A claim is `assign --if-unassigned`, refused if anyone holds the issue. No lease, no expiry, no link from claim to files or commits. | `team.py:481-495`, `worker/prompt.md:71-79` (read) | Stated in the prompt: name the files in the issue and read `doing` issues first (`prompt.md:75-77`). | Advisory claims. A dead agent's claim never frees. The tournament's claims prototype exists for this. |
| One shared `main`. The pre-receive hook takes only `refs/heads/main` and `refs/submit/*`; no force-push, no delete. | `runs.py:57-64`, `runs.py:440-447` (read) | Stated: "work pushed to any other branch is work nobody sees" (`runs.py:445`). | Every agent writes main directly and nothing checks a push. On a shared line, the tournament measured 67% to 88% of 100-agent work refused under a gate (`SP/protos/DECISION.md:124`, read). On `main` there is no refusal at all, so broken pushes land. |
| The mission is the first commit on main; agents start only once main exists. | `seed.py:36-58`, `runs.py:124-130` (read) | Stated: "pushed to a new run as the first commit on main, which is what starts its agents" (`seed.py:1-2`). | Simple. The mission is mutable by any agent afterwards (it is just files on main), and the prompt is re-rendered from main's BRIEF.md at every worker start (`supervisor.py:161-163`, `prompt.py:41-53`, read). An agent can rewrite its teammates' next starting brief. |
| Harbor jobs are a second task type: commit plus path plus params, pinned under `refs/jobs/<id>`, run by a job worker. | `jobs.py:1-12`, `jobs.py:196-223` (read) | Stated: "a result names exactly the content it ran on" (`jobs.py:5-6`). | Content-addressed provenance (tree id) is the right idea for results. It is used only for evals, not for the mission's own check. |

### D4. Agent runtime, harness abstraction and tools

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| A harness is a class with a fixed protocol: `cli`, `install`, `provider`, `login`, `home`, `conversations`, `hooks`, `env()`, `prepare()`, `command()`, `signin()`, `parse()`. Built-ins: Claude Code, Codex, Antigravity, Deep Agents, pi. | `harness/base.py:36-73`, `harness/__init__.py:12` (read) | Stated: "a new built-in harness is one file in this folder and one entry here" (`harness/__init__.py:1-2`). | Serves goal 4 well. The protocol is small and real. |
| Any other agent joins via `Command` with `run`, `resume`, `setup` templates from team.toml. | `harness/command.py:1-57`, `runs.py:336-338` (read) | Stated in README:94-103. | Good escape hatch. Its traces are plain text and it gets no mid-turn messages. |
| Turn loop: each turn is one headless session that resumes the same conversation; between turns the worker blocks in `swarmory next`, whose answer is the next prompt. Two failures in a row set the conversation aside and start fresh. | `worker/agent.py:1-11`, `agent.py:202-212`, `agent.py:229-292`, `agent.py:186-200` (read) | Stated in the module docstring. | A clean, harness-neutral loop. The policy (when to fresh-start) is hard-coded, which a researcher might want to vary (goal 1). |
| Tools are injected as one CLI (`swarmory ...`) plus a PostToolUse hook; no MCP inside agents. The starting prompt (`worker/prompt.md`) teaches the commands and a default way of working. | `worker/prompt.md:41-117`, `harness/base.py:15-18`, `claude_code.py:29-34` (read) | CLI works for every harness. | Portable across harnesses. The default teamwork protocol is 50 lines of prose in one template, which is the de facto "design" of every run. |
| Claude Code runs `-p --dangerously-skip-permissions --setting-sources user`, with wakeup and cron tools disallowed. Repo instruction files do not load; the prompt says they are documentation. | `claude_code.py:39-45`, `worker/prompt.md:11-13` (read) | Stated: those tools "keep `claude -p` sleeping" (`claude_code.py:43`). | Good hygiene: the brief is the only instruction. |
| Mission skills in `.agents/skills` are symlinked into each harness's skill folder every start; `setup.sh` runs every start. | `agent.py:53-68`, `agent.py:135-150` (read) | A restarted sandbox lost what was outside HOME. | Good. |

### D5. Isolation, sandboxing and trust boundary

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| One table decides every request: five token kinds (operator, member, job, spend, view) by action, with `OWN` for a job's own resources. | `policy.py:1-58`, `server.py:134-142` (read) | Stated: "Nothing else decides a permission" (`policy.py:10`). | A good boundary shape. It authorizes actions, not content: what a member may read inside `team` is decided again in `team.py` (`hidden()`, `may_get()`). |
| A member's token is minted per worker start and logged as a digest before the worker gets it; the old one stops working. | `supervisor.py:164-166`, `team.py:138-142` (read) | Stated in `supervisor.py:7-9`. | Good: a killed or duplicated worker loses access. |
| Locally, agents run as the operator's OS user, with their own HOME, open network, and permission prompts off. Staying out of other folders is a sentence in the prompt. | `backends/local.py:1-3`, `local.py:79-92`, `prompt.py:62-63`, README:195 (read) | Stated: "Locally, agents run as you with permission prompts off" (README:195). | Local mode has no trust boundary. An agent can read the server's data folder, including every DM in `log.jsonl` and the operator's `~/.swarmory/login`, which holds the operator token (inferred: same uid, `cli.py:507-516` writes the login 0600 to the operator's HOME). No result produced locally can claim goal 2. |
| On Modal, each agent is its own sandbox, mounts only its own Volume subfolder, and reaches only the server plus `--allow` hosts. Keys stay in the server's secret. | `backends/modal.py:17-23`, `modal.py:120-135`, `supervisor.py:132-134` (read) | Stated: "Each agent's sandbox reaches the server and nothing else" (README:176-177). | Real isolation. Agents still share one repo with full read of every ref but `refs/jobs` (`runs.py:443`, read), so cross-agent content isolation does not exist. |
| Provider keys never leave the server process; agents call the gateway with their run token as the key. | `proxy.py:1-3`, `backends/base.py:12`, `harness/base.py:79-84` (read) | Stated: keys "are never passed on, not even to git or a worker" (`server.py:13-14`). | Good. Matches goal 4's subscription-first rule at the gateway. |
| `--grant NAME` gives every agent an env var or Modal secret. | `local.py:149-151`, `modal.py:132-134`, SKILL.md:364-365 (read) | The person's choice. | Fine, documented as spendable. |
| The view link is a token derived from the operator token and sees the whole run, DMs included. | `runs.py:68-71`, `policy.py:19` (read) | Sharing a read-only page. | Fine for a product. A blinded comparison would need a projection. |

### D6. Verification, scoring and the gate

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| `main` has no gate. Any member pushes to main; nothing runs a check on the server side. | `runs.py:57-64` (read); `verbs.py:352-465` has no submit verb (read) | The check is the brief's: "Run the project's checks before you push" (`worker/prompt.md:93-94`, read). | Goal 2 is not met on `main`. Scores are what agents report. a518423 adds the gate (`a518423:swarmory/control_plane/gate.py:1-9`, read). |
| The person checks at the end by exporting and running the brief's check by hand. | `skills/swarmory/SKILL.md:169-179` (read) | Stated in the skill. | Manual. No sealed holdout, no stored verdict. |
| Harbor jobs are verified evals: the server pins commit and tree, refuses a task.toml that is not sealed (no network, no `${...}`, no docker-compose), and only the job's own token can `finish`. The result is posted by the server, not the member. | `harbor.py:1-14`, `jobs.py:177-194`, `policy.py:28-29`, `jobs.py:273-292` (read) | Stated in `harbor.py:5-14`. | Provenance and anti-exfiltration are careful. The verifier is part of the task folder an agent commits (`jobs.py:3-6`), so a job proves "this content got this reward", not "the reward is honest". Right for eval-factory, wrong as a mission gate. |
| A local job worker runs as the operator with the server's HOME (for Harbor's Modal login). | `local.py:88-90`, `jobs.py:27` (read) | Harbor needs the Modal token. | A local agent and a local job worker share a uid, so an agent could reach a job's token (inferred, not run). |

### D7. Experiment specification and extensibility

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| A run's spec is a mission folder: `BRIEF.md` (required), `team.toml` (`harness`, `model`, `name`, `role`, `args`, `count`), `setup.sh`, `.agents/skills/`. The start request's options (hours, budget, grant, allow, jobs, subscription) go in `config.json`. | `skills/swarmory/SKILL.md:289-331`, `cli.py:596-646`, `runs.py:395-397` (read) | Stated: "Fix what you see in the next run's mission, not with messages" (SKILL.md:394-395). | The only knobs are team composition and prose. There is no condition hash, no replicate id, no seed, no baseline arm. Goal 1 is not served by `main`. |
| Coordination mechanisms are not code. The skill's research table says "Swarmory's code makes none of them". | `skills/swarmory/references/research.md:3-4` (read) | Keep the core small; let the brief decide. | Clean, but a researcher cannot express "wake on record" or "groups of 4" except as instructions that agents may ignore. The tournament's extension seam answers this. |
| Harness extensibility is a file plus a list entry, or a `Command` from team.toml. Backends implement a 4-method protocol. | `harness/__init__.py:1-30`, `backends/base.py:26-39` (read) | Stated. | This is the one place `main` already has pi-style extensibility (goal 5). |
| Comparison is `tools/compare.py`: a column per exported run of messages, issues, turns, pushes, commits, calls, tokens, cost. | `tools/compare.py:1-40` (read) | Stated in `research.md:16-17`: "compare two versions on the same mission". | Descriptive counts, n = 1 per arm, no score, no interval. A start on goal 1's cost vector, not a measurement. |

### D8. Durability, restart, idempotency and replay

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Replay skips and truncates a torn last line, and refuses a bad line before the last. A failed log write exits the server so restart replays what landed. | `team.py:51-71`, `team.py:124-126` (read) | Stated in both docstrings. | Correct crash semantics for an append-only log. |
| Writes carry client nonces; a repeated write with the same nonce returns the first result. Covers send, channel, new, assign, move, job. Cancel has none. | `team.py:187-188`, `team.py:268-271`, `jobs.py:201,214`, `cli.py:348` (read) | Stated: cancel "is tried once: it has no nonce" (`cli.py:348`). | Good idempotency for retries (Make Operations Idempotent). |
| Workers outlive the server. A restarted server reloads running runs and finds live workers by pid file plus process start time (local) or sandbox tags (Modal). | `server.py:424-426`, `runs.py:406-408`, `local.py:5-7`, `local.py:108-120`, `modal.py:137-144` (read) | Stated in `local.py:5-7`. | Strong. A restart duplicates no worker. |
| The supervisor's `plan()` is pure; `tick()` rereads `live` if another tick ran, so it never starts a running agent twice (which would revoke its token). | `supervisor.py:47-62`, `supervisor.py:96-122` (read) | Stated in `supervisor.py:97-100`. | A reconcile loop in the right shape. |
| An agent's HOME and clone live on the Volume, so a restarted sandbox resumes the same coding-agent conversation. | `agent.py:9-11`, `modal.py:122-131` (read) | Stated. | Good for the product. For replay it means the conversation is state outside the log. |
| A claimed job whose worker vanished is failed after 60 s (not requeued). | `supervisor.py:31`, `supervisor.py:58-59`, `supervisor.py:154-156` (read) | Stated: "A job whose worker started and is gone is failed" (`supervisor.py:49-50`). | Evolve's "orphaned claimed check" fault (`SP/protos/evolve/PROTO.md:183`, read) was in a518423's check path. On `main`'s job path the job fails instead of hanging (inferred from these lines, not run). |
| Export is a tar of config, log, ledger, files, traces (masked) and a git bundle of every ref. | `runs.py:270-295` (read) | Stated: "Copying a run's folder into another server's runs/ ... serves the run" (`runs.py:3-4`). | A complete audit bundle. There is no replay tool that refolds an export and compares digests. The tournament added that. |

### D9. Infrastructure, deployment and scale

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Two backends: local process groups and Modal sandboxes. No HF Jobs, Slurm or Spaces. | `server.py:439`, `backends/` (read) | Stated in README. | Enough for the product. Scale-out research needs a third backend or Modal only. |
| On Modal the server is one always-on container (`min_containers=1, max_containers=1`) with up to 1000 concurrent inputs, on a Volume. Agents are sandboxes of a separate app so a deploy stops no worker. | `modal.py:165-181`, `modal.py:17-21` (read) | Stated: "two would write one data directory" (`modal.py:169`). | Single writer by construction. The ceiling is one process. |
| The HTTP server is stdlib `ThreadingHTTPServer`, with no `request_queue_size` set, so the listen backlog is Python's default of 5. | `server.py:401-403` (read); stdlib default (inferred) | None stated. | Evolve hit 47 of 200 "connection refused" at 100 agents from this on a518423 (`SP/protos/evolve/PROTO.md:186`, read). `main` has the same line (grep finds no `request_queue_size`, ran). DECISION.md step 1 lands the fix on `main`. |
| Load-test evidence on `main`: none. | No load test in `tests/` (read the listing) | | The only numbers are evolve's B7 on a518423: 100 agents, 5.4 events/s, step p50 9.2 s (`SP/protos/evolve/TEST.md:42`, read). |

### D10. Inference, cost and metering

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Every model call goes through the run's gateway, which forwards an allow-list of routes (Anthropic Messages, OpenAI Responses and Chat, Gemini), reads usage from the reply, prices it from LiteLLM's table, and appends a ledger row per call. | `proxy.py:1-14`, `proxy.py:44-55`, `proxy.py:121-159`, `proxy.py:415-430` (read) | Stated. | This is the meter goal 1 needs. Rows have `who`, `model`, tokens and `usd`, and a `job` field. |
| Cross-provider calls go to a local LiteLLM child that translates; native calls never touch it. | `litellm.py:1-11`, `proxy.py:329-339` (read) | Any harness, any model. | Serves goal 4. |
| Budgets: run and per-job, enforced before each call with an in-flight reservation; a model with no price is refused when budgeted. `--budget` is required at the CLI. | `proxy.py:252-286`, `proxy.py:320-325`, `cli.py:672` (read) | Stated: a budget "must be said, never assumed" (`cli.py:649`). | Good. The cost vector lacks minutes and checks as first-class fields. |
| Subscription mode: the gateway signs calls with the person's Claude or ChatGPT login, the way the harness would. Only `claude-code` and `codex` take one, and only their own provider's models. | `proxy.py:216-219`, `proxy.py:353-358`, `claude_code.py:54-59`, `runs.py:362-373` (read) | Stated in README:151-162. | Matches goal 4's subscription-first rule for Claude Code. Calls on a plan are still priced at list price and capped (SKILL.md:270-271). |
| Provider rate limits are noted per member; the worker pauses until the limit resets with backoff. | `proxy.py:394-399`, `agent.py:272-282` (read) | Stated. | Good. Makes plan-limited runs survive. |

### D11. Observability, viewer, reports, measurement

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| The viewer is one static page that polls `/feed` by byte offset for the log and ledger, and `/trace` per agent; it has a time bar that scrubs and plays the run back. | `runs.py:195-212`, `runs.py:245-268`, `view.html:306`, `view.html:1894-1969` (read) | Stated in README:15-16. | Replay in the browser is a fold of the same log. Good. |
| Traces: each harness parses its own stream into one event shape (`think`, `say`, `tool`, `result`, `usage`, ...), and a masker hides keys and token digests. | `traces.py:1-30`, `claude_code.py:61-125` (read) | Stated. | One trace shape across harnesses is valuable for comparing designs. |
| Reports: `tools/report.py` has a coding agent read an export and write `report.html`. | `tools/report.py:1-6` (read) | Stated. | Narrative, not measurement. |
| Measurement: `status` (per member worker, starts, sessions, calls, tokens, cost) and `compare.py`. No score series, no records, no stats. | `runs.py:138-154`, `tools/compare.py:1-40` (read) | | Goal 1's numbers are not computed anywhere on `main`. |

### D12. Ease of use

| Decision | Evidence | Rationale | For swarmory |
|---|---|---|---|
| Install is `uv tool install` plus `npx skills add`; the skill has the user's coding agent install, write the mission, and show a dry run. | README:20-28, `skills/swarmory/SKILL.md:20-27` (read) | Stated: "Ask before anything that spends" (SKILL.md:22-24). | Strong onboarding. Keep. |
| `start` starts a local server if none answers, pushes the mission, and logs the operator in. `--dry-run` checks keys, prices, CLIs and logins. | `cli.py:596-646`, `runs.py:310-386` (read) | Fail before spending. | Very good. The validations in `new_run` are long (77 lines) but each names its fix. |
| One CLI for operator and agents, the same verb table backs MCP (`swarmory mcp`). Each verb writes its own printed text. | `verbs.py:1-7`, `mcp.py:1-4`, `mcp.py:28-31` (read) | Stated: "no client holds per-verb printing" (`verbs.py:3`). | Good single source (Laziness Protocol: one decision, one place). |
| Mission authoring is a folder; the prompt template is visible at a known path. | SKILL.md:282-301 (read) | Stated. | Easy. A research condition is not expressible as data beyond team.toml. |

## 2. Test run

Ran `uvx --python 3.12 --with-editable . pytest tests -q -p no:cacheprovider` on a `git archive main` export in
`SP/compare/main-export`, with provider keys unset. The machine's load average was about 280 (ran: `uptime`).

- With `-x`: 27 passed, 1 skipped, then `test_an_agents_clone_is_made_before_its_worker_starts_and_only_once`
  failed with `git remote failed: cannot change to .../work.tmp` (ran).
- Cause (inferred from `tests/test_server.py:126-132` and `supervisor.py:65-77`): the test calls `prepare()` directly
  while the supervisor's loop thread may call `clone()` on the same agent, and both use the fixed path `work.tmp`. In
  production only the loop thread clones (`supervisor.py:97-99`), so this looks like a test race exposed by load, not
  a production fault. Not proved.
- Full suite without `-x`: **47 passed, 1 skipped, 1 failed**, the same test again, now with `git remote failed: not
  a git repository` (ran, 110 s). Same race, a different interleaving.

## 3. What the tournament's testers found, mapped to `main`

| Finding (evolve TEST.md) | On `main`? | Evidence |
|---|---|---|
| Envelope `seq`/`at` overwritable by payload | **Yes** | `team.py:118` (read) |
| Listen backlog 5, refused connections at 100 agents | **Yes** (inferred) | `server.py:401-403` (read); `PROTO.md:186` |
| Orphaned claimed check stays running | No, different path | `main` fails an orphaned job after 60 s (`supervisor.py:58-59`, read) |
| `home_tamper`: check scores a tree the code under test can write | No gate on `main` | `a518423:swarmory/worker/check.py:1-11` (read). `main` has the weaker form: no server-side check at all |
| `check_peek`: local check folders readable by other checks | Not as such | Same class on `main`: local agents share a uid and can read each other's folders and the server data (inferred, D5) |
| `dispute_leak`, `dispute_sabotage`, quota bypass, `stall_under_embargo`, `units_bypass`, `forecast_nan`, `conference_by_done` | No | These are evolve extensions and a518423 triggers |
| Visibility checked at each read site | Partly | `main` has one rule, DMs, checked in `resolve`, `read`, `may_get` (`team.py:251,378,420`, read). Simple because there is almost no visibility to enforce |
| No cheap way to test a mechanism | Yes, by absence | `main` has no mechanism seam; tests spin a real server (`tests/conftest.py`, listed) |

## 4. Surprises

1. `main` is not the tournament's baseline. The gate, groups, triggers, pages and the check worker are on
   `worktree-swarm-primitives` only. Any "land on main" step must first decide whether a518423 lands, or is
   superseded by unified (DECISION.md says unified deletes today's code, `SP/protos/DECISION.md:54`).
2. `main` already has a checked TLA+ model of message delivery (`tests/model/Delivery.tla`). No other system in this
   comparison is known to me to model-check delivery; I have not read legion or msgboard (another reader's scope).
3. The prompt is re-rendered from main's `BRIEF.md` at every worker start (`supervisor.py:161-163`). Any agent can edit
   BRIEF.md and change what a restarted teammate is told. For research this mutates the condition mid-run.
4. Harbor job provenance is content-addressed (tree ids, `refs/jobs/<id>` pins). That is the right idea for records
   and is already in the codebase, though only for evals.
5. The subscription path signs calls as the harness would (`claude_code.py:54-59`). This is how a Claude plan serves
   Claude Code agents through the gateway, and it is the piece legion or msgboard would need to match goal 4.
6. Two separate logs (team log and ledger) plus a mutable `config.json` mean no single ordered record of a run. A
   condition's cost vector needs a join by wall time.
7. Local mode gives agents the operator's uid. The operator token in `~/.swarmory/login` and every DM in the run's
   log are readable by any local agent (inferred). Local results cannot be trusted for goal 2.

## 5. Judgment for the decision

- Keep from `main`: the event-log-plus-`apply()` shape, logged recipients, the TLA+-checked delivery, the policy table,
  per-start token rotation, the pure supervisor plan, the gateway and ledger with budgets and subscription signing,
  the harness protocol, the onboarding skill and dry run, content-addressed job provenance.
- Gaps against the unique goals: no gate (goal 2), no condition hash, replicates, baseline or holdout (goal 1), no
  mechanism seam (goal 5 beyond harnesses), a second log and mutable config (goal 6), no local trust boundary.
- Two one-line fixes are on `main` regardless of the larger decision: protect the envelope (`team.py:118`, write
  `{**ev, "seq": ..., "at": ...}` or reject the keys) and set `request_queue_size` (`server.py:401-403`).

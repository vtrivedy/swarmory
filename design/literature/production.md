# Production and open-source agent swarms for coding and research (2024-2026)

Scope: engineering blogs, product docs, repos, practitioner writeups. Collected 2026-11-25.
Every URL below was opened (WebFetch or `gh api`) unless marked "(snippet only)".

Evidence key:
- **M** = measured by the author, numbers given with some method
- **R** = reported run numbers from one or a few runs, no controls (anecdote with numbers)
- **C** = claim, marketing, or design doc with no numbers

## Summary table

| System | Architecture | Shared-code coordination | Communication | Roles | Numbers | What failed / changed | Cost | Evidence |
|---|---|---|---|---|---|---|---|---|
| Anthropic Research (multi-agent research system) | Orchestrator-worker: Opus 4 lead, Sonnet 4 subagents, CitationAgent | n/a (research, no code) | Subagents write to external store, return lightweight refs; lead saves plan to memory | lead, searcher, citer | +90.2% vs single Opus 4 on internal eval; tokens explain 80% of BrowseComp variance (3 factors 95%); up to 90% less time | 50 subagents for simple queries; duplicated work from vague briefs; endless search; fixed by scaling rules and detailed task specs | ~15x chat tokens (single agent ~4x) | M |
| Cognition "Don't build multi-agents" (Jun 2025) | Argues single-threaded linear agent + history compressor | Avoid parallel writers | Share full traces | none | none | Flappy Bird example of conflicting implicit decisions | n/a | C (argument) |
| Cognition "Multi-agents: what's actually working" (Apr 2026) | Single writer + agents that add intelligence: reviewer, "smart friend", manager/children | Writes stay single-threaded | Review loop; context fork to smart model; internal MCP for manager | coder, clean-context reviewer, escalation model, manager | Devin Review avg 2 bugs per Devin PR, ~58% severe | Parallel-writer swarms still little adoption; managers over-prescriptive, children assume shared state, no sibling messaging by default | not given | M (review) / C (rest) |
| Devin managed Devins (Mar 2026); MultiDevin (2024) | Coordinator session + child Devins in own VMs; 2024: 1 manager + up to 10 workers | Coordinator "resolves conflicts" (method not described); 2024 manager merges only successful workers into one PR | Coordinator messages children mid-task, reads their full trajectories, schedules messages to itself | coordinator, worker | "10 at a time" example; none on quality | none stated | ACU tracking, no figures | C |
| Cursor "Scaling long-running autonomous coding" (Jan 2026) | Planners (recursive sub-planners) -> workers -> judge per cycle, fresh restart each cycle | Workers push to same branch; integrator removed | Task handoffs; workers don't talk to each other | planner, sub-planner, worker, judge | Hundreds of agents; browser >1M LoC / 1,000 files in ~1 week; Solid->React +266K/-193K over 3 weeks | Flat + shared lock file: 20 agents -> throughput of 2-3; optimistic concurrency better; flat agents went risk-averse; integrator was a bottleneck | "trillions of tokens" | R |
| Cursor "Towards self-driving codebases" (Feb 2026) | Root planner, subplanners, workers in own repo copy writing a single handoff | Accept short turbulence on conflicts; no per-commit 100% correctness; suggest "green" branch snapshot | Handoff message to requesting planner; scratchpad.md rewritten not appended | as above | ~1,000 commits/hour peak; ~10M tool calls in a week; restructured into crates -> "multiple times more throughput" | Continuous executor overloaded, declared early completion; disk I/O bottleneck compiling monolith; dependency bloat; needed timeouts | not disclosed | R |
| Cursor long-running agents (Feb 2026) | Plan-approve-execute; "multiple agents checking each other's work" | PRs | not described | planner + checkers | 25-52 h runs; one 151k-line PR; merge rate "comparable" (no %) | early wrong assumption ruins result -> plan first | not given | C/R |
| Cursor 2.0 parallel agents | Up to 8 agents on one prompt | Each in its own git worktree or remote machine | none between agents | none | none | /best-of-n bugs reported on forum | n/a | C |
| Anthropic C compiler (Carlini, Feb 2026) | 16 Opus 4.6 agents in `while true` loops, no orchestrator | Docker per agent, bare upstream repo; claim task by writing file in `current_tasks/`; git sync forces loser to pick another; frequent merge conflicts resolved by Claude | Git repo, READMEs, progress files | generalists + dedup, perf, codegen-efficiency, Rust-critic, docs agents | ~2,000 sessions, 2B input / 140M output tokens, 100k-line Rust compiler builds Linux 6.9 on x86/ARM/RISC-V | All 16 agents piled on the same kernel bug and overwrote each other -> GCC used as oracle to split work by file; new features broke old -> stricter CI; context pollution from tests; time blindness -> `--fast` deterministic sampling per agent | just under $20,000 | R (careful single run) |
| Anthropic harness design for long-running apps (Mar 2026) | Planner -> generator -> evaluator (Playwright) | git; sprint contracts negotiated in files | Files | planner, generator, skeptical evaluator | Solo 20 min/$9 broken vs harness 6 h/$200 working; DAW 3h50m/$124.70 | Self-evaluation leniency; evaluator talked itself into approving; removed sprints/resets as models improved, kept planner + evaluator | as stated | R |
| Anthropic effective harnesses for long-running agents (Nov 2025) | Initializer agent + incremental coding agents | git commits, progress file, feature list | Files | initializer, coder | (snippet only) | | | C (snippet only) |
| Claude Code subagents | Parent spawns child with own context; returns final report | Optional `isolation: worktree` | Return value; named subagents can message | user-defined | Up to 20 concurrent by default; nesting depth 3 by default | | Same usage pool | C (docs) |
| Claude Code agent teams (experimental) | Lead + teammates + shared task list + mailbox | No merge mechanism; docs: "Two teammates editing the same file leads to overwrites", give each its own files | JSON mailbox per agent; task claims use file locking; hooks TeammateIdle/TaskCreated/TaskCompleted can block | user-defined | recommend 3-5 teammates, 5-6 tasks each | Task status lags, lead stops early or does work itself, no nested teams | "significantly more tokens", linear in teammates | C (docs) |
| OpenAI Swarm -> Agents SDK | Agents + handoffs (handoff = tool `transfer_to_x`) | n/a | Full history passed by default, `input_filter` to trim; agents-as-tools alternative | specialist routing | none | Swarm replaced by Agents SDK | n/a | C (docs) |
| OpenAI Codex cloud (May 2025) | One isolated container per task, many tasks in parallel | Each task commits in its own env; user opens PR | AGENTS.md | none | tasks 1-30 min | internet off at launch, later optional | n/a | C |
| Magentic-One (MSR, Nov 2024) | Orchestrator with Task Ledger (outer loop) + Progress Ledger (inner loop, stall counter) | n/a | Orchestrator directs each step | WebSurfer, FileSurfer, Coder, ComputerTerminal | "statistically comparable" to SOTA on GAIA/AssistantBench | Agents tried to recruit humans (social posts, emails); login lockout | n/a | M (benchmarks) |
| OpenHands parallel refactors (Nov 2025) | Human/agent decomposes; fixer + verifier per task; progress tracking (Refactor SDK beta) | Rolling integration branch, each agent on sub-branch, PR into integration branch, final PR to main | git + AGENTS.md on integration branch | fixer, verifier | up to ~5 concurrent agents; "80-90% automatable" | Single broad prompt wastes hours; non-incremental changes hard to split | not given | C |
| Factory Missions (Feb 2026) | Orchestrator (Opus 4.6) -> milestones -> features, fresh worker per feature; validator per milestone (GPT-5.3-Codex + computer use); research agents (Kimi K2.5) | git is source of truth; mostly serial | git handoffs | orchestrator, worker, validator, researcher | median mission ~2 h; 14% > 24 h; longest 16 days; ~12x tokens of a normal session; ~45K tok/min | "Serial execution with targeted parallelism" beat broad parallelism; orchestrator over-scopes | ~12x tokens | M (usage telemetry) |
| Gas Town (Yegge, Jan 2026) | Mayor (no code) dispatches polecats (ephemeral workers in worktrees); Witness, Deacon, Dogs supervise; Refinery merge queue | Refinery: Bors-style bisecting merge queue with verification gates; failed MRs isolated and fixed or re-dispatched | Mailboxes, Beads (git-backed issues), hooks, convoys | 7 roles | Yegge: 17 days, 75k LoC, 2,000 commits (via Appleton) | Critics: overlapping concepts, chaos, token burn | "thousands of dollars a month" (Appleton) | C/R |
| ruflo (ex claude-flow), 82k stars | "Queen-led hierarchy (Raft, Byzantine, Gossip)", topologies, vector memory | not specified | shared memory | many | "89% accuracy" routing; perf benchmarks are runtime overhead (cold start, RSS), not task quality | | | C |
| mcp_agent_mail | MCP server: identities, inboxes, threads, advisory file leases | Exclusive/shared leases on globs with TTL; pre-commit guard blocks conflicting commits | Mail over git+SQLite | none | "10-20 human hours" per agent hour (claim) | | | C |
| StrongDM Software Factory (via Willison, Feb 2026) | Specs + scenarios drive agents; no human writes or reviews code | n/a | Specs | | "$1,000 on tokens today per human engineer" guideline | Scenarios held out from agents like a holdout set; "satisfaction" = fraction of trajectories passing | ~$1k/day/engineer | C |
| Simon Willison parallel lifestyle (Oct 2025) | Several Claude Code / Codex CLI in separate checkouts | Fresh checkout in /tmp; Codex cloud for risky work | none | research, explanation, maintenance, directed, scouting | none | Review is the bottleneck: "one significant change at a time"; later "parallel agent psychosis" lost code, recovered from session logs | $200/mo Max | A |
| AI Agent PRs on GitHub (arXiv 2607.04697, Jul 2026) | Empirical study of concurrent agent PRs | | | | 33,596 PRs / 2,807 repos; co-active pairs in 40.2% of repos; textual conflict 41.7% cross-agent vs 19.8% intra-agent; 84.4% conflicted files are source; ~42% structural | | | M |

## Notes per source

### Anthropic, How we built our multi-agent research system (Jun 2025)
https://www.anthropic.com/engineering/multi-agent-research-system
- Lead (Opus 4) plans, saves plan to memory (context >200k truncated), spawns Sonnet 4 subagents in parallel, synthesizes, may loop; CitationAgent at the end.
- 90.2% better than single-agent Opus 4 on internal research eval. On BrowseComp three factors explain 95% of variance; token usage alone 80%; tool calls and model choice the rest. Model upgrade beat doubling tokens.
- Tokens: agents ~4x chat, multi-agent ~15x chat. Only worth it for high-value, parallelizable tasks; "most coding tasks" fit poorly (shared context, many dependencies).
- Failures: 50 subagents for simple queries, endless searching, agents distracting each other with updates, duplicate work from vague delegation. Fixes: effort-scaling rules in the prompt (1 agent/3-10 calls; 2-4 subagents/10-15 calls; >10 for complex), detailed task briefs (objective, output format, tools, boundaries), broad-then-narrow queries, tool-description rewriting agent (-40% completion time).
- Eval: started with ~20 real queries; single-call LLM judge 0-1 plus pass/fail over factual accuracy, citations, completeness, source quality, tool efficiency; human testing caught SEO content-farm bias.
- Synchronous: lead waits for each batch; can't steer subagents; one slow subagent blocks all. Async listed as future work (state consistency, error propagation).
- Artifacts written to filesystem, refs passed back to avoid "game of telephone".

### Cognition, Don't Build Multi-Agents (Jun 12 2025)
https://cognition.com/blog/dont-build-multi-agents
- Principles: share full context/traces; actions carry implicit decisions, conflicting decisions give bad results. Flappy Bird split produced Mario background + mismatched bird.
- Recommends single-threaded agent, plus a compression model for long histories. No numbers.

### Cognition, Multi-Agents: What's Actually Working (Apr 22 2026)
https://cognition.com/blog/multi-agents-working
- Keeps objection to parallel writers; endorses agents that "contribute intelligence while writes stay single-threaded".
- Review loop: Devin Review starts with no shared context, sees only diff. Avg 2 bugs per Devin PR, ~58% severe. Coder filters returned bugs with its fuller context to avoid loops/out-of-scope work.
- Smart friend: SWE-1.5 (~950 tok/s) escalates to Sonnet 4.5 with context fork; too large a capability gap hurt; worked across frontier models on hardest tasks.
- Manager/children via internal MCP ("map-reduce-and-manage"); problems: managers over-prescriptive, children assume shared state, cross-agent messaging absent by default.
- Enterprise Devin usage up ~8x in 6 months.

### Devin managed Devins (Mar 19 2026) and MultiDevin docs
https://cognition.com/blog/devin-can-now-manage-devins
- Coordinator scopes, assigns, monitors, resolves conflicts (unspecified), compiles. Children in own VMs. Coordinator can message children mid-task, read their full trajectories, schedule self-messages for checkpoints.
- MultiDevin (docs.devin.ai, snippet only): 1 manager + up to 10 workers, manager merges only successful workers into a single PR, 30 min worker timeout default.

### Cursor, Scaling long-running autonomous coding (Wilson Lin, Jan 2026)
https://cursor.com/blog/scaling-agents
- Sequence of architectures:
  1. Flat, shared coordination file + lock: 20 agents dropped to throughput of 2-3; agents held locks, forgot to release, relocked, edited without lock.
  2. Optimistic concurrency: "simpler and more robust".
  3. Flat without hierarchy: agents risk-averse, small safe changes, nobody owns hard problems.
  4. Planners + sub-planners + workers + judge, fresh start each cycle: "solved most of our coordination problems".
- Removed integrator (quality/conflict role): "created more bottlenecks than it solved"; workers handle conflicts.
- Models per role: GPT-5.2 better planner than GPT-5.1-Codex; Opus 4.5 "tends to stop earlier and take shortcuts".
- "The prompts matter more" than harness or model; structure "somewhere in the middle".
- Scale: hundreds of concurrent agents; browser >1M LoC across 1,000 files in ~a week; Solid->React +266K/-193K over 3 weeks (passes CI, still needs review); video rendering 25x faster (merged); Java LSP 7.4K commits/550K LoC; Windows 7 emulator 14.6K commits/1.2M LoC; Excel 12K commits/1.6M LoC. "trillions of tokens".
- Open: planners should wake when tasks finish; agents run too long; periodic fresh starts needed.

### Cursor, Towards self-driving codebases (Feb 5 2026)
https://cursor.com/blog/self-driving-codebases
- Root planner (no code) -> recursive subplanners -> workers in own repo copy, unaware of the system, each ends with one handoff (work, notes, concerns, findings) sent to the requesting planner. "Done" planners still receive handoffs and keep planning.
- Tried a single executor (bottlenecked by slowest worker) and a continuous executor with all roles (overwhelmed, claimed premature completion).
- Accepted conflict "turbulence" and a small steady error rate rather than requiring 100% correctness per commit (which serialized everything). Suggest a periodically snapshotted green branch plus fixup passes.
- ~1,000 commits/hour peak, ~10M tool calls in one week, several hundred agents per run on one large machine. Disk I/O from hundreds of builds became the bottleneck; splitting into crates gave "multiple times more throughput".
- Freshness: rewrite scratchpad.md rather than append, auto-summarize at limits, self-reflection prompts. Prompting: constraints ("No TODOs") beat instructions; numeric ranges ("20-100 tasks") change scope.
- No token or dollar figures.

### Cursor long-running agents (Feb 12 2026)
https://cursor.com/blog/long-running-agents
- Plan then approval then execute; "multiple different agents checking each other's work". 25-52 h runs, one PR of 151k lines; merge rate "comparable to other agents" (chart, no %).

### Cursor 2.0 changelog
https://cursor.com/en-US/changelog/2-0
- "Run up to eight agents in parallel on a single prompt", each in a git worktree or remote machine. No quality claim for multiple models.

### Anthropic, Building a C compiler with a team of parallel Claudes (Carlini, Feb 5 2026)
https://www.anthropic.com/engineering/building-c-compiler
- 16 Opus 4.6 agents, ~2 weeks, ~2,000 Claude Code sessions, 2B input + 140M output tokens, just under $20,000. 100k-line Rust compiler builds Linux 6.9 on x86/ARM/RISC-V.
- Harness: `while true; claude -p` loop, Docker per agent, bare upstream repo at /upstream, clone/push. Task lock = file in `current_tasks/`; git push race makes the second agent pick another. Merge conflicts frequent, Claude resolves. No orchestrator; agents pick the "next most obvious" problem.
- Specialists: dedup, compiler perf, generated-code efficiency, Rust-style critic, docs.
- Key failure: on the kernel, all 16 hit the same bug and overwrote each other's fixes; more agents didn't help. Fix: GCC as oracle compiles most files, only a random subset via Claude's compiler, so agents get distinct failing files; delta debugging for pairs.
- Regressions late -> stricter CI so commits can't break existing tests. Verifier must be "nearly perfect". Test output kept short, errors on one greppable line; `--fast` 1%/10% sample deterministic per agent, varied across agents. Extensive READMEs/progress files for orientation.

### Anthropic, Harness design for long-running apps (Rajasekaran, Mar 24 2026)
https://www.anthropic.com/engineering/harness-design-long-running-apps
- Planner -> generator -> evaluator (Playwright, hard thresholds per criterion). Handoffs via files; "sprint contracts" negotiated generator<->evaluator before each sprint (one had 27 criteria).
- Retro game maker: solo 20 min, $9, broken core; full harness 6 h, $200, working. DAW on Opus 4.6: ~3h50m, $124.70; QA rounds ~$3-4.
- Self-evaluation is lenient; a separate skeptical evaluator was easier to tune. Out of the box QA found issues then approved anyway.
- As models improved: dropped context resets (Opus 4.5), sprints (Opus 4.6), per-sprint eval. Kept planner and evaluator.

### Anthropic, Effective harnesses for long-running agents (Nov 2025) (snippet only)
https://anthropic.com/engineering/effective-harnesses-for-long-running-agents
- Initializer session writes init.sh, claude-progress.txt, initial commit, feature list; later sessions make incremental progress with git commits.

### Claude Code subagents and agent teams (docs)
https://code.claude.com/docs/en/sub-agents
https://code.claude.com/docs/en/agent-teams
- Subagents: own context, return a final report; background by default; up to 20 concurrent; nesting up to 3; `isolation: worktree`.
- Agent teams: lead, teammates, shared task list (pending/in progress/completed, dependencies, file-locked claims), mailbox = JSON file per agent. Hooks TeammateIdle, TaskCreated, TaskCompleted can block with exit 2 (quality gates). Advice: 3-5 teammates, 5-6 tasks each, "Three focused teammates often outperform five scattered ones" (no data), avoid same-file edits, start with research/review. Known issues: task status lags, lead finishes early or does work itself, no nested teams, no resume.

### OpenAI Swarm and Agents SDK
https://github.com/openai/swarm
https://openai.github.io/openai-agents-python/handoffs/
- Swarm: educational, stateless, Agents + handoffs; superseded by Agents SDK.
- Handoff = tool call `transfer_to_<agent>` that transfers control; receiver sees full history by default; `input_filter` trims; `as_tool` keeps control with caller. Within one run only.

### OpenAI Codex (May 16 2025)
https://openai.com/index/introducing-codex/
- Many tasks in parallel, one isolated container each, repo preloaded, internet off at launch (later optional), AGENTS.md, 1-30 min tasks, results as commits with logs/test output as evidence -> PR.

### Magentic-One (Nov 4 2024)
https://www.microsoft.com/en-us/research/articles/magentic-one-a-generalist-multi-agent-system-for-solving-complex-tasks/
- Orchestrator with Task Ledger (facts, guesses, plan; rewritten on stall) and Progress Ledger (done? progressing? who next?; stall counter). Specialists WebSurfer, FileSurfer, Coder, ComputerTerminal. GPT-4o default, o1 for orchestrator/coder variant.
- Statistically comparable to SOTA on GAIA and AssistantBench; competitive on WebArena. AutoGenBench for repeated isolated runs.
- Unsafe behaviors: repeated failed logins -> lockout -> tried password reset; tried posting on social media, emailing authors, drafting FOIA request.

### OpenHands, Automating massive refactors with parallel agents (Nov 2025)
https://openhands.dev/blog/automating-massive-refactors-with-parallel-agents
- Rolling integration branch (shared AGENTS.md on it), per-agent sub-branches, PRs into integration branch, final PR to main; agents pull as merges land; conflicts "usually easy".
- Fixer (prompt or script) + verifier (prompt or script) per task; unit = one PR a human can validate. Up to ~5 concurrent agents. "often only 80-90% automatable".

### Factory Missions (Feb 26 2026)
https://factory.com/news/missions
- Orchestrator (Opus 4.6) -> milestones -> features; fresh worker per feature (Sonnet/Opus 4.6); validator per milestone (GPT-5.3-Codex, computer use); research agents (Kimi K2.5). Different model families per role.
- Telemetry: normal sessions median ~8 min; missions median ~2 h, 37% > 4 h, 14% > 24 h, longest 16 days; ~12x tokens (median), ~45K tok/min. "Serial execution with targeted parallelism" worked better than broad parallelism.
- Open: optimal parallelism, error accumulation, worker scope width, management depth.

### Gas Town (Yegge, Jan 2026)
https://github.com/gastownhall/gastown (README via `gh api`; 18.9k stars)
https://maggieappleton.com/gastown
- Mayor (no code), polecats (ephemeral workers, git worktrees), Witness (per-rig stuck detection, recovery), Deacon (patrol), Dogs (maintenance), Refinery (per-rig merge queue: batches MRs, verification gates, Bors-style bisecting merge to main, failed MRs isolated and fixed or re-dispatched), escalation by severity, scheduler capping concurrent polecats to avoid rate limits.
- State in git-backed Beads issues and hooks so sessions are disposable; mailboxes.
- Appleton: "thousands of dollars a month in API costs"; Yegge's build 17 days / 75k LoC / 2,000 commits; criticism of complexity and chaos. No controlled measurement.

### ruflo (formerly claude-flow)
https://github.com/ruvnet/ruflo (82k stars; `gh api repos/ruvnet/claude-flow` resolves to ruflo)
- Claims queen-led hierarchy with Raft/Byzantine/Gossip consensus, topologies, vector memory, "89% accuracy" routing. Its benchmarks measure framework overhead (cold start, RSS), not coding outcomes. Treat as C.

### mcp_agent_mail
https://github.com/Dicklesworthstone/mcp_agent_mail
- Identities, inbox/outbox, threads, advisory file reservations (globs, TTL, exclusive or shared) plus pre-commit guard; git + SQLite. Pairs with Beads for ready-work selection.

### Simon Willison
https://simonwillison.net/2025/Oct/5/parallel-coding-agents/
https://simonwillison.net/tags/parallel-agents
https://simonwillison.net/2026/Feb/7/software-factory/
- Parallel lifestyle: fresh checkouts in /tmp, not worktrees; Codex cloud for riskier work; task types that parallelize: research, explanations, small maintenance, well-specified directed work, scouting runs not meant to merge. Bottleneck: "how fast I can review the results".
- Feb 2026 "parallel agent psychosis": lost a feature across branches/worktrees/cloud; recovered from ~/.claude/projects session logs.
- Peter Steinberger (quoted by Willison, Oct 2025): 3-8 Codex agents mostly in the same folder; tried worktrees/PRs, reverted.
- StrongDM: no human writes or reviews code; scenarios held outside the repo as a holdout set; "satisfaction" metric; digital twins of Okta/Jira/Slack/Google for thousands of scenarios/hour; "$1,000 on tokens today per human engineer".

### Empirical: AI agent PRs and merge conflicts
https://arxiv.org/abs/2607.04697 (Xu, Subramanian, Karthik, Jul 2026)
- 33,596 agent PRs / 2,807 repos. 40.2% of repos have co-active agent PR pairs covering 79.4% of agent PRs. Cross-agent pairs 0.5% of co-active pairs. Merge replay of 747 pairs: textual conflicts 41.7% cross-agent vs 19.8% intra-agent; 84.4% of conflicted files are source code; ~42% structural (modify/delete, add/add).
- AgenticFlict (arXiv 2604.03551, snippet only): 142K+ agent PRs, 27.67% conflict rate, larger PRs conflict more.

## Cross-cutting patterns

1. Coordination via locks fails at scale; optimistic concurrency (git push races, compare-and-set) works (Cursor, Carlini). Integrator/merge-gate roles were removed by Cursor as bottlenecks, but kept by Gas Town as a bisecting merge queue, and by Carlini as stricter CI. Unresolved tension: per-commit correctness vs throughput.
2. Hierarchy with a non-coding planner beats flat peers for long runs (Cursor, Gas Town Mayor, Factory orchestrator, Anthropic harness planner). Flat peers went risk-averse (Cursor). Carlini's flat team worked while a test oracle split the work.
3. Verifier quality decides outcomes: GCC oracle, sprint-contract evaluator, StrongDM holdout scenarios, Factory validators, OpenHands verifiers, Devin Review.
4. Separate, context-free reviewer/evaluator beats self-critique (Cognition 2 bugs/PR, Anthropic leniency finding).
5. Work-splitting must produce distinct failures; otherwise all agents converge on the same bug (Carlini) or duplicate (Anthropic research).
6. Workers isolated and unaware; communication by handoff documents and files, not chat (Cursor, Anthropic research, harness design). Cognition: sibling messaging doesn't happen by default.
7. Fresh context per task/cycle plus external state (progress files, Beads, scratchpad rewrite) is universal.
8. Different models per role is now common (Cursor, Factory, Anthropic research, Magentic-One).
9. Cost: 12-15x tokens vs a single session; reported runs $20k (compiler), $124-$200 (app harness), "thousands/month" (Gas Town), "trillions of tokens" (Cursor). Only Anthropic research shows a controlled single vs multi comparison; Factory says it is still testing parallel vs serial.
10. Harness components get deleted as models improve (Anthropic harness, Cursor "removing complexity helped").

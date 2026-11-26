# Brief: swarmory against legion and msgboard

## The owner's request, verbatim

> ok now compare to this and pull down legion and msgboard and deeply compare design decisions (while keeping our
> unique goals in mind) and let's decide what to build
>
> also for whatever was picked i need a thorough and concise architetcure diagram and html showing me everything

"This" is the outcome of the prototype tournament: `proto/unified` as base plus twelve grafts, in DECISION.md below.

## Swarmory's unique goals (what legion and msgboard are not for)

1. **A research instrument for swarm designs.** People and agents invent, run, measure and compare ways of organizing
   a team of coding agents (communication, specialization, visibility, allocation, triggers). Two runs that differ in
   one design choice must be comparable: a condition hash, replicates, a solo best-of-k baseline at equal cost, a
   sealed holdout, a cost vector (tokens, minutes, checks).
2. **A sound gate.** Scores and records come from a judge the agents cannot influence. Reward hacking spreads through
   an "accepted" label (94% against 4% in 2611.30185), so a forged record poisons the whole run.
3. **Also a product that gets real work done.** A person writes a mission (BRIEF.md plus a check), starts a team of
   coding agents locally or on Modal, watches and steers it in a viewer, and gets a result.
4. **Any harness.** Claude Code, Codex, pi, Deep Agents and others. Claude subscription first for Anthropic models;
   API keys only when the subscription cannot do it.
5. **Small, clean, editable core.** Extensibility in the spirit of pi extensions: a researcher adds a mechanism in a
   few dozen lines without touching the core. Alpha, personal use, no backwards compatibility. Delete before adding.
6. **Restart and replay.** A run survives a crash with no duplicated effects; a run can be replayed and audited.

## Inputs (read-only; never push, never modify these trees)

| What | Path |
|---|---|
| legion, fresh clone of github.com/huggingface/legion | `SP/ext/legion` (start with README.md, AGENTS.md, docs/design.md, docs/*.md, src/legion/, experiments/) |
| msgboard, fresh clone of github.com/huggingface/msgboard | `SP/ext/msgboard` (README.md, DESIGN.md, REFERENCE.md, AGENTS.md, src/msgboard/, loadtests/REPORT.md) |
| swarmory today (main) | `/Users/vivektrivedy/Documents/agent_projects/swarmory` (README.md, swarmory/, skills/swarmory/SKILL.md) |
| tournament decision | `SP/protos/DECISION.md` and `SP/protos/BENCH.md` |
| tournament base, unified | worktree `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-8` (branch proto/unified), with `SP/protos/unified/{PROTO.md,TEST.md}` |
| graft sources | `SP/protos/<name>/{PROTO.md,TEST.md}` for instrument, wildcard-b, discovery, claims, harness, kernel, institution, experience, wildcard-a; worktrees `.../worktrees/wf_605392e3-4d3-N` |
| earlier redesign | `SP/redesign/synthesis-opus.md`, `SP/redesign/synthesis-fable.md` |

`SP` is `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad`.

## Rules

- Ground every judgment in poteto-mode: read
  `/Users/vivektrivedy/Library/Application Support/Claude/local-agent-mode-sessions/26b0b466-9c5a-4ab0-800b-992b39967348/f1802289-376c-4eeb-b1c1-c39f74f38e83/rpm/plugin_01GiiUjzAmQTocG8H1jmNvVi/skills/poteto-mode/SKILL.md`
  and the principle leaves you apply. Name the data shape. Prefer deletion. Name each principle you used.
- Every claim about a codebase cites `path:line`. Mark each claim read (you saw the code), ran (you executed it) or
  inferred. Never cite a file you did not open.
- No model spend: do not run anything that calls a model, deploys to Hugging Face, Modal or Slurm, or needs a token.
  Never read, print or pass keys or tokens; never `cat .env`. Running a repo's offline tests with `uv run` is fine.
- Plain prose. Short declarative sentences. No metaphor or flourish. Tables where they carry structure.
- Keep swarmory's unique goals in view: copying an idea from legion or msgboard is right only when it serves them.

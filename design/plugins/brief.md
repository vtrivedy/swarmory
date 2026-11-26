# Brief: should swarmory be "everything is a plugin"?

## The owner's question, verbatim

> another avenue i was considering -> what if everything here was a plugin (like deepseek harness). the message
> board, task board, git, dynamics, agents, etc
>
> https://github.com/deepseek-ai/deepseek-harness
>
> does that align with any of the work and debate that just happened, what do you think about it?

"The work and debate that just happened": an 11-prototype tournament (decision `SP/protos/DECISION.md`) then a
comparison with huggingface/legion and huggingface/msgboard that produced the architecture of record
`SP/compare/ARCH.md`. ARCH picks a small kernel (about 890 lines: log, door, sight, judge, box, meter, store, kernel)
with four pure researcher hooks (`sees`, `wakes`, `refuse`, `emit`) on a kernel tick, a trusted tier (gateway,
launcher, box backends, about 650 lines) counted apart, and a lab (condition hash, best-of-k at equal spend, sealed
holdout). Section 7 of ARCH.md is the extension surface; section 4 is components; section 1.2 the rulings.

## Swarmory's unique goals

1. **Research instrument for swarm designs.** Two runs differing in one design choice must be comparable: condition
   hash, replicates, solo best-of-k at equal cost, sealed holdout, cost vector.
2. **Sound gate.** Scores come from a judge agents cannot influence. A forged record poisons the run (reward hacking
   spreads through an "accepted" label, 94% against 4%).
3. **A product that gets real work done.** Mission (BRIEF.md plus a check), team of coding agents locally or on Modal,
   watch and steer in a viewer.
4. **Any harness.** Claude Code, Codex, pi, Deep Agents. Claude subscription first.
5. **Small, clean, editable core.** pi-like extensions: a researcher adds a mechanism in a few dozen lines without
   touching the core. Alpha, no backwards compatibility. Delete before adding.
6. **Restart and replay.** Survive a crash with no duplicated effects; replay and audit a run.

## Inputs (read-only)

| What | Path |
|---|---|
| deepseek-harness (dsh), fresh shallow clone | `SP/ext/deepseek-harness`. Start at README.md, AGENTS.md, docs/architecture.md, docs/cordis-primer.md, docs/cordis-tutorial/, docs/capability-seams.md, docs/event-producer-consumer.md, docs/agent-lifecycle.md, docs/subsystems/, SAFETY.md, vendor/cordis (the framework source), packages/ |
| Cordis paper | "A Programming Paradigm for Spatiotemporal Composability", arXiv 2608.25512 (use the alphaXiv tools: get_paper_content / answer_pdf_queries) |
| Architecture of record | `SP/compare/ARCH.md`, `SP/compare/diagrams.md`, proposals `SP/compare/proposals/*.md`, comparisons `SP/compare/compare/*.md`, readers `SP/compare/read/*.md` |
| Tournament | `SP/protos/DECISION.md`, `SP/protos/BENCH.md`, `SP/protos/<name>/{PROTO.md,TEST.md}`; prototype worktrees `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/wf_605392e3-4d3-N` (8 = unified, 11 = wildcard-b) |
| Earlier redesign | `SP/redesign/synthesis-opus.md`, `SP/redesign/synthesis-fable.md` |
| legion, msgboard | `SP/ext/legion` (legion's Resource contract: `src/legion/harbor/resources.py`), `SP/ext/msgboard` |
| swarmory today | `SP/compare/main-bf8/` (main at bf8cbbe) |

`SP` is `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad`.

## Rules

- Ground judgments in poteto-mode: read
  `/Users/vivektrivedy/Library/Application Support/Claude/local-agent-mode-sessions/26b0b466-9c5a-4ab0-800b-992b39967348/f1802289-376c-4eeb-b1c1-c39f74f38e83/rpm/plugin_01GiiUjzAmQTocG8H1jmNvVi/skills/poteto-mode/SKILL.md`
  and the principle leaves you apply (same `skills/` folder, `principle-*/SKILL.md`). Name each principle you used.
- Every claim about a codebase cites `path:line`, marked read, ran or inferred. Never cite a file you did not open.
- No model spend, no deploys, no network installs (do not `pnpm install` dsh). Never read or print keys or tokens.
- Write only under `SP/plugin/`. Never modify input trees.
- Plain prose. Short declarative sentences. No metaphor. Tables where they carry structure.
- "Plugin" is ambiguous. Always say which of these you mean: (a) a Cordis-style service plugin (DI context, services,
  events with dispatch modes, reversible effects, config-composed tree, hot reload); (b) a pi-style extension (code
  that registers handlers on a fixed event surface); (c) a pure rule (a function the kernel calls, no I/O);
  (d) a swappable backend behind a narrow seam (legion Resource, ARCH's Box).

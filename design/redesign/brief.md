# Redesign brief: a world-class swarm research system and harness

## The owner's message, verbatim
"let's use fable to consider redesigning from first principles, don't worry too much about sticking to what exactly we
have now

be ambitious, think big but cleanly, we can do anything. use lots of subagents and share this same message and skill
with them, let's consider all of the research and design a world class research system and harness to push this
forward"

## The skill you are applying: Redesign From First Principles
When integrating a change, don't bolt it onto the existing design. Redesign as if the requirement had been a
foundational assumption from the start.
- Read all affected files and understand the current design
- Ask: "if we were writing this from scratch with this new requirement, what would we build?"
- Propagate the change through every reference: types, docs, examples, rationale sections
- Think about the whole redesign, then deliver it incrementally
This is the method for preserving option value when integrating changes into an existing design.

The new foundational requirement: swarmory exists to push forward the science and practice of AI agent swarms. It
must let people (and agents) invent, run, measure and compare swarm architectures, communication, specialization and
infra; produce real results on hard problems (the way Claude's Lean formalization of Fermat's Last Theorem or the
16-agent C compiler did); and stay small, clean and editable (the owner admires pi's extension model:
github.com/badlogic/pi-mono). Owner values: minimalism, deletion over addition, plain data shapes, no backwards
compatibility, few key tests then real runs, plain prose.

## What exists today (read what you need)
- Code: /Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/swarm-primitives (README.md first; then
  swarmory/control_plane/*.py, swarmory/worker/*.py, swarmory/harness/*.py, swarmory/backends/*.py, swarmory/cli.py,
  skills/swarmory/, tools/compare.py, swarmory_harbor/). About 7k lines. A server owns a run: log.jsonl, a team chat
  (channels, DMs, issues, private group channels), a git repo with a pre-receive hook, a gate (sandboxed check as uid
  nobody, records ledger), triggers, pages, patterns; workers run Claude Code / Codex / pi / others on Modal or locally.
- Scratchpad root: /private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/
  - research/*.md: round-one survey (topologies, discovery, production, communication, specialization, design-search,
    evaluation).
  - research2/*.md: round two (redteam, achievements, measurement, architecture, latest, lateral).
  - swarm-lab/swarm-lab.html: the research synthesis and experiment plan.
  - design/swarmory-extensions.html (+ candidate-*.md): the current extension design (pi-style extend(run), five hooks,
    frozen per run, experiments client-side over exports).
  Key verified facts: parallel small flat teams with a forum beat solo best-of-N on verifier-scored long tasks
  (2611.09798; median gain ~13%, weaker with strong models); compute-matched baselines erase most multi-agent gains on
  reasoning (2611.17610); shared notes help (CORAL 2604.01658) but visible history anchors and herds; an "accepted"
  label spreads reward hacking (2611.30185); FLT in Lean succeeded only once agents worked off a DAG of claimable,
  separately checkable statements (Prove2Me); orchestrators hurt on search but planners/ownership help on decomposable
  builds.

## Your output
Write your full design to the file named in your task, then reply with a summary under 900 words. Be ambitious but
clean: name the few core abstractions and their data shapes first, show what a user (and an agent) actually writes,
say what you would delete from today, and be honest about risks. Cite research only from the files above or sources
you open yourself; never invent results. Do not edit the repo.

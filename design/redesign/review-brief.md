# Review and synthesis brief

Read /private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/redesign/brief.md
first (the owner's message and the Redesign-From-First-Principles skill, verbatim). Then read all seven first-principles
designs in the same folder, each written from a different founding premise:

- instrument.md: every run is a measurement (condition hash, sealed tier, claims table, calibrate/ask/fork)
- experience.md: designed backwards from a researcher's day (8 nouns, 10 commands, publish/reproduce)
- institution.md: a persistent org that improves its own practice (ledger, proposals, staged trials, archive)
- discovery.md: an open-ended discovery engine (problem archive, islands, recipes, policy, campaigns; no main)
- claims.md: the verifier is the product (claims + checks, DAG, disputes, three tiers, credit, reading 13M lines)
- kernel.md: tiny kernel (log, git store with per-ref filters, boxes, capabilities, runs) and everything as userspace
- harness.md: runtime and infra for 1 to 1,000 agents (drivers, gateway, views/lines, tasks, landing queue, cells, sim)

Also skim the current code's README (/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/swarm-primitives/README.md)
and the earlier extension design (design/swarmory-extensions.html) for context.

## Your job
1. Convergence map: what do most designs independently agree on? (Agreement across differently-premised designs is
   high-signal.) Be specific: name the abstraction and which designs share it.
2. Real conflicts: where designs contradict (e.g. one shared main vs archive with no main; extensions in-process vs
   programs with capabilities; persistent org vs single runs). For each, pick a resolution with reasons, or say which
   cheap experiment decides it.
3. Your unified design: the fewest core nouns and their data shapes, the kernel/userspace line, what a mission author,
   a researcher and an agent each write, and what gets deleted from today. Clean and ambitious, not a union of all
   seven: cut what does not earn its place.
4. Attack your own unified design: the five strongest objections and how the design survives or changes.
5. Build order: steps that each end in a real check or run, with the first two deliverable in days.

Write to the file named in your task; reply with a summary under 1,000 words. Do not edit the repo. Never invent
research results; cite only from the scratchpad notes or sources you open.

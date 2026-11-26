# Brief: swarmory's extension design for swarm research

## Goal (the user's words, paraphrased)
Give a clear articulation of how swarmory supports swarm research patterns: how it is extended, how that is implemented,
and how it stays simple, with clean, non-bloated abstractions and setup. The owner takes inspiration from pi's
extensions and editability (pi: the coding agent at github.com/badlogic/pi-mono) but knows swarmory is a different
setup. Values: minimalism, deletion over addition, plain data shapes, no backwards compatibility, few key tests then
real runs.

## Read first
- Repo: /Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/swarm-primitives
  README.md; swarmory/cli.py (read_team, with_patterns, start_run); swarmory/control_plane/{team.py (Team.append, the
  event fold), swarm.py (checked, Triggers.event/tick), gate.py, jobs.py, verbs.py (the VERBS table; MCP tools and the
  CLI are generated from it), runs.py, supervisor.py, server.py}; swarmory/worker/{agent.py, check.py};
  swarmory/harness/*.py; skills/swarmory/patterns/*.
- pi's extension docs, downloaded: /private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/pi/{extensions.md,how-pi-works.md,packages.md}.
  Key ideas: one default-export factory `(pi) => {}`; `pi.on(event, handler)` with notify / transform / gate handler
  semantics; `pi.registerTool`, `registerCommand`; state persisted via `pi.appendEntry` into the JSONL session;
  discovery from directories; packages bundle extensions + skills + prompts; `/reload`; pi can write its own
  extensions.
- The research and the current plan: /private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad/swarm-lab/swarm-lab.html
  and research2/architecture.md in the same scratchpad.

## The mechanisms the design must carry (the test set)
Each must be expressible, ideally as a small file someone (or an agent) writes without touching core:
1. Attempts visible to agents or hidden (an arm knob).
2. Embargo: records reach other groups only at the conference; and random delayed delivery of record announcements to
   half the agents (for causal measurement).
3. Reset: restart a member's session fresh from the record-holding commit.
4. Forecast before submit: `submit` carries an expected score; calibration is logged.
5. Stall trigger: when no record for T minutes, post two near-miss attempts from different groups and ask for a merge.
6. Dispute: an agent challenges a record with a test; if the reference passes and the record fails, the record is
   reversed visibly.
7. Hidden check paths and a report-only holdout re-grade.
8. Check quota per group; a maverick rule (one agent's submissions may not descend from the last k records).
9. Direction labels on attempts and per-direction bests.
10. Existing features: groups, private channels, triggers, pages, the gate itself.
Plus, on the client side: experiments (missions x arms x repeats) and metrics as pure functions over a run's export.

## Constraints that differ from pi
swarmory is distributed: a control-plane server owns the log, git and the gate; workers run agents (claude-code, codex,
pi, ...) in sandboxes on Modal or locally; checks run in a separate sandbox as uid nobody; the server restarts and must
rebuild state from log.jsonl; agents must never be able to change the mechanisms during a run; runs must be
reproducible and comparable.

# Handoff: the swarmory rebuild, setup and plan

For any agent picking up the rebuild. Everything here is committed on branch `worktree-swarmory-final`, so any
checkout of this repository can read it without touching the worktree that holds the branch.

## Setup

| Item | Value |
|---|---|
| Repository | `/Users/vivektrivedy/Documents/agent_projects/swarmory` |
| Branch | `worktree-swarmory-final` (local only, not pushed) |
| Worktree holding it | `.claude/worktrees/swarmory-final` (in use by another session; do not edit files there) |
| Code base | proto/unified `b5713f3`, unchanged. Build step 1 has not started |
| `02ac5bc` | Design research copied into `design/` (317 files), ARCH.md revision 2 |
| `1294dc9` | Plugin verbs proposal: `design/plugin-acts/`, ARCH.md revision 3 marked proposed in §7.2 |
| Head | `1294dc9`, plus this file |

Read it from any checkout:

```bash
git show worktree-swarmory-final:design/ARCH.md
```

Build from it in a new worktree, branched from the head rather than `02ac5bc` so the plugin verbs work is included:

```bash
git worktree add .claude/worktrees/swarmory-v3 -b swarmory-v3 worktree-swarmory-final
```

## Reading order

| # | File | Why |
|---|---|---|
| 1 | `design/ARCH.md` | Architecture of record: decision, data shapes, components with line budgets, trust boundaries, flows, extension surface, build plan (§10), open decisions (§11) |
| 2 | `design/final-approach.html` | One-page picture. Published at https://claude.ai/artifact/TA1sbhRxi9PwfP6b7K5ARj |
| 3 | `design/plugin-acts/PLAN.md` | Revision 3: plugins bring their own verbs. Contract, three composition laws, what moves out of the core, comparison with deepseek-harness, evidence, cost |
| 4 | `design/plugin-acts/sketch.py` | Runnable proof of the laws: `python3 -I design/plugin-acts/sketch.py` |
| 5 | `design/plugin-acts/plugin-verbs.html` | Revision 3 as a page. Published at https://claude.ai/artifact/DXTcZ4qGfxo6o6feahg94X |
| 6 | `design/README.md` | Index of the research folders (tournament, architecture, plugins, redesign, literature) |
| 7 | `design/plugins/VERDICT.md` | Why the core stays sealed and plugins sit at the edges (revision 2) |

## The plan in brief

**Shape.** A sealed core (log, door, sight, judge, meter, store, box seam), about 907 lines. A trusted tier (gateway,
launcher, backends), about 665 lines. Everything a team design varies is a plugin: one Python file, one factory,
params in the condition hash.

**Plugin contract (revision 3, proposed).** The factory returns any of `acts`, `public`, `needs`, `sees`, `wakes`,
`refuse`, `emit`, and later `render` and `panel`. Three laws:

1. A plugin writes only `a.<plugin>.*` (through the door) and `m.<plugin>.*` (through `emit`), reads any fact, and
   never calls another plugin.
2. Plugins combine only by order-free rules. `acts` is a disjoint union. For `sees` and `wakes` the max wins and
   `None` hides. `refuse` fires if any plugin refuses. `emit` is a union sorted by (plugin, key).
3. No plugin writes `sys.*`, `judge.*`, `meter.*` or `op.*`.

The core keeps `submit` and `push`. `post`, `take` and `note` become the `board`, `lease` and `notes` plugins.
The sketch ran six plugins in all 720 orders and got one log digest. A control without the emit sort got two.

**Build plan.** ARCH.md §10, eleven steps, each ending in a check that must pass before the next:

| # | Step |
|---|---|
| 1 | Subtract (core below 750 lines) |
| 2 | Log |
| 3 | Door (revision 3 adds the generic act path and field types here) |
| 4 | Judge as data, candidate box |
| 5 | Real-agent slice (first subscription spend, needs the owner's go) |
| 6 | Seat isolation and identity |
| 7 | Time and sight (revision 3 ports board and lease as plugins here) |
| 8 | Lab |
| 9 | Other harnesses |
| 10 | Viewer, try, skill |
| 11 | Modal (needs the owner's go for compute) |

Stop rule: if the core passes about 900 lines after step 4 or step 7, move metric code into the box runner first.

## Status and open decisions

| Item | State |
|---|---|
| Revision 2 | Plan of record |
| Revision 3 (plugin verbs) | Proposed. If accepted, the verb lists in ARCH.md §3, §5.2 and §10 must change to match §7.2 |
| Build step 1 | Not started |
| MCP at the edges (door transport, guides, viewer as MCP Apps) | Deferred by the owner |
| ARCH.md §11 | Ten owner decisions with defaults |
| Not copied | Clones of legion, msgboard and deepseek-harness, and the `main-bf8` export. Rebuild with a fresh clone or `git archive bf8cbbe` |

## Rules from the owner

| Rule | Detail |
|---|---|
| Model inference | Claude subscription first. `ANTHROPIC_API_KEY` only when the subscription cannot do the job or the owner asks |
| Spend | No model or Modal spend without the owner's go |
| Secrets | Never read, print or pass model keys or tokens. Never print the operator token |
| Irreversible actions | Ask before merging to main, force-pushing or deploying. Do not merge proto branches into main |
| Tests | A few key tests, then real runs. No bloat unit tests |
| Compatibility | Alpha, personal use. Delete old paths, no shims |
| Prose | Plain, to the point, tables over paragraphs |
| Commits | No attribution lines |

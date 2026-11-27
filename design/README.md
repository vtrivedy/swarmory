# Design research behind the swarmory rebuild

This folder holds the design work that picked what swarmory becomes. New agents start with `HANDOFF.md`. Then read `ARCH.md`, the architecture of
record, then `final-approach.html` for the one-page picture.

| Path | What it is |
|---|---|
| `ARCH.md` | Architecture of record: decision, data shapes, components and line budgets, flows, extension surface, build plan, open decisions. Revision 2 folds in the plugin study |
| `final-approach.html` | One-page diagram of the final approach: structure, tiers, the life of a submission, what plugs in where, benefits |
| `tournament/` | Eleven prototypes built and benched against each other. `DECISION.md` picks proto/unified plus twelve grafts; `BENCH.md` has the numbers; one folder per prototype with `PROTO.md` and `TEST.md` |
| `architecture/` | Comparison with huggingface/legion and huggingface/msgboard: readers' notes (`read/`), comparisons (`compare/`), three proposals (`proposals/`), probes, `diagrams.md`, and the published architecture page (`page/`) |
| `plugins/` | The "everything a plugin" study against deepseek-harness: readers, a two-way sketch with probes (`sketch/`), debate, three judges, `VERDICT.md` |
| `redesign/` | The first-principles redesign round that fed the tournament (`synthesis-opus.md`, `synthesis-fable.md`) |
| `literature/` | Notes on prior work: topologies, communication, specialization, evaluation, discovery, design search, and systems such as Gas Town and ruflo |
| `extensions-study/` | Earlier study of extension shapes (data, reducers, extensions) |

Not copied: clones of legion, msgboard and deepseek-harness, and the `main-bf8` export. Rebuild them with a fresh
clone or `git archive bf8cbbe`.

The code base on this branch is proto/unified (`b5713f3`), where build step 1 starts.

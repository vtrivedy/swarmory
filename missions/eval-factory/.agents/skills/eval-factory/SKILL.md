---
name: eval-factory
description: Principles, eval anatomy, Harbor patterns, and trace-mining guidance for building honest agent evals in Harbor format. Use when scoping, designing, building, calibrating, hardening, or measuring Harbor eval tasks across coding, tool use, science, open-ended worlds, or knowledge work.
---

# Eval factory

Use this skill as a principled reference for building agent evals in Harbor format. Scale rigor to the stakes of the score. A quick regression check needs a clean test and `oracle` plus `nop`, while a decision-grade benchmark needs multi-model trace mining, adversarial checks, and held-out trials.

If you run inside a managed runner such as Swarmory, follow `running-harbor-jobs` to queue Harbor jobs instead of calling `harbor` or `docker` directly.

## Work with the user first

Clarify five things before designing a task so the eval matches the decision it will inform.

1. **Decision.** Are you picking a model, improving a prompt or agent, gating regressions, or creating RL training tasks?
2. **Target behavior.** Do you need a capability eval with headroom (roughly 30 to 70 percent pass rate), a regression guard (near 100 percent to catch backsliding), or a reliability check (`pass^k` for unattended pipelines versus `pass@k` for human-reviewed work)?
3. **Existing material.** Do you already have production traces, git repos and bug reports, real domain documents, or an open Harbor task to adapt?
4. **Agent setup.** Should this test a default provider agent CLI (`claude-code`, `codex`), a neutral minimal CLI (`terminus-2`), an MCP server gateway, custom SDK tools, or a simulated user?
5. **Scope and boundaries.** What is explicitly out of scope (live internet, organizational permissions, multi-turn clarification, or human review)?

## Anatomy of an agent eval

Every agent eval has five moving parts. A score is valid only when all five align so a pass proves capability and a fail proves a capability gap.

1. **Instruction (`instruction.md`).** The prompt the solver sees. State outcomes, output contracts, limits, and versions without dictating methods or leaking hidden criteria.
2. **Environment (`environment/`).** The workspace files, services, databases, or apps. Control realism, isolation, and contamination here.
3. **Agent interface.** How the model acts on the environment (provider CLI, neutral CLI, MCP tool gateway, custom SDK, or simulated user). Switching agent CLIs on the same model can shift accuracy by nearly 30 percentage points, so scores always measure the `(model, agent CLI)` pair.
4. **Verifier (`tests/`).** Code assertions, an isolated binary LLM judge, or both. Grade saved final state and collateral scope, never the agent's claim of success.
5. **Reference (`solution/solve.sh`).** A working oracle solution that proves solvability and anchors difficulty checks.

Evals fail in three ways: **false passes** (shortcuts, leaks, weak substring checks, missed side effects, hallucinated rubric passes), **false fails** (unstated rules, brittle assertions, wrong keys, broken tools, penalized valid alternatives), and **noise** (tiny sample sizes, reused tuning runs, uncalibrated judges, unrecorded runtime changes).

## Eval flavors and what good ones look like

Pick the flavor that matches the real work instead of forcing every task into one template.

| Flavor | Real-world examples | What makes good ones work | Grading style |
|---|---|---|---|
| Coding and systems | Terminal-Bench 4, SWE-bench, DeepSWE, FrontierSWE | Real repos or systems bugs, hidden tests on clean copies, perturbed inputs, non-root isolation, trajectory cheat checks | `pytest` or hidden test suite as `nobody`. Binary pass or uncapped speedup (`1 - 1/speedup`) |
| Multi-service tool use | [MultiVerse](https://github.com/google-deepmind/MultiVerse), AutomationBench | Pseudonymized sandbox services (mail, CRM, drive) behind clean API or MCP gateways, reticent simulated users holding private constraints, tested across multiple agent CLIs | Hybrid DB and state assertions plus narrow judges for final replies |
| Browser and workflow UI | OSWorld 2.0 | Self-hosted mock apps (no live-site drift or anti-bot blocks), mid-task injected updates, UI labels matching verifier strings | Saved app and DB state (flushed before capture), partial plus all-pass |
| Long-horizon open worlds | RuneBench | Accelerated interactive server, thin SDK tool gateway, structured reference docs, fixed time budget testing autonomous planning | Continuous rate metrics (for example `ln(1 + XP/min)`) over fixed runs |
| Science and optimization | Terminal-Bench Science, `raman-lab` | Real or seeded datasets, explicit units and conventions, deterministic performance counters instead of noisy wall-clock time | Row canonicalization, numeric tolerances, `1 - cost / baseline` |
| Knowledge work and rubrics | Hatchery legal, GDPval, Harvey LAB, Finance Agent, HealthBench Pro | Redacted real source docs cut at a point in time (golden withheld), realistic non-leaky brief, criteria mined via cross-model critique with golden hidden | Isolated binary judge criteria, faithfulness check against sources, fractional or dealbreaker weights |
| Retrieval and abstention | Two-stage RAG, BrowseComp | Date-pinned search or indexed corpus, paired answerable and unanswerable (corrupt or out-of-scope) cases | Retrieval IR metrics (`Recall@k`, `MRR`) before generation faithfulness |
| Multi-step milestones | Harbor `steps/` format | Persistent container across sequential `steps/step-*/` prompts | Per-step verification for iterative workflows |

## Core principles

Keep these invariants in mind across every flavor.

1. **Start from real data, not hunches.** Read real traces manually first, fix obvious bugs directly, and adapt open Harbor tasks before duplicating solved infrastructure.
2. **Match specification style to the work.** On deterministic tasks, align every graded output rule with `instruction.md`. On subjective knowledge work, state the deliverable contract without leaking hidden professional criteria into a checklist.
3. **Prove the verifier both ways.** Always verify `oracle` passes and `nop` fails (`0.0`). Test empty or starter state, malformed input, near misses, unwanted side effects, and cheap shortcuts.
4. **Isolate by default, tweak with a reason.** Default to a non-root solver, separate verifier (`tests/Dockerfile`), and `no-network`. Use `docker-compose.yaml`, `allowlist`, `public` network, or shared verification whenever the claim genuinely requires it.
5. **Separate solver errors from verifier outages.** Bad solver output writes reward `0.0`. Judge errors, mock outages, or missing test files exit nonzero with no reward file so Harbor flags an infrastructure failure.
6. **Calibrate by running models and mining traces.** Run cheap models then multiple model families, inspect fast passes for shortcuts and first upstream wrong steps on failures, and keep tuning runs separate from final measurement.
7. **Harden realistically, never through artificial scale.** Raise difficulty with closer decoys, conflicting or stale sources, earlier temporal cuts, sharper cross-model rubrics, or multi-turn updates instead of bigger files or trick wording.

## Harbor docs and references

Check [Harbor docs](https://harborframework.com/docs) and [`harbor-framework/harbor`](https://github.com/harbor-framework/harbor) (or `harbor --help`, `harbor task init`, `harbor datasets list`, `harbor lint --select ALL`, `harbor job schema`) for exact Harbor syntax. Keep non-task notes and reports outside `tasks/<task-name>/` so Harbor uploads only task files.

Open only the reference relevant to your current step.

- [references/environment.md](references/environment.md) covers sourcing from existing data (traces, repos, real docs, synthetic), choosing agent interfaces (default CLI, neutral CLI, MCP gateway, custom SDK, simulated user), Harbor layouts (`Dockerfile`, `docker-compose.yaml`, `steps/`), isolation defaults, leak scans, realistic hardening, and the 16-row exploit catalog.
- [references/verifiers.md](references/verifiers.md) covers standard `pytest` versus structured `grade.json`, error separation, role-bound parsing, clean-copy hidden tests as `nobody`, weighted, dealbreaker, and continuous scoring, tool, RAG, and document checks, and bidirectional verification.
- [references/judges.md](references/judges.md) covers pinned chat-model binary judges, optional `/v1/decisions`, Hatchery cross-model rubric critique (including the critic prompt), rubric defenses, and proportional human calibration.
- [references/harbor.md](references/harbor.md) covers Harbor 0.27.0 commands, `-c job.yaml`, gotchas, trace mining and defect diagnosis, `harbor job regrade`, `pass@k` versus `pass^k`, suite openness, and all-0 or all-1 triage.

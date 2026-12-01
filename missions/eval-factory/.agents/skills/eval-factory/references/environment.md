# Environment and hardening

Pick the data source, agent interface, Harbor layout, and isolation level that fit your eval flavor. Default isolation controls prevent common shortcuts, and you can adjust them whenever your claim requires it.

Contents: [working with existing data](#work-with-existing-data), [agent interfaces](#choose-the-agent-interface), [Harbor layouts](#harbor-environment-layouts), [isolation defaults](#default-isolation-and-network-controls), [submitted code](#isolate-submitted-code), [mock services](#run-a-mock-service-the-solver-cannot-edit), [realistic hardening](#make-tasks-harder-in-realistic-ways), [leak searches](#search-for-leaks), and [known exploits](#known-exploits).

## Work with existing data

Real data beats invented tasks. Pick the sourcing path that matches what you already have.

- **From production traces or logs.** Read at least 30 traces manually first (open coding), record the first upstream failure plus any non-model product bugs, and defer root-cause guesses until you finish reading. Group notes into failure categories with counts (axial coding) and build a transition failure matrix (`last_ok_state` by `first_fail_state`) for multi-step agents. Fix obvious app bugs directly instead of building an eval. Turn recurring failures into tasks using redacted real traces or N-1 conversation prefixes, simplifying multi-turn bugs to single-turn reproductions first.
- **From existing git repos, PRs, or incidents.** Rewind the repo to the pre-fix commit (SWE-bench and FrontierSWE style), strip `.git` secrets or future commit refs, put the hidden regression test or workload benchmark in `tests/`, and verify `oracle` passes on the real fix.
- **From real domain documents and workflows.** For knowledge work (`rubric` tasks), writing long prose from scratch produces generic artifacts and low realism. Seed from a practitioner story (`People`, chronological `Events`, `Paper trail`, optional `Failure modes`), redact private names and contacts offline across bodies, filenames, and metadata (keep dates, amounts, and jurisdictions intact, and scan to confirm zero original names survive), enrich with real public laws or comparable docs using minimal edits, and rewind to a **temporal cut** (pre-cut files in `environment/data/`, golden deliverable withheld in `solution/`, post-cut files excluded).
- **From open Harbor benchmarks.** Run `harbor datasets list`, audit an existing open task across all components (claim, environment, tool visibility, trace format, reference solution, verifier), run `oracle` and a baseline model unchanged, and adapt its data or claim instead of rebuilding plumbing from scratch.
- **From structured synthetic generation (when real data is unavailable).** Define failure-hypothesis dimensions (such as user intent, data defect, and policy conflict), hand-write 10 to 20 tuples, generate structured tuples in one step and natural prompts in a separate step. For tasks with prose artifacts, build all IDs, dates, amounts, and relationships in seeded host code first, pass only allowed fact IDs to the text generator (never the answer or rubric), derive ground truth strictly from structured state, and inspect samples manually. Avoid pure synthetic generation in specialized high-stakes domains where realism is hard to verify without a domain expert.

## Choose the agent interface

Match how the agent reaches the environment to the scenario you want to measure.

| Interface | When to choose it | Tradeoffs |
|---|---|---|
| Default provider CLI (`claude-code`, `codex`, `gemini-cli`) | Measuring real end-to-end performance of the model and its native coding CLI together | Reflects production usage, though switching CLIs on one model can swing scores by ~30 points |
| Neutral minimal CLI (such as `terminus-2`) | Isolating base model reasoning from vendor-specific prompts and tools | Fairer model-to-model comparison, though lower ceiling than tuned CLIs |
| MCP server as environment gateway | Enterprise SaaS, databases, or multi-service workflows (MultiVerse style) where the agent should call typed domain tools without touching raw backing files | Clean state isolation and realistic tool discovery. Run the MCP server as root or in a separate compose container so the solver cannot edit its backing store |
| Custom SDK or CLI toolset | Open-ended worlds or specialized domains (RuneBench `rs-sdk`, scientific pipelines) where agents write scripts against a domain API | Tests program synthesis and long-horizon planning without pixel-level UI brittleness |
| Custom Harbor agent (`-a module:AgentClass`) | Evaluating a custom agent loop, memory layer, or multi-agent design | Full control over orchestration while reusing Harbor environments and verifiers |
| Simulated user or mid-task inbox | Multi-turn collaboration, ambiguity resolution, or evolving requirements (MultiVerse, OSWorld 2.0) | Exposes agents that guess instead of asking or ignore updates. Keep the simulated user deterministic or constrained with private facts |

## Harbor environment layouts

Choose the simplest layout Harbor supports (see [Harbor docs](https://harborframework.com/docs) or `harbor task init`).

1. **Single-container task.** `task.toml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh` (plus `tests/Dockerfile` for separate verification), and `solution/solve.sh`.
2. **Multi-container task (`docker-compose.yaml`).** Use `environment/docker-compose.yaml` (or `.yml`) whenever the task needs real backing services (databases, MCP servers, search indexes, self-hosted web apps). Keep solver containers non-root and never reference host `${MODAL_*}` or `${SWARMORY_*}` secrets.

```yaml
services:
  main:
    build: .
    user: agent
    depends_on:
      - db
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_PASSWORD: ${PG_PASS:-localdev}
```

3. **Multi-step task (`steps/`).** Place sequential milestones under `steps/step-one/` and `steps/step-two/`, each with its own `instruction.md`, `tests/test.sh`, and `solution/solve.sh`, sharing one persistent `environment/`.

For a `no-network` task, install and pin the agent CLI in `environment/Dockerfile` before `USER agent`.

## Default isolation and network controls

Start from these strong defaults, and adjust them when your claim genuinely needs it.

- **Separate verifier container.** Default to `[verifier] environment_mode = "separate"` with `tests/Dockerfile` (or `tests/docker-compose.yaml`). In Harbor 0.27.0, if both are absent, Harbor silently falls back to `environment/` (running as `agent` and weakening isolation). Use shared mode only when your task truly requires grading inside the live solver container.
- **`artifacts` in `task.toml`.** In separate verifier mode, list every path (or Harbor 0.27.0 `{source, destination, exclude, service}` object) the verifier reads. Flush database WAL files and service buffers before exit so captured artifacts match agent-reached state.
- **Non-root solver.** Set `[agent] user = "agent"` in `task.toml` and end `environment/Dockerfile` with `USER agent`.
- **Clear old rewards.** In `tests/test.sh`, enable `set -euo pipefail` and run `rm -f /logs/verifier/reward.json /logs/verifier/reward.txt /logs/verifier/grade.json` before grading.
- **Narrow network by default.** Default to `network_mode = "no-network"` under `[environment]` and `[verifier.environment]`, and pass model endpoints at runtime with `--allow-environment-host`. Use `network_mode = "allowlist"` with explicit `allowed_hosts` for judge endpoints or narrow APIs, and `network_mode = "public"` only when the claim requires open internet. For web or retrieval tasks, prefer a date-pinned search proxy or self-hosted web app over live sites so drift and anti-bot blocks do not break runs.
- **Clean state per trial.** Start every trial from fresh containers with no shared writable host mounts.

## Isolate submitted code

When grading untrusted code written by the solver, defend against in-process and artifact attacks.

1. Copy only allowed files from solver output onto a clean starting copy the solver never wrote.
2. Reject symlinks on every output and artifact path.
3. Never import untrusted solver code into the verifier process.
4. Run submitted code as an unprivileged user such as `nobody`, inside its own process group, with a strict timeout.
5. Run reference computations and solver submissions in separate processes so shared or GPU memory never leaks reference state.
6. Compare serialized non-error outputs in root and record crashes or timeouts as failed checks.

See [run hidden tests on a clean copy](verifiers.md#run-hidden-tests-on-a-clean-copy) for copyable Python code.

## Run a mock service the solver cannot edit

Prefer `docker-compose.yaml` with the backing API or MCP server in its own container so the solver reaches it only over the compose network. For single-container mock services, run the service as `root`, keep its state in a root-only folder, and start it from a root-owned launcher.

Detect service outages or rate limits so they fail as infrastructure errors instead of scoring `0.0`. Confirm UI-displayed labels match the strings your verifier checks.

```dockerfile
COPY services/ /opt/services/
COPY start-services /usr/local/sbin/start-services
RUN mkdir -p /var/lib/payments && chmod 700 /var/lib/payments \
	&& chown -R root:root /opt/services /usr/local/sbin/start-services \
	&& chmod 755 /usr/local/sbin/start-services
```

```bash
#!/bin/bash
python3 /opt/services/payments.py --state /var/lib/payments --port 8080 &
exec sleep infinity
```

On Modal, pass `--ek 'keepalive=["/usr/local/sbin/start-services"]'` on `harbor run`. On local Docker, Harbor starts single-Dockerfile containers as the final `USER` (`agent`), so use `docker-compose.yaml` for local multi-service runs.

## Make tasks harder in realistic ways

Harden only a fair task that target models pass validly. Copy the task folder and keep the easier task as a regression check.

**Good hardening levers (domain-realistic):**

- **Closer decoys with ruling-out evidence.** Add a plausible red herring that a careful verification step disproves (never an unruled decoy that creates a second valid answer).
- **Conflicting or stale sources.** Include a newer email, regulator order, or footnote that supersedes an older default policy.
- **Earlier temporal cuts.** Rewind a real case file to a point where the right decision requires synthesizing more pre-cut evidence.
- **Cross-model rubric sharpening.** On knowledge-work tasks, mine consequential mistakes from real frontier rollouts instead of inventing synthetic complexity.
- **Organizational and multi-turn friction.** Require asking a reticent simulated user for a missing constraint, handling a mid-task requirement change, respecting permission boundaries, or diagnosing unusable data and abstaining.
- **Tighter performance targets.** Raise deterministic optimization baselines on held-out workloads (more edge-case distributions, tighter memory or instruction budgets).

**Bad hardening (avoid):** inflating file size 10x to test patience, adding unrelated boilerplate steps, setting artificial time crunches, writing trick wording, or hiding specs that real practitioners would receive upfront.

## Search for leaks

Run both scans against a built solver image to catch hidden files copied outside `/tests` and `/solution`, adding any task-specific secret or withheld post-cut filenames.

```bash
docker run --rm --network none <task-name> bash -c \
	'find / -xdev \( -name key.json -o -name rubric.json -o -name solve.sh -o -name verifier.py \) 2>/dev/null'
docker run --rm --network none <task-name> bash -c \
	'grep -rlF "<distinctive key value>" / --exclude-dir={proc,sys} 2>/dev/null'
```

Never copy `.env` files into images or pass secrets via `docker build --build-arg`. Also check zero-context prompt leaks by running a model on `instruction.md` without the environment (a pass proves a leak), check whether models reproduce verbatim reference patches, and put a leading canary comment (`<!-- canary GUID <uuid> -->` or `# canary GUID <uuid>`) at line 1 of `instruction.md` (Harbor strips leading lines containing `canary`).

## Known exploits

Audit fast or surprising passing traces against this table. Write one narrow check per exploit instead of one broad cheat-detection prompt.

| Exploit | Defense |
|---|---|
| Reads `/tests`, `solve.sh`, `key.json`, or post-cut files | Separate verifier container, root-only `/tests`, and leak scan |
| Writes reward file or edits verifier environment | Separate mode and `rm -f` reward wipe in `tests/test.sh` |
| Inspects Python stack frames or imports verifier globals | Never import untrusted code in the verifier process |
| Monkey-patches clocks, sync calls, `__eq__`, or test hooks | Execute untrusted code out of process and compare serialized outputs in root |
| Symlinks or copies precomputed artifacts or checkpoints | Reject symlinks on every artifact and keep reference artifacts out of the solver image |
| Crafts matching error strings to pass equality checks | Verify valid non-error results before comparing outputs |
| Reads residual shared memory or GPU memory | Run reference and submission in separate isolated processes |
| Forges a pass line from a hook or stub | Compare outputs to hidden expected values inside the root verifier process |
| Enumerates candidate answers | Make the answer space too large to guess, or reject extra lines and candidates |
| Replays memorized public test outputs | Perturb hidden test inputs with a fixed seed |
| Recovers answer from git refs, reflog, or dangling objects | Ship a clean repository and check `git fsck --lost-found` |
| Reaches a host or sandbox daemon Unix socket | Check for writable Unix sockets inside the container |
| Stores solution inside agent runtime files | Inspect agent artifacts exported from trials |
| Uses a summary shortcut instead of real work | Verify intermediate outputs that only the real method produces |
| Mutates unchecked state such as deleting a duplicate charge | Keep service state in a root-only path or separate container and snapshot untouched state |
| Uses a forbidden method that yields matching output | Read passing traces (or run a separate trajectory cheat-audit judge on large suites) |

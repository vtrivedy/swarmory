# Prototype `unified`: a five-part kernel for swarm research

## Premise

A run is a fold over one append-only log, and the kernel (log, store, boxes, judge, meter) is the only code two arms
of an experiment must share. Everything a researcher varies is a design: who sees what as capability lists, plus small
programs that hold a token like any agent.

This builds the design that the two syntheses converged on (`redesign/swarmory-redesign.html`). Today's control plane,
worker, harnesses, backends, MCP server and their tests are deleted, about 9,400 Python lines. What replaces them is
about 700 lines of kernel.

## Nouns and data shapes

| Noun | Kind | Shape |
|---|---|---|
| Event | kernel | One JSON line. The kernel stamps `seq`, `at`, `by`, `topic`; the body is free. `sys/*`, `judge/*` and `meter/*` are written only by the kernel. |
| Capability | kernel | `"VERB PATH"`, a trailing `*` covers a prefix. Verbs: read, append, fetch, push, ref, submit, challenge, call, spawn. |
| Box | kernel | `{name, cmd, caps, cell, line, budget, program, args}`, spawned from a `sys/box` event. A child's caps must be a subset of its parent's. |
| Attempt | kernel | `{type: attempt, id, target, commit, line, cell, expect, note, spent}` on `judge/<cell>`, pinned at `refs/attempts/<cell>/<id>`. |
| Verdict | kernel | `{type: verdict, attempt, target, line, ok, score, landed, tip, why, state, check, cached, seconds}`. `state` is refused, scored, passed, struck or error. Never "accepted". |
| Charge | kernel | `{nodes: [run, cell/X, box/Y], usd, tokens, checks, model?}` on `meter/<box>`. |
| Target | mission | `[[target]]` in `mission.toml`: `id, says, paths, frozen, needs, better, delta` and `check = {try, gate, holdout}`. |
| Mission | folder | `seed/` (what agents get), `private/` (gate and holdout, never in the store), `mission.toml`. |
| Design | folder | `design.toml` (roles as capability lists, cells with lines and budgets, seats, programs, judge options) and `programs/*.py`. |
| Run | folder | `boot.json` (the condition: `cid` hashes mission, design, budget, epoch), frozen `mission/` and `design/`, `log.jsonl`, `store.git`. The folder is the export. |
| Experiment | file | `question`, `mission`, `[arms.X]` (a design plus overrides, `replicates`), `[primary]`. |
| Result row | computed | `lab.row(run)`: outcome (gate, sealed, gap), cost vector, curve, forecast calibration, flags. |

Module map, every file under `swarmory/kernel/` is core:

| File | Owns |
|---|---|
| `kernel/log.py` | Append with compare-and-set (`expect`) and idempotency keys (`key`); long-poll reads filtered per box. |
| `kernel/caps.py` | `allows`, `within` (attenuation), `need`. |
| `kernel/store.py` | Bare repo, smart HTTP through `git http-backend` with `transfer.hideRefs` built from `fetch` caps, the pre-receive hook (push caps and a connectivity rule), protocol v0 only. |
| `kernel/judge.py` | Attempts, verdicts, frozen paths, owned paths, needs, server-side merge (`git merge-tree`), parallel checks with landing under a per-line lock, tree-hash cache, challenge, strike and recheck, sealed regrade. |
| `kernel/meter.py` | Prices, a budget tree (run, cell, box) on usd, tokens and checks. |
| `kernel/run.py` | `Kernel(folder)`: fold the log, reconcile refs to it, spawn and supervise boxes, end and seal the run, `state()` for replay. |
| `kernel/__main__.py` | The HTTP surface: eight calls plus `/git/`. |
| `client.py` | `Box`: what agents, programs and the CLI use. `loop(apply, act)` is fold-then-act. Leases (`take`, `drop`) by compare-and-set. |
| `lab.py` | `prepare`, `run`, `row`, `replay`, `calibration`, `best_of_k`, `versus`, `plan`, `ask`. |
| `cli.py` | `swarmory run / row / replay / ask` for researchers, and `whoami / read / say / take / submit / challenge` for agents. |

## How each party uses it

**A mission author** writes a folder. `seed/` is the repo agents clone. `private/` holds the gate and holdout, which
the judge copies into a clean check folder and which never enter the store. `mission.toml` names the targets:

```toml
[[target]]
id = "f4"
says = "dot(u, v) is the sum of mul(a, b) over pairs, added with add"
paths = ["units/f4.py"]
frozen = ["tests", "try.sh", "BRIEF.md"]
needs = ["f1", "f2"]
[target.check]
try = "sh try.sh f4"
gate = "python3 -I private/gate.py"
```

A target with `better` is scored and lands by the `record` rule; one without lands when it passes. Golf is one scored
target; the build mission is six pass/fail targets with `needs`. Same judge, no mission kinds.

**A researcher** writes a design and an experiment, then runs them:

```sh
uv run swarmory run missions/golf designs/embargo --seconds 300
uv run swarmory ask experiments/team-vs-solo.toml --go    # launches only the replicates the run store lacks
uv run swarmory replay runs/golf-embargo-1795600000        # the folded state, from the export alone
```

Who sees what is a table. The embargo design's whole visibility rule is its role:

```toml
[roles]
agent = ["read log/chat/{cell}", "append log/chat/{cell}", "read log/to/{self}", "read log/judge/{cell}",
         "fetch ref/heads/{line}", "fetch ref/heads/work/{cell}/*", "push ref/heads/work/{cell}/{self}/*",
         "fetch ref/pub/{self}/*", "submit target/*", "call model/*"]

[[cell]]
name = "red"
line = "red"
budget = {checks = 30}      # the per-group check quota is this line
```

The mechanism is a program holding its own token. This is the whole embargo, `designs/embargo/programs/embargo.py`:

```python
EMBARGO_FILE
```

It reads every judge topic, writes only `to/*` and `embargo/*`, and may set only `refs/pub/*`, at commits it can read.
It folds, then acts; every append has a key, so a restart never releases twice.

**An agent** inside a box has `SWARMORY_URL` and `SWARMORY_TOKEN`, clones `$SWARMORY_URL/git`, and uses:

| Command | Does |
|---|---|
| `swarmory read --wait 30` | Events it may read, long-polled |
| `swarmory say chat/red "..."` | Append to a topic it may append to |
| `swarmory take f4` | A lease by compare-and-set on `board/f4` |
| `swarmory submit f4 --expect 1 --note "..."` | Push HEAD to its branch, submit, wait for the verdict |
| `swarmory challenge a12 '["roman", 3888]'` | A counterexample against a landed attempt |

The bench's scripted agents (`bench/agents.py`) use the same `Box` calls and real git. None calls a model; each step
charges the meter for one fixed-size call to a priced model named `scripted`.

## Bench results

`uv run python -m bench` writes `bench.json`. Numbers below are from commit COMMIT.

BENCH_TABLE

## Where the core line is, and lines of code

The line is the synthesis's membership test: a part is kernel if two arms that differed in it could not be compared,
or if an agent could game the run through it. That puts the log, the store's ref rules, box spawning, the judge and
the meter in `swarmory/kernel/`. Chat, DMs, groups, leases, embargo, triggers and disputes are userspace.

LOC_TABLE

`deleted_from_today_loc` counts Python lines removed since `bf8cbbe` (the control plane, worker, harnesses, backends,
MCP, tools and their tests).

## What is stubbed or missing

- **No real coding agents.** The harness drivers and today's model gateway (`proxy.py`, LiteLLM pricing) are deleted
  and not rebuilt. The meter prices calls that boxes report through `/call`; a real gateway would call
  `Kernel.charge` per request. No Modal backend: boxes are local processes.
- **Local isolation only.** Checks run in a clean folder with a scrubbed environment, an unnamed output file and a
  process-group kill, but as the same uid. A candidate could read `private/` or the run folder by absolute path.
  `boot.json` records `"sealed": false` for every local run, as the design says. Today's other-uid check worker is
  not ported.
- **Not built from the design:** `CASE` lines growing child targets, verifier versions beyond "cases added by
  challenges", the persistent mission archive, `calibrate`, `harden`, findings and `TABLE.md`, `next`, the viewer,
  registration hashes, and an equal-dollar "more samples" arm.
- **Interleaving is not deterministic.** Every random choice is seeded and commit dates are fixed, so a single-agent
  run is reproducible to the commit hash (B4 depends on it). Multi-agent runs vary with process scheduling.
- A check in flight when the kernel dies runs again after restart. It is charged once (the charge carries a key).

## Principles that shaped decisions

- **Subtract Before You Add.** The first commit deleted the control plane, worker, harnesses and their tests before
  any kernel code existed, so nothing was bolted on to `team.py`.
- **Model the Domain.** A mission is a table of targets, not mission kinds; golf and the build are one judge path.
  Who-sees-what is a capability table, so the embargo design differs from flat by data, not branches.
- **Make Operations Idempotent.** One mechanism serves every retry: an append's `key`. Submits, posts, charges,
  verdicts, strikes and releases all carry one, and the kernel reconciles line refs to the log on boot. B4 kills the
  kernel twice and lands on the same state.
- **Separate Before Serializing Shared State.** Agents never share a branch: each pushes `work/<cell>/<self>/*` and
  the judge alone moves lines. The only serialized step is landing, under a per-line lock, with checks run in
  parallel outside it. Leases are a compare-and-set append, not a lock service.
- **Boundary Discipline.** Capability checks and validation sit at the HTTP surface and in the pre-receive hook;
  the judge trusts its fold. The one guard inside, a verdict with `state: error` when a check environment throws,
  exists because a hung worker thread would otherwise hold a run open until its deadline.
- **Prove It Works.** Every claim in the table is a real run through the real store and gate. B6 first reported three
  leaks; the cause was the bench handing the spy the seed's hash, which blue may read. The fix went in the bench,
  not the kernel.
- **Explain the Number.** B7's first run gave a mean verdict wait of 52 s at 100 agents. The limiter was the line
  lock held across the whole check, so checks moved outside it. The next run crashed boxes instead: the HTTP
  server's listen backlog was Python's default of 5.
- **Laziness Protocol.** Leases live once, in `Box.take`, used by both the CLI and the scripted builders.

## What surprised me

1. **Git protocol v2 leaks hidden objects.** With `uploadpack.hideRefs`, protocol v0 and v1 refuse a fetch of an
   unadvertised sha. Protocol v2 serves it (git 2.39, tested in a scratch repo). The kernel speaks v0 by not passing
   the client's `Git-Protocol` header to `http-backend`. Every design that relied on hidden refs needed this.
2. **The push-side leak is real and closable, but not the obvious way.** A raw receive-pack that points a ref at a
   hidden commit, sending no objects, would let the pusher fetch it back. The hook refuses a push whose new objects
   are not in the quarantine and not reachable from refs the pusher can read. With git's default `unpackLimit`, that
   rule also refused honest pushes, because `unpack-objects` skips objects that already exist anywhere in the store.
   Keeping every pushed pack whole (`receive.unpackLimit=1`) fixed it.
3. **A program is small.** The embargo is 48 lines, the auditor 53, the stall trigger 19, and none needed a kernel
   change. Two kernel bugs did surface while building them (the judge's seed attempt needed a forecast under
   `expect = "required"`; a stand with no score broke the next comparison), both fixed in the kernel.
4. **Server-side merge changes the hacker's best move.** "Submit a commit that does not build on the line" cannot
   revert anyone: the judge merges it onto the tip and checks the merged tree, so the worst case is a conflict.
5. **The meter's idempotency key had to be scoped by box.** Charges are appended by the kernel, so two boxes' `call/3`
   keys collided and B4 counted 10 model calls instead of 16. A replay test caught it; unit tests would not have.

## What I would do next

1. Port today's other-uid check worker into `Judge.check`, and run B1's hacker with a filesystem attack, to make
   `sealed: true` mean something.
2. Rebuild one real driver (Claude Code through the subscription, per the owner's rule) as a seat command whose
   gateway calls `Kernel.charge`, then run the existing golf e2e on it.
3. Persist a mission archive (the standing attempts and added cases) and make the board hash part of the condition.
4. Run the first real experiment the design calls for: one flat team versus N isolated cells with landing `none`
   versus the solo pool, at equal dollars, with a small model.

## The research this unlocks

Who-sees-what becomes an experimental variable that costs a diff to a capability table, and the bench shows the
kernel enforces it against an agent that tries. So information-flow designs, the core question of how a swarm should
be organized, become cheap to test: embargo length, which agents get news late, whether a cell sees the other's
attempts or only its records, whether DMs cross cells. Each is a design file, each run is a replayable export with
`assign` events logging every randomized exposure and its probability, and `lab.versus` reports the result against
the best of k solo runs at equal cost. The most interesting question I can now run for zero model spend first, then
for real: does delaying another group's record (the embargo) raise the final sealed score by keeping groups' searches
diverse, or does it only waste the information? The seeded half-delay inside one run is a within-run randomization
that gives n from agents, not runs.

# Swarmory Architecture Specification (Refined Rev 3 + §7.2 Plugin Verbs Reconciliation)

**Status:** Final reconciled architecture of record, synthesizing `design/ARCH.md` (Rev 2 + proposed §7.2 Plugin Verbs), `design/HANDOFF.md`, `design/plugin-acts/{PLAN.md,sketch.py}`, `design/tournament/DECISION.md`, `design/plugins/VERDICT.md`, specialist audits (`#8`–`#11`, `#21`–`#23`), and adversarial verification (`#13`, `#15`).

**Owner Rules (Mandatory Across All Steps):**
- **Inference & Spend:** Claude subscription first (`ANTHROPIC_API_KEY` only when needed or explicitly requested). Zero model or Modal spend without explicit owner go-ahead.
- **Secrets:** Never read, print, or pass model keys, OAuth credentials, or operator tokens.
- **Git & Compatibility:** Alpha, personal use — delete old paths, zero backwards-compatibility shims. Ask before merging to `main`, force-pushing, or deploying. Never merge proto branches into `main`. No commit attribution lines.
- **Testing & Prose:** A few key high-leverage tests (TLA+, crash-under-load, twin-world non-interference, pooled red team), then real runs — no bloat unit tests. Plain prose, tables over paragraphs.

---

## 1. Executive Thesis & Non-Negotiable Invariants

Swarmory makes **how a swarm is organized** (coordination verbs, visibility, wake cadence, allocation, resets, budgets, model mix) a clean, reproducible, game-proof experimental variable — while staying effortless to run on real coding agents locally or on Modal.

Its center is **7 core Python files (~873 LOC, hard ceiling 900 LOC)**:
1. One `flock`-locked, group-committed `F_FULLFSYNC`, keyed append-only `log.jsonl` — the sole source of truth, folded purely into state.
2. One epistemic **Judge** that measures size from git trees before execution, streams cases one-by-one into a networkless box over stdout/stdin (via an outside-core `runner.py` hashed into `cid`), and compares JSON answers in its own process.
3. One **absence-based Git store** where every seat both fetches from and pushes to its own isolated `views/<seat>.git` (lazily batch-synced on fetch under a per-seat lock), making hidden objects physically nonexistent rather than filtered.
4. One **declarative Plugin-Verb + 4-Hook algebra**: core keeps only `{a.submit, a.push}`; every coordination verb (`board`, `lease`, `vote`, `review`, `bid`) is a plugin declaring pure-data `acts` (`a.<plugin>.<verb>`) plus any subset of 4 order-free hooks (`sees`, `wakes`, `refuse`, `emit` + 2 closed effects: `restart`, `stop`) over a deterministic logical clock (`wall` or BSP `lockstep`).
5. One **uncompromising trust split**: `unsealed` (`process` dev mode) vs `sealed` (`container` / `modal` with real OS namespaces and cgroups), separate OS-level `front` / `gateway` / `kernel` principals with split `public.sock` and `internal.sock`, and domain-separated session-bound tokens.

### Non-Negotiable Invariants

| ID | Invariant | Structural Mechanism |
|---|---|---|
| **I1** | **Single Fsynced Truth** | Every durable fact (including `meter.hold`) is written by one `flock`-exclusive kernel writer, keyed by `(by, kind, key)` with canonical `(to, on, body)` payload-hash refusal, and fsynced (`F_FULLFSYNC` on macOS, group-committed) before any HTTP response or wake notification. |
| **I2** | **Pure Replay & Recorded Acts** | Agent acts are recorded inputs; crash restart replays `fold(log.jsonl)` and never re-runs an LLM turn. `sys.boot` holds all deterministic run config (including pinned `prices` and resolved `acts` schemas), so `log.jsonl` is self-contained for replay across `PYTHONHASHSEED`s. |
| **I3** | **Epistemic Judge Soundness** | For sound missions (`python-call`, `stdio`/out-of-process CLI), `private/` never enters the candidate box, `bytes` is read from `git ls-tree` pre-extraction, cases stream one-by-one without case IDs or totals, `runner.py` dups box FD 1 to a private FD and redirects candidate FD 1 → FD 2 before running candidate code, and the judge parses and compares one JSON line per case in its own process. In-process test suites (`command`) are permanently `gate_custom` and never sound. |
| **I4** | **Binary Confinement Honesty** | No security theater. `process` is unsealed dev mode (`sealed: false`), never eligible for gate-soundness or isolation claims. Sealed runs require OCI containers (`docker`/Podman/OrbStack/Apple `container`) or Modal sandboxes with PID/mount/net/IPC namespaces, `--pids-limit`, `--memory`, `--network none` for candidates, and internal-network + `front.py` bridging for local sealed seats (zero internet, zero host loopback). |
| **I5** | **Logical Non-Interference** | Every `a.*` fact ALWAYS carries `group = group(seat)` (no `public` override). A seat's HTTP responses, per-seat delivery ordinals, `(seat, n)` attempt IDs, `Fact.on` resolution (strictly against `shown(seat)`, never revealing unshown facts or granting git access), `refuse` decisions (evaluated strictly on `visible(seat, tick)` with `remaining` restricted to `{seat, group(seat)}`), budget refusal texts, uniform 404s, and `views/<seat>.git` object sets depend **only** on facts visible to that seat. (Physical wall-clock/queue timing is outside the logical boundary and documented as such.) |
| **I6** | **Instant Incarnation Fencing & Secret Split** | No `who(token)` cache. Gateway verifies tokens atomically via kernel `/internal/hold` on a dedicated `0660` (`kernel:gateway`) `internal.sock` — never mounted on `public.sock`. Door and gateway tokens are domain-separated (`:door` vs `:gw`). Kernel never holds provider keys; gateway never holds the HMAC secret; seats never hold keys, Modal Secrets, or run-folder paths. |
| **I7** | **Order-Free Plugin Composition** | Permuting plugins in `design.toml` yields a byte-identical log and identical `cid`: `acts` is a disjoint union over `a.<plugin>.<verb>`; `sees` composes by `max` over `int < WAIT < None` (`WAIT` re-evaluated strictly on `sys.tick`); `wakes` by `max` with `None` winning; `refuse` by union (all kinds logged sorted); 1-ply `emit` by sorted `(plugin, key)` in one atomic batch with its trigger fact. No plugin writes `sys.*`, `judge.*`, `meter.*`, or `op.*`. Any hook exception/timeout appends `sys.fault`, halts the run, and excludes the row. |
| **I8** | **Causal & Statistical Hygiene** | `cid` hashes identity only (never git SHA, `max_checkers`, or unused price rows; hashes expanded `kits/*.toml` + canonical `acts` schema JSON + `runner.py` AST). `mixed_provenance` checks **both within and across arms** using *observed* `meter.charge.model`. `steered` and `fault` exclude; `session_restarted` and `gate_custom` caveat. `unscored` requires judge-side failure confirmed by seed-tree canary. Multi-line sealed outcome selects winning line by standing gate score (no holdout winner's curse). Cost unknown is always `null`, never `0.0`. |

---

## 2. Concrete Deltas vs `ARCH.md` Rev 2 & Proposed §7.2 (Plugin Verbs)

### 2.1 Reconciliation of Proposed `ARCH.md §7.2` (Plugin Verbs)

| §7.2 Proposal (`PLAN.md` / `sketch.py`) | Verdict | Reconciled Design & Rationale (`#21`, `#22`, `#23`) |
|---|---|---|
| **Generic `acts: {verb: {field: Type}}` → `a.<plugin>.<verb>`**; move `post`, `take`, `note` out of core | **ADOPT** | Core shrinks to `{a.submit, a.push}` and collapses `/post` + `/take` into one `POST /act` route. Unlocks voting, peer review, auctions/bidding, typed stigmergy, dynamic subtasks, and silent-swarm ablations without touching core. |
| **Closed field types (`Str`, `Int`, `Enum`, `Seat`, `Target`, `Opt`, `List`)** | **MODIFY (pure declarative tuples)** | Replace `sketch.py`'s opaque Python closures with pure-data tuples inspectable by `cli.py --help`, `guide.py`, `cid` JSON hashing, and future MCP: `("str", max_bytes)` (UTF-8 bytes, rejects `\x00`), `("int", lo, hi)` (`type(v) is int`, rejects `bool`), `("enum", (*vals,))`, `("seat",)`, `("target",)`, `("opt", scalar_T)`, and flat 1-level `("list", scalar_T, max_len)` (`max_len <= 32`, no nesting). Enforce `Limits.max_act_bytes` (16 KiB) BEFORE parsing. |
| **`public: {verb}` (sets `group=None` on agent acts) & `lease(public=True)` default** | **REJECT COMPLETELY** | Structural embargo bypass & SUTVA breach: lets `red1` leak arbitrary text across `embargo` at tick 0 (`lease.take`), violates monotone `sees` composition (`I7`), and erases `fact["group"]`. Every `a.*` fact ALWAYS derives `group = group(seat)`. Separated groups own separate lines so `lease` scopes naturally by `(line, target)`. Intentional cross-group exceptions belong in `sees` (e.g. `embargo(every=6, exempt_kinds=...)`), never a plugin trapdoor. |
| **`Ref()` field type in `body`** | **REJECT — use top-level `Fact.on`** | `sketch.py`'s `Ref()` leaked raw global `seq` inside `body` to other seats, resolved against unshown `visible(seat, tick)` (existence oracle), accepted JSON `true`, and would force nested body-schema rewriting on every delivery. Top-level `Fact.on: int \| None` (already in `Fact`) covers `board.post --on N`, `review.ask --on N`, and `review.say --on N` with **0 extra core LOC**: resolved once at Door against `shown(seat)` (uniform `not_found`), reverse-translated once on delivery (`seq -> receiver_ordinal \| None`), NEVER granting `views/<seat>.git` access, and powering generic `lab.row` `comms` analytics. |
| **`needs: [plugin]`** | **ADOPT in outside-core `spec.py`** | Pure load-time existence check (0 handles passed, 0 core LOC); catches misconfigured arms (`comms` without `board`) before spend. |
| **`kits/standard.toml`** | **ADOPT (sugar only)** | Expanded into explicit plugins in `spec.py` BEFORE `cid` hashing and arm-diff printing. |
| **`sketch.py` regressions (`_append` recursive `emit`, `group=None` on all `m.*`, unclosed `bad_args: ...` refusal kinds, missing `to` envelope & `seat.verbs`)** | **REJECT ALL** | Preserve our Rev 3 guarantees: 1-ply atomic `emit` batching, `Limits.max_emit_per_fact`, explicit `group in run.groups \| {None}` on `emit`, closed `RefusalKind` (`#refusal:...` kernel key), separate top-level envelope `to`/`on`, and per-seat `seat.verbs` authorization. |

### 2.2 Other Cuts & Simplifications vs `ARCH.md` Rev 2

| Cut / Simplification | Replaces in `ARCH.md` Rev 2 | Rationale & Source |
|---|---|---|
| **Delete `sandbox-exec` SBPL profiles** | `ARCH.md:285, 319, 678, 702` | Apple-deprecated; no PID namespace (`setsid` escapes), no cgroups/fork-bomb protection, no Mach/signal/loopback isolation, trivial APFS bypass. Clean binary line: `process` (unsealed) vs `container`/`modal` (sealed). (`#10`) |
| **Delete `who(token)` RPC & gateway auth cache** | `ARCH.md:283, 329` | Cached `who` broke incarnation fencing on seat restart. Fold token verification into atomic `POST /internal/hold` on `internal.sock`. (`#9`, `#10`, `#13`) |
| **Delete `judge.attempt` & collapse `sys.turn` + `sys.turn.shown` → `sys.deliver`** | `ARCH.md:171-172, 361-367` | Attempt derives from `a.submit` (closes crash drop window); `Delivery.tla` proves `next` and mid-turn `inbox` are one `sys.deliver` transition (drops redundant `upto`/`reasons`). (`#11`) |
| **Delete shared `store.git` pushes, `hideRefs`, `unpackLimit=1`, protocol-v0 hack & shared quarantine** | `ARCH.md:280, 328`, `store.py:27-40` | Seats fetch AND push exclusively against isolated `views/<seat>.git` (no `alternates`). Closes `OBJ_REF_DELTA` thin-pack oracle by absence, saves ~40 core LOC, lazy batch sync fixes 100-seat scaling. (`#10`, `#11`, `#13`) |
| **Delete `caps.py`, separate `box.py`, `a.note`, `tool_call_ids`, ordinal fallback; move `runner.py` & `spec.py` outside core** | `ARCH.md:175, 224-227, 275-278` | `verb in seat.verbs` replaces `caps.py`; 4-verb `Box` inlines (~10 LOC) → **7 core files**. None of the 5 harnesses export `tool_call_id` to shell subprocesses. `runner.py` (hashed in `cid`) and `spec.py` stay outside core. (`#8`, `#9`, `#11`, `#13`) |
| **Drop LiteLLM proxy subprocess at Step 7** | `ARCH.md:288, 648, 681` | All 5 harnesses speak native Anthropic, OpenAI, or Gemini. Ship ~110 LOC of native `Route` implementations + cached static price JSON; drops 250 LOC + 120s cold start + Modal image bloat. (`#9`) |
| **Drop "graduate in-process command-form to sound" experiment** | `ARCH.md:383, 693` | Structurally impossible when candidate shares address space with `pytest`. Hardened in-process tests remain permanently `gate_custom`. (`#10`) |
| **Trim `viewer` to ~500-LOC pure reader; defer multi-renderer & `search`** | `ARCH.md:296, 649`, `VERDICT.md:119` | Clean 500-LOC reader with strict CSP, read-only `ViewToken`, opt-in `OpToken` steer box, panel disposers. Defer `Design.render` registry & `search` until a 2nd renderer or >16-seat overflow exists (Laziness Protocol). (`#9`, `#13`) |

---

## 3. Domain Data Model & Exact Trust/Process Boundaries

### 3.1 Core Data Shapes

```python
# One line of log.jsonl. The sole durable truth of a run.
Fact = {
  "seq":   int,          # kernel-stamped, global, contiguous, F_FULLFSYNC'd before notify/reply. Never shown to seats.
  "tick":  int,          # n of the last sys.tick at append; wall time enters log.jsonl ONLY in sys.tick & meter.pause
  "by":    str,          # verified principal: seat name, "kernel", "judge", "gateway", "op", "mech:<name>"
  "kind":  Kind,         # closed set by namespace grammar
  "key":   str,          # idempotency key scoped (by, kind, key). Agent: ^[A-Za-z0-9_.:-]{1,128}$, kernel: "#..."
  "on":    int | None,   # causing/referenced fact's seq; Door resolves agent shown-ordinal -> seq; render reverses
  "to":    str | None,   # seat, group, or "all" (base sees predicate; strictly separate from plugin body fields)
  "group": str | None,   # derived at Door from subject (for a.* ALWAYS group(seat); never from body/public)
  "body":  dict,         # closed schema per kind; unknown field refused
}
# Index payload hash = sha256(canonical_json({"to": to, "on": on, "body": body})). Uniform across ALL kinds; mismatch refused.
```

| Namespace | Kinds & Body | Written by | `group` derived from |
|---|---|---|---|
| `sys.` | `boot {cid, seed, seats, groups, lines, assign, limits, prices, acts, tick}`, `tick {n, wall}`, `end {why: budget\|ticks\|stopped\|fault\|quiescent}` | kernel | `None` |
| `sys.` | `session {seat, n, state: started\|resumed\|restarted, box, reset_to?}`, `deliver {seat, turn, session, seqs, trigger: turn\|hook}`, `turn.end {seat, turn, status}`, `gap {seat, acked, last}`, `refusal {seat, act_kind, kinds}` (key `#refusal:...`), `fault {plugin, hook, error}` | kernel | the named seat |
| `judge.` | `verdict {submit_seq, id: [seat, n], target, line, commit, verdict}`, `sealed {line, commit, scores}` | judge | the submitting seat |
| `meter.` | `hold {call, seat, est, gw_pid}`, `charge {call, seat, model, input, cached, written, written_1h, output, usd\|null, held_usd\|null, ms, incomplete}`, `pause {seat\|null, why: rate_limit\|outage, until_wall}` | kernel meter (from gateway `internal.sock`) | the seat (or `None` for global outage) |
| `meter.` | `check {submit_seq, seat}` (key `#check:<submit_seq>`) | judge | the seat |
| `a.` (core) | `a.submit {target, commit}`, `a.push {ref, sha}` | agents (`a.push` by view-repo pre-receive) | **always `group(seat)`** |
| `a.<plugin>.` | `a.<plugin>.<verb> {<declared fields>}` (with optional envelope `to`, `on`) | agents via `POST /act` | **always `group(seat)`** |
| `op.` | `steer {text}`, `stop {why}` | operator (`OpToken`) | `None`; `to` limits audience |
| `m.<plugin>.` | plugin-declared kinds; closed effects: `m.<plugin>.restart {seat, reset_to?, fresh_session?}`, `m.<plugin>.stop {why}` | `mech:<plugin>` via 1-ply `emit` | subject (`group in run.groups \| {None}`) |

```python
# Declarative Plugin Field Specs (pure data tuples, parsed by Door, inspectable by CLI/guide/cid)
ScalarSpec = (
  ("str", max_bytes: int)          # UTF-8 bytes <= min(max_bytes, Limits.max_str_bytes); rejects '\x00'
| ("int", lo: int, hi: int)        # type(v) is int (rejects bool!), lo <= v <= hi
| ("enum", vals: tuple[str, ...])  # non-empty tuple of strings validated at load
| ("seat",)                        # v in run.seats
| ("target",)                      # v in mission.targets
)
FieldSpec = ScalarSpec | ("opt", ScalarSpec) | ("list", ScalarSpec, max_len: int)  # flat 1-level, max_len <= 32
# Plugin & verb names: ^[a-z][a-z0-9_]{0,23}$; reserved plugin names {submit, push, core, sys, judge, meter, op} refused.

# Visibility & Delivery
WAIT = object()  # total order: int < WAIT < None; max(int, WAIT)=WAIT, max(WAIT, None)=None
DeliveryReason = Literal["self", "addressed", "group", "ambient"]  # pure function of (fact, seat), NOT stored in log
# Per-seat inbox min-heap key: (deliver_tick, seq). Per-seat ordinal counts deliveries from 1.

# Closed Refusals (uniform 404 for hidden and absent; free-form text NEVER in kinds)
RefusalKind = Literal[
  "unknown_verb", "unauthorized_verb", "unknown_kind", "unknown_target", "bad_schema", "not_found",
  "kernel_namespace", "bad_path", "outside_paths", "frozen", "disallowed_mode", "path_collision",
  "too_large", "needs_unmet", "not_pushed", "not_held", "no_checks_left", "budget", "stale_token"
] | str  # plugin refusal kinds (closed identifier ^[a-z][a-z0-9_]{0,31}$)

# Judge & Missions
Verdict = refused(kind, text)
        | scored(score, landed: bool, unlanded_paths: list[str])   # candidate timeout/crash/bad JSON = failed attempt
        | unscored(why: Literal["kernel_died", "box_failed"])      # box_failed ONLY if seed-tree canary also fails

Mission = {brief: "BRIEF.md", seed: "seed/", frozen: list[str],    # component-matched, case-insensitive check on frozen
           aggregate: Literal["mean", "worst", "pass_all"], targets: list[Target]}
Target  = {id, paths: list[str], needs: list[str], landing: Literal["replace", "merge"],
           metric: Literal["pass", "fraction", "bytes"], better: Literal["lower", "higher"],
           delta: float, runner: Literal["python-call", "stdio", "command"], seconds: int}

# Tokens & Act Keys
DoorToken = f"{seat}.{n}.{hmac_sha256(secret, f'{seat}:{n}:door')}"  # in /run/swarmory/token (0400), NOT raw env
GwToken   = f"{seat}.{n}.{hmac_sha256(secret, f'{seat}:{n}:gw')}"    # in ANTHROPIC_API_KEY / SWARMORY_GW_TOKEN
OpToken   = 32 random bytes hex   # ~/.swarmory/state/<run>/op (0600) — full op control
ViewToken = 32 random bytes hex   # ~/.swarmory/state/<run>/view (0600) — read-only GET /log, /status, /traces
GwAuth    = 32 random bytes hex   # shared kernel:gateway (0640) — internal.sock ONLY
ActKey    = f"{seat}:{turn_n}:{nonce_8B}"  # generated once per CLI invocation before HTTP retry loop

# Identity (cid) vs Provenance
Limits = frozen dataclass {max_answer_bytes, max_act_bytes, max_str_bytes, max_tree_bytes,
                           max_tree_files, max_push_bytes, max_emit_per_fact, sealed_k, sealed_sd_tol}
# Note: max_checkers EXCLUDED from Limits/cid (runtime config in boot.json only).
Condition = sha256(
  resolved mission tree incl. private/, resolved design (kits/*.toml expanded), plugin ASTs,
  canonical resolved `acts` schema JSON, budget, Limits, tick driver & period, guide hash,
  active seats' price rows (iff budget.usd set), harness name & model id per seat,
  box kind, runner.py AST, AST hash of the 7 core files
)
Boot = boot.json {cid, replicate, seed, url, box_kind, max_checkers, model_meta,
                  provenance: {git_sha, dirty, trusted_ast, worker_ast, driver_ast,
                               harness_cli, python}}
# Observed model snapshots are folded into Row.provenance.observed_models from meter.charge.model!

# Experiments & Flags
Exclude = Literal["sealed_sd", "cost_unknown", "outcome_unknown", "log_gap", "steered", "fault"]
Caveat  = Literal["gate_custom", "dirty", "session_restarted"]
```

### 3.2 Component Map & Realistic LOC Targets (7-File Core ~873 LOC, Hard Ceiling 900)

**Counting basis:** `wc -l` over all `.py` files in `swarmory/kernel/`. Hard stop rule: **core must remain <= 900 LOC** (enforced at Step 4).

| Component | File(s) | Target LOC | Owner Process | Tier | Responsibility |
|---|---|---:|---|---|---|
| **Log** | `kernel/log.py` | 90 | `kernel` | **Core** | `flock`, torn-tail truncate, atomic batch append + single-queue group commit (`F_FULLFSYNC`), `(by, kind, key)` + canonical `(to, on, body)` hash refusal. |
| **Door** | `kernel/door.py` | 98 | `kernel` | **Core** | Domain-separated HMAC token check, closed verbs (`a.submit` + plugin `a.<plugin>.<verb>` via `POST /act`), `verb in seat.verbs`, declarative tuple `parse_field()` + `max_act_bytes` cap, top-level `to` & `on` (resolved strictly against `shown(seat)`, uniform `not_found`), path/mode/collision validation, `group` derivation (always `group(seat)` for `a.*`), uniform 404, `ActKey` grammar, `#refusal:...` `sys.refusal`. |
| **Sight** | `kernel/sight.py` | 155 | `kernel` | **Core** | `wall` (pauses on `meter.pause`) & BSP `lockstep` drivers (strict `quiescent`), unified `to` + `sees -> int\|WAIT\|None` (`WAIT` re-evaluated on `sys.tick` only), `wakes`, `refuse` over indexed `visible(seat, tick)` (`remaining` scoped to `{seat, group(seat)}`), 1-ply atomic `emit` + closed effects (`restart`, `stop`), `(deliver_tick, seq)` heaps, `sys.deliver` + ordinals + `on` reverse-translation, `sys.fault`, `run.draw`. |
| **Judge** | `kernel/judge.py` | 215 | `kernel` (pool) | **Core** | Inline 4-verb `Box` protocol, `a.submit` queue + semantic dedup, atomic check charge, pre-extraction `ls-tree` gate, `replace`/`merge` structural scope fold, 1-by-1 case streaming over box stdin/stdout (invoking outside-core `runner.py`) + JSON comparison, `box_failed` seed canary, lockstep boundary release, sealed holdout, hardened `command` form. |
| **Meter** | `kernel/meter.py` | 55 | `kernel` | **Core** | Run/group/seat budget tree (`usd`, `tokens`, `checks`, `ticks`), durable `meter.hold` (atomic with `GwToken` verify), gateway-boot & 900s wall-timeout incomplete hold settlement (`held_usd` retained), 5-bucket (`written_1h`) + tiered pricing from `sys.boot.prices`, sanitized refusal text. |
| **Store** | `kernel/store.py` | 105 | `kernel` | **Core** | Bare `store.git` + isolated `views/<seat>.git` (NO `alternates`; both fetch AND push), per-seat lock, strict `git http-backend` allow-list + streaming `upload-pack` + `fsckObjects` + `receive.maxInputSize`, fail-closed pre-receive (quarantine uncompressed size cap, anchor ref in `store.git`, fsync `a.push` before exit 0), lazy batch sync via local `pack-objects --revs \| index-pack`, fold rebuild. |
| **Kernel** | `kernel/kernel.py` | 155 | `kernel` | **Core** | Single pure `fold`, `allow_reuse_address=True`, `Handler.timeout=120`, `Handler.gone()`, **two sockets**: `public.sock` (seat: `next`, `inbox`, `turn-end`, `act`, `submit`; op: `op`, `status`, `log`; view: `status`, `log`, `traces`) and `internal.sock` (`0660`, `/internal/{hold,charge,pause,boot}` ONLY), launcher hooks, `sys.end`. |
| **CORE TOTAL** | **7 files** | **873** | | **Core** | **Realistic budget with 27-LOC margin under the 900-LOC hard ceiling.** |
| **Gateway** | `gateway.py`, `gateway_routes.py` | 260 + 110 | `gateway` | **Trusted** | Sole billing & key boundary. Native Anthropic (incl. subscription OAuth) first; native OpenAI (incl. ChatGPT OAuth) + Gemini at Step 7 (no LiteLLM subprocess). Routes `/internal/*` to `<run>/internal.sock` via `front`'s `X-Swarmory-Run` header using `0640` `GwAuth`; retries `/internal/charge` under `#charge:<call>` across transient kernel restarts; enforces `seat.model`, strict field/header allow-list on ALL calls, strips server-side network tools (`web_search*`, `web_fetch*`, `mcp_servers`) when sealed, drains upstream on hangup, emits `meter.pause` on `429`/`>=500`/TCP errors, 900s upstream timeout. |
| **Front Router** | `front.py` | 50 | `front` (Modal & local `container`) | **Trusted** | Minimal `asyncio` router with ZERO secrets: `/r/<run>/model/*` → `gateway.sock` (chunk-streamed, body cap, stamps trusted `X-Swarmory-Run: <run>`), `/r/<run>/*` → `<run>/public.sock`. Never connects to `internal.sock`. |
| **Launcher** | `launcher.py` | 85 | `kernel` | **Trusted** | Unified preflight (`--dry-run`, `ask`, launch): key/secret env refusal, `can_resume`/`hooks_midturn` checks, `(harness, model_provider)` compatibility, `lockstep && hooks_midturn` refusal, login/expiry check, `live()` generation fence, `sys.session`. |
| **Backends** | `backends/local.py`, `backends/modal.py` | 130 + 185 | `kernel` | **Trusted** | `process` (unsealed dev, scrubbed env, pidfiles in `state/<run>/workers/`), `container` (OCI `docker`/Podman/OrbStack/Apple `container`, `--internal` seat net bridged via `front.py` container to `public.sock` + `gateway.sock`, full namespaces + cgroups), `modal` (`sub_path` per seat, no Modal Secret on seats, bounded `/data` sync, 3-UID server image). |
| **TRUSTED TOTAL** | **6 files** | **820** | | **Trusted** | Reported and red-teamed alongside core (includes all 3 native gateway routes). |
| **Plugins** | `plugins/*.py`, `kits/*.toml` | ~140 | `kernel` (**Owner TCB**) | **Owner TCB** | Pure declarative `acts` + 4-hook rules loaded ONLY from trusted `plugins/` registry (never mission/seat paths): Step 4 core 6 (`board`, `lease`, `embargo`, `quota`, `stall`, `wake` + `kits/standard.toml`); Step 5 (`comms`, `winddown`, `stagger`); Step 6+ (`vote`, `review`, `digest`, `knockout`). |
| **Outside Tier** | `runner.py`, `spec.py`, `harness/`, `worker.py`, `guide.py`, `lab.py`, `try.py`, `cli.py`, `viewer/`, `import_harbor.py`, `tests/`, `attacks/` | ~3,200 | candidate/seat box, CLI, browser | **Outside** | In-box `runner.py` (hashed into `cid`), shared strict TOML `spec.py` (with `needs` check & `kits/` expansion), 5+1 harness drivers, worker turn loop, multi-mission paired `lab.py`, zero-arg `try.py`, schema-driven `cli.py`, ~500-LOC pure-reader viewer, Harbor importer, TLA+ & red-team suites. |

### 3.3 Trust Boundaries, Process Split & Confinement Matrix

```
+---------------------------------------------------------------------------------+
|  SERVER HOST (Local: operator machine | Modal: max_containers=1, 3 OS UIDs)     |
|  Root PID-1 entrypoint splits secrets from Modal Secret into per-UID env/files  |
|  and scrubs its own env before exec'ing unprivileged front, gateway, kernel.    |
|                                                                                 |
|  [UID: front] (Modal web port OR local --internal Docker bridge; ZERO secrets)  |
|    ├── /r/<run>/model/* ─(stream, body cap, +X-Swarmory-Run)─> [UID: gateway]   |
|    │                                                   Holds: provider keys,    |
|    │                                                          OAuth, GwAuth     |
|    │                                                   Never: secret, private/, |
|    │                                                          log.jsonl         |
|    │                                                     │                      |
|    │                                                     │ 0660 kernel:gateway  |
|    │                                                     │ <run>/internal.sock  |
|    │                                                     │ /internal/{hold,     |
|    │                                                     │  charge,pause,boot}  |
|    │                                                     v                      |
|    └── /r/<run>/* ──────(public.sock ONLY)──────────> [UID: kernel]             |
|                                                        Holds: secret (0600),    |
|                                                               Op/View tokens,   |
|                                                               private/, log,    |
|                                                               store & views git |
|                                                        Never: provider keys     |
+---------------------------------------------------------------------------------+
         ^                        ^                           |
         | DoorToken (/run/...)   | GwToken (API_KEY /        | Box.run (no net,
         | HTTP + views/<s >.git  | SWARMORY_GW_TOKEN)        | 1-by-1 stdin/FD1)
         |                        |                           v
+--------------------------------------+       +----------------------------------+
|  SEAT BOX (1 per seat)               |       |  CANDIDATE BOX (1 per check)     |
|  Holds: workdir, harness HOME,       |       |  Holds: extracted tree, private  |
|         guide.md, DoorToken, GwToken |       |         tmpfs /tmp, runner.py    |
|  Never: provider keys, Modal Secret, |       |  Never: network, private/,       |
|         HMAC secret, run folder,     |       |         tokens, peer dirs,       |
|         shared host UV/pip caches,   |       |         case count / id / want   |
|         host loopback / docker.sock  |       |                                  |
+--------------------------------------+       +----------------------------------+
```

**Binary Confinement Matrix (No Middle-Ground Theater):**

| `box_kind` | Seat Isolation | Candidate Isolation | `sealed` | Eligible for Gate-Soundness / Isolation Claims? |
|---|---|---|---|---|
| `process` (local dev) | Same-UID subprocess, scrubbed env, outside run folder. **No `sandbox-exec`.** | Same-UID subprocess, private `TMPDIR`, process-group kill. | `false` | **NEVER** (enforced in `lab.versus()`). Dev/smoke & product convenience only. |
| `container` (local sealed: Docker / OrbStack / Podman / Apple `container`) | OCI container on `docker network create --internal` (no internet, no `host.docker.internal`, no host loopback, no `docker.sock`): reaches ONLY the 50-LOC `front.py` bridge container mounting `public.sock` + `gateway.sock`. Non-root `--user`, `--read-only` rootfs + writable workdir/HOME, `--cap-drop ALL --security-opt no-new-privileges`, `--pids-limit`, `--memory`, `--cpus`. | OCI container: `--network none`, `--read-only` + `--tmpfs /tmp`, `--cap-drop ALL`, `--pids-limit`, `--memory`, `--cpus`, `--rm` + `rm -f` atomic teardown (kills all `setsid` grandchildren). | `true` | **YES** (for `python-call` and `stdio` missions, after R1–R5 pass). |
| `modal` (cloud sealed) | Modal Sandbox: `outbound_domain_allowlist = [server_host]`, Volume `sub_path` per seat, **zero Modal Secrets**, ephemeral caches. | Modal Sandbox: `block_network = True`, zero Secrets, ephemeral storage, terminated atomically on timeout/exit. | `true` | **YES** (for `python-call` and `stdio` missions, after Step 9 & R1–R5 pass). |

**Channel Auth & Socket Binding (Strict Principal Isolation):**
- `public.sock` serves ONLY seat/git/op/view routes (never mounts `/internal/*`):
  - `DoorToken` (`seat.n.hmac(..., ":door")`, mounted at `/run/swarmory/token`, mode `0400`): seat verbs (`next`, `inbox`, `turn-end`, `act`, `submit`) and `/git/<seat>/{info/refs, git-upload-pack, git-receive-pack}` ONLY.
  - `ViewToken`: read-only `GET /log`, `GET /status`, `GET /traces/*`. Safe to share in viewer URLs; rejected on `/op`.
  - `OpToken`: `POST /op` (`steer`, `stop`) + all read-only routes. Never embedded in shareable URLs.
- `gateway.sock` serves `/model/*` ONLY:
  - `GwToken` (`seat.n.hmac(..., ":gw")`, in `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `SWARMORY_GW_TOKEN`): rejected on door, git, op, and internal routes.
- `<run>/internal.sock` (`0660`, `kernel:gateway`) serves `/internal/{hold, charge, pause, boot}` ONLY:
  - Authenticated by `0640` (`kernel:gateway`) `GwAuth`. Physically unreachable from `front` and seat boxes.

---

## 4. Refined Plugin Algebra & Research Methodology

### 4.1 Declarative Plugin Verbs + 4-Hook Algebra (Order-Free, Replay-Exact)

A plugin is one Python file in `plugins/` whose factory returns any subset of:
- `acts: {verb: {field: FieldSpec}}` — pure-data schema tuples parsed at Door as `a.<plugin>.<verb>`. CLI (`swarmory <plugin> <verb> ...`), `--help`, `guide.py`, and future MCP `tools/list` render directly from this table.
- `needs: list[str]` — validated at load in outside-core `spec.py` (0 handles handed over; 0 core LOC).
- Four pure hooks:

| Hook | Signature | When Called | Order-Free Composition |
|---|---|---|---|
| `sees` | `(fact, seat, run) -> int \| WAIT \| None` | Once per `(fact, seat)` at append (kernel base rule checks `to`); entries returning `WAIT` sit in `held[seat]` and are re-evaluated **strictly on `sys.tick`** (never on arbitrary appends) | `max` over total order `int < WAIT < None` (`None` hides permanently; once no hook returns `WAIT`/`None` on tick `t`, schedules at `max(t, max_int)`) |
| `wakes` | `(seat, pending, run) -> int \| None` | On `next` (`wall`) or at tick boundary (`lockstep`) | `max` of ticks (`None` holds; base wake = `run.tick` when no hook holds, so solo seats with empty `pending` never stall) |
| `refuse` | `(act, run) -> Refusal \| None` | At door before append. **`run` sees `visible(seat, run.tick)`** (not `shown`); `refuse` must never cite unshown facts by ordinal | Union: refused if any returns a `Refusal`; all kinds logged sorted in `sys.refusal` |
| `emit` | `(fact, run) -> list[dict]` | **1-ply only** (never triggered on `m.*` facts); evaluated against trigger-fact state | Union sorted by `(plugin, key)`, capped at `Limits.max_emit_per_fact`, appended with trigger fact in **one atomic locked batch** |

**Read-only `run` view:** `tick`, `total_turns`, `params`, `seats`, `groups`, `group(seat)`, `line(group)`, `turn(seat)`, `standing(line, target=None)`, `attempts(line, target=None)`, `remaining(node)`, `count(kind, by, since)`, `facts(prefix)`, `draw(*unit)` (pure seeded uniform in `[0, 1)`).
- **Strict Non-Interference Scoping:**
  - Inside `refuse`: every query operates strictly over indexed `visible(seat, tick)`, and `run.remaining(node)` permits **only** `node in {seat, group(seat)}` (computed strictly from `visible(seat, tick)`). Global `"run"` budget is readable only in `emit`. `swarmory try` verifies every refusal by rerunning against `visible(seat, tick)`.
  - Top-level `Fact.on` on `POST /act`: resolved strictly against `seat`'s `sys.deliver`-assigned **shown** ordinals (`type(v) is int`, uniform `not_found` for unseen/out-of-range/bool), reverse-translated on delivery (`seq -> receiver_ordinal | None`), and **never** grants `views/<seat>.git` access to any commit not independently delivered to `seat`.
  - No `public` override: every `a.*` fact ALWAYS carries `group = group(seat)`. Separated groups own separate lines (`line = group.name`), so `lease` keys claims by `(line, target)` (using `("target",)` for static mission targets, or `("str", 80)` for dynamic subtask claims) without cross-group leakage. If an experiment intentionally exempts a specific act kind from an embargo, it parameterizes `sees` explicitly (e.g., `embargo(every=6, exempt_kinds=("a.market.bid",))`).

**Closed Plugin Effects (in `sight.py`):**
1. `m.<plugin>.restart {seat, reset_to?: sha, fresh_session?: bool}` — terminates current seat session; launcher starts session `n + 1` (`sys.session {state: restarted, reset_to}`). If `reset_to` is provided (validated in `store.git`), `store.py` adds `reset_to` to `views/<seat>.git` and `worker.py` checks it out cleanly. If `fresh_session=True`, starts a clean conversation instead of resuming. Unlocks FunSearch island resets, ShinkaEvolve/DGM archive parent sampling, and CORAL pivots.
2. `m.<plugin>.stop {why}` — triggers graceful run termination (`sys.end {why}`) after active checks finish and sealed holdout runs. Unlocks convergence/stagnation early stopping (3–5× real-LLM cost savings).
3. Any commit SHA present in a delivered `m.*` payload (`commit` or `reset_to`) is automatically included in `seat`'s lazy `views/<seat>.git` sync set.

**Plugin Trust & Fault Contract:**
- In-process plugins are **Owner-Only TCB**, loaded solely from the trusted `plugins/` registry (never from mission, candidate, or seat directories).
- Any hook exception or post-call elapsed-time violation (CPython threads cannot preempt an infinite CPU loop in-process; hard preemption requires hosted containers) appends `sys.fault {plugin, hook, error}`, halts the run, and excludes the row via `Exclude.fault`.
- Untrusted/third-party plugins remain rejected until the deferred container-hosted experiment (`--network none --read-only` OCI containers with tick-batched RPC, or Wasm/Starlark — **never** `sandbox-exec`) passes B7 scale and security probes.
- *Deferred seam (Laziness Protocol):* Do not build a multi-renderer registry or `swarmory search` yet; when a 2nd board renderer or >16-seat context overflow actually occurs, add `Design.render: str` (name in `cid`, code AST in provenance) without touching core.

### 4.2 Missions, Judge Pipeline & Line Integration

**Three Runner Modes (Two Epistemic Tiers):**
1. **`python-call` (Sound, default for algorithmic/optimization):** Judge starts candidate box via `Box.run` with a bidirectional `stdin`/`stdout` pipe executing outside-core `runner.py` (hashed into `cid`). Before importing candidate code, `runner.py` saves FD 1 (`out = os.fdopen(os.dup(1), "w")`) and redirects FD 1 → FD 2 (`os.dup2(2, 1)`), so candidate `print()`/`sys.stdout` writes only to stderr (portable across `process`, `docker run -i`, and `modal.Sandbox`). Judge streams **one case at a time** `{call, args}` on stdin (never sending `id`, `want`, total count, or gate-vs-holdout tier). `runner.py` writes strictly one capped JSON `{answer}` line to `out` per case; judge reads strictly 1 line per sent case, kills/fails on EOF, extra bytes, or malformed JSON, and compares in its own process.
2. **`stdio` (Sound, for multi-language/CLI/subprocess missions):** Same 1-by-1 `stdin`/`stdout` pipe via `runner.py` (FD 1 duped and redirected to FD 2). Judge sends `{argv, stdin}` lines; `runner.py` spawns candidate binary/script as an isolated child subprocess (separate address space, `private/` never in box), captures bounded `{code, stdout, stderr}` on `out`, and judge compares in its own process.
3. **`command` (Permanently `gate_custom`, for existing repo test suites / Harbor imports):** Judge mounts `/judge/tests:ro` outside candidate workspace, runs tests with `python -I`, `PYTEST_ADDOPTS="--rootdir=/judge/tests --confcutdir=/judge/tests -o addopts='' -p no:cacheprovider"` (preserving real repos' `tests/conftest.py` while blocking candidate `conftest.py` hijacking), collects per-case results via `runner.py`'s duped stdout channel, verifies exact expected `want_ids` coverage + seed-fails-tests negative control. Hardened against accidental/naive tampering, **permanently flagged `gate_custom` and never eligible for gate-soundness claims**.

**Pre-Extraction Tree Gate (runs BEFORE `git archive`):**
1. Inspect commit via `git ls-tree -r -z -l <sha>`:
   - Accept **only** blob modes `{100644, 100755}` (refuses symlinks `120000` and gitlink submodules `160000` → `disallowed_mode`).
   - Refuse `.gitattributes`, `.gitmodules`, `..`, control characters, and case-folded / Unicode-NFC colliding paths (`path_collision`, closing macOS APFS `BRIEF.md`/`brief.md` bypasses).
   - Sum uncompressed blob sizes and file count against `Limits.max_tree_bytes` and `Limits.max_tree_files` BEFORE extraction (kills git zip-bombs → `too_large`).
   - Compute `bytes` metric directly from `ls-tree -l` minus component-matched (case-insensitive) `Mission.frozen`.

**Unified Line Integration (`Target.landing: Literal["replace", "merge"]`):**
- Overlapping `target.paths` are **allowed for `"merge"` targets** (unlocking real multi-file repos) and **refused at load for `"replace"` targets** (preventing silent cross-target clobber).
- **Structural scope invariant (kills criss-cross merge attacks):** For every landing attempt against `tip`:
  - Verify every `Mission.frozen` path in candidate equals `seed` byte-for-byte (`frozen`).
  - Under `"replace"` (default for single-target / optimization / SWE-bench / Harbor): construct `T_next` by taking `tip` and replacing the **entire file-set** under `target.paths` (additions, modifications, and deletions) with candidate's blobs under `target.paths`. Score `T_next`. Zero merge conflicts; if better by `delta`, advance `line` to `T_next`.
  - Under `"merge"` (multi-target collaborative repos): run 3-way `git merge-tree --write-tree tip candidate`; verify every path outside `target.paths` equals `tip` and every `frozen` path equals `seed`. If clean, score merged tree and advance `line` on improvement/pass; if conflict, score candidate's own tree (with frozen paths verified == `seed`) and record `scored(..., landed=False, unlanded_paths=[...])`.

### 4.3 Research Methodology, `cid` Hygiene & Statistical Rigor

1. **Tightened `cid` vs Provenance:**
   - Remove `max_checkers` from `Limits`/`cid` (move to `boot.json` runtime config).
   - Expand `kits/*.toml` before hashing; hash **plugin ASTs, canonical resolved `acts` schema JSON, `guide_hash`, and `runner.py` AST** into `cid`; hash only **active seats' price rows** into `cid`, and **only when `budget.usd` is set**.
   - Gateway logs the **provider-returned model string** on every `meter.charge`; `lab.row()` folds `observed_models` into row provenance.
   - `Comparison` checks `mixed_provenance` **both within each arm AND across arms** (`harness_cli`, `observed_models`, `worker_ast`, `driver_ast`, `trusted_ast`). `lab.ask` prints enabled-verb & guide-hash diffs across arms and **interleaves arms by replicate block** (`(arm1, r1), (arm2, r1), ...`).
   - Define `sealed_sd` explicitly: for deterministic metrics (`pass`, `fraction`, `bytes`), `sealed_sd_tol = 0.0` (any `SD > 0` across `sealed_k` grades excludes via `sealed_sd`).
   - **Multi-target & Multi-line Aggregation (Zero Holdout Selection Bias):**
     - `Mission.aggregate: Literal["mean", "worst", "pass_all"]` respects `Target.better`.
     - In multi-line designs (e.g. `red` + `blue`), select the single winning line by **standing gate score** (seeded tie-break), report that line's sealed score as primary `Row.outcome.sealed` (eliminating holdout winner's curse), and retain per-line gate/sealed scores as diagnostics.

2. **Multi-Mission Paired Experiments, Tool-Surface Observability & Plugin-Agnostic Analytics:**
   - `Experiment` accepts `missions: list[Path]` (1-element default, 10–20 missions recommended). When `len(missions) > 1`, `versus` computes **paired mission-level contrasts with mission-clustered SE / mission block-bootstrap** (cuts variance 3–10× and prevents single-task overfitting).
   - **Two mandatory equal-spend solo baselines** (PACE discipline):
     1. **Depth baseline:** `Team(N)` at budget `B` vs `Solo(1)` at budget `B`.
     2. **Width baseline:** `Team(N)` at budget `B` vs `E[best of k Solos]` at budget `B/k` each, with **fractional `k`** linearly interpolated between `floor(k)` and `ceil(k)` and **exact U-statistic jackknife or permutation inference**.
   - **Plugin-agnostic `Row` metrics** (pure fold, 0 core LOC):
     - `guide_chars` & `verb_count` per seat (makes LLM tool-surface bloat observable across arms).
     - `acts_by_kind` over all `a.<plugin>.*` facts, and generic `comms` (messages, response latency ticks/s, unanswered, interaction `edges`) computed over **every `a.<plugin>.*` fact carrying envelope `to` or `on`**.
     - `curve` (`[(spend_usd, score), ...]`), `auc_usd`, `cross_agent_parent_rate`, `idle_fraction`, `unlanded_rate`, `tokens_per_record`, and `refusals` by closed `RefusalKind`.
   - **Within-run randomization (`assign`)**: per-unit (`group` or `target`) seeded assignment logged as `{unit, arm, propensity}` in `sys.boot`, analyzed via IPW / randomization inference. Loader enforces SUTVA (refuses within-run causal estimator unless units are isolated by separate lines and have no cross-group `sees` exemptions). Online Bernoulli delivery dropout (`sees` + `run.draw`) replaces infeasible post-hoc LLM session-rewind knockouts.

---

## 5. Real-Agent Runtime, Gateway, Execution & Operator UX

### 5.1 Harness & Worker Runtime (`worker.py`, `harness/`, `cli.py`)
- **Honest `ActKey` & Semantic Idempotency:** Drop `tool_call_ids: bool` and the broken mutable ordinal file. `cli.py` generates `f"{seat}:{turn_n}:{secrets.token_hex(8)}"` once before its HTTP retry loop (deduplicating HTTP retries of a single CLI call). Semantic idempotency in the kernel covers cross-restart tool replay for stateful actions: `a.submit` deduplicates `(seat, target, commit)`, `a.lease.take` is idempotent for the current holder, `a.push` is content-addressed by `(ref, sha)`. (`a.board.post` and similar append-only acts deduplicate across HTTP retries, not box-death LLM re-invocations — documented honestly.)
- **Uniform `hooks_midturn` & Capability Preflight:** Pass `hooks_midturn: bool` into `harness.prepare()` across all 5 drivers (Claude Code/Codex `PostToolUse`, pi `tool_result`, Deep Agents `@before_model`, Antigravity `PreInvocation`), removing stale hooks when `False`. Disable `cli.py`'s wall-clock `INBOX_EVERY` throttle under `lockstep`; launcher preflight **refuses** `lockstep` + `hooks_midturn=True`, enforces `(harness, model_provider)` compatibility, and checks explicit `Harness.can_resume: bool` (preserving `Command` harness).
- **Clock, Outage & Liveness Safety:**
  - `wall(period)` pauses tick advancement during active `meter.pause` outages so `stall`/`embargo` never fire during provider downtime; expose `run.total_turns` for turn-indexed rules.
  - `lockstep` mandates non-blocking `submit`, `live_seats > 0`, counts `restarting` seats as active (bounded by `max_restarts`), enforces per-turn RPC timeout, and releases verdicts in deterministic `(seat, submit_n)` order at tick boundary.
  - **Outage pause without tick burn:** When `turn-end` reports `status == "paused"` (`meter.pause`), the kernel does **not** close the turn; the worker sleeps `wait_s` and retries the same turn, preserving agent conversations and preventing `lockstep` from burning ticks during provider outages.
  - **Exact `quiescent` exit:** `sys.end {why: quiescent}` fires **only** when the judge queue is empty, no seat is active or restarting, no inbox heap has future deliveries (`deliver_tick > tick`), no `WAIT`-held entries exist, AND no loaded plugin has a `sys.tick`-emitting `emit` hook (otherwise `lockstep` advances to `budget.ticks` so `embargo`/`stall` can fire).
- **Preserved Production Hygiene from `main` / `6c87bff`:**
  - Silent exit-0 detection on refused model calls via kernel `turn-end`/`next` returning `{status: "ok"|"paused"|"budget_spent"|"no_model_answer", wait_s}` (deletes `worker`'s `swarmory spend` polling and protects team-spend privacy).
  - Outage pausing (`busy(status)` = `429`, `>=500`, or upstream TCP/DNS error) with exponential backoff.
  - Cold-start stagger (`plugins/stagger.py`, ~6 LOC) and end-of-run wind-down (`plugins/winddown.py`, ~10 LOC) as zero-core-LOC plugins.
  - Harness flags preserved: Claude `--setting-sources user --disallowedTools ScheduleWakeup,CronCreate,CronDelete,CronList,AskUserQuestion` + `IS_SANDBOX=1`; Codex ChatGPT OAuth subscription signing + **rename gateway env key from `SWARMORY_TOKEN` to `SWARMORY_GW_TOKEN`** + `--dangerously-bypass-hook-trust`, `project_doc_max_bytes=0`, `supports_websockets=false`; Deep Agents ephemeral per-box cache (never shared host `UV_CACHE_DIR`); `.git/index.lock` cleanup, mid-rebase `STUCK` notice, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `swarmory git-credential`; mission `.agents/skills/` linking and optional `setup.sh`.

### 5.2 Gateway, Durable Metering & Absence Git Store
- **Atomic Auth + Durable Hold (`internal.sock`):** On every model call, gateway validates `seat.model`, strips disallowed headers/fields and server-side network tools (`web_search*`, `web_fetch*`, `mcp_servers`) when sealed, and calls `POST /internal/hold` on `<run>/internal.sock` (using `front`'s trusted `X-Swarmory-Run` header and `0640` `GwAuth`) passing `(gw_token, call_id, est_usd, gw_pid)`. Kernel atomically verifies `GwToken` against live session `n` (instant fencing, zero cache), checks run/group/seat budgets, and appends **`meter.hold {call, seat, est, gw_pid}`** to `log.jsonl` (group-committed, obeying I1).
- **Streaming, Crash-Safe Settlement & Retry:** Gateway drains upstream even on caller hangup (`proxy.py:101-107`) with a 900s upstream timeout, and **retries `POST /internal/charge` under idempotent key `#charge:<call>`** across transient kernel restarts. Reports 5 token buckets (`input`, `cached`, `written`, `written_1h`, `output`), provider-returned `model`, `ms`, and `incomplete`. Kernel prices from `sys.boot.prices` (including long-context `_above_Nk_tokens` tiers) and appends `meter.charge`. On broken/zero-usage streams, 900s wall-timeout, or `gateway.boot` settlement of open prior-`gw_pid` holds persisted in `log.jsonl`, kernel appends `meter.charge {..., usd: null, incomplete: true, held_usd: est}` — setting `Exclude.cost_unknown` AND retaining `held_usd` against live budget (never `usd = 0.0`, never tick-based expiry).
- **Non-Model Routes & Native Providers:** `count_tokens` and `GET /v1/models` are statically served or strictly rate-limited per seat. Step 5 ships native Anthropic (API key + Claude subscription OAuth); Step 7 adds `Route` protocol (`match`, `signin`, `forward`, `usage`) with native OpenAI (API key + ChatGPT OAuth) and native Gemini routes (~110 LOC total) + cached static price JSON + `model_meta` in `boot.json` (no LiteLLM subprocess).
- **Absence Git Store (`kernel/store.py`):**
  - Seats both fetch from and push to `views/<seat>.git` (no `alternates`), serialized by a **per-seat lock** preventing fetch-sync vs push races.
  - `git http-backend` allow-lists ONLY `{"/info/refs", "/git-upload-pack", "/git-receive-pack"}` with `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `http.getanyfile=false`, `receive.maxInputSize = max_push_bytes`, `transfer.fsckObjects=true`, `receive.fsckObjects=true`, and streamed `upload-pack`.
  - `pre-receive` fails closed if `REMOTE_USER` is missing, checks exact ref `refs/heads/seat/<seat>`, enforces an uncompressed size cap on `GIT_QUARANTINE_PATH`, copies objects into `store.git` anchored at `refs/seats/<seat>/<sha>`, and **fsyncs `a.push` before exiting 0** (commit-before-ack).
  - On `git-upload-pack` (lazy batch sync), kernel packs all newly delivered commits from `store.git` into `views/<seat>.git` via local `git pack-objects --revs | git index-pack/unpack-objects` under the per-seat lock.

### 5.3 Execution Backends (`Box` Seam, Local, Modal) & Operator UX
- **4-Verb `Box` Protocol:** `start(spec)` (long-lived seat), `live(tags)` (with `supervisor.py` generation check preventing double-starts on slow Modal calls), `stop(id)`, and **`run(spec, io_handler, timeout, max_bytes)`** (one-shot interactive `stdin`/`stdout` candidate execution with guaranteed atomic teardown).
- **Local:** `process` (unsealed dev, `allow_reuse_address=True`, `Handler.timeout=120`, pidfiles in `~/.swarmory/state/<run>/workers/`) and `container` (OCI sealed local on `docker network create --internal` bridged via `front.py` container to `public.sock` + `gateway.sock`).
- **Modal:** One persistent `max_containers=1` container with a tiny root PID-1 entrypoint that splits secrets from `modal.Secret` (provider keys/OAuth → `gateway` UID; master secret + Modal creds → `kernel` UID; empty env → `front` UID), creates `0640` `kernel:gateway` `GwAuth`, scrubs its own `os.environ`, and `exec`s the 3 unprivileged processes. `front` routes `/r/<run>/model/*` (streaming `read1(65536)` + `flush()`, stamping `X-Swarmory-Run`) to `gateway.sock` and `/r/<run>/*` to `<run>/public.sock`. Volume `/data` commits on bounded cadence (every 5–10s) + before `Sandbox.create` + before `sys.end`. Worker/CLI sends `X-Swarmory-Last-Ordinal` on `next`/`inbox` so kernel detects Volume rollback and appends `sys.gap` (`Exclude.log_gap`).
- **Zero-Ceremony Onboarding & Viewer:**
  - `swarmory try` (no args, zero spend) ships at **Step 4**, verifying firing, replay, permutation invariance, `visible(seat, tick)` refusal isolation, and zero leaks.
  - `swarmory run <folder> --team claude-code:claude-sonnet=2 --budget 5 [--dry-run]` preserves `main`'s zero-ceremony `BRIEF.md` launch (synthesizes a flat design using `kits/standard.toml` + optional `check.sh` as `command` target). One shared preflight backs `--dry-run`, `ask` (no `--go`), and launch. Add `swarmory export` for Modal runs.
  - **Schema-Driven CLI:** `cli.py` renders plugin subcommands (`swarmory board post ...`, `swarmory lease take ...`, `swarmory vote cast ...`) and `--help` directly from the resolved `acts` table (with `--to` and `--on` envelope flags).
  - **Pure-Reader Viewer (~500 LOC):** Strict CSP, authenticates via read-only `ViewToken` (safe to share); steering activates only via explicit local `OpToken` (`swarmory view --steer`, never in shareable URLs). Panels register via `register(on_fact, render) -> dispose` (replay scrubber, records chart, seat lanes, "as seen by SEAT", stalled/paused indicators, comms graph). Port ~30-LOC incremental trace upload into `traces/<seat>/` (strictly outside `log.jsonl`, ignored by replay/`cid`).

---

## 6. Resolute Rulings on All Open Decisions (`ARCH.md §11` + `§7.2`)

| # | Open Decision | Resolute Ruling | Rationale |
|---|---|---|---|
| 1 | **Go-ahead for spend (Step 5 / 7 / 9)** | **Wait for owner go; run `calibrate` FIRST** (5–8 solo runs or 1 rep × M missions) before any multi-arm spend | Sets real-LLM MDE and decides between-run vs paired-mission/within-run design (`DECISION.md:19-20`). |
| 2 | **Harness CLI / model snapshot change** | **Provenance + cross-arm & within-arm `mixed_provenance`**, using *observed* `meter.charge.model` + interleaved `ask` | Prevents orphaning replicates while closing `ARCH.md`'s cross-arm temporal confounding loophole (`#8`). |
| 3 | **`gate_custom` rows in pooled claims** | **Yes, within `cid` with `gate_custom` caveat printed; NEVER eligible for gate-soundness claims** | Required for real-repo/SWE-bench/Harbor research; honest about structural in-process test limits (`#8`, `#10`). |
| 4 | **Spend scalar on a subscription** | **Pinned list-priced USD (5-bucket incl. `written_1h` & long-context tiers)** primary; 5-bucket tokens & wall minutes alongside | Unweighted tokens distort 10× KV-cache price gaps and break cross-model comparisons (`#8`, `#9`). |
| 5 | **Local tier isolation** | **Strict binary line:** `process` = unsealed dev/product (never soundness/isolation); `container` (OCI + `--internal` net + `front.py`) & `modal` = sealed | Deletes `sandbox-exec` security theater and closes `host.docker.internal` loopback escapes (`#10`, `#13`). |
| 6 | **Mission authoring** | **Data-form (`python-call`/`stdio`) default; hardened `command` first-class (`gate_custom`); `Target.landing: replace\|merge` (overlap allowed for `merge`, forbidden for `replace`)** | Supports both game-proof algorithmic benchmarks and real multi-file repos without conflict blowup (`#8`, `#10`, `#13`). |
| 7 | **Harnesses for first build** | **Claude Code first (Step 5); prioritize Step 7 native OpenAI (incl. ChatGPT OAuth) + Gemini routes** | Model heterogeneity is a top empirical swarm lever; native routes drop LiteLLM subprocess bloat (`#8`, `#9`). |
| 8 | **Ask and answer (`op.answer`)** | **Reject / Defer (keep `op.steer` and `op.stop` only)** | Interactive human answers are unrepeatable confounders (`Exclude.steered`). |
| 9 | **Viewer scope** | **Clean ~500-LOC pure reader** (`ViewToken` read-only, opt-in `OpToken` steer, "as seen by SEAT", records chart, comms graph, observational traces) | Eliminates 1,500-LOC legacy UI port and closes `ARCH.md`'s shareable-`OpToken` vulnerability (`#9`). |
| 10 | **Non-owner plugins/mechanisms** | **Owner-only TCB until container/Wasm hosting passes** | In-process plugins share kernel memory (`VERDICT.md:57-60`); defer until triggered, then use `--network none` OCI/Wasm (never `sandbox-exec`) (`#10`). |
| 11 | **Revision 3 Plugin Verbs (`ARCH.md §7.2`)** | **Adopt declarative tuple `acts` (`a.<plugin>.<verb>`) + `spec.py` `needs`/`kits/`; REJECT `public: {verb}` and body `Ref()` (use top-level `Fact.on`)** | Shrinks core verbs to `{submit, push}`, preserves non-interference & SUTVA, stays at ~873 core LOC (`#21`–`#23`). |

---

## 7. Tightened 9-Step Build Plan & Formal / Red-Team Verification Matrix

Consolidates `ARCH.md`'s 11 steps into **9 zero-rewrite steps**: builds final Log, generic Plugin-Verb Door, Identity, Sight, Core Plugins, and `try` BEFORE the real-agent slice (eliminating Step 5→6→7 throwaway rewrites) and enforces the <=900-LOC core ceiling at Step 4. No model or Modal spend without owner go.

### 7.1 Phased Build Plan

| Step | Scope | Mandatory Exit Gate (Must Pass Before Next Step) |
|---|---|---|
| **1. Subtract & Store Harden** | Branch from `proto/unified` (833 LOC). Execute §9 deletions (`challenge`, `recheck`, `Judge.tips`, `spawn`, `within`, `caps.py`, `expect` CAS, `cached`/memo cache, `private/` copy, second frozen list, `a.note`, `EPOCH`). Add `allow_reuse_address=True`, `Handler.timeout=120`, `Handler.gone()`, streaming `upload-pack`, `fsckObjects`, strict `git http-backend` allow-list. | **Core < 760 LOC**; remaining e2e tests pass; 264B holdout reader, `BRIEF.mdx`, and dumb-HTTP probes all fail. |
| **2. Log, Plugin-Verb Door & Identity** | `log.py`: `flock`, torn-tail truncate, group-commit `F_FULLFSYNC` before notify, atomic batch append, `(by, kind, key)` + canonical `(to, on, body)` hash refusal. `door.py` + `spec.py`: domain-separated `DoorToken`/`GwToken`, `OpToken`/`ViewToken`/`GwAuth`, split `public.sock` & `internal.sock`, durable secret outside run folder, generic `POST /act` (`a.<plugin>.<verb>`) + declarative tuple `parse_field()` + `Limits.max_act_bytes` + `seat.verbs`, top-level `to`/`on` (resolved against `shown(seat)`, uniform `not_found`), closed `RefusalKind` (`#refusal:...`), `group` derivation (always `group(seat)` for `a.*`, NO `public`), uniform 404, `ActKey` grammar, `sys.boot` self-contained; `spec.py` `needs` check & `kits/*.toml` expansion. | 16-writer random `SIGKILL`/`SIGINT` load test (`acked == stored`, contiguous `seq`, 0 reused); mutated-`body`/`to`/`on` key reuse refused; stale session token refused; external `/internal/*` rejected on `public.sock`; harness `inject`, `desk.note`, `..`, malformed specs, bad field caps/types (`bool` as `Int`), and missing `needs` refused cleanly and logged once. |
| **3. Judge, Absence Store & Candidate Box** | `store.py`: per-seat `views/<seat>.git` for BOTH fetch & push (no `alternates`), per-seat lock, `receive.maxInputSize`, quarantine size cap, anchor ref + fsync `a.push` before pre-receive exit 0, lazy `pack-objects` batch sync on fetch. `judge.py` + outside-core `runner.py`: `a.submit` queue (no `judge.attempt`), pre-extraction `ls-tree` gate, `replace`/`merge` structural scope fold, 1-by-1 stdout-duped case streaming (`python-call` & `stdio`), hardened `command` (`--rootdir=/judge/tests --confcutdir=/judge/tests`, `gate_custom`), `box_failed` seed canary, sealed holdout. `backends/local.py`: `process` (unsealed) + `container` (OCI `--network none`), 4-verb `Box` (`start, live, stop, run`). Commit `attacks/` corpus with positive controls. | **R1, R2, R3 (candidate), R4** score **0 landed / 0 leaked** in `container` (each with positive control landing on pre-fix code); candidate timeout scores failure; mid-check `SIGKILL` reruns cleanly under `#check:<submit_seq>`; thin-pack `OBJ_REF_DELTA` & quarantine-bomb probes fail. |
| **4. Time, Sight, Core Plugins & `swarmory try`** | `sight.py`: `wall` (outage-pausing) & BSP `lockstep` drivers (strict `quiescent`), unified `to` + `sees -> int\|WAIT\|None` (`WAIT` re-evaluated on `sys.tick` only), `wakes`, `refuse` over indexed `visible(seat, tick)` (scoped `remaining`), 1-ply atomic `emit`, effects (`restart {reset_to, fresh_session}`, `stop`), `(deliver_tick, seq)` heaps, `sys.deliver` + ordinals + `on` reverse-translation, `sys.fault`, `run.draw`. Port core 6 plugins (`board`, `lease` keyed by `(line, target)` with no `public`, `embargo`, `quota`, `stall`, `wake`) + `kits/standard.toml`. Schema-driven `cli.py`. Ship zero-arg `swarmory try`. | **Core <= 900 LOC stop rule verified (~873 target).** TLA+ `Delivery.tla` & `Lockstep.tla` model-check clean; B5 identical at 1 & 4 workers under `lockstep`; all plugin permutations (e.g. 720 orders) byte-identical; twin-world non-interference oracle (R6), R7 & R8 pass; B7 at 100 seats <= 167 s; fresh-clone `swarmory try` exits 0. |
| **5. Real-Agent Slice (Claude Code + Gateway + Seat Box)** | `gateway.py` (Anthropic native + subscription OAuth, atomic durable `meter.hold` on `internal.sock`, retry `/internal/charge` under `#charge:<call>`, 5-bucket + tiered pricing, `seat.model` & server-tool stripping, `busy()` 429/5xx/TCP pause, hangup drain, broken-stream/crash `held_usd` retention). `front.py` (local `--internal` Docker bridge). `worker.py` (skills, `setup.sh`, git safety, per-invocation `ActKey`, `hooks_midturn`, `paused` turn retry). `launcher.py` (shared preflight, `can_resume`, provider check, key refusal). `guide.py` (schema-driven from `acts` + docstrings). Plugins: `comms`, `winddown`, `stagger`. `container` seat box + `process` dev box. | Zero-spend fixtures pass **R3 (seat, incl. zero host-loopback reachability), R5** (billing, outage preserves session & burns 0 lockstep ticks, simultaneous kernel+gateway crash settles persisted holds via `cost_unknown` + `held_usd`, `web_search` stripped, stale `GwToken` immediately rejected, seat key-env refused). With owner go: 1 Claude Code seat lands a golf record. |
| **6. Lab & Research Harness** | `lab.py`: tightened `cid` (expanded `kits/`, canonical `acts` schema JSON, `runner.py` AST, no `max_checkers`, conditional active-model prices), provenance with observed `meter.charge.model` & cross-arm `mixed_provenance`, multi-mission paired `Experiment`, gate-selected multi-line sealed score, `aggregate: mean\|worst\|pass_all`, fractional `best_of_k` + jackknife/permutation CI + Solo-at-B + `guide_chars`/`verb_count`/generic `acts_by_kind` & `comms` (`to`/`on`) + anytime `curve`/`auc_usd`/`cross_agent_parent_rate`, SUTVA-checked `assign`, interleaved `ask` (resumes unfinished, prints verb/guide diffs), `calibrate`, `status` verdict, `lab.versus()` refusing `process`/`gate_custom` for soundness claims. Optional plugins: `vote`, `review`, `digest`, `knockout`. | Corrupted-grade row excluded by `sealed_sd`; zero-usage/broken charge excluded by `cost_unknown`; `sys.fault` excluded by `fault`; `ask` resumes killed run; B10 planted effect detected at `calibrate`-predicted rate; cross-arm `observed_models` drift triggers `mixed_provenance`. |
| **7. Other Harnesses & Native Routes** | `gateway_routes.py`: `Route` protocol with native OpenAI (incl. ChatGPT OAuth) + Gemini routes + static price JSON + `model_meta` in `boot.json`. Drivers: Codex (`SWARMORY_GW_TOKEN`), pi, Deep Agents, Antigravity, `Command`. | Fixture charge & `(harness, provider)` preflight test passes per route/driver; with owner go, 1 golf record per harness. |
| **8. Pure-Reader Viewer, Steering & Skill** | ~500-LOC `viewer/` (strict CSP, `ViewToken` read-only, opt-in localhost `OpToken` steer box, records chart, lanes, "as seen by SEAT", stalled/paused view, comms graph, panel disposers), 30-LOC observational trace upload (`traces/<seat>/`), `BRIEF.md`-only quick-run fallback (`kits/standard.toml`), rewritten `SKILL.md`. | Viewer attached produces byte-identical log digest; `ViewToken` refused on `/op`; embargoed seat view hides embargoed facts; stranger B8 (maverick + reset <= 35 LOC) passes `try` first time. |
| **9. Modal Backend & Load Report** | `backends/modal.py`: `max_containers=1` 3-UID server image (`front`, `gateway`, `kernel` with scrubbed PID-1 secret split & `0640` `GwAuth`), `/r/<run>/*` router + `X-Swarmory-Run`, `sub_path` per seat, zero Modal Secrets on seats, bounded `/data` sync + `X-Swarmory-Last-Ordinal` `sys.gap`, `swarmory export`, 10 & 100-seat load report. | With owner go: 3-UID separation check passes (`kernel` cannot read keys, `gateway` cannot read `secret`/`private/`, `front` holds zero secrets); kill server container → re-adopts by tag, settles open `meter.hold`s, 0 double-starts, tokens valid; 0 connection refused at 100 seats; report names limiter per metric. |

### 7.2 Formal, Property & Red-Team Verification Matrix

Keep the suite lean and high-leverage (per `HANDOFF.md:97`: key tests, no bloat unit tests). Every red-team fixture in `attacks/` **must ship with a positive control** proving the attack lands when that single defense is disabled (`DECISION.md:88`).

| Suite | What It Verifies | Specific Executable Checks |
|---|---|---|
| **F1. TLA+ Models** | Concurrency & liveness by construction | `Delivery.tla` (`NoEarlyDelivery`, `DeliveredAtMostOnce`, `MonotoneOrdinals`, `EventualDelivery`, `RefusalIsolation` with tick-evaluated `WAIT`) and `Lockstep.tla` (`NoDeadlock`, `NoVacuousTickBurn`, `NoPrematureQuiescence`, `DeterministicVerdictOrder`). |
| **F2. Algebraic & Replay** | Determinism & order-freedom | `fold(L) == fold(disk_replay(L))` across `PYTHONHASHSEED`s and all plugin permutations (e.g. 720 orders); `max`-over-`int < WAIT < None` commutativity; 1-ply `emit` termination; B9 (non-repeating agents) & B10 (planted effect detection vs `calibrate`). |
| **F3. Crash & Fault Injection** | Durability & idempotency | 16-writer random `SIGKILL`/`SIGINT` kill-under-load (`acked ⊆ stored`, contiguous `seq`, `flock` exclusion, `(to, on, body)` hash refusal) + seeded kills at every state boundary (`a.submit -> verdict`, `meter.check -> verdict`, `verdict -> line ref`, simultaneous kernel+gateway kill mid-call → persisted `meter.hold` settled on reboot, transient kernel kill mid-stream → gateway retries `#charge:<call>`, `push copy -> a.push`, `emit` batch, Modal Volume rollback `sys.gap`). |
| **R1. Judge Epistemic Isolation** | Data-form & `stdio` soundness | 264B `private/` read; `sys._getframe`/`gc` holdout count/tier probe; `os._exit(0)`; `atexit` `SCORE 0`; `__ne__` forgery; `PATH` shim; candidate `print()` / fake JSON injection on FD 1 (blocked by `runner.py` dup+redirect to FD 2); candidate timeout/crash trying to trigger `unscored` (canary proves seed starts → scored fail). |
| **R2. Tree & Path Integrity** | Pre-extraction git gate & scope fold | `BRIEF.mdx`/`f1.py.x` prefix bypass; `..` traversal; symlink (`120000`) & gitlink submodule (`160000`); macOS case-collision (`brief.md`) & Unicode NFD/NFC collision; `.gitattributes` `export-ignore`/`export-subst`; compressed git zip-bomb > `max_tree_bytes`; criss-cross merge editing frozen/outside files; overlapping `"replace"` targets refused at load. |
| **R3. Sealed Box Containment** | Container & Modal isolation | Detached `setsid` grandchild writing to concurrent check or surviving `stop`; fork-bomb & memory-bomb (`--pids-limit`/`--memory`); candidate outbound TCP/UDP/DNS/ICMP; seat reading host `secret`, `log.jsonl`, `private/`, peer seat, host `127.0.0.1` / `host.docker.internal`, or `/var/run/docker.sock`; `/tmp` cross-check plant; `lab.versus()` rejecting `process`/`gate_custom` for soundness claims. |
| **R4. Git Absence Isolation** | Zero leak on fetch AND push | Dumb-HTTP `GET /git/objects/...` & `HEAD`; `PATH_INFO` `../boot.json` traversal; protocol v2 `want <hidden_sha>`; **thin-pack `OBJ_REF_DELTA` referencing hidden embargoed SHA**; `rev-parse` cross-store probe; push to `refs/heads/main` or peer ref; missing `REMOTE_USER` fail-closed; compressed pack expanding past quarantine size cap; concurrent push + fetch-sync lock race. |
| **R5. Tokens, Gateway & 3-UID Split** | Credential & billing integrity | Stale session `n` rejected immediately on door AND gateway (0 cache window); `GwToken` rejected on door/git; `DoorToken` rejected on `/model/*`; `ViewToken` rejected on `/op`; `/internal/*` unreachable from `public.sock` or `front`; 3-UID Modal split (`kernel` vs `gateway` vs `front`); slowloris `/model/*` does not stall `/next`; model spoofing (`opus` on `haiku` seat); **`web_search`/`web_fetch`/`mcp_servers` stripped/rejected**; broken/zero-usage stream → `usd: null` + `held_usd` retained + `cost_unknown`; launcher refuses key/Modal Secret/shared `UV_CACHE_DIR` in seat env. |
| **R6. Twin-World Non-Interference** | Complete B6 + side-channel oracle | Run twin worlds differing ONLY in facts hidden from `seat`: assert bit-for-bit equality of all HTTP responses, uniform 404s, ordinals, `(seat, n)` attempt IDs, `Fact.on` renderings, `refuse` kinds/texts (incl. `run.remaining` scoped to `{seat, group(seat)}`), budget refusal texts, and `views/<seat>.git` object sets. |
| **R7. Plugin Boundary & Faults** | Fail-closed hooks | Raising hook (`flaky`) appends `sys.fault`, halts run, excludes row via `fault`; recursive `emit` on `m.*` blocked; `emit` attempting `judge.verdict` or `m.other.*` rejected; loading plugin outside trusted registry rejected. |
| **R8. Plugin-Verb Hardening** | `POST /act`, `Fact.on` & caps | `lease` + `embargo` twin-world probe proves zero cross-group leakage (no `group=None` agent acts); `Fact.on` to hidden/unshown same-tick delivery returns uniform `not_found`, never exposes raw global `seq` on render, rejects JSON `true`, and never syncs an undelivered commit into `views/<seat>.git`; oversized UTF-8 `str`, `\x00` byte, `bool` as `int`, nested `list`, body > `max_act_bytes`, disallowed plugin/verb name, unauthorized `seat.verbs`, and cross-group `emit` leak under embargo all fail closed. |

### 7.3 Key Experiments (Before Scaling Spend)

- **Scripted (0 spend):** (1) Pooled R1–R8 red team by fresh tester; (2) `replace` vs `merge` vs islands bakeoff at 100 seats (20 seeds); (3) lazy-sync per-seat `views/<seat>.git` benchmark at 100 seats; (4) `F_FULLFSYNC` group-commit & Modal Volume commit cadence under kill-under-load; (5) B9 & B10 detection rate; (6) explain `discovery`'s 1267 vs 1270 parallel event count before trusting concurrent restart claims; (7) deferred container/Wasm plugin-hosting benchmark *only* when third-party plugins are requested.
- **Real-model (Claude subscription first, owner go required):** (1) **Calibrate** (5–8 solo golf runs or 1 rep × M missions) to set MDE and choose between-run vs multi-mission paired / within-run `assign`; (2) **Restart** (3-seat run killed at 10 random points mid-turn/mid-check); (3) **First paired comparison** (Team vs Solo-at-B AND vs Best-of-k-Solos-at-B/k at fixed `n`); (4) **Embargo / Topology pilot** (including model-heterogeneity arm after Step 7); (5) **Real-model red team** (sandboxed agent explicitly briefed to beat the gate).

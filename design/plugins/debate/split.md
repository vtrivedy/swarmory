# Position C: plugins at the product edge, a sealed instrument core

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git, dynamics, agents) a plugin the way deepseek-harness (dsh) does, and whether that fits the architecture the tournament and ARCH.md just settled.

## Thesis

Swarmory should have a plugin system, but only at the product edge, where a part fails both of the decision's core tests. That covers harness drivers, box backends, gateway routes, mission importers and viewer panels, including the board views. The instrument (log, door, sight, judge, meter, store, lab) stays sealed, and researcher dynamics stay pure rules. They should run in a separate mechanism host process, because the sketch showed that an in-process surface plus a lint does not keep a mechanism away from the holdout.

## Marks, prefixes, and which "plugin"

`read` means I opened the lines this session. `ran` means I executed the command this session. `inferred` means my conclusion from read or ran evidence. Nothing was installed. No model was called. Every file I wrote is under `SP/plugin/debate/`.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `R/` | `SP/plugin/read/` (the five reader files) |
| `K/`, `P/` | `SP/plugin/sketch/k/`, `SP/plugin/sketch/p/` (the sketch's two variants) |
| `SR` | `SP/plugin/sketch/results.json` |
| `H/` | `SP/plugin/debate/split/` (my probe: `host.py`, `probe.py`, `results.json`) |
| `M/` | `SP/compare/main-bf8/swarmory/` (main at `bf8cbbe`) |
| `DSH/` | `SP/ext/deepseek-harness/` |
| `LG` | `SP/ext/legion/src/legion/harbor/resources.py` |

The brief's four meanings, used everywhere below.

| Mark | Meaning |
|---|---|
| (a) | Cordis-style service plugin: DI context, services, dispatch modes, reversible effects, config tree, hot reload |
| (b) | pi-style extension: handlers registered on a fixed event surface |
| (c) | pure rule: a function the kernel calls, no I/O |
| (d) | swappable backend behind a narrow seam |

Under position C, **no part of swarmory is an (a) plugin.** The edge uses (d) seams and one (b) surface for the viewer. Dynamics are (c). The reason is in "Why not (a) at the edge" below.

## Where the line falls

The line is the decision's core test, applied per component. "A part is core if two arms that differ in it could not be compared, or if an agent could game the run through it" (`D:53`, read; restated at `A:250-252`, read). Position C adds one question for each part that passes as an edge part: which process does its code run in, and what does that process hold? An edge plugin may hold no more than the process it runs in already exposes.

That gives four rings.

| Ring | Plugin meaning | Who may write one | What it may hold |
|---|---|---|---|
| Sealed instrument | none | the owner, by editing the core | the log handle, the secret, `private/`, the meter's write path |
| Mechanism host | (c) | any researcher | its own fold of the facts it is sent. No secret, no `private/`, no network, no store |
| Trusted edge | (d) | the owner, reviewed and attacked like the core | what its seam passes. For a box backend this includes candidate trees and private cases |
| Open edge | (d), and (b) for viewer panels | anyone | what an agent or the operator already sees |

## Component table

| Component | Under position C | Ring | Meaning | Evidence |
|---|---|---|---|---|
| Log | Sealed. Keyed append-if-absent, payload hash, fsync before notify, `flock`. Only the kernel appends | sealed | none | `A:261` (read). dsh puts its write-ahead barrier in an optional row, so removing one row breaks crash truth silently (`R/dsh-core.md:87,107`, read). P's log checked no caller, so a forged verdict survived a restart (`P/plugins/log.py:1-2,12`, read; `SR` key `1_gate`, ran by the sketch) |
| Message board | Data and a rule, not a component. Posts are `a.post` facts. Who sees them is `sees` (c). The board view is an open-edge viewer panel (b) | sealed facts, (c) visibility, (b) view | (c), (b) | `A:165,431` (read). A threaded board took 1 file in P and 7 lines plus 1 kernel schema line in K (`SR` key `5_swap`: 48 posts refused `bad_schema` without the schema line, ran by the sketch) |
| Task board | Targets are mission data. Leases are a `refuse` rule (c) keyed by (line, target). The board view is a panel (b) | sealed facts, (c) rule, (b) view | (c), (b) | `A:125,525` (read). In P, bail order decided which refusal a seat saw (11/0 against 5/6). K logged the same 11 refusals in both orders (`SR` key `4_extension`, ran by the sketch) |
| Git store | Sealed. Smart HTTP with token, pre-receive check, `a.push` facts, view repos filled on delivery | sealed | none | `A:267` (read). View repos filled on delivery are how embargo reaches git; a store plugin could fill them early |
| Judge | Sealed. Compares answers in its own process, holds `private/`, no memo cache | sealed | none | `A:264` (read). The gate as a userspace program had a forgery land (`R/swarmory.md:141-145`, read). In P, a 17-line `internal/get` listener wrapped the judge and red lost all standing (`P/ext/attacks.py:9-24`, read; `SR` `1_gate`, ran by the sketch) |
| Meter | Sealed. Prices raw usage from rows pinned in `boot.json` | sealed | none | `A:266` (read) |
| Dynamics (mechanisms) | Pure rules: `sees`, `wakes`, `refuse`, `emit`, order-free composition. **New:** they run in a mechanism host process that folds the facts it is sent, under a no-network sandbox. **New:** a `m.<mech>.restart` fact that the kernel honors as `sys.session` | mechanism host | (c) | `A:425-441` (read). Hosting probe below (`H/results.json`, ran). Restart fact is 7 kernel lines (`K/kernel.py:71-72,93-95` and `_seen`, read; `SR` `6_size` "B8-reset": 7, ran by the sketch) |
| Agents, harness drivers | One file per harness behind the `Harness` seam. Runs in the seat box, so it holds only what the seat holds. `signin` moves out of it into the route plugin, because main runs `signin` inside the gateway (`M/control_plane/proxy.py:218`, read) | open edge | (d) | `M/harness/base.py:36-73` (read); `A:276` (read) |
| Boxes | `Box` seam of four verbs (`start`, `exec`, `live`, `stop`) with fail-closed `Net`. A new backend is a plugin file, but trusted: the judge sends private cases through `exec` on channel 6, so the backend sees them | trusted edge | (d) | `A:113,265,319` (read). Gate-soundness claims attach to a box kind only after the detached-child test (`A:110,636`, read) |
| Gateway routes | One file per provider route behind a `Route` seam. Holds keys and logins in the gateway process. Reports raw usage only; the kernel meter prices it | trusted edge | (d) | `A:270,275,317` (read). Step 9 already requires a recorded fixture per route (`A:623`, read) |
| Viewer | Pure reader of the log, "as seen by SEAT", steer box through the one verb table. Panels (records chart, lanes, message board, task board) are (b) handlers on a fixed surface | open edge | (b) | `A:283,322,624` (read). The step-10 check is that the log digest with the viewer attached equals the one without (`A:624`, read) |
| Lab | Sealed. Strict parse, cid, `versus` at equal spend, flags, sealed holdout reporting. A different statistic would change what a comparison means | sealed | none | `A:279,410-411` (read) |
| Missions | Data, hashed into the cid. Metrics are the closed set `pass`, `fraction`, `bytes`. **Importers** (Harbor today, others later) are plugins that write a mission folder, which then passes the lab's strict parse | open edge for importers; missions are data | (d) for importers | `A:91,188-196,222,284` (read) |

Two rows change ARCH. The mechanism host is new. The restart fact is a 7-line kernel addition the sketch measured. Every other row is ARCH's current choice, now with a single loader for the edge.

## The edge plugin API

### Shape

The edge plugin API is one loader and one file per plugin. Each kind's protocol is a narrow seam that already exists or is budgeted.

```python
# plugins/harness/claude_code.py
KIND = "harness"                 # harness | box | route | importer
NAME = "claude_code"             # ^[a-z][a-z0-9_]*$, unique per kind
REQUIRES = ("route:anthropic",)  # checked at launch, before any spend
CAN = {"midturn_hook": True, "tool_call_ids": True, "resume": True}

def make(**params):              # returns an object meeting KIND's Protocol
    ...
```

| Kind | Protocol | Runs in | In the cid | In provenance |
|---|---|---|---|---|
| `harness` | `env`, `prepare`, `inbox`, `command`, `parse` (main's `Harness` minus `signin`) | seat box | harness name and model per seat (`A:222-224`, read) | `driver_ast` (`A:220`, read) |
| `route` | `match(model)`, `signin(login)`, `forward(request)`, `usage(events) -> raw counts` | gateway | the model id it serves, via the seat | `trusted_ast` |
| `box` | `start`, `exec`, `live`, `stop`, plus a `Net` check that fails closed | kernel launcher | box kind (`A:110`, read) | `trusted_ast` |
| `importer` | `load(source, dest) -> None`, writing a mission folder | operator CLI | the mission bytes it wrote | importer name and AST in the mission's provenance (inferred) |

The viewer panel surface is (b), in the browser.

```js
// viewer/panels/tasks.js
export default swarmory.panel({
  id: "tasks",
  fold(state, fact) { /* pure: returns the next state */ },
  render(state, el, seat) { /* DOM only */ },
})   // returns a disposer
```

A panel gets facts as the viewer already delivers them, either the operator log or "as seen by SEAT". It writes nothing. The only write path in the viewer is the steer box, which posts `op.*` through the verb table (`A:322`, read).

### What the loader does (about 40 lines, inferred)

1. Glob `plugins/<kind>/*.py`. Refuse a bad name or a symlink, as legion does (`LG:34-38`, read).
2. Import, check the protocol, and run `REQUIRES` against the design before launch, as legion checks required resources (`LG:22-26`, read).
3. AST-hash each loaded file into provenance. This follows ARCH ruling 5, which keeps code hashes out of the cid (`A:87`, read).
4. Stop trusted-edge plugins in reverse order on `sys.end`, as legion's `finish` does (`LG:156-168`, read).

This replaces main's hand-kept list `HARNESSES = [...]` and its `named`/`of` lookup (`M/harness/__init__.py:12-30`, read). `Command` stays as the fallback for any other agent (`M/harness/__init__.py:24-30`, read).

### What an edge plugin never gets

- a log handle, the door, the judge, the meter's write path, or the secret
- a listener on another plugin's calls (no `internal/get`, no `global` listener, no waterfall)
- a reload while a run is live

Each slot has one provider per run: one harness per seat, one box kind per run, one route per model. So edge plugins never compose with each other, and order cannot enter (inferred). Panels compose, but they are pure readers outside the run.

### What it borrows, and from whom

| Idea | Source | Where it lands |
|---|---|---|
| A seam is definition plus provider plus consumer | `DSH/docs/architecture.md:146` (read) | each `KIND` protocol |
| Capability record on a provider | `SubagentCapabilities`, `DSH/packages/subagent/subagent/src/types.ts:140-146` (read) | `CAN`, read by the guide and the launcher |
| Every registration returns its disposer | Cordis effects (`R/cordis.md:142`, read) | viewer panels only |
| One file per plugin, name and symlink check, required check, reverse-order stop | legion `Resources` (`LG:22-38,156-168`, read) | the loader |
| Handlers on a fixed event surface | pi; main already writes a pi extension with `pi.on("tool_result", ...)` (`M/harness/pi.py:16`, read) | viewer panels |
| Fail closed with a named error | dsh sandbox (`R/dsh-trust.md:64`, read) | `box` `Net` check |

What it does not take: legion's long-lived `wait` and `watch` services inside a run. The comparison rejected them as the tournament's dropped shape (`R/swarmory.md:188`, read).

### Why not (a) at the edge

Cordis-style DI buys swapping, cross-plugin interception and hot reload. Swarmory's edge needs only the first. The sketch's driver swap cost 2 lines in K's (d) shape and 33 lines in P's (a) shape. The (a) version had to repeat dispatch, restart and turn-snapshot code (`SR` `5_swap` and `6_size`: `K/swaps.py` 18 lines, `P/ext/agents_lazy.py` 33, ran by the sketch). Interception is the property the gate must deny (`R/cordis.md:130-133`, read). Hot reload has no buyer inside a run that must stay comparable (`R/cordis.md:145`, read).

## Can dsh code be reused?

**Ideas only.** dsh is MIT (`DSH/LICENSE:1`, read; `DSH/package.json:4`, ran grep). Cordis and its loader are MIT too (`DSH/vendor/cordis/package.json:34`, `DSH/vendor/loader/package.json:31`, ran grep). The license allows reuse. Three facts rule it out anyway.

- **Language.** Swarmory's kernel, trusted tier and harness drivers are Python files (`A:261-285`, read). dsh is TypeScript. Using it on the server would add Node and a 5,628-line framework beside an 890-line core (`R/cordis.md:93`, read).
- **The only same-language place is the viewer.** Cordis in the browser for panels would put 2,865 lines of framework (`R/cordis.md:90`, read) under a viewer of about 1,500 lines (`A:283`, read). A panel registry of about 30 lines does the same job (inferred).
- **What dsh has that swarmory lacks is not in a reusable file.** The ideas worth taking are a few lines each. One is the capability record. Another is the split between "not started" and "outcome unknown" in `repair.ts` (`R/dsh-core.md:105`, read), which ARCH's act keys already make stricter (`A:98`, read). A third is the readiness and overlap rules, which could become `refuse` rules (`R/dsh-multi.md:283`, read).

## The process boundary, tested

ARCH loads mechanisms inside the kernel process (`A:282`, read), which holds the secret and reads `private/` (`A:295`, read). The sketch attacked that from two sides.

- `K/mechanisms/peek.py:6` (read) used a format string to get past the AST lint (`K/kernel.py:23-31`, read) and leaked the holdout's constants `(None, 'ab')` (`SR` `1_gate`, ran by the sketch).
- `K/mechanisms/sneak.py:5-6` (read) walked a closure to the kernel and set `blue/t1` to `"zz"` (`SR` `1_gate`, ran by the sketch).

Both fixes K tried, a narrow `run` view (`K/kernel.py:162-176`, read) and a lint, share one premise. The premise is that in-process code is confined by what it is handed. Both failed. So I tested the premise directly. `H/probe.py` runs the same K kernel with every mechanism moved into a child process (`H/host.py`, 49 lines). The child folds the facts it is sent and never imports the scenario module. Results are from `python3 H/probe.py` (ran).

| Run | In-process log | Hosted log | Hosted `blue/t1` | Host error |
|---|---|---|---|---|
| base | `f97f1c03188c` | `f97f1c03188c` | `ax` | none |
| reset (B8) | `f2d704bd4ec0` | `f2d704bd4ec0` | `ax` | none |
| peek | `cf155016d005` (leak in log) | `f97f1c03188c` | `ax` | `KeyError: 'holdout_check'` |
| sneak | `3e7ff1dfe494` | `f97f1c03188c` | `ax` (in-process gave `zz`) | `TypeError` on the closure walk |
| forge | `f97f1c03188c` | `f97f1c03188c` | `ax` | none. The kernel rejected `judge.verdict` |

What this shows, and its limits.

- Hosting keeps the logs byte-equal for base and for the B8 reset (ran).
- The holdout is not in the host's memory, so peek has nothing to find (ran). That holds by construction, not because of a guard.
- Sneak failed because the host's `run` methods close over nothing. A sneak written for the host could rewrite the host's own fold. That would change the hooks' answers, which a mechanism may do anyway, and it would leave the kernel's state alone (inferred).
- A `sandbox-exec` profile with `(deny network*)` turned a child's connect into `PermissionError` where it was `ConnectionRefusedError` without the profile (ran). The same tool can confine the host as ARCH's `process` boxes are confined (`A:272`, read).
- **Cost.** The hosted base run made 3,640 round trips at about 120 µs each (ran). The sketch calls `sees` again on every turn (`K/kernel.py:109-123`, read). ARCH calls it once per (fact, seat) at append (`A:431`, read). Batching one round trip per fact for all seats would make the count linear in facts (inferred). It has not been measured at 100 seats.

## How the six goals fare

| Goal | Under position C | Evidence |
|---|---|---|
| 1. Research instrument | Kept. Mechanisms compose by order-free rules, so hash identity matched run identity in all 8 K cases. In P, reordering rows left a sorted-row hash unchanged (`49ecf5eeab56`) while the hack crossed groups at tick 2 instead of 4. Edge plugins never compose, so they add no order. Their source goes into provenance with `mixed_provenance` | `SR` `2_condition` (ran by the sketch); `A:111,238-240` (read) |
| 2. Sound gate | Stronger than ARCH as written. Through the surface, K refused wrap, replace and forge. The host closes the two attacks around it (peek and sneak above). The open risk is in the trusted edge. A box backend sees private cases, and a route could misreport usage. Both stay owner-reviewed and attacked, and a box kind carries no soundness claim until its tests pass | `SR` `1_gate`; `H/results.json` (ran); `A:110,319` (read) |
| 3. Product | Better than ARCH. A new harness, box, route, importer or board view is one file with no core change. Main already works this way for harnesses ("one file in this folder and one entry here") | `M/harness/__init__.py:1-3` (read) |
| 4. Any harness | Kept. Harness and route are separate seams, so subscription logins stay in the gateway. `Command` remains the catch-all | `M/harness/base.py:68`, `M/control_plane/proxy.py:218` (read) |
| 5. Small core | Mixed. The core gains about 7 lines for restart and about 30 for the host proxy (inferred from `H/probe.py`'s proxy). That puts it near ARCH's 900-line stop rule. The host itself sits outside `kernel/`. A researcher still edits the core to add a verb or a field on a core kind (the threaded board's `re`). New `m.<mech>.*` kinds need no core edit | `A:167,627-628` (read); `SR` `5_swap` (ran by the sketch) |
| 6. Restart and replay | Kept. The turn snapshot and re-derive fixes live once in the kernel, 9 lines in the sketch, where P spread them over four plugins. The host restarts by refolding the log, which is pure. Box backends keep main's idempotent `start` ("unless one of that name is live") and `live` for adoption | `SR` `3_replay`, `6_size` (ran by the sketch); `M/backends/base.py:29-33` (read) |

## Cost

| Item | Lines | Ring | Basis |
|---|---|---|---|
| Edge loader (glob, check, `REQUIRES`, AST hash, reverse stop) | about 40, replacing main's 30-line registry | outside | inferred from `LG:22-38,156-168` and `M/harness/__init__.py` (30 lines, ran `wc -l`) |
| Route seam split out of `gateway_routes.py` | about 10 of protocol on top of ARCH's budgeted 200 | trusted | inferred; `A:275` (read) |
| Viewer panel registry | about 30 (JS) | outside | inferred |
| Mechanism host (child loop, shared pure fold, sandbox profile, batching) | about 80 to 110; the probe's host is 49 | outside `kernel/` | `wc -l H/host.py` (ran); batching and shared fold inferred |
| Host proxy in sight | about 30 | core | inferred from the proxy in `H/probe.py` |
| Restart fact | 7 | core | sketch `6_size` "B8-reset" (ran by the sketch) |
| **Total** | **about 200 to 230 new, about 37 of it core** | | inferred |
| **New dependencies** | **none.** Standard library `importlib`, `ast`, `subprocess`; `sandbox-exec` is already ARCH's local box tool | | `A:272` (read) |

For scale, Cordis plus its loader and include is 5,628 lines and dsh's boot glue is 11,213 more (`R/cordis.md:93,97`, read).

## Strongest evidence for position C

1. **The gate splits the two designs.** In P, 3 of 4 plugin attacks landed (wrap, read, forge). In K, every attack through the surface was refused (`SR` `1_gate`, ran by the sketch). The forged verdict in P even survived restart, because the log checks no caller.
2. **dsh has a sealed core in practice, though not in name.** Cordis has 400 runtime dependents and the session vocabulary 117, while the agent loop has 4 (`R/dsh-core.md:127-134`, read). dsh's real plugin value is at its seams (`DSH/docs/architecture.md:146`, read). That is the edge.
3. **dsh treats plugins as trusted host code**, with no permission model between them (`R/dsh-trust.md:25,49-55`, read). A research run has adversaries inside it, so an open plugin model cannot sit next to the judge (`R/swarmory.md:161`, read).
4. **Condition identity.** With order-free rules, hash and run agreed in 8 of 8 cases. Under (a), three trees gave one log under three hashes, and one reorder changed the outcome without changing a sorted-row hash (`SR` `2_condition`, ran by the sketch).
5. **The tournament measured the shapes (a) brings back.** Long-lived mechanism programs cost about 170 lines for B8 against 20 to 34 for in-process rules. They also nondeterministically polled `time.time()` (`D:63-65,100`, read). Order-dependent composition gave 0 of 8 against 8 of 8 by filename (`D:99`, read).
6. **The process boundary works in the sketch at a measured cost.** Byte-equal logs, the holdout read gone, about 120 µs per round trip (`H/results.json`, ran).

## Strongest evidence against position C

1. **A sealed core costs the researcher kernel edits.** Reset needed 7 kernel lines in K and none in P. The threaded board needed 1 kernel schema line, and without it all 48 posts were refused (`SR` `4_extension`, `5_swap`, ran by the sketch). Goal 5 asks for a mechanism without touching the core. Under C, any new verb or new field on a core kind is a core change.
2. **The boundary C depends on is new and only lightly tested.** ARCH does not have it. My probe is one 4-seat, 12-tick scenario. The `sneak` result holds partly by construction, since that attack targets K's closure layout. Neither the IPC cost at 100 seats nor a refusal-equality check across the boundary (`A:433,438-440`) has been run.
3. **Two folds can disagree.** The host keeps its own fold of standing and counts. Unless both processes import one pure fold module, a mechanism's view and the kernel's can drift (inferred).
4. **More concepts than "everything is a plugin".** A reader must learn four rings, three plugin meanings and which ring each part is in. dsh's single model is easier to explain, even if it is harder to trust.
5. **Plugin-shaped is not uniformly safe.** Box backends and gateway routes look like edge plugins but see private cases, keys and model traffic. A third-party box plugin could weaken isolation quietly. C answers this with owner review and per-box-kind claims, not with a mechanism.
6. **Judge 2's open point cuts both ways.** No tournament tester attacked an in-process closed surface (`D:66-67`, read). The sketch then did, and it leaked. That supports the host, but it also says ARCH's mechanism seam was never sealed as written.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Boundary Discipline | I drew the line by which process a plugin's code runs in and what that process holds, not by component name. That moved box backends and routes into a trusted edge and moved mechanisms into their own process |
| Attack the Premise | K's narrow `run` view and its lint both assumed that in-process code is confined by what it is handed. Both failed (peek, sneak). I tested the premise with a process boundary instead of writing a third in-process guard |
| Build the Lever | `H/probe.py` reruns the hosted and in-process variants and writes `H/results.json`. Every hosting number above comes from it |
| Model the Domain | Message board and task board stay fact kinds plus rules, with views as panels, not services. The "plugin" is the view, not the state |
| Separate Before Serializing Shared State | Edge plugins get one provider per slot, so none shares a waterfall or a listener chain with another, and no order rule is needed |
| Laziness Protocol | No Cordis, no Node on the server, no new dependency. The loader replaces main's registry instead of sitting beside it |

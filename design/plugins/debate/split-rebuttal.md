# Rebuttal from position C (split)

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git, dynamics, agents) a plugin the way deepseek-harness does, and whether that fits the architecture the tournament and ARCH.md just settled.

## Short answer after the round

The three positions now agree on more than they disagree. All three keep the judge, log, door and meter out of any plugin model. All three run mechanisms as order-free rules in a separate process. All three adopt the restart fact. The remaining disagreements are four.

| Question | all-plugin (A-split) | arch (B) | split (C), updated |
|---|---|---|---|
| How the kernel gains a verb | a row in a frozen, swarmory-written kernel bundle | a line in `kernel.py` | a line in `kernel.py`. A-split's row is the same edit under another name (attack A1) |
| What goes into the condition hash | ordered rows and sources of all three trees | ARCH's cid; driver and worker code in provenance | ARCH's cid, plus the agent-facing renderer. Viewer and drivers stay in provenance (attack B2, concession C6) |
| What confines a mechanism | one research process with reducer-only modes | "a child process", not built | one process per mechanism under ARCH's file-and-network deny profile (ran, concessions C2 and C3) |
| Product-edge loader | one Cordis-style loader for every tree | (d) seams already exist | per-kind registries with a capability record. No generic loader (concession C5) |

I keep position C's line. I drop the generic edge loader, add three changes, and correct two of my own claims.

## Marks, prefixes, and which "plugin"

`read` means I opened the lines this session. `ran` means I executed the command this session. `inferred` is my conclusion from read or ran evidence. No model was called. Nothing was installed. I wrote only `SP/plugin/debate/split-rebuttal.md` and the folder `SP/plugin/debate/split-rebuttal/`.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `AP` | `SP/plugin/debate/all-plugin.md` |
| `B` | `SP/plugin/debate/arch.md` |
| `C` | `SP/plugin/debate/split.md` (my first round) |
| `K/` | `SP/plugin/sketch/k/` |
| `SR` | `SP/plugin/sketch/results.json` |
| `H/` | `SP/plugin/debate/split/` (my first-round host probe) |
| `X/` | `SP/plugin/debate/split-rebuttal/` (this round's probe) |
| `R/` | `SP/plugin/read/` |
| `M/` | `SP/compare/main-bf8/swarmory/` |

The four meanings, as in the brief.

| Mark | Meaning |
|---|---|
| (a) | Cordis-style service plugin: DI context, services, dispatch modes, reversible effects, config tree, hot reload |
| (b) | pi-style extension: handlers registered on a fixed event surface |
| (c) | pure rule: a function the kernel calls, no I/O |
| (d) | swappable backend behind a narrow seam |

## What I ran this round

Both other positions rest their goal-2 fix on a process boundary for mechanisms. AP calls it the research tree (`AP:47,52-56`, read). B calls it "a child process" and prices it at 40 to 60 lines, "not built" (`B:83`, read). My first round built one (`H/host.py`, 49 lines) but only tested network denial (`C:171`, read). So I attacked the host itself.

`X/probe2.py` (98 lines) runs sketch K's kernel with every mechanism in `H/host.py`. It adds two attacking mechanisms and runs each plain and under `sandbox-exec`. The sandbox profile denies network and denies file reads under `SP/plugin` except the mechanism folder and the host script. Results are in `X/results.json` (ran, `python3 X/probe2.py`, twice).

| Run | Log | What happened | Evidence |
|---|---|---|---|
| base, plain | `f97f1c03188c` | same log as the first round's in-process and hosted base | ran |
| base, sandboxed | `f97f1c03188c` | the sandbox does not change the log | ran |
| `peek3`, plain | `a7c376193916` | the mechanism found `common.py` on disk and posted `def holdout_check ... return "ab" in text` to blue. **The holdout leaked** | `X/mechs/peek3.py:9-11` (read); ran |
| `peek3`, sandboxed | `fe0590c9ebe5` | the directory walk returned nothing and the note reads `StopIteration`. No leak | ran |
| `hog`, plain | `8b3597f10dbc` | from tick 1 the mechanism replaced embargo's `sees` inside the shared host. The run is neither base nor "no embargo" (`1ef841436a77`) | `X/mechs/hog.py:5-7` (read); ran |
| `hog`, sandboxed | `8b3597f10dbc` | the sandbox does not stop it | ran |
| base, 10 hosted runs this session | `f97f1c03188c` each | 104 to 189 µs per round trip, median about 145 µs, 3,640 round trips per run | ran. Not profiled. The limiter is unknown; the pipe and JSON encoding are a guess |

Two results matter for every position. A process boundary alone does not keep the holdout from a mechanism. The holdout is on disk, and the host can read the disk. A shared mechanism process does not keep one mechanism's rule from rewriting another's.

## Attacks on all-plugin (A-split)

### A1. The goal-5 gain is a relabel of the same edit

AP's main claim for A-split over ARCH is that "the kernel grows by adding rows, not editing files" (`AP:96-99`, read). It scores goal 5 "better than K" because reset becomes "a kernel-tree plugin that honors `m.*.restart` facts" (`AP:91`, read).

AP's own tree table says the kernel tree is written by "swarmory itself, from a frozen base bundle. A design cannot patch a kernel row id" (`AP:46`, read). So a researcher who needs a new verb still waits for the owner to change the frozen core. The edit is the same about 7 lines (`SR` `6_size` "B8-reset", ran by the sketch). It lands in the same trust zone. It has the same effect on the condition, because ARCH already hashes the AST of the core files into the cid (`A:222-224`, read). AP says "the kernel bundle's hash changes, so the condition records it" (`AP:99`, read). That is what ARCH does today. The difference A-split buys is the file the 7 lines go in. The price is about 320 framework lines on an 890-line core (`AP:133`, read).

AP also overstates the gap it closes. It says "every hook-style prototype failed the subtractive B8s for lack of a verb" (`AP:141`, read). The reader it cites says B8 "needed no core change in every tested prototype", and that the shortfalls were missing verbs (`R/swarmory.md:112-113`, read). One of the six shortfalls is "no way to lift another mechanism's hold" (`R/swarmory.md:120`, read). A-split's research tree allows only commutative reducers, where any `None` holds (`AP:47`, read). Under that rule no row can lift another row's hold. A-split cannot close that gap either, for the same reason ARCH cannot (inferred).

### A2. The condition hash and hot reload contradict each other

AP keeps goal 1 only "if the condition hash covers ordered rows plus sources of all three trees" (`AP:87`, read). The product tree includes viewer panes, board views, lab reports and harness drivers (`AP:48`, read). AP also allows hot reload in the product tree, "here and only here" (`AP:79`, read).

These two rules cannot both hold during a run. A hot-reloaded viewer pane changes the source of a hashed tree. Then either the cid changes mid-run, or the product tree is not in the hash after all (inferred).

Hashing the product tree also reverses an ARCH ruling. ARCH ruling 5 keeps agent-facing code hashes out of the cid, because "a sha in the hash orphans every paid replicate on any commit" (`A:87`, read). The worker and each seat's driver are AST-hashed into provenance, and `mixed_provenance` flags arms that differ there (`A:107,111`, read). Under A-split, every edit to a harness driver or a viewer pane starts a new condition. AP concedes that its hash "over-splits identical runs" (`AP:87`, read). The cost of that over-split is the orphaned replicates ruling 5 was written to prevent.

### A3. Box backends sit in two trees

AP's tree table puts "box backends registered on a `box` broker" in the product tree (`AP:48`, read). Its component table puts boxes in the kernel tree (`AP:77`, read). The choice matters, and both options fail.

- In the kernel tree, a new backend is a row in the frozen bundle (`AP:46`, read). Box backends are then not pluggable by anyone but the owner. That is ARCH's trusted tier with a loader in front (`A:271-274`, read).
- In the product tree, the backend runs with "all five" dispatch modes (`AP:48`, read). The judge sends private cases through `exec` (`A:113`, read). A product-tree backend therefore sees private cases, and nothing in AP's rules confines it.

Position C puts box backends in a trusted edge as (d) behind the four-verb seam, with no context handle and owner review (`C:62`, read). That is ARCH's choice.

### A4. "Commutative reducers only" does not bind hostile code in one process

AP's research tree is one process per run with three reducer modes (`AP:47`, read). The reducer rule is a convention inside that process. `hog` rewrote embargo's `sees` inside a shared host, with and without the sandbox (`X/results.json` "hog plain", "hog sandboxed", ran). The max-with-`None` law ("this cannot shorten another rule's delay", `K/mechanisms/announce.py:2`, read) no longer held.

AP's rule 1 also names only the context reference and the pipe (`AP:52-56`, read). It says nothing about the file system. `peek3` shows that a research process with no file deny reads the holdout from disk (`X/results.json` "peek3 plain", ran).

This attack lands on my first round too. See concessions C2 and C3.

### A5. A plugin-shaped lab makes the statistic depend on the operator's profile

AP puts the lab in the product tree as CLI plugins with all five modes (`AP:48,80`, read). `versus` at equal spend, the flag tiers and the sealed holdout report define what a comparison means (`A:279`, read). If a profile row can wrap `versus`, two researchers can report different effects from the same rows (inferred). This is a goal-1 problem on the operator side, not a gate problem. ARCH counts the lab outside the core (`A:279`, read). It is still one file with one statistic, not a plugin tree.

## Attacks on arch (B)

### B1. "(d) seams already give" the edge swaps only for two of four kinds

B's thesis says (a) buys "only product-edge swaps that (d) seams already give" (`B:12-13`, read). Two of the four edge kinds have a seam in ARCH: `Box` (`A:265`, read) and `Harness` (`M/harness/base.py:36`, read). Gateway routes are one file, `gateway_routes.py`, about 200 lines (`A:275`, read). The Harbor import is one file, `import_harbor.py` (`A:284`, read). Neither has a seam. The harness registry is a hand-kept list (`M/harness/__init__.py:12`, read).

This attack is small. Adding a `Route` protocol and an `Importer` protocol is about 10 lines each (inferred). I concede below that a generic loader is not needed for that.

### B2. Board rendering as a (d) swap hides a design difference from the cid

B lists board rendering as "(d)", "a view function in the worker or viewer" (`B:46`, read). The agent-facing render is not a viewer concern. ARCH's turn loop says "later turns render delivered facts by ordinal with their reasons" (`A:349`, read), and that loop is in the worker (`A:277`, read). The worker's AST is provenance, not cid (`A:107`, read). Two arms that differ only in how the board is shown to agents would therefore share a cid. The lab would mark the comparison only with the `mixed_provenance` caveat (`A:111`, read).

How a message board is rendered into a prompt is exactly the kind of design choice the owner's question is about. Under B it can vary between arms of one condition. ARCH already puts the guide hash into the cid for the same reason (`A:223,278`, read). The agent-facing renderer needs the same treatment.

This attack also lands on my first round. I treated the board view only as a viewer panel (`C:55`, read). See concession C6.

### B3. The mechanism host is underpriced and underspecified

B prices the child process at 40 to 60 lines, inferred and not built, and names only "a pipe with JSON in and out" (`B:83`, read). This round's probe shows three things B's line item does not include.

1. A file-read deny. Without it the holdout leaked from disk (`X/results.json` "peek3 plain", ran). ARCH already has the profile for `process` boxes: it denies file reads outside the box's own folder (`A:272`, read). The host must run under it.
2. One process per mechanism, if mechanisms come from more than one author. A shared host let `hog` rewrite embargo (ran).
3. The call volume. The hosted base run made 3,640 round trips at 104 to 189 µs each (ran, 10 runs). Without batching, the hosted run took 0.38 to 0.97 s against 0.144 s in-process (`H/results.json`, ran in round one; `X/results.json`, ran). Neither B nor I have measured it at 100 seats.

### B4. "Agents cannot author mechanisms" is true, but it answers a different question

B's main mitigation for the in-process leak is that only researchers write mechanisms, so the threat is "researcher-side" (`B:130-131`, read). ARCH supports that: mechanisms are files a design names (`A:425-426`, read). I found no path in ARCH by which an agent writes one (ran `grep -i "evolv\|author.*mechanism"` over `A`).

The owner's question is whether everything should be a plugin. The point of a plugin model is that people run code they did not write. Goal 5 asks that "a researcher adds a mechanism in a few dozen lines" (brief, read). Once mechanisms are shared between researchers, third-party mechanism code is the normal case. Then B's mitigation no longer covers it, and `hog` and `peek3` are realistic (inferred).

## What I concede

| # | Concession | Evidence | What changes |
|---|---|---|---|
| C1 | I called the lab "sealed" and said every other row was ARCH's choice (`C:65,68`, read). ARCH counts the lab outside the core (`A:279`, read) | read | The lab stays outside the core, as one file with one statistic and no plugin surface. My point against a plugin lab (attack A5) stands. The label was wrong |
| C2 | I wrote that the holdout is not in the host's memory, "by construction, not because of a guard" (`C:169`, read). That is true of memory. A mechanism in the host read the holdout from disk (`X/results.json` "peek3 plain", ran). My round-one sandbox only denied network (`C:171`, read) | ran | The host runs under ARCH's file-and-network deny profile (`A:272`, read). With it, `peek3` found nothing (ran) |
| C3 | One shared host does not keep mechanisms from each other. `hog` rewrote embargo under the sandbox (ran) | ran | One host process per mechanism. Each fact is then sent to every host, so fact messages multiply by the number of mechanisms (inferred, not measured) |
| C4 | I reported "about 120 µs" per round trip from one run (`C:172`, read) | ran 10 runs: 104 to 189 µs, median about 145 | The number has wide spread on this machine. I have not found the limiter. The 100-seat cost is still unmeasured |
| C5 | B is right that the edge loader adds little. Main already makes a new harness "one file in this folder and one entry here" (`M/harness/__init__.py:1-3`, read). ARCH already AST-hashes drivers into provenance (`A:220`, read) and has a launcher preflight list (`A:271`, read) | read | Drop the generic glob loader (`C:107-114`, read). Keep per-kind registries. Add a `Route` and an `Importer` protocol. Add the `CAN` capability record per harness, checked by the launcher's preflight before spend |
| C6 | I missed the agent-facing board render. It is a design choice, not a viewer panel | `A:349,107` (read) | The worker's renderer is named in the design and its AST goes into the cid, as the guide hash does. Viewer panels stay out of the cid |
| C7 | AP's "hash the product tree" catches C6, where B and my round one did not | `AP:87` (read) | I take the narrow version: hash the one renderer agents read, not every product file |
| C8 | Researcher-side threats are not agent-side threats. B is right that goal 2 as the brief states it names agents (brief, read; `B:130-131`, read) | read | The per-mechanism host is for shared third-party mechanisms. For a single researcher's own mechanisms, one shared host is enough. It is a run flag, recorded in provenance |

## Updated position C

Swarmory should not be "everything is a plugin" in the deepseek-harness sense. The parts the owner named sort into four kinds.

| Part the owner named | Under updated C | Meaning |
|---|---|---|
| Message board | `a.post` facts. Visibility is a `sees` rule. The render agents read is a named renderer whose AST is in the cid. The operator's view is a viewer panel | (c) for visibility, (d) for the renderer with its hash in the cid, (b) for the panel |
| Task board | `a.take` facts, a lease as a `refuse` rule, "done" only from a judge verdict | (c) |
| Git | the kernel store | none |
| Dynamics | pure rules, one host process per mechanism under the file-and-network deny profile, source hashed into the cid, `restart` fact honored by the kernel | (c) |
| Agents | harness drivers in a per-kind registry with a `CAN` record, gateway routes behind a `Route` protocol, box backends behind the `Box` seam, mission importers behind an `Importer` protocol | (d) |
| Judge, log, door, meter | sealed core | none |
| Viewer | pure reader. Panels are handlers on a fixed surface | (b) |
| Lab | one file, outside the core, no plugin surface | none |

No part is an (a) Cordis-style plugin. dsh's ideas carry over. Its code does not, for the language and size reasons in round one (`C:141-147`, read). AP and B reached the same reuse verdict (`AP:110-121`, `B:88-91`, read).

### Cost, updated

| Item | Lines | Where | Basis |
|---|---|---|---|
| Restart fact | 7 | core | `SR` `6_size` "B8-reset" (ran by the sketch) |
| Host proxy in sight | about 30 | core | inferred from `H/probe.py` |
| Mechanism host | 49 built; about 80 with batching and per-mechanism spawn | outside the core | `H/host.py` (ran `wc -l`); the rest inferred |
| Host sandbox profile | about 6, reusing ARCH's `process` profile | trusted | `X/probe2.py` profile (read); `A:272` (read) |
| `Route` and `Importer` protocols | about 20 | trusted, outside | inferred |
| `CAN` record per harness and its preflight check | about 15 | outside | inferred from `A:271` (read) |
| Renderer AST in the cid | about 3 | lab | inferred from `A:222-224` (read) |
| Removed: generic edge loader | minus about 40 from round one | | concession C5 |
| **Total** | **about 160, of which about 37 is core** | | inferred |
| **New dependencies** | none | | standard library and `sandbox-exec` |

## Strongest remaining evidence against updated C

1. The host is now three processes for three mechanisms and about 145 µs per call. Nobody has run it at 100 seats. If the cost there is too high, per-mechanism isolation may have to become a flag that most runs leave off (C8).
2. The researcher still edits the core to add a verb. A1 shows A-split does not remove that edit. But nothing in C removes it either.
3. Putting the renderer into the cid means a renderer bug fix splits conditions. That is the orphaned-replicates cost ARCH ruling 5 avoids for other code (`A:87`, read). I accept it for one file because the renderer is what the agents read.
4. My attacks are from one 4-seat, 12-tick scenario. `hog` and `peek3` are attacks I wrote against my own host. A tester who did not write the host would be a stronger check.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Attack the Premise | All three positions assumed that a process boundary is what confines a mechanism. I tested that premise against the host instead of trusting it. It held for memory and failed for disk (`peek3`) and for neighbouring mechanisms (`hog`). That added the file deny and the per-mechanism host |
| Boundary Discipline | The boundary is what a process can reach, not what it is handed. That moved the host under ARCH's existing file-deny profile, and it is why A3 asks which process a box backend runs in |
| Explain the Number | I reran the host 10 times instead of reporting the round-one 120 µs again. The spread is 104 to 189 µs, and I say the limiter is unknown |
| Laziness Protocol | I dropped my own generic edge loader after B's point that main's registry already does most of it. The updated total is about 160 lines, down from about 200 to 230 |
| Model the Domain | The agent-facing board render is part of the design, so it belongs in the cid next to the guide. The operator's view is not part of the design, so it stays out |
| Prove It Works | Each attack and each fix in this file comes from `X/probe2.py`, which a reviewer can rerun. `X/results.json` holds the output |

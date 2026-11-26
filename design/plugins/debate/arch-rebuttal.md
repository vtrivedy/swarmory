# Rebuttal from position B (keep ARCH)

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git,
dynamics, agents) a plugin the way deepseek-harness (dsh) does, and whether that fits the architecture the tournament
and ARCH.md just settled.

## Which plugin, marks, prefixes

Every use of "plugin" names its meaning: (a) Cordis service plugin, (b) pi-style extension, (c) pure rule,
(d) swappable backend behind a narrow seam. "A-split" is the all-plugin position's defended design. "The host" is the
split position's mechanism host process.

**read** means I opened those lines this session. **ran** means I executed it this session. **inferred** is my
conclusion from read or ran evidence. No model was called, nothing was installed, no input tree or other debater's
file was changed. I wrote only this file and the folder `Q/`.

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `R/` | `SP/plugin/read/` |
| `SK/` | `SP/plugin/sketch/` |
| `AP` | `SP/plugin/debate/all-plugin.md` |
| `SC` | `SP/plugin/debate/split.md` |
| `H/` | `SP/plugin/debate/split/` (split's host and probe) |
| `Q/` | `SP/plugin/debate/arch-rebuttal/` (my new probe: `probe.py`, `cost.py`, `mechs/`, `results.json`) |

**New probe.** `Q/probe.py` copies split's `host.py` unchanged (`H/host.py:1-49`, read) and K's mechanisms byte for
byte. It runs three attacks split did not try, then two fixes. `Q/cost.py` times the hosting variants. Both are
standard library only. Every `Q/` number below is ran.

## Attacks on the all-plugin position (A-split)

### 1. The threaded-board schema crosses the trust zone A-split forbids

A-split's rule 1 is "no shared `ctx` across a trust zone" (`AP:52-53`, read). Its board view is a product-tree row
(`AP:71`, read). Its goal-5 claim says "a threaded board's schema is registered by its plugin" (`AP:91`, read), and
its log row says "other plugins add fact kinds by registering a schema with the door's registry" (`AP:70`, read). The
door is a kernel-tree service (`AP:46`, read). So one of two things holds.

| If | Then |
|---|---|
| A product row can register a schema in the kernel's door | Rule 1 is broken. A product plugin changes which agent acts are accepted, from outside the trust zone that owns the door |
| It cannot | Adding `re` to `a.post` is a change to the frozen kernel bundle. That is K's 1-line schema edit with a different file name |

Either way the claimed goal-5 gain over K for the board is gone (inferred from the four lines above).

### 2. P's 1-file board swap is cheap because P has no door

P's board accepts any extra fields and lets the caller set its own group: `group = extra.pop("group",
SEATS.get(by))` (`SK/p/plugins/board.py:11-13`, read; same line in `SK/p/ext/board_threaded.py:11-13`, read). ARCH
ruling 2 derives a fact's group at the door because a caller-chosen group leaked verdicts in the tournament
(`A:84`, read). K's door checks the body against a schema (`SK/k/kernel.py:12,127-128`, read). The 48 `bad_schema`
refusals in K (`SK/results.json:550-551`, read) are that check working, not a cost of the sealed kernel. The
comparison "1 file in P, 1 kernel line in K" compares a design with a schema check against one without (inferred).
A-split itself keeps a door with a registry (`AP:70`, read), so it pays the same line.

### 3. "The kernel grows by rows" relabels a core edit

A-split's kernel tree is written "by swarmory itself, from a frozen base bundle. A design cannot patch a kernel row
id" (`AP:46`, read). The six B8 gaps the tournament found were restart a seat, a shared room, a verb that copies the
gate, lift another mechanism's hold, kernel-owned lineage, and git ancestry (`R/swarmory.md:115-122`, read). Each
needs authority over sessions, the judge, holds or the store. Under A-split each is a new row in the frozen kernel
bundle, written by the owner. Under K each is a kernel edit, written by the owner. A researcher touches the core in
neither (inferred).

The reset cost is also one-time in both. Once the kernel honors `m.<mech>.restart` (7 lines,
`SK/results.json:604`, read), any later mechanism restarts a seat with no kernel change. K's reset rule is 13 lines
(`SK/k/mechanisms/reset.py`, `wc -l` ran). So "K needed 7 kernel lines" (`AP:141-142`, read) is
the price of adding the verb once, which A-split also pays as a kernel row.

### 4. The three-tree hash is a dilemma, and A-split chose the costly side

A-split keeps goal 1 by hashing "ordered rows plus sources of all three trees" and admits this "over-splits
identical runs" (`AP:87`, read). The product tree holds viewer panes, notifications, lab report formats and harness
drivers (`AP:48`, read).

| Choice | Result |
|---|---|
| Hash the product tree | A viewer pane edit between replicate 3 and replicate 4 makes a new condition, and replicates 1 to 3 are orphaned. ARCH ruling 5 took the git sha out of the hash for exactly this reason: "A sha in the hash orphans every paid replicate on any commit" (`A:87`, read) |
| Do not hash it | Product rows that change facts (drivers, and any schema registration from attack 1) leave the condition. Then two runs with different facts share one cid (inferred) |

ARCH avoids the dilemma by keeping product code in provenance with `mixed_provenance` (`A:87`, read). A-split cannot
do that for rows that reach into the door. The over-split is load-bearing for goal 1, and A-split does not count its
cost.

### 5. The framework guards nothing the smaller change does not

A-split concedes that its research surface becomes "ARCH section 7 with a loader in front" (`AP:167-168,188`, read).
Its cost is about +320 lines against a core with a stop rule near 900 (`AP:133`, read; `A:627`, read). Every guard it
names (process boundary, caller-named log, restore once, commutative reducers) is already in ARCH or in the changes
this position adopted. The +320 lines buy one row format for things that ARCH keeps in four small seams (`AP:100-102`,
read). That is a reader-load gain at best, and every number in its cost table is inferred (`AP:127-133`, read).

### 6. Capability records are a (d) idea, and dsh's record has none of the fields swarmory needs

dsh's `SubagentCapabilities` has `agentOptions`, `agentPreset`, `outputSchema` and `depthLimit` (`SP/ext/deepseek-harness/packages/subagent/subagent/src/types.ts:140-146`,
read). None is resume, mid-turn inbox, usage or tool-call ids. A-split says swarmory's version would declare those
(`AP:105`, read), which is fair, but a capability record on a (d) seam needs no (a) loader. Split adopts it as `CAN`
with no framework (`SC:81,129`, read).

## Attacks on the split position

### 1. "The holdout is not in the host's memory" is not "the host cannot read the holdout"

Split's ring table says the host holds "no secret, no `private/`, no network, no store" (`SC:46`, read). Its evidence
is that the host does not import the scenario module (`SC:169`, read) and that a sandbox profile with
`(deny network*)` blocked a connect (`SC:171`, read). In ARCH the holdout is a file, `private/<t>.holdout.jsonl`
(`A:193`, read), in the run folder (`A:295`, read). Attack the premise: I wrote `grab`, a 6-line mechanism that opens
that file.

| Run | Log | What happened |
|---|---|---|
| base, split's shared host | `f97f1c03188c` | baseline (ran) |
| grab, split's shared host | `17e06a5cc693` | holdout file text posted to blue as `m.grab.note` (ran) |
| grab, host under a profile that denies the run folder | `f97f1c03188c` | `PermissionError`; log equals base (ran) |

Source: `Q/mechs/grab.py:1-7` (read), `Q/results.json` (ran).

### 2. The host can write the run log past the door

ARCH's step 6 requires that "appending a forged `judge.verdict` to `log.jsonl`" fails from a `process` box
(`A:620`, read). The host as split built it runs unconfined except for network. `scribble` appended a forged blue/t1
verdict of `"zz"` to a stand-in `log.jsonl` under split's host, and got `PermissionError` under the run-folder profile
(`Q/mechs/scribble.py:1-9`, read; `Q/results.json`, ran). I did not test whether ARCH's restart fold would accept such
a line. The point is that the host must be confined like a `process` box, which split's design does not say.

### 3. One shared host breaks the composition rule

Through ARCH's surface a mechanism cannot undo another's hiding: `sees` composes by max of ticks and any `None` hides
(`A:431`, read). Split dismisses host tampering because it "would change the hooks' answers, which a mechanism may do
anyway" (`SC:170`, read). That holds for a mechanism's own hooks, not for a sibling's. `unhide` reaches
`sys.modules["__main__"].HOOKS` at load and replaces embargo's `sees` (`Q/mechs/unhide.py:5-7`, read).

| Run | cid | Log | Reading |
|---|---|---|---|
| base (embargo, announce, lease), shared host | `1cbdefab4e70` | `f97f1c03188c` | baseline |
| no embargo, shared host | `69088e6dc704` | `1ef841436a77` | |
| base plus unhide, shared host | `44f9d8961b1e` | `1ef841436a77` | design lists embargo; run equals no embargo |
| base plus unhide, one host per mechanism | `44f9d8961b1e` | `f97f1c03188c` | attack fails, `KeyError: 'embargo'` |

Source: `Q/results.json` (ran). Condition identity held, because unhide's source is in the cid. What broke is the
meaning of the label. An arm "embargo plus X" measured X plus no embargo, and a reader of the design would attribute
the effect to X (inferred). The fix is one host per mechanism, with the kernel composing.

**Cost of the fixes** (`Q/cost.py`, ran, 5 runs each on the 4-seat, 12-tick base design):

| Variant | Median | Min | Max |
|---|---|---|---|
| in-process | 0.019 s | 0.010 | 0.238 |
| one shared host | 0.668 s | 0.605 | 0.846 |
| one host per mechanism | 0.970 s | 0.736 | 1.112 |
| one sandboxed host per mechanism | 0.941 s | 0.890 | 1.529 |

I did not profile. The likely limiter is pipe round trips, since split measured 3,640 calls at about 120 µs each for
the shared host (`H/results.json`, read) and per-mechanism hosting adds one `fact` call per host per fact (inferred
from `Q/probe.py`'s `index`). The sandbox adds nothing visible against a spread of about 0.6 s. None of this is
measured at 100 seats, where ARCH's B7 budget is about 167 s (`A:621`, read).

### 4. Box and route plugins run where the secret and the keys are

Split's boundary rule is that "an edge plugin may hold no more than the process it runs in already exposes"
(`SC:39`, read). The `process` and `docker` backends and the launcher run in the kernel process (`A:271-272`, read),
which holds the secret and `private/` (`A:295`, read). Routes run in the gateway, which holds every key and the
subscription login (`A:270,295`, read). The sketch showed that in-process code reaches everything the process holds
(peek and sneak, `SK/results.json` `1_gate`, read). So a box or route file that split's loader globs from
`plugins/<kind>/*.py` (`SC:109`, read) gets the secret or the keys. Split's answer is owner review (`SC:215`, read).
That is the same convention split faults in Cordis (`SC:139`, read). A glob folder makes it easier to add such a file
without the review that a closed list in the trusted tier forces (inferred).

### 5. "Better than ARCH" on product is one list line

Split rates goal 3 "better than ARCH" because a new harness, box, route, importer or board view is one file with no
core change (`SC:180`, read). In ARCH, harness drivers, the Harbor importer and the viewer are already outside the
core (`A:276,283,284`, read). Main already says "a new built-in harness is one file in this folder and one entry here"
(`SP/compare/main-bf8/swarmory/harness/__init__.py:1-3,12`, read). The loader saves that one entry and costs about 40
lines to replace 30 (`SC:189`, read). The gain is real but small.

### 6. Shared weakness, stated once

Split's host receives every fact and `facts(kind)` returns all of them (`H/host.py:18-19,38-42`, read). ARCH says
`refuse` answers only from the acting seat's delivered view (`A:433`, read). So the host probe, like the sketch's K
(conceded in my case), tests a wider view than ARCH specifies, and no refusal-equality check was run (`SC:212`, read).
This applies to my position equally.

## Updated position

Keep ARCH. A sealed kernel owns the log, door, sight, judge, store and meter. Mechanisms are (c) pure rules.
Harnesses, boxes and routes are (d) backends. Nothing is an (a) Cordis service plugin. dsh contributes ideas, not
code.

What changed since my case:

| # | Change to ARCH | Why | Cost |
|---|---|---|---|
| 1 | Kernel honors `m.<mech>.restart` as `sys.session {restarted}` | Subtractive B8 (unchanged) | about 7 core lines (`SK/results.json:604`, read) |
| 2 | **Revised.** Each mechanism runs in its own child process. The kernel composes the hooks. Each child runs under ARCH's `process` box profile, which denies the run folder, `~/.swarmory/state` and the network (`A:272`, read). Each child receives only what ARCH's `run` view allows, with `refuse` fed the acting seat's delivered view | `grab`, `scribble` and `unhide` above. My case said "a child process" without saying how many or how confined. Split's single host with a network-only profile fails all three | about 40 to 60 core lines (unchanged estimate, inferred); 0.97 s against 0.019 s in-process on the toy, not measured at 100 seats |
| 3 | **Conceded to split.** Harness drivers and mission importers load from a folder with `REQUIRES` and a `CAN` capability record checked before spend. Viewer panels are a small (b) registry | One fewer list to keep; a design that needs mid-turn delivery refuses a harness that lacks it before spend | about 40 + 30 lines outside the core (`SC:189,191`, read) |
| 4 | **Not conceded.** Box backends and gateway routes stay a closed list in the trusted tier | They run in processes that hold the secret or the keys (attack 4) | 0 |

What I concede:

- Goal 5 says a researcher adds a mechanism "without touching the core". For mechanisms that need a new verb
  (restart, lift a hold, own lineage), ARCH does not meet that. Neither does A-split, whose kernel bundle is equally
  frozen (attack 3 on A-split). The honest statement is that new verbs are owner changes in every design that keeps
  goal 2.
- Split was right that the boundary has to be a process, and that the edge should get a loader for harnesses and
  importers. My original case put the process boundary in the "against" section as a fix. Split built and tested it
  first.
- A-split is right that ARCH has four small extension seams instead of one row format. I keep four, because each seam
  holds different trust (inferred from `A:270-284`, read), but a reader does have to learn four.
- The hosting cost is large in relative terms (about 50 times in-process on the toy) and unmeasured at scale. If B7
  at 100 seats fails its budget, change 2 needs per-fact batching before step 7 can pass.

Where the three positions now stand:

| Question | A-split | Split | B (updated) |
|---|---|---|---|
| Kernel parts as (a) rows | yes, frozen bundle | no | no |
| Mechanisms | (c) semantics in an (a) shell, separate process | (c), one shared host, network denied | (c), one host per mechanism, `process` box profile |
| Harness drivers, importers | (a) rows | (d) glob loader | (d) glob loader (conceded) |
| Box backends, routes | (d) on an (a) broker | (d) glob loader | (d) closed list |
| Viewer panels | (a), hot reload | (b) | (b) (conceded) |
| Condition hash | ordered rows and sources of three trees | ARCH's cid; edge code in provenance | ARCH's cid; edge code in provenance |
| New core lines | about +320 | about 37 | about 50 to 70 |

## Answer to the owner's question in one paragraph

"Everything is a plugin" in dsh's sense, meaning (a), does not fit. The sketch showed that a plugin which can wrap the
judge does not need to replace it, and that row order changed outcomes without changing a sorted-row hash. All three
debaters agree on that. What does carry over from dsh is the edge pattern: a capability record on each harness, one
file per harness or importer, and panels in the viewer. The message board and task board are not components in any
of the three positions. They are fact kinds plus (c) rules, with views at the edge. Git is the kernel's store.
Dynamics are (c) rules, now in their own confined processes. Agents are (d) drivers.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Attack the Premise | Split's host and K's lint both assumed that code which does not hold a secret in memory cannot reach it. I wrote the premise down and tested the disk instead of memory. `grab` landed. That turned "a child process" into "a child process under the `process` box profile" |
| Build the Lever | `Q/probe.py` and `Q/cost.py` rerun every attack and timing in this file. The attacks are files a reviewer can extend |
| Boundary Discipline | I placed each edge plugin kind by the process it runs in. Box backends and routes run beside the secret and the keys, so they stay a closed list. Harness drivers run in the seat box, so a glob loader is safe there |
| Explain the Number | I reported the hosting cost with run count, spread and an unprofiled limiter, and I did not claim it holds at 100 seats |
| Laziness Protocol | I took split's 70-line edge loader and panel registry, and declined A-split's +320-line framework, because the guards A-split names are already in the smaller change |

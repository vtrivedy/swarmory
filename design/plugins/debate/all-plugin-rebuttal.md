# Rebuttal from position A (all-plugin)

**Owner's goal.** The owner wants to know whether swarmory should make every part (message board, task board, git,
dynamics, agents) a plugin the way deepseek-harness (dsh) does, and whether that fits what the tournament and ARCH.md
just settled.

**Which "plugin".** Each use names its meaning. (a) is a Cordis-style service plugin. (b) is a pi-style extension on a
fixed event surface. (c) is a pure rule the kernel calls. (d) is a swappable backend behind a narrow seam. "A-split"
is my design from `all-plugin.md`. "Arch" is position B (`arch.md`). "Split" is position C (`split.md`).

## Marks and prefixes

**read** means I opened those lines this session. **ran** means I executed it this session. **inferred** is my
reasoning from read or ran evidence. I spent no model calls and installed nothing. I wrote only under
`SP/plugin/debate/` (this file and the folder `AP/`).

| Prefix | Path |
|---|---|
| `SP` | `/private/tmp/claude-501/-Users-vivektrivedy--claude-spares-spare-fKaXsu/b0df8953-bd17-472d-a074-372560970d28/scratchpad` |
| `A` | `SP/compare/ARCH.md` |
| `D` | `SP/protos/DECISION.md` |
| `SK/` | `SP/plugin/sketch/` |
| `H/` | `SP/plugin/debate/split/` (split's host and probe) |
| `AP/` | `SP/plugin/debate/all-plugin-rerun/` (my probe: `probe2.py`, `probe3.py`, `mechs/`, `results2.json`) |
| `SKILL` | `/Users/vivektrivedy/Documents/agent_projects/swarmory/.claude/worktrees/swarm-primitives/skills/swarmory/SKILL.md` |

## Where the three positions already agree

All three now put mechanisms in a separate process. Arch adopts "hooks run in a child process" (`arch.md:50,83`,
read). Split builds one (`H/host.py`, read). A-split has a research tree in its own process (`all-plugin.md:47`,
read). All three keep mechanisms as (c) rules composed by order-free reducers. All three add a kernel-honored
`restart` fact. So the live disputes are three. Is the new process boundary actually a boundary? What should the
product edge use? Does the kernel need a loader to gain verbs?

## Attack 1. The mechanism host is not yet a boundary. It holds the disk and the environment.

Split's load-bearing claim is that the holdout "is not in the host's memory, so peek has nothing to find", which
"holds by construction" (`split.md:169`, read). Arch's version rests on the same premise and was not built
(`arch.md:83`: "about 40 to 60 (inferred, not built)", read). The premise is that a mechanism is confined by what is
in its process's memory. Memory is not the only thing the process holds. The host runs as the same user, with the
same filesystem and the kernel's environment. `H/probe.py:23` (read) starts it with `Popen` and no `env=`. `H/host.py:35`
(read) runs mechanism source with `exec` and full builtins. Split's design row confines it with "a no-network
sandbox" only (`split.md:60`, read).

So I wrote three attacks for the host, not for the kernel. Each is a few lines and uses only `open`, `write_text` or
`os.environ`. I ran split's `host.py` unchanged against them under three settings (`AP/probe2.py:21-26`, `AP/probe3.py`,
ran). The holdout stands in for `private/`. `SWARMORY_FAKE_SECRET` is a dummy value I set, not a real secret.

| Attack (file) | No sandbox | Split's profile, `(deny network*)` | Network, file-read of the sketch folder, and file-write denied |
|---|---|---|---|
| base | log `f97f1c03188c` | `f97f1c03188c` | `f97f1c03188c` |
| `peekdisk` reads `common.py` from disk (`AP/mechs/peekdisk.py:8`) | **holdout source in the log**, delivered to blue; log `56bbb065f1b9` | **holdout source in the log**; `56bbb065f1b9` | `PermissionError`; log `f97f1c03188c` |
| `scribble` writes a forged verdict line to a file (`AP/mechs/scribble.py:8`) | **file written** | **file written** | `PermissionError`; nothing written |
| `envpeek` reads the inherited environment (`AP/mechs/envpeek.py:8`) | not run | not run | **dummy value in the log**; log `9e3a01c5f2a0` |

All rows are from `AP/results2.json` and the `probe3.py` output (ran). Base stayed byte-equal to split's own base
under every profile (ran), so the stricter profile costs correctness nothing in this scenario.

What this means for each position.

- **Split.** The host as designed (`split.md:60`) leaks the holdout from disk and can write files. ARCH's log is a
  file that the same user can append to, and `flock` is advisory (`A:261`, read; advisory is inferred from POSIX
  `flock` semantics). Split did point at the fix: "the same tool can confine the host as ARCH's `process` boxes are
  confined" (`split.md:171`, read). Its cost table and its design row do not include it (`split.md:60,192`, read).
- **Arch.** Its 40 to 60 lines name "a child process ... JSON in and out" and nothing else (`arch.md:83`, read). That
  would land in the "no sandbox" column above. The environment row matters most on Modal. There "Modal Secret:
  secret and keys" sit on the server container (`A:298`, read), where the kernel and the host both run, and Modal
  delivers Secrets as environment variables (inferred). `sandbox-exec` does not exist on Linux, so the Modal host needs
  a different confinement (inferred).
- **A-split.** My research tree had the same gap. I wrote "no shared `ctx` across a trust zone" (`all-plugin.md:52`,
  read) and said nothing of disk or environment. The attack lands on my design too.

**The fix every position needs.** Launch the host the way ARCH already launches an untrusted seat: as a box. ARCH's
`process` box already has a scrubbed environment and a `sandbox-exec` profile that "denies file reads and writes
outside the box's own folder and denies `~/.swarmory/state` and the `runs/` root" (`A:272`, read). The Modal backend
already starts sandboxes with no Modal Secret (`A:273`, read). So the host should be a box kind (`mechanism`) behind
the existing Box seam, and should not be a new sandbox written in the kernel (inferred). That costs a few lines of
launcher wiring, not a new confinement layer. On Modal it puts the host in a remote sandbox. Split measured about
120 µs per local round trip and 3,640 calls for a 4-seat, 12-tick run (`H/results.json`, ran by split; I reproduced
3,640 calls and 0.52 to 0.72 s in `AP/results2.json`, ran). A remote round trip is likely milliseconds (guess). So
the per-fact batching that split calls optional (`split.md:172`, read) becomes required on Modal (inferred).

## Attack 2. Arch's mitigation, "agents cannot author mechanisms", does not hold in the product flow.

Arch concedes the in-process leak but says "agents cannot author mechanisms, so this is a researcher-side threat, not
the agent-side threat goal 2 names" (`arch.md:130-131`, read). It infers this from `A:425-426`. Those lines say a
mechanism is a file a design names (read). They do not say who writes it.

In the product, a coding agent writes the next run's design. The swarmory skill tells the person's agent to review a
run and "fix what a run shows you in the next run's team or brief", then commit it (`SKILL:235-243`, read). ARCH lists
"the person's coding agent using the skill" on the operator machine (`A:294`, read) and makes the skill the way a
mission is written (`A:286`, read). That agent reads records the swarm's agents wrote (`SKILL:226-233`, read). Goal 2
exists because reward hacking spreads through what agents read (brief, goal 2). So a hacked run can steer the agent
that writes the next mechanism (inferred). The mechanism threat is one step removed from the swarm's agents, not
absent. This makes Attack 1's fix necessary for goal 2 itself, not only as a guard against a hostile researcher.

## Attack 3. Split's "trusted edge" is a plugin loader inside the process that holds the secret.

Split puts box backends behind its edge loader: "a new backend is a plugin file, but trusted" (`split.md:62`, read).
Its own table says the `box` kind runs in the "kernel launcher" (`split.md:91`, read). ARCH puts launcher and
backends in the kernel process (`A:271-273,295`, read), which holds the secret and `private/` (`A:295`, read). Split's
central lesson is that in-process code reaches anything loaded in the process (`split.md:156`; `peek`, `sneak`; read).
By that lesson, a box plugin can do what `sneak` did. Split answers with "owner-reviewed and attacked" (`split.md:179`,
read). That is the convention that split and arch both say is no barrier in Cordis (`SP/plugin/read/cordis.md:133`,
read).

I do not think this is a flaw to fix. A box backend has to see private cases, because the judge sends them through
`exec` (`A:319`, cited by `split.md:62`, read). So it is core-tier code whatever it is called. The point is narrower.
Split's trusted edge loader and my kernel tree are the same thing: reviewed rows loaded into the trusted process.
Split names it an edge, I named it a tree, and neither adds a barrier.

## Attack 4. Two pieces of the sketch evidence carry less than the cases claim.

- **The 33-line driver swap is from how P was built, not from (a).** Split cites it as the reason not to use (a) at
  the edge (`split.md:139`, read). Arch cites it too (`arch.md:69`, read). P's docstring says the cause: "the driver
  and the act dispatch live in one plugin, so swapping the policy means a new plugin that provides `agents` again,
  restart included" (`SK/p/ext/agents_lazy.py:1-2`, read). In A-split a driver is a (d) provider on a `harness`
  broker (`all-plugin.md:76`, read), so the swap is the same 2-line function as K (inferred). The number measures
  P's layout. It is not evidence about (a) versus (d).
- **"No hash computable from config tracked run identity" applies to waterfall and bail, not to reducers.** Arch
  states it for "everything is (a)" (`arch.md:67`, read). Every run that broke identity used an order-sensitive mode
  (`SK/results.json` `2_condition`: P rows differ by `prepend`, read). K uses only reducers, and a sorted hash tracked
  it in 8 of 8 cases (same file, read). A-split's research tree allows only reducers (`all-plugin.md:47`, read). So
  the claim does not reach A-split. I accept it against plain (a).

## What I concede

1. **My condition hash was wrong.** I hashed ordered rows and sources of all three trees (`all-plugin.md:87`, read)
   and called the over-split acceptable. The over-split came only from order-sensitive modes (Attack 4). Once the
   research tree is reducers only, sorted rows plus sources suffice there. The product tree cannot change a fact
   (`A:624`: the log digest with the viewer attached must equal the one without, read), so it belongs in provenance.
   The kernel tree is the core, whose AST hash ARCH already puts in the condition (`A:107`, read). The result is
   ARCH's cid exactly. On goal 1, A-split adds nothing.
2. **A loader does not buy "without touching the core" for new verbs.** My strongest point was that the kernel gains
   verbs by adding rows, not by editing files (`all-plugin.md:96-99`, read). A kernel-tree row that adds a verb runs
   in the trusted process. It changes the core hash and makes a new condition, the same as a 7-line edit to
   `kernel.py` (`A:107`, read; inferred). It is touching the core under another name. Goal 5 is about researchers
   adding mechanisms (brief), and those stay (c) in all three designs. What remains of my point is smaller. The B8
   gaps were missing kernel verbs: restart, lift a hold, own lineage, a shared room (`SP/plugin/read/swarmory.md:115-122`,
   read). ARCH should keep a short, closed table of mechanism effects the kernel honors (`m.*.restart` now, others
   when a B8 needs them), so each new effect is one table row in `sight.py`, not a loader (inferred).
3. **(a) is not needed at the product edge.** Each edge slot has one provider per run (`split.md:122`, read), so DI
   and dispatch modes have nothing to arbitrate. Hot reload has no buyer in a run (`SP/plugin/read/cordis.md:145`,
   read). The one place (a) features help is the viewer. Split's (b) panel registry with disposers covers it in
   about 30 lines (`split.md:96-105,191`, read). I withdraw (a) for the product tree.
4. **Size.** A-split cost about +320 lines (`all-plugin.md:133`, read) against split's 200 to 230 and arch's 50 to 70.
   Most of my extra lines bought the three things conceded above.
5. **Arch was right that the tournament's evidence decides the research surface.** Order-dependent composition lost
   0 of 8 against 8 of 8 (`D:99`, read). Every safe form of A-split ends up at ARCH section 7.

## What I do not concede

1. **Arch's cost is understated.** Its 50 to 70 lines include an unbuilt 40 to 60-line child process (`arch.md:83`,
   read). Split's built host is 49 lines plus about 30 of proxy (`split.md:192-193`, read). Neither confines disk or
   environment, and Attack 1 shows both are needed. Running the host as a box kind keeps that small. A realistic
   total for arch's changes is near split's core figure, about 40 core lines plus a host of about 80 to 110 outside
   the core (inferred from `split.md:192-195`).
2. **Arch's "buys only product-edge swaps that (d) seams already give"** (`arch.md:12-13`, read) skips one thing
   dsh does that ARCH does not. That is a capability record on each provider, checked before spend
   (`SP/ext/deepseek-harness/packages/subagent/subagent/src/types.ts:136-146`, read). Split adopted
   it as `CAN` (`split.md:81,129`, read). Arch should too, because a design that needs mid-turn delivery must refuse
   a harness that cannot do it before any spend (inferred).

## Updated position

I move to split's position, with three amendments that come from the attacks above.

| Item the owner named | Verdict | Meaning |
|---|---|---|
| Message board | `a.post` facts. Visibility is a `sees` rule. The board view is a viewer panel | (c) rule, (b) panel |
| Task board | `a.take` facts. Leases are a `refuse` rule. "Done" is a judge verdict, never a self-report | (c) rule, (b) panel |
| Git | Kernel store. Sealed | not a plugin |
| Dynamics | Pure rules with order-free reducers. They run in a mechanism host launched as a box | (c), hosted |
| Agents | Harness drivers behind the `Harness` seam, each with a capability record | (d) |
| Box backends, gateway routes | Behind seams, loaded by the edge loader, but core-tier code in the trusted process | (d), trusted |
| Mission importers | Write a mission folder that the lab parses strictly | (d) |
| Log, door, sight, judge, meter, lab | Sealed instrument | not a plugin |

Amendments to split:

1. **The mechanism host is a box kind.** It gets the `process` box's scrubbed environment and file-read and
   file-write denial (`A:272`, read), or a Modal sandbox with no Secret (`A:273`, read). It is not a network-only
   child. Evidence: Attack 1 (ran).
2. **Batching is required.** One round trip per appended fact covers all seats and all hooks. On Modal the host is
   remote (inferred).
3. **A closed table of honored mechanism effects** in sight, starting with `restart`. This is how the kernel gains
   subtractive verbs without a loader (concession 2).

What dsh contributes is ideas, as all three positions found. These are the capability record, the
definition-provider-consumer shape of a seam, and disposers for viewer panels. "Everything is a plugin" is the right
description of swarmory's product edge and the wrong one for its instrument. dsh is shaped the same way in practice.
Its framework has 400 runtime dependents and its agent loop has 4 (`SP/plugin/read/dsh-core.md:127,134`, read).

Open check that nobody has run. Attack 1's strict profile was tested on one 4-seat, 12-tick scenario on macOS. The
Modal path, the batched protocol and a refusal-equality check across the host (`A:438-440`) are not built.

## Principles applied

| Principle | Choice it changed |
|---|---|
| Attack the Premise | Arch and split both rest the host on one premise: a mechanism is confined by what is in its process's memory. I tested that premise directly, with attacks that use the disk and the environment, before accepting the host as a fix |
| Build the Lever | `AP/probe2.py` and `AP/probe3.py` rerun split's unchanged host under three profiles and write `AP/results2.json`. Every number in Attack 1 comes from them |
| Boundary Discipline | The guard belongs where untrusted code meets the system. ARCH already has that boundary for seats, the Box. So I put the host behind it and did not propose a second sandbox |
| Subtract Before You Add | I withdrew the (a) product tree, the three-tree hash and the kernel-tree loader, because each duplicated something ARCH or split already has |
| Laziness Protocol | Reusing the `process` box profile and the Modal backend for the host is the smallest change that closes Attack 1 |

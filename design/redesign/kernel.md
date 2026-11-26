# Swarmory as a kernel: five primitives, everything else is a program

Premise: a tiny kernel, everything else is userspace. Nothing here is built. Line counts are estimates. Research
claims are taken from the brief and from `research2/architecture.md` and `research2/redteam.md`, which I read; I
opened no papers myself.

## 1. The design in eight sentences

1. The kernel keeps five things per run: an append-only **log** of events on topics, a git **store**, **boxes**
   (sandboxed processes), **capabilities** bound to tokens, and nothing else that is specific to swarms.
2. Every actor is the same kind of thing: a process in a box holding a token. An agent, the gate, the model gateway,
   a trigger, the viewer and an experiment differ only in their command and their capabilities.
3. A capability is a verb and a path prefix: `read log/chat/*`, `push ref/heads/red/*`, `spawn box/job`. A process can
   give a child only capabilities it holds. The kernel checks every syscall against the caller's list.
4. The kernel stamps `seq`, `at` and `by` on every event and writes the `sys/*` events itself. When it runs a command
   on a tree in a clean box, it writes the result. That **attested exit** is the verifier. What to do with a result
   (the gate's policy) is a program.
5. Chat, channels, groups, DMs, issues, pages and claims need no server code. They are topics, plus conventions that
   small scripts and the viewer follow.
6. A run boots from one git tree: the mission plus a `swarm/` folder of programs, scripts, prose and a manifest. The
   tree's hash is in event 1. Only code from that tree can hold capabilities. That is the freeze.
7. To change a mechanism you edit a file in `swarm/` and boot a new run from the new tree. Agents edit the same files
   the same way. A lab run can do it in a loop.
8. Because who-sees-what is a capability table, most communication and topology experiments are a diff to a table,
   not code.

```
            you / an experiment program / a lab agent            (root token of a run)
                               |
   ----------------------------+---------------------------------------  syscalls over HTTP
   KERNEL (about 1300 lines, never changes between experiments)
     log      append(topic, body, expect) / read(after, topics, wait)     seq, at, by stamped by the kernel
     store    git fetch / push filtered by capability; blobs by hash      every ref move logged as sys/ref
     boxes    spawn(cmd, tree, caps, limits) / kill                       sys/spawn and sys/exit written by the kernel
     caps     token -> {name, caps, limits}; a child gets a subset
     runs     boot(tree) -> root token; halt; export
   --------------------------------------------------------------------
   USERSPACE (all of it lives in the boot tree under swarm/, frozen by the tree hash)
     init        reads swarm.toml, spawns every proc with its caps, restarts the dead
     agent.py    the agent loop: one coding harness, turn after turn
     gateway.py  holds provider keys, serves svc/llm, appends spend events
     gate.py     attested check -> policy -> moves main
     trigger.py, dag.py, embargo.py, reporter, viewer ...      one file each
     bin/        submit, claim, wait, send, issue ...          the agents' commands: shell scripts over `sw`
```

## 2. Data shapes

**Event.** One JSON line in `log.jsonl`. The kernel sets the first four keys; the body is free.

```json
{"seq": 412, "at": 1795512345.2, "by": "ada", "topic": "chat/general", "text": "tests/parse pass on ada/lexer", "re": 398}
```

Two body conventions that every program follows: `re` is the seq an event answers, and `text` is what a person reads.

**Capability.** A string `VERB PATH`. `PATH` is a literal or ends in `*` (prefix only, no globs in the middle, so
"is this a subset" is an exact five-line check).

| Verbs | Path root | Example | Checked when |
|---|---|---|---|
| `append`, `read` | `log/TOPIC` | `read log/chat/*`, `append log/to/*` | each append; each event returned by read |
| `fetch`, `push` | `ref/NAME` | `fetch ref/heads/*`, `push ref/heads/ada/*` | git upload-pack hides other refs; pre-receive refuses other refs |
| `spawn`, `kill` | `box/proc`, `box/job`, `box/NAME` | `spawn box/job` | spawn, kill |
| `serve`, `call` | `svc/NAME` | `call svc/llm` | each proxied request |
| `env` | `env/NAME` | `env env/ANTHROPIC_API_KEY` | spawn: which server secrets a box receives |
| `net` | `net/HOST` | `net net/api.anthropic.com` | spawn: the sandbox's network allowlist |
| `boot` | `run` | `boot run` | boot |

**Principal.** What a token resolves to.

```json
{"name": "ada", "run": "r7", "caps": ["read log/chat/*", "..."], "limits": {"until": 1795520000, "usd": 5, "boxes": 2, "events": 20000}, "parent": "init"}
```

**Box spec.** The argument of `spawn`.

```json
{"name": "check-412", "cmd": ["sh", "check.sh"], "tree": ["3f2a1c9", "hidden-tree-sha"], "image": "python:3.12",
 "caps": [], "limits": {"until": "+600"}, "env": [], "where": "sandbox"}
```

- `tree` absent: a **proc**. Its code is the boot tree's `swarm/` folder, mounted read-only. It may carry capabilities.
- `tree` present: a **job**. The trees are laid over each other in order in a clean folder. It gets no token, no
  capabilities and no network. Its command runs as a different user than the runner that reports for it, and every
  process it starts dies with it (today's `worker/check.py` rule, kept).

**The events the kernel writes** (these four, plus `sys/halt` when a run ends and `sys/refused/WHO` when a syscall is refused).

```json
{"topic": "sys/boot", "tree": "9c1e…", "init": ["swarm/init.py"], "limits": {…}, "parent": null}
{"topic": "sys/spawn/gate", "box": "b31", "name": "check-412", "cmd": […], "tree": […], "caps": [], "limits": {…}}
{"topic": "sys/exit/gate", "box": "b31", "name": "check-412", "code": 0, "out": "…last 8 KB…", "blob": "sha of out/ tar", "secs": 41.3}
{"topic": "sys/ref/heads/main", "old": "a1…", "new": "3f…"}
```

`sys/spawn/WHO` and `sys/exit/WHO` are filed under the spawner's name, and `sys/ref/NAME` under the ref's, so reading
them is scoped by the same prefix rule as everything else.

**Run folder.** `runs/ID/{log.jsonl, store.git, blobs/, tokens.json}`. An export is the first three. There is no
config.json and no ledger.jsonl: configuration is `sys/boot` plus the tree, and spend is events on `spend/*`.

## 3. The syscalls

Ten calls over HTTP with a bearer token. The Python client (`swarmory/sys.py`, about 150 lines) and the `sw` command
wrap them one to one.

| Call | Does | Refuses when |
|---|---|---|
| `append(topic, expect=None, **body) -> seq` | Writes one event. With `expect=N`, only if the topic's last event is seq N. | no `append` cap; body over 16 KB; `expect` mismatch (`Conflict`); topic under `sys/` |
| `read(after, topics, wait) -> events, head` | Events after `after` on the topic prefixes asked for and allowed. Blocks up to `wait` seconds when there are none. `head` is the log's last seq. | never; it filters |
| `git fetch` | Smart HTTP. Refs the caller cannot `fetch` are hidden (`uploadpack.hideRefs` set per request). | - |
| `git push` | Pre-receive checks each ref against `push` caps. The kernel appends `sys/ref/NAME`. | no `push` cap on the ref |
| `put(bytes) -> sha`, `get(sha)` | A blob store beside git, for transcripts, uploads and job outputs. Knowing the sha is the right to read it. | over the size limit |
| `spawn(spec) -> box` | Starts a box. Appends `sys/spawn/ME`; when the box ends, `sys/exit/ME`. | caps or limits not a subset of the caller's; a job spec with caps |
| `kill(box)` | Stops a box the caller spawned, or one it has `kill` on. | otherwise |
| `serve(name, port)` | Routes `/svc/NAME/*` to this box, adding the caller's name as `X-Swarmory-Who`. Streams. | no `serve` cap |
| `boot(tree, init, limits) -> run, root token` | Makes a run: log, store seeded from `tree`'s `mission/` as main, and an init proc with every capability in that run. | no `boot` cap; limits above the caller's |
| `me()` | The caller's principal. | - |

Four rules the kernel holds whatever programs do:

1. **Authorship.** `seq`, `at`, `by` come from the kernel. `sys/*` events come only from the kernel.
2. **Attenuation.** A child's capabilities and limits are a subset of its spawner's.
3. **Freeze.** Only a proc (code from the boot tree) carries capabilities. A job never does.
4. **PID 1.** If a live run's init is not running, the kernel starts it again. Everything else that restarts is
   restarted by init.

What is deliberately absent from the kernel: channels, members, groups, mentions, issues, pages, triggers, patterns,
team.toml, the gate, scores, records, the supervisor's restart policy, prompts, harnesses, model providers, prices,
budgets in dollars (the gateway enforces `usd`; the kernel only checks that a child's number is not above its
parent's), verbs, MCP, the viewer, experiments.

### Kernel size

| File | Holds | Lines (estimate) |
|---|---|---|
| `log.py` | append with `expect`, long-poll read, replay and tail repair | 150 |
| `caps.py` | tokens, principals, `covers`, limits | 110 |
| `store.py` | git smart HTTP with hidden refs, the pre-receive check, `sys/ref`, blobs | 220 |
| `box.py` | spawn, kill, reap, tree overlay, the job runner (two users, process group), the local driver | 260 |
| `http.py` | routes, auth, the streaming `/svc` proxy | 240 |
| `runs.py` | boot, halt, recovery after a server restart, export | 150 |
| `drivers/modal.py` | sandboxes on Modal | 180 |
| Total | | about 1310 |

Today the control plane, worker and backends are about 5300 of the repo's 7050 lines.

## 4. How the familiar things become programs or conventions

| Today | Becomes | Server code |
|---|---|---|
| Channel | topic `chat/NAME` | none |
| DM | topic `to/NAME`: everyone may append, only NAME may read | none |
| Group and its private channel | caps `read/append log/chat/red`, `push ref/heads/red/*` on the group's members | none |
| @mention, wake | the agent's driver scans what it reads for its own name and its groups | in `agent.py` |
| Issue | topic `issue/ID`; the board is a fold; claiming uses `expect` | `bin/issue`, about 30 lines of shell |
| Page | topic `page/ID`; the latest event is the page; the history is free | none |
| Trigger | `trigger.py`: follow topics, append text | about 40 lines |
| Facts told to agents | topic `fact/*`: each proc appends its own line at start; the driver puts them in the prompt | one line per proc |
| Gate | `gate.py` with `push ref/heads/main` and `spawn box/job` | about 90 lines |
| Jobs (Harbor evals) | `spawn` of a job with an `image` | none |
| Supervisor | `init.py` follows `sys/exit/init` and respawns | about 90 lines |
| Model gateway and ledger | `gateway.py`: `serve svc/llm`, `env env/*_API_KEY`, appends `spend/WHO` | today's proxy.py and litellm.py, moved |
| Verbs, CLI rows, MCP tools | files in `swarm/bin/`, on every agent's PATH | none |
| Pattern | a layer: a folder merged into the tree before boot | client-side build |
| Viewer | a static page that calls `read` with a token whose only caps are `read log/*`, `fetch ref/*` | none |
| Operator | the principal holding the run's root token | none |
| Extension hooks (the Nov 25 design) | `event`, `tick` -> a proc's own loop; `call` -> capabilities; `deliver` -> read caps plus a relay proc; `prompt` -> `fact/*` | none |

## 5. Writing a program

A program is any executable in `swarm/`. It reads `SWARMORY_URL` and `SWARMORY_TOKEN`. The whole client:

```python
k = connect()
k.me                                   # the principal
k.git(*args, ok=True)                  # git against the run's store; ok=False returns True on a non-zero exit
k.append(topic, expect=None, **body)   # -> seq
k.read(after, topics, wait)            # -> events, head
k.loop(topics, apply, act, every=30)   # replay the log through apply, then call act; repeat per batch or every N s
k.spawn(...), k.kill(box), k.git(*args), k.put(b), k.get(sha), k.serve(name, port), k.boot(tree, init, limits)
```

One rule makes a program correct across a restart: **fold, then act.** `apply(ev)` only updates the program's own
state from events (its own outputs included). `act()` looks at that state for work not yet done and does it. A
restarted program replays the log, finds the same undone work, and does it once. There are no hooks, no load order,
and no purity checker: a program's effects are the events it appended, and they are in the log.

### Mechanism 1: the gate

```python
"""Gate: main moves only to a commit whose check passed in a clean box and beat the record."""
import re
from swarmory.sys import connect, args

k = connect(); me = k.me["name"]
o = args(run=str, frozen="", better="lower", threshold=0.0, hidden=None)   # from swarm.toml
subs, started, exits, done, record = {}, set(), {}, set(), None

def apply(ev):
    global record
    t = ev["topic"]
    if t == "gate/submit":             subs[ev["seq"]] = ev
    elif t == f"sys/spawn/{me}":       started.add(ev["name"])
    elif t == f"sys/exit/{me}":        exits[ev["name"]] = ev
    elif t == "gate/attempt":
        done.add(ev["re"])
        if ev["landed"]: record = ev["score"]

def act():
    for seq, sub in subs.items():
        name = f"check-{seq}"
        if seq in done: continue
        if name in exits: decide(sub, exits[name])
        elif name not in started: check(sub, name)

def check(sub, name):
    frozen = o.frozen.split(",") if o.frozen else []
    if frozen and k.git("diff", "--quiet", "boot", sub["commit"], "--", *frozen, ok=False):
        return attempt(sub, None, None, "changes a frozen path")
    trees = [sub["commit"]] + ([o.hidden] if o.hidden else [])       # hidden files are a ref only the gate can fetch
    k.spawn(name=name, cmd=["sh", "-c", o.run], tree=trees, limits={"until": "+900"})

def decide(sub, exit):
    found = re.findall(r"^SCORE (\S+)$", exit["out"], re.M)
    score = float(found[-1]) if exit["code"] == 0 and found else None
    gain = None if None in (score, record) else (record - score if o.better == "lower" else score - record)
    why = ("the check failed" if score is None else
           "does not build on main" if k.git("merge-base", "--is-ancestor", "main", sub["commit"], ok=False) else
           f"does not beat {record:g}" if gain is not None and gain <= o.threshold * abs(record) else None)
    if not why:
        k.git("push", "origin", f"{sub['commit']}:refs/heads/main")  # only this proc holds push ref/heads/main
    attempt(sub, exit, score, why)

def attempt(sub, exit, score, why):
    k.append("gate/attempt", re=sub["seq"], who=sub["by"], commit=sub["commit"], exit=exit and exit["seq"],
             score=score, prior=record, landed=not why, why=why, credit=sub.get("credit", []))
    k.append(f"to/{sub['by']}", re=sub["seq"], text=f"landed, score {score:g}" if not why else f"not landed: {why}")

k.append("fact/gate", text="main moves only through `submit`; it runs the check on your commit in a clean box.")
k.loop(["gate/", f"sys/spawn/{me}", f"sys/exit/{me}"], apply, act)
```

The agents' command is a file, `swarm/bin/submit`:

```sh
#!/bin/sh
# submit [NOTE]: push HEAD and ask the gate to check it
git push -q origin HEAD:refs/heads/$SWARMORY_NAME/try-$(git rev-parse --short HEAD) || exit 1
sw ask gate/submit commit=$(git rev-parse HEAD) note="$*"      # append, then wait for the event whose re is ours
```

What the kernel guarantees here and what it does not. It guarantees that the `sys/exit` event names the exact trees
and command that ran and was written by the kernel, that no agent could push main, and that `gate/attempt` was
written by the gate proc from the boot tree. It does not know what a score is. Hidden checks, a holdout re-grade,
off-main scoring, quotas, a forecast argument, a dispute and a changed label for "landed" are each an edit to this
file, and the tree hash changes when they are made.

### Mechanism 2: the agent loop

```python
"""One agent: turns of a coding harness. Each turn opens with what changed since the last one."""
import time
from swarmory.sys import connect, args
from harness import load                       # swarm/harness/{claude_code,codex,pi,...}.py: command lines only

k = connect(); me = k.me["name"]
o = args(harness=str, model="", role="", topics="chat/,fact/,gate/attempt,page/")
h = load(o.harness, model=o.model, llm=f"{k.url}/svc/llm", token=k.token)
mine = [f"@{me}"] + [f"@{g}" for g in k.me.get("groups", [])]
state = {"upto": 0, "turns": 0}

def apply(ev):                                 # the driver's own turn events are its only state
    state.update(upto=ev["upto"], turns=ev["n"])

events, _ = k.read(0, [f"turn/{me}"], wait=0)
for ev in events: apply(ev)
if not state["turns"]:
    k.git("clone", "origin", "work")

while time.time() < k.me["limits"]["until"]:
    news, head = k.read(state["upto"], o.topics.split(",") + [f"to/{me}"], wait=0)
    news = [e for e in news if e["by"] != me]
    prompt = h.render(first=not state["turns"], role=o.role, news=news,
                      for_me=[e for e in news if e["topic"] == f"to/{me}" or any(m in e.get("text", "") for m in mine)],
                      main=k.git("ls-remote", "origin", "main"), left=k.me["limits"]["until"] - time.time())
    code = h.turn(prompt, cwd="work", resume=state["turns"] > 0)
    ev = {"upto": head, "n": state["turns"] + 1, "code": code, "trace": k.put(h.transcript())}
    k.append(f"turn/{me}", **ev); apply(ev)
```

An idle agent runs `swarm/bin/wait` inside its turn, which is `sw read --wait 240 to/$SWARMORY_NAME` plus the
mention filter. Messages between tool calls are the harness's own hook calling `sw read`. So waking, turn shape,
fresh-context resets (`resume=False` from the record commit), and the prompt are all in files an experiment can swap.
A member that spawns its own sub-agents is this same file given `spawn box/proc`: it can hand each child only a
subset of what it has.

### Mechanism 3: a board of claimable, separately checked statements

The brief records that the FLT formalization succeeded only once agents worked off a DAG of claimable, separately
checkable statements. Here that is one topic per node, `expect` for the claim, and one attested job per node.

```sh
#!/bin/sh
# swarm/bin/claim NODE: take an open node whose needs are proved
last=$(sw last node/$1)
[ "$(echo "$last" | jq -r .state)" = open ] || { echo "$1 is $(echo "$last" | jq -r '.state + " by " + .by')"; exit 1; }
sw append node/$1 --expect "$(echo "$last" | jq .seq)" state=claimed || { echo "someone claimed $1 first"; exit 1; }
```

```python
"""DAG: a node is proved when its own check passes on the claimant's commit. A stale claim reopens."""
import time
from swarmory.sys import connect, args
k = connect(); me = k.me["name"]; o = args(lease=1800)
nodes, started, exits, seen = {}, set(), {}, {}

def apply(ev):
    t = ev["topic"]
    if t.startswith("node/"):
        n = nodes.setdefault(t[5:], {}); n.update(ev)             # latest event is the node's state
        if ev["state"] == "open" and "check" in ev: n["spec"] = ev
    elif t == f"sys/spawn/{me}": started.add(ev["name"])
    elif t == f"sys/exit/{me}":  exits[ev["name"]] = ev
    seen[ev["by"]] = ev["at"]                                     # any event by a member counts as alive

def act():
    for id, n in nodes.items():
        name = f"node-{id}-{n['seq']}"
        if n["state"] == "done" and name in exits:                # the claimant said done; the job has finished
            ok = exits[name]["code"] == 0
            if ok: k.git("push", "origin", f"{n['commit']}:refs/heads/proved/{id}")
            k.append(f"node/{id}", state="proved" if ok else "open", re=n["seq"], exit=exits[name]["seq"])
        elif n["state"] == "done" and name not in started:
            k.spawn(name=name, cmd=["sh", "-c", n["spec"]["check"]], tree=[n["commit"]], limits={"until": "+1200"})
        elif n["state"] == "claimed" and time.time() - seen.get(n["by"], 0) > o.lease:
            k.append(f"node/{id}", state="open", why=f"{n['by']} went quiet")

k.loop(["node/", "turn/", f"sys/spawn/{me}", f"sys/exit/{me}"], apply, act, every=60)
```

Who may write `state=open` with a `check` (a planner, every agent, or only the operator) is a capability on
`append log/node/*`, not code. The brief's finding that orchestrators hurt on search and planners help on
decomposable builds becomes an arm that differs in one line of the manifest.

### Two short ones

Embargo: agents hold no `read log/gate/attempt`; a relay publishes later.

```python
def apply(ev): (held if ev["topic"] == "gate/attempt" else out).__setitem__(ev.get("re", ev["seq"]), ev)
def act():
    for seq, ev in held.items():
        if seq not in out and time.time() - ev["at"] > o.delay:
            k.append("chat/results", re=seq, text=f"{ev['who']} scored {ev['score']}", commit=ev["commit"])
```

An experiment: a program that holds `boot run`. It can run on your laptop with the server's root token, or inside a
lab run with a budget.

```python
for mission, arm, i in cells(o.file):                      # missions x arms x repeats
    dir = out / mission / arm / str(i)
    if (dir / "log.jsonl").exists(): continue              # the results folder is the only state
    run = k.boot(tree=build(mission, arms[arm]), init=["swarm/init.py"], limits=arms[arm]["limits"])
    run.loop(["sys/halt"], lambda ev: None, lambda: None, until="sys/halt"); run.export(dir)
print(table(measure(d) for d in out.glob("*/*/*")))        # measures are folds over log.jsonl
```

## 6. What a person writes, composition, freeze, and editing

### A mission

```
missions/kernel/
  BRIEF.md   check.sh   src/…          the mission; becomes main
  swarm.toml                            optional
```

```toml
use = ["discovery", "reporter"]         # layers from swarmory's std/ or a path

[[proc]]
role  = "member"                        # a role is a named cap list defined by a layer
cmd   = ["agent.py", "--harness", "claude-code", "--model", "claude-sonnet-5-5"]
count = 4
group = "red"

[gate]                                  # a table named X is the options of proc X, and loads it
run = "sh check.sh"
frozen = "check.sh,tests"
```

`swarmory start missions/kernel --team claude-code=4 --use discovery --hours 1 --budget 10` is still the whole
command. It does three client-side steps:

1. **Build.** Merge the layers (std, each `use`, the mission's swarm.toml, the arm's) with one rule: lists
   concatenate, a later scalar wins, two layers at the same level that disagree are an error. Expand roles and
   `{name}`/`{group}` into capability lists. Write one git tree: `mission/` and `swarm/{swarm.toml, *.py, bin/,
   prose/, skills/}`.
2. **Boot.** `boot(tree)`. Event 1 carries the tree hash.
3. **Print the viewer link**, which is a read-only token.

The built manifest is plain and complete, so a reader sees every right every process has:

```toml
[[proc]]
name = "ada"
cmd  = ["agent.py", "--harness", "claude-code", "--model", "claude-sonnet-5-5"]
where = "sandbox"
caps = ["read log/chat/general", "append log/chat/general", "read log/chat/red", "append log/chat/red",
        "read log/to/ada", "append log/to/*", "read log/fact/*", "read log/gate/attempt", "append log/gate/submit",
        "append log/turn/ada", "fetch ref/heads/*", "push ref/heads/red/*", "call svc/llm", "spawn box/job"]
limits = {usd = 2.5, boxes = 2}
```

### A layer (what a pattern is now)

```
std/discovery/
  swarm.toml       procs, roles, options
  conference.py    a proc, if the layer needs one
  bin/             commands its agents get
  prose.md         added to the agents' first prompt
  skills/
```

### Freeze

| Fact | Mechanism |
|---|---|
| The code of every mechanism is known | the boot tree's hash in `sys/boot`; `swarm/`'s subtree hash names the architecture apart from the mission |
| It cannot change during a run | only procs carry capabilities, and a proc's code is the boot tree, mounted read-only |
| Options cannot change silently | options are in the tree. A value an operator changes mid-run is an event the proc folds (`gate/option`), so it is in the log |
| Agents do not read the mechanisms | they have no `fetch ref/boot`. Granting it is an arm |
| Two runs are comparable | same `swarm/gate.py` hash and same check; `compare` refuses to pool arms that differ there |

### Editing between runs, by people and by agents

| Route | How |
|---|---|
| A person or their coding agent | edit files under `std/` or the mission's `swarm/`, start again. There is no reload and no plugin registry. |
| Test before spending | `swarmory replay EXPORT gate.py` runs the program against an exported log with a fake kernel (about 60 lines in the client) and prints where its appends and spawns differ from what the old one did. This is a counterfactual on real traffic at no model cost. |
| The team proposes | a `retro` layer gives agents `push ref/next/*` in the last minutes. They push changes to `swarm/`. You diff and boot from one. |
| A lab run | the agents' main *is* a `swarm/` tree. Its gate is a proc with `boot run` and a budget: it boots child runs from each submitted tree on fixed missions and scores the tree by their results. Design search then uses the same gate, records and credit as any other mission. |

## 7. Capability and security model

| Threat | What stops it |
|---|---|
| An agent forges a result or a message from another | `by` is stamped from the token; `sys/exit` is written only by the kernel |
| An agent moves main or another group's branch | no `push` capability on that ref |
| An agent reads a private channel or an embargoed result | `read` filters events; `fetch` hides refs |
| An agent gives itself or a child more rights | attenuation: subset check on spawn |
| Checked code reports its own score or steals a token | a job has no token; it runs as another user than its runner; its process group is killed |
| An agent rewrites a mechanism mid-run | procs run only boot-tree code; the tree is read-only in the box |
| A program from a pattern reads provider keys | only a proc with `env env/NAME` receives a secret; in std that is the gateway alone |
| Runaway spend or log flooding | `limits`: `until` (the kernel kills the box), `boxes`, `events`, and `usd` (the gateway refuses) |
| A lab agent boots unlimited runs | `boot` takes limits that must fit inside the caller's remaining ones |

Trust levels are three, and each is one sentence. The kernel is trusted. Boot-tree procs are trusted as far as their
capabilities, which the built manifest lists in full. Everything else (the model's actions, job code) is untrusted
and holds either an agent's capabilities or none.

## 8. What this buys research

| Variable from the research | What changes | Kind of change |
|---|---|---|
| Who sees whose attempts and notes (the brief: visible history anchors and herds) | `read` caps on `gate/attempt`, `chat/*`; `fetch` caps on other groups' refs | manifest |
| Delayed or filtered sharing | a relay proc | 15 lines |
| The label on accepted work (the brief: an "accepted" label spreads reward hacking) | one string and one field in `gate.py`, or withhold `gate/attempt` and relay only scores | 1 line or a cap |
| Flat team, groups, competition | names, group caps, ref prefixes | manifest |
| Planner, orchestrator, sub-teams | `append log/node/*`, `spawn box/proc` on one member | manifest |
| Claimable, separately checked work | `dag.py` and `bin/claim` | above |
| Verifier policy: threshold, holdout, hidden paths, off-main scoring, dispute, quota | `gate.py` | file |
| The agent loop: wake rule, reset, fresh context, prompt | `agent.py` | file |
| Model and harness mix, specialization | `[[proc]]` entries | manifest |
| Solo best-of-N at matched budget (the brief: compute-matched baselines erase most gains on reasoning) | an arm with one member; the same `limits` shape applies to every arm and is in `sys/boot` | experiment file |
| Cost on every axis (`redteam.md` section 4: do not pick one unit) | `spend/*` (tokens, usd), `sys/exit.secs`, count of `gate/attempt`, `turn/*` are all in the one log | fold |
| Regrading the best submission (`redteam.md` section 8: max over noisy checks is biased up) | a client program re-spawns the job for each landed attempt in a fresh run and compares with the attested `sys/exit` | 20 lines |

Measurement reads one file. `measure(log) -> dict of numbers`, and a layer can ship its own beside its proc.

## 9. Deleted from today

| File or concept | Lines today | Fate |
|---|---|---|
| `control_plane/team.py` (members, channels, issues, pages, mentions, read marks, wait) | 687 | deleted; topics, `bin/` scripts, the driver |
| `control_plane/verbs.py`, `mcp.py` | 641 | deleted; `bin/` files. An MCP server, if wanted, lists `bin/` |
| `control_plane/swarm.py`, `policy.py` | 307 | deleted; the built manifest and capabilities |
| `control_plane/gate.py`, `jobs.py`, `worker/check.py` | 579 | `gate.py` proc (90) plus the kernel's job runner |
| `control_plane/supervisor.py` | 163 | `init.py` (90) |
| `control_plane/proxy.py`, `litellm.py` | 621 | moved to userspace as `gateway.py`, unchanged in substance |
| `control_plane/server.py`, `runs.py`, `traces.py` | 1063 | the kernel's `http.py`, `runs.py`; traces are blobs named by `turn/*` events |
| `worker/agent.py`, `harness/*` | about 1080 | `agent.py` proc and `harness/` in std |
| `cli.py` | 899 | about 250: `start` (build, boot), `sw` (the syscalls), `export`, `replay` |
| `config.json`, `ledger.jsonl`, `swarmory-refs.json`, the pre-receive rule file | - | `sys/boot`, `spend/*`, capabilities |
| `record` events, patterns' `swarm.toml` vs `team.toml`, `with_patterns` special cases, `--jobs`, `--grant` | - | `gate/attempt`, one manifest, one merge rule, `spawn box/job`, `env` caps |
| The Nov 25 extension design's five hooks, loader and purity checker | not built | not needed |

Rough total after: kernel 1300, std userspace 2400 (gateway 600, agent and harnesses 700, viewer 350, the rest under
100 each), CLI and client 400. About 4100 against 7050, with the part that must not change at 1300.

## 10. Order of work

Each step ends in a real run, not a unit suite.

1. `log.py`, `caps.py`, `append`/`read`, `sw`. Port chat, DMs, issues and pages to topics; the viewer folds in the
   browser. Delete `team.py` and `verbs.py`. Run tests/golf with peers.
2. `spawn` with jobs and attested exits. Write `gate.py`. Delete `gate.py`, `jobs.py`. Run golf with discovery and
   compare records with a run on today's code.
3. Procs, `init.py`, the build step and the boot tree. `agent.py` becomes a proc. Delete the supervisor, `swarm.py`,
   the pattern loader.
4. `serve`/`call`. Move the gateway out. One real test: kill the gateway mid-run and see init restart it with no
   lost spend rows.
5. Nested `boot`, `experiment.py`, `replay`. First experiment: solo pool against a flat team at matched limits.
6. `dag.py` on a Lean mission; then a lab run.

## 11. Risks and what I am unsure of

| Risk | Why it is real | What I would do |
|---|---|---|
| The kernel does not make a run valid by itself | The gate's policy is userspace, so a bad `gate.py` yields a bad run that the kernel accepts. The Nov 25 design kept the gate in the core for this reason. | Ship one std `gate.py`, compare by its hash, and keep the kernel's claim narrow: authorship, order, attenuation, attested execution. A regrade tool audits any run from `sys/exit` alone. |
| No synchronous refusal | Today a verb refuses a bad request. Here anything the caps allow is appended, and a proc answers after. Malformed events stay in the log, and `submit` waits a round trip. | `bin/` scripts validate before appending; folds ignore events they cannot read; `sw ask` hides the wait. Expect some confusion in early runs. |
| Git objects leak across hidden refs | One object store per run. An agent that learns a hidden commit's sha can push a ref that points at it and fetch it back. | Keep shas of embargoed commits out of readable topics (the relay above posts scores, and commits only on release). A true fix is a quarantined object store per principal, which I have not designed. |
| Host procs are not sandboxed like agents | Procs run beside the kernel as another user, for latency and cost. Locally everything runs as you, as today. `net` is enforced only for sandboxes. | Treat layers like dependencies: review them. `where = "sandbox"` is available for any proc at the price of one sandbox each. |
| The 1300-line estimate | Streaming proxy, git smart HTTP and the Modal driver are where today's lines went. The current `server.py` alone is 473. | If the gateway cannot leave the kernel without hurting streaming, the kernel is about 1900. Still fixed between experiments. |
| A process per mechanism | Six to ten small Python processes per run, each replaying the log at start. Fine at 10^5 events; not measured beyond. | Snapshots can be a client-library feature later. Do not add them now. |
| Capability lists are long | The built manifest for 12 agents is a few hundred lines. A wrong prefix silently hides a channel. | Roles keep the written form short; `swarmory start --dry` prints a who-reads-what table; the viewer shows refusals (`sys/refused` events) so a missing cap is visible in the first minute. |
| Prefix-only patterns will feel tight | `dm/ada/*` works; "every topic ending in /ada" does not. | Design topic names root-first (`to/NAME`, `chat/GROUP`). Refuse to add globs. |
| Mid-run steering | An operator with the root token can append anywhere and spawn anything. That breaks comparability. | It is all in the log under `by: operator`; `measure` reports the count, and experiments drop runs where it is not zero. |
| Rewrite size | This replaces most of 7000 working lines that have been through red-team audits (the gate's seed pinning, `.gitattributes` freeze, the process sweep). | The order above keeps a runnable system at each step, and the audited job runner moves into `box.py` unchanged. Each fix in the git log since the audits becomes a line in a checklist for `gate.py`. |
| Forking a run from a prefix of its log | It looks free (state is log + store + blobs) and would give counterfactual replays. Harness conversations do not restore cleanly from transcripts. | Left out. Worth one experiment after step 5. |

## 12. Relation to pi

| pi | Here |
|---|---|
| An extension is a function given `pi` | A program is a process given a token |
| `pi.on(event)` | `k.loop(topics, apply, act)` |
| `registerTool`, `registerCommand` | a file in `bin/` |
| `appendEntry` to the session log | `append` to the run log |
| A package | a layer folder |
| `/reload` | boot a new run from the edited tree |
| Extensions run in pi's process with its rights | Programs run in their own process with listed rights, because here several of them are adversaries of each other |

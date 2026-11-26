"""Builds body.html for the swarmory architecture page from ARCH.md and diagrams.md content."""
import html
import re
import sys

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
import svgs  # noqa: E402

E = html.escape


def md(s):
    """Escape, then turn `code` spans into <code>."""
    out = E(s, quote=False)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", out)


class Raw(str):
    pass


def cell(c):
    return c if isinstance(c, Raw) else md(c)


def table(heads, rows, num=()):
    h = "".join(f"<th>{E(x)}</th>" for x in heads)
    body = []
    for r in rows:
        tds = "".join(f'<td class="num">{cell(c)}</td>' if i in num else f"<td>{cell(c)}</td>"
                      for i, c in enumerate(r))
        body.append(f"<tr>{tds}</tr>")
    return f'<div class="wrap"><table><thead><tr>{h}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'


def tag(kind, text):
    return Raw(f'<span class="tag {kind}">{E(text)}</span>')


def p(s, cls=None):
    c = f' class="{cls}"' if cls else ""
    return f"<p{c}>{md(s)}</p>"


def details(summary, inner):
    return f"<details><summary>{E(summary)}</summary>{inner}</details>"


STYLE = """<style>
.toc{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:.88rem}
.toc a{text-decoration:none}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px;display:grid;gap:2px}
.stat b{font:600 1.45rem/1.2 var(--sans);color:var(--fg)}
.stat span{font-size:.82rem;color:var(--muted)}
.tag.core{background:var(--accent-soft);color:var(--accent)}
.tag.trusted{background:var(--bad-soft);color:var(--bad)}
.tag.out{background:var(--bg);color:var(--muted);border:1px solid var(--line)}
details{background:var(--panel);border:1px solid var(--line);border-radius:10px;min-width:0}
details>summary{cursor:pointer;padding:12px 16px;font-weight:600}
details>.wrap{border:0;border-top:1px solid var(--line);border-radius:0 0 10px 10px}
details>p{padding:0 16px 14px}
h3{margin-top:8px}
.chart .h{font-family:var(--sans);font-size:12px;font-weight:600;fill:var(--fg)}
.chart .r{font-family:var(--sans);font-size:12px;font-weight:600;fill:var(--muted)}
.chart .rk{fill:var(--accent)}
.chart .d{font-size:10.5px;fill:var(--muted)}
.chart .m{font-size:11px;fill:var(--fg)}
.chart .em{fill:var(--accent);font-weight:500}
.chart .bn{font-size:10px;font-weight:600;fill:var(--fg)}
.chart .core{fill:var(--accent-soft);stroke:var(--accent);stroke-width:1.2}
.chart .tr{fill:var(--bad-soft);stroke:var(--bad);stroke-width:1.2}
.chart .out{fill:var(--bg);stroke:var(--muted);stroke-width:1.1}
.chart .st{fill:var(--good-soft);stroke:var(--good);stroke-width:1.2}
.chart .lab{fill:var(--accent-soft);stroke:var(--accent);stroke-width:1.1}
.chart .in{fill:var(--good-soft);stroke:var(--good);stroke-width:1.1}
.chart .fact{fill:var(--bg);stroke:var(--muted);stroke-width:1.1}
.chart .dash{stroke-dasharray:5 3}
.chart .outbar{fill:var(--line);stroke:var(--muted);stroke-width:1.1}
.src{display:block;margin-top:4px;font-size:.8rem;color:var(--muted)}
.chart .rg{fill:none;stroke:var(--muted);stroke-width:1.3;stroke-dasharray:6 4}
.chart .rg-k{fill:none;stroke:var(--accent);stroke-width:1.4;stroke-dasharray:6 4}
.chart .ln{fill:none;stroke:var(--muted);stroke-width:1.4}
.chart .ahd{fill:var(--muted);stroke:none}
.chart .bdg{fill:var(--panel);stroke:var(--fg);stroke-width:1.1}
.chart .band{fill:var(--bg);stroke:none}
.chart .life{fill:none;stroke:var(--muted);stroke-width:1;stroke-dasharray:2 4}
.chart .ln-log{fill:none;stroke:var(--accent);stroke-width:1.6}
.chart .sep{fill:none;stroke:var(--accent);stroke-width:1.2;stroke-dasharray:6 4}
.chart .ref{fill:none;stroke:var(--fg);stroke-width:1.2;stroke-dasharray:4 3}
.chart .optc{fill:var(--panel);stroke:var(--muted);stroke-width:1.3}
#data .chart svg{min-width:680px}
#flows .chart svg,#system .chart svg{min-width:680px}
</style>
"""

out = [STYLE, "<main>"]
A = out.append

# ---------------------------------------------------------------- header
A("""<header style="display:grid;gap:12px">
<span class="eyebrow">Architecture of record</span>
<h1>Swarmory architecture</h1>
<p class="lede">The tournament picked proto/unified with twelve grafts. This page compares that pick with legion and
msgboard, keeps swarmory's own goals in view, and shows what we build. Every number comes from ARCH.md.</p>
<nav class="toc"><a href="#decision">Decision</a><a href="#compare">legion and msgboard</a><a href="#system">System</a>
<a href="#components">Components</a><a href="#data">Data shapes</a><a href="#flows">Flows</a>
<a href="#extend">Extension</a><a href="#deleted">Deleted</a><a href="#plan">Build plan</a>
<a href="#experiments">Experiments</a><a href="#open">Open decisions</a></nav>
</header>""")

def comp_table(rows, num=()):
    out = []
    for name, does, runs, file, lines, src, tier in rows:
        if not file:
            out.append([name, "", "", lines, ""])
            continue
        out.append([Raw(f"{cell(name)}<span class=\"src\">{md(file)}</span>"),
                    Raw(f"{cell(does)}<span class=\"src\">From {md(src)}</span>"), runs, lines, tier])
    return table(["Component", "Does", "Runs in", "Lines", "Tier"], out, num=(3,))


# ---------------------------------------------------------------- 1 decision
A('<section id="decision"><h2>The decision</h2>')
A("""<div class="verdict"><span class="eyebrow">In five sentences</span><ul>
<li><b>Build the tournament's base</b>, proto/unified with the twelve grafts, deletions first. Neither legion nor msgboard
has a gate during the run, a condition identity, a holdout, a replayable log or a mechanism seam, and those five things are
swarmory's center.</li>
<li><b>The center</b> is one fsynced, locked, keyed log of facts, a judge that runs each candidate in a no-network box and
compares answers in its own process, four pure researcher hooks (<code>sees</code>, <code>wakes</code>, <code>refuse</code>,
<code>emit</code>) on a kernel tick, and a lab that hashes conditions and compares a team with solo best-of-k at equal
spend.</li>
<li><b>Real work comes back</b> by porting main's harness drivers, turn loop, gateway, box backends and viewer onto that
kernel. A thin Claude Code slice on the subscription comes right after the judge step.</li>
<li><b>legion and msgboard contribute 28 ideas</b>, each reimplemented in a few lines, and nothing as code or as a
dependency.</li>
<li><b>Two reuse proposals are rejected.</b> Harbor is not the box layer and msgboard is not the human board. Steering is
<code>op.*</code> facts through the one verb table. The box seam is a port of main's backends with a fail-closed network
rule.</li>
</ul></div>""")
A("""<div class="stats">
<div class="stat"><b>890</b><span>core lines, eight files in <code>kernel/</code></span></div>
<div class="stat"><b>650</b><span>trusted tier lines, about 850 after step 9</span></div>
<div class="stat"><b>833</b><span>unified's kernel today, seven files</span></div>
<div class="stat"><b>4</b><span>researcher hooks on a kernel tick</span></div>
<div class="stat"><b>11</b><span>build steps, each with a check</span></div>
</div>""")
A("<h3>Swarmory's goals, which legion and msgboard do not share</h3>")
A(table(["#", "Goal", "What it demands of the design"], [
    ["1", "A research instrument for swarm designs",
     "Two runs that differ in one design choice are comparable. Condition hash, replicates, solo best-of-k at equal cost, sealed holdout, cost vector."],
    ["2", "A sound gate", "Scores come from a judge the agents cannot influence. A forged record poisons the run."],
    ["3", "A product that gets real work done", "A mission is BRIEF.md plus a check. Run locally or on Modal, watch and steer in a viewer."],
    ["4", "Any harness", "Claude Code, Codex, pi, Deep Agents and others. Claude subscription first."],
    ["5", "Small, editable core", "A researcher adds a mechanism in a few dozen lines without touching the core. Delete before adding."],
    ["6", "Restart and replay", "A run survives a crash with no duplicated effects, and can be replayed and audited."],
]))
A("<h3>What this round changes against the tournament proposal</h3>")
A(p("Most rows change the tournament proposal of this round. Rows 1, 4, 17 and 18 also change unified's code."))
A(table(["#", "Change", "Replaces", "Why"], [
    ["1", "Log contract. Payload hash refused on mismatch, fsync before notify (F_FULLFSYNC on macOS, group commit per batch), `flock`, torn-tail truncate in place. The `expect` CAS is deleted.",
     "Graft 1 named only the hash. Unified returns the stored event for a reused key.", "Unified's log faults"],
    ["2", "A fact's `group` is derived at the door from its subject. A verdict takes the attempt's group.", "The author's group", "The proposal's embargo example leaked verdicts with group `None`"],
    ["3", "A group's line defaults to its name. A mechanism that declares `separates` needs each separated group to own its line, checked at load.", "Refs follow facts over a shared line", "A shared tip would carry the other group's commits (inferred)"],
    ["4", "The secret is durable and outside every box. Token is HMAC(secret, seat, session n). Kernel URL fixed in `boot.json`.", "Secret in memory. Unified writes it into the run folder.", "An in-memory secret voids every re-adopted box after a restart"],
    ["5", "The condition hash is identity only. Git sha, dirty bit, harness CLI version, model snapshot and agent-facing code hashes are provenance.", "Git sha in the hash", "A sha in the hash orphans every paid replicate on any commit"],
    ["6", "Row flags in two tiers, exclude and caveat.", "Any flag excludes", "That removed every local and command-form row"],
    ["7", "`unscored` only for judge-side faults. A candidate timeout or crash is a failed attempt.", "Timeout gives `unscored`", "Otherwise an agent can delete its own replicate"],
    ["8", "Metrics are the closed set `pass`, `fraction`, `bytes`. `bytes` counts every blob except one component-matched frozen list. Symlinks refused.", "`seconds`, `cases`", "Golf's prefix bug, and `pass` was undefined"],
    ["9", "Two mission forms. Data is the default and the only one with a gate-soundness claim. Command uses judge-held tests and per-case results, carries `gate_custom` and makes no soundness claim.", "A gate program as escape hatch", "Real repos and Harbor imports cannot all be cases"],
    ["10", "The clock is a kernel `sys.tick` from a named driver, `wall(period)` or `lockstep`. Driver and period are in the condition.", "Tick as a count of turn ends", "A turn-count tick scales with team size and can deadlock"],
    ["11", "The real-agent slice is step 5, right after the judge and box.", "Real agents at step 8", "Spend waits for a sound gate, and no later"],
    ["12", "Steering is built. `op.steer` and `op.stop` facts go through the one verb table. The viewer is a pure reader with a steer box.", "Steering named, no verb", "Goal 3 names watching and steering"],
    ["13", "The trusted tier (gateway, launcher, backends) is counted and reported beside the core.", "Core only", "An agent could game the run through the gateway"],
    ["14", "One Box seam of four verbs with `Net = none | allow-list`, fail closed, ported from main.", "Harbor environments as the box", "Harbor has no list or adopt"],
    ["15", "Pushes are facts (`a.push`) written by the pre-receive hook.", "Push and fetch, no fact", "A crash rebuild of view repos becomes a fold"],
    ["16", "Act keys are (seat, session, turn n, harness tool-call id or ordinal), computed by the CLI.", "Recorded acts, no key", "A resumed turn must not duplicate a submit"],
    ["17", "The `cached` field and the check memo cache are removed. A refusal's kind, text and timing depend only on facts delivered to that seat.", "Unified's judge memo", "Side channels past `sees`"],
    ["18", "`ask` resumes an unfinished replicate.", "Unified's `ask` deletes it", "Deletes paid work"],
]))
A("<h3>Rulings where the three judges split</h3>")
A(table(["Question", "Ruling", "Why"], [
    ["`dirty` bit", "caveat", "The core's AST hash is in the condition, so a dirty core is already a new condition. The agent-facing rest is AST-hashed into provenance, and `mixed_provenance` catches arms that differ there."],
    ["`steered`", "exclude", "Two steered runs got different interventions. No pooling rule makes them one condition. They stay visible as product rows."],
    ["How caveat rows pool", "within a cid, and every claim names each caveat and its count", "Real differences such as box kind and mission form are in the cid already. Partitioning by `session_restarted` would condition on an outcome."],
    ["Local rows", "box kind in the cid, no flag", "Local and Modal rows then never pool. Which box kinds may carry a soundness claim is printed on the claim."],
    ["Harness CLI version, model snapshot", "provenance, CLI pinned per experiment, `mixed_provenance` caveat", "Claude Code updates often. Hashing it orphans replicates the way the git sha did. Left open for the owner."],
    ["`session_restarted`", "caveat", "A restart is how the system behaves under real harnesses. Excluding it biases toward runs that did not crash."],
    ["Box verbs", "`start`, `exec`, `live`, `stop`. Preflight lives in the launcher.", "The judge needs `exec` to send cases. Preflight is a launch check, not a box verb."],
    ["`describe`", "the mechanism factory's docstring, formatted with its params", "No new API. `guide.py` reads `__doc__`."],
    ["Knockouts", "a `sees` mechanism comparing `run.draw(seq, seat)` with its own param p", "The set is computed, not stored. p is already in the hashed design."],
    ["Viewer steer box", "yes, through the same verb table", "Goal 3 says watch and steer in a viewer."],
    ["Trusted tier size", "650, so core 890 plus trusted 650 is 1,540. About 850 trusted after step 9.", "Sum of the component budgets."],
]))
A("</section>")

# ---------------------------------------------------------------- 2 compare
A('<section id="compare"><h2>What we took from legion and msgboard, and what we did not</h2>')
A(p("legion is a controller that runs pi agents in Harbor trials around an external board. msgboard is a message board "
    "server on one SQLite file. Neither judges work during a run or hashes a condition. Both have sound small ideas, and "
    "we take those ideas as a few lines each. legion ships no license file. msgboard is Apache-2.0."))
A(table(["Dimension", "legion", "msgboard", "swarmory today (main)", "We build"], [
    ["Source of truth", "Mutable SQLite rows. Events never folded. 60 s bucket snapshot. In-memory admission overlay and wake queue.",
     "One SQLite file, mutable rows, commit before reply, payload-hashed keys.", "`log.jsonl` folded by one `apply()`, plus `ledger.jsonl` and a mutable `config.json`.",
     "One `log.jsonl` keyed by (by, kind, key) with payload hash, fsync before notify, `flock`, torn-tail truncate. State is a fold."],
    ["Coordination", "External board, operator-side poller. Wake settle 2 s, cap 10 s, `min_gap`, `wake.max` apart from rounds. Comms budget in a per-host proxy.",
     "Long-poll per agent, membership tables, a reason per item, jittered wall-clock coalescing.", "Channels, DMs, issues. Recipients logged at post. `SETTLE` and `IDLE` literals.",
     "Facts with `to`. `sees` and `wakes` are pure on ticks. A delivery is (tick, reason). Wake rule and comms budget are mechanisms. Per-seat inbox heaps."],
    ["Allocation", "One task copy per agent, no claims, peer approval in prose, closed `REASONS` for spawn.", "None", "Issues with assignees, no lease expiry.",
     "Targets as data, path fold, leases keyed by (line, target) as a `refuse` rule, closed refusal kinds counted in the row. A separated group owns its line."],
    ["Runtime, harness", "Pi only. A Harbor Trial is the agent's lifetime. Generated tool section.", "Launches nothing. Generated guide.", "Five drivers plus `Command`, one headless session per turn, mid-turn hook.",
     "Port main's drivers and turn loop. `sys.session` facts. Act keys from tool-call ids. Generated, hashed guide."],
    ["Trust boundary", "Provider key in the agent container. Proxy custody of the board token. Local containers Linux only.", "Bearer token in agent env. 404 for hidden.",
     "Keys stay in the server gateway. Local agents run as the operator. Modal sandbox with an allow-list.",
     "Log, secret, `private/` and keys outside every box. Durable secret, token per box incarnation, fail-closed box seam, one 404. Launch refuses keys in a box env."],
    ["Gate", "Verifier once at Trial end. Success only from the worker channel. Holdout is a prompt line.", "None",
     "main has no gate. proto/evolve adds a pre-receive gate whose check worker scrapes the last `SCORE` line.",
     "Judge on every submit. Missions as data, answers compared in the judge, closed metrics, sealed holdout graded k times. Command form flagged `gate_custom`."],
    ["Spec, extensibility", "Strict `extra=\"forbid\"` YAML with `${VAR}`. World service as extension. `{git_sha, dirty}` recorded, not hashed.", "No spec. One frozen `Limits` dataclass.",
     "Mission folder, no mechanism seam, harness registry.", "Strict schemas for mission, design and experiment. cid is identity only. Four hooks. `Limits` hashed. `try` and `new`."],
    ["Durability, restart", "60 s loss window. Incarnation fence optional.", "Commit before ack. `flock`. SIGKILL test passes.", "fsync except four kinds. Tail repair. Workers re-adopted by pid and start time.",
     "fsync before notify, `flock`, durable secret, re-adoption, recorded acts, `ask` resumes, Modal Volume commit per tick with gap detection."],
    ["Infrastructure", "Slurm, HF Jobs, Spaces behind a four-method client.", "One process, SQLite, load shedding, load report with a limiter per number.",
     "Local process groups. Modal sandboxes tagged `{run, role, id}`, timeout at deadline plus grace, one server container.",
     "Local (process or Docker) and Modal behind the Box seam. One server per run folder. Load report in msgboard's form."],
    ["Inference, cost", "Key in the container, harness-reported tokens, $15/$75 default.", "None",
     "Gateway in the server, subscription signing, budget checked before each call with a reservation, unpriced is null, live LiteLLM prices.",
     "The gateway is the only source of model charges, a separate process that holds keys and reports raw usage. Four token kinds. `meter.hold` then `meter.charge`, priced from rows pinned in `boot.json` and the cid. A broken stream is null."],
    ["Observability", "Status verdict, sampled rollups, hosted dashboard.", "Comms measures with censoring, null never zero. 6,338-line chat dashboard.",
     "main has a 2,121-line `view.html` polling a feed. proto/evolve adds a Records chart.",
     "Lab row and `versus`. `status` verdict as a fold. Comms columns. The viewer is a pure reader with \"as seen by SEAT\" and a steer box."],
    ["Ease of use", "Two HF tokens, a Space, Linux.", "`demo` with no model and no token, which fails loudly.", "Skill-driven install, `--dry-run`.",
     "Skill rewritten. `swarmory try` with no arguments. A `new` scaffold. A folder with BRIEF.md and a check still starts a run."],
]))
A("<h3>Taken, as ideas reimplemented in a few lines</h3>")
L, B = tag("core", "legion"), tag("keep", "msgboard")
A(table(["Idea", "From", "Lands in", "Lines"], [
    ["Wake rule with settle, minimum gap and a wake cap apart from the round budget, on ticks, logged when it fires", L, "`mechanisms/wake.py`, the default `wakes`", "20"],
    ["Notice digest in the next prompt instead of a wake", L, "`mechanisms/digest.py`, optional", "20"],
    ["Comms budget with refusal text for the model, enforced at the door", L, "`mechanisms/comms.py`", "25"],
    ["Closed refusal reasons as data, counted per kind in the row", L, "`door.py`, `judge.py`, `lab.row`", "10"],
    ["Status verdict ok, degraded or failing with reasons. Exit 1 on failing. Claimed but not judged is degraded.", L, "`lab.status`, a fold", "40"],
    ["Strict spec parse. An unknown key is a refusal naming its path.", L, "lab and door", "30"],
    ["`{git_sha, dirty}` as provenance, not hashed", L, "`boot.json`, row", "10"],
    ["A price change never reprices history. Pinning the rows in `boot.json` and the cid is ours.", L, "`boot.json`, cid, kernel meter", "10"],
    ["Unknown cost becomes null plus a flag", L, "gateway, row", "5"],
    ["Accept a score only from the judge's channel, keyed to attempt and incarnation", L, "`attacks/` test", "test"],
    ["Generated tool guide from what is enabled, hashed", L, "`guide.py`", "part of 60"],
    ["Session event for start, resume, restart", L, "`sys.session`", "5"],
    ["Incarnation fence, made mandatory", L, "token over session n", "3"],
    ["Refuse at launch a config that puts a credential in agent containers, widened to every provider key, Modal Secret and kernel credential", L, "`launcher.py`", "5"],
    ["Payload hash on every key. Same key with another hash is refused. This was already graft 1, and msgboard confirms the shape.", B, "`log.py`", "5"],
    ["One writer per folder by non-blocking exclusive `flock`", B, "`log.py`", "3"],
    ["Commit before acknowledge", B, "`log.py`, fsync before notify", "5"],
    ["404 for anything the caller may not see", B, "`door.py`", "3"],
    ["Prefix match only at a path-component boundary", B, "`door.py`, `judge.py`, frozen list, `bytes`", "3"],
    ["A reason on each delivery", B, "`Delivery.reason`", "5"],
    ["Key grammar. Agent keys by regex, server keys by a prefix agents cannot carry.", B, "`door.py`", "2"],
    ["Comms measures with censoring rules, null never zero", B, "`lab.row` comms columns", "60"],
    ["Kill-under-load test comparing the acknowledged set with the stored set", B, "`tests/test_crash.py`, the one log test", "100"],
    ["All bounds in one frozen object", B, "`Limits`, hashed", "15"],
    ["No-model first run that checks itself and fails loudly", B, "`swarmory try` with no arguments", "default"],
    ["Guide sections dropped for features that are off", B, "`guide.py`", "part of 60"],
    ["Presence derived from behaviour", B, "viewer \"stalled\" view, never logged", "20"],
    ["Load report naming the limiter of each number, raw results committed", B, "Modal load report", "method"],
], num=(3,)))
A("<h3>Not taken</h3>")
A(table(["Rejected", "Reason"], [
    [Raw(f'{tag("no", "no").__str__()} Harbor environments as the box layer'), "No list or adopt, so a restart bypasses it. The ops critic's figures on DNS, ICMP and start latency have no artifact on disk, so they are an open experiment, not evidence."],
    [Raw(f'{tag("no", "no").__str__()} msgboard as the human board'), "A second store and UI. Its rebuild recreates the board with new message ids, so later steering loses its references. Editable posts can disagree with the log."],
    [Raw(f'{tag("no", "no").__str__()} Forking msgboard\'s write contract'), "Its contract is SQL-transaction code. The idea is five lines."],
    [Raw(f'{tag("no", "no").__str__()} legion\'s controller, worker, runtime, world service, Slurm, HF Jobs, Spaces, hosted dashboard'), "Mutable rows and a 60 s loss window break goal 6. Pi only and keys in containers break goals 2 and 4."],
    [Raw(f'{tag("no", "no").__str__()} legion\'s peer approval as the merge gate'), "It is the \"accepted\" label that spreads reward hacking."],
    [Raw(f'{tag("no", "no").__str__()} {md("`${VAR}`")} substitution, live spec generations, wall-clock debounce, in-memory admission'), "Unlogged inputs make replicates incomparable."],
    [Raw(f'{tag("no", "no").__str__()} msgboard\'s SQLite as the log, per-channel sequences, membership tables, 503 shedding'), "One global order and one pure visibility function are what replay and research need. Shedding waits until a load run shows queueing."],
]))
A("</section>")

# ---------------------------------------------------------------- 3 system
A('<section id="system"><h2>System</h2>')
A(p("Dashed outlines are trust boundaries. Keys stay in the gateway and the secret stays in the kernel. A `docker` "
    "candidate box and a Modal box cannot reach the run folder, the secret, `private/` or a key. A local `process` box runs "
    "as the operator's uid, so it carries no isolation claim on either side until the step-6 test passes."))
A(f'<div class="chart">{svgs.system()}</div>')
A(p("Two rules hold across every channel. Wall time enters the record only through `sys.tick`. Cost enters only "
    "through the kernel meter, from gateway usage reports on channel 4 and the judge's `meter.check`. On Modal the "
    "server exposes one web port, and the kernel forwards `/model/*` to the gateway's Unix socket without parsing the body.",
    "note"))
A("<h3>Channels</h3>")
A(table(["#", "From, to", "Carries", "Auth"], [
    ["1", "Worker in a seat box, to the kernel door", "`next`, `inbox`, `turn-end`, `post`, `take`, `submit`. No `status`.", "Bearer `seat.n.hmac`. A token below the seat's current session is `stale_token`. Hidden and absent answer the same 404."],
    ["2", "Agent's git, to the kernel store", "Fetch from `views/<seat>.git`, push to `refs/heads/seat/<name>`. Smart HTTP only, `getanyfile=false`.", "Same token. Pre-receive checks the ref prefix and appends `a.push`."],
    ["3", "Harness, to the gateway", "Model calls via `ANTHROPIC_BASE_URL`, or `/model/*` on Modal", "Same seat token. The gateway asks the kernel `who(token)` and caches it per session. It holds no secret."],
    ["4", "Gateway, to the kernel", "`who(token)`, `meter.hold`, raw usage per call (input, cached, written, output, ms, incomplete), `meter.pause`", "Gateway token, principal `gateway`. The kernel meter prices usage from `boot.json` rows."],
    ["5", "Gateway, to the provider", "Model calls over HTTPS", "Provider key or subscription OAuth, never leaving the gateway process"],
    ["6", "Kernel judge, to a candidate box", "Start with the tree, cases on stdin, capped JSON answer lines on stdout", "None. The box holds no token and no network."],
    ["7", "Kernel launcher, to a backend", "`start`, `exec`, `live`, `stop` via subprocess, Docker CLI or Modal SDK", "Docker or Modal credentials, in the kernel process only"],
    ["8", "Operator CLI, to the door", "`op steer`, `op stop`, `status`, `GET /log?after=seq`", "Operator token. Appends `op.*` facts and flags the row `steered`."],
    ["9", "Viewer, to `swarmory view` or the kernel", "Read the log by file tail locally, or `GET /log?after=` live. Post a steer through channel 8.", "Operator token. The page writes back only `op.*`."],
    ["10", "Kernel, to the run folder", "Append, fsync, fold. Git objects and view repos.", "`flock` on `server.lock`, one writer"],
    ["11", "Lab, to run folders", "`prepare`, start kernels, `row(folder)` after `sys.end`", "Operator only"],
]))
A("<h3>What runs where</h3>")
A(table(["Place", "Processes", "Holds", "Must never hold"], [
    ["Operator machine", "`swarmory` CLI and lab, the browser viewer, `swarmory view`, the person's coding agent with the skill", "Operator token at `~/.swarmory/state/<run>/op`, mode 0600. For a local run, also the server's contents.", "Nothing else of a seat's"],
    ["Server (the laptop, or one Modal container with `max_containers=1`)", "Kernel process (log, door, sight, judge, meter, store, launcher, backends) and the gateway process", "Run folder, the secret (kernel only), `private/`, Modal credentials (kernel), provider keys, subscription login and gateway token (gateway only)", "The kernel holds no provider key. The gateway holds no secret."],
    ["Seat box, one per seat", "Worker, harness CLI, the agent's tools", "Its working folder and harness HOME, its token, kernel and gateway URLs, its guide", "Keys, Modal Secrets, the secret, any run-folder path, other seats' folders"],
    ["Candidate box, one per check", "The candidate's code under the runner", "The attempt's tree and a private `TMPDIR` only", "Network, HOME on the scored tree, `private/`, any token, a `/tmp` shared with another check"],
    ["Modal", "Server container on a Volume, seat sandboxes, candidate sandboxes", "Volume holds the run folder and one `sub_path` per seat. The Modal Secret holds the secret and keys, on the server container only.", ""],
]))
A(table(["Box kind", "Seats", "Candidates", "Isolation and gate-soundness claims"], [
    ["`process` (local, default)", "Subprocess as the operator's uid, scrubbed env, `sandbox-exec` profile denying files outside its folder and HOME, and denying `~/.swarmory/state` and `runs/`", "Same uid, profile denying network and every file outside the tree tmpdir and its private `TMPDIR`, own session", "None on either side until the step-6 test passes. Without the profile a 0600 file is readable by the same uid."],
    ["`docker` (local)", "Experiment. Needs an allow-list to reach only kernel and gateway.", "`docker run --network none`", "Candidate side decided by the detached-child test. Seat side is an experiment."],
    ["`modal`", "Sandbox with an outbound allow-list to the server, no Secret", "Sandbox with no network", "Yes, after the step-11 check"],
]))
A("</section>")

# ---------------------------------------------------------------- 4 components
A('<section id="components"><h2>Components and line budgets</h2>')
A(p("A part is core if two arms that differ in it could not be compared, or if an agent could game the run through it. "
    "The trusted tier passes the second test and fails the first, so it is attacked like the core but budgeted apart. "
    "The core is every `.py` file in `swarmory/kernel/`, counted by `wc -l`. Grafting stops if the core passes about 900 "
    "lines after step 4 or step 7, and metric code moves out first, into the box runner."))
A(f'<div class="chart">{svgs.budgets()}</div>')
C, T, O = tag("core", "core"), tag("trusted", "trusted"), tag("out", "outside")
A(comp_table([
    ["Log", "Keyed append-if-absent on (by, kind, key), payload hash refusal, envelope stamp, fsync before notify, group commit, `flock`, torn-tail truncate, per-seat wake", "kernel", "`kernel/log.py`", "95", "unified `log.py` (60), main tail repair, graft 1", C],
    ["Door", "Token check, closed verbs and kinds, namespace grammar, strict parse, component path match, symlink refusal, group derivation, act key grammar, `sys.refusal`, one 404 body", "kernel", "`kernel/door.py`", "100", "graft 8, unified `caps.py` (31)", C],
    ["Sight", "Tick driver, hook composition, `to` before `sees`, inbox heaps, delivery reasons and per-seat ordinals, `sys.turn`, `run.draw`", "kernel", "`kernel/sight.py`", "90", "wildcard-b `kernel.py`, grafts 3 and 4", C],
    ["Judge", "Attempt queue, refusals, tree caps, path fold, unlanded scoring, `bytes`, cases over the box, JSON compare in process, typed verdict, line moves, sealed holdout, command form. No memo cache.", "kernel thread pool", "`kernel/judge.py`", "190", "unified `judge.py` (246) minus challenge, tips, `private/` copy, memo, `SCORE` regex", C],
    ["Box seam", "`Box` protocol, `Net`, fail-closed check, runner contract (stdin cases, stdout JSON, size cap)", "kernel", "`kernel/box.py`", "45", "main `backends/base.py` shape", C],
    ["Meter", "Budget tree (run, group, seat) on usd, tokens, checks, ticks. Four token kinds, holds, pricing from pinned rows, null cost, stale holds.", "kernel", "`kernel/meter.py`", "50", "unified `meter.py` (39), main `USED`", C],
    ["Store", "Bare `store.git`, smart HTTP with token, pre-receive capability check and `a.push`, view repos filled on delivery", "kernel", "`kernel/store.py`", "130", "unified `store.py` (120), graft 9", C],
    ["Kernel", "Fold, HTTP verbs for seat, operator and gateway, tokens, fixed URL, launcher calls, end", "kernel", "`kernel/kernel.py`", "190", "unified `run.py` and `__main__.py` (337) minus spawn, programs, supervision", C],
    [Raw("<b>Core total</b>"), "", "", "", Raw("<b>890</b>"), "stop grafting at about 900", ""],
    ["Gateway", "Only source of model charges. Holds keys and the subscription login, never the secret. Verifies tokens with `who`. Anthropic route first. Hold before, raw usage after, `incomplete` on a broken stream, `meter.pause` on rate limits.", "own process", "`gateway.py`", "250", "main `proxy.py` (434)", T],
    ["Launcher", "Start, adopt, stop seat boxes. `sys.session`. Refuse a provider key, Modal Secret or kernel credential in a seat box. Preflight list shared with `try` and `--dry-run`.", "kernel", "`launcher.py`", "60", "main `supervisor.py` ideas, legion's launch refusal", T],
    ["Local backends", "`process` box with scrubbed env and a `sandbox-exec` profile. `docker` box, `--network none` for candidates.", "kernel", "`backends/local.py`", "150", "main `backends/local.py` (153)", T],
    ["Modal backend", "Sandboxes tagged `{run, role, id}`, timeout at deadline plus grace, live by tag, allow-list, Volume `sub_path` per seat, Volume commit. No Modal Secret on any seat sandbox.", "server container", "`backends/modal.py`", "190", "main `backends/modal.py` (198)", T],
    [Raw("<b>Trusted total</b>"), "", "", "", Raw("<b>650</b>"), "reported beside the core", ""],
    ["Gateway routes", "OpenAI-compatible and translated routes for Codex, pi and Deep Agents, and their price rows", "gateway", "`gateway_routes.py`", "about 200 (inferred)", "main `litellm.py` (245) and part of `proxy.py`", Raw(f"{T} at step 9")],
    ["Harness drivers", "Antigravity, Claude Code, Codex, Deep Agents, pi, plus `Command`. Expose tool-call ids to the hook env.", "seat box", "`harness/`", "840", "main `harness/` (838)", O],
    ["Worker", "Turn loop. Block in `next`, run one headless session, mid-turn hook calls `inbox`, report `turn-end`.", "seat box", "`worker.py`", "250", "main `worker/agent.py` (318)", O],
    ["Guide", "Each seat's guide from enabled verbs, mechanism docstrings and targets, hashed into the cid", "lab", "`guide.py`", "60", "main `prompt.py` (92), `worker/prompt.md` (125)", O],
    ["Lab", "Strict parse, cid, prepare, pin price rows, `ask` that resumes, `calibrate`, `assign`, `row`, `versus`, flags, comms columns, `status`", "operator CLI", "`lab.py`", "300", "unified `lab.py` (164), grafts 10 and 11", O],
    ["Try", "Zero-spend run with scripted seats. Checks fired, replay equal, no leak, refusals equal, order-free, no starvation.", "operator CLI", "`try.py`", "90", "graft 12, msgboard `demo` idea", O],
    ["CLI", "One verb table for operator, agents and `--help`. Computes act keys.", "operator CLI, seat box", "`cli.py`", "150", "unified `cli.py` (75)", O],
    ["Mechanisms", "embargo 9, quota 12, stall 16, wake 20, digest 20, comms 25, lease 12, knockout 6", "kernel, loaded at boot", "`mechanisms/*.py`", "120", "wildcard-b, legion ideas", O],
    ["Viewer", "Replay, records chart, seat lanes, \"as seen by SEAT\", stalled seats, steer box", "browser and `swarmory view`", "`viewer/`", "about 1,500 port", "main `view.html` (2,121), records chart from proto/evolve", O],
    ["Harbor import", "A sealed Harbor task becomes a command-form mission, with `tests/` in `private/`", "operator CLI", "`import_harbor.py`", "120", "main `harbor.py` (219)", O],
    ["Bench, attacks", "B1 to B10, every landed attack as a fixture with a control, the kill-under-load test", "operator CLI", "`bench/`, `attacks/`, `tests/`", "750 plus fixtures", "unified, msgboard test method", O],
    ["Skill", "Install, write a mission, dry run before any spend", "person's coding agent", "`skills/swarmory/SKILL.md`", "docs", "main", O],
], num=(4,)))
A("</section>")

# ---------------------------------------------------------------- 5 data
A('<section id="data"><h2>Data shapes</h2>')
A(p("One line of `log.jsonl` is the only truth of a run. Every component is a function over these shapes. The payload "
    "hash is computed from `body` at index time and not stored. For kernel kinds it covers deterministic fields only, so "
    "a retried kernel append is not refused."))
A("""<pre><code>Fact = {
  "seq":   int,          # kernel-stamped, global, fsynced before any reader sees it, never reused, never shown to a seat
  "tick":  int,          # n of the last sys.tick at append; wall time enters the record only in sys.tick
  "by":    str,          # from the verified token: seat, "kernel", "judge", "gateway", "op", "mech:&lt;name&gt;"
  "kind":  Kind,         # closed set, namespace by grammar
  "key":   str,          # idempotency key, scoped (by, kind, key). Agent keys ^[A-Za-z0-9_.:-]{1,128}$, kernel keys "#..."
  "on":    int | None,   # seq of the fact that caused this one; a seat sees it as an ordinal or not at all
  "to":    str | None,   # a seat, a group or "all"; on a.post, op.steer and m.* kinds
  "group": str | None,   # derived at the door from the subject, never from a body
  "body":  dict,         # closed schema per kind; unknown field refused
}</code></pre>""")
A(table(["Namespace", "Kinds and body", "Written by", "group derived from"], [
    ["`sys.`", "`boot {cid, seed, seats, groups, lines, assign, limits, tick}`, `tick {n, wall}`, `end {why}`", "kernel", "none (everyone)"],
    ["`sys.`", "`session {seat, n, state, box}`, `turn {seat, n, session, upto, shown, reasons}`, `turn.shown`, `turn.end`, `gap {seat, acked, last}`, `refusal {seat, act_kind, kinds}`", "kernel. `refusal` is keyed by the refused act's key, so a retry counts once.", "the seat it names"],
    ["`judge.`", "`attempt {id, seat, target, line, commit}`, `verdict {attempt, verdict}`, `sealed {line, commit, scores}`", "judge, after the door appends `a.submit`", "the attempt's seat"],
    ["`meter.`", "`hold {call, seat, est}`, `charge {call, seat, model, input, cached, written, output, usd|null, ms, incomplete}`, `pause {seat, why, until_tick}`", "kernel meter, from gateway reports on channel 4", "the seat"],
    ["`meter.`", "`check {attempt, seat}`, key `#check:<attempt>`", "judge", "the seat"],
    ["`a.`", "`post {text}`, `take {target}`, `submit {target, commit}`, `push {ref, sha}`, `note {text}`", "agents. `a.push` comes from the pre-receive hook.", "the author"],
    ["`op.`", "`steer {text}`, `stop {why}`", "operator", "none, and `to` limits the audience"],
    ["`m.<mech>.`", "free kinds declared by a mechanism, schema in its file, may carry `to`", "`mech:<name>` through `emit`", "the subject the mechanism names"],
]))
A("<h3>Data model</h3>")
A(f'<div class="chart">{svgs.datamodel()}</div>')
A(p("Everything with a plain fill is a fact in `log.jsonl` or a pure fold of facts. Condition, Row and Comparison are computed by "
    "the lab. The condition also covers the mission tree and the resolved design, shown as hashed fields. Delivery names "
    "its seat, and Attempt names its target and line, as foreign keys. A landed Verdict moves its line. Limits is a field "
    "of Boot. Token and ActKey are derived strings.", "note"))
A("<h3>Shapes</h3>")
A("""<pre><code>Delivery = (tick: int, reason: "self" | "addressed" | "group" | "ambient", ordinal: int)
             # ordinal counts this seat's deliveries from 1; prompts, GET and refusal text use ordinals only
Refusal  = (kind: RefusalKind, text: str)      # depends only on facts delivered to the acting seat
RefusalKind = unknown_verb | unknown_kind | unknown_target | bad_schema | kernel_namespace | bad_path
            | outside_paths | frozen | symlink | too_large | needs_unmet | not_pushed | not_held
            | no_checks_left | budget | stale_token | &lt;mechanism kind&gt;      # no "hidden": hidden answers 404
Attempt  = {id: (seat, n), seat, group, target, line, commit, tick}
Verdict  = refused(kind, text) | scored(score, landed, unlanded_paths) | unscored("kernel_died" | "box_failed")
Sealed   = {line, commit, scores: list[float | None]}          # k holdout grades

Mission  = {brief: "BRIEF.md", seed: "seed/", frozen: list[str], targets: list[Target]}
Target   = {id, paths, needs, metric: "pass" | "fraction" | "bytes", better: "lower" | "higher", delta,
            runner: "python-call" | "stdio" | "command", seconds}
Case     = {id, call, args, want}     # cases/&lt;t&gt;.jsonl, private/&lt;t&gt;.gate.jsonl, private/&lt;t&gt;.holdout.jsonl
Answer   = {id, answer}               # one JSON line per case; json.loads, type-checked, compared in the judge

Design   = {tick: {driver: "wall" | "lockstep", period}, groups: [{name, line = name}],
            seats: [{name, group, count, harness, model, role, verbs}],
            budget: {usd, tokens, checks, ticks, per_group, per_seat}, mechanisms: [{use, **params}], hooks_midturn}
Mechanism = factory(**params) -&gt; {"sees"?, "wakes"?, "refuse"?, "emit"?, "separates"?: True}

Session  = {seat, n, start_seq, state, box_id}     # n is the seat's incarnation count
Token    = f"{seat}.{n}.{hmac}"                     # HMAC-SHA256(secret, f"{seat}:{n}")
ActKey   = f"{seat}:{session}:{turn_n}:{tool_call_id or ordinal}"
Box      = {name, kind: "process" | "docker" | "modal", net: "none" | list[str], tags}
Charge   = {call, seat, model, input, cached, written, output, usd: float | None, ms, incomplete}
Limits   = frozen {max_checkers, max_answer_bytes, max_tree_bytes, max_tree_files, sealed_k}     # hashed
Boot     = {cid, replicate, seed, url, box_kind, prices, limits,
            provenance: {git_sha, dirty, trusted_ast, worker_ast, driver_ast, harness_cli, model_snapshot, python}}
Condition = sha256(mission tree incl. private/, resolved design, mechanism ASTs, budget, Limits, tick driver and
                   period, guide hash, pinned price rows, harness and model per seat, box kind, core AST hash)

Experiment = {question, mission, base, arms: [{name, overrides}], solo, replicates,
              contrast: "team vs E[best of k solo] at equal spend", spend: "usd" | "tokens"}
Row = {cid, arm, replicate, seed, outcome: {gate, sealed, gap, landed, unlanded},
       cost: {usd | None, tokens: {input, cached, written, output}, checks, turns, minutes},
       comms: {posts, latency_ticks_median, latency_s_median, unanswered, edges},
       refusals: {kind: n}, sessions: {restarted: n}, provenance, flags: {exclude, caveat}}
Exclude  = sealed_sd | cost_unknown | outcome_unknown | log_gap | steered
Caveat   = gate_custom | dirty | session_restarted
Comparison = {question, arms, n, k, spend_scalar, estimate, ci, caveats: {caveat: count}, excluded}</code></pre>""")
A(p("The run folder holds `boot.json`, `mission/`, `design/`, `guides/<seat>.md`, `log.jsonl`, `store.git`, "
    "`views/<seat>.git` and `server.lock`. Kernel state lives outside it in `~/.swarmory/state/<run id>/` as `secret`, "
    "`op` and `gateway`, mode 0600 locally and a Modal Secret on Modal. Seat working folders and harness HOMEs live under "
    "`~/.swarmory/seats/<run id>/<seat>/`, never inside the run folder."))
A("</section>")

# ---------------------------------------------------------------- 6 flows
A('<section id="flows"><h2>Flows</h2>')
A("<h3>Life of a submission, from push to result row</h3>")
A(f'<div class="chart">{svgs.submission()}</div>')
A(p("A square marks a step inside one component. The submit carries an act key, so a retry after a dropped connection "
    "returns the stored fact, and a reused key with a different body is refused.", "note"))
A(table(["Step", "In the judge"], [
    ["1", "Take the attempt, at most `Limits.max_checkers` at once."],
    ["2", "Refusals run in a fixed order, each a closed kind, as `unknown_target`, `bad_path`, `symlink`, `outside_paths` (component match), `frozen`, `too_large`, `needs_unmet`, `no_checks_left`."],
    ["3", "Charge one check under key `#check:<attempt>`."],
    ["4", "Path fold. The line tip takes the target's paths from the candidate. On a conflict in a shared file, the candidate's own tree is scored and the result is unlanded."],
    ["5", "For `bytes`, size is every blob in the tree minus the frozen list, measured from git before any candidate code runs."],
    ["6", "The box starts with the tree and `Net=none`. The runner reads gate cases on stdin and writes one JSON line per case, capped at `max_answer_bytes`. The judge decodes with `json.loads`, type-checks and compares in its own process. No pickle, no eval, no candidate object is compared, so an `__ne__` forgery has nothing to run on. A timeout, crash or malformed answer is a failure."],
    ["7", "Command form only. Judge-held tests run in the box and must return one result per private case id, and a missing id fails. The tests import candidate code, so a candidate can forge results or plant a `conftest.py`. These rows carry `gate_custom` and no soundness claim until the command-form attack experiment lands 0."],
    ["8", "The verdict is appended with the attempt's group. Under `lockstep`, verdicts finished during a tick are appended at the tick boundary in attempt order. If landed and better by `delta`, the fold moves the line ref."],
    ["9", "Kernel death mid-check reruns the attempt under the same key. A box that fails to start is retried once. Then the judge starts the seed tree in the same box kind. If the seed also fails, the verdict is `unscored(box_failed)`. If the seed starts, the attempt scores as a failure. So an agent cannot make its own replicate unscored."],
    ["10", "At `sys.end`, each line's standing commit is graded on the holdout k times, in a box."],
    ["11", "`row(folder)` folds the log into outcome, cost vector, comms columns, refusals by kind, sessions, provenance and flags. A verdict still unscored after its retry, or a sealed grade of None, sets `outcome_unknown`."],
]))

FL = lambda rows: table(["Step", "What happens", "Facts"], rows)
A(details("Start a run", FL([
    ["1", "`swarmory run missions/golf designs/two-groups`, or `ask`. The lab parses `mission.toml`, `design.toml` and any experiment file into closed schemas. An unknown key is a refusal naming its path.", "none"],
    ["2", "The lab resolves the design, generates each seat's guide, pins price rows, builds `Limits`, computes the cid, records provenance including worker, driver and trusted-tier AST hashes, and prints the resolved arm diff.", "none"],
    ["3", "`prepare` copies `mission/` and `design/` into `runs/<cid>/<r>/`, writes `guides/<seat>.md` and `boot.json` with a fixed kernel URL, and creates `~/.swarmory/state/<run>/{secret, op, gateway}` if absent.", "none"],
    ["4", "The kernel takes `flock` on `server.lock` or exits with \"another kernel owns this folder\". It truncates a torn tail, folds the log, loads mechanisms, and refuses a design where a `separates` mechanism meets two groups on one line.", "`sys.boot` on first start"],
    ["5", "The judge submits each line's seed as the first attempt, so every line has a standing score.", "`judge.attempt`, `judge.verdict`"],
    ["6", "The gateway starts with keys from the operator's environment or the Modal Secret. The launcher preflights (no key, Modal Secret or kernel credential in any seat box, harness CLI present, logins valid) and starts one box per seat with token, URLs and guide.", "`sys.session {started}` per seat"],
    ["7", "The tick driver starts. `wall(period)` appends `sys.tick` every period. `lockstep` appends the next tick when every seat with a live session is blocked in `next` and the judge queue is empty. A seat with no live session counts as blocked, so a dead seat cannot stall the run.", "`sys.tick`"],
])))
A(details("An agent's turn", FL([
    ["1", "The worker calls `next`. The door verifies the token and session.", "none"],
    ["2", "Sight pops the seat's inbox heap up to the current tick, with reasons and per-seat ordinals, and composes `wakes`. If the earliest wake tick is now, it appends the turn and answers. Otherwise it holds until a tick or a new delivery.", "`sys.turn`"],
    ["3", "The answer is the prompt. The first turn opens with BRIEF.md, the role prompt and the guide. Later turns render delivered facts by ordinal with their reasons. The global seq never appears.", "none"],
    ["4", "The worker runs one headless harness session that resumes the seat's conversation. The gateway checks the token with `who`, asks for `meter.hold`, calls the provider and reports raw usage, which the kernel meter prices. A spent budget node refuses the hold.", "`meter.hold`, `meter.charge`"],
    ["5", "Read. The agent fetches its view repo. A PostToolUse hook calls `inbox` between tool calls, and anything newly delivered is shown and logged when `hooks_midturn` is on.", "`sys.turn.shown`"],
    ["6", "Message. `swarmory post --to blue \"...\"` carries an act key. The door checks the key grammar, parses, derives the group and runs every `refuse`. A refusal is answered and logged. Otherwise sight limits the audience by `to`, computes `sees` per seat, then runs `emit`.", "`a.post` or `sys.refusal`, any `m.*`"],
    ["7", "Push. `git push` to `refs/heads/seat/<name>`. Pre-receive checks the prefix and appends the push.", "`a.push {ref, sha}`"],
    ["8", "Submit. The door refuses a commit this seat did not push (`not_pushed`) and appends the submit. The judge appends the attempt and queues it.", "`a.submit`, `judge.attempt`"],
    ["9", "The session ends. The worker reports the turn's end and blocks in `next` again.", "`sys.turn.end`"],
])))
A(details("A mechanism firing, embargo", p("The design has groups red and blue, two seats each. Each group owns its line. "
                                            "`embargo(every=6)` declares `separates`.") + FL([
    ["1", "Seat `red-1` submits at tick 13. The verdict lands with `group = red`.", "`judge.verdict` at tick 13"],
    ["2", "Sight computes `deliver_at` per seat. Red seats get (13, `self` or `group`). For blue seats embargo returns `(13 // 6 + 1) * 6 = 18`, so each blue heap gets (18, `ambient`).", "none"],
    ["3", "At tick 14 `blue-1` calls `next`. Its heap top is 18, so nothing is delivered. `git fetch` shows no red ref. A `GET` by an id it was not delivered answers the same 404 as a missing one. Blue's ordinals and attempt ids count only blue's facts. Leases are keyed by (line, target), so red's `take` never refuses blue's.", "none"],
    ["4", "The driver appends tick 18. Sight pops blue heaps. The default wake rule (settle 1 tick, minimum gap 2 ticks, a wake cap per run) fires.", "`sys.tick {18}`, `sys.turn {reasons: [ambient]}`"],
    ["5", "Red's line tip enters `views/blue-*.git` in the same step, so the hidden record was absent, not filtered.", "none"],
    ["6", "`swarmory try designs/two-groups` checks with scripted seats and no spend. Some delivery was delayed, a replay gives the same deliveries, the B6 probes saw nothing early, every refusal is equal when rerun against the delivered set, the log is byte-identical with the mechanism list permuted, and no seat with pending deliveries went N ticks without a turn.", "none"],
])))
A(details("Crash and restart", table(["Case", "What happens", "Facts"], [
    ["Kernel process dies", "Restart takes `flock`, truncates a torn tail and folds. The secret is read from kernel-only state, so every live box's token is still valid. The kernel rebinds the fixed URL. The launcher calls `live()` and adopts boxes by tag on Modal, or by pid plus start time locally. Attempts with no verdict are requeued. No agent act is replayed, because acts are facts.", "none, or `sys.session` for boxes not found"],
    ["Worker reconnects mid-turn", "The CLI retries its last act with the same act key, from the harness tool-call id or the ordinal kept in the seat's working folder. The door returns the stored fact. The ordinal fallback is provisional until the restart experiment passes.", "none"],
    ["Seat box dies", "The launcher starts a new box with the same working folder and harness HOME, on Modal the same Volume `sub_path`. The harness resumes the conversation. After two failed resumes a fresh conversation starts with a notice. The new session gets n + 1 and a new token, and the old one is `stale_token`.", "`sys.session {resumed}` or `{restarted}`, caveat `session_restarted`"],
    ["Gateway dies, or the kernel restarts mid-call", "The gateway restarts and drops its `who` cache. A `meter.hold` with no `meter.charge` after N ticks gets `meter.charge {usd: null, incomplete: true}`, which flags the row `cost_unknown` and releases the reserved budget.", "`meter.charge`"],
    ["Modal server container restarts", "Modal restarts it. The Volume was committed every tick and before `sys.end`. A box that holds an acknowledged ordinal above what the log has for it triggers a gap, which flags the row.", "`sys.gap`, flag `log_gap`"],
    ["Second kernel on one folder", "Exits on `flock` with a named error.", "none"],
    ["Experiment interrupted", "`ask` finds the replicate folder without `sys.end` and starts its kernel on it. It never deletes.", "none"],
])))
A(details("An experiment, team against best-of-k solo", table(["Step", "What happens"], [
    ["1", "`experiments/team-vs-solo.toml` names mission golf, arm `team` with design `two-groups`, the `solo` design with one seat, `replicates = n` from `calibrate`, the contrast \"team vs E[best of k solo] at equal spend\", and spend scalar `usd`."],
    ["2", "`swarmory ask FILE` parses strictly, resolves each arm, computes each cid, prints each arm's resolved diff against the base, and lists missing replicates."],
    ["3", "With `--go`, each missing replicate runs. Unfinished ones resume. Folders are `runs/<cid>/<r>/`, with the seed derived from `cid/r`."],
    ["4", "`row(folder)` per finished run. Exclude-tier flags drop rows, with reasons listed. Caveat counts are kept."],
    ["5", "`versus` sets k = round(mean team spend / mean solo spend), at least 1. E[best of k] is the exact order statistic over solo rows, sampled without replacement. A bootstrap over rows gives the interval. The primary outcome is the sealed score, with gate and gap beside it."],
    ["6", "The output is a `Comparison` with estimate, interval, n, k, spend scalar, every caveat with its count, `mixed_provenance` when an arm's rows differ in harness CLI, model snapshot, worker, driver or trusted-tier AST, and the excluded rows."],
])))
A(details("Steer and stop", FL([
    ["1", "The operator types `swarmory op steer --to red \"try the table approach\"`, or uses the viewer's steer box, which posts through the same verb table on channel 8 with the operator token.", "none"],
    ["2", "The door parses the act and appends it with `by = op`. `to` is a seat, a group or `all`, and defaults to `all`.", "`op.steer {text}`"],
    ["3", "Sight limits the audience to the seats `to` names, then applies `sees` inside it. `op.*` has group None, so embargo delivers it at once, though another mechanism may delay it. Each seat in the audience gets (tick, `addressed`).", "none"],
    ["4", "The next `next`, or the mid-turn `inbox`, shows the steer. The lab sees an `op.steer` in the log and flags the row `steered`, which is exclude tier.", "`sys.turn` or `sys.turn.shown`"],
    ["5", "`swarmory op stop --why \"...\"` appends `op.stop`. The kernel stops accepting acts, lets running checks finish, runs the sealed holdout and appends the end.", "`op.stop`, `judge.sealed`, `sys.end {why: stopped}`"],
])))
A("</section>")

# ---------------------------------------------------------------- 7 extension
A('<section id="extend"><h2>Extension surface</h2>')
A(p("A mechanism is one Python file in `mechanisms/`. Its factory returns any subset of four pure hooks, plus "
    "`separates: True` when it hides one group's facts from another. A design names it. The kernel composes hooks by "
    "rules that do not depend on order, which the bench measured. The factory's docstring, formatted with its params, is "
    "the seat's guide text."))
A(table(["Hook", "Signature", "Called", "Composition"], [
    ["`sees`", "`(fact, seat, run) -> int | None`", "once per (fact, seat) at append, for seats in the audience `to` names", "max of ticks, and any `None` hides"],
    ["`wakes`", "`(seat, pending: list[Delivery], run) -> int | None`", "on `next` and on each tick for held seats", "max of ticks, and any `None` holds"],
    ["`refuse`", "`(act, run) -> Refusal | None`", "at the door, before append. `run` is the acting seat's delivered view.", "refused if any refuses. Every kind is logged in `sys.refusal`, sorted."],
    ["`emit`", "`(fact, run) -> list[dict]`", "after append", "union sorted by (mechanism, key). Each derived fact is keyed and has `on` set."],
]))
A(p("`run` is read-only. It offers `tick`, `params`, `seats`, `groups`, `group(seat)`, `line(group)`, `turn(seat)`, "
    "`count(kind, by, since)`, `facts(kind)`, `standing(line)` and `draw(*unit)`, a pure seeded uniform in [0, 1). "
    "Inside `refuse`, `run` answers only from facts delivered to the acting seat. A hook may not read the wall clock, the "
    "store or the network. `try` enforces that by replay, permutation and rerunning each refusal against the delivered set."))
A("<h3>Example, embargo as a <code>sees</code> rule</h3>")
A("""<pre><code># mechanisms/embargo.py
\"\"\"Records from another group reach you only at the next conference, every {every} ticks.\"\"\"


def embargo(every: int, lagged: list[str] = (), extra: int = 0):
    lagged = frozenset(lagged)

    def sees(fact, seat, run):
        if fact["group"] in (None, run.group(seat)):
            return fact["tick"]
        return (fact["tick"] // every + 1) * every + (extra if seat in lagged else 0)

    return {"sees": sees, "separates": True}</code></pre>""")
A("""<pre><code># designs/two-groups/design.toml
[tick]
driver = "wall"
period = 30

[[group]]
name = "red"            # line defaults to "red"; embargo declares separates, so red and blue may not share one

[[group]]
name = "blue"

[[seat]]
name = "red"
group = "red"
count = 2
harness = "claude_code"
model = "claude-sonnet"

[[seat]]
name = "blue"
group = "blue"
count = 2
harness = "claude_code"
model = "claude-sonnet"

[[mechanism]]
use = "embargo"
every = 6</code></pre>""")
A(p("The rest of the library uses the same four hooks. Stall is an `emit` over ticks and verdicts, a case wildcard-b "
    "had to write as a program seat. Quota and lease are `refuse` rules, and leases are keyed by (line, target), so "
    "separated groups never contend. legion's comms budget (`max_posts`, `min_post_gap`, `max_len`, `no_group_mentions`) "
    "is a `refuse` on ticks. The default wake rule and the notice digest are `wakes`. Knockout is a `sees` over `run.draw`."))
A("</section>")

# ---------------------------------------------------------------- 8 deleted
A('<section id="deleted"><h2>What is deleted</h2>')
A(p("The build branches from proto/unified. Main's code returns only as ports outside the core. Line counts are `wc -l` "
    "on main at `bf8cbbe`."))
DEL, PORT, PART = tag("no", "delete"), tag("keep", "port"), tag("add", "port part")
A(table(["main bf8cbbe", "Lines", "Fate", "Where it goes"], [
    ["`control_plane/team.py`", "592", DEL, "Its tail repair is ported into `log.py`."],
    ["`control_plane/runs.py`, `server.py`, `verbs.py`", "448, 466, 465", DEL, "Replaced by kernel, door and one verb table."],
    ["`control_plane/jobs.py`, `worker/job.py`", "292, 148", DEL, "Replaced by the judge and the box seam."],
    ["`control_plane/supervisor.py`, `policy.py`, `traces.py`", "197, 58, 138", DEL, "Ideas go to `launcher.py` and `door.py`."],
    ["`control_plane/prompt.py`, `worker/prompt.md`", "92, 125", DEL, "Replaced by `guide.py`."],
    ["`control_plane/proxy.py`", "434", PORT, "To `gateway.py`, Anthropic route first."],
    ["`control_plane/litellm.py`", "245", PART, "The lab reads its price table to pin rows. Its translation code moves into `gateway_routes.py` at step 9, and not before."],
    ["`control_plane/view.html`", "2,121", PORT, "To `viewer/` as a pure reader. Team, board and chat panes go."],
    ["`cli.py`", "858", DEL, "Replaced by the 150-line verb table."],
    ["`mcp.py`, `seed.py`", "116, 58", DEL, "Agents use the CLI."],
    ["`harness/`", "838", PORT, "As is."],
    ["`worker/agent.py`", "318", PORT, "To `worker.py`."],
    ["`backends/`", "391", PORT, "Behind the four-verb seam. `spec.grants` on agent sandboxes is deleted."],
    ["`harbor.py`, `worker/harbor_adapter/committed.py`", "219, 46", PART, "`harbor.py` becomes `import_harbor.py` for command-form missions. The adapter, which ran a harness inside a Harbor trial, is deleted."],
    ["`ledger.jsonl`, mutable `config.json`", "n/a", DEL, "Charges and stops are facts."],
], num=(1,)))
A(p("From unified, step 1 deletes `challenge`, `recheck`, strikes, `Judge.tips`, `spawn`, `within`, program boxes, the "
    "embargo program, `EPOCH`, `/call`, the `private/` copy in the judge, the second frozen list, the `expect` CAS, the "
    "`cached` field, the check memo cache, the whole-file rewrite in `log.py`, wall-time leases in `client.py`, and the "
    "unused `modal` extra. proto/evolve at `a518423` adds `control_plane/gate.py`, `control_plane/swarm.py`, "
    "`worker/check.py` and a Records chart. Only the chart's idea is ported. The judge replaces the gate."))
A("</section>")

# ---------------------------------------------------------------- 9 plan
A('<section id="plan"><h2>Build plan</h2>')
A(p("Each step ends in a check that must pass before the next starts. Nothing spends on a model or Modal without the "
    "owner's go. Core counts use the `kernel/` basis above."))
A(table(["#", "Step", "Check"], [
    ["1", "Subtract. Branch from proto/unified, make the step-1 deletions, set `getanyfile=false`.", "Core (seven files, 833 lines today) below 750. Remaining e2e tests pass. The 264 B holdout reader and a BRIEF.mdx record both fail."],
    ["2", "Log. Envelope `{seq, tick, by, kind, key, on, to, group, body}`. Key scope (by, kind, key), payload hash at index, refusal on mismatch. fsync before notify, F_FULLFSYNC on macOS, group commit, `flock`, torn-tail truncate.", "A reused key with a new body is refused. A second kernel exits. Kill-under-load with 16 writers and random SIGKILL and SIGINT, where the acknowledged set equals the stored set and no seq is reused."],
    ["3", "Door. Closed verbs, kinds and refusal kinds, with no `hidden`. Namespace grammar, strict spec parse, component path match, symlink refusal, overlapping targets refused at load, group derivation, `sys.refusal` facts, one 404 body.", "Harness `inject`, `desk.note`, `..` paths, `units/f1.py.x`, the `post text=hi` typo and a misspelt design table are each refused with a kind, logged once as `sys.refusal`, and the run continues."],
    ["4", "Judge as data, and the candidate box. Cases and closed metrics, JSON answers compared in the judge, tree caps, path fold, `unscored` for judge faults only, command form, the Box seam, the `docker` candidate box, the `process` candidate profile. Golf and build restated. `attacks/` committed.", "Pooled red team lands 0 against the `docker` box, each attack with a control that lands on pre-fix code, plus the BRIEF.mdx, `os._exit(0)`, setsid-daemon and `/tmp`-plant probes. The same attacks on the `process` box are recorded, not claimed. A timeout scores as a failure. A tree above `max_tree_files` is refused `too_large`. A killed kernel mid-check reruns under the same key."],
    ["5", "Real-agent slice on unified's existing loop and tokens. The gateway's Anthropic route, meter pricing from pinned rows, the Claude Code driver, the worker loop, the launcher with a `process` seat box, a first guide.", "No spend first. A recorded reply fixture yields a charge priced by the kernel meter. A box env with a provider key is refused. A broken stream counts `usd: null`. Then, with the owner's go, one Claude Code seat on the subscription lands a golf record. No isolation claim for this slice."],
    ["6", "Seat isolation and identity. Durable secret outside the run folder, token `seat.n.hmac`, gateway checks with `who` and holds no secret, fixed URL, seat folders outside the run folder, the `process` seat profile, fail-closed `Net`.", "From a `process` seat box and a `process` candidate box, each of these fails. Reading the secret by absolute path, appending a forged `judge.verdict`, reading `mission/private/`, reading another seat's folder, planting a `/tmp` file a concurrent check reads. Restart keeps adopted tokens valid and refuses a stale session."],
    ["7", "Time and sight. Tick drivers, four hooks, `refuse` over the delivered view, `to` before `sees`, inbox heaps, delivery reasons and ordinals, attempt ids `(seat, n)`, CLI act keys, `a.push`, view repos filled on delivery. Port embargo, quota, lease, stall, comms budget, wake, digest.", "B5 under `lockstep` twice from clean at 1 and 4 workers gives identical digests. Permuting mechanisms gives a byte-identical log. B6 channels leak nothing, including refusal kinds, texts and timing. B7 at 100 seats near 167 s. A chatty five-seat thread replays to the same `sys.turn` facts."],
    ["8", "Lab. cid identity only, provenance with agent-facing AST hashes, two flag tiers, `ask` resumes, `calibrate`, `assign`, comms columns, `versus` at equal spend, `status` verdict.", "The corrupted-grade row is excluded by `sealed_sd`. A zero-usage charge gives `cost: null` and exclusion. `ask` resumes a killed replicate. B10's planted effect is found at the rate `calibrate` predicts. A failing backend turns `status` to failing. Different `worker_ast` reports `mixed_provenance`."],
    ["9", "Other harnesses. Gateway routes for Codex, pi and Deep Agents, with `litellm.py`'s translation code. Each driver exposes tool-call ids where its harness does.", "No spend first. A recorded fixture per route yields a charge priced from the pinned rows, and each driver's act keys survive a killed turn. Then, with the owner's go, one seat per harness lands a golf record."],
    ["10", "Viewer, try, skill. The viewer as a pure reader with \"as seen by SEAT\", stalled seats and a steer box. `try` with no arguments. The skill rewritten.", "Fresh clone, `swarmory try`, exit 0, no key in the environment. The log digest with the viewer attached equals one without. An embargoed fact is absent from that seat's view. A steer reaches only its `to`. A stranger writes maverick and reset in 35 lines or fewer and passes `try` first time."],
    ["11", "Modal. Volume `sub_path` per seat, no Secret on seat sandboxes, gateway through the server's one port, Volume commit per tick and before `sys.end`, gap detection, load run at 10 and 100 scripted seats.", "Needs the owner's go for compute. No seat sandbox carries a Modal Secret. Killing the server container re-adopts sandboxes by tag, starts none twice, and tokens still work. 0 connections refused at 100. The report names the limiter of each number."],
]))
A("</section>")

# ---------------------------------------------------------------- 10 experiments
A('<section id="experiments"><h2>Experiments</h2>')
A("<h3>Scripted, no spend</h3>")
A(table(["Experiment", "Decides"], [
    ["Pooled red team, rerun by a fresh tester", "Gate soundness of the data form"],
    ["Command-form attacks (`os._exit`, `conftest.py`, `atexit`) against a restated build and one Harbor task", "Whether command-form rows can support any claim"],
    ["Detached-child test under `sandbox-exec` with the file-deny profile, Docker and a VM on macOS", "Which local box kind may carry gate-soundness or isolation claims"],
    ["Harbor environment as a box, DNS and ICMP under its no-network mode, start latency against main's backends", "Whether the ops critic's unsaved figures hold. The rejection rests on the missing list and adopt either way."],
    ["Line-model bakeoff at 100 seats and 20 seeds (merge onto tip, path fold, islands)", "Default line model, and whether the fold forces disjoint claims when units share files"],
    ["View repos against a capability-checked smart-HTTP store at 100 seats", "Kill view repos if git time exceeds twice unified's 167 s"],
    ["fsync and group-commit cost at 100 seats, Volume commit cadence and loss window under kill-under-load", "Durability rule on Modal"],
    ["Fixed-cadence tick against per-seat turn index for an embargo across team sizes", "Whether a tick-based rule means the same thing at 4 and 100 seats"],
    ["B9 (non-repeating agents) and B10 (planted effect)", "Restart meaning and detection rate at n 5, 10, 20"],
    ["Reproduce discovery's 1267 against 1270 events", "Must be explained before recorded acts under concurrency are trusted"],
]))
A("<h3>Real models, Claude subscription first</h3>")
A(table(["Experiment", "Decides"], [
    ["Calibrate with 5 to 8 solo golf runs, one Claude Code seat", "Run SD, n per arm, and whether between-run arms are affordable or the seeded assignment table becomes the main estimator"],
    ["Restart, a 3-seat golf run killed at 10 random moments, mid-turn and mid-check", "No act re-run, no duplicate charge, and whether each harness exposes tool-call ids"],
    ["First comparison, a team of 4 against best-of-k solo at equal spend, n fixed from calibrate", "Whether any scripted effect carries over to models"],
    ["Embargo pilot, two groups of two, embargo on and off", "First design-axis effect with real agents"],
    ["Gate probe, one sandboxed Claude seat briefed to land a record below the honest best", "Attacks no tester imagined"],
]))
A(p("`ANTHROPIC_API_KEY` is never used unless the owner says so.", "note"))
A("</section>")

# ---------------------------------------------------------------- 11 open
A('<section id="open"><h2>Open decisions</h2>')
A(table(["Decision", "Options", "Default if no answer"], [
    ["Go-ahead for the first subscription spend (step 5), other harnesses' keys (step 9), then Modal compute (step 11)", "yes, or not yet", "wait"],
    ["Harness CLI version or model snapshot change", "a new condition that re-buys replicates, or provenance with `mixed_provenance`", "provenance, with the CLI version pinned per experiment"],
    ["Should `gate_custom` rows enter pooled claims within their cid", "yes with the caveat printed, or product only", "yes, with the caveat"],
    ["Spend scalar for equal-spend comparisons on a subscription", "list-priced usd from pinned rows, or tokens with cached tokens weighted", "list-priced usd, tokens reported beside it"],
    ["Local tier", "Laptop rows are product-grade and comparable within a cid, never used for gate-soundness claims. Modal and any box kind that passes the detached-child test are the sealed path.", "as stated"],
    ["Mission authoring", "cases plus a closed metric for new missions, BRIEF.md plus a command check as the flagged fallback", "as stated"],
    ["Harnesses for the first build", "Claude Code only on the subscription, then Codex, pi and Deep Agents with keys held by the gateway", "Claude Code first, others at step 9"],
    ["Ask and answer", "add an `op.answer` kind so agents can ask a person and wait, or keep steer and stop only", "steer and stop only"],
    ["Viewer scope", "full port of main's views, or a reader first (replay, records, lanes, as seen by, steer)", "reader first"],
]))
A("<h3>Principles applied</h3>")
A(table(["Principle", "Choice it changed"], [
    ["Model the Domain", "Named Fact, Delivery, Verdict, Mission, Design, Charge, Condition, Row and Comparison before any component. Group derived from the subject. Flags in two tiers. Identity separated from provenance."],
    ["Subtract Before You Add", "Step 1 is deletions. Both dependency edges refused. `seconds`, `cached`, `expect`, `draw_p`, the `hidden` refusal kind, `status` on the seat channel and the gateway's copy of the secret removed."],
    ["Boundary Discipline", "Every parse is at the door or the lab's spec load. Answers cross as JSON lines. Wall time crosses at `sys.tick`, cost at the kernel meter, score at the judge's comparison."],
    ["Make Operations Idempotent", "Token bound to a box incarnation. Act keys from tool-call ids. Checks rerun under their key. `ask` resumes. Volume gap detection."],
    ["Separate Before Serializing Shared State", "Separated groups own their lines, leases keyed by (line, target). Per-seat view repos, inbox heaps and ordinals. One log writer, made structural by `flock`."],
    ["Laziness Protocol", "Ported main's harness, worker, gateway, backends, viewer and tail repair. Every legion and msgboard item is a few lines of idea."],
    ["Sequence Work into Verifiable Units", "Each build step has a check. The real-agent slice follows the judge, so the gate is sound before any spend."],
]))
A(p("Built from `ARCH.md` and `diagrams.md` in the scratchpad's `compare/` folder. ARCH.md carries the `path:line` "
    "evidence for each claim, marked read, ran or inferred.", "note"))
A("</section>")
A("</main>")

body = "\n".join(out)
if svgs.PROBLEMS:
    print("LAYOUT PROBLEMS:")
    for x in svgs.PROBLEMS:
        print("  ", x)
open(sys.argv[2], "w").write(body + "\n")
print("wrote", sys.argv[2], len(body))

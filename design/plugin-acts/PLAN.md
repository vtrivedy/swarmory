# Plugins that bring their own verbs

**Goal.** Make every team feature (message board, task board, voting, review, handoff) a plugin you add in one file,
including the verbs agents call, without opening a way to fake a score or break comparability.

## The contract

A plugin is one Python file with one factory. Its params are in the design, so they are in the condition hash. Its
docstring, formatted with its params, is the agents' guide text. The factory returns any of these keys:

| Key | Type | Used by | Meaning |
|---|---|---|---|
| `acts` | `{verb: {field: Type}}` | door | Verbs agents may call, as `a.<plugin>.<verb>`. Types: `Str(max)`, `Int(lo, hi)`, `Enum(...)`, `Seat()`, `Target()`, `Ref()`, `Opt(T)`, `List(T, max)` |
| `public` | `{verb}` | door | These acts get no group, so a visibility rule cannot hide them from another group |
| `needs` | `[plugin]` | load | Other plugins this one reads. A missing one fails the load |
| `sees` | `(fact, seat, run) -> tick or None` | sight | When a seat receives a fact |
| `wakes` | `(seat, pending, run) -> tick or None` | sight | When a held seat starts its next turn |
| `refuse` | `(act, run) -> kind or None` | door | Refuse an act. `run` holds only facts delivered to the acting seat |
| `emit` | `(fact, run) -> [fact]` | kernel | Follow-up facts, only of kinds `m.<plugin>.*` |
| `render` | named, later | sight | How delivered facts are shown to agents. One per design |
| `panel` | JS, later | viewer | A viewer panel that registers with a disposer |

## Three laws

1. **Own your namespace, read everything.** A plugin's facts are `a.<plugin>.*` (written by agents through the door)
   and `m.<plugin>.*` (written through `emit`). It reads any fact. Plugins never call each other.
2. **Compose only by order-free rules.** `acts` is a disjoint union, so names cannot collide. `sees` and `wakes` take
   the max, and any `None` hides or holds. `refuse` refuses if any plugin refuses, with every kind logged in sorted
   order. `emit` is the union, sorted by (plugin, key).
3. **The sealed four stay sealed.** No plugin writes `sys.*`, `judge.*`, `meter.*` or `op.*`. Scores come only from
   the judge. A hook that raises ends the run with `sys.fault`.

## What moves out of the core

The core keeps `submit` (it feeds the judge) and `push` (the store's pre-receive hook writes it). `post`, `take` and
`note` become the `board`, `lease` and `notes` plugins. A standard kit (`kits/standard.toml`: board, lease, digest,
wake) gives today's behaviour in one line.

## How deepseek-harness does it, and what we keep

dsh's `tool-todo` plugin (`packages/todo/tool-todo/src/index.ts`, 213 lines, read) has `name`,
`inject = ['tools', 'sessionProjections']`, a `Config` schema and `apply(ctx, config)`. `apply` registers a session
projection (`init`, `apply(state, event)`) and a tool (`parameters` and `output` schemas, `execute(args, exec)`), and
`execute` calls `exec.agent.session.append('todo/write', ...)`.

| dsh | swarmory | Keep or drop |
|---|---|---|
| One package declares a tool and the fold over its events | One file declares acts and rules | keep the shape |
| `parameters` schema on the tool | `acts` field types, parsed at the door | keep |
| `Config` schema | factory params, hashed into the condition | keep |
| `inject` names services the plugin is handed | `needs` names plugins whose facts it reads; nothing is handed over | keep the check, drop the handle |
| `execute(args, exec)` runs arbitrary code with `ctx` | no execute: the door appends the fact, rules are pure | drop |
| Events dispatched in registration order; `internal/get` lets any plugin wrap any service (`vendor/cordis/src/reflect.ts:196`, read) | four hooks with order-free rules; no interception | drop |
| Hot reload | design fixed for a run, source hashed | drop |

## Evidence

`sketch.py` in this folder (328 lines, ran with `python3 -I sketch.py`):

| Check | Result |
|---|---|
| Plugin sizes | board 3, embargo 6, review 6, pulse 7, vote 15, lease 22 lines |
| Same scenario, plugins in all 720 orders (design order kept, not sorted) | 1 distinct log digest |
| Control: follow-up facts appended in plugin order instead of sorted | 2 distinct digests, so the sort is load-bearing |
| Unknown verb, bad enum, `Ref` to an undelivered fact, a second vote, a leased target | refused as `unknown_act`, `bad_args`, `bad_args: not_found`, `already_voted`, `leased` |
| Embargo applied to board posts, though embargo never names the board | red2 sees a red post at tick 0, blue1 at tick 4 |
| `review` without `board` | load fails: `review needs ['board']` |
| A plugin emitting `judge.verdict` | run fails: `rogue emitted judge.verdict` |
| Core verbs | `submit` (plus `push` from the hook); all others come from plugins |

**One interaction the sketch found.** Under an embargo, a seat does not see another group's lease. A refusal may
never reveal a hidden fact, so two groups could both claim one target. A plugin decides this explicitly: lease marks
`take` and `give` as `public` by default, so every group sees claims. `lease(public=False)` gives per-group claims.

## Cost and build impact

About 40 more core lines net (inferred from the sketch): field types about 35, a generic act path about 15, `public`
and `needs` about 7, minus the per-verb handlers for `post`, `take` and `note`, about 20. The door gains the generic
act path at step 3. Step 7 ports board and lease as plugins. The CLI and `--help` render from the same verb table, so
`swarmory vote cast tables` works with no CLI code, and an MCP `tools/list` can render from it later.

## Open

| Question | Default |
|---|---|
| Which roles get which plugin verbs | the design's per-seat `verbs` list, as today |
| Body size caps | `Str` max and `List` max are required, with no unbounded fields |
| `render` and `panel` | named in the design when the second renderer exists |

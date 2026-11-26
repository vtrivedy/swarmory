# Swarmory architecture diagrams

Source for the three diagrams of the design in `ARCH.md`. Each is Mermaid.

## 1. System: processes and trust boundaries

Solid boxes are processes. Cylinders are stored state. Every edge names what it carries and its auth. Keys stay in the
gateway, and the secret stays in the kernel. A `docker` candidate box and a Modal box cannot reach the run folder,
the secret, `private/` or a key. A local `process` box runs as the operator's uid. It carries no isolation claim on
either the seat or the candidate side until the step-6 test passes (`ARCH.md` 5.1).

```mermaid
flowchart LR
  subgraph OP["Operator machine"]
    CLI["swarmory CLI and lab<br/>run, ask, try, status, op<br/>strict parse, cid, row, versus"]
    GUIDE["guide.py<br/>guides/SEAT.md from verbs,<br/>mechanism docstrings, targets"]
    TRY["try<br/>scripted seats, no spend"]
    HIMP["import_harbor<br/>Harbor task to command-form mission"]
    VIEW["Viewer in the browser<br/>served by swarmory view"]
    OPTOK[("op token, 0600")]
  end

  subgraph SRV["Server: the laptop, or one Modal container on a Volume"]
    subgraph KP["Kernel process: core 890 lines, plus launcher and backends"]
      DOOR["door<br/>token check, closed schema,<br/>refuse hooks, group, sys.refusal, 404"]
      TICK["tick driver<br/>wall(period) or lockstep"]
      SIGHT["sight<br/>to, then sees, wakes, emit;<br/>inbox heap and ordinals per seat"]
      MECH["mechanisms<br/>embargo, quota, lease, stall,<br/>comms, wake, digest, knockout"]
      LOG["log<br/>keyed append, payload hash,<br/>fsync before notify, flock"]
      JUDGE["judge<br/>path fold, cases, JSON answers<br/>compared in process, typed verdict"]
      METER["meter<br/>budget tree, holds, prices usage<br/>from pinned rows, null cost"]
      STORE["store<br/>store.git, views/SEAT.git,<br/>pre-receive appends a.push"]
      LAUNCH["launcher and backends<br/>process, docker, modal"]
    end
    GW["Gateway process, trusted tier<br/>provider keys, subscription login,<br/>four token kinds; no secret"]
    RF[("Run folder<br/>boot.json, log.jsonl, store.git, views/,<br/>guides/, mission/, design/, server.lock")]
    SEC[("Kernel state outside the run folder<br/>secret, op, gateway tokens 0600,<br/>or Modal Secret")]
  end

  subgraph SB["Seat box, one per seat: process, docker or Modal sandbox"]
    WK["worker turn loop and CLI (computes act keys)<br/>harness: Antigravity, Claude Code, Codex,<br/>Deep Agents, pi, Command"]
    WF[("working folder and harness HOME<br/>outside the run folder")]
  end

  subgraph CB["Candidate box, one per check: Net = none"]
    RUN["runner<br/>cases on stdin, JSON answer lines on stdout"]
  end

  PROV["Model provider"]

  CLI -- "op steer, op stop, status, GET /log<br/>auth: op token" --> DOOR
  VIEW -- "GET /log?after=seq, steer box<br/>auth: op token" --> DOOR
  VIEW -. "finished run: reads files" .-> RF
  CLI -- "prepare, start kernel, row(folder)" --> RF
  GUIDE -- "guides/SEAT.md, guide hash into cid" --> RF
  TRY -- "scripted seats on a local kernel" --> DOOR
  HIMP -- "mission/ with private/ tests" --> CLI

  WK -- "next, inbox, post, take, submit, turn-end<br/>auth: seat.n.hmac" --> DOOR
  WK -- "git fetch views/SEAT, push seat/NAME<br/>smart HTTP, same token" --> STORE
  WK -- "model calls<br/>same seat token" --> GW
  WK --- WF

  GW -- "HTTPS, key or OAuth" --> PROV
  GW -- "who(token), meter.hold, raw usage, meter.pause<br/>auth: gateway token" --> METER

  DOOR --> LOG
  STORE -- "a.push" --> LOG
  METER -- "meter.hold, meter.charge" --> LOG
  TICK -- "sys.tick" --> LOG
  LOG -- "each new fact" --> SIGHT
  MECH -. "pure hooks, loaded at boot" .-> SIGHT
  MECH -. "refuse" .-> DOOR
  SIGHT -- "emit: derived facts" --> LOG
  SIGHT -- "commits named by delivered facts" --> STORE
  LOG -- "a.submit" --> JUDGE
  JUDGE -- "judge.attempt, judge.verdict,<br/>judge.sealed, meter.check" --> LOG
  JUDGE -- "Box.start tree, Box.exec cases<br/>no token, no network" --> RUN
  LAUNCH -- "start, exec, live, stop<br/>Docker or Modal credentials" --> SB
  LAUNCH -- "sys.session" --> LOG
  LOG -- "fsync, one writer" --> RF
  KP -. "reads at boot" .-> SEC
```

## 2. Run flow: one turn and one submission

```mermaid
sequenceDiagram
  autonumber
  participant W as Worker and CLI (seat box)
  participant H as Harness session
  participant D as Door
  participant S as Sight
  participant L as Log
  participant M as Meter (kernel)
  participant G as Gateway
  participant P as Provider
  participant ST as Store
  participant J as Judge
  participant C as Candidate box

  Note over L,S: sys.tick n appended by the tick driver
  W->>D: next (seat token seat.n.hmac)
  D->>S: verified seat, session
  S->>S: pop inbox heap up to tick n, compose wakes
  S->>L: sys.turn {seat, n, upto, shown, reasons}
  L-->>S: fsynced
  S-->>W: prompt: BRIEF, guide, delivered facts by ordinal with reasons
  W->>H: run one headless session (resume conversation)
  H->>ST: git fetch views/SEAT.git
  H->>G: model call (seat token)
  G->>M: who(token), then meter.hold {call, est}
  M->>L: meter.hold
  G->>P: forward with key or subscription login
  P-->>G: reply with usage
  G->>M: raw usage {input, cached, written, output, ms}
  M->>L: meter.charge, usd priced from pinned rows
  H->>D: inbox (PostToolUse hook, mid-turn)
  D->>S: pop heap up to the current tick
  S->>L: sys.turn.shown {seat, n, shown}
  H->>D: post --to blue (act key seat:session:turn:tool-call id, computed by the CLI)
  D->>D: key grammar, schema, group, refuse hooks over the seat's delivered view
  D->>L: a.post (or sys.refusal)
  L-->>S: limit audience by to, then sees per seat, push (tick, reason) to heaps, emit
  H->>ST: git push refs/heads/seat/NAME
  ST->>L: a.push {ref, sha} from pre-receive
  H->>D: submit T (commit)
  D->>D: commit pushed by this seat, else not_pushed
  D->>L: a.submit
  L-->>J: a.submit
  J->>L: judge.attempt {id: (seat, n)}, on = submit
  J->>J: refusals by closed kind, tree caps
  J->>L: meter.check {attempt, seat} keyed #check:ATTEMPT
  J->>J: path fold, bytes from git tree
  J->>C: Box.start(tree, Net=none), Box.exec(runner, stdin = gate cases)
  C-->>J: JSON answer lines {id, answer} on stdout (capped)
  J->>J: json.loads, type-check, compare in the judge's process
  J->>L: judge.verdict scored(score, landed), group = attempt's group
  L-->>S: sees per seat (embargo may delay other groups)
  S->>ST: line commit enters a view repo when the verdict is delivered
  H-->>W: session ends
  W->>D: turn-end
  D->>L: sys.turn.end {seat, n}
```

## 3. Data model

Everything under Run is stored as facts in `log.jsonl` or is a pure fold of them. Condition, Row and Comparison are
computed by the lab. Omitted on purpose: `Limits` (a field of Boot), `Refusal` (fields of Verdict and of `sys.refusal`
facts), and `Token` and `ActKey` (derived strings, `ARCH.md` section 3).

```mermaid
erDiagram
  EXPERIMENT ||--|{ ARM : "has"
  EXPERIMENT }o--|| MISSION : "names"
  ARM }o--|| DESIGN : "base plus overrides"
  ARM }o--|| CONDITION : "hashes to"
  CONDITION }o--|| MISSION : "covers"
  CONDITION }o--|| DESIGN : "covers"
  CONDITION ||--o{ RUN : "replicates"
  RUN ||--|| BOOT : "starts from"
  RUN ||--|{ FACT : "log of"
  RUN ||--|| ROW : "folds to"
  COMPARISON }o--|{ ROW : "reads"
  MISSION ||--|{ TARGET : "has"
  TARGET ||--|{ CASE : "try, gate or holdout file"
  DESIGN ||--|{ GROUP : "has"
  DESIGN ||--o{ MECHANISM : "uses"
  GROUP ||--|{ SEAT : "has"
  GROUP ||--|| LINE : "owns, default name = group"
  SEAT ||--|{ SESSION : "incarnations"
  SESSION ||--o{ TURN : "has"
  TURN ||--o{ ACT : "records"
  FACT ||--o{ DELIVERY : "delivered as"
  SEAT ||--o{ DELIVERY : "receives"
  SEAT ||--o{ CHARGE : "spends"
  ACT ||--o| ATTEMPT : "submit becomes"
  ATTEMPT }o--|| TARGET : "for"
  ATTEMPT }o--|| LINE : "on"
  ATTEMPT ||--|| VERDICT : "gets one"
  VERDICT }o--o| LINE : "moves when landed"
  LINE ||--o{ SEALED : "graded k times"

  FACT {
    int seq PK
    int tick
    string by
    string kind
    string key
    int on
    string to
    string group
    json body
  }
  DELIVERY {
    string seat FK
    int seq FK
    int tick
    string reason
    int ordinal
  }
  CONDITION {
    string cid PK
    hash mission_tree
    hash design_resolved
    hash mechanism_asts
    hash guide
    json price_rows
    json limits
    string tick_driver
    json harness_model_per_seat
    string box_kind
    hash core_ast
  }
  RUN {
    string cid FK
    int replicate
  }
  BOOT {
    string cid FK
    int replicate
    int seed
    string url
    string box_kind
    json prices
    json limits
    json provenance
  }
  ROW {
    string cid FK
    string arm
    int replicate
    int seed
    float gate
    float sealed
    float gap
    int landed
    int unlanded
    float usd
    json tokens
    int checks
    int turns
    float minutes
    json comms
    json refusals
    json sessions
    json provenance
    json flags_exclude
    json flags_caveat
  }
  COMPARISON {
    string question
    int n
    int k
    string spend_scalar
    float estimate
    json ci
    json caveats
    json excluded
  }
  TARGET {
    string id PK
    json paths
    json needs
    string metric
    string better
    float delta
    string runner
    int seconds
  }
  CASE {
    string id PK
    string call
    json args
    json want
  }
  SEAT {
    string name PK
    string group FK
    string harness
    string model
    string role
    json verbs
  }
  SESSION {
    string seat FK
    int n
    int start_seq
    string state
    string box_id
  }
  TURN {
    string seat FK
    int n
    int upto
    json shown
    json reasons
  }
  ACT {
    string by PK
    string kind PK
    string key PK
    json body
  }
  ATTEMPT {
    string seat PK
    int n PK
    string group
    string target FK
    string line FK
    string commit
    int tick
  }
  VERDICT {
    string attempt FK
    string tag
    float score
    bool landed
    json unlanded_paths
    string why
    string refusal_kind
    string refusal_text
  }
  CHARGE {
    string call PK
    string seat FK
    string model
    int input
    int cached
    int written
    int output
    float usd
    int ms
    bool incomplete
  }
  MECHANISM {
    string use
    json params
    string hooks
    bool separates
    string doc
  }
```

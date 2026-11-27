---
name: swarmory
description: Set up, run, watch, and analyze coding-agent swarms with Swarmory v3. Use when writing a mission or BRIEF.md, composing kits/plugins, running local or sealed container swarms, viewing/steering live runs, or analyzing paired multi-mission experiments.
---

# Swarmory v3 Guide

Swarmory makes **how a coding-agent swarm is organized** (coordination verbs, visibility, wake cadence, resets, budgets, model mix) a reproducible, game-proof experimental variable.

## Mandatory Owner Rules

| Rule | Requirement |
|---|---|
| **Inference & Spend** | Subscription first (`claude-code` OAuth, `codex` ChatGPT OAuth). **Zero** model or Modal spend without explicit owner go-ahead. Always run `--dry-run` or `calibrate` first. |
| **Secrets** | Never read, print, or pass provider keys, OAuth tokens, or operator tokens into seat boxes or chat output. |
| **Confinement** | Strict binary line: `process` = unsealed dev/smoke (`sealed: false`, never eligible for soundness claims); `container` (OCI `--network none` / `--internal` bridge) and `modal` = sealed (`sealed: true`). |
| **Git** | Never push or merge to `main` without explicit approval. No commit attribution lines. |

## Quick Start (Zero Spend)

```bash
# 1. Verify kernel, 6 core plugins, replay, permutation invariance, and zero leaks (0 spend, 0 keys)
uv run swarmory try

# 2. Discover available plugins and declarative kits
uv run swarmory plugins
uv run swarmory kits

# 3. Preflight a BRIEF.md-only folder without spending a cent
uv run swarmory run ./my-task --team claude-code:claude-haiku-4-5=2 --budget 5 --dry-run
```

## Quick-Run (`BRIEF.md` Only) vs Full Missions

| Mission Type | Files Required | Runner Mode | Epistemic Tier |
|---|---|---|---|
| **Quick-run folder** | `BRIEF.md` (+ optional `check.sh`) | `command` (auto-synthesized) | `gate_custom` (dev / real repos) |
| **Data-form mission** | `mission.toml`, `seed/`, `private/<id>.{gate,holdout}.jsonl` | `python-call` or `stdio` | **Sound** (when `box_kind = container` or `modal`) |
| **Repo test mission** | `mission.toml`, `seed/`, `private/<id>/` | `command` | `gate_custom` (never soundness-eligible) |

- **Sound missions** stream cases one-by-one over stdin/FD-1 via `runner.py` with `private/` absent from candidate boxes and `bytes` measured pre-extraction from `git ls-tree`.
- **Landing modes:** `landing = "replace"` (default, non-overlapping `paths`) or `landing = "merge"` (3-way `git merge-tree`, overlapping paths allowed).

## Composing Kits & Plugins

Expand reusable presets with `kit = "<name>"` (or `kits = [...]`) in `design.toml` — kits expand before `cid` hashing so `kit = "standard"` and its explicit plugin list share the exact same `cid`.

| Kit | Included Plugins | Use Case |
|---|---|---|
| `standard` | `board`, `lease`, `wake` | Default collaborative team |
| `embargo-islands` | `board`, `lease`, `embargo(6)`, `wake` | Periodic conference islands (separate lines per group) |
| `peer-review` | `board`, `lease`, `review`, `wake` | Advisory peer review anchored via top-level `--on ORDINAL` |
| `evolutionary` | `board`, `reset(3)`, `converge(8)`, `maverick(2)`, `wake` | Evolutionary resets, convergence early-stop, diversity enforcement |
| `double-blind` | `board`, `quorum(2)`, `vote(4)`, `wake` | Delphi `WAIT`-held reveal until `k` seats act + windowed voting |

All 17 trusted plugins live in `swarmory/plugins/` and compose order-freely over 4 pure hooks (`sees -> int|WAIT|None`, `wakes`, `refuse`, `emit` 1-ply) + 2 closed effects (`m.*.restart {seat, reset_to?, fresh_session?}`, `m.*.stop {why}`):
- **Verbs (`POST /act`):** `board`, `lease`, `review`, `vote`
- **Visibility & Cadence:** `embargo`, `quorum` (`WAIT`), `knockout` (seeded Bernoulli), `wake`, `digest`, `stagger`
- **Budgets & Guardrails:** `quota`, `comms`, `maverick`, `stall`, `winddown`
- **Closed Effects:** `reset` (`m.reset.restart`), `converge` (`m.converge.stop`)

## Experiments & Analysis (`lab.py`)

| Command | Purpose |
|---|---|
| `uv run swarmory calibrate RUN [RUN ...]` | Estimate baseline variance & MDE from 5–8 solo runs before multi-arm spend |
| `uv run swarmory ask EXP.toml` | Dry-run plan: prints missing/resumed replicates and per-arm verb/guide diffs |
| `uv run swarmory ask EXP.toml --go` | Run missing replicates interleaved by replicate block (requires owner go) |
| `uv run swarmory versus --team ... --solo ... [--solo-depth ...]` | Paired multi-mission contrasts vs Depth (`Solo` at `B`) and Width (`best_of_k` fractional `k` at `B/k`); refuses `process`/`gate_custom` for `--claim soundness` |
| `uv run swarmory row RUN` / `replay RUN` / `status RUN` | Pure-fold result row (`exclude` / `caveat` / `observed_models` / `comms`), disk replay check, and run health verdict |

## Pure-Reader Viewer & Opt-In Steering

```bash
# Read-only viewer (uses ViewToken; safe to share, /op rejected with 403)
uv run swarmory view runs/<run-folder>

# Local steering enabled (binds strictly to 127.0.0.1; activates OpToken steer/stop box)
uv run swarmory view runs/<run-folder> --steer --port 8765
```

- **Strict CSP:** Single self-contained HTML with zero external CDNs and zero `eval`.
- **Disposer Panels (`registerPanel(id, title, {onFact, render}) -> dispose`):** Replay Scrubber & Summary, Records Chart, Seat Lanes (`PAUSED`/`STALLED`/`restarts`), **"As Seen By Seat"** (exact delivered ordinals; embargoed facts absent), Comms & Acts Graph, Observational Traces (`traces/<seat>/`, strictly outside `log.jsonl` and ignored by `replay`/`cid`), and Opt-in Steer/Stop.
- **Observer Non-Interference:** Attaching a read-only viewer never writes to `log.jsonl` (byte-identical digest with or without viewer).

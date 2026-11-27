<p align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
</p>
<h1 align="center">swarmory</h1>
<p align="center"><b>Reproducible, game-proof coding-agent swarm experiments.</b></p>

Swarmory turns **how a swarm is organized** (coordination verbs, visibility, wake cadence, resets, budgets, model mix) into a clean experimental variable — backed by a **7-file core kernel (<900 LOC)**, absence-based Git views, an epistemic judge, native provider gateways, a pure-reader viewer, and local OCI / Modal cloud sandboxes.

## Quick Start (Zero Spend)

```sh
# Self-check core kernel, 6 plugins, hashseed replay, permutation invariance, and zero leaks
uv run swarmory try

# List available plugins and declarative kits
uv run swarmory plugins
uv run swarmory kits

# Preflight any BRIEF.md folder with zero spend
uv run swarmory run ./my-task --team claude-code:claude-haiku-4-5=2 --budget 5 --dry-run

# Inspect a live or completed run in the read-only viewer (opt-in --steer for local OpToken)
uv run swarmory view runs/<run-folder> [--steer]
```

## Architecture & Trust Tiers

| Tier | Files | Responsibility |
|---|---|---|
| **Core Kernel (<900 LOC)** | `swarmory/kernel/{log,door,sight,judge,meter,store,kernel}.py` | `flock` + group-commit `F_FULLFSYNC` `log.jsonl`, domain-separated tokens & plugin-verb door, `wall`/`lockstep` clocks & 4-hook plugin algebra (`sees`, `wakes`, `refuse`, `emit`), pre-extraction `ls-tree` epistemic judge, 5-bucket durable meter, absence-based `views/<seat>.git`. |
| **Trusted Runtime** | `gateway.py`, `gateway_routes.py`, `front.py`, `launcher.py`, `backends/{local,modal}.py`, `git_hook.py` | Native Anthropic / OpenAI / Gemini routes (API key + Claude/Codex OAuth), atomic `/internal/hold` on `internal.sock`, zero-secret `front` router, `process` (unsealed dev) vs `container`/`modal` (sealed) 4-verb `Box` backends, fail-closed `pre-receive` hook. |
| **Plugins & Kits (Owner TCB)** | `swarmory/plugins/*.py`, `kits/*.toml` | 17 composable order-free plugins (`board`, `lease`, `embargo`, `quota`, `stall`, `wake`, `comms`, `winddown`, `stagger`, `vote`, `review`, `digest`, `knockout`, `reset`, `converge`, `quorum`, `maverick`) + 5 kits (`standard`, `embargo-islands`, `peer-review`, `evolutionary`, `double-blind`). |
| **Research, Viewer & CLI** | `lab.py`, `view.py`, `viewer/view.html`, `cli.py`, `client.py`, `worker.py`, `harness/`, `runner.py`, `spec.py` | Paired multi-mission `Experiment`, Depth & Width (`best_of_k`) baselines, `calibrate`/`ask`/`versus`/`status`, strict-CSP disposer-panel viewer (`ViewToken` read-only + local `--steer` `OpToken`), 6 harnesses (`claude-code`, `codex`, `pi`, `deep-agents`, `antigravity`, `command`). |

## Core Invariants

- **Single Fsynced Truth:** Every durable fact (including `meter.hold`) is keyed by `(by, kind, key)` with canonical `(to, on, body)` payload-hash refusal and `F_FULLFSYNC`'d before reply.
- **Logical Non-Interference:** Every `a.*` fact carries `group = group(seat)`; seats fetch and push only to isolated `views/<seat>.git` (no `alternates`); seat HTTP responses never expose global `seq` or run-wide `spent`.
- **Epistemic Judge:** `private/` never enters candidate boxes; cases stream one-by-one over FD-1-duped `runner.py` (`python-call` / `stdio`); `command` targets are permanently `gate_custom`.
- **Binary Confinement:** `process` is unsealed dev mode (`sealed: false`, refused for `--claim soundness`); sealed claims require OCI `container` or `modal` sandboxes.
- **Order-Free Plugins:** Permuting plugins in `design.toml` yields byte-identical logs and identical `cid` (expanded kits + trusted ASTs hashed).

## Commands

| Command | Action |
|---|---|
| `uv run swarmory try` | Zero-arg, zero-spend self-check across core plugins & invariants |
| `uv run swarmory run MISSION [DESIGN] [--team ...] [--budget ...] [--box process\|container\|modal] [--dry-run]` | Preflight or run a mission (`mission.toml` or `BRIEF.md`-only) |
| `uv run swarmory ask EXP.toml [--go]` | Plan (dry-run) or execute interleaved multi-arm replicates |
| `uv run swarmory calibrate RUN...` | Estimate solo baseline MDE before multi-arm spend |
| `uv run swarmory versus --team ... --solo ... [--solo-depth ...] [--claim effect\|soundness]` | Equal-spend Depth & Width statistical contrasts |
| `uv run swarmory view RUN_OR_URL [--steer] [--port 8765]` | Pure-reader browser viewer (opt-in local steering) |
| `uv run swarmory export RUN_ID OUT_DIR` | Pull a Modal Volume run folder locally for offline replay & analysis |
| `uv run pytest -q` | Full verification & red-team test suite |

See [design/ARCH-REV3.md](design/ARCH-REV3.md) for the full specification and [skills/swarmory/SKILL.md](skills/swarmory/SKILL.md) for the operator guide.

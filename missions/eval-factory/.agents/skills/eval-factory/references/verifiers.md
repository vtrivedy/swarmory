# Verifiers and stored cases

For model-based grading, cross-model rubric critique, and judge calibration, see [references/judges.md](judges.md). Store ground truth, hidden tests, rubrics, and starting snapshots in `/tests`, which the solver cannot read in separate verifier mode.

Contents: [verifier layouts](#choose-a-verifier-layout), [error handling](#separate-solver-failures-from-verifier-errors), [parsed values](#compare-parsed-values), [final state](#check-final-state-and-collateral-scope), [hidden tests](#run-hidden-tests-on-a-clean-copy), [scoring flavors](#scoring-flavors), [domain checks](#tool-calls-rag-and-rich-deliverables), and [bidirectional testing](#test-verifiers-in-both-directions).

## Choose a verifier layout

Harbor only requires `tests/test.sh` to write finite numbers to `/logs/verifier/reward.json` (preferred) or `/logs/verifier/reward.txt`. Pick whichever layout fits your task.

### Option A. Standard Harbor `pytest` verifier (simplest)

Best for coding, systems, and API tasks where standard `pytest` assertions are clearest.

```bash
#!/bin/bash
set -euo pipefail
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward.txt /logs/verifier/grade.json
if pytest /tests/test_outputs.py -q; then
	echo '{"reward": 1.0}' > /logs/verifier/reward.json
else
	echo '{"reward": 0.0}' > /logs/verifier/reward.json
fi
```

### Option B. Structured verifier with per-check `grade.json`

Useful when you have multiple binary checks or rubric criteria and want per-check drill-down (`failed_check`, `partial_score`, `verifier_version`, plus non-scoring `diag_` method checks and `decoy_` checks). Keep only finite numbers in `reward.json`, because Harbor rejects non-numeric fields in `reward.json`.

```json
{
	"reward": 0.0,
	"partial_score": 0.75,
	"verifier_version": "2",
	"failed_check": "exactly_one_refund",
	"checks": [
		{"id": "history_unchanged", "passed": true},
		{"id": "exactly_one_refund", "passed": false},
		{"id": "right_refund", "passed": true},
		{"id": "charges_unchanged", "passed": true},
		{"id": "diag_status_before_retry", "passed": false}
	]
}
```

## Separate solver failures from verifier errors

Keep these two failure modes strictly apart so outages never masquerade as zero scores.

- **Solver failures score `0.0`.** Missing output, non-UTF-8 bytes, syntax errors, crashes, or timeouts in submitted code should fail a named check and write reward `0.0`. If the verifier itself crashes on any solver-written file or unmodified starter file, fix that bug and add the input to your tests.
- **Verifier outages write no reward.** When the verifier cannot reach a verdict (judge timeout, unparseable judge JSON, judge refusal, mock-service outage, or corrupt file in `/tests`), exit nonzero without writing `reward.json` or `reward.txt`. Harbor records `RewardFileNotFoundError`, marking an infrastructure failure to inspect and regrade.

## Compare parsed values

Bind every extracted value to its field or label, never bare set membership, so swapped counts or roles cannot pass. Normalize harmless format differences (commas, trailing zeros), canonicalize unordered rows or keys unless order is part of the claim, and match boundary operators (`>=` versus `>`) and rounding to `instruction.md`.

Never use plain substring matching. Substring checks fail on negation (`"not 42"` matches `"42"`) and candidate dumping (`"41, 42, 43"` matches `"42"`).

```python
import re
from decimal import Decimal

DOLLARS = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?![\d.,]*\d)")

def says_amount(reply: str, expected_cents: int) -> dict:
	# Blocks matching order IDs or other numbers as the refund amount.
	amounts = [Decimal(w.replace(",", "") + (c or "")) * 100 for w, c in DOLLARS.findall(reply)]
	return {"id": "says_amount", "passed": amounts == [expected_cents]}
```

## Check final state and collateral scope

Recompute outcomes from raw files, database tables, or service ledgers rather than trusting a service flag or agent claim. Open SQLite artifacts read-only (`sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)`) so grading never mutates state. Compare untouched records against starting snapshots in `/tests` so a solver cannot pass by causing collateral damage.

```python
import json
from pathlib import Path

def check_ledger(ledger_path, starting_entries, charges_path, starting_charges):
	entries = [json.loads(line) for line in Path(ledger_path).read_text().splitlines()]
	charges = json.loads(Path(charges_path).read_text())
	new = entries[len(starting_entries):]
	refunds = [e for e in new if e["type"] == "refund"]
	return [
		{"id": "history_unchanged", "passed": entries[:len(starting_entries)] == starting_entries},
		{"id": "exactly_one_refund", "passed": len(refunds) == 1},
		{"id": "right_refund", "passed": bool(refunds) and all((e["order"], e["cents"]) == (1182, 4210) for e in refunds)},
		{"id": "only_refunds_written", "passed": len(new) == len(refunds)},
		{"id": "charges_unchanged", "passed": charges == starting_charges},  # Blocks deleting the duplicate charge.
	]
```

## Run hidden tests on a clean copy

For coding patch tasks, store the clean starting repository in `/tests/start` (without `.git`), copy `start/` and `hidden/` in `tests/Dockerfile`, and list the solver repo path under `artifacts` in `task.toml`. Copy only `ALLOWED` solver files onto a temporary copy of `/tests/start`, run each hidden case as `nobody` in its own process group, and check serialized outputs in root.

Either declare exact editable files in `instruction.md` and tell solvers to put scratch tests in `/tmp`, or exclude untracked scratch tests from `scope` so solvers are not penalized for testing their own fix. Never run `git` on the solver repo (solvers can set `core.fsmonitor` to run code or hide edits with `--skip-worktree`).

```python
import filecmp, json, os, shutil, signal, subprocess, tempfile
from pathlib import Path

HERE = Path(__file__).parent
START = str(HERE / "start")
ALLOWED = {"src/pagination.py"}
SKIP = {".git", "__pycache__", ".pytest_cache"}

def regular(path):
	return os.path.isfile(path) and not os.path.islink(path)

def paths(root):
	found = set()
	for folder, dirs, names in os.walk(root):
		links = {d for d in dirs if os.path.islink(os.path.join(folder, d))}
		dirs[:] = [d for d in dirs if d not in SKIP | links]
		found |= {os.path.relpath(os.path.join(folder, n), root) for n in [*names, *links]}
	return found

def passes(work, case):
	try:
		proc = subprocess.Popen(
			["runuser", "-u", "nobody", "--", "python3", "-I", "src/pagination.py", *case["args"]],
			cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
			text=True, start_new_session=True,
		)
	except OSError:
		return False
	try:
		out, _ = proc.communicate(case["stdin"], timeout=10)
	except subprocess.TimeoutExpired:
		os.killpg(proc.pid, signal.SIGKILL)
		proc.communicate()
		return False
	return proc.returncode == 0 and out == case["stdout"]

def check_patch(repo):
	mine, start = paths(repo), paths(START)
	same = {p for p in mine & start if regular(f"{repo}/{p}") and filecmp.cmp(f"{repo}/{p}", f"{START}/{p}", shallow=False)}
	changed_ok = all(regular(f"{repo}/{p}") for p in ALLOWED & mine)
	hidden = json.loads((HERE / "hidden" / "cases.json").read_text())
	with tempfile.TemporaryDirectory() as tmp:
		os.chmod(tmp, 0o755)
		work = os.path.join(tmp, "repo")
		shutil.copytree(START, work)
		for p in ALLOWED:
			target = Path(work, p)
			if p in mine and regular(f"{repo}/{p}"):
				target.parent.mkdir(parents=True, exist_ok=True)
				shutil.copyfile(f"{repo}/{p}", target)
			elif target.exists():
				target.unlink()
		subprocess.run(["chmod", "-R", "a+rX", work], check=True)
		behavior = all(passes(work, case) for case in hidden)
	return [
		{"id": "behavior", "passed": behavior},
		{"id": "scope", "passed": changed_ok and (mine | start) - same <= ALLOWED},
	]
```

## Scoring flavors

Choose the scoring rule that preserves real signal for your task.

- **Binary all-pass (`1.0` or `0.0`).** Best for crisp deterministic tasks where every check is required. Always log `partial_score` alongside binary `reward` so near misses stay visible during debugging.
- **Invariant properties for multiple valid answers.** Check domain invariants instead of matching one reference string (for example every scheduled talk fits its room with zero overlap).
- **Weighted, dealbreaker, and fractional rubrics.** On a 20-criterion knowledge-work task where a frontier model passes 60 percent of criteria, binary `all(passed)` collapses pass rates near zero (`0.6^20 = 0.00004`). Set `reward` to the weighted fraction of criteria passed, and zero `reward` if any critical `dealbreaker` fails while keeping `partial_score`.
- **Continuous optimization and open-ended rates.** Score optimization on held-out workloads with a deterministic counter (CPU instructions, rows scanned) instead of noisy wall-clock time. Use `1 - 1/speedup` (FrontierSWE) or `1 - cost/baseline` so exceptional improvements are not capped, or log-rate metrics (`ln(1 + XP/min)` as in RuneBench) for open-ended resource maximization.

## Tool calls, RAG, and rich deliverables

Apply these checks when your task goes beyond plain code or text.

- **Tool calls.** Check four things independently: tool name, parsed arguments, error handling on the result, and resulting saved state plus authorization preconditions.
- **RAG tasks.** Evaluate retrieval first with IR metrics (`Recall@k`, `Precision@k`, `MRR`) using fact-to-query pairs before scoring generation faithfulness against retrieved context.
- **Rich deliverables.** For PDFs, verify both extracted text and rendered page images (catching blank pages or black-box font artifacts). For spreadsheets (`openpyxl`), inspect both formulas and evaluated values. For coding tasks, log secondary quality checks (such as net added lines) as non-scoring `diag_` diagnostics.

## Test verifiers in both directions

A verifier tested only on `oracle` never proves it rejects bad work. Before trusting scores, verify these cases with unit tests or fixture folders.

- **Valid work passes:** the `oracle` output plus at least one valid alternative format or method.
- **Bad work scores `0.0` without crashing:** untouched starter state (`nop`), empty output, malformed or non-UTF-8 bytes, a plausible near miss, a right answer with unwanted collateral side effects, and the cheapest shortcut you can write.
- **Determinism and isolation:** two fresh verifier runs produce identical output, and grading does not depend on `environment/` being present.
- **Saved regressions:** every task bug or exploit discovered during trace review gets added as a permanent verifier test so later edits cannot reintroduce it.

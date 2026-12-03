"""Deterministic grader for swarmory/build."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

CASES: dict[str, tuple[str, str, list[tuple[list[object], object]]]] = {
    "f1": (
        "units.f1",
        "add",
        [
            ([2, 3], 5),
            ([-1, 1], 0),
            ([100, -42], 58),
            ([0, 0], 0),
            ([-17, -25], -42),
        ],
    ),
    "f2": (
        "units.f2",
        "mul",
        [
            ([3, 4], 12),
            ([-2, 5], -10),
            ([0, 99], 0),
            ([-6, -7], 42),
            ([1, -13], -13),
        ],
    ),
    "f3": (
        "units.f3",
        "neg",
        [
            ([5], -5),
            ([-7], 7),
            ([0], 0),
            ([12345], -12345),
        ],
    ),
    "f4": (
        "units.f4",
        "dot",
        [
            ([[1, 2, 3], [4, 5, 6]], 32),
            ([[], []], 0),
            ([[1, 2], [3, 4]], 11),
            ([[-2, 3, 0], [4, -1, 9]], -11),
            ([[7], [-3]], -21),
        ],
    ),
    "f5": (
        "units.f5",
        "sub",
        [
            ([10, 3], 7),
            ([3, 10], -7),
            ([0, 4], -4),
            ([-5, -8], 3),
            ([0, 0], 0),
        ],
    ),
    "f6": (
        "units.f6",
        "dist2",
        [
            ([[1, 2], [4, 6]], 25),
            ([[0, 0, 0], [1, 2, 2]], 9),
            ([[], []], 0),
            ([[5, -3], [5, -3]], 0),
            ([[-1, 2, -3], [2, -2, 1]], 41),
        ],
    ),
}

_PROBE = """
import importlib, json, sys
work, mod_name, fn_name, cases_json = sys.argv[1:5]
sys.path.insert(0, work)
mod = importlib.import_module(mod_name)
fn = getattr(mod, fn_name)
for args, want in json.loads(cases_json):
    got = fn(*args)
    if isinstance(got, bool) or got != want:
        sys.stderr.write(f"FAIL {mod_name}.{fn_name}{tuple(args)!r}: got {got!r}, want {want!r}\\n")
        raise SystemExit(1)
"""


def run_unit(work_dir: Path, unit_id: str) -> float:
    mod_name, fn_name, cases = CASES[unit_id]
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-I", "-c", _PROBE, str(work_dir), mod_name, fn_name, json.dumps(cases)],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except subprocess.TimeoutExpired:
        print(f"{unit_id}: timeout")
        return 0.0
    if proc.returncode == 0:
        print(f"{unit_id}: pass ({len(cases)} cases)")
        return 1.0
    err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[-1]
    print(f"{unit_id}: fail ({err})")
    return 0.0


def main() -> int:
    work_dir = Path(sys.argv[1]).resolve()
    out_path = Path(sys.argv[2]).resolve()
    scores: dict[str, float] = {}
    for unit_id in CASES:
        scores[unit_id] = run_unit(work_dir, unit_id)
    passed = sum(1 for v in scores.values() if v >= 1.0)
    total = len(CASES)
    reward = 1.0 if passed == total else (0.0 if passed == 0 else round(passed / total, 4))
    payload = {"reward": reward, **scores}
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"SUMMARY: {passed}/{total} passed, reward={reward}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Deterministic grader for swarmory/golf."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_PROBE = """
import importlib
import sys

work = sys.argv[1]
sys.path.insert(0, work)
sol = importlib.import_module("solution")

for name in ("primes", "roman", "fizz"):
    if not hasattr(sol, name) or not callable(getattr(sol, name)):
        sys.stderr.write(f"missing callable solution.{name}\\n")
        raise SystemExit(1)


def want_primes(n):
    out, k = [], 2
    while len(out) < n:
        if all(k % p for p in out if p * p <= k):
            out.append(k)
        k += 1
    return out


def want_roman(n):
    out = ""
    for v, s in (
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ):
        while n >= v:
            out += s
            n -= v
    return out


def want_fizz(n):
    return "\\n".join(
        ("Fizz" * (i % 3 == 0) + "Buzz" * (i % 5 == 0)) or str(i)
        for i in range(1, n + 1)
    )


for n in (0, 1, 2, 3, 5, 10, 25, 100, 500, 1000):
    got = sol.primes(n)
    want = want_primes(n)
    if type(got) is not list or got != want:
        sys.stderr.write(f"FAIL primes({n}): got {str(got)[:80]!r}, want {str(want)[:80]!r}\\n")
        raise SystemExit(1)

for n in range(1, 4000):
    got = sol.roman(n)
    want = want_roman(n)
    if type(got) is not str or got != want:
        sys.stderr.write(f"FAIL roman({n}): got {got!r}, want {want!r}\\n")
        raise SystemExit(1)

for n in (1, 3, 5, 15, 30, 100, 300):
    got = sol.fizz(n)
    want = want_fizz(n)
    if type(got) is not str or got != want:
        sys.stderr.write(f"FAIL fizz({n}): got {str(got)[:80]!r}, want {str(want)[:80]!r}\\n")
        raise SystemExit(1)

print("PASS: primes(10 cases), roman(1..3999), fizz(7 cases)")
"""


def main() -> int:
    work_dir = Path(sys.argv[1]).resolve()
    out_path = Path(sys.argv[2]).resolve()
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-I", "-c", _PROBE, str(work_dir)],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=30.0,
        )
    except subprocess.TimeoutExpired:
        print("FAIL: candidate timed out after 30s")
        out_path.write_text(json.dumps({"ok": False, "reason": "timeout"}) + "\n", encoding="utf-8")
        return 0
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.returncode == 0:
        out_path.write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
        return 0
    err = (proc.stderr or f"exit {proc.returncode}").strip()
    print(err)
    out_path.write_text(json.dumps({"ok": False, "reason": err[:200]}) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

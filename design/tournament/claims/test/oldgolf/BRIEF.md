# Golf three functions down to the fewest bytes

## Goal

`solution.py` defines three functions: `primes(n)`, `roman(n)` and `fizz(n)`. Make `solution.py` as short as you can,
in bytes, while every test in `check/` still passes. The tests say exactly what each function must return.

## The check

`sh check.sh` runs the tests on `solution.py` alone and prints `SCORE <bytes>`: the size of every file in the repo
except the mission's own (`check.sh`, `check/`, this brief, `team.toml` and `skills/`). Lower is better. The gate runs
it on each submission, so only a passing, shorter solution moves main.

Python 3.12, standard library only. Run `sh check.sh` yourself before you submit.

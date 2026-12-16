# Six Python functions with dependencies

Implement six functions across `units/f1.py` through `units/f6.py` inside `/app`.

## Required functions

- `units/f1.py`: `add(a, b)` returns `a + b`.
- `units/f2.py`: `mul(a, b)` returns `a * b`.
- `units/f3.py`: `neg(x)` returns `-x`.
- `units/f4.py`: `dot(u, v)` returns the dot product of sequences `u` and `v`. Use `add` from `units.f1` and `mul` from `units.f2`. Return `0` for empty sequences.
- `units/f5.py`: `sub(a, b)` returns `a - b`. Use `add` from `units.f1` and `neg` from `units.f3`.
- `units/f6.py`: `dist2(u, v)` returns the squared Euclidean distance between sequences `u` and `v`. Use `dot` from `units.f4` and `sub` from `units.f5`. Return `0` for empty sequences.

## Local checks and rules

Run `sh try.sh f1` through `sh try.sh f6` to run the starter smoke tests. Do not modify `tests/` or `try.sh`.

When working in a team, coordinate ownership with issues and merge verified changes on the shared branch before the run stops. Grading runs privately against hidden tests after the run finishes.

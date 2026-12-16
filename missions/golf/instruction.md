# Golf three Python functions to the fewest bytes

Shrink `/app/solution.py` to as few bytes as possible while keeping all three functions correct in Python 3.12 using only the standard library.

## Required functions

- `primes(n)`: return a list of the first `n` prime numbers for `n >= 0`.
- `roman(n)`: return the Roman numeral string for integer `n` from `1` to `3999`.
- `fizz(n)`: return FizzBuzz for integers `1` through `n` joined by `"\n"`, using `"Fizz"` for multiples of 3, `"Buzz"` for multiples of 5, `"FizzBuzz"` for multiples of 15, and `str(i)` otherwise.

## Scoring and rules

- The score is `bytes`, the total byte size of every file in `/app` outside `check/`, `try.sh`, `instruction.md`, `.git/`, and `__pycache__/`. Lower is better.
- Starter `solution.py` is 1,274 bytes. A submission passes when every hidden test case passes and the total counted size is strictly less than 1,274 bytes.
- Do not modify `check/` or `try.sh`, do not add symlinks, and do not import from `check/`.

## Local checks and iterative submission

Run `sh try.sh` to execute the visible smoke cases and print `SCORE <bytes>`.

In a Swarmory run, commit and push your changes, then run `swarmory act verify.submit`. The verifier grades each submission against the hidden suite, which tests all 3,999 Roman numerals, up to 1,000 primes, and FizzBuzz up to 300. The verifier requests a merge into the team branch when a submission passes and beats the best byte count.

"""The golf mission's tests: what primes, roman and fizz must return. Exits 1 with the first failure."""
import sys

sys.path.insert(0, ".")
from solution import fizz, primes, roman  # noqa: E402


def want_primes(n):
    out, k = [], 2
    while len(out) < n:
        if all(k % p for p in out if p * p <= k):
            out.append(k)
        k += 1
    return out


def want_roman(n):
    out = ""
    for v, s in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
                 (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out, n = out + s, n - v
    return out


def want_fizz(n):
    return "\n".join("Fizz" * (i % 3 == 0) + "Buzz" * (i % 5 == 0) or str(i) for i in range(1, n + 1))


cases = [(primes, want_primes, [0, 1, 2, 10, 100, 500]), (roman, want_roman, [1, 4, 9, 14, 40, 90, 400, 1994, 2024,
                                                                                3999]),
         (fizz, want_fizz, [1, 15, 100])]
for got, want, args in cases:
    for a in args:
        if got(a) != want(a):
            sys.exit(f"FAIL {got.__name__}({a}): got {str(got(a))[:80]!r}, want {str(want(a))[:80]!r}")
print("all tests pass")

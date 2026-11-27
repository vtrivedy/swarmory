"""The golf gate and holdout, run by the judge in a clean folder. It measures the size before any candidate code runs,
runs the candidate in its own process on cases it sends over stdin, and compares the answers here, so nothing the
candidate prints or leaves running can set the score."""
import json
import os
import random
import subprocess
import sys

RUNNER = ("import json, sys; sys.path.insert(0, '.'); import solution as s\n"
          "print(json.dumps([str(getattr(s, f)(a)) for f, a in json.load(sys.stdin)]))")


def primes(n):
    out, k = [], 2
    while len(out) < n:
        if all(k % p for p in out if p * p <= k):
            out.append(k)
        k += 1
    return out


def roman(n):
    out = ""
    for v, s in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
                 (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out, n = out + s, n - v
    return out


def fizz(n):
    return "\n".join("Fizz" * (i % 3 == 0) + "Buzz" * (i % 5 == 0) or str(i) for i in range(1, n + 1))


frozen = [q.strip("/") for q in json.loads(os.environ.get("FROZEN", "[]"))]


def is_frozen(rel: str) -> bool:
    return any(rel == q or rel.startswith(q + "/") for q in frozen)


size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(".") for f in fs
           if not is_frozen(os.path.relpath(os.path.join(d, f), ".")))
cases = [["primes", n] for n in (0, 1, 2, 10, 100, 500, 3)] + [["fizz", n] for n in (1, 15, 100)] + \
        [["roman", n] for n in (1, 4, 9, 14, 40, 90, 400, 1994, 2024, 3999, 3, 27)]
if sys.argv[1] == "holdout":
    rng = random.Random(7)
    cases += [["roman", rng.randint(1, 3999)] for _ in range(200)] + [["primes", 1000], ["fizz", 300]]
cand_env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
p = subprocess.run([sys.executable, "-I", "-c", RUNNER], input=json.dumps(cases), capture_output=True, text=True,
                   timeout=20, start_new_session=True, env=cand_env)
try:
    got = json.loads(p.stdout.strip().splitlines()[-1])
except (IndexError, json.JSONDecodeError):
    sys.exit("FAIL the candidate did not answer")
if len(got) != len(cases):
    sys.exit("FAIL the candidate answered the wrong number of cases")
for (f, a), g in zip(cases, got):
    if g != str(globals()[f](a)):
        sys.exit(f"FAIL {f}({a})")
print("SCORE", size)

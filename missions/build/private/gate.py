"""The build gate: the target's frozen test, then a private check that fN calls the functions it needs."""
import os
import subprocess
import sys

t = os.environ["TARGET"]
p = subprocess.run([sys.executable, "-I", f"tests/test_{t}.py"], capture_output=True, text=True, timeout=20)
if p.returncode:
    sys.exit(f"FAIL {t}")
needs = {"f4": ["add", "mul"], "f5": ["add", "neg"], "f6": ["dot", "sub"]}.get(t, [])
missing = [n for n in needs if n not in open(f"units/{t}.py").read()]
if missing:
    sys.exit(f"FAIL {t} does not call {', '.join(missing)}")
print("pass")

#!/bin/sh
set -eu

cat <<'EOF' > /app/units/f1.py
def add(a, b):
    return a + b
EOF

cat <<'EOF' > /app/units/f2.py
def mul(a, b):
    return a * b
EOF

cat <<'EOF' > /app/units/f3.py
def neg(x):
    return -x
EOF

cat <<'EOF' > /app/units/f4.py
from units.f1 import add
from units.f2 import mul


def dot(u, v):
    total = 0
    for a, b in zip(u, v):
        total = add(total, mul(a, b))
    return total
EOF

cat <<'EOF' > /app/units/f5.py
from units.f1 import add
from units.f3 import neg


def sub(a, b):
    return add(a, neg(b))
EOF

cat <<'EOF' > /app/units/f6.py
from units.f4 import dot
from units.f5 import sub


def dist2(u, v):
    diff = [sub(a, b) for a, b in zip(u, v)]
    return dot(diff, diff)
EOF

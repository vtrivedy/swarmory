#!/bin/sh
set -e
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
cp -R solution.py check "$t"
(cd "$t" && python3 -B -I check/cases.py) > "$t/out" 2>&1 || { cat "$t/out"; exit 1; }
cat "$t/out"
python3 -B -c "
import os
skip = ('check/', 'try.sh', 'instruction.md', '.git/', '__pycache__/')
total = 0
for d, ds, fs in os.walk('.'):
    ds[:] = [x for x in ds if x not in ('.git', '__pycache__')]
    for f in fs:
        rel = os.path.join(d, f)[2:]
        if not rel.startswith(skip):
            total += os.path.getsize(os.path.join(d, f))
print('SCORE', total)
"

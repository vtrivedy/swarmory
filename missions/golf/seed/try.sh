set -e
t=$(mktemp -d)
cp -R solution.py check "$t"
(cd "$t" && python3 -I check/cases.py) > "$t/out" 2>&1 || { cat "$t/out"; exit 1; }
cat "$t/out"
python3 -c "
import os
mission = ('check/', 'try.sh', 'BRIEF.md', '.git/')
print('SCORE', sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk('.') for f in fs
                   if not os.path.join(d, f)[2:].startswith(mission)))"

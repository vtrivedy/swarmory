#!/bin/sh
set -eu

mkdir -p /logs/verifier

WORK=$(mktemp -d)
OUT=$(mktemp)
trap 'rm -rf "$WORK" "$OUT"' EXIT

python3 -B -I - "$WORK" <<'PY'
import os
import shutil
import sys
from pathlib import Path

work = Path(sys.argv[1])
src_units = Path("/app/units")
if src_units.is_dir() and not src_units.is_symlink():
    dst_units = work / "units"
    dst_units.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src_units, followlinks=False):
        dirs[:] = [d for d in dirs if d != "__pycache__" and not (Path(root) / d).is_symlink()]
        rel_root = Path(root).relative_to(src_units)
        for name in files:
            src_fp = Path(root) / name
            if src_fp.is_symlink() or not src_fp.is_file():
                continue
            dst_fp = dst_units / rel_root / name
            dst_fp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_fp, dst_fp)
PY

chmod -R a+rX "$WORK"
chown nobody "$OUT"
chmod 600 "$OUT"

su -s /bin/sh nobody -c "python3 -B -I /tests/grade.py '$WORK' '$OUT'"

python3 -B -I - "$OUT" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
reward = float(data["reward"])
Path("/logs/verifier/reward.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
Path("/logs/verifier/reward.txt").write_text(f"{reward}\n", encoding="utf-8")
PY

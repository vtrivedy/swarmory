#!/bin/sh
set -eu

mkdir -p /logs/verifier

WORK=$(mktemp -d)
META=$(mktemp)
OUT=$(mktemp)
trap 'rm -rf "$WORK" "$META" "$OUT"' EXIT

python3 -B -I - "$WORK" "$META" <<'PY'
import json
import os
import shutil
import sys
from pathlib import Path

BASELINE_BYTES = 1274
SKIP_TOP = {"check", "try.sh", "instruction.md", ".git", "__pycache__"}

work = Path(sys.argv[1])
meta = Path(sys.argv[2])
app = Path("/app")

def fail(reason: str) -> None:
    print(f"FAIL: {reason}")
    meta.write_text(json.dumps({"eligible": False, "reason": reason}) + "\n", encoding="utf-8")
    raise SystemExit(0)

if not app.is_dir():
    fail("missing /app directory")

total_bytes = 0
for root, dirs, files in os.walk(app, followlinks=False):
    root_p = Path(root)
    rel_root = root_p.relative_to(app)
    kept_dirs = []
    for d in dirs:
        dp = root_p / d
        if rel_root == Path(".") and d in SKIP_TOP:
            continue
        if d in (".git", "__pycache__"):
            continue
        if dp.is_symlink():
            fail(f"symlinks are not allowed: {dp.relative_to(app)}")
        kept_dirs.append(d)
    dirs[:] = kept_dirs
    for name in files:
        if rel_root == Path(".") and name in SKIP_TOP:
            continue
        fp = root_p / name
        rel = fp.relative_to(app)
        if fp.is_symlink():
            fail(f"symlinks are not allowed: {rel}")
        if not fp.is_file():
            fail(f"non-regular file not allowed: {rel}")
        size = fp.stat().st_size
        total_bytes += size
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fp, dst)

if not (work / "solution.py").is_file():
    fail("missing solution.py")
if total_bytes <= 0:
    fail("empty candidate submission")
if total_bytes >= BASELINE_BYTES:
    fail(f"total size {total_bytes} bytes does not beat starter baseline ({BASELINE_BYTES} bytes)")

meta.write_text(json.dumps({"eligible": True, "bytes": total_bytes}) + "\n", encoding="utf-8")
PY

ELIGIBLE=$(python3 -B -I - "$META" <<'PY'
import json, sys
from pathlib import Path
print("1" if json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")).get("eligible") else "0")
PY
)

if [ "$ELIGIBLE" != "1" ]; then
    printf '{"reward": 0.0}\n' > /logs/verifier/reward.json
    printf '0.0\n' > /logs/verifier/reward.txt
    exit 0
fi

chmod -R a+rX "$WORK"
chown nobody "$OUT"
chmod 600 "$OUT"

su -s /bin/sh nobody -c "python3 -B -I /tests/grade.py '$WORK' '$OUT'"

python3 -B -I - "$META" "$OUT" <<'PY'
import json
import sys
from pathlib import Path

meta = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
res = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
if res.get("ok"):
    size = int(meta["bytes"])
    payload = {"reward": 1.0, "bytes": size}
    Path("/logs/verifier/reward.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
    Path("/logs/verifier/reward.txt").write_text("1.0\n", encoding="utf-8")
    print(f"SCORE: reward=1.0 bytes={size}")
else:
    Path("/logs/verifier/reward.json").write_text(json.dumps({"reward": 0.0}) + "\n", encoding="utf-8")
    Path("/logs/verifier/reward.txt").write_text("0.0\n", encoding="utf-8")
    print("SCORE: reward=0.0")
PY

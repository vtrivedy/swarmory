import importlib.util
import sys
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("ulog", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
p = Path(tempfile.mkdtemp()) / "log.jsonl"
log = m.Log(p)
a = log.append("judge", "judge/x", {"type": "verdict", "score": 10}, key="v/a1")
b = log.append("judge", "judge/x", {"type": "verdict", "score": 99}, key="v/a1")
print("reused key, different args: returned score", b["score"], "| same event", a is b,
      "| lines on disk", len(p.read_text().splitlines()))
c = log.append("a", "chat", {"text": "seen by a reader"})
print("event c seq", c["seq"])
log.file.close()
raw = p.read_text()
p.write_text(raw[:-10])
log2 = m.Log(p)
e = log2.append("b", "chat", {"text": "different event"})
print("after torn-tail restart, new event seq", e["seq"], "| text", e["text"])

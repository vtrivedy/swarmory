import importlib.util
import pathlib
import sys
import tempfile

spec = importlib.util.spec_from_file_location("log", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
d = pathlib.Path(tempfile.mkdtemp())
L = m.Log(d / "log.jsonl")
a = L.append("judge", "judge/x", {"type": "verdict", "score": 10}, key="verdict/a0")
b = L.append("judge", "judge/x", {"type": "verdict", "score": 99}, key="verdict/a0")
print("reused key with new args returns score", b["score"], "and raises nothing")
c = L.append("agent-1", "chat", {"seq": 999, "by": "judge", "text": "hi"})
print("body carrying seq and by gets seq", c["seq"], "by", c["by"])
print("units/f1.py.x counts as inside units/f1.py:", "units/f1.py.x".startswith(tuple(["units/f1.py"])))

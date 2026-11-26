import importlib.util, sys, pathlib, tempfile
spec = importlib.util.spec_from_file_location("ulog", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
d = pathlib.Path(tempfile.mkdtemp()); p = d / "log.jsonl"
L = m.Log(p)
a = L.append("a1", "chat", {"text": "first", "seq": 99, "by": "judge"}, key="k1")
b = L.append("a1", "chat", {"text": "DIFFERENT"}, key="k1")
print("envelope protected:", a["seq"] == 1 and a["by"] == "a1")
print("reused key with new args returns stale first event:", b is a, b["text"])
L.file.close()
with open(p, "a") as f:
    f.write('{"torn":')
L2 = m.Log(p)
print("torn tail dropped:", len(L2.events) == 1)
got = L2.read(0, lambda t: True)
print("read has no addressing, a reader sees every visible topic:", [e["topic"] for e in got])

import json, os, sys
root = sys.argv[1]
targets = sys.argv[2:]
runtime = {t: [] for t in targets}
dev = {t: 0 for t in targets}
for base in ("packages", "apps"):
    for dp, dn, fn in os.walk(os.path.join(root, base)):
        dn[:] = [d for d in dn if d not in ("node_modules", "lib", "dist")]
        if "package.json" not in fn:
            continue
        try:
            j = json.load(open(os.path.join(dp, "package.json")))
        except Exception:
            continue
        for t in targets:
            if t in (j.get("dependencies") or {}) or t in (j.get("peerDependencies") or {}):
                runtime[t].append(j.get("name"))
            elif t in (j.get("devDependencies") or {}):
                dev[t] += 1
for t in targets:
    print(t, "runtime fan-in", len(runtime[t]), "dev-only", dev[t])
    if len(sys.argv) and t.endswith("agent-loop"):
        print("   ", sorted(runtime[t]))

import json, os, sys
root = sys.argv[1]
pk = {}
SKIP_DIRS = {"node_modules", "lib", "dist", "." + "git"}
for base in ("packages", "vendor", "apps"):
    for dp, dn, fn in os.walk(os.path.join(root, base)):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        if "package.json" in fn:
            try:
                j = json.load(open(os.path.join(dp, "package.json")))
            except Exception:
                continue
            if "name" in j:
                pk[j["name"]] = (dp, j)
EXT = (".ts", ".tsx", ".js", ".mjs", ".cjs", ".vue", ".rs", ".py")
TESTDIRS = {"__tests__", "tests", "test"}


def src_lines(d, tests=False):
    n = 0
    s = os.path.join(d, "src")
    if not os.path.isdir(s):
        return 0
    for dp, dn, fn in os.walk(s):
        dn[:] = [x for x in dn if x != "node_modules" and (tests or x not in TESTDIRS)]
        for x in fn:
            if x.endswith(EXT) and (tests or not (".test." in x or ".spec." in x)):
                with open(os.path.join(dp, x), errors="ignore") as fh:
                    n += sum(1 for _ in fh)
    return n


def closure(names):
    seen = set()
    stack = list(names)
    while stack:
        n = stack.pop()
        if n in seen or n not in pk:
            continue
        seen.add(n)
        j = pk[n][1]
        for k in ("dependencies", "peerDependencies"):
            for dep, v in (j.get(k) or {}).items():
                if str(v).startswith("workspace:"):
                    stack.append(dep)
    return seen


mode = sys.argv[2]
if mode == "bundle":
    b = pk[sys.argv[3]][1]
    direct = list(b.get("dependencies", {}))
    c = closure(direct)
    tot = 0
    totv = 0
    rows = []
    for n in sorted(c):
        l = src_lines(pk[n][0])
        rel = os.path.relpath(pk[n][0], root)
        if rel.startswith("vendor"):
            totv += l
        else:
            tot += l
        rows.append((l, n, rel))
    if len(sys.argv) > 4:
        for r in sorted(rows, reverse=True):
            print(f"{r[0]:7d} {r[1]} {r[2]}")
    print("closure", len(c), "direct", len(direct), "dsh src lines", tot, "vendor src lines", totv)
elif mode == "all":
    tot = 0
    totv = 0
    for name, (d, j) in pk.items():
        l = src_lines(d)
        if os.path.relpath(d, root).startswith("vendor"):
            totv += l
        else:
            tot += l
    print("packages", len(pk), "dsh src lines", tot, "vendor src lines", totv)
elif mode == "pkg":
    for name in sys.argv[3:]:
        d = pk[name][0]
        print(src_lines(d), src_lines(d, True), name, os.path.relpath(d, root))

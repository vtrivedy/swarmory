"""Hand-placed inline SVG diagrams for the architecture page. Every number comes from ARCH.md."""
import html

E = html.escape
CW = {"h": 7.0, "r": 7.0, "d": 6.3, "m": 6.6, "bn": 6.0}
FS = {"h": 12, "r": 12, "d": 10.5, "m": 11, "bn": 10}
PROBLEMS = []


class SVG:
    def __init__(self, pid, w, h, label, y0=0):
        self.pid, self.w, self.h, self.label, self.y0 = pid, w, h, label, y0
        self.parts, self.boxes, self.texts = [], [], []

    def add(self, s):
        self.parts.append(s)

    def text(self, x, y, s, cls="d", anchor="start", extra=""):
        w = len(s) * CW[cls]
        x0 = x if anchor == "start" else (x - w / 2 if anchor == "middle" else x - w)
        self.texts.append((x0, y - FS[cls] * 0.8, x0 + w, y + FS[cls] * 0.22, s, x, y))
        an = "" if anchor == "start" else f' text-anchor="{anchor}"'
        self.add(f'<text x="{x}" y="{y}" class="{cls}{extra}"{an}>{E(s)}</text>')

    def box(self, x, y, w, h, title, lines=(), kind="core", dash=False, top=17):
        self.boxes.append((x, y, x + w, y + h, title))
        dc = " dash" if dash else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" class="{kind}{dc}"/>')
        self.text(x + 8, y + top, title, "h")
        for i, ln in enumerate(lines):
            self.text(x + 8, y + top + 14 + i * 14, ln, "d")

    def cyl(self, x, y, w, h, title, lines=(), kind="st"):
        self.boxes.append((x, y, x + w, y + h, title))
        ry = 5
        self.add(f'<path d="M{x},{y+ry} V{y+h-ry} A{w/2},{ry} 0 0 0 {x+w},{y+h-ry} V{y+ry} Z" class="{kind}"/>')
        self.add(f'<ellipse cx="{x+w/2}" cy="{y+ry}" rx="{w/2}" ry="{ry}" class="{kind}"/>')
        self.text(x + 8, y + ry + 16, title, "h")
        for i, ln in enumerate(lines):
            self.text(x + 8, y + ry + 30 + i * 14, ln, "d")

    def region(self, x, y, w, h, kind="rg"):
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" class="{kind}"/>')

    def arrow(self, pts, both=False, cls="ln"):
        d = "M" + " L".join(f"{a},{b}" for a, b in pts)
        ms = f' marker-start="url(#{self.pid}-ah)"' if both else ""
        self.add(f'<path d="{d}" class="{cls}"{ms} marker-end="url(#{self.pid}-ah)"/>')

    def line(self, pts, cls="ln"):
        d = "M" + " L".join(f"{a},{b}" for a, b in pts)
        self.add(f'<path d="{d}" class="{cls}"/>')

    def badge(self, x, y, n, r=7):
        self.add(f'<circle cx="{x}" cy="{y}" r="{r}" class="bdg"/>')
        self.add(f'<text x="{x}" y="{y+3.5}" class="bn" text-anchor="middle">{n}</text>')

    def check(self):
        for (x0, y0, x1, y1, s, ax, ay) in self.texts:
            if x1 > self.w - 2 or x0 < 2 or y0 < 0 or y1 > self.h:
                PROBLEMS.append(f"{self.pid}: text off canvas: {s!r}")
            host = [b for b in self.boxes if b[0] <= ax <= b[2] and b[1] <= ay <= b[3]]
            if host:
                b = host[0]
                if x1 > b[2] - 3 or y1 > b[3] or y0 < b[1]:
                    PROBLEMS.append(f"{self.pid}: text {s!r} spills out of box {b[4]!r}")
            else:
                for b in self.boxes:
                    if x0 < b[2] and x1 > b[0] and y0 < b[3] and y1 > b[1]:
                        PROBLEMS.append(f"{self.pid}: free text {s!r} overlaps box {b[4]!r}")
        bs = self.boxes
        for i in range(len(bs)):
            for j in range(i + 1, len(bs)):
                a, b = bs[i], bs[j]
                if a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]:
                    PROBLEMS.append(f"{self.pid}: boxes overlap {a[4]!r} {b[4]!r}")

    def render(self):
        self.check()
        defs = (f'<defs><marker id="{self.pid}-ah" viewBox="0 0 10 10" refX="9.5" refY="5" markerWidth="8" '
                f'markerHeight="8" markerUnits="userSpaceOnUse" orient="auto-start-reverse">'
                f'<path d="M0,0 L10,5 L0,10 z" class="ahd"/></marker></defs>')
        body = "\n".join(self.parts)
        return (f'<svg viewBox="0 {self.y0} {self.w} {self.h - self.y0}" role="img" aria-label="{E(self.label)}" '
                f'xmlns="http://www.w3.org/2000/svg">{defs}\n{body}\n</svg>')


# ---------------------------------------------------------------- 1. system
def system():
    s = SVG("sys", 900, 764, "System diagram. Operator machine, server with kernel process and gateway, "
            "seat boxes, candidate boxes and the model provider, joined by eleven numbered channels.", y0=60)
    # trust regions
    s.region(16, 86, 198, 504)
    s.text(16, 76, "Operator machine", "r")
    s.region(236, 86, 432, 504)
    s.text(236, 76, "Server (laptop or one Modal container)", "r")
    s.region(250, 108, 404, 310, "rg-k")
    s.text(266, 128, "Kernel process, core 890 lines", "r", extra=" rk")
    s.region(696, 86, 188, 104)
    s.text(696, 76, "Candidate box, one per check", "r")
    s.region(696, 210, 188, 154)
    s.text(696, 204, "Seat box, one per seat", "r")

    # operator
    s.box(32, 138, 166, 42, "person, coding agent", ["uses the swarmory skill"], "out")
    s.box(32, 240, 166, 42, "swarmory CLI", ["op steer, stop, status"], "out")
    s.box(32, 300, 166, 42, "viewer", ["replay, lanes, steer"], "out")
    s.box(32, 440, 166, 58, "lab and try", ["prepare, ask, row", "versus, guide, import"], "out")
    s.cyl(32, 516, 166, 58, "op token, 0600", ["~/.swarmory/state"])

    # kernel
    s.box(266, 138, 180, 42, "tick driver", ["wall(period) or lockstep"])
    s.box(458, 138, 180, 42, "judge", ["cases, JSON compare"])
    s.box(266, 194, 180, 42, "mechanisms", ["sees, wakes, refuse, emit"], "out")
    s.box(458, 194, 180, 42, "launcher, backends", ["process, docker, modal"], "tr", dash=True)
    s.box(266, 250, 372, 42, "door", ["token, closed schema, refuse hooks, one 404"])
    s.box(266, 306, 180, 42, "sight", ["to, sees, wakes, emit"])
    s.box(458, 306, 180, 42, "store", ["store.git, views/SEAT.git"])
    s.box(266, 362, 180, 42, "log", ["keyed, fsync, flock"])
    s.box(458, 362, 180, 42, "meter", ["budget tree, holds, price"])
    # rest of server
    s.cyl(266, 440, 180, 58, "run folder", ["log.jsonl, store.git", "boot.json, views/"])
    s.box(458, 440, 180, 58, "gateway process", ["keys, subscription login", "no secret, trusted tier"], "tr", dash=True)
    s.cyl(266, 516, 180, 58, "kernel state, 0600", ["secret, op and gateway", "tokens, or Modal Secret"])
    # boxes and provider
    s.text(712, 108, "no network, no token", "d")
    s.text(712, 124, "tree and own TMPDIR", "d")
    s.box(712, 138, 156, 42, "runner", ["stdin cases, JSON out"], "out")
    s.text(712, 232, "own folder and HOME", "d")
    s.box(712, 250, 156, 42, "worker and CLI", ["turn loop, act keys"], "out")
    s.box(712, 306, 156, 42, "harness session", ["Claude Code, Codex, pi"], "out")
    s.box(712, 532, 156, 42, "model provider", ["HTTPS"], "out")

    # channels
    s.arrow([(712, 271), (638, 271)]); s.badge(680, 271, 1)
    s.arrow([(712, 327), (638, 327)], both=True); s.badge(680, 327, 2)
    s.arrow([(790, 348), (790, 469), (638, 469)]); s.badge(720, 469, 3)
    s.arrow([(548, 440), (548, 404)]); s.badge(548, 429, 4)
    s.arrow([(610, 498), (610, 553), (712, 553)]); s.badge(640, 553, 5)
    s.arrow([(638, 159), (712, 159)]); s.badge(680, 159, 6)
    s.arrow([(638, 215), (696, 215)]); s.badge(680, 215, 7)
    s.arrow([(198, 261), (266, 261)]); s.badge(225, 261, 8)
    s.arrow([(198, 321), (225, 321), (225, 281), (266, 281)]); s.badge(225, 303, 9)
    s.arrow([(356, 404), (356, 440)]); s.badge(356, 429, 10)
    s.arrow([(198, 469), (266, 469)]); s.badge(225, 469, 11)

    # channel key
    s.text(16, 612, "Channels", "r")
    key = [
        "worker to door. next, inbox, post, take, submit. seat token",
        "git to store. fetch views/SEAT, push seat/NAME. seat token",
        "harness to gateway. model calls. seat token",
        "gateway to meter. who, meter.hold, raw usage. gateway token",
        "gateway to provider. HTTPS with key or subscription login",
        "judge to candidate box. tree, cases on stdin. no token",
        "launcher to backend. start, exec, live, stop",
        "CLI to door. op steer, op stop, status, GET /log. op token",
        "viewer to door, or file tail. GET /log, steer. op token",
        "kernel to run folder. append, fsync, fold. flock",
        "lab to run folders. prepare, start kernel, row(folder)",
    ]
    for i, k in enumerate(key):
        col, row = (0, i) if i < 6 else (1, i - 6)
        x = 16 + col * 440
        y = 634 + row * 18
        s.badge(x + 8, y - 4, i + 1)
        s.text(x + 22, y, k, "d")
    # style legend
    y = 748
    items = [(16, "core", "kernel core"), (140, "tr", "trusted tier, holds credentials"),
             (380, "out", "outside the core"), (540, "st", "stored state")]
    for x, kind, lab in items:
        dc = " dash" if kind == "tr" else ""
        s.add(f'<rect x="{x}" y="{y-9}" width="14" height="10" rx="2" class="{kind}{dc}"/>')
        s.text(x + 18, y, lab, "d")
    s.add(f'<line x1="660" y1="{y-4}" x2="686" y2="{y-4}" class="rg"/>')
    s.text(690, y, "process or box boundary", "d")
    return s.render()


# ---------------------------------------------------------------- 2. life of a submission
def submission():
    lanes = ["seat", "store", "door", "log", "judge", "box", "sight", "lab"]
    X = {n: 376 + i * 70 for i, n in enumerate(lanes)}
    steps = [
        ("msg", "seat", "store", "git push refs/heads/seat/NAME"),
        ("msg", "store", "log", "pre-receive appends a.push {ref, sha}"),
        ("msg", "seat", "door", "swarmory submit T, with its act key"),
        ("self", "door", None, "refuses a commit this seat did not push"),
        ("msg", "door", "log", "appends a.submit"),
        ("msg", "log", "judge", "judge queues the submit as an attempt"),
        ("msg", "judge", "log", "judge.attempt {id: (seat, n)}, on = submit"),
        ("self", "judge", None, "refusals by closed kind, tree caps"),
        ("msg", "judge", "log", "meter.check, key #check:ATTEMPT"),
        ("self", "judge", None, "path fold, bytes measured from git"),
        ("msg", "judge", "box", "Box.start(tree, Net=none), cases on stdin"),
        ("msg", "box", "judge", "one JSON line {id, answer} per case"),
        ("self", "judge", None, "json.loads, type-check, compare in judge"),
        ("msg", "judge", "log", "judge.verdict, with the attempt's group"),
        ("self", "log", None, "fold moves the line if better by delta"),
        ("msg", "log", "sight", "sees per seat, embargo may delay it"),
        ("msg", "sight", "store", "line commit enters views/SEAT.git"),
        ("sep", None, None, "at sys.end"),
        ("msg", "judge", "log", "judge.sealed, holdout graded k times"),
        ("msg", "log", "lab", "row(folder) folds the whole log"),
        ("self", "lab", None, "Row with outcome, cost, comms, flags"),
    ]
    y0, rh = 62, 26
    H = y0 + rh * len(steps) + 14
    s = SVG("seq", 900, H, "Life of a submission, from git push through the judge to a result row, "
            "across eight components.")
    for i in range(len(steps)):
        if i % 2 == 0:
            s.add(f'<rect x="8" y="{y0 + i*rh}" width="884" height="{rh}" class="band"/>')
    for n in lanes:
        cls = "ln-log" if n == "log" else "life"
        s.line([(X[n], 40), (X[n], H - 8)], cls)
        s.box(X[n] - 29, 12, 58, 28, n, [], "core" if n == "log" else "out", top=18)
    k = 0
    for i, (kind, a, b, txt) in enumerate(steps):
        ym = y0 + i * rh + rh / 2
        if kind == "sep":
            s.text(36, ym + 4, txt, "m", extra=" em")
            s.line([(112, ym), (892, ym)], "sep")
            continue
        k += 1
        s.badge(20, ym, k)
        s.text(36, ym + 4, txt, "m")
        if kind == "msg":
            xa, xb = X[a], X[b]
            off = 3 if xb > xa else -3
            s.arrow([(xa + off, ym), (xb - off, ym)])
        else:
            s.add(f'<rect x="{X[a]-6}" y="{ym-8}" width="12" height="16" rx="2" class="core"/>')
    return s.render()


# ---------------------------------------------------------------- 3. data model
def datamodel():
    cx = lambda c: 10 + c * 152
    W = 134
    ent = {
        "EXP": (0, 0, "Experiment", "lab", ["question, mission", "arms, solo design", "replicates",
                                            "spend usd or tokens"]),
        "ARM": (1, 0, "Arm", "lab", ["name", "design overrides"]),
        "COND": (2, 0, "Condition", "lab", ["cid PK, sha256 of", "mission tree", "design, mech ASTs",
                                            "budget, Limits", "tick driver, guide", "pinned prices",
                                            "harness, model", "box kind, core AST"]),
        "RUN": (3, 0, "Run", "fact", ["cid FK, replicate", "runs/cid/r/"]),
        "ROW": (4, 0, "Row", "lab", ["cid, arm, replicate", "outcome", "cost vector",
                                     "comms, refusals", "sessions", "provenance", "flags, two tiers"]),
        "CMP": (5, 0, "Comparison", "lab", ["question, arms", "n, k, spend scalar", "estimate, ci",
                                            "caveats, counts", "excluded rows"]),
        "MIS": (0, 1, "Mission", "in", ["BRIEF.md, seed/", "frozen list", "targets"]),
        "DES": (1, 1, "Design", "in", ["tick driver, period", "groups, seats", "budget tree",
                                       "mechanisms", "hooks_midturn"]),
        "MECH": (2, 1, "Mechanism", "in", ["use, params", "sees, wakes,", "refuse, emit",
                                           "separates", "doc is guide text"]),
        "BOOT": (3, 1, "Boot", "fact", ["cid, replicate", "seed, url, box_kind", "prices, limits",
                                        "provenance"]),
        "FACT": (4, 1, "Fact", "fact", ["seq PK, tick, by", "kind, key, on", "to, group, body"]),
        "DEL": (5, 1, "Delivery", "fact", ["seat FK, seq FK", "tick, reason", "ordinal"]),
        "TGT": (0, 2, "Target", "in", ["id, paths, needs", "metric, better", "delta, runner", "seconds"]),
        "GRP": (1, 2, "Group", "in", ["name", "line = name"]),
        "LINE": (2, 2, "Line", "fact", ["ref in store.git", "standing commit"]),
        "SEAL": (3, 2, "Sealed", "fact", ["line, commit", "k holdout scores"]),
        "CASE": (0, 3, "Case", "in", ["id, call, args", "want"]),
        "SEAT": (1, 3, "Seat", "in", ["name, group FK", "harness, model", "role, verbs"]),
        "SESS": (2, 3, "Session", "fact", ["seat FK, n", "start_seq, state", "box_id"]),
        "TURN": (3, 3, "Turn", "fact", ["seat FK, n, upto", "shown, reasons"]),
        "ACT": (4, 3, "Act", "fact", ["by, kind, key PK", "body", "key is an ActKey"]),
        "ATT": (5, 3, "Attempt", "fact", ["(seat, n) PK", "target FK, line FK", "group, commit", "tick"]),
        "CHG": (1, 4, "Charge", "fact", ["call PK, seat FK", "model", "input, cached,", "written, output",
                                         "usd or null, ms", "incomplete"]),
        "VER": (5, 4, "Verdict", "fact", ["attempt FK", "refused(kind, text)", "scored, landed,",
                                          "unlanded_paths", "unscored(why)"]),
    }
    hgt = lambda n: 25 + 14 * n
    rows = {}
    for k, (c, r, t, kind, f) in ent.items():
        rows[r] = max(rows.get(r, 0), hgt(len(f)))
    gut = 32
    top, y = {}, 14
    for r in sorted(rows):
        top[r] = y
        y += rows[r] + gut
    legend_y = y + 6
    H = legend_y + 24
    s = SVG("dm", 914, H, "Data model. Lab records, mission and design inputs, and the facts of one run, "
            "with crow's foot cardinality.")
    geo = {}
    for k, (c, r, t, kind, f) in ent.items():
        x, yy, h = cx(c), top[r], hgt(len(f))
        geo[k] = (x, yy, x + W, yy + h)
        s.box(x, yy, W, h, t, f, kind, top=16)

    def end(px, py, dx, dy, kind):
        qx, qy = -dy, dx
        if kind == "one":
            s.line([(px + 5 * dx + 5 * qx, py + 5 * dy + 5 * qy), (px + 5 * dx - 5 * qx, py + 5 * dy - 5 * qy)], "ln")
        elif kind == "many":
            bx, by = px + 8 * dx, py + 8 * dy
            for o in (-5, 0, 5):
                s.line([(bx, by), (px + o * qx, py + o * qy)], "ln")
        elif kind == "opt":
            s.add(f'<circle cx="{px + 6*dx}" cy="{py + 6*dy}" r="2.6" class="optc"/>')

    def h_edge(a, b, ea, eb):
        ax, ay = geo[a][2], geo[a][1] + 12
        bx = geo[b][0]
        s.line([(ax, ay), (bx, ay)], "ln")
        end(ax, ay, 1, 0, ea)
        end(bx, ay, -1, 0, eb)

    def v_edge(a, b, ea, eb, x=None):
        x = x if x is not None else geo[a][0] + W / 2
        ay, by = geo[a][3], geo[b][1]
        s.line([(x, ay), (x, by)], "ln")
        end(x, ay, 0, 1, ea)
        end(x, by, 0, -1, eb)

    for a, b, ea, eb in [("EXP", "ARM", "one", "many"), ("ARM", "COND", "many", "one"),
                         ("COND", "RUN", "one", "many"), ("RUN", "ROW", "one", "one"),
                         ("ROW", "CMP", "many", "many"), ("DES", "MECH", "one", "many"),
                         ("FACT", "DEL", "one", "many"), ("GRP", "LINE", "one", "one"),
                         ("LINE", "SEAL", "one", "many"), ("SEAT", "SESS", "one", "many"),
                         ("SESS", "TURN", "one", "many"), ("TURN", "ACT", "one", "many"),
                         ("ACT", "ATT", "one", "opt")]:
        h_edge(a, b, ea, eb)
    for a, b, ea, eb in [("EXP", "MIS", "many", "one"), ("ARM", "DES", "many", "one"),
                         ("MIS", "TGT", "one", "many"), ("DES", "GRP", "one", "many"),
                         ("TGT", "CASE", "one", "many"), ("GRP", "SEAT", "one", "many"),
                         ("SEAT", "CHG", "one", "many"), ("ATT", "VER", "one", "one")]:
        v_edge(a, b, ea, eb)
    v_edge("RUN", "BOOT", "one", "one", x=geo["RUN"][0] + 40)
    # Run to Fact, routed through the gutter under row 0
    rx = geo["RUN"][0] + 110
    gy = top[0] + rows[0] + gut / 2
    fx = geo["FACT"][0] + W / 2
    s.line([(rx, geo["RUN"][3]), (rx, gy), (fx, gy), (fx, geo["FACT"][1])], "ln")
    end(rx, geo["RUN"][3], 0, 1, "one")
    end(fx, geo["FACT"][1], 0, -1, "many")

    # legend
    ly = legend_y + 8
    for x, kind, lab in [(10, "lab", "computed by the lab"), (190, "in", "input, hashed into the cid"),
                         (410, "fact", "fact in log.jsonl, or a fold")]:
        s.add(f'<rect x="{x}" y="{ly-9}" width="14" height="10" rx="2" class="{kind}"/>')
        s.text(x + 18, ly, lab, "d")
    s.line([(640, ly - 4), (660, ly - 4)], "ln"); end(660, ly - 4, -1, 0, "one")
    s.text(664, ly, "one", "d")
    s.line([(700, ly - 4), (720, ly - 4)], "ln"); end(720, ly - 4, -1, 0, "many")
    s.text(724, ly, "many", "d")
    s.line([(766, ly - 4), (786, ly - 4)], "ln"); end(786, ly - 4, -1, 0, "opt")
    s.text(790, ly, "zero or one", "d")
    return s.render()


# ---------------------------------------------------------------- 4. line budgets
def budgets():
    s = SVG("bar", 900, 452, "Line budgets. Core 890 lines in eight files, trusted tier 650, "
            "against unified's kernel today at 833, the 750 step-1 target and the stop rule near 900.")
    x0, sa = 230, 0.6
    s.text(10, 18, "Totals against the rules (lines)", "r")
    core = [("log", 95), ("door", 100), ("sight", 90), ("judge", 190), ("box", 45), ("meter", 50),
            ("store", 130), ("kernel", 190)]
    trusted = [("gateway", 250), ("launcher", 60), ("local backends", 150), ("modal backend", 190)]
    rowsA = [("unified kernel today, 833", [("unified", 833)], "outbar"),
             ("core after the build, 890", core, "core"),
             ("trusted tier, 650", trusted, "tr")]
    for i, (lab, segs, kind) in enumerate(rowsA):
        y = 34 + i * 26
        s.text(10, y + 12, lab, "d")
        x = x0
        for _, n in segs:
            w = n * sa
            s.add(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="16" class="{kind}"/>')
            x += w
    for v, lab, anchor, dx in [(750, "750, step-1 target", "end", -4), (900, "about 900, stop", "start", 4)]:
        xv = x0 + v * sa
        s.line([(xv, 28), (xv, 110)], "ref")
        s.text(xv + dx, 124, lab, "d", anchor=anchor)
    s.text(10, 160, "Each core and trusted component (lines)", "r")
    rowsB = [(f"kernel/{n}.py", v, "core") for n, v in core]
    rowsB += [("gateway.py", 250, "tr"), ("launcher.py", 60, "tr"), ("backends/local.py", 150, "tr"),
              ("backends/modal.py", 190, "tr")]
    sb = 2.0
    for i, (lab, v, kind) in enumerate(rowsB):
        y = 176 + i * 20
        s.text(10, y + 10, lab, "d")
        s.add(f'<rect x="{x0}" y="{y}" width="{v*sb}" height="12" class="{kind}"/>')
        s.text(x0 + v * sb + 6, y + 10, str(v), "d")
    ly = 438
    for x, kind, lab in [(10, "core", "core, 890 in eight files"), (230, "tr", "trusted tier, 650"),
                         (400, "outbar", "unified kernel today, seven files")]:
        s.add(f'<rect x="{x}" y="{ly-9}" width="14" height="10" rx="2" class="{kind}"/>')
        s.text(x + 18, ly, lab, "d")
    return s.render()

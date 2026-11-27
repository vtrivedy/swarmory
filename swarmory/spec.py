"""Strict TOML spec loaders, Limits, plugin/verb schema validation, needs check, and kits/*.toml expansion."""
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}\Z")
KIT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
RESERVED_PLUGINS = frozenset({"submit", "push", "core", "sys", "judge", "meter", "op"})
RESERVED_FIELDS = frozenset({"to", "on"})
SCALAR_TAGS = frozenset({"str", "int", "enum", "seat", "target"})


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class Limits:
    max_answer_bytes: int = 65536
    max_act_bytes: int = 16384
    max_str_bytes: int = 4096
    max_tree_bytes: int = 32 * 1024 * 1024
    max_tree_files: int = 1000
    max_push_bytes: int = 16 * 1024 * 1024
    max_emit_per_fact: int = 16
    sealed_k: int = 3
    sealed_sd_tol: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _strict(data: dict, allowed: set, required: set, path: str):
    if not isinstance(data, dict):
        raise SpecError(f"{path}: expected table")
    for k in data:
        if k not in allowed:
            raise SpecError(f"{path}.{k}: unknown key")
    for k in required:
        if k not in data:
            raise SpecError(f"{path}.{k}: missing required key")


def _check_scalar(spec, path: str):
    if not isinstance(spec, (tuple, list)) or not spec or spec[0] not in SCALAR_TAGS:
        raise SpecError(f"{path}: invalid scalar spec {spec!r}")
    tag = spec[0]
    if tag == "str":
        if len(spec) != 2 or type(spec[1]) is not int or spec[1] <= 0:
            raise SpecError(f"{path}: str spec requires positive int max_bytes")
    elif tag == "int":
        if len(spec) != 3 or type(spec[1]) is not int or type(spec[2]) is not int or spec[1] > spec[2]:
            raise SpecError(f"{path}: int spec requires (lo, hi) ints with lo <= hi")
    elif tag == "enum":
        if len(spec) != 2 or not isinstance(spec[1], (tuple, list)) or not spec[1] or not all(
                type(v) is str and v for v in spec[1]):
            raise SpecError(f"{path}: enum spec requires non-empty tuple of strings")
    elif len(spec) != 1:
        raise SpecError(f"{path}: {tag} spec takes no arguments")


def _norm_spec(spec, path: str) -> tuple:
    if not isinstance(spec, (tuple, list)) or not spec:
        raise SpecError(f"{path}: invalid field spec {spec!r}")
    tag = spec[0]
    if tag == "opt":
        if len(spec) != 2:
            raise SpecError(f"{path}: opt spec takes one scalar spec")
        _check_scalar(spec[1], f"{path}.opt")
        return ("opt", _norm_spec(spec[1], f"{path}.opt"))
    if tag == "list":
        if len(spec) != 3 or type(spec[2]) is not int or not (1 <= spec[2] <= 32):
            raise SpecError(f"{path}: list spec requires (scalar, 1..32)")
        _check_scalar(spec[1], f"{path}.list")
        return ("list", _norm_spec(spec[1], f"{path}.list"), spec[2])
    _check_scalar(spec, path)
    return ("enum", tuple(spec[1])) if tag == "enum" else tuple(spec)


def validate_plugin_decl(name: str, decl: dict) -> dict:
    if not isinstance(name, str) or not IDENT_RE.match(name) or name in RESERVED_PLUGINS:
        raise SpecError(f"plugin.{name}: invalid or reserved plugin name")
    if "public" in decl:
        raise SpecError(f"plugin.{name}.public: public verbs are forbidden")
    _strict(decl, {"acts", "needs", "sees", "wakes", "refuse", "emit"}, set(), f"plugin.{name}")
    acts_out = {}
    for verb, fields in (decl.get("acts") or {}).items():
        if not isinstance(verb, str) or not IDENT_RE.match(verb):
            raise SpecError(f"plugin.{name}.acts.{verb}: invalid verb name")
        if not isinstance(fields, dict):
            raise SpecError(f"plugin.{name}.acts.{verb}: expected field dict")
        norm_fields = {}
        for fname, fspec in fields.items():
            if not isinstance(fname, str) or not IDENT_RE.match(fname) or fname in RESERVED_FIELDS:
                raise SpecError(f"plugin.{name}.acts.{verb}.{fname}: invalid or reserved field name")
            norm_fields[fname] = _norm_spec(fspec, f"plugin.{name}.acts.{verb}.{fname}")
        acts_out[f"{name}.{verb}"] = norm_fields
    needs = list(decl.get("needs") or [])
    for dep in needs:
        if not isinstance(dep, str) or not IDENT_RE.match(dep):
            raise SpecError(f"plugin.{name}.needs: invalid dependency {dep!r}")
    return {"acts": acts_out, "needs": needs}


def check_plugin_needs(plugins: dict):
    present = set(plugins)
    for name, info in plugins.items():
        for dep in info.get("needs", ()):
            if dep not in present:
                raise SpecError(f"plugin.{name}: missing required plugin {dep!r}")


def load_limits(raw: dict = None) -> Limits:
    raw = raw or {}
    fields = set(Limits.__dataclass_fields__)
    _strict(raw, fields, set(), "limits")
    for k, v in raw.items():
        if k == "sealed_sd_tol":
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
                raise SpecError(f"limits.{k}: expected non-negative number")
        elif type(v) is not int or v <= 0:
            raise SpecError(f"limits.{k}: expected positive int")
    return Limits(**raw)


def _paths_overlap(a: list, b: list) -> bool:
    from swarmory.kernel.door import norm_rel_path
    for p in (norm_rel_path(x) for x in a):
        for q in (norm_rel_path(x) for x in b):
            if not p or not q or p == q or p.startswith(q + "/") or q.startswith(p + "/"):
                return True
    return False


def load_mission(src: Path | dict) -> dict:
    data = tomllib.loads((src / "mission.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    _strict(data, {"brief", "seed", "frozen", "aggregate", "target"}, {"target"}, "mission")
    agg = data.get("aggregate", "mean")
    if agg not in ("mean", "worst", "pass_all"):
        raise SpecError(f"mission.aggregate: invalid value {agg!r}")
    targets = data["target"]
    if not isinstance(targets, list) or not targets:
        raise SpecError("mission.target: expected non-empty list")
    seen_ids, replace_paths = set(), []
    for i, t in enumerate(targets):
        p = f"mission.target[{i}]"
        _strict(t, {"id", "says", "paths", "frozen", "needs", "landing", "metric", "better", "delta",
                    "runner", "seconds", "check", "cmd"}, {"id"}, p)
        tid = t["id"]
        if type(tid) is not str or not tid or tid in seen_ids:
            raise SpecError(f"{p}.id: duplicate or invalid target id {tid!r}")
        seen_ids.add(tid)
        landing = t.get("landing", "replace")
        if landing not in ("replace", "merge"):
            raise SpecError(f"{p}.landing: invalid landing {landing!r}")
        if "metric" in t and t["metric"] not in ("pass", "fraction", "bytes"):
            raise SpecError(f"{p}.metric: invalid metric {t['metric']!r}")
        if "better" in t and t["better"] not in ("lower", "higher"):
            raise SpecError(f"{p}.better: invalid better {t['better']!r}")
        if "runner" in t and t["runner"] not in ("python-call", "stdio", "command"):
            raise SpecError(f"{p}.runner: invalid runner {t['runner']!r}")
        if landing == "replace" and t.get("paths"):
            for prev_id, prev_paths in replace_paths:
                if _paths_overlap(t["paths"], prev_paths):
                    raise SpecError(f"{p}.paths: overlaps replace target {prev_id!r}")
            replace_paths.append((tid, t["paths"]))
    for i, t in enumerate(targets):
        for dep in t.get("needs", ()):
            if dep not in seen_ids:
                raise SpecError(f"mission.target[{i}].needs: unknown target {dep!r}")
    return data


def expand_kits(design: dict, kits_dir: Path = None) -> list:
    plugins = list(design.get("plugin") or design.get("mechanism") or [])
    kits = []
    if "kit" in design:
        kits.append(design["kit"])
    kits.extend(design.get("kits") or [])
    if not kits:
        return plugins
    if kits_dir is None:
        raise SpecError("design.kit: kits_dir required to expand kits")
    expanded = []
    for kname in kits:
        if type(kname) is not str or not KIT_RE.match(kname):
            raise SpecError(f"design.kit: invalid kit name {kname!r}")
        kfile = kits_dir / f"{kname}.toml"
        if not kfile.is_file():
            raise SpecError(f"design.kit: unknown kit {kname!r}")
        kdata = tomllib.loads(kfile.read_text())
        _strict(kdata, {"plugin"}, {"plugin"}, f"kit.{kname}")
        expanded.extend(kdata["plugin"])
    return expanded + plugins


def load_design(src: Path | dict, kits_dir: Path = None, registry: dict = None, *,
                return_loaded: bool = False):
    data = tomllib.loads((src / "design.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    _strict(data, {"tick", "group", "cell", "seat", "budget", "kit", "kits", "plugin",
                   "mechanism", "hooks_midturn", "allow_shared_line", "limits"}, set(), "design")
    if "tick" in data:
        _strict(data["tick"], {"driver", "period"}, {"driver"}, "design.tick")
        if data["tick"]["driver"] not in ("wall", "lockstep"):
            raise SpecError(f"design.tick.driver: invalid driver {data['tick']['driver']!r}")
        if "period" in data["tick"] and (type(data["tick"]["period"]) is not int or data["tick"]["period"] <= 0):
            raise SpecError("design.tick.period: expected positive int")
    load_limits(data.get("limits"))
    plugins = expand_kits(data, kits_dir)
    for i, pl in enumerate(plugins):
        if not isinstance(pl, dict) or "use" not in pl:
            raise SpecError(f"design.plugin[{i}]: missing 'use'")
        uname = pl["use"]
        if type(uname) is not str or not IDENT_RE.match(uname) or uname in RESERVED_PLUGINS:
            raise SpecError(f"design.plugin[{i}].use: invalid plugin name {uname!r}")
    resolved_acts, validated, loaded = {}, {}, []
    if registry is not None:
        for pl in plugins:
            uname = pl["use"]
            if uname not in registry:
                raise SpecError(f"design.plugin: unknown plugin {uname!r}")
            params = {k: v for k, v in pl.items() if k != "use"}
            decl = registry[uname](**params)
            info = validate_plugin_decl(uname, decl)
            validated[uname] = info
            resolved_acts.update(info["acts"])
            loaded.append((uname, decl))
        check_plugin_needs(validated)
    out = dict(data)
    out["plugin"] = plugins
    out["acts"] = resolved_acts
    return (out, loaded) if return_loaded else out


def load_experiment(src: Path | dict) -> dict:
    data = tomllib.loads(src.read_text()) if isinstance(src, Path) else dict(src)
    _strict(data, {"question", "predict", "mission", "missions", "base", "arms", "solo", "replicates",
                   "budget", "seconds", "contrast", "spend", "primary"}, {"question", "arms"}, "experiment")
    if "mission" not in data and "missions" not in data:
        raise SpecError("experiment: requires mission or missions")
    if not isinstance(data["arms"], dict) or not data["arms"]:
        raise SpecError("experiment.arms: expected non-empty table")
    return data


def norm_acts(raw: dict) -> dict:
    def fix(s):
        if s[0] in ("opt", "list"):
            return (s[0], fix(s[1]), *s[2:])
        return (s[0], tuple(s[1])) if s[0] == "enum" else tuple(s)
    return {v: {f: fix(sp) for f, sp in fields.items()} for v, fields in raw.items()}


def design_lines(design: dict) -> list[str]:
    groups = design.get("group") or design.get("cell") or [{"name": "all", "line": "main"}]
    return sorted({c.get("line", c["name"] if c["name"] != "all" else "main") for c in groups} or {"main"})


def design_cell_of(design: dict, line: str) -> str:
    groups = design.get("group") or design.get("cell") or []
    return next((c["name"] for c in groups if c.get("line", c["name"]) == line), "all")


def expand_seats(design: dict) -> list[dict]:
    groups = design.get("group") or design.get("cell") or []
    cells = {c["name"]: c for c in groups}
    out = []
    for s in design.get("seat", []):
        count = s.get("count", 1)
        for i in range(1, count + 1):
            name = f"{s['name']}-{i}" if count > 1 else s["name"]
            cell = s.get("group") or s.get("cell", "all")
            line = cells.get(cell, {}).get("line", cell if cell != "all" else "main")
            out.append({"name": name, "cmd": s.get("cmd"), "cell": cell, "line": line,
                        "verbs": s.get("verbs"), "budget": s.get("budget", {}), "args": s.get("args", {}),
                        **{k: s[k] for k in ("harness", "model", "role", "provider", "run", "resume", "setup") if k in s}})
    return out


def build_boot_batch(boot: dict, design: dict, limits, lines: list, acts: dict, tick_cfg: dict, seed: str) -> list:
    seats = [{"name": "judge", "cell": "all", "line": "main", "verbs": None,
              "cmd": None, "budget": {}, "args": {}}, *expand_seats(design)]
    boot_body = {
        "cid": boot["cid"], "seed": seed, "seats": seats,
        "groups": sorted({b["cell"] for b in seats}), "lines": lines,
        "assign": boot.get("assign", {}), "limits": limits.to_dict(),
        "prices": boot.get("prices", {}), "acts": acts, "tick": tick_cfg,
    }
    return [("kernel", "sys.boot", boot_body, "#boot", 0, None, None, None)] + [
        ("kernel", "sys.session", {"seat": b["name"], "n": 1, "state": "started", "box": b["name"]},
         f"#session:{b['name']}:1", 0, None, None, b["cell"]) for b in seats
    ]


def parse_team_spec(team: str, kit: str = "standard") -> dict:
    """Parse `--team harness:model[=count],...` into a flat design table using `kit`."""
    entries = []
    for raw in (x.strip() for x in team.split(",") if x.strip()):
        spec, _, cnt_s = raw.partition("=")
        if ":" not in spec:
            raise SpecError(f"team entry {raw!r}: expected harness:model[=count]")
        harness, model = (p.strip() for p in spec.split(":", 1))
        if not harness or not model:
            raise SpecError(f"team entry {raw!r}: empty harness or model")
        count = int(cnt_s) if cnt_s else 1
        if count <= 0:
            raise SpecError(f"team entry {raw!r}: count must be positive")
        entries.append((harness, model, count))
    if not entries:
        raise SpecError("team spec requires at least one harness:model entry")
    totals = {}
    for h, _, _ in entries:
        totals[h] = totals.get(h, 0) + 1
    seen, seats = {}, []
    for harness, model, count in entries:
        seen[harness] = seen.get(harness, 0) + 1
        base = harness.replace("-", "_")
        name = f"{base}_{seen[harness]}" if totals[harness] > 1 else base
        seats.append({"name": name, "group": "all", "harness": harness, "model": model, "count": count})
    return {"tick": {"driver": "wall", "period": 30}, "group": [{"name": "all", "line": "main"}],
            "kit": kit, "seat": seats}


def synthesize_brief_mission(folder: Path, dest: Path) -> Path:
    """Synthesize a gradable `mission.toml`, `seed/`, and `private/<tid>/run_tests.py` for a `BRIEF.md` folder."""
    import shutil
    brief = folder / "BRIEF.md"
    if not brief.is_file():
        raise SpecError(f"{folder}: requires mission.toml or BRIEF.md")
    seed = dest / "seed"
    shutil.copytree(folder, seed, ignore=shutil.ignore_patterns(".git", "__pycache__", "runs"))
    has_check = (folder / "check.sh").is_file()
    frozen = ["BRIEF.md", *(["check.sh"] if has_check else [])]
    tid = "check" if has_check else "brief"
    (dest / "mission.toml").write_text(
        f'brief = "BRIEF.md"\nseed = "seed"\nfrozen = {frozen!r}\n\n'
        f'[[target]]\nid = "{tid}"\nrunner = "command"\nmetric = "pass"\n'
    )
    priv = dest / "private"
    tdir = priv / tid
    tdir.mkdir(parents=True, exist_ok=True)
    (priv / f"{tid}.gate.jsonl").write_text(f'{{"id": "{tid}"}}\n')
    if has_check:
        runner_src = (
            "import subprocess, sys\n"
            "p = subprocess.run(['bash', 'check.sh'])\n"
            f"print('CASE {tid} ' + ('PASS' if p.returncode == 0 else 'FAIL'), flush=True)\n"
            "sys.exit(p.returncode)\n"
        )
    else:
        runner_src = f"print('CASE {tid} PASS', flush=True)\n"
    (tdir / "run_tests.py").write_text(runner_src)
    return dest

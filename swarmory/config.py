"""Strict TOML loaders for design, kits, limits, sandbox, and agent specs."""
from dataclasses import asdict, dataclass
import math
from pathlib import Path
import random
import re
import tomllib
from typing import Any

from swarmory.core.auth import AGENT_NAME_RE as AGENT_NAME_RE, valid_agent_name
from swarmory.sandboxes.base import SANDBOX_FORBIDDEN_ENV, check_agent_env, parse_resources

KIT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
EXT_SPEC_RE = re.compile(r"^([a-z][a-z0-9_]{0,23}|.+:[A-Za-z_][A-Za-z0-9_]*)\Z")
RESERVED_EXTS = frozenset({"core", "sys", "budget", "op", "git"})
RESERVED_AGENT_NAMES = frozenset({
    "all", "channel", "here", "general", "me", "operator", "sys", "judge", "verify", "core", "proxy",
})
NAMES: tuple[str, ...] = (
    "ada", "grace", "alan", "linus", "maya", "omar", "priya", "soren",
    "clara", "diego", "elena", "farid", "hana", "ivan", "juno", "kai",
    "leila", "mateo", "nina", "oscar", "petra", "quinn", "ravi", "sara",
    "tariq", "uma", "vera", "wren", "yael", "zara", "amir", "bea",
    "cyrus", "dalia", "eli", "freya", "gael", "helen", "ines", "jules",
    "kiran", "lara", "milo", "nadia", "owen", "pia", "remy", "selma",
    "theo", "ursa", "vikram", "willa", "xena", "yuri", "zane", "anya",
    "bram", "cora", "dev", "esme", "finn", "gita", "hugo", "iris",
    "joel", "kaia", "leo", "mira", "noah", "orla", "pavel", "rosa",
    "sami", "tessa", "uri", "viva", "walt", "yara", "zoe", "arjun",
    "bryn", "cleo", "dante", "evie", "felix", "greta", "hadi", "isla",
    "jasmin", "kenji", "lyra", "marco", "neve", "otto", "paloma", "ren",
)
KITS_DIR = Path(__file__).resolve().parent / "kits"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Limits:
    max_act_bytes: int = 65536
    max_str_bytes: int = 16384
    max_tree_bytes: int = 0
    max_tree_files: int = 0
    max_push_bytes: int = 128 * 1024 * 1024
    max_emits_per_event: int = 64
    hold_ttl: float = 300.0
    max_inflight: int = 8
    max_oauth_agents: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_NONNEG_INT_LIMITS = frozenset({"max_tree_bytes", "max_tree_files", "max_push_bytes"})
WORKSPACE_MODES = frozenset({"git", "shared", "none"})
AGENT_WORKSPACE_MODES = frozenset({"read", "write"})
_WORKSPACE_KEYS = frozenset({
    "mode", "default_branch", "verify_cmd", "verify_timeout", "max_push_bytes",
    "max_uncompressed_bytes", "max_pushes_per_minute", "max_tree_files",
    "max_tree_bytes", "http_concurrency", "seed_path", "seed_bundle_path",
})
_WS_NONNEG_INTS = frozenset({"max_push_bytes", "max_uncompressed_bytes", "max_tree_files", "max_tree_bytes"})
_WS_POS_INTS = frozenset({"max_pushes_per_minute", "http_concurrency"})


def _strict(data: Any, allowed: set[str], required: set[str], path: str) -> None:
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected table")
    for k in data:
        if k not in allowed:
            raise ConfigError(f"{path}.{k}: unknown key")
    for k in required:
        if k not in data:
            raise ConfigError(f"{path}.{k}: missing required key")


def load_limits(raw: dict[str, Any] | None = None) -> Limits:
    data = raw or {}
    fields = set(Limits.__dataclass_fields__)
    _strict(data, fields, set(), "limits")
    for k, v in data.items():
        if k == "hold_ttl":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ConfigError(f"limits.{k}: expected non-negative number")
        elif k == "max_oauth_agents":
            if v is not None and (type(v) is not int or v < 0):
                raise ConfigError(f"limits.{k}: expected non-negative int")
        elif k in _NONNEG_INT_LIMITS:
            if type(v) is not int or v < 0:
                raise ConfigError(f"limits.{k}: expected non-negative int")
        elif type(v) is not int or v <= 0:
            raise ConfigError(f"limits.{k}: expected positive int")
    return Limits(**data)


def load_workspace(raw: dict[str, Any] | None = None, *, default_mode: str = "git") -> dict[str, Any]:
    """Validate optional `[workspace]` table and return a canonical dict."""
    if raw is None:
        return {"mode": default_mode}
    _strict(raw, set(_WORKSPACE_KEYS), set(), "workspace")
    mode = raw.get("mode", default_mode)
    if type(mode) is not str or mode not in WORKSPACE_MODES:
        raise ConfigError(f"workspace.mode: expected one of {sorted(WORKSPACE_MODES)}, got {mode!r}")
    out: dict[str, Any] = {"mode": mode}
    for sk in ("default_branch", "seed_path", "seed_bundle_path"):
        if sk in raw:
            val = raw[sk]
            if type(val) is not str or not val.strip():
                raise ConfigError(f"workspace.{sk}: expected non-empty string")
            out[sk] = val.strip()
    if "verify_cmd" in raw:
        vc = raw["verify_cmd"]
        if not isinstance(vc, list) or not vc or not all(type(x) is str and x.strip() for x in vc):
            raise ConfigError("workspace.verify_cmd: expected non-empty list of non-empty strings")
        out["verify_cmd"] = list(vc)
    if "verify_timeout" in raw:
        vt = raw["verify_timeout"]
        if isinstance(vt, bool) or not isinstance(vt, (int, float)) or vt <= 0:
            raise ConfigError("workspace.verify_timeout: expected positive number")
        out["verify_timeout"] = float(vt)
    for nk in _WS_NONNEG_INTS:
        if nk in raw:
            if type(raw[nk]) is not int or raw[nk] < 0:
                raise ConfigError(f"workspace.{nk}: expected non-negative int")
            out[nk] = raw[nk]
    for pk in _WS_POS_INTS:
        if pk in raw:
            if type(raw[pk]) is not int or raw[pk] <= 0:
                raise ConfigError(f"workspace.{pk}: expected positive int")
            out[pk] = raw[pk]
    return out


def load_sandbox(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate optional `[sandbox]` table and return a canonical dict omitting unset keys."""
    if raw is None:
        return {}
    allowed = {"image", "apt", "pip", "run", "env", "cpu", "memory", "gpu"}
    _strict(raw, allowed, set(), "sandbox")
    out: dict[str, Any] = {}
    if "image" in raw:
        img = raw["image"]
        if type(img) is not str or not img or any(ch.isspace() for ch in img):
            raise ConfigError("sandbox.image: expected non-empty string without whitespace")
        out["image"] = img
    for k in ("apt", "pip", "run"):
        if k in raw:
            val = raw[k]
            if not isinstance(val, list) or not all(type(x) is str and x.strip() for x in val):
                raise ConfigError(f"sandbox.{k}: expected list of non-empty strings")
            if val:
                out[k] = list(val)
    if "env" in raw:
        env = raw["env"]
        if not isinstance(env, dict):
            raise ConfigError("sandbox.env: expected table")
        clean_env: dict[str, str] = {}
        for ek, ev in env.items():
            if type(ek) is not str or not ek or type(ev) is not str:
                raise ConfigError(f"sandbox.env.{ek!r}: expected string key and string value")
            eku = ek.upper()
            if eku.startswith("SWARMORY_") or eku in SANDBOX_FORBIDDEN_ENV:
                raise ConfigError(f"sandbox.env.{ek}: variable {ek!r} is forbidden")
            clean_env[ek] = ev
        try:
            check_agent_env(clean_env)
        except ValueError as exc:
            raise ConfigError(f"sandbox.env: {exc}") from None
        if clean_env:
            out["env"] = clean_env
    res_raw = {k: raw[k] for k in ("cpu", "memory", "gpu") if k in raw}
    if res_raw:
        try:
            parsed_res = parse_resources(res_raw)
        except ValueError as exc:
            raise ConfigError(f"sandbox: {exc}") from None
        for k, v in parsed_res.items():
            out[k] = list(v) if isinstance(v, tuple) else v
    return out


def expand_kits(design: dict[str, Any], kits_dir: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    exts = list(design.get("extension") or [])
    kits: list[str] = []
    if "kit" in design:
        raw_kit = design["kit"]
        if isinstance(raw_kit, str):
            kits.append(raw_kit)
        elif isinstance(raw_kit, list):
            kits.extend(raw_kit)
        else:
            raise ConfigError(f"design.kit: expected string or list of strings, got {raw_kit!r}")
    defaults: dict[str, Any] = {}
    expanded: list[dict[str, Any]] = []
    if kits:
        kdir = KITS_DIR if kits_dir is None else Path(kits_dir)
        for kname in kits:
            if type(kname) is not str or not KIT_RE.match(kname):
                raise ConfigError(f"design.kit: invalid kit name {kname!r}")
            kfile = kdir / f"{kname}.toml"
            if not kfile.is_file():
                raise ConfigError(f"design.kit: unknown kit {kname!r}")
            kdata = tomllib.loads(kfile.read_text())
            _strict(kdata, {"extension", "workspace", "limits", "no_web"}, {"extension"}, f"kit.{kname}")
            expanded.extend(kdata["extension"])
            if "workspace" in kdata:
                defaults["workspace"] = {**(defaults.get("workspace") or {}), **kdata["workspace"]}
            for opt_k in ("limits", "no_web"):
                if opt_k in kdata:
                    defaults[opt_k] = kdata[opt_k]
    merged: list[dict[str, Any]] = []
    idx_by_use: dict[str, int] = {}
    for ex in expanded + exts:
        if isinstance(ex, dict) and isinstance(ex.get("use"), str):
            use = ex["use"]
            if use in idx_by_use:
                merged[idx_by_use[use]] = {**merged[idx_by_use[use]], **ex}
            else:
                idx_by_use[use] = len(merged)
                merged.append(dict(ex))
        else:
            merged.append(ex)
    final: list[dict[str, Any]] = []
    disabled_exts: list[str] = []
    for ex in merged:
        if isinstance(ex, dict) and ex.get("use") in RESERVED_EXTS:
            raise ConfigError(f"design.extension.use: invalid extension spec {ex.get('use')!r}")
        if isinstance(ex, dict) and ex.get("enabled") is False:
            if isinstance(ex.get("use"), str):
                disabled_exts.append(ex["use"])
            continue
        if isinstance(ex, dict) and "enabled" in ex:
            ex = {k: v for k, v in ex.items() if k != "enabled"}
        final.append(ex)
    if disabled_exts:
        defaults["disabled_extensions"] = sorted(set(disabled_exts))
    return final, defaults


def pick_agent_names(total: int, *, seed: int | None = None) -> list[str]:
    """Return `total` memorable distinct agent names, cycling `<name>-2`, `<name>-3`, ... beyond `len(NAMES)`."""
    if total <= 0:
        return []
    rng = random.Random(seed) if seed is not None else random.SystemRandom()
    pool = list(NAMES)
    rng.shuffle(pool)
    out: list[str] = []
    for idx in range(total):
        base = pool[idx % len(pool)]
        cycle = idx // len(pool) + 1
        out.append(base if cycle == 1 else f"{base}-{cycle}")
    return out


def validate_budget(budget: Any) -> None:
    if not isinstance(budget, dict) or any(
        not axis or type(value) not in (int, float) or not math.isfinite(value) or value < 0
        for axis, value in budget.items()
    ):
        raise ConfigError("budget must contain finite, non-negative limits")


def expand_agents(design: dict[str, Any]) -> list[dict[str, Any]]:
    teams = {t["name"]: t for t in (design.get("team") or [{"name": "default"}])}
    taken = {name.lower() for name in teams}
    raw_agents = list(design.get("agent") or [])
    explicit_names = {str(a["name"]).lower() for a in raw_agents if isinstance(a, dict) and a.get("name")}
    need_auto = sum(int(a.get("count", 1)) for a in raw_agents if isinstance(a, dict) and not a.get("name") and type(a.get("count", 1)) is int and a.get("count", 1) > 0)
    auto_iter = iter(n for n in pick_agent_names(need_auto + len(explicit_names) + len(taken)) if n.lower() not in explicit_names | taken) if need_auto else iter(())
    out: list[dict[str, Any]] = []
    for i, a in enumerate(raw_agents):
        p = f"design.agent[{i}]"
        _strict(
            a,
            {"name", "team", "count", "harness", "model", "provider", "role", "actions",
             "budget", "args", "cmd", "resume", "setup", "private_prompt", "resources", "workspace"},
            set(),
            p,
        )
        raw_name = a.get("name")
        if raw_name is not None:
            if not valid_agent_name(raw_name):
                raise ConfigError(f"{p}.name: invalid agent name {raw_name!r}")
            if raw_name.lower() in RESERVED_AGENT_NAMES:
                raise ConfigError(f"{p}.name: reserved agent name {raw_name!r} is not allowed")
        count = a.get("count", 1)
        if type(count) is not int or count <= 0:
            raise ConfigError(f"{p}.count: expected positive int")
        tm = a.get("team", "default")
        if type(tm) is not str or tm not in teams:
            raise ConfigError(f"{p}.team: unknown team {tm!r}")
        validate_budget(a.get("budget", {}))
        for field in ("actions", "cmd"):
            if field in a and (not isinstance(a[field], list) or not all(isinstance(v, str) for v in a[field])):
                raise ConfigError(f"{p}.{field}: expected list[str]")
        for field in ("harness", "model", "provider", "role", "private_prompt"):
            if field in a and not isinstance(a[field], str):
                raise ConfigError(f"{p}.{field}: expected string")
        resources: dict[str, Any] | None = None
        if "resources" in a and a["resources"] is not None:
            try:
                resources = parse_resources(a["resources"])
            except ValueError as exc:
                raise ConfigError(f"{p}.resources: {exc}") from exc
        if "workspace" in a:
            ws_access = a["workspace"]
            if type(ws_access) is not str or ws_access not in AGENT_WORKSPACE_MODES:
                raise ConfigError(f"{p}.workspace: expected 'read' or 'write', got {ws_access!r}")
        raw_args = a.get("args")
        if raw_args is None:
            norm_args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            norm_args = dict(raw_args)
        elif isinstance(raw_args, list) and all(type(x) is str for x in raw_args):
            norm_args = {"cli_args": list(raw_args)}
        else:
            raise ConfigError(f"{p}.args: expected table or list[str]")
        branch = teams.get(tm, {}).get("branch", "main" if tm == "default" else tm)
        for idx in range(1, count + 1):
            name = next(auto_iter) if raw_name is None else (f"{raw_name}-{idx}" if count > 1 else raw_name)
            if not valid_agent_name(name) or name.lower() in taken:
                raise ConfigError(f"{p}.name: invalid, duplicate or ambiguous name {name!r}")
            taken.add(name.lower())
            agent_args = {k: list(v) if isinstance(v, list) else v for k, v in norm_args.items()}
            agent = {"name": name, "team": tm, "branch": branch, "actions": a.get("actions"),
                     "budget": dict(a.get("budget") or {}), "args": agent_args}
            for k in ("harness", "model", "provider", "role", "cmd", "resume", "setup", "private_prompt", "workspace"):
                if k in a:
                    agent[k] = a[k]
            if resources is not None:
                agent["resources"] = dict(resources)
            out.append(agent)
    return out


def load_design(src: Path | dict[str, Any], kits_dir: Path | None = None) -> dict[str, Any]:
    data = tomllib.loads((src / "swarmory.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    allowed = {
        "tick", "team", "agent", "budget", "kit", "extension", "workspace", "limits",
        "no_web", "record_deliveries", "rng_seed", "sandbox", "midturn_inbox", "prices",
    }
    _strict(data, allowed, set(), "design")
    for bk in ("midturn_inbox", "no_web"):
        if bk in data and type(data[bk]) is not bool:
            raise ConfigError(f"design.{bk}: expected bool")
    if "prices" in data and not isinstance(data["prices"], dict):
        raise ConfigError("design.prices: expected table")
    sandbox = load_sandbox(data["sandbox"]) if "sandbox" in data else None
    if "tick" in data:
        _strict(data["tick"], {"driver", "interval_seconds"}, {"driver"}, "design.tick")
        if data["tick"]["driver"] != "timer":
            raise ConfigError(f"design.tick.driver: invalid driver {data['tick']['driver']!r} (only 'timer' is supported)")
        if "interval_seconds" in data["tick"] and (type(data["tick"]["interval_seconds"]) is not int or data["tick"]["interval_seconds"] <= 0):
            raise ConfigError("design.tick.interval_seconds: expected positive int")
    validate_budget(data.get("budget", {}))
    team_names: set[str] = set()
    for i, t in enumerate(data.get("team") or []):
        _strict(t, {"name", "branch", "budget"}, {"name"}, f"design.team[{i}]")
        name = t["name"]
        if not valid_agent_name(name) or name.lower() in team_names | {"all"}:
            raise ConfigError(f"invalid or duplicate team name {name!r}")
        team_names.add(name.lower())
        validate_budget(t.get("budget", {}))
    exts, kit_defaults = expand_kits(data, kits_dir)
    for i, ex in enumerate(exts):
        if not isinstance(ex, dict) or "use" not in ex:
            raise ConfigError(f"design.extension[{i}]: missing 'use'")
        use = ex["use"]
        if type(use) is not str or not EXT_SPEC_RE.match(use) or use in RESERVED_EXTS:
            raise ConfigError(f"design.extension[{i}].use: invalid extension spec {use!r}")
    merged_limits = {**(kit_defaults.get("limits") or {}), **(data.get("limits") or {})}
    limits = load_limits(merged_limits)
    ws_base: dict[str, Any] = {}
    if kit_defaults.get("workspace"):
        ws_base.update(kit_defaults["workspace"])
    if "workspace" in data:
        if not isinstance(data["workspace"], dict):
            raise ConfigError("design.workspace: expected table")
        ws_base.update(data["workspace"])
    workspace = load_workspace(ws_base, default_mode="git") if ws_base else {"mode": "none"}
    eff_no_web = bool(data["no_web"]) if "no_web" in data else bool(kit_defaults.get("no_web", False))
    teams_out = []
    for t in data.get("team") or [{"name": "default"}]:
        branch = workspace.get("default_branch", "main") if t["name"] == "default" else t["name"]
        teams_out.append({"branch": branch, **t})
    agents = expand_agents({**data, "team": teams_out})
    out = {k: v for k, v in data.items() if k not in ("agent", "team")}
    out["extension"] = exts
    out["workspace"] = workspace
    if kit_defaults.get("disabled_extensions"):
        out["disabled_extensions"] = list(kit_defaults["disabled_extensions"])
    out["agents"] = agents
    out["teams"] = teams_out
    out["limits"] = limits.to_dict()
    if sandbox is not None:
        out["sandbox"] = sandbox
    out["no_web"] = eff_no_web
    return out


def parse_agents_spec(agents: str, kit: str = "message-board", *, seed: int | None = None, no_web: bool | None = None) -> dict[str, Any]:
    entries: list[tuple[str, str, int]] = []
    for raw in (x.strip() for x in agents.split(",") if x.strip()):
        spec, _, cnt_s = raw.partition("=")
        if ":" not in spec:
            raise ConfigError(f"agents entry {raw!r}: expected harness:model[=count]")
        harness, model = (p.strip() for p in spec.split(":", 1))
        if not harness or not model:
            raise ConfigError(f"agents entry {raw!r}: empty harness or model")
        count = int(cnt_s) if cnt_s else 1
        if count <= 0:
            raise ConfigError(f"agents entry {raw!r}: count must be positive")
        entries.append((harness, model, count))
    if not entries:
        raise ConfigError("agents spec requires at least one harness:model entry")
    total = sum(count for _, _, count in entries)
    names = iter(pick_agent_names(total, seed=seed))
    agent_list = [
        {"name": next(names), "team": "default", "harness": harness, "model": model}
        for harness, model, count in entries
        for _ in range(count)
    ]
    kits = [k.strip() for k in str(kit).split(",") if k.strip()] or ["message-board"]
    kit_val: Any = kits[0] if len(kits) == 1 else kits
    spec_out: dict[str, Any] = {"tick": {"driver": "timer", "interval_seconds": 30}, "kit": kit_val, "agent": agent_list}
    if no_web is not None:
        spec_out["no_web"] = bool(no_web)
    return spec_out

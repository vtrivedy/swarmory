"""Strict TOML loaders for design, kits, limits, sandbox, and agent specs."""
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import random
import re
import tomllib
from typing import Any

from swarmory.core.auth import AGENT_NAME_RE as AGENT_NAME_RE, valid_agent_name
from swarmory.sandboxes.base import SANDBOX_FORBIDDEN_ENV, check_agent_env, parse_resources

KIT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
EXT_SPEC_RE = re.compile(r"^([a-z][a-z0-9_-]{0,23}|.+:[A-Za-z_][A-Za-z0-9_]*)\Z")
RESERVED_EXTS = frozenset({"core", "sys", "budget", "op"})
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
    max_emits_per_event: int = 64
    hold_ttl: float = 300.0
    max_inflight: int = 8
    max_oauth_agents: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


GIT_ACCESS = frozenset({"read", "write"})
CONTAINER_MODES = frozenset({"separate-container", "shared-container"})
PLUGIN_ALIASES: dict[str, str] = {
    "tasks": "task-board",
    "messaging": "message-board",
}


def _normalize_plugins(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ConfigError("design.plugins: expected list of plugin names or tables")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if isinstance(item, str):
            name = item.strip()
            if not name:
                raise ConfigError(f"design.plugins[{i}]: empty plugin name")
            out.append({"use": PLUGIN_ALIASES.get(name, name)})
        elif isinstance(item, dict):
            if not isinstance(item.get("use"), str) or not item["use"].strip():
                raise ConfigError(f"design.plugins[{i}]: missing string 'use'")
            use = item["use"].strip()
            out.append({**item, "use": PLUGIN_ALIASES.get(use, use)})
        else:
            raise ConfigError(f"design.plugins[{i}]: expected string or table")
    return out


def _strict(data: Any, allowed: set[str], required: set[str], path: str) -> None:
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected table")
    for k in data:
        if k not in allowed:
            raise ConfigError(f"{path}.{k}: unknown key")
    for k in required:
        if k not in data:
            raise ConfigError(f"{path}.{k}: missing required key")


def load_mcp_servers(raw: Any, path: str, *, allow_disable: bool = False) -> dict[str, dict[str, Any]]:
    """Validate `[mcp_servers.<name>]` table for external MCP server passthrough."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected table mapping server names to configs")
    allowed_keys = {"command", "args", "env", "env_vars", "cwd", "url", "headers", "type", "enabled", "timeout", "startup_timeout_sec", "tool_timeout_sec"}
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in raw.items():
        if type(name) is not str or not name.strip():
            raise ConfigError(f"{path}: server name must be a non-empty string")
        if name.strip().lower() == "swarmory":
            raise ConfigError(f"{path}.{name}: 'swarmory' is reserved for the built-in worker MCP server")
        sp = f"{path}.{name}"
        _strict(cfg, allowed_keys, set(), sp)
        entry: dict[str, Any] = {}
        if "enabled" in cfg:
            if type(cfg["enabled"]) is not bool:
                raise ConfigError(f"{sp}.enabled: expected bool")
            entry["enabled"] = cfg["enabled"]
        has_cmd = "command" in cfg
        has_url = "url" in cfg
        if has_cmd and has_url:
            raise ConfigError(f"{sp}: specify either 'command' or 'url', not both")
        if not has_cmd and not has_url:
            if allow_disable and cfg.get("enabled") is False:
                out[name] = {"enabled": False}
                continue
            raise ConfigError(f"{sp}: expected 'command' (stdio) or 'url' (HTTP/SSE)")
        for sk in ("command", "url", "cwd", "type"):
            if sk in cfg:
                if type(cfg[sk]) is not str or not cfg[sk].strip():
                    raise ConfigError(f"{sp}.{sk}: expected non-empty string")
                entry[sk] = cfg[sk].strip()
        for lk in ("args", "env_vars"):
            if lk in cfg:
                if not isinstance(cfg[lk], list) or not all(type(x) is str for x in cfg[lk]):
                    raise ConfigError(f"{sp}.{lk}: expected list[str]")
                entry[lk] = list(cfg[lk])
        for dk in ("env", "headers"):
            if dk in cfg:
                if not isinstance(cfg[dk], dict):
                    raise ConfigError(f"{sp}.{dk}: expected table of string values")
                clean_d: dict[str, str] = {}
                for ek, ev in cfg[dk].items():
                    if type(ek) is not str or not ek or type(ev) is not str:
                        raise ConfigError(f"{sp}.{dk}.{ek!r}: expected string key and string value")
                    if dk == "env" and ek.upper().startswith("SWARMORY_"):
                        raise ConfigError(f"{sp}.env.{ek}: SWARMORY_* variables are reserved")
                    clean_d[ek] = ev
                entry[dk] = clean_d
        for nk in ("timeout", "startup_timeout_sec", "tool_timeout_sec"):
            if nk in cfg:
                nv = cfg[nk]
                if type(nv) is bool or not isinstance(nv, (int, float)) or not math.isfinite(nv) or nv <= 0:
                    raise ConfigError(f"{sp}.{nk}: expected positive number")
                entry[nk] = nv
        out[name] = entry
    return out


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
        elif type(v) is not int or v <= 0:
            raise ConfigError(f"limits.{k}: expected positive int")
    return Limits(**data)


def load_sandbox(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate optional `[sandbox]` table and return a canonical dict omitting unset keys."""
    if raw is None:
        return {}
    allowed = {"image", "apt", "pip", "run", "env", "cpu", "memory", "gpu", "shared_workdir", "container_mode"}
    _strict(raw, allowed, set(), "sandbox")
    out: dict[str, Any] = {}
    if "shared_workdir" in raw:
        if type(raw["shared_workdir"]) is not bool:
            raise ConfigError("sandbox.shared_workdir: expected bool")
        out["shared_workdir"] = raw["shared_workdir"]
    if "container_mode" in raw:
        cm = raw["container_mode"]
        if type(cm) is not str or cm not in CONTAINER_MODES:
            raise ConfigError(f"sandbox.container_mode: expected 'separate-container' or 'shared-container', got {cm!r}")
        out["container_mode"] = cm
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


def has_git(config: dict[str, Any]) -> bool:
    return any(e["use"] == "git" for e in config.get("extension", ()))


def expand_kits(design: dict[str, Any], kits_dir: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    exts = list(design.get("extension") or ())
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
            _strict(kdata, {"extension", "limits", "no_web"}, {"extension"}, f"kit.{kname}")
            expanded.extend(kdata["extension"])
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
    top_mcp = load_mcp_servers(design.get("mcp_servers"), "design.mcp_servers") if "mcp_servers" in design else {}
    raw_agents = list(design.get("agent") or [])
    explicit_names = {str(a["name"]).lower() for a in raw_agents if isinstance(a, dict) and a.get("name")}
    need_auto = sum(int(a.get("count", 1)) for a in raw_agents if isinstance(a, dict) and not a.get("name") and type(a.get("count", 1)) is int and a.get("count", 1) > 0)
    rng_seed = design.get("rng_seed")
    if rng_seed is not None and type(rng_seed) is not int:
        raise ConfigError("design.rng_seed: expected int")
    auto_iter = iter(n for n in pick_agent_names(need_auto + len(explicit_names) + len(taken), seed=rng_seed) if n.lower() not in explicit_names | taken) if need_auto else iter(())
    out: list[dict[str, Any]] = []
    for i, a in enumerate(raw_agents):
        p = f"design.agent[{i}]"
        _strict(
            a,
            {"name", "team", "count", "harness", "model", "provider", "role", "actions",
             "budget", "args", "cmd", "resume", "setup", "private_prompt", "resources", "git_access", "mcp_servers"},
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
        if "git_access" in a:
            access = a["git_access"]
            if type(access) is not str or access not in GIT_ACCESS:
                raise ConfigError(f"{p}.git_access: expected 'read' or 'write', got {access!r}")
        raw_args = a.get("args")
        if raw_args is None:
            norm_args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            norm_args = dict(raw_args)
        elif isinstance(raw_args, list) and all(type(x) is str for x in raw_args):
            norm_args = {"cli_args": list(raw_args)}
        else:
            raise ConfigError(f"{p}.args: expected table or list[str]")
        agent_mcp = load_mcp_servers(a.get("mcp_servers"), f"{p}.mcp_servers", allow_disable=True) if "mcp_servers" in a else {}
        merged_mcp = {k: dict(v) for k, v in top_mcp.items() if v.get("enabled") is not False}
        for k, v in agent_mcp.items():
            if v.get("enabled") is False:
                merged_mcp.pop(k, None)
            else:
                merged_mcp[k] = dict(v)
        branch = teams.get(tm, {}).get("branch", "main" if tm == "default" else tm)
        for idx in range(1, count + 1):
            name = next(auto_iter) if raw_name is None else (f"{raw_name}-{idx}" if count > 1 else raw_name)
            if not valid_agent_name(name) or name.lower() in taken:
                raise ConfigError(f"{p}.name: invalid, duplicate or ambiguous name {name!r}")
            taken.add(name.lower())
            agent_args = {k: list(v) if isinstance(v, list) else v for k, v in norm_args.items()}
            agent = {"name": name, "team": tm, "branch": branch, "actions": a.get("actions"),
                     "budget": dict(a.get("budget") or {}), "args": agent_args}
            for k in ("harness", "model", "provider", "role", "cmd", "resume", "setup", "private_prompt", "git_access"):
                if k in a:
                    agent[k] = a[k]
            if merged_mcp:
                agent["mcp_servers"] = {k: dict(v) for k, v in merged_mcp.items()}
            if resources is not None:
                agent["resources"] = dict(resources)
            out.append(agent)
    return out


DELIVERY_MODES = frozenset({"midturn", "turn_boundary", "pull"})


def load_design(src: Path | dict[str, Any], kits_dir: Path | None = None) -> dict[str, Any]:
    if isinstance(src, Path):
        p = src / "swarmory.toml" if src.is_dir() else src
        raw_txt = p.read_text(encoding="utf-8")
        data = json.loads(raw_txt) if p.suffix.lower() == ".json" else tomllib.loads(raw_txt)
    else:
        data = dict(src)
    allowed = {
        "tick", "team", "agent", "budget", "kit", "plugins", "extension", "limits",
        "no_web", "record_deliveries", "rng_seed", "sandbox", "midturn_inbox", "delivery",
        "stop_when_idle", "idle_grace_seconds", "prices", "mcp_servers",
    }
    _strict(data, allowed, set(), "design")
    if "plugins" in data:
        plugin_exts = _normalize_plugins(data.pop("plugins"))
        if "kit" not in data:
            plugin_exts = [{"use": "message-board", "allow_dms": True, "channels": False}, *plugin_exts]
        data["extension"] = [*plugin_exts, *list(data.get("extension") or ())]
    for bk in ("midturn_inbox", "no_web", "stop_when_idle"):
        if bk in data and type(data[bk]) is not bool:
            raise ConfigError(f"design.{bk}: expected bool")
    if "idle_grace_seconds" in data:
        ig = data["idle_grace_seconds"]
        if type(ig) is bool or not isinstance(ig, (int, float)) or ig < 0:
            raise ConfigError("design.idle_grace_seconds: expected non-negative number")
    delivery = data.get("delivery")
    if delivery is not None:
        if type(delivery) is not str or delivery not in DELIVERY_MODES:
            raise ConfigError(f"design.delivery: expected one of {sorted(DELIVERY_MODES)}, got {delivery!r}")
        if "midturn_inbox" in data and bool(data["midturn_inbox"]) != (delivery == "midturn"):
            raise ConfigError(f"design.delivery={delivery!r} conflicts with midturn_inbox={data['midturn_inbox']!r}")
        data["midturn_inbox"] = (delivery == "midturn")
    if "prices" in data and not isinstance(data["prices"], dict):
        raise ConfigError("design.prices: expected table")
    top_mcp = load_mcp_servers(data["mcp_servers"], "design.mcp_servers") if "mcp_servers" in data else None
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
    from swarmory.extensions import BUILTIN_EXTENSIONS

    exts, kit_defaults = expand_kits(data, kits_dir)
    if delivery == "pull":
        for ex in exts:
            if isinstance(ex, dict) and ex.get("use") == "message-board":
                if ex.get("wake_on_message") is True:
                    raise ConfigError("design.delivery='pull' conflicts with message-board.wake_on_message=true")
                ex["wake_on_message"] = False
    for i, ex in enumerate(exts):
        if not isinstance(ex, dict) or "use" not in ex:
            raise ConfigError(f"design.extension[{i}]: missing 'use'")
        use = ex["use"]
        if type(use) is not str or not EXT_SPEC_RE.match(use) or use in RESERVED_EXTS:
            raise ConfigError(f"design.extension[{i}].use: invalid extension spec {use!r}")
        validate = getattr(BUILTIN_EXTENSIONS.get(use), "validate_options", None)
        if validate:
            try:
                ex.update(validate({k: v for k, v in ex.items() if k != "use"}))
            except ValueError as exc:
                raise ConfigError(f"{use}.{exc}") from None
    merged_limits = {**(kit_defaults.get("limits") or {}), **(data.get("limits") or {})}
    limits = load_limits(merged_limits)
    git = next((entry for entry in exts if entry["use"] == "git"), None)
    if git is not None and sandbox and sandbox.get("shared_workdir"):
        raise ConfigError("sandbox.shared_workdir requires disabling the git extension")
    eff_no_web = bool(data["no_web"]) if "no_web" in data else bool(kit_defaults.get("no_web", False))
    teams_out = []
    for t in data.get("team") or [{"name": "default"}]:
        branch = (git or {}).get("default_branch", "main") if t["name"] == "default" else t["name"]
        teams_out.append({"branch": branch, **t})
    agents = expand_agents({**data, "team": teams_out})
    agent_names = {a["name"] for a in agents}
    teams_with_agents = {a["team"] for a in agents}
    for ex in exts:
        if isinstance(ex, dict) and ex.get("use") == "message-board" and str(ex.get("topology") or "").strip().lower() == "star":
            hub = ex.get("hub")
            if agent_names and hub not in agent_names:
                raise ConfigError(f"message-board.hub: unknown hub agent {hub!r}")
            if len(teams_with_agents) > 1:
                raise ConfigError("message-board.topology='star' requires all agents to share the hub's team")
    out = {k: v for k, v in data.items() if k not in ("agent", "team")}
    out["extension"] = exts
    if kit_defaults.get("disabled_extensions"):
        out["disabled_extensions"] = list(kit_defaults["disabled_extensions"])
    out["agents"] = agents
    out["teams"] = teams_out
    out["limits"] = limits.to_dict()
    if sandbox is not None:
        out["sandbox"] = sandbox
    if top_mcp is not None:
        out["mcp_servers"] = top_mcp
    out["no_web"] = eff_no_web
    return out


def _split_harness_model(spec: str) -> tuple[str, str]:
    """Split `harness:model`, supporting custom `path.py:Class:model` / `pkg.mod:Class:model` specs."""
    first, _, rest = spec.partition(":")
    # Built-in harness names never contain `/` or `.`; custom specs use `<path_or_mod>:<Class>:<model>`.
    if (first.endswith(".py") or "/" in first or "." in first) and ":" in rest:
        cls_name, _, model = rest.partition(":")
        if cls_name.isidentifier():
            return f"{first.strip()}:{cls_name.strip()}", model.strip()
    return first.strip(), rest.strip()


def parse_agents_spec(
    agents: str,
    kit: str = "team",
    *,
    plugins: list[Any] | str | None = None,
    seed: int | None = None,
    no_web: bool | None = None,
) -> dict[str, Any]:
    entries: list[tuple[str, str, int]] = []
    for raw in (x.strip() for x in agents.split(",") if x.strip()):
        spec, _, cnt_s = raw.partition("=")
        if ":" not in spec:
            raise ConfigError(f"agents entry {raw!r}: expected harness:model[=count]")
        harness, model = _split_harness_model(spec)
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
    spec_out: dict[str, Any] = {"agent": agent_list}
    if plugins is not None:
        if isinstance(plugins, str):
            spec_out["plugins"] = [p.strip() for p in plugins.split(",") if p.strip()]
        else:
            spec_out["plugins"] = list(plugins)
    else:
        kits = [k.strip() for k in str(kit).split(",") if k.strip()] or ["team"]
        spec_out["kit"] = kits[0] if len(kits) == 1 else kits
    if no_web is not None:
        spec_out["no_web"] = bool(no_web)
    return spec_out

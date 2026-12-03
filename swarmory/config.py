"""Strict TOML loaders for design, kits, limits, proxy_policy, private_prompt, and optional mission."""
from dataclasses import asdict, dataclass
from pathlib import Path
import random
import re
import tomllib
from typing import Any
from urllib.parse import urlsplit

from swarmory.core.auth import AGENT_NAME_RE, Refusal
from swarmory.paths import check_path, norm_rel_path
from swarmory.sandboxes.base import SANDBOX_FORBIDDEN_ENV, check_agent_env, parse_resources

KIT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
EXT_SPEC_RE = re.compile(r"^([a-z][a-z0-9_]{0,23}|.+:[A-Za-z_][A-Za-z0-9_]*)\Z")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
AUTH_HEADER_RE = re.compile(r"^[A-Za-z0-9-]+\Z")
AUTH_QUERY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
FORBIDDEN_AUTH_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection"})
FORBIDDEN_PROXY_SECRETS = frozenset({"SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_PROXY_AUTH"})
VALID_PROXY_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
DEFAULT_PROXY_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE")
RESERVED_EXTS = frozenset({"core", "sys", "budget", "op"})
RESERVED_AGENT_NAMES = frozenset({
    "all", "channel", "here", "general", "me", "operator", "sys", "judge", "core", "proxy",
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
_PKG_KITS_DIR = Path(__file__).resolve().parent / "kits"
_REPO_KITS_DIR = Path(__file__).resolve().parents[1] / "kits"
KITS_DIR = _PKG_KITS_DIR if _PKG_KITS_DIR.is_dir() else _REPO_KITS_DIR
NO_HOSTED_TOOLS_DEFAULTS: dict[str, Any] = {
    "strip_fields": ["mcp_servers", "container", "context_management"],
    "force_store_false": True,
    "strip_tool_prefixes": ["web_search", "web_fetch", "mcp", "computer", "bash", "code_execution"],
    "strip_gemini_tool_keys": ["googleSearch", "google_search", "googleSearchRetrieval", "urlContext", "url_context", "codeExecution", "code_execution"],
    "allowed_anthropic_betas": ["prompt-caching-2024-07-31", "extended-cache-ttl-2025-04-11", "interleaved-thinking-2025-05-14"],
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Limits:
    max_answer_bytes: int = 65536
    max_act_bytes: int = 65536
    max_str_bytes: int = 16384
    max_tree_bytes: int = 0
    max_tree_files: int = 0
    max_push_bytes: int = 128 * 1024 * 1024
    max_emits_per_event: int = 64
    hold_ttl: float = 300.0
    max_inflight: int = 8

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_NONNEG_INT_LIMITS = frozenset({"max_tree_bytes", "max_tree_files", "max_push_bytes"})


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
        elif k in _NONNEG_INT_LIMITS:
            if type(v) is not int or v < 0:
                raise ConfigError(f"limits.{k}: expected non-negative int")
        elif type(v) is not int or v <= 0:
            raise ConfigError(f"limits.{k}: expected positive int")
    return Limits(**data)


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


def load_proxy_policy(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    data = raw or {}
    allowed = {
        "strip_fields", "force_store_false", "strip_tool_prefixes", "strip_gemini_tool_keys",
        "allowed_anthropic_betas", "strip_betas", "strip_headers", "no_hosted_tools",
    }
    _strict(data, allowed, set(), "proxy_policy")
    for k in ("strip_fields", "strip_tool_prefixes", "strip_gemini_tool_keys", "allowed_anthropic_betas", "strip_betas", "strip_headers"):
        if k in data and (not isinstance(data[k], list) or not all(isinstance(x, str) for x in data[k])):
            raise ConfigError(f"proxy_policy.{k}: expected list[str]")
    for k in ("force_store_false", "no_hosted_tools"):
        if k in data and type(data[k]) is not bool:
            raise ConfigError(f"proxy_policy.{k}: expected bool")
    out = dict(data)
    if out.get("no_hosted_tools"):
        for k, v in NO_HOSTED_TOOLS_DEFAULTS.items():
            out.setdefault(k, list(v) if isinstance(v, list) else v)
    return out


def _validate_upstream(upstream: Any, path: str) -> str:
    if type(upstream) is not str or not upstream or any(ch in upstream for ch in "?#") or any(ch.isspace() or ord(ch) < 32 for ch in upstream):
        raise ConfigError(f"{path}.upstream: invalid upstream URL {upstream!r}")
    parsed = urlsplit(upstream)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ConfigError(f"{path}.upstream: invalid port in {upstream!r}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise ConfigError(f"{path}.upstream: invalid upstream URL {upstream!r}")
    return upstream.rstrip("/")


def load_proxy_services(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("design.proxy_service: expected list of tables")
    allowed = {"name", "upstream", "secret_env", "auth", "allow_methods", "allow_paths", "agents"}
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for i, entry in enumerate(raw):
        p = f"design.proxy_service[{i}]"
        _strict(entry, allowed, {"name", "upstream"}, p)
        name = entry["name"]
        if type(name) is not str or not KIT_RE.match(name) or name in seen:
            raise ConfigError(f"{p}.name: duplicate or invalid service name {name!r}")
        seen.add(name)
        upstream = _validate_upstream(entry["upstream"], p)

        auth = entry.get("auth", "bearer")
        if type(auth) is not str:
            raise ConfigError(f"{p}.auth: expected string")
        if auth.startswith("header:"):
            hdr = auth.removeprefix("header:")
            if not AUTH_HEADER_RE.match(hdr) or hdr.lower() in FORBIDDEN_AUTH_HEADERS:
                raise ConfigError(f"{p}.auth: invalid or forbidden header {hdr!r}")
        elif auth.startswith("query:"):
            param = auth.removeprefix("query:")
            if not AUTH_QUERY_RE.match(param):
                raise ConfigError(f"{p}.auth: invalid query param {param!r}")
        elif auth not in ("bearer", "none"):
            raise ConfigError(f"{p}.auth: unsupported auth mode {auth!r}")

        secret_env = entry.get("secret_env")
        if auth != "none" and secret_env is None:
            raise ConfigError(f"{p}.secret_env: required unless auth == 'none'")
        if secret_env is not None:
            if type(secret_env) is not str or not ENV_NAME_RE.match(secret_env):
                raise ConfigError(f"{p}.secret_env: invalid env var name {secret_env!r}")
            su = secret_env.upper()
            if su in FORBIDDEN_PROXY_SECRETS or su.startswith(("MODAL_TOKEN_", "MODAL_SECRET_")):
                raise ConfigError(f"{p}.secret_env: forbidden internal secret {secret_env!r}")

        raw_m = entry.get("allow_methods")
        if raw_m is not None:
            if not isinstance(raw_m, list) or not raw_m or not all(type(m) is str and m in VALID_PROXY_METHODS for m in raw_m):
                raise ConfigError(f"{p}.allow_methods: expected non-empty list of uppercase HTTP methods")
            allow_methods = list(dict.fromkeys(raw_m))
        else:
            allow_methods = list(DEFAULT_PROXY_METHODS)

        raw_p = entry.get("allow_paths")
        if raw_p is not None:
            if not isinstance(raw_p, list) or not raw_p or any(
                type(pat) is not str or not pat.startswith("/") or ".." in pat or any(b in pat for b in ("\x00", "\r", "\n", "\\"))
                for pat in raw_p
            ):
                raise ConfigError(f"{p}.allow_paths: invalid path patterns {raw_p!r}")
            allow_paths = list(raw_p)
        else:
            allow_paths = ["/*"]

        raw_agents = entry.get("agents")
        if raw_agents is not None:
            if not isinstance(raw_agents, list) or not all(type(a) is str and a and AGENT_NAME_RE.match(a) and ".." not in a for a in raw_agents):
                raise ConfigError(f"{p}.agents: expected list of valid agent names")
            agents_val: list[str] | None = list(raw_agents)
        else:
            agents_val = None

        out.append({
            "name": name, "upstream": upstream, "secret_env": secret_env, "auth": auth,
            "allow_methods": allow_methods, "allow_paths": allow_paths, "agents": agents_val,
        })
    return out


def _paths_overlap(a: list[str], b: list[str]) -> bool:
    for p in (norm_rel_path(x) for x in a):
        for q in (norm_rel_path(x) for x in b):
            if not p or not q or p == q or p.startswith(q + "/") or q.startswith(p + "/"):
                return True
    return False


def load_mission(src: Path | dict[str, Any]) -> dict[str, Any]:
    data = tomllib.loads((src / "mission.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    _strict(data, {"frozen", "target"}, {"target"}, "mission")
    targets = data["target"]
    if not isinstance(targets, list) or not targets:
        raise ConfigError("mission.target: expected non-empty list")
    seen_ids: set[str] = set()
    replace_paths: list[tuple[str, list[str]]] = []
    for i, t in enumerate(targets):
        p = f"mission.target[{i}]"
        _strict(
            t,
            {"id", "description", "paths", "frozen", "needs", "landing", "metric", "better", "min_improvement", "runner", "seconds", "check", "cmd"},
            {"id"},
            p,
        )
        tid = t["id"]
        if type(tid) is not str or not tid or tid in seen_ids:
            raise ConfigError(f"{p}.id: duplicate or invalid target id {tid!r}")
        seen_ids.add(tid)
        landing = t.get("landing", "replace")
        if landing not in ("replace", "merge"):
            raise ConfigError(f"{p}.landing: invalid landing {landing!r}")
        if "metric" in t and t["metric"] not in ("pass", "fraction", "bytes"):
            raise ConfigError(f"{p}.metric: invalid metric {t['metric']!r}")
        if "better" in t and t["better"] not in ("lower", "higher"):
            raise ConfigError(f"{p}.better: invalid better {t['better']!r}")
        if "runner" in t and t["runner"] not in ("python-call", "stdio", "command"):
            raise ConfigError(f"{p}.runner: invalid runner {t['runner']!r}")
        if "check" in t:
            chk = t["check"]
            if type(chk) is not str or not chk:
                raise ConfigError(f"{p}.check: expected non-empty relative path string")
            try:
                check_path(chk)
            except Refusal as exc:
                raise ConfigError(f"{p}.check: {exc.text}") from None
        if landing == "replace" and t.get("paths"):
            for prev_id, prev_paths in replace_paths:
                if _paths_overlap(t["paths"], prev_paths):
                    raise ConfigError(f"{p}.paths: overlaps replace target {prev_id!r}")
            replace_paths.append((tid, t["paths"]))
    deps_by_id: dict[str, list[str]] = {}
    for i, t in enumerate(targets):
        deps = list(t.get("needs", ()))
        for dep in deps:
            if dep not in seen_ids:
                raise ConfigError(f"mission.target[{i}].needs: unknown target {dep!r}")
        deps_by_id[t["id"]] = deps
    visiting, visited = set(), set()

    def _dfs(node: str) -> None:
        if node in visiting:
            raise ConfigError(f"mission.target.needs: cycle involving {node!r}")
        if node in visited:
            return
        visiting.add(node)
        for dep in deps_by_id.get(node, ()):
            _dfs(dep)
        visiting.remove(node)
        visited.add(node)

    for tid in deps_by_id:
        _dfs(tid)
    return data


_PACING_SPECS: tuple[tuple[str, dict[str, Any], frozenset[str]], ...] = (
    ("wake", {"settle_ticks": 0}, frozenset({"settle_ticks", "cooldown_ticks", "max_turns", "wake_channels"})),
    ("stagger", {"batch_size": 10, "max_wait_seconds": 30}, frozenset({"batch_size", "max_wait_seconds"})),
    ("winddown", {"warn_seconds_left": 60, "ticks_left": 2, "budget_threshold": 0.9}, frozenset({"warn_seconds_left", "ticks_left", "budget_threshold"})),
    ("stall", {"heartbeat_timeout": 120, "activity_timeout_ticks": 10}, frozenset({"heartbeat_timeout", "activity_timeout_ticks"})),
)
_ALL_PACING_KEYS = frozenset().union(*(keys for _, _, keys in _PACING_SPECS))


def _expand_pacing(raw_pacing: Any, *, enabled_by_kit: bool) -> list[dict[str, Any]]:
    if raw_pacing is False:
        return []
    if raw_pacing is None:
        if not enabled_by_kit:
            return []
        overrides: dict[str, Any] = {}
    elif raw_pacing is True:
        overrides = {}
    elif isinstance(raw_pacing, dict):
        _strict(raw_pacing, set(_ALL_PACING_KEYS), set(), "design.pacing")
        overrides = raw_pacing
    else:
        raise ConfigError("design.pacing: expected bool or table")
    out: list[dict[str, Any]] = []
    for ext_name, defaults, keys in _PACING_SPECS:
        cfg = {"use": ext_name, **defaults}
        for k in keys:
            if k in overrides:
                cfg[k] = overrides[k]
        out.append(cfg)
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
            _strict(kdata, {"extension", "proxy_policy", "limits", "isolate", "no_web", "pacing"}, {"extension"}, f"kit.{kname}")
            expanded.extend(kdata["extension"])
            for opt_k in ("proxy_policy", "limits", "isolate", "no_web", "pacing"):
                if opt_k in kdata:
                    defaults[opt_k] = kdata[opt_k]
    raw_pacing = design.get("pacing", defaults.get("pacing"))
    pacing_exts = _expand_pacing(raw_pacing, enabled_by_kit=bool(kits))
    if not expanded and not pacing_exts:
        return exts, defaults
    merged: list[dict[str, Any]] = []
    idx_by_use: dict[str, int] = {}
    for ex in expanded + pacing_exts + exts:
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
    for ex in merged:
        if isinstance(ex, dict) and ex.get("enabled") is False:
            continue
        if isinstance(ex, dict) and "enabled" in ex:
            ex = {k: v for k, v in ex.items() if k != "enabled"}
        final.append(ex)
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


def expand_agents(design: dict[str, Any]) -> list[dict[str, Any]]:
    teams = {t["name"]: t for t in (design.get("team") or [])}
    raw_agents = list(design.get("agent") or [])
    explicit_names = {str(a["name"]).lower() for a in raw_agents if isinstance(a, dict) and a.get("name")}
    need_auto = sum(int(a.get("count", 1)) for a in raw_agents if isinstance(a, dict) and not a.get("name") and type(a.get("count", 1)) is int and a.get("count", 1) > 0)
    auto_iter = iter([n for n in pick_agent_names(need_auto + len(explicit_names) + 8) if n.lower() not in explicit_names]) if need_auto else iter(())
    out: list[dict[str, Any]] = []
    for i, a in enumerate(raw_agents):
        p = f"design.agent[{i}]"
        _strict(
            a,
            {"name", "team", "count", "harness", "model", "provider", "role", "actions",
             "budget", "args", "cmd", "resume", "setup", "private_prompt", "resources"},
            set(),
            p,
        )
        raw_name = a.get("name")
        if raw_name is not None:
            if type(raw_name) is not str or not AGENT_NAME_RE.match(raw_name) or ".." in raw_name:
                raise ConfigError(f"{p}.name: invalid agent name {raw_name!r}")
            if raw_name.lower() in RESERVED_AGENT_NAMES:
                raise ConfigError(f"{p}.name: reserved agent name {raw_name!r} is not allowed")
        count = a.get("count", 1)
        if type(count) is not int or count <= 0:
            raise ConfigError(f"{p}.count: expected positive int")
        tm = a.get("team", "default")
        if teams and tm not in teams:
            raise ConfigError(f"{p}.team: unknown team {tm!r}")
        resources: dict[str, Any] | None = None
        if "resources" in a and a["resources"] is not None:
            try:
                resources = parse_resources(a["resources"])
            except ValueError as exc:
                raise ConfigError(f"{p}.resources: {exc}") from exc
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
            agent_args = {k: list(v) if isinstance(v, list) else v for k, v in norm_args.items()}
            agent = {"name": name, "team": tm, "branch": branch, "actions": a.get("actions"),
                     "budget": dict(a.get("budget") or {}), "args": agent_args}
            for k in ("harness", "model", "provider", "role", "cmd", "resume", "setup", "private_prompt"):
                if k in a:
                    agent[k] = a[k]
            if resources is not None:
                agent["resources"] = dict(resources)
            out.append(agent)
    return out


def load_design(src: Path | dict[str, Any], kits_dir: Path | None = None) -> dict[str, Any]:
    data = tomllib.loads((src / "design.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    allowed = {
        "tick", "team", "agent", "budget", "kit", "extension", "limits",
        "proxy_policy", "proxy_service", "isolate", "no_web", "pacing",
        "record_deliveries", "rng_seed", "sandbox", "midturn_inbox", "prices",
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
        if data["tick"]["driver"] not in ("timer", "lockstep"):
            raise ConfigError(f"design.tick.driver: invalid driver {data['tick']['driver']!r}")
        if "interval_seconds" in data["tick"] and (type(data["tick"]["interval_seconds"]) is not int or data["tick"]["interval_seconds"] <= 0):
            raise ConfigError("design.tick.interval_seconds: expected positive int")
    for i, t in enumerate(data.get("team") or []):
        _strict(t, {"name", "branch", "budget"}, {"name"}, f"design.team[{i}]")
    exts, kit_defaults = expand_kits(data, kits_dir)
    for i, ex in enumerate(exts):
        if not isinstance(ex, dict) or "use" not in ex:
            raise ConfigError(f"design.extension[{i}]: missing 'use'")
        use = ex["use"]
        if type(use) is not str or not EXT_SPEC_RE.match(use) or use in RESERVED_EXTS:
            raise ConfigError(f"design.extension[{i}].use: invalid extension spec {use!r}")
    merged_limits = {**(kit_defaults.get("limits") or {}), **(data.get("limits") or {})}
    limits = load_limits(merged_limits)
    eff_no_web = bool(data["no_web"]) if "no_web" in data else bool(kit_defaults.get("no_web", False))
    merged_policy = {**(kit_defaults.get("proxy_policy") or {}), **(data.get("proxy_policy") or {})}
    if eff_no_web and "no_hosted_tools" not in (data.get("proxy_policy") or {}):
        merged_policy["no_hosted_tools"] = True
    elif data.get("no_web") is False and "no_hosted_tools" not in (data.get("proxy_policy") or {}):
        merged_policy.pop("no_hosted_tools", None)
    proxy_policy = load_proxy_policy(merged_policy)
    proxy_services = load_proxy_services(data.get("proxy_service"))
    agents = expand_agents(data)
    teams_out = list(data.get("team") or [{"name": "default", "branch": "main"}])
    # Auto-assign solo branch teams (b1..bK) when fork_flush is enabled with >1 agents and no explicit [[team]] blocks.
    has_fork_flush = any(isinstance(e, dict) and e.get("use") == "fork_flush" for e in exts)
    if has_fork_flush and not data.get("team") and len(agents) > 1 and all(a.get("team") == "default" for a in agents):
        teams_out = []
        for idx, ag in enumerate(agents, 1):
            bname = f"b{idx}"
            ag["team"] = bname
            ag["branch"] = bname
            teams_out.append({"name": bname, "branch": bname})
    out = dict(data)
    out["extension"] = exts
    out["agents"] = agents
    out["teams"] = teams_out
    out["limits"] = limits.to_dict()
    out["proxy_policy"] = proxy_policy
    out["proxy_service"] = proxy_services
    if sandbox is not None:
        out["sandbox"] = sandbox
    out["isolate"] = bool(data.get("isolate", kit_defaults.get("isolate", False)))
    out["no_web"] = bool(proxy_policy.get("no_hosted_tools", eff_no_web))
    return out


def parse_agents_spec(agents: str, kit: str = "default", *, seed: int | None = None, no_web: bool | None = None) -> dict[str, Any]:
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
    kits = [k.strip() for k in str(kit).split(",") if k.strip()] or ["default"]
    kit_val: Any = kits[0] if len(kits) == 1 else kits
    spec_out: dict[str, Any] = {"tick": {"driver": "timer", "interval_seconds": 30}, "kit": kit_val, "agent": agent_list}
    if no_web is not None:
        spec_out["no_web"] = bool(no_web)
    return spec_out

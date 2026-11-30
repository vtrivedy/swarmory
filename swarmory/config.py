"""Strict TOML loaders for design, kits, limits, proxy_policy, private_prompt, and optional mission."""
from dataclasses import asdict, dataclass
from pathlib import Path
import random
import re
import tomllib
from typing import Any
from urllib.parse import urlsplit

from swarmory.paths import norm_rel_path
from swarmory.sandboxes.base import check_seat_env, parse_resources

IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}\Z")
SEAT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
KIT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
EXT_SPEC_RE = re.compile(r"^([a-z][a-z0-9_]{0,23}|.+:[A-Za-z_][A-Za-z0-9_]*)\Z")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
AUTH_HEADER_RE = re.compile(r"^[A-Za-z0-9-]+\Z")
AUTH_QUERY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
FORBIDDEN_AUTH_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection"})
FORBIDDEN_PROXY_SECRETS = frozenset({"SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "SWARMORY_VIEW_TOKEN", "SWARMORY_GW_AUTH"})
VALID_PROXY_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
DEFAULT_PROXY_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE")
RESERVED_EXTS = frozenset({"core", "sys", "meter", "op"})
RESERVED_FIELDS = frozenset({"to", "on"})
RESERVED_SEAT_NAMES = frozenset({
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
SCALAR_TAGS = frozenset({"str", "int", "float", "bool", "enum", "seat"})
MAX_LIST_LEN = 256
_PKG_KITS_DIR = Path(__file__).resolve().parent / "kits"
_REPO_KITS_DIR = Path(__file__).resolve().parents[1] / "kits"
KITS_DIR = _PKG_KITS_DIR if _PKG_KITS_DIR.is_dir() else _REPO_KITS_DIR
BLIND_POLICY_DEFAULTS: dict[str, Any] = {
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
    max_emit_per_fact: int = 64
    sealed_k: int = 3
    sealed_sd_tol: float = 0.0
    hold_ttl: float = 300.0
    max_inflight: int = 8

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_NONNEG_INT_LIMITS = frozenset({"max_tree_bytes", "max_tree_files", "max_push_bytes", "sealed_k"})
_SANDBOX_FORBIDDEN_ENV = frozenset({"HOME", "PYTHONPATH", "PATH"})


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
        if k in ("sealed_sd_tol", "hold_ttl"):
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
            if eku.startswith("SWARMORY_") or eku in _SANDBOX_FORBIDDEN_ENV:
                raise ConfigError(f"sandbox.env.{ek}: variable {ek!r} is forbidden")
            clean_env[ek] = ev
        try:
            check_seat_env(clean_env)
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
        "allowed_anthropic_betas", "strip_betas", "strip_headers", "blind",
    }
    _strict(data, allowed, set(), "proxy_policy")
    for k in ("strip_fields", "strip_tool_prefixes", "strip_gemini_tool_keys", "allowed_anthropic_betas", "strip_betas", "strip_headers"):
        if k in data and (not isinstance(data[k], list) or not all(isinstance(x, str) for x in data[k])):
            raise ConfigError(f"proxy_policy.{k}: expected list[str]")
    for k in ("force_store_false", "blind"):
        if k in data and type(data[k]) is not bool:
            raise ConfigError(f"proxy_policy.{k}: expected bool")
    out = dict(data)
    if out.get("blind"):
        for k, v in BLIND_POLICY_DEFAULTS.items():
            out.setdefault(k, list(v) if isinstance(v, list) else v)
    return out


def load_proxy_services(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("design.proxy_service: expected list of tables")
    allowed = {"name", "upstream", "secret_env", "auth", "allow_methods", "allow_paths", "seats"}
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for i, entry in enumerate(raw):
        p = f"design.proxy_service[{i}]"
        _strict(entry, allowed, {"name", "upstream"}, p)
        name = entry["name"]
        if type(name) is not str or not KIT_RE.match(name) or name in seen:
            raise ConfigError(f"{p}.name: duplicate or invalid service name {name!r}")
        seen.add(name)

        upstream = entry["upstream"]
        if (
            type(upstream) is not str
            or not upstream
            or "?" in upstream
            or "#" in upstream
            or any(ch.isspace() or ord(ch) < 32 for ch in upstream)
        ):
            raise ConfigError(f"{p}.upstream: invalid upstream URL {upstream!r}")
        parsed = urlsplit(upstream)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ConfigError(f"{p}.upstream: invalid port in {upstream!r}") from exc
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise ConfigError(f"{p}.upstream: invalid upstream URL {upstream!r}")

        auth = entry.get("auth", "bearer")
        if type(auth) is not str:
            raise ConfigError(f"{p}.auth: expected string")
        if auth in ("bearer", "none"):
            pass
        elif auth.startswith("header:"):
            hdr = auth[len("header:"):]
            if not AUTH_HEADER_RE.match(hdr) or hdr.lower() in FORBIDDEN_AUTH_HEADERS:
                raise ConfigError(f"{p}.auth: invalid or forbidden header {hdr!r}")
        elif auth.startswith("query:"):
            param = auth[len("query:"):]
            if not AUTH_QUERY_RE.match(param):
                raise ConfigError(f"{p}.auth: invalid query param {param!r}")
        else:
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

        if "allow_methods" in entry:
            raw_m = entry["allow_methods"]
            if not isinstance(raw_m, list) or not raw_m or not all(type(m) is str and m in VALID_PROXY_METHODS for m in raw_m):
                raise ConfigError(f"{p}.allow_methods: expected non-empty list of uppercase HTTP methods")
            allow_methods = list(dict.fromkeys(raw_m))
        else:
            allow_methods = list(DEFAULT_PROXY_METHODS)

        if "allow_paths" in entry:
            raw_p = entry["allow_paths"]
            if not isinstance(raw_p, list) or not raw_p:
                raise ConfigError(f"{p}.allow_paths: expected non-empty list of path patterns")
            for pat in raw_p:
                if (
                    type(pat) is not str
                    or not pat.startswith("/")
                    or ".." in pat
                    or any(bad in pat for bad in ("\x00", "\r", "\n", "\\"))
                ):
                    raise ConfigError(f"{p}.allow_paths: invalid path pattern {pat!r}")
            allow_paths = list(raw_p)
        else:
            allow_paths = ["/*"]

        raw_seats = entry.get("seats")
        if raw_seats is not None:
            if not isinstance(raw_seats, list) or not all(
                type(s) is str and s and SEAT_NAME_RE.match(s) and ".." not in s for s in raw_seats
            ):
                raise ConfigError(f"{p}.seats: expected list of valid seat names")
            seats_val: list[str] | None = list(raw_seats)
        else:
            seats_val = None

        out.append({
            "name": name,
            "upstream": upstream.rstrip("/"),
            "secret_env": secret_env,
            "auth": auth,
            "allow_methods": allow_methods,
            "allow_paths": allow_paths,
            "seats": seats_val,
        })
    return out


def _check_scalar(spec: Any, path: str) -> None:
    if not isinstance(spec, (tuple, list)) or not spec or spec[0] not in SCALAR_TAGS:
        raise ConfigError(f"{path}: invalid scalar spec {spec!r}")
    tag = spec[0]
    if tag == "str":
        if len(spec) != 2 or type(spec[1]) is not int or spec[1] <= 0:
            raise ConfigError(f"{path}: str requires positive int max_bytes")
    elif tag == "int":
        if len(spec) != 3 or type(spec[1]) is not int or type(spec[2]) is not int or spec[1] > spec[2]:
            raise ConfigError(f"{path}: int requires (lo, hi) ints")
    elif tag == "float":
        if (len(spec) != 3 or type(spec[1]) is bool or type(spec[2]) is bool
                or not isinstance(spec[1], (int, float)) or not isinstance(spec[2], (int, float)) or spec[1] > spec[2]):
            raise ConfigError(f"{path}: float requires (lo, hi) numbers")
    elif tag == "enum":
        if len(spec) != 2 or not isinstance(spec[1], (tuple, list)) or not spec[1] or not all(type(v) is str and v for v in spec[1]):
            raise ConfigError(f"{path}: enum requires non-empty tuple of strings")
    elif len(spec) != 1:
        raise ConfigError(f"{path}: {tag} takes no arguments")


def norm_field_spec(spec: Any, path: str = "field") -> tuple:
    if not isinstance(spec, (tuple, list)) or not spec:
        raise ConfigError(f"{path}: invalid field spec {spec!r}")
    tag = spec[0]
    if tag == "opt":
        if len(spec) != 2:
            raise ConfigError(f"{path}: opt takes one inner spec")
        return ("opt", norm_field_spec(spec[1], f"{path}.opt"))
    if tag == "list":
        if len(spec) != 3 or type(spec[2]) is not int or not (1 <= spec[2] <= MAX_LIST_LEN):
            raise ConfigError(f"{path}: list requires (scalar, 1..{MAX_LIST_LEN})")
        _check_scalar(spec[1], f"{path}.list")
        return ("list", norm_field_spec(spec[1], f"{path}.list"), spec[2])
    _check_scalar(spec, path)
    return ("enum", tuple(spec[1])) if tag == "enum" else tuple(spec)


def _paths_overlap(a: list[str], b: list[str]) -> bool:
    for p in (norm_rel_path(x) for x in a):
        for q in (norm_rel_path(x) for x in b):
            if not p or not q or p == q or p.startswith(q + "/") or q.startswith(p + "/"):
                return True
    return False


def load_mission(src: Path | dict[str, Any]) -> dict[str, Any]:
    data = tomllib.loads((src / "mission.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    _strict(data, {"brief", "seed", "frozen", "aggregate", "target"}, {"target"}, "mission")
    agg = data.get("aggregate", "mean")
    if agg not in ("mean", "worst", "pass_all"):
        raise ConfigError(f"mission.aggregate: invalid value {agg!r}")
    targets = data["target"]
    if not isinstance(targets, list) or not targets:
        raise ConfigError("mission.target: expected non-empty list")
    seen_ids: set[str] = set()
    replace_paths: list[tuple[str, list[str]]] = []
    for i, t in enumerate(targets):
        p = f"mission.target[{i}]"
        _strict(t, {"id", "says", "paths", "frozen", "needs", "landing", "metric", "better", "delta", "runner", "seconds", "check", "cmd"}, {"id"}, p)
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
        if landing == "replace" and t.get("paths"):
            for prev_id, prev_paths in replace_paths:
                if _paths_overlap(t["paths"], prev_paths):
                    raise ConfigError(f"{p}.paths: overlaps replace target {prev_id!r}")
            replace_paths.append((tid, t["paths"]))
    for i, t in enumerate(targets):
        for dep in t.get("needs", ()):
            if dep not in seen_ids:
                raise ConfigError(f"mission.target[{i}].needs: unknown target {dep!r}")
    return data


def expand_kits(design: dict[str, Any], kits_dir: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    exts = list(design.get("extension") or [])
    kits: list[str] = []
    if "kit" in design:
        kits.append(design["kit"])
    kits.extend(design.get("kits") or [])
    defaults: dict[str, Any] = {}
    if not kits:
        return exts, defaults
    kdir = KITS_DIR if kits_dir is None else Path(kits_dir)
    expanded: list[dict[str, Any]] = []
    for kname in kits:
        if type(kname) is not str or not KIT_RE.match(kname):
            raise ConfigError(f"design.kit: invalid kit name {kname!r}")
        kfile = kdir / f"{kname}.toml"
        if not kfile.is_file():
            raise ConfigError(f"design.kit: unknown kit {kname!r}")
        kdata = tomllib.loads(kfile.read_text())
        _strict(kdata, {"extension", "proxy_policy", "strict_budget", "limits", "embargo"}, {"extension"}, f"kit.{kname}")
        expanded.extend(kdata["extension"])
        for opt_k in ("proxy_policy", "strict_budget", "limits", "embargo"):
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
    for ex in merged:
        if isinstance(ex, dict) and ex.get("enabled") is False:
            continue
        if isinstance(ex, dict) and "enabled" in ex:
            ex = {k: v for k, v in ex.items() if k != "enabled"}
        final.append(ex)
    return final, defaults


def pick_seat_names(total: int, *, seed: int | None = None) -> list[str]:
    """Return `total` memorable distinct seat names, cycling `<name>-2`, `<name>-3`, ... beyond `len(NAMES)`."""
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


def expand_seats(design: dict[str, Any]) -> list[dict[str, Any]]:
    groups = {g["name"]: g for g in (design.get("group") or [])}
    raw_seats = list(design.get("seat") or [])
    explicit_names = {str(s["name"]).lower() for s in raw_seats if isinstance(s, dict) and s.get("name")}
    need_auto = sum(int(s.get("count", 1)) for s in raw_seats if isinstance(s, dict) and not s.get("name") and isinstance(s.get("count", 1), int) and s.get("count", 1) > 0)
    auto_pool = [n for n in pick_seat_names(need_auto + len(explicit_names) + 8) if n.lower() not in explicit_names]
    auto_iter = iter(auto_pool)
    out: list[dict[str, Any]] = []
    for i, s in enumerate(raw_seats):
        p = f"design.seat[{i}]"
        _strict(s, {"name", "group", "count", "harness", "model", "provider", "role", "actions",
                    "budget", "args", "cmd", "resume", "setup", "private_prompt", "resources"}, set(), p)
        raw_name = s.get("name")
        if raw_name is not None:
            if type(raw_name) is not str or not SEAT_NAME_RE.match(raw_name) or ".." in raw_name:
                raise ConfigError(f"{p}.name: invalid seat name {raw_name!r}")
            if raw_name.lower() in RESERVED_SEAT_NAMES:
                raise ConfigError(f"{p}.name: reserved seat name {raw_name!r} is not allowed")
        count = s.get("count", 1)
        if type(count) is not int or count <= 0:
            raise ConfigError(f"{p}.count: expected positive int")
        grp = s.get("group", "all")
        if groups and grp not in groups:
            raise ConfigError(f"{p}.group: unknown group {grp!r}")
        resources: dict[str, Any] | None = None
        if "resources" in s and s["resources"] is not None:
            try:
                resources = parse_resources(s["resources"])
            except ValueError as exc:
                raise ConfigError(f"{p}.resources: {exc}") from exc
        raw_args = s.get("args")
        if raw_args is None:
            norm_args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            norm_args = dict(raw_args)
        elif isinstance(raw_args, list) and all(type(x) is str for x in raw_args):
            norm_args = {"cli_args": list(raw_args)}
        else:
            raise ConfigError(f"{p}.args: expected table or list[str]")
        branch = groups.get(grp, {}).get("branch", "main" if grp == "all" else grp)
        for idx in range(1, count + 1):
            name = next(auto_iter) if raw_name is None else (f"{raw_name}-{idx}" if count > 1 else raw_name)
            if name.lower() in RESERVED_SEAT_NAMES:
                raise ConfigError(f"{p}.name: reserved seat name {name!r} is not allowed")
            seat_args = {"cli_args": list(norm_args["cli_args"])} if list(norm_args) == ["cli_args"] and isinstance(norm_args["cli_args"], list) else dict(norm_args)
            seat = {"name": name, "group": grp, "branch": branch, "actions": s.get("actions"),
                    "budget": dict(s.get("budget") or {}), "args": seat_args}
            for k in ("harness", "model", "provider", "role", "cmd", "resume", "setup", "private_prompt"):
                if k in s:
                    seat[k] = s[k]
            if resources is not None:
                seat["resources"] = dict(resources)
            out.append(seat)
    return out


def load_design(src: Path | dict[str, Any], kits_dir: Path | None = None) -> dict[str, Any]:
    data = tomllib.loads((src / "design.toml" if src.is_dir() else src).read_text()) if isinstance(src, Path) else dict(src)
    allowed = {"tick", "group", "seat", "budget", "kit", "kits", "extension", "limits",
               "proxy_policy", "proxy_service", "strict_budget", "embargo", "record_deliveries", "seed",
               "sandbox", "hooks_midturn", "prices"}
    _strict(data, allowed, set(), "design")
    if "hooks_midturn" in data and type(data["hooks_midturn"]) is not bool:
        raise ConfigError("design.hooks_midturn: expected bool")
    if "prices" in data and not isinstance(data["prices"], dict):
        raise ConfigError("design.prices: expected table")
    sandbox = load_sandbox(data["sandbox"]) if "sandbox" in data else None
    if "tick" in data:
        _strict(data["tick"], {"driver", "period"}, {"driver"}, "design.tick")
        if data["tick"]["driver"] not in ("wall", "lockstep"):
            raise ConfigError(f"design.tick.driver: invalid driver {data['tick']['driver']!r}")
        if "period" in data["tick"] and (type(data["tick"]["period"]) is not int or data["tick"]["period"] <= 0):
            raise ConfigError("design.tick.period: expected positive int")
    for i, g in enumerate(data.get("group") or []):
        _strict(g, {"name", "branch", "budget"}, {"name"}, f"design.group[{i}]")
    exts, kit_defaults = expand_kits(data, kits_dir)
    for i, ex in enumerate(exts):
        if not isinstance(ex, dict) or "use" not in ex:
            raise ConfigError(f"design.extension[{i}]: missing 'use'")
        use = ex["use"]
        if type(use) is not str or not EXT_SPEC_RE.match(use) or use in RESERVED_EXTS:
            raise ConfigError(f"design.extension[{i}].use: invalid extension spec {use!r}")
    merged_limits = {**(kit_defaults.get("limits") or {}), **(data.get("limits") or {})}
    limits = load_limits(merged_limits)
    merged_policy = {**(kit_defaults.get("proxy_policy") or {}), **(data.get("proxy_policy") or {})}
    proxy_policy = load_proxy_policy(merged_policy)
    proxy_services = load_proxy_services(data.get("proxy_service"))
    seats = expand_seats(data)
    out = dict(data)
    out["extension"] = exts
    out["seats"] = seats
    out["groups"] = list(data.get("group") or [{"name": "all", "branch": "main"}])
    out["limits"] = limits.to_dict()
    out["proxy_policy"] = proxy_policy
    out["proxy_service"] = proxy_services
    if sandbox is not None:
        out["sandbox"] = sandbox
    out["strict_budget"] = bool(data.get("strict_budget", kit_defaults.get("strict_budget", False)))
    out["embargo"] = bool(data.get("embargo", kit_defaults.get("embargo", False)))
    return out


def parse_team_spec(team: str, kit: str = "team", *, seed: int | None = None) -> dict[str, Any]:
    entries: list[tuple[str, str, int]] = []
    for raw in (x.strip() for x in team.split(",") if x.strip()):
        spec, _, cnt_s = raw.partition("=")
        if ":" not in spec:
            raise ConfigError(f"team entry {raw!r}: expected harness:model[=count]")
        harness, model = (p.strip() for p in spec.split(":", 1))
        if not harness or not model:
            raise ConfigError(f"team entry {raw!r}: empty harness or model")
        count = int(cnt_s) if cnt_s else 1
        if count <= 0:
            raise ConfigError(f"team entry {raw!r}: count must be positive")
        entries.append((harness, model, count))
    if not entries:
        raise ConfigError("team spec requires at least one harness:model entry")
    total = sum(count for _, _, count in entries)
    names = iter(pick_seat_names(total, seed=seed))
    seats = [
        {"name": next(names), "group": "all", "harness": harness, "model": model}
        for harness, model, count in entries
        for _ in range(count)
    ]
    kits = [k.strip() for k in str(kit).split(",") if k.strip()] or ["team"]
    kit_field: dict[str, Any] = {"kit": kits[0]} if len(kits) == 1 else {"kits": kits}
    return {"tick": {"driver": "wall", "period": 30}, "group": [{"name": "all", "branch": "main"}], **kit_field, "seat": seats}

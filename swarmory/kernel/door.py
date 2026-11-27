"""Door: domain-separated tokens outside run folder, plugin-verb schema validation, path guards, and closed refusals."""
import hashlib
import hmac
import json
import os
import re
import secrets
import unicodedata
from pathlib import Path

ACT_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
KERNEL_NS = ("sys.", "judge.", "meter.", "op.")
RESERVED_FIELDS = frozenset({"to", "on"})
ALLOWED_MODES = frozenset({"100644", "100755"})
CORE_REFUSALS = frozenset({
    "unknown_verb", "unauthorized_verb", "unknown_kind", "unknown_target", "bad_schema", "not_found",
    "kernel_namespace", "bad_path", "outside_paths", "frozen", "disallowed_mode", "path_collision",
    "too_large", "needs_unmet", "not_pushed", "not_held", "no_checks_left", "budget", "stale_token"})


class Refusal(Exception):
    def __init__(self, kind: str, text: str, status: int = 400):
        super().__init__(text); self.kind, self.text, self.status = kind, text, status


def not_found() -> Refusal:
    return Refusal("not_found", "not found", 404)


def state_dir(run_id: str, base: Path = None) -> Path:
    return (base or Path(os.environ.get("SWARMORY_STATE_DIR") or Path.home() / ".swarmory" / "state")) / run_id


def load_secrets(run_id: str, base: Path = None) -> dict:
    d = state_dir(run_id, base); d.mkdir(parents=True, exist_ok=True); os.chmod(d, 0o750)
    out = {}
    for name, mode in (("secret", 0o600), ("op", 0o600), ("view", 0o600), ("gateway", 0o640)):
        p = d / name
        if not p.exists():
            with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as f:
                f.write(secrets.token_hex(32))
        os.chmod(p, mode); out[name] = p.read_text().strip()
    return out


def make_token(secret: bytes, seat: str, session: int, domain: str) -> str:
    return f"{seat}.{session}.{hmac.new(secret, f'{seat}:{session}:{domain}'.encode(), hashlib.sha256).hexdigest()}"


def verify_seat(secret: bytes, token: str, domain: str, sessions: dict) -> tuple[str, int]:
    parts = token.rsplit(".", 2)
    if len(parts) != 3 or not parts[1].isdigit() or parts[0] not in sessions:
        raise Refusal("stale_token", "invalid token", 403)
    seat, n = parts[0], int(parts[1])
    if not hmac.compare_digest(token, make_token(secret, seat, n, domain)) or n != sessions[seat]:
        raise Refusal("stale_token", "invalid or stale token", 403)
    return seat, n


def _norm_p(x: str) -> str:
    s = x.strip("/")
    while s.startswith("./"):
        s = s[2:]
    return "" if s == "." else s


def in_paths(path: str, prefixes) -> bool:
    p = _norm_p(path)
    return any(q == "" or p == q or p.startswith(q + "/") for q in (_norm_p(x) for x in prefixes))


def check_path(path: str):
    if not path or path.startswith("/") or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path) \
            or any(p.casefold() in ("", ".", "..", ".gitattributes", ".gitmodules") for p in path.split("/")):
        raise Refusal("bad_path", f"disallowed path: {path!r}")


def check_mode(mode: str):
    if mode not in ALLOWED_MODES:
        raise Refusal("disallowed_mode", f"disallowed git mode: {mode}")


def check_collisions(paths: list):
    seen = {}
    for p in paths:
        norm = unicodedata.normalize("NFC", p).casefold()
        if norm in seen and seen[norm] != p:
            raise Refusal("path_collision", f"colliding paths: {seen[norm]} and {p}")
        seen[norm] = p


def parse_field(val, spec: tuple, ctx: dict):
    tag = spec[0]
    if tag == "opt":
        return None if val is None else parse_field(val, spec[1], ctx)
    if tag == "list":
        if type(val) is not list or len(val) > min(spec[2], 32) or spec[1][0] in ("list", "opt"):
            raise Refusal("bad_schema", "invalid list field")
        return [parse_field(x, spec[1], ctx) for x in val]
    if tag == "str" and (type(val) is str and "\x00" not in val and len(val.encode("utf-8")) <= min(spec[1], ctx["max_str_bytes"])):
        return val
    if tag == "int" and type(val) is int and spec[1] <= val <= spec[2]:
        return val
    if tag == "enum" and type(val) is str and val in spec[1]:
        return val
    if tag == "seat" and type(val) is str and val in ctx["seats"]:
        return val
    if tag == "target":
        if type(val) is str and val in ctx["targets"]:
            return val
        raise Refusal("unknown_target", "unknown target")
    raise Refusal("bad_schema", f"invalid {tag} field")


def parse_act(raw: bytes, seat: str, seat_verbs, acts: dict, shown: list, ctx: dict) -> dict:
    if len(raw) > ctx["max_act_bytes"]:
        raise Refusal("too_large", "act payload exceeds max_act_bytes")
    try:
        req = json.loads(raw or b"{}")
    except ValueError:
        raise Refusal("bad_schema", "malformed json") from None
    if type(req) is not dict or set(req) - {"verb", "key", "to", "on", "body"}:
        raise Refusal("bad_schema", "unexpected top-level field")
    verb, key = req.get("verb"), req.get("key")
    if type(key) is not str or not ACT_KEY_RE.match(key) or type(verb) is not str:
        raise Refusal("bad_schema", "invalid act key or verb")
    if verb.startswith(KERNEL_NS):
        raise Refusal("kernel_namespace", f"{verb} is reserved to the kernel", 403)
    if verb not in acts:
        raise Refusal("unknown_verb", f"unknown verb {verb}")
    if seat_verbs is not None and verb not in seat_verbs:
        raise Refusal("unauthorized_verb", f"seat {seat} may not call {verb}", 403)
    to, on, body, schema = req.get("to"), req.get("on"), req.get("body"), acts[verb]
    if to is not None and (type(to) is not str or to not in ctx["audiences"]):
        raise Refusal("bad_schema", "invalid audience")
    if on is not None:
        if type(on) is not int or on < 1 or on > len(shown):
            raise not_found()
        on = shown[on - 1]
    if type(body) is not dict or set(body) & RESERVED_FIELDS or set(body) - set(schema):
        raise Refusal("bad_schema", "unknown or reserved body field")
    parsed = {}
    for fname, fspec in schema.items():
        if fname not in body:
            if fspec[0] == "opt":
                parsed[fname] = None; continue
            raise Refusal("bad_schema", f"missing field {fname}")
        parsed[fname] = parse_field(body[fname], fspec, ctx)
    return {"kind": f"a.{verb}", "key": key, "to": to, "on": on, "group": ctx["groups"][seat], "body": parsed}

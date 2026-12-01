"""Session-fenced HMAC tokens and generic action/schema validation."""
import hashlib, hmac, json, math, re
from typing import Any

ACT_KEY_RE, AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
RESERVED_NS, RESERVED_FIELDS, MAX_LIST_LEN, MAX_META_BYTES = ("sys.", "budget.", "op."), frozenset({"to", "on"}), 256, 2048
valid_agent_name = lambda s: type(s) is str and bool(AGENT_NAME_RE.match(s)) and ".." not in s

class Refusal(Exception):
    def __init__(self, kind: str, text: str, status: int = 400):
        super().__init__(text)
        self.kind, self.text, self.status = kind, text, status

def make_token(secret: bytes, agent: str, session: int, domain: str) -> str:
    return f"{agent}.{session}.{hmac.new(secret, f'{agent}:{session}:{domain}'.encode(), hashlib.sha256).hexdigest()}"

def verify_token(secret: bytes, token: str, domain: str, sessions: dict[str, int]) -> tuple[str, int]:
    parts = token.rsplit(".", 2)
    if len(parts) != 3 or not parts[1].isdigit() or parts[0] not in sessions: raise Refusal("stale_token", "invalid token", 403)
    agent, n = parts[0], int(parts[1])
    if n <= 0 or n != sessions[agent] or not hmac.compare_digest(token, make_token(secret, agent, n, domain)):
        raise Refusal("stale_token", "invalid or stale token", 403)
    return agent, n

def parse_field(val: Any, spec: tuple, agents: set[str], max_str_bytes: int) -> Any:
    tag = spec[0]
    if tag == "opt": return None if val is None else parse_field(val, spec[1], agents, max_str_bytes)
    if tag == "list":
        if type(val) is not list or len(val) > min(spec[2], MAX_LIST_LEN) or spec[1][0] in ("list", "opt"): raise Refusal("bad_schema", "invalid list field")
        return [parse_field(x, spec[1], agents, max_str_bytes) for x in val]
    if tag == "float":
        if type(val) in (int, float) and math.isfinite(val) and spec[1] <= float(val) <= spec[2]: return float(val)
        raise Refusal("bad_schema", "invalid float field")
    if ((tag == "str" and type(val) is str and "\x00" not in val and len(val.encode()) <= min(spec[1], max_str_bytes))
            or (tag == "int" and type(val) is int and spec[1] <= val <= spec[2]) or (tag == "bool" and type(val) is bool)
            or (tag == "enum" and type(val) is str and val in spec[1]) or (tag == "agent" and type(val) is str and val in agents)):
        return val
    raise Refusal("bad_schema", f"invalid {tag} field")

def parse_act(raw: bytes, agent: str, team: str, agent_actions, actions: dict[str, dict[str, tuple]],
              agents: set[str], audiences: set[str], max_act_bytes: int, max_str_bytes: int) -> dict[str, Any]:
    if len(raw) > max_act_bytes: raise Refusal("too_large", "act payload exceeds max_act_bytes")
    try: req = json.loads(raw or b"{}")
    except ValueError: raise Refusal("bad_schema", "malformed json") from None
    if type(req) is not dict or set(req) - {"action", "key", "to", "on", "body", "meta"}: raise Refusal("bad_schema", "unexpected top-level field")
    action, key = req.get("action"), req.get("key")
    if type(key) is not str or not ACT_KEY_RE.match(key) or type(action) is not str: raise Refusal("bad_schema", "invalid act key or action")
    if action.startswith(RESERVED_NS): raise Refusal("reserved_namespace", f"{action} is reserved to core", 403)
    if action not in actions: raise Refusal("unknown_action", f"unknown action {action}")
    if agent_actions is not None and action not in agent_actions: raise Refusal("unauthorized_action", f"agent {agent} may not call {action}", 403)
    to, on, body, meta = req.get("to"), req.get("on"), req.get("body"), req.get("meta")
    if to is not None and (type(to) is not str or to not in audiences): raise Refusal("bad_schema", "invalid audience")
    if on is not None and (type(on) is not int or on < 1): raise Refusal("bad_schema", "invalid on sequence")
    if meta is not None and (type(meta) is not dict or len(json.dumps(meta, separators=(",", ":")).encode()) > MAX_META_BYTES): raise Refusal("bad_schema", "invalid or oversized meta")
    schema = actions[action]
    if type(body) is not dict or set(body) & RESERVED_FIELDS or set(body) - set(schema): raise Refusal("bad_schema", "unknown or reserved body field")
    if miss := [k for k, sp in schema.items() if k not in body and sp[0] != "opt"]: raise Refusal("bad_schema", f"missing field {miss[0]}")
    return {"action": action, "kind": f"a.{action}", "key": key, "to": to, "on": on, "team": team, "meta": meta or {},
            "body": {k: (parse_field(body[k], sp, agents, max_str_bytes) if k in body else None) for k, sp in schema.items()}}

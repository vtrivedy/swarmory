"""Session-fenced HMAC tokens and generic action/schema validation."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from typing import Any

ACT_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
RESERVED_NS = ("sys.", "budget.", "op.")
RESERVED_FIELDS = frozenset({"to", "on"})
MAX_LIST_LEN = 256
MAX_META_BYTES = 2048


def valid_agent_name(name: Any) -> bool:
    """Return True if `name` is a safe, valid agent identifier."""
    return type(name) is str and bool(AGENT_NAME_RE.match(name)) and ".." not in name


class Refusal(Exception):
    """Structured rejection returned when an action, token, or op is disallowed."""

    def __init__(self, kind: str, text: str, status: int = 400):
        super().__init__(text)
        self.kind = kind
        self.text = text
        self.status = status


def make_token(secret: bytes, agent: str, session: int, domain: str) -> str:
    """Mint a session-scoped HMAC-SHA256 bearer token for `(agent, session, domain)`."""
    sig = hmac.new(secret, f"{agent}:{session}:{domain}".encode(), hashlib.sha256).hexdigest()
    return f"{agent}.{session}.{sig}"


def verify_token(secret: bytes, token: str, domain: str, sessions: dict[str, int]) -> tuple[str, int]:
    """Verify a session-scoped token against the current active session table."""
    parts = token.rsplit(".", 2)
    if len(parts) != 3 or not parts[1].isdigit() or parts[0] not in sessions:
        raise Refusal("stale_token", "invalid token", 403)
    agent = parts[0]
    session = int(parts[1])
    if session <= 0 or session != sessions[agent]:
        raise Refusal("stale_token", "invalid or stale token", 403)
    expected = make_token(secret, agent, session, domain)
    if not hmac.compare_digest(token, expected):
        raise Refusal("stale_token", "invalid or stale token", 403)
    return agent, session


def parse_field(val: Any, spec: tuple[Any, ...], agents: set[str], max_str_bytes: int) -> Any:
    """Validate and coerce one action body field against a compact FieldSpec tuple."""
    tag = spec[0]
    if tag == "opt":
        if val is None:
            return None
        return parse_field(val, spec[1], agents, max_str_bytes)

    if tag == "list":
        item_spec, max_items = spec[1], spec[2]
        if type(val) is not list or len(val) > min(max_items, MAX_LIST_LEN) or item_spec[0] in ("list", "opt"):
            raise Refusal("bad_schema", "invalid list field")
        return [parse_field(x, item_spec, agents, max_str_bytes) for x in val]

    if tag == "float":
        lo, hi = spec[1], spec[2]
        if type(val) in (int, float) and math.isfinite(val) and lo <= float(val) <= hi:
            return float(val)
        raise Refusal("bad_schema", "invalid float field")

    if tag == "str":
        max_len = min(spec[1], max_str_bytes)
        if type(val) is str and "\x00" not in val and len(val.encode()) <= max_len:
            return val
        raise Refusal("bad_schema", "invalid str field")

    if tag == "int":
        lo, hi = spec[1], spec[2]
        if type(val) is int and lo <= val <= hi:
            return val
        raise Refusal("bad_schema", "invalid int field")

    if tag == "bool":
        if type(val) is bool:
            return val
        raise Refusal("bad_schema", "invalid bool field")

    if tag == "enum":
        if type(val) is str and val in spec[1]:
            return val
        raise Refusal("bad_schema", "invalid enum field")

    if tag == "agent":
        if type(val) is str and val in agents:
            return val
        raise Refusal("bad_schema", "invalid agent field")

    raise Refusal("bad_schema", f"invalid {tag} field")


def is_json_schema_action(schema: Any) -> bool:
    """Return True when an action schema is a standard JSON Schema object (`type: 'object'`, `properties`)."""
    return isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict)


def parse_json_schema_field(val: Any, prop: dict[str, Any], agents: set[str], max_str_bytes: int) -> Any:
    """Validate one action body field against a standard JSON Schema property dict."""
    if not isinstance(prop, dict):
        raise Refusal("bad_schema", "invalid property schema")
    raw_type = prop.get("type")
    types = [raw_type] if isinstance(raw_type, str) else (list(raw_type) if isinstance(raw_type, list) else None)
    if val is None:
        if types is None or "null" in types:
            return None
        raise Refusal("bad_schema", "field may not be null")

    if "enum" in prop and val not in prop["enum"]:
        raise Refusal("bad_schema", "invalid enum field")

    if types is not None:
        allowed = [t for t in types if t != "null"]
        matched = False
        for t in allowed:
            if t == "string" and type(val) is str:
                matched = True
            elif t == "integer" and type(val) is int:
                matched = True
            elif t == "number" and type(val) in (int, float) and math.isfinite(val):
                matched = True
            elif t == "boolean" and type(val) is bool:
                matched = True
            elif t == "array" and type(val) is list:
                matched = True
            elif t == "object" and type(val) is dict:
                matched = True
        if not matched:
            raise Refusal("bad_schema", f"invalid {'/'.join(allowed) or 'value'} field")

    if type(val) is str:
        if "\x00" in val:
            raise Refusal("bad_schema", "invalid str field")
        max_len = min(int(prop["maxLength"]), max_str_bytes) if "maxLength" in prop else max_str_bytes
        if len(val.encode()) > max_len:
            raise Refusal("bad_schema", "str field exceeds maxLength")
        if "minLength" in prop and len(val) < int(prop["minLength"]):
            raise Refusal("bad_schema", "str field shorter than minLength")
        if prop.get("x-swarmory-agent") and val not in agents:
            raise Refusal("bad_schema", "invalid agent field")
        return val

    if type(val) in (int, float):
        if not math.isfinite(val):
            raise Refusal("bad_schema", "invalid numeric field")
        if "minimum" in prop and float(val) < float(prop["minimum"]):
            raise Refusal("bad_schema", "numeric field below minimum")
        if "maximum" in prop and float(val) > float(prop["maximum"]):
            raise Refusal("bad_schema", "numeric field above maximum")
        return float(val) if (types == ["number"] or (types and "number" in types and "integer" not in types)) else val

    if type(val) is list:
        max_items = min(int(prop["maxItems"]), MAX_LIST_LEN) if "maxItems" in prop else MAX_LIST_LEN
        if len(val) > max_items:
            raise Refusal("bad_schema", "array exceeds maxItems")
        item_schema = prop.get("items")
        if isinstance(item_schema, dict):
            return [parse_json_schema_field(x, item_schema, agents, max_str_bytes) for x in val]
        return list(val)

    if type(val) is dict:
        if len(json.dumps(val, separators=(",", ":")).encode()) > max_str_bytes:
            raise Refusal("bad_schema", "object field exceeds size cap")
        sub_props = prop.get("properties")
        if isinstance(sub_props, dict):
            allow_extra = bool(prop.get("additionalProperties", False))
            if not allow_extra and (set(val) - set(sub_props)):
                raise Refusal("bad_schema", "unknown nested object field")
            req_sub = [k for k in (prop.get("required") or ()) if k not in val]
            if req_sub:
                raise Refusal("bad_schema", f"missing nested field {req_sub[0]}")
            out_obj: dict[str, Any] = {}
            for k, v in val.items():
                out_obj[k] = parse_json_schema_field(v, sub_props[k], agents, max_str_bytes) if k in sub_props else v
            return out_obj
        return dict(val)

    return val


def parse_act(
    raw: bytes,
    team: str,
    actions: dict[str, dict[str, Any]],
    agents: set[str],
    audiences: set[str],
    max_act_bytes: int,
    max_str_bytes: int,
) -> dict[str, Any]:
    """Parse and schema-validate a raw JSON `/act` request body from an agent."""
    if len(raw) > max_act_bytes:
        raise Refusal("too_large", "act payload exceeds max_act_bytes")

    try:
        req = json.loads(raw or b"{}")
    except ValueError:
        raise Refusal("bad_schema", "malformed json") from None

    allowed_top = {"action", "key", "to", "on", "body", "meta"}
    if type(req) is not dict or set(req) - allowed_top:
        raise Refusal("bad_schema", "unexpected top-level field")

    action = req.get("action")
    key = req.get("key")
    if type(key) is not str or not ACT_KEY_RE.match(key) or type(action) is not str:
        raise Refusal("bad_schema", "invalid act key or action")
    if action.startswith(RESERVED_NS):
        raise Refusal("reserved_namespace", f"{action} is reserved to core", 403)
    if action not in actions:
        raise Refusal("unknown_action", f"unknown action {action}")

    to = req.get("to")
    on = req.get("on")
    body = req.get("body")
    meta = req.get("meta")

    if to is not None and (type(to) is not str or to not in audiences):
        raise Refusal("bad_schema", "invalid audience")
    if on is not None and (type(on) is not int or on < 1):
        raise Refusal("bad_schema", "invalid on sequence")
    if meta is not None:
        if type(meta) is not dict or len(json.dumps(meta, separators=(",", ":")).encode()) > MAX_META_BYTES:
            raise Refusal("bad_schema", "invalid or oversized meta")
        if "result" in meta:
            raise Refusal("bad_schema", "meta.result is reserved for the coordinator")

    schema = actions[action]
    if is_json_schema_action(schema):
        props = schema["properties"]
        allow_extra = bool(schema.get("additionalProperties", False))
        if type(body) is not dict or (set(body) & RESERVED_FIELDS) or (not allow_extra and (set(body) - set(props))):
            raise Refusal("bad_schema", "unknown or reserved body field")
        missing = [k for k in (schema.get("required") or ()) if k not in body]
        if missing:
            raise Refusal("bad_schema", f"missing field {missing[0]}")
        parsed_body: dict[str, Any] = {}
        for k, prop in props.items():
            if k in body:
                parsed_body[k] = parse_json_schema_field(body[k], prop, agents, max_str_bytes)
            elif isinstance(prop, dict) and "default" in prop:
                parsed_body[k] = prop["default"]
        if allow_extra:
            for k, v in body.items():
                if k not in props:
                    parsed_body[k] = v
    else:
        if type(body) is not dict or (set(body) & RESERVED_FIELDS) or (set(body) - set(schema)):
            raise Refusal("bad_schema", "unknown or reserved body field")

        missing = [k for k, sp in schema.items() if k not in body and sp[0] != "opt"]
        if missing:
            raise Refusal("bad_schema", f"missing field {missing[0]}")

        parsed_body = {
            k: (parse_field(body[k], sp, agents, max_str_bytes) if k in body else None)
            for k, sp in schema.items()
        }
    return {
        "action": action,
        "kind": f"a.{action}",
        "key": key,
        "to": to,
        "on": on,
        "team": team,
        "meta": meta or {},
        "body": parsed_body,
    }

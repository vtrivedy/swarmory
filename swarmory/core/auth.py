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


def resolve_team(to: Any, teams: dict[str, set[str]]) -> str:
    """Return the one team an act lands in. `teams` maps the caller's teams, home first, to their members."""
    if to is None or to == "all":
        if len(teams) > 1:
            raise Refusal("which_team", f"you are in several teams, set `to` to one of {', '.join(teams)}")
        return next(iter(teams))
    if type(to) is str:
        shared = [to] if to in teams else [team for team, members in teams.items() if to in members]
        if len(shared) == 1:
            return shared[0]
        if shared:
            raise Refusal("which_team", f"you share several teams with {to}, set `to` to one of {', '.join(shared)}")
    raise Refusal("bad_schema", f"invalid audience, `to` takes one of your teams ({', '.join(teams)}) or an agent in one")


def parse_act(
    raw: bytes,
    teams: dict[str, set[str]],
    actions: dict[str, dict[str, tuple[Any, ...]]],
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

    team = resolve_team(to, teams)
    if on is not None and (type(on) is not int or on < 1):
        raise Refusal("bad_schema", "invalid on sequence")
    if meta is not None:
        if type(meta) is not dict or len(json.dumps(meta, separators=(",", ":")).encode()) > MAX_META_BYTES:
            raise Refusal("bad_schema", "invalid or oversized meta")
        if "result" in meta:
            raise Refusal("bad_schema", "meta.result is reserved for the coordinator")

    schema = actions[action]
    if type(body) is not dict or (set(body) & RESERVED_FIELDS) or (set(body) - set(schema)):
        raise Refusal("bad_schema", "unknown or reserved body field")

    missing = [k for k, sp in schema.items() if k not in body and sp[0] != "opt"]
    if missing:
        raise Refusal("bad_schema", f"missing field {missing[0]}")

    parsed_body = {
        k: (parse_field(body[k], sp, teams[team], max_str_bytes) if k in body else None)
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

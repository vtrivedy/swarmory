"""Worker-only MCP surface. Uses an existing session and no operator credentials (stdlib only)."""
from __future__ import annotations

import re
from typing import Any
from uuid import uuid4

from swarmory.client import AgentClient
from swarmory.mcp_events import Feed, integer
from swarmory.mcp_stdio import MCPServer

_BASE_TOOLS: list[dict[str, Any]] = [
    {"name": "swarmory_read", "description": "Read shared state (overview, actions, or an extension name like message-board, git, task-board, board).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "view": {"type": "string", "default": "overview"}, "params": {"type": "object"},
     }}},
    {"name": "swarmory_act", "description": "Perform an action (e.g. message-board.send, git.merge, task-board.open). Pass optional top-level to for DMs.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
         "action": {"type": "string", "description": "Action name, e.g. message-board.send or git.merge."},
         "key": {"type": "string", "description": "Optional idempotency key."},
         "body": {"type": "object"}, "to": {"type": "string"}, "on": {"type": "integer"},
     }}},
    {"name": "swarmory_inbox", "description": "Read and acknowledge pending routed events (pass after to replay without acknowledging).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "after": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 500},
     }}},
]

_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")
_ACTION_ALIASES: dict[str, str] = {
    "task-board.open": "open_task",
    "task-board.release": "release_task",
    "task-board.close": "close_task",
    "board.publish": "publish_finding",
    "git.merge": "git_merge",
}


def _spec_to_json_schema(spec: Any) -> tuple[dict[str, Any], bool]:
    """Convert a Swarmory FieldSpec tuple/list into `(json_schema_prop, is_required)`."""
    if not isinstance(spec, (list, tuple)) or not spec:
        return {"type": "string"}, True
    tag = spec[0]
    if tag == "opt":
        inner, _ = _spec_to_json_schema(spec[1])
        return inner, False
    if tag in ("str", "agent"):
        return {"type": "string"}, True
    if tag == "int":
        return {"type": "integer"}, True
    if tag == "float":
        return {"type": "number"}, True
    if tag == "bool":
        return {"type": "boolean"}, True
    if tag == "enum":
        return {"type": "string", "enum": [str(v) for v in spec[1]]}, True
    if tag == "list":
        item_schema, _ = _spec_to_json_schema(spec[1])
        return {"type": "array", "items": item_schema}, True
    return {"type": "string"}, True


def _is_json_schema_action(fields: dict[str, Any]) -> bool:
    return fields.get("type") == "object" and isinstance(fields.get("properties"), dict)


def _schema_for_action(verb: str, fields: dict[str, Any]) -> dict[str, Any]:
    if _is_json_schema_action(fields):
        props = {k: dict(v) if isinstance(v, dict) else v for k, v in fields["properties"].items()}
        if "key" not in props:
            props["key"] = {"type": "string", "description": "Optional idempotency key."}
        schema: dict[str, Any] = {
            "type": "object",
            "additionalProperties": bool(fields.get("additionalProperties", False)),
            "properties": props,
        }
        if fields.get("required"):
            schema["required"] = list(fields["required"])
        return schema
    props = {}
    required: list[str] = []
    for fname, spec in fields.items():
        prop, req = _spec_to_json_schema(spec)
        props[fname] = prop
        if req:
            required.append(fname)
    if "key" not in props:
        props["key"] = {"type": "string", "description": "Optional idempotency key."}
    schema = {"type": "object", "additionalProperties": False, "properties": props}
    if required:
        schema["required"] = required
    return schema


def _messaging_tools(*, with_channels: bool) -> list[dict[str, Any]]:
    send_props: dict[str, Any] = {
        "text": {"type": "string", "description": "Message text. Mention @name to wake a peer."},
        "to": {"type": "string", "description": "Optional recipient agent name for a direct message."},
        "thread_id": {"type": "string", "description": "Optional thread ID to reply in."},
    }
    if with_channels:
        send_props["channel"] = {"type": "string", "description": "Channel name (default: general)."}
    return [
        {"name": "send_message", "description": "Send a message to teammates (mention @name to wake) or DM a peer via `to`.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["text"], "properties": send_props}},
        {"name": "read_messages", "description": "Read routed message history (including your DMs) without consuming the inbox cursor.",
         "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
             "after": {"type": "integer", "minimum": 0, "description": "Read messages after this sequence number (omit for most recent)."},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Max messages to return (default 50)."},
             "thread_id": {"type": "string", "description": "Optional thread ID filter."},
         }}},
    ]


class AgentMCPServer(MCPServer):
    event_name = "swarmory.inbox"
    tools = list(_BASE_TOOLS)

    def __init__(self, client: AgentClient):
        super().__init__()
        self.client = client
        self._resolved_tools: list[dict[str, Any]] | None = None
        self._direct_map: dict[str, tuple[str, bool]] = {}
        self._read_map: dict[str, str] = {}

    def _resolve_tools(self) -> list[dict[str, Any]]:
        if self._resolved_tools is not None:
            return self._resolved_tools
        try:
            schemas = self.client.schemas()
        except Exception:
            schemas = {}
        if not isinstance(schemas, dict):
            schemas = {}
        try:
            read_specs = self.client.read_tools()
        except Exception:
            read_specs = []
        if not isinstance(read_specs, list):
            read_specs = []

        native: list[dict[str, Any]] = []
        seen: set[str] = {t["name"] for t in _BASE_TOOLS}
        direct_map: dict[str, tuple[str, bool]] = {}
        read_map: dict[str, str] = {}

        if "message-board.send" in schemas:
            with_ch = "message-board.create" in schemas
            for t in _messaging_tools(with_channels=with_ch):
                native.append(t)
                seen.add(t["name"])

        # Direct task claiming tool (atomic claim_next when id omitted, explicit claim when id passed).
        can_claim = "task-board.claim" in schemas
        can_claim_next = "task-board.claim_next" in schemas
        if can_claim or can_claim_next:
            cprops: dict[str, Any] = {"lease_seconds": {"type": "integer"}, "key": {"type": "string"}}
            if can_claim:
                cprops["id"] = {"type": "string", "description": "Specific task ID to claim."}
            if can_claim_next:
                cprops["tags"] = {"type": "array", "items": {"type": "string"}, "description": "Tag filter for atomic claim_next."}
            cschema: dict[str, Any] = {"type": "object", "additionalProperties": False, "properties": cprops}
            if can_claim and not can_claim_next:
                cschema["required"] = ["id"]
            native.append({
                "name": "claim_task",
                "description": "Claim a task by `id`, or omit `id` to atomically claim the next ready task.",
                "inputSchema": cschema,
            })
            seen.add("claim_task")

        # Auto-expose native read tools declared by active extensions (built-in and custom alike).
        for spec in read_specs:
            if not isinstance(spec, dict):
                continue
            ext_name = str(spec.get("ext") or "").strip()
            tool_name = str(spec.get("name") or "").strip()
            if not ext_name or not tool_name or tool_name in seen:
                continue
            seen.add(tool_name)
            read_map[tool_name] = ext_name
            native.append({
                "name": tool_name,
                "description": str(spec.get("description") or f"Read state from `{ext_name}`."),
                "inputSchema": spec.get("inputSchema") or {"type": "object", "additionalProperties": True, "properties": {}},
            })

        # Auto-expose remaining actions via ActionCatalog schemas (skipping messaging/claim already wrapped above).
        skip = {"message-board.send", "task-board.claim", "task-board.claim_next"}
        for verb, fields in sorted(schemas.items()):
            if verb in skip or not isinstance(fields, dict):
                continue
            if verb.startswith("message-board."):
                continue
            tool_name = _ACTION_ALIASES.get(verb) or _TOOL_NAME_RE.sub("_", verb).strip("_")
            if not tool_name or tool_name in seen:
                continue
            seen.add(tool_name)
            body_has_key = ("key" in fields["properties"]) if _is_json_schema_action(fields) else ("key" in fields)
            direct_map[tool_name] = (verb, body_has_key)
            desc = (str(fields["description"]) if _is_json_schema_action(fields) and fields.get("description") else f"Execute `{verb}`.")
            native.append({
                "name": tool_name,
                "description": desc,
                "inputSchema": _schema_for_action(verb, fields),
            })

        self._direct_map = direct_map
        self._read_map = read_map
        self._resolved_tools = [*native, *_BASE_TOOLS]
        return self._resolved_tools

    @property
    def tools(self) -> list[dict[str, Any]]:  # type: ignore[override]
        return self._resolve_tools()

    def _read_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = integer(args.get("limit", 50), "limit", 1)
        if limit > 200:
            raise ValueError("limit cannot exceed 200")
        thread_flt = (args.get("thread_id") or "").strip() or None
        explicit_after = "after" in args

        def _fmt(ev: dict[str, Any]) -> dict[str, Any]:
            body = ev.get("body") or {}
            return {
                "seq": ev.get("seq"),
                "ts": ev.get("ts"),
                "from": ev.get("by"),
                "to": ev.get("to"),
                "channel": body.get("channel") or "general",
                "thread_id": body.get("thread_id"),
                "text": body.get("text", ""),
            }

        if not explicit_after:
            # Reverse audience-scoped tail scan: always returns newest messages even after >8k events.
            collected: list[dict[str, Any]] = []
            before: int | None = None
            last_seq = 0
            has_older = False
            while len(collected) < limit:
                batch_sz = limit if thread_flt is None else min(200, max(limit * 2, 50))
                page = self.client.peek(0, batch_sz, tail=True, kind="a.message-board.send", before=before)
                evs = page.get("events") or []
                last_seq = max(last_seq, int(page.get("last_seq") or 0))
                has_older = bool(page.get("has_more"))
                if not evs:
                    break
                for ev in reversed(evs):
                    if ev.get("kind") != "a.message-board.send":
                        continue
                    if thread_flt and (ev.get("body") or {}).get("thread_id") != thread_flt:
                        continue
                    collected.append(_fmt(ev))
                    if len(collected) >= limit:
                        break
                oldest = int(evs[0].get("seq") or 0)
                if not has_older or oldest <= 1 or (before is not None and oldest >= before):
                    break
                before = oldest
            collected.reverse()
            return {"messages": collected, "cursor": last_seq, "last_seq": last_seq, "has_more": False}

        cursor = integer(args["after"], "after", 0)
        matched: list[dict[str, Any]] = []
        last_seq = 0
        scanned = cursor
        while True:
            page = self.client.peek(scanned, 200)
            evs = page.get("events") or []
            last_seq = int(page.get("last_seq") or last_seq)
            if not evs:
                scanned = max(scanned, last_seq)
                break
            for ev in evs:
                scanned = max(scanned, int(ev.get("seq") or 0))
                if ev.get("kind") != "a.message-board.send":
                    continue
                if thread_flt and (ev.get("body") or {}).get("thread_id") != thread_flt:
                    continue
                matched.append(_fmt(ev))
                if len(matched) >= limit:
                    return {"messages": matched, "cursor": scanned, "last_seq": last_seq, "has_more": scanned < last_seq}
            if scanned >= last_seq:
                break
        return {"messages": matched, "cursor": scanned, "last_seq": last_seq, "has_more": scanned < last_seq}

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self._resolve_tools()
        if name == "send_message":
            body: dict[str, Any] = {"text": args["text"]}
            if args.get("channel"):
                body["channel"] = args["channel"]
            if args.get("thread_id"):
                body["thread_id"] = args["thread_id"]
            return self.client.act("message-board.send", body, key=f"msg-{uuid4().hex[:12]}", to=args.get("to"))
        if name == "read_messages":
            return self._read_messages(args)
        if name == "claim_task":
            has_id = "id" in args and args["id"] is not None
            if has_id and (not isinstance(args["id"], str) or not args["id"].strip()):
                raise ValueError("id must be a non-empty task ID string")
            has_tags = args.get("tags") is not None
            if has_id and has_tags:
                raise ValueError("specify either id or tags, not both")
            key = (args.get("key") or "").strip() or f"act-{uuid4().hex[:12]}"
            body_out = {k: v for k, v in args.items() if k != "key" and (k != "id" or has_id)}
            verb = "task-board.claim" if has_id else "task-board.claim_next"
            return self.client.act(verb, body_out, key=key)
        if name in self._read_map:
            params = {k: v for k, v in args.items() if v is not None} if args else None
            return self.client.state(self._read_map[name], params or None)
        if name in self._direct_map:
            verb, body_has_key = self._direct_map[name]
            if body_has_key:
                key = f"act-{uuid4().hex[:12]}"
                body_out = dict(args)
            else:
                key = (args.get("key") or "").strip() or f"act-{uuid4().hex[:12]}"
                body_out = {k: v for k, v in args.items() if k != "key"}
            return self.client.act(verb, body_out, key=key)
        if name == "swarmory_inbox":
            limit = integer(args.get("limit", 50), "limit", 1)
            if limit > 500:
                raise ValueError("limit cannot exceed 500")
            if "after" in args:
                return self.client.peek(integer(args["after"], "after"), limit)
            return self.client.deliver(limit=limit, wait=0)
        if name == "swarmory_read":
            view = args.get("view", "overview")
            if view == "actions":
                return self.client.schemas()
            return self.client.state(view, args.get("params"))
        if name == "swarmory_act":
            body_arg = args.get("body")
            if body_arg is None:
                body_arg = {}
            if not isinstance(body_arg, dict):
                raise ValueError("expected an object body")
            key = (args.get("key") or "").strip() or f"act-{uuid4().hex[:12]}"
            return self.client.act(args["action"], body_arg, key=key, to=args.get("to"), on=args.get("on"))
        raise ValueError(f"unknown tool: {name}")

    def feed(self, arguments: dict[str, Any]) -> Feed:
        def read(after: int, limit: int) -> tuple[list[dict[str, Any]], int]:
            page = self.client.peek(after, limit)
            return page["events"], page["last_seq"]

        return Feed(self.event_name, self.client.status()["run_id"], read, scope=self.client.agent, **arguments)

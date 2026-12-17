"""Worker-only MCP surface. Uses an existing session and no operator credentials."""
from __future__ import annotations

from typing import Any
from uuid import uuid4

from swarmory.client import AgentClient
from swarmory.mcp_events import Feed, integer
from swarmory.mcp_stdio import MCPServer

_BASE_TOOLS: list[dict[str, Any]] = [
    {"name": "swarmory_read", "description": "Read shared state (default overview, actions, or an extension name like message-board, git, or task-board).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "view": {"type": "string", "default": "overview"}, "params": {"type": "object"},
     }}},
    {"name": "swarmory_act", "description": "Perform an action (e.g. message-board.send, git.merge, task-board.open). Pass optional top-level to for DMs.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
         "action": {"type": "string", "description": "Action name, e.g. message-board.send or git.merge."},
         "key": {"type": "string", "description": "Optional idempotency key."},
         "body": {"type": "object"}, "to": {"type": "string"}, "on": {"type": "integer"},
     }}},
    {"name": "swarmory_inbox", "description": "Read and acknowledge pending messages/events (pass after to replay without acknowledging).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "after": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 500},
     }}},
]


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
        {"name": "read_messages", "description": "Read and acknowledge pending incoming messages (pass after to replay without acknowledging).",
         "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
             "after": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 500},
         }}},
    ]


class AgentMCPServer(MCPServer):
    event_name = "swarmory.inbox"
    tools = list(_BASE_TOOLS)

    def __init__(self, client: AgentClient):
        super().__init__()
        self.client = client
        self._resolved_tools: list[dict[str, Any]] | None = None

    @property
    def tools(self) -> list[dict[str, Any]]:  # type: ignore[override]
        if self._resolved_tools is None:
            resolved = list(_BASE_TOOLS)
            try:
                schemas = self.client.schemas()
            except Exception:
                schemas = {}
            if isinstance(schemas, dict) and "message-board.send" in schemas:
                with_ch = "message-board.create" in schemas
                resolved = [*_messaging_tools(with_channels=with_ch), *resolved]
            self._resolved_tools = resolved
        return self._resolved_tools

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "send_message":
            body: dict[str, Any] = {"text": args["text"]}
            if args.get("channel"):
                body["channel"] = args["channel"]
            if args.get("thread_id"):
                body["thread_id"] = args["thread_id"]
            return self.client.act("message-board.send", body, key=f"msg-{uuid4().hex[:12]}", to=args.get("to"))
        if name in ("read_messages", "swarmory_inbox"):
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

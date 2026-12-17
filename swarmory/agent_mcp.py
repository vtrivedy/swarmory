"""Worker-only MCP surface. Uses an existing session and no operator credentials."""
from __future__ import annotations

from typing import Any
from uuid import uuid4

from swarmory.client import AgentClient
from swarmory.mcp_events import Feed, integer
from swarmory.mcp_stdio import MCPServer


class AgentMCPServer(MCPServer):
    event_name = "swarmory.inbox"
    tools = [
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

    def __init__(self, client: AgentClient):
        super().__init__()
        self.client = client

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "swarmory_read":
            view = args.get("view", "overview")
            if view == "actions":
                return self.client.schemas()
            return self.client.state(view, args.get("params"))
        if name == "swarmory_act":
            body = args.get("body")
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise ValueError("expected an object body")
            key = (args.get("key") or "").strip() or f"act-{uuid4().hex[:12]}"
            return self.client.act(args["action"], body, key=key, to=args.get("to"), on=args.get("on"))
        if name == "swarmory_inbox":
            limit = integer(args.get("limit", 50), "limit", 1)
            if limit > 500:
                raise ValueError("limit cannot exceed 500")
            if "after" in args:
                return self.client.peek(integer(args["after"], "after"), limit)
            return self.client.deliver(limit=limit, wait=0)
        raise ValueError(f"unknown tool: {name}")

    def feed(self, arguments: dict[str, Any]) -> Feed:
        def read(after: int, limit: int) -> tuple[list[dict[str, Any]], int]:
            page = self.client.peek(after, limit)
            return page["events"], page["last_seq"]

        return Feed(self.event_name, self.client.status()["run_id"], read, scope=self.client.agent, **arguments)

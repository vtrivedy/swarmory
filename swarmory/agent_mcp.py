"""Worker-only MCP surface. Uses an existing session and no operator credentials."""
from __future__ import annotations

from typing import Any

from swarmory.client import AgentClient
from swarmory.mcp_events import Feed, integer
from swarmory.mcp_stdio import MCPServer


class AgentMCPServer(MCPServer):
    event_name = "swarmory.inbox"
    tools = [
        {"name": "swarmory_read", "description": "Read team state. Start with overview. Use actions for available verbs and body fields, or a view like message-board, task-board, review or git.",
         "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
             "view": {"type": "string", "default": "overview"},
             "params": {"type": "object", "description": "View options. {\"team\": \"<team>\"} reads another team you belong to."},
         }}},
        {"name": "swarmory_act", "description": "Submit one action. Reuse key only for the exact same request. Read result for IDs and leases. For asynchronous work, match follow-up events by on == seq.",
         "inputSchema": {"type": "object", "additionalProperties": False, "required": ["action", "key"], "properties": {
             "action": {"type": "string", "description": "Action name, e.g. task-board.claim_next or message-board.send."},
             "key": {"type": "string", "description": "Unique, stable retry key."},
             "body": {"type": "object"}, "on": {"type": "integer"},
             "to": {"type": "string", "description": "The team this lands in. Required if you are in several."},
         }}},
        {"name": "swarmory_inbox", "description": "Read and acknowledge pending messages and action results. Use after to replay from a sequence without marking them read.",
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
            if not args.get("key") or not isinstance(args.get("body", {}), dict):
                raise ValueError("expected a stable key and an object body")
            return self.client.act(args["action"], args.get("body"), key=args["key"], to=args.get("to"), on=args.get("on"))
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

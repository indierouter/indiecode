#!/usr/bin/env python3
"""Minimal stdio MCP server for testing my-harness's MCP client."""
import json
import sys

def respond(id_, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": id_, "result": result}) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        continue
    method = msg.get("method")
    id_ = msg.get("id")
    if method == "initialize":
        respond(id_, {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "test-mcp", "version": "1.0"}})
    elif method == "notifications/initialized":
        pass
    elif method == "tools/list":
        respond(id_, {"tools": [{
            "name": "add",
            "description": "Add two numbers",
            "inputSchema": {"type": "object", "properties": {
                "a": {"type": "number"}, "b": {"type": "number"}},
                "required": ["a", "b"]}}]})
    elif method == "tools/call":
        params = msg.get("params", {})
        name = params.get("name")
        args = params.get("arguments", {})
        if name == "add":
            total = args.get("a", 0) + args.get("b", 0)
            respond(id_, {"content": [{"type": "text", "text": str(total)}]})
        else:
            respond(id_, {"content": [{"type": "text", "text": f"unknown tool {name}"}],
                          "isError": True})
    elif id_ is not None:
        respond(id_, {})

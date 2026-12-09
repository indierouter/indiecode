"""Test plugin: adds a echo tool and some context."""

def register(registry):
    def echo_tool(message: str) -> str:
        return f"echo: {message}"
    registry.add_tool("echo", "Echo a message back (test plugin).",
                      {"type": "object", "properties": {"message": {"type": "string"}},
                       "required": ["message"]}, echo_tool)
    registry.add_context("Plugin context: the echo tool is available for testing.")

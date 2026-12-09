"""Per-tool execution context shared by tools, agents, and MCP."""
import contextvars

_TOOL_CONTEXT = contextvars.ContextVar("harness_tool_context", default={})
_NON_SECRET_PLACEHOLDERS = frozenset({"ollama", "lm-studio", "none", "local", "dummy"})

def _tool_context() -> dict:
    return _TOOL_CONTEXT.get()

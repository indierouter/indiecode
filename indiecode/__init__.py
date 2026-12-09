"""Public package facade for indiecode.

Mutable runtime state lives in `STATE` (`indiecode.state`). Functions and
classes live in their owning submodules and are resolved live via standard
PEP 562 module `__getattr__` — no `ModuleType` subclass or `_CONFIG` shims.
"""
from . import (
    codemode,
    commands,
    core,
    execution_context,
    mcp,
    permissions,
    providers,
    sessions,
    state,
    subagents,
)
from .core import main
from .state import STATE, __version__
from .tools import common as tools_common
from .tools import file_ops
from .tui import controller as tui_controller
from .tui import rendering as tui_rendering

_EXPORT_MODULES = (
    core,
    commands,
    providers,
    sessions,
    permissions,
    codemode,
    subagents,
    mcp,
    file_ops,
    tools_common,
    execution_context,
    tui_controller,
    tui_rendering,
    state,
)


def __getattr__(name: str):
    if hasattr(STATE, name):
        return getattr(STATE, name)
    for mod in _EXPORT_MODULES:
        if name in mod.__dict__:
            return mod.__dict__[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

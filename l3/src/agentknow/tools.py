"""The registry with every module's tools in it."""

from agentknow.app.registry import ToolRegistry
from agentknow.config import ServerConfig
from agentknow.modules import generic, memory, sources, state
from agentknow.modules.code import edit as code_edit
from agentknow.modules.code import tools as code_tools
from agentknow.modules.db import tools as db_tools


def build_registry(config: ServerConfig) -> ToolRegistry:
    """The knowledge modules register their tools here."""
    registry = ToolRegistry()
    generic.register(registry)
    state.register(registry)
    memory.register(registry)
    sources.register(registry)
    code_tools.register(registry)
    code_edit.register(registry)
    db_tools.register(registry)
    return registry

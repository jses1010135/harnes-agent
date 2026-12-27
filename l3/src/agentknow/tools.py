"""The registry with every module's tools in it."""

from agentknow.app.registry import ToolRegistry
from agentknow.config import ServerConfig
from agentknow.modules import generic, memory, sources, state


def build_registry(config: ServerConfig) -> ToolRegistry:
    """The knowledge modules register their tools here."""
    registry = ToolRegistry()
    generic.register(registry)
    state.register(registry)
    memory.register(registry)
    sources.register(registry)
    return registry

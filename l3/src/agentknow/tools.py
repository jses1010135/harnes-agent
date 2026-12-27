"""The registry with every module's tools in it."""

from agentknow.app.registry import ToolRegistry
from agentknow.config import ServerConfig


def build_registry(config: ServerConfig) -> ToolRegistry:
    """The knowledge modules register their tools here."""
    return ToolRegistry()

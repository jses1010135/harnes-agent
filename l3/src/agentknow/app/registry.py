"""The tools there are, and which endpoint shows which."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from agentknow.app.pipeline import Ctx

PROFILES = frozenset({"agent", "state", "admin_only"})
# Endpoint -> the profile whose tools it shows; None shows every tool.
_ENDPOINTS = {"mcp": "agent", "state-mcp": "state", "admin-mcp": None}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: type[BaseModel]
    handler: "Callable[[Ctx, BaseModel], Awaitable[dict]]"
    profiles: frozenset[str]
    module: str


class ToolRegistry:
    def __init__(self):
        self._specs: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"tool registered twice: {spec.name}")
        unknown = spec.profiles - PROFILES
        if unknown:
            raise ValueError(f"{spec.name}: unknown profiles: {', '.join(sorted(unknown))}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def for_endpoint(self, endpoint: Literal["mcp", "state-mcp", "admin-mcp"]) -> list[ToolSpec]:
        """The endpoint's tools, in the order they were registered."""
        if endpoint not in _ENDPOINTS:
            raise ValueError(f"unknown endpoint: {endpoint}")
        profile = _ENDPOINTS[endpoint]
        return [s for s in self._specs.values() if profile is None or profile in s.profiles]

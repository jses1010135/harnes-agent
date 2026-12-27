"""The graphs a user can choose by name, with arguments."""

from collections.abc import Callable

from langgraph.graph import StateGraph
from pydantic import BaseModel

from agentloop.loop.deps import LoopDeps
from agentloop.loop.registry import LoopSpec
from agentloop.loop.state import further_input

PREFIX = "graph:"

_graphs: dict[str, LoopSpec] = {}


def register_graph(
    name: str, builder: Callable[[LoopDeps, BaseModel], StateGraph],
    args_model: type[BaseModel], description: str, *, further: Callable = further_input,
) -> None:
    """Add a graph to those every default_registry() has. further: as in LoopSpec.

    The builder leaves arguments without a default to its nodes: a thread is also read through
    a graph built without them, when those stored no longer validate."""
    if not name.startswith(PREFIX):
        raise ValueError(f"a graph's name starts with {PREFIX}: {name!r}")
    if name in _graphs:
        raise ValueError(f"a graph is registered as {name!r} already")
    _graphs[name] = LoopSpec(name, "graph", builder, args_model, description, further)


def registered_graphs() -> list[LoopSpec]:
    return list(_graphs.values())

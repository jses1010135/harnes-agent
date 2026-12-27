"""The loops and graphs a run can use (/loops)."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from agentloop.loop.state import further_input

Kind = Literal["loop", "graph"]


@dataclass(frozen=True)
class LoopSpec:
    name: str
    kind: Kind
    builder: Callable  # (deps) -> StateGraph, or (deps, args) with an args_model
    args_model: type[BaseModel] | None
    description: str
    # (a thread's state, the user's further texts, ids of calls perhaps run) -> the input the
    # thread goes on with, from the graph's start
    further: Callable = further_input


class LoopRegistry:
    def __init__(self):
        self._specs: dict[str, LoopSpec] = {}

    def register(
        self, name: str, kind: Kind, builder: Callable,
        args_model: type[BaseModel] | None = None, description: str = "",
        further: Callable = further_input,
    ) -> None:
        self.add(LoopSpec(name, kind, builder, args_model, description, further))

    def add(self, spec: LoopSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"a loop is registered as {spec.name!r} already")
        self._specs[spec.name] = spec

    def get(self, name: str) -> LoopSpec | None:
        return self._specs.get(name)

    def describe(self) -> list[dict]:
        described = []
        for spec in self._specs.values():
            entry = {"name": spec.name, "kind": spec.kind, "description": spec.description}
            if spec.args_model is not None:
                entry["args_schema"] = spec.args_model.model_json_schema()
                entry["args_defaults"] = {
                    name: field.default for name, field in spec.args_model.model_fields.items()
                    if not field.is_required()}
            described.append(entry)
        return described


def default_registry() -> LoopRegistry:
    import agentloop.loop.graphs  # noqa: F401 (registers the built-in ones)
    from agentloop.loop.graphs.registry import registered_graphs
    from agentloop.loop.plan_execute import build_plan_execute, further_plan_input
    from agentloop.loop.react import build_react

    registry = LoopRegistry()
    registry.register("react", "loop", build_react,
                      description="ReAct：思考、呼叫工具、看結果，直到完成")
    registry.register("plan_execute", "loop", build_plan_execute, further=further_plan_input,
                      description="先列出計畫，逐步執行，每一步之後重新檢視計畫；適合多步驟的工作")
    for spec in registered_graphs():
        registry.add(spec)
    return registry

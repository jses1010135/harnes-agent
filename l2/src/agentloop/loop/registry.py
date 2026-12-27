"""The loops and graphs a run can use (/loops)."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

Kind = Literal["loop", "graph"]


@dataclass(frozen=True)
class LoopSpec:
    name: str
    kind: Kind
    builder: Callable  # (deps) -> StateGraph, or (deps, args) with an args_model
    args_model: type[BaseModel] | None
    description: str


class LoopRegistry:
    def __init__(self):
        self._specs: dict[str, LoopSpec] = {}

    def register(
        self, name: str, kind: Kind, builder: Callable,
        args_model: type[BaseModel] | None = None, description: str = "",
    ) -> None:
        if name in self._specs:
            raise ValueError(f"a loop is registered as {name!r} already")
        self._specs[name] = LoopSpec(name, kind, builder, args_model, description)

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
    from agentloop.loop.react import build_react

    registry = LoopRegistry()
    registry.register("react", "loop", build_react,
                      description="ReAct：思考、呼叫工具、看結果，直到完成")
    return registry

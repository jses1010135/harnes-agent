"""Marks StorageManager methods as public, with their kind (spec 3.3), and dispatches to them."""

import inspect
import types
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar, Union, get_args, get_origin

from pydantic import TypeAdapter

from ctxstore.errors import StorageInvalidArgument, StorageNotFoundError
from ctxstore_client.methods import Kind

_F = TypeVar("_F", bound=Callable)


@dataclass(frozen=True)
class MethodSpec:
    name: str
    kind: Kind
    batchable: bool
    http: bool
    fn: Callable

    def parameters(self) -> list[inspect.Parameter]:
        """The method's parameters, without self."""
        return list(inspect.signature(self.fn).parameters.values())[1:]

    def bind(self, args: tuple, kwargs: dict) -> dict:
        """A call's arguments by name; validate checks what is missing or unknown."""
        names = [p.name for p in self.parameters() if p.kind != p.KEYWORD_ONLY]
        if len(args) > len(names):
            raise StorageInvalidArgument(
                f"{self.name}: at most {len(names)} positional arguments, got {len(args)}"
            )
        bound = dict(zip(names, args))
        twice = [name for name in bound if name in kwargs]
        if twice:
            raise StorageInvalidArgument(f"{self.name}: given twice: {', '.join(twice)}")
        return {**bound, **kwargs}

    def validate(self, args: dict) -> dict:
        """Check names and basic types (not the insides of lists and objects); returns args."""
        parameters = {p.name: p for p in self.parameters()}
        problems = [f"unknown argument {name!r}" for name in args if name not in parameters]
        for name, parameter in parameters.items():
            if name not in args:
                if parameter.default is parameter.empty:
                    problems.append(f"missing argument {name!r}")
            elif _matches(parameter.annotation, args[name]) is False:
                problems.append(f"argument {name!r} {_expected(parameter.annotation, args[name])}")
        if problems:
            raise StorageInvalidArgument(f"{self.name}: {'; '.join(problems)}")
        return args

    def schema(self) -> dict:
        """JSON Schema of the arguments, in signature order."""

        def arguments():
            pass

        parameters = self.parameters()
        arguments.__signature__ = inspect.Signature(parameters)
        arguments.__annotations__ = {
            p.name: p.annotation for p in parameters if p.annotation is not p.empty
        }
        return TypeAdapter(arguments).json_schema()


def _matches(annotation, value) -> bool | None:
    """Whether value has the annotated basic type; None if the annotation is not checked."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        results = [_matches(member, value) for member in get_args(annotation)]
        return True if True in results else None if None in results else False
    if origin is Literal:
        return any(type(value) is type(option) and value == option for option in get_args(annotation))
    kind = origin or annotation
    if kind is type(None):
        return value is None
    if kind in (int, float):
        accepted = int if kind is int else (int, float)
        return isinstance(value, accepted) and not isinstance(value, bool)
    if kind is bytes:
        return isinstance(value, (bytes, bytearray))
    if kind in (str, bool, list, dict):
        return isinstance(value, kind)
    return None


def _expected(annotation, value) -> str:
    if get_origin(annotation) is Literal:
        return f"must be one of {get_args(annotation)}"
    name = annotation.__name__ if isinstance(annotation, type) else str(annotation)
    return f"must be {name}, not {type(value).__name__}"


class MethodRegistry:
    """The public methods of a manager class."""

    def __init__(self, specs: dict[str, MethodSpec]):
        self._specs = specs

    @classmethod
    def from_manager(cls, manager_class: type | None = None) -> "MethodRegistry":
        if manager_class is None:
            from ctxstore.manager import StorageManager  # which imports this module

            manager_class = StorageManager
        specs = (
            getattr(getattr(manager_class, name), "__storage_method__", None)
            for name in dir(manager_class)
        )
        return cls({spec.name: spec for spec in specs if spec is not None})

    def get(self, name: str) -> MethodSpec:
        try:
            return self._specs[name]
        except KeyError:
            raise StorageNotFoundError(f"no method: {name}") from None

    def names(self) -> list[str]:
        return list(self._specs)

    def describe(self) -> list[dict]:
        return [
            {"name": s.name, "kind": s.kind, "batchable": s.batchable, "schema": s.schema()}
            for s in self._specs.values()
        ]

    def dispatch(self, manager, name: str, args: dict):
        """Validate args and call the method, looked up on the manager at call time."""
        args = self.get(name).validate(args)
        return getattr(manager, name)(**args)


def method(kind: Kind, *, batchable: bool = True, http: bool = True) -> Callable[[_F], _F]:
    """Set fn.__storage_method__; the function itself is returned unchanged."""

    def mark(fn: _F) -> _F:
        fn.__storage_method__ = MethodSpec(fn.__name__, kind, batchable, http, fn)
        return fn

    return mark

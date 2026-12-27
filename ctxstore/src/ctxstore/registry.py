"""Marks StorageManager methods as public, with their kind (spec 3.3)."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

Kind = Literal["read", "write", "idempotent"]

_F = TypeVar("_F", bound=Callable)


@dataclass(frozen=True)
class MethodSpec:
    name: str
    kind: Kind
    batchable: bool
    http: bool
    fn: Callable


def method(kind: Kind, *, batchable: bool = True, http: bool = True) -> Callable[[_F], _F]:
    """Set fn.__storage_method__; the function itself is returned unchanged."""

    def mark(fn: _F) -> _F:
        fn.__storage_method__ = MethodSpec(fn.__name__, kind, batchable, http, fn)
        return fn

    return mark

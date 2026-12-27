"""Pieces shared by the clients."""

from collections.abc import Callable

from ctxstore_client.methods import METHODS


class BatchBuilder:
    """Collects calls and sends them together when the `with` block ends without an error.

    `bind(method, args, kwargs)` gives a call's arguments by name; `send(ops)` runs the
    [{"method", "args"}] list in one transaction and returns the results, in order.
    """

    def __init__(self, send: Callable[[list[dict]], list], bind: Callable[[str, tuple, dict], dict]):
        self._send = send
        self._bind = bind
        self._ops: list[dict] = []
        self.results: list | None = None

    def __getattr__(self, name: str):
        if name not in METHODS:
            raise AttributeError(name)

        def add(*args, **kwargs) -> None:
            self._ops.append({"method": name, "args": self._bind(name, args, kwargs)})

        return add

    def __enter__(self) -> "BatchBuilder":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc_type is None:
            self.results = self._send(self._ops)

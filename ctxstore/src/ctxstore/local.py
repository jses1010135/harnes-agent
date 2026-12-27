"""A client that runs the StorageManager in this process, for tests and development.

It behaves like the HTTP client: values pass through the wire encoding, arguments are
checked, and a bad one raises StorageInvalidArgument.
"""

import functools
import json
import threading
from pathlib import Path

from filelock import FileLock, Timeout

from ctxstore.config import StorageConfig
from ctxstore.errors import (
    StorageError,
    StorageInitError,
    StorageInvalidArgument,
    StorageUnavailableError,
)
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry
from ctxstore_client.client import BatchBuilder
from ctxstore_client.codec import decode, encode


def _through_wire(value):
    """value as the other side of an HTTP call would receive it."""
    try:
        text = json.dumps(encode(value), ensure_ascii=False, allow_nan=False)
        return decode(json.loads(text))
    except (TypeError, RecursionError) as error:
        raise ValueError(f"not JSON serialisable: {error}") from None


class LocalStorageClient:
    def __init__(
        self,
        config_or_root: StorageConfig | Path,
        embedding_dim: int | None = None,
        *,
        dictionary: Path | None = None,
    ):
        """Open a root directory, or the one a StorageConfig names with its settings.

        embedding_dim and dictionary override the config's.
        """
        if isinstance(config_or_root, StorageConfig):
            config = config_or_root
        else:
            config = StorageConfig(root=config_or_root)
        self.root = Path(config.root)
        self._batch_max_ops = config.batch_max_ops
        self._registry = MethodRegistry.from_manager()
        self._write_lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        # Not thread-local, so that any thread may close the client.
        self._file_lock = FileLock(self.root / ".gateway.lock", thread_local=False)
        try:
            self._file_lock.acquire(timeout=0)
        except Timeout:
            raise StorageInitError(f"storage is in use by another process or client: {self.root}") from None
        try:
            self._manager = StorageManager(
                self.root,
                embedding_dim=config.embedding_dim if embedding_dim is None else embedding_dim,
                dictionary=config.dictionary if dictionary is None else dictionary,
            )
        except BaseException:
            self._file_lock.release()
            raise
        self._closed = False

    def __getattr__(self, name: str):
        # Only reached for names that are not real attributes.
        if name.startswith("_") or name not in self._registry.names():
            raise AttributeError(name)
        return functools.partial(self._call, name)

    def _bind(self, name: str, args: tuple, kwargs: dict) -> dict:
        return self._registry.get(name).bind(args, kwargs)

    def _check_open(self) -> None:
        if self._closed:
            raise StorageUnavailableError("the client is closed")

    def _call(self, name: str, /, *args, **kwargs):
        self._check_open()
        arguments = self._bind(name, args, kwargs)
        try:
            arguments = _through_wire(arguments)
            if self._registry.get(name).kind == "read":
                result = self._registry.dispatch(self._manager, name, arguments)
            else:
                with self._write_lock:
                    result = self._registry.dispatch(self._manager, name, arguments)
            return _through_wire(result)
        except StorageError:
            raise
        except ValueError as error:
            raise StorageInvalidArgument(str(error)) from error

    def batch(self) -> BatchBuilder:
        return BatchBuilder(self._run_batch, self._bind)

    def _run_batch(self, ops: list[dict]) -> list:
        """Run write methods in one transaction; any failure rolls all of them back."""
        self._check_open()
        if len(ops) > self._batch_max_ops:
            raise StorageInvalidArgument(f"a batch may have at most {self._batch_max_ops} ops")
        results = []
        with self._write_lock, self._manager._write():
            for index, op in enumerate(ops):
                try:
                    spec = self._registry.get(op["method"])
                    if spec.kind == "read" or not spec.batchable:
                        raise StorageInvalidArgument(f"{spec.name} cannot be used in a batch")
                    arguments = _through_wire(op["args"])
                    results.append(self._registry.dispatch(self._manager, spec.name, arguments))
                except StorageError as error:
                    error.op_index = index
                    raise
                except ValueError as error:
                    raise StorageInvalidArgument(str(error), op_index=index) from error
        return _through_wire(results)

    def close(self) -> None:
        """Close the database and give up the lock; calling it again does nothing."""
        with self._write_lock:
            if not self._closed:
                self._closed = True
                self._manager.close()
                self._file_lock.release()

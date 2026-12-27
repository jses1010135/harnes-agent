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
from ctxstore.errors import StorageInitError, StorageInternalError, StorageUnavailableError
from ctxstore.errors_map import to_storage_error
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry
from ctxstore_client.client import BatchBuilder
from ctxstore_client.codec import decode, encode_args, encode_result


def _through_wire(encode, method: str, value):
    """value as the other side of an HTTP call would receive it."""
    try:
        text = json.dumps(encode(method, value), ensure_ascii=False, allow_nan=False)
        return decode(json.loads(text))
    except (TypeError, RecursionError) as error:
        raise ValueError(f"not JSON serialisable: {error}") from None


def _result_through_wire(method: str, result):
    try:
        return _through_wire(encode_result, method, result)
    except Exception as error:
        # A write has committed by now, so this is not the caller's bad argument: the call
        # succeeded and the Gateway failed to send its answer.
        raise StorageInternalError(f"cannot send the result of {method}: {error}") from error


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
                backup_timeout_seconds=config.backup_timeout_seconds,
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
            arguments = _through_wire(encode_args, name, arguments)
            if self._registry.get(name).kind == "read":
                result = self._registry.dispatch(self._manager, name, arguments)
            else:
                with self._write_lock:
                    result = self._registry.dispatch(self._manager, name, arguments)
        except Exception as error:
            raise to_storage_error(error) from error
        return _result_through_wire(name, result)

    def batch(self) -> BatchBuilder:
        return BatchBuilder(self._run_batch, self._bind)

    def _run_batch(self, ops: list[dict]) -> list:
        """Run write methods in one transaction; any failure rolls all of them back."""
        self._check_open()
        checked = self._registry.check_batch(ops, self._batch_max_ops)
        results = []
        try:
            with self._write_lock, self._manager._write():
                for index, (spec, args) in enumerate(checked):
                    try:
                        arguments = _through_wire(encode_args, spec.name, args)
                        results.append(self._registry.dispatch(self._manager, spec.name, arguments))
                    except Exception as error:
                        raise to_storage_error(error, op_index=index) from error
        except Exception as error:
            raise to_storage_error(error) from error  # e.g. the COMMIT itself failed
        return [_result_through_wire(spec.name, r) for (spec, _), r in zip(checked, results)]

    def close(self) -> None:
        """Close the database and give up the lock; calling it again does nothing."""
        with self._write_lock:
            if not self._closed:
                self._closed = True
                self._manager.close()
                self._file_lock.release()

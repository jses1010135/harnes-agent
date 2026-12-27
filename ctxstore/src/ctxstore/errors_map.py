"""Turns any exception raised while serving a call into the StorageError the caller sees.

The Gateway's executor and LocalStorageClient both use this, so a client gets the same
error code whichever way it reaches the manager.
"""

import logging
import sqlite3

from ctxstore.errors import (
    StorageBusyError,
    StorageConflictError,
    StorageError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageTimeoutError,
)

log = logging.getLogger(__name__)

_CONFLICTS = {sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY}


def _sqlite_code(error: sqlite3.Error) -> int | None:
    return getattr(error, "sqlite_errorcode", None)


def to_storage_error(error: BaseException, op_index: int | None = None) -> StorageError:
    """The StorageError for error; op_index, if given, is set on it (batch ops)."""
    mapped = _map(error)
    if op_index is not None:
        mapped.op_index = op_index
    return mapped


def _map(error: BaseException) -> StorageError:
    # StorageInvalidArgument is also a ValueError, so this test comes first.
    if isinstance(error, StorageError):
        return error
    if isinstance(error, sqlite3.IntegrityError):
        code = _sqlite_code(error)
        unique = code in _CONFLICTS if code is not None else (
            str(error).startswith(("UNIQUE constraint failed", "PRIMARY KEY")))
        cls = StorageConflictError if unique else StorageInvalidArgument
        return cls(str(error))
    if isinstance(error, sqlite3.DataError):  # e.g. a string or blob too big
        return StorageInvalidArgument(str(error))
    if isinstance(error, sqlite3.OperationalError):
        code = _sqlite_code(error)
        primary = None if code is None else code & 0xFF
        if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return StorageBusyError(str(error))
        if primary == sqlite3.SQLITE_INTERRUPT:
            return StorageTimeoutError(str(error))
    elif isinstance(error, (ValueError, OverflowError)):
        return StorageInvalidArgument(str(error))
    # Our bug or the system's: log the stack here, send only a one-line message.
    log.error("internal error", exc_info=error)
    return StorageInternalError(f"{type(error).__name__}: {error}")

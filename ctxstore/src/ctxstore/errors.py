"""Exceptions and error codes; defined in ctxstore_client so both sides share them."""

from ctxstore_client.errors import (
    ERROR_HTTP_STATUS,
    StorageBusyError,
    StorageConflictError,
    StorageError,
    StorageInitError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageNotFoundError,
    StorageReadOnlyViolation,
    StorageTimeoutError,
    StorageUnavailableError,
    StorageVersionError,
    error_from_code,
)

__all__ = [
    "ERROR_HTTP_STATUS",
    "StorageBusyError",
    "StorageConflictError",
    "StorageError",
    "StorageInitError",
    "StorageInternalError",
    "StorageInvalidArgument",
    "StorageNotFoundError",
    "StorageReadOnlyViolation",
    "StorageTimeoutError",
    "StorageUnavailableError",
    "StorageVersionError",
    "error_from_code",
]

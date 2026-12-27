"""Storage errors shared by the Gateway and its clients."""


class StorageError(Exception):
    def __init__(self, code: str, message: str, op_index: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.op_index = op_index


class _CodedError(StorageError):
    """A StorageError whose code is fixed by its class."""

    CODE: str

    def __init__(self, message: str, op_index: int | None = None):
        super().__init__(self.CODE, message, op_index)


class StorageNotFoundError(_CodedError):
    CODE = "NOT_FOUND"


class StorageInvalidArgument(_CodedError, ValueError):
    """Also a ValueError, which is what StorageManager raises for a bad argument."""

    CODE = "INVALID_ARGUMENT"


class StorageReadOnlyViolation(_CodedError):
    CODE = "READONLY_VIOLATION"


class StorageConflictError(_CodedError):
    CODE = "CONFLICT"


class StorageBusyError(_CodedError):
    CODE = "STORAGE_BUSY"


class StorageTimeoutError(_CodedError):
    CODE = "TIMEOUT"


class StorageInternalError(_CodedError):
    CODE = "INTERNAL"


class StorageUnavailableError(_CodedError):
    """Client side only: the Gateway cannot be reached."""

    CODE = "UNAVAILABLE"


class StorageVersionError(_CodedError):
    CODE = "VERSION_MISMATCH"


class StorageInitError(_CodedError):
    CODE = "INIT_FAILED"


ERROR_HTTP_STATUS: dict[str, int] = {
    "NOT_FOUND": 404,
    "INVALID_ARGUMENT": 400,
    "READONLY_VIOLATION": 403,
    "CONFLICT": 409,
    "STORAGE_BUSY": 503,
    "TIMEOUT": 504,
    "INTERNAL": 500,
}

_BY_CODE: dict[str, type[_CodedError]] = {cls.CODE: cls for cls in _CodedError.__subclasses__()}


def error_from_code(code: str, message: str, op_index: int | None = None) -> StorageError:
    """Build the exception for a wire error code; unknown codes give a plain StorageError."""
    cls = _BY_CODE.get(code)
    if cls is None:
        return StorageError(code, message, op_index)
    return cls(message, op_index)

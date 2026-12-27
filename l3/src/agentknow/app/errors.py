"""The errors a tool can give: {code, message, hint}."""

from ctxstore_client import StorageError

ERROR_CODES = frozenset({
    "NOT_FOUND",
    "INVALID_ARGUMENT",
    "READONLY_VIOLATION",
    "SOURCE_UNAVAILABLE",
    "TIMEOUT",
    "PATH_NOT_ALLOWED",
    "MODULE_DISABLED",
    "CONFLICT",
    "SYNTAX_ERROR",
    "INTERNAL",
})

INTERNAL_MESSAGE = "internal error"  # an INTERNAL error's details go to the log only

_L4_NOT_RUNNING = "請確認 L4 Storage Gateway 已啟動"

# L4's code -> ours. Anything else, L4's INVALID_ARGUMENT included (we sent it something
# wrong), is INTERNAL.
_FROM_STORAGE = {
    "NOT_FOUND": "NOT_FOUND",
    "READONLY_VIOLATION": "READONLY_VIOLATION",
    "CONFLICT": "CONFLICT",
    "TIMEOUT": "TIMEOUT",
    "STORAGE_BUSY": "SOURCE_UNAVAILABLE",
    "INTERNAL": "SOURCE_UNAVAILABLE",
    "UNAVAILABLE": "SOURCE_UNAVAILABLE",
    "VERSION_MISMATCH": "SOURCE_UNAVAILABLE",
    "INIT_FAILED": "SOURCE_UNAVAILABLE",
}


class ToolError(Exception):
    def __init__(self, code: str, message: str, hint: str = ""):
        if code not in ERROR_CODES:
            raise ValueError(f"unknown error code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "hint": self.hint}


def from_storage_error(error: StorageError) -> ToolError:
    code = _FROM_STORAGE.get(error.code, "INTERNAL")
    if code == "INTERNAL":
        return ToolError(code, INTERNAL_MESSAGE)
    hint = _L4_NOT_RUNNING if error.code == "UNAVAILABLE" else ""
    return ToolError(code, error.message, hint)

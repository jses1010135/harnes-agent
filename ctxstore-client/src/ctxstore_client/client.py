"""The HTTP clients of the Gateway, and the batch builder shared with LocalStorageClient."""

import asyncio
import contextvars
import functools
import json
import time
import uuid
from collections.abc import Callable

import httpx

from ctxstore_client.codec import decode, encode_args
from ctxstore_client.errors import (
    ERROR_HTTP_STATUS,
    StorageBusyError,
    StorageError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageTimeoutError,
    StorageUnavailableError,
    StorageVersionError,
    error_from_code,
)
from ctxstore_client.methods import IDEMPOTENT_WHEN, METHODS

DEFAULT_BASE_URL = "http://127.0.0.1:8650/v1"
API_MAJOR = "1"
_BACKOFF_SECONDS = 0.2  # doubled for each further retry (D9)
# The Gateway's call timeout (10 s) and a margin, so that its TIMEOUT arrives first (R22).
_TIMEOUT_SECONDS = 15.0
# The Gateway lets a backup run past its call timeout, for 300 s by default (R17).
_BACKUP_TIMEOUT_SECONDS = 330.0
_MAX_REQUEST_ID = 200
_UNREACHABLE = "請確認 L4 Storage Gateway 已啟動"

# Sent as X-Request-Id, so that the caller's log and the Gateway's share an id. When unset,
# each request gets a new id, which its retries keep.
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ctxstore_request_id", default=None)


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


class AsyncBatchBuilder(BatchBuilder):
    """BatchBuilder for `async with`; `send` is a coroutine function."""

    def __enter__(self):
        raise TypeError("use `async with` for an async client's batch")

    async def __aenter__(self) -> "AsyncBatchBuilder":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        if exc_type is None:
            self.results = await self._send(self._ops)


def _wire(method: str, args: dict):
    try:
        return encode_args(method, args)
    except (TypeError, ValueError, RecursionError) as error:
        raise StorageInvalidArgument(f"{method}: cannot encode the arguments: {error}") from None


def _body(value) -> bytes:
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise StorageInvalidArgument(f"cannot encode the arguments: {error}") from None
    # A lone surrogate becomes a JSON \uXXXX escape, for the Gateway to judge.
    return text.encode("utf-8", "backslashreplace")


def _retryable(method: str, args: dict) -> bool:
    """Whether it is safe to send the call again (D9)."""
    if METHODS[method] != "write":
        return True
    key = IDEMPOTENT_WHEN.get(method)
    return key is not None and args.get(key) is not None


def _result(response: httpx.Response):
    """The result in a response, or its error. The body's error.code decides (R21)."""
    status = response.status_code
    try:
        body = json.loads(response.content)
        if body["ok"] is True:
            return decode(body["result"])
        error = body["error"]
        code, message = error["code"], error["message"]
        op_index = error.get("op_index")
    except (ValueError, KeyError, TypeError, RecursionError):
        # Not the Gateway's envelope, so the status is all there is to go on.
        message = f"unexpected response (HTTP {status})"
        code = next((c for c, s in ERROR_HTTP_STATUS.items() if s == status), None)
        if status == 415:
            code = "INVALID_ARGUMENT"
        if code is None:
            raise StorageInternalError(message) from None
        op_index = None
    raise error_from_code(code, message, op_index)


def _new_request_id() -> str:
    value = request_id_var.get()
    if value is None:
        return uuid.uuid4().hex
    # What a header can carry as it is; the HTTP library refuses the rest less clearly.
    if not (len(value) <= _MAX_REQUEST_ID and value.isascii() and value.isprintable()
            and value == value.strip()):
        raise StorageInvalidArgument(
            f"request_id_var must be printable ASCII of at most {_MAX_REQUEST_ID} characters")
    return value


# The request, or part of it, had gone out when these happened.
_AFTER_SENDING = (httpx.ReadError, httpx.ReadTimeout, httpx.WriteError, httpx.WriteTimeout,
                  httpx.RemoteProtocolError)


def _transport_error(error: httpx.TransportError) -> tuple[StorageError, bool]:
    """(what to raise, whether sending again may help)."""
    if isinstance(error, httpx.TimeoutException) and not isinstance(error, httpx.ConnectTimeout):
        mapped, retry = StorageTimeoutError(f"no response in time: {error!r}"), True
    else:
        mapped = StorageUnavailableError(_UNREACHABLE)
        retry = isinstance(error, (
            httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError))
    mapped.__cause__ = error
    return mapped, retry


class _ClientBase:
    """What the two clients share: everything but the I/O."""

    def __init__(
        self,
        http_class: type,
        base_url: str,
        timeout: float,
        retries: int,
        embedding_dim: int | None,
        backup_timeout: float,
    ):
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._backup_timeout = backup_timeout
        self._retries = retries
        self._embedding_dim = embedding_dim
        self._version_checked = False
        # Method name -> (positional parameter names), from /v1/methods.
        self._parameters: dict[str, list[str]] | None = None
        # trust_env=False: a proxy from the environment must not come between us and loopback.
        self._http = http_class(base_url=self.base_url, timeout=timeout, trust_env=False)

    def __getattr__(self, name: str):
        # Only reached for names that are not real attributes.
        if name not in METHODS:
            raise AttributeError(name)
        return functools.partial(self._call, name)

    def _request(self, verb: str, path: str, content: bytes | None, method: str,
                 request_id: str) -> dict:
        if self._http.is_closed:
            raise StorageUnavailableError("the client is closed")
        headers = {"X-Request-Id": request_id}
        if content is not None:
            headers["Content-Type"] = "application/json"
        timeout = self._backup_timeout if method == "backup" else self._timeout
        return {"method": verb, "url": path, "content": content,
                "headers": headers, "timeout": timeout}

    def _failure(self, error: httpx.TransportError, verb: str,
                 retry: bool) -> tuple[StorageError, bool]:
        """_transport_error, saying so if a write that is not sent again may have happened."""
        failure, again = _transport_error(error)
        if verb == "POST" and not retry and isinstance(error, _AFTER_SENDING):
            # A timeout stays TIMEOUT; a cut connection stays UNAVAILABLE.
            failure = type(failure)(f"{failure.message}; the write may have completed")
            failure.__cause__ = error
            again = False
        return failure, again

    def _call_request(self, name: str, args: dict) -> tuple[str, bytes]:
        path = "admin/backup" if name == "backup" else f"call/{name}"
        return path, _body(_wire(name, args))

    def _batch_body(self, ops: list[dict]) -> bytes:
        wired = []
        for index, op in enumerate(ops):
            try:
                wired.append({"method": op["method"], "args": _wire(op["method"], op["args"])})
            except StorageInvalidArgument as error:
                error.op_index = index
                raise
        return _body({"ops": wired})

    def _check_version(self, health: dict) -> None:
        version = str(health.get("api_version"))
        if version.split(".")[0] != API_MAJOR:
            raise StorageVersionError(f"the Gateway speaks API {version}, not {API_MAJOR}.x")
        dim = health.get("embedding_dim")
        if self._embedding_dim is not None and dim != self._embedding_dim:
            raise StorageVersionError(
                f"the Gateway's embedding_dim is {dim}, not {self._embedding_dim}")
        self._version_checked = True

    def _remember_parameters(self, described: list[dict]) -> None:
        parameters = {}
        for method in described:
            names = list(method["schema"].get("properties", {}))
            parameters[method["name"]] = names[:method.get("positional", len(names))]
        parameters["backup"] = ["dest_path"]  # not listed: it has a route of its own
        self._parameters = parameters

    def _bind(self, name: str, args: tuple, kwargs: dict) -> dict:
        """A call's arguments by name; the Gateway checks what is missing or unknown."""
        if not args:
            return dict(kwargs)
        names = self._parameters.get(name, [])
        if len(args) > len(names):
            raise StorageInvalidArgument(
                f"{name}: at most {len(names)} positional arguments, got {len(args)}")
        bound = dict(zip(names, args))
        twice = [key for key in bound if key in kwargs]
        if twice:
            raise StorageInvalidArgument(f"{name}: given twice: {', '.join(twice)}")
        return {**bound, **kwargs}


class StorageClient(_ClientBase):
    """The Gateway's methods as methods of this object, e.g. client.save_message(...).

    Reads and idempotent writes are sent again after a lost connection, STORAGE_BUSY or
    TIMEOUT (D9).
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = _TIMEOUT_SECONDS,
        retries: int = 2,
        embedding_dim: int | None = None,
        backup_timeout: float = _BACKUP_TIMEOUT_SECONDS,
    ):
        super().__init__(
            httpx.Client, base_url, timeout, retries, embedding_dim, backup_timeout)

    def health(self) -> dict:
        """The Gateway's health; raises StorageVersionError if it does not fit this client."""
        health = self._send("GET", "health", None, "health", retry=True)
        self._check_version(health)
        return health

    def batch(self) -> BatchBuilder:
        return BatchBuilder(self._run_batch, self._bind_now)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "StorageClient":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _send(self, verb: str, path: str, content: bytes | None, method: str,
              *, retry: bool):
        retries = self._retries if retry else 0
        request_id = _new_request_id()
        for attempt in range(retries + 1):
            try:
                request = self._request(verb, path, content, method, request_id)
                return _result(self._http.request(**request))
            except (StorageBusyError, StorageTimeoutError) as error:
                failure, again = error, True
            except httpx.TransportError as error:
                failure, again = self._failure(error, verb, retry)
            if not again or attempt == retries:
                raise failure
            time.sleep(_BACKOFF_SECONDS * 2 ** attempt)

    def _ensure_version(self) -> None:
        if self._version_checked:
            return
        try:
            health = self._send("GET", "health", None, "health", retry=False)
        except (StorageUnavailableError, StorageTimeoutError, StorageBusyError):
            return  # the call itself will say so; check again next time
        self._check_version(health)

    def _bind_now(self, name: str, args: tuple, kwargs: dict) -> dict:
        if args and self._parameters is None:
            self._remember_parameters(
                self._send("GET", "methods", None, "methods", retry=True))
        return self._bind(name, args, kwargs)

    def _call(self, name: str, /, *args, **kwargs):
        self._ensure_version()
        arguments = self._bind_now(name, args, kwargs)
        path, content = self._call_request(name, arguments)
        return self._send("POST", path, content, name, retry=_retryable(name, arguments))

    def _run_batch(self, ops: list[dict]) -> list:
        self._ensure_version()
        return self._send("POST", "batch", self._batch_body(ops), "batch", retry=False)


class AsyncStorageClient(_ClientBase):
    """StorageClient with every method, and close(), a coroutine."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = _TIMEOUT_SECONDS,
        retries: int = 2,
        embedding_dim: int | None = None,
        backup_timeout: float = _BACKUP_TIMEOUT_SECONDS,
    ):
        super().__init__(
            httpx.AsyncClient, base_url, timeout, retries, embedding_dim, backup_timeout)

    async def health(self) -> dict:
        """The Gateway's health; raises StorageVersionError if it does not fit this client."""
        health = await self._send("GET", "health", None, "health", retry=True)
        self._check_version(health)
        return health

    def batch(self) -> AsyncBatchBuilder:
        # Positional arguments need /v1/methods, so they are named when the batch is sent.
        return AsyncBatchBuilder(self._run_batch, lambda name, args, kwargs: (args, kwargs))

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncStorageClient":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close()

    async def _send(self, verb: str, path: str, content: bytes | None, method: str,
                    *, retry: bool):
        retries = self._retries if retry else 0
        request_id = _new_request_id()
        for attempt in range(retries + 1):
            try:
                request = self._request(verb, path, content, method, request_id)
                return _result(await self._http.request(**request))
            except (StorageBusyError, StorageTimeoutError) as error:
                failure, again = error, True
            except httpx.TransportError as error:
                failure, again = self._failure(error, verb, retry)
            if not again or attempt == retries:
                raise failure
            await asyncio.sleep(_BACKOFF_SECONDS * 2 ** attempt)

    async def _ensure_version(self) -> None:
        if self._version_checked:
            return
        try:
            health = await self._send("GET", "health", None, "health", retry=False)
        except (StorageUnavailableError, StorageTimeoutError, StorageBusyError):
            return  # the call itself will say so; check again next time
        self._check_version(health)

    async def _bind_later(self, name: str, args: tuple, kwargs: dict) -> dict:
        if args and self._parameters is None:
            self._remember_parameters(
                await self._send("GET", "methods", None, "methods", retry=True))
        return self._bind(name, args, kwargs)

    async def _call(self, name: str, /, *args, **kwargs):
        await self._ensure_version()
        arguments = await self._bind_later(name, args, kwargs)
        path, content = self._call_request(name, arguments)
        return await self._send("POST", path, content, name, retry=_retryable(name, arguments))

    async def _run_batch(self, ops: list[dict]) -> list:
        await self._ensure_version()
        named = [{"method": op["method"], "args": await self._bind_later(op["method"], *op["args"])}
                 for op in ops]
        return await self._send("POST", "batch", self._batch_body(named), "batch", retry=False)

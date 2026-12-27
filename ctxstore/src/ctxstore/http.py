"""The Gateway's HTTP API (/v1) in front of an Executor.

Every response, errors included, is {"ok", "result" | "error", "request_id"}, and every
request writes one JSON line to the "ctxstore.http" log.

A web page in a local browser can reach a loopback port, so (R20) a POST must be
application/json, which a browser sends cross-origin only after a preflight, and we answer
none (no Access-Control-* headers); and Host must name this loopback port, which a DNS
rebinding page's requests do not.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request, Response
from starlette.exceptions import HTTPException

from ctxstore.config import StorageConfig
from ctxstore.errors import (
    ERROR_HTTP_STATUS,
    StorageError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageNotFoundError,
)
from ctxstore.errors_map import to_storage_error
from ctxstore.executor import Executor, Timing
from ctxstore.registry import MethodSpec
from ctxstore_client.codec import decode, encode_result

log = logging.getLogger(__name__)

# What a route does: returns a function that puts its result in wire form.
_Work = Callable[[], Awaitable[Callable[[], Any]]]


def _allowed_hosts(port: int) -> frozenset[str]:
    names = ("127.0.0.1", "localhost", "[::1]")
    bare = names if port == 80 else ()  # browsers leave out the default port
    return frozenset((*(f"{name}:{port}" for name in names), *bare))


def _refusal(request: Request, hosts: frozenset[str]) -> tuple[int, str] | None:
    """(status, message) if the request must not be served at all."""
    if request.headers.get("host", "").lower() not in hosts:
        return 403, "host not allowed"
    if request.method == "POST":
        media_type = request.headers.get("content-type", "").partition(";")[0]
        if media_type.strip().lower() != "application/json":
            return 415, "Content-Type must be application/json"
    return None


class _Record:
    """What the request's log line says about the call."""

    def __init__(self, method: str, kind: str | None):
        self.method = method
        self.kind = kind
        self.timing = Timing()


def _render(body: dict, errors: str = "strict") -> bytes:
    return json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8", errors)


async def _serve(
    request: Request, hosts: frozenset[str], record: _Record, work: _Work
) -> Response:
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    code, status = "OK", 200
    refusal = _refusal(request, hosts)
    try:
        if refusal is not None:
            # R21: a refusal is INVALID_ARGUMENT in the body with HTTP 403/415 (set below);
            # clients go by error.code, not the status.
            raise StorageInvalidArgument(refusal[1])
        wire = await work()
        # A write has committed by now, so a failure here is not the caller's bad argument.
        try:
            body = _render({"ok": True, "result": wire(), "request_id": request_id})
        except Exception as error:
            raise StorageInternalError(f"cannot send the result: {error}") from error
    except Exception as error:
        mapped = to_storage_error(error)
        code = mapped.code
        status = refusal[0] if refusal else ERROR_HTTP_STATUS.get(code, 500)
        body = _error_body(mapped, request_id)
    log.info(json.dumps({
        "request_id": request_id,
        "method": record.method,
        "kind": record.kind,
        "queued_ms": record.timing.queued_ms,
        "run_ms": record.timing.run_ms,
        "code": code,
    }, ensure_ascii=False))
    return Response(body, status, {"X-Request-Id": request_id}, "application/json")


def _error_body(error: StorageError, request_id: str) -> bytes:
    message = error.message
    if error.code == "INTERNAL":
        # The details (and, from to_storage_error, the stack) stay in the log.
        log.error("request %s failed: %s", request_id, message, exc_info=error.__cause__)
        message = "internal error"
    detail = {"code": error.code, "message": message}
    if error.op_index is not None:
        detail["op_index"] = error.op_index
    # A message may quote the caller's lone surrogate; it becomes a JSON \uXXXX escape.
    return _render({"ok": False, "error": detail, "request_id": request_id}, "backslashreplace")


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


async def _read_object(request: Request, max_bytes: int) -> dict:
    """The request's JSON object, not yet decoded; an empty body is an empty object."""
    too_big = StorageInvalidArgument(f"request body is larger than {max_bytes} bytes")
    length = request.headers.get("content-length", "")
    if length.isdecimal() and int(length) > max_bytes:
        raise too_big
    data = bytearray()
    async for chunk in request.stream():  # the header may be absent
        data += chunk
        if len(data) > max_bytes:
            raise too_big
    if not data:
        return {}
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError("request body is nested too deeply") from None
    if not isinstance(value, dict):
        raise StorageInvalidArgument("request body must be a JSON object")
    return value


def _decode(value: Any) -> Any:
    try:
        return decode(value)
    except RecursionError:
        raise ValueError("request body is nested too deeply") from None


def _decode_ops(ops: Any, max_ops: int) -> Any:
    """ops with each op's values decoded; check_batch judges the shape."""
    if not isinstance(ops, list) or len(ops) > max_ops:
        return ops
    decoded = []
    for index, op in enumerate(ops):
        try:
            decoded.append(_decode(op))
        except ValueError as error:
            raise to_storage_error(error, op_index=index) from error
    return decoded


def create_app(executor: Executor, config: StorageConfig) -> FastAPI:
    """The app for a started executor; starting and stopping it is the caller's job."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    registry = executor.registry
    max_bytes = config.max_body_mb * 1024 * 1024
    hosts = _allowed_hosts(config.port)

    async def read_arguments(request: Request) -> dict:
        args = _decode(await _read_object(request, max_bytes))
        if not isinstance(args, dict):
            raise StorageInvalidArgument("request body must be an object of arguments")
        return args

    def public_spec(name: str) -> MethodSpec:
        spec = registry.get(name)
        if not spec.http:
            raise StorageNotFoundError(f"no method: {name}")
        return spec

    @app.post("/v1/call/{method}")
    async def call(method: str, request: Request) -> Response:
        record = _Record(method, None)

        async def work():
            spec = public_spec(method)
            record.kind = spec.kind
            args = spec.validate(await read_arguments(request))
            result = await executor.call(method, args, timing=record.timing)
            return lambda: encode_result(method, result)

        return await _serve(request, hosts, record, work)

    @app.post("/v1/batch")
    async def batch(request: Request) -> Response:
        record = _Record("batch", "write")

        async def work():
            body = await _read_object(request, max_bytes)
            if set(body) != {"ops"}:
                raise StorageInvalidArgument('request body must be {"ops": [...]}')
            ops = _decode_ops(body["ops"], config.batch_max_ops)
            results = await executor.batch(ops, config.batch_max_ops, timing=record.timing)
            return lambda: [encode_result(op["method"], r) for op, r in zip(ops, results)]

        return await _serve(request, hosts, record, work)

    @app.get("/v1/methods")
    async def methods(request: Request) -> Response:
        async def work():
            listed = [m for m in registry.describe() if registry.get(m["name"]).http]
            return lambda: listed

        return await _serve(request, hosts, _Record("methods", "read"), work)

    @app.get("/v1/health")
    async def health(request: Request) -> Response:
        record = _Record("health", "read")

        async def work():
            # Not through the executor, so that busy threads cannot fail a health check;
            # off the event loop, because it reads the database.
            result = await asyncio.to_thread(record.timing.wrap(executor.manager.health))
            return lambda: encode_result("health", result)

        return await _serve(request, hosts, record, work)

    @app.post("/v1/admin/backup")
    async def backup(request: Request) -> Response:
        record = _Record("backup", "write")

        async def work():
            args = registry.get("backup").validate(await read_arguments(request))
            await executor.backup(**args, timing=record.timing)
            return lambda: None

        return await _serve(request, hosts, record, work)

    @app.exception_handler(HTTPException)  # no such path, or the wrong HTTP method for it
    async def no_endpoint(request: Request, error: HTTPException) -> Response:
        name = f"{request.method} {request.scope['path']}"

        async def work():
            raise StorageNotFoundError(f"no endpoint: {name}")

        return await _serve(request, hosts, _Record(name, None), work)

    return app

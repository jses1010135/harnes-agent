"""The one way every tool call goes: id, validate, call, map errors, log."""

import asyncio
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Callable

from pydantic import ValidationError

from agentknow.app.errors import INTERNAL_MESSAGE, ToolError, from_storage_error
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.config import ServerConfig
from agentknow.core.embed import Embedder
from ctxstore_client import AsyncStorageClient, StorageError, request_id_var

log = logging.getLogger("agentknow.tool")


@dataclasses.dataclass
class Ctx:
    """What a handler works with."""

    request_id: str  # set by run_tool for each call
    storage: AsyncStorageClient
    config: ServerConfig
    embedder: Embedder
    db: dict = dataclasses.field(default_factory=dict)  # database name -> DBAdapter


CtxFactory = Callable[[], Ctx]


async def run_tool(registry: ToolRegistry, make_ctx: CtxFactory, name: str, args: dict) -> dict:
    """The handler's result; every failure is raised as a ToolError."""
    request_id = uuid.uuid4().hex
    token = request_id_var.set(request_id)  # so that L4's log has the same id
    started = time.perf_counter()
    code = "CANCELLED"  # what is logged if nothing below gets to set it
    try:
        ctx = dataclasses.replace(make_ctx(), request_id=request_id)
        result = await _call(registry, ctx, name, args)
        code = "OK"
        return result
    except ToolError as error:
        code = error.code
        raise
    except StorageError as error:
        mapped = from_storage_error(error)
        code = mapped.code
        if code == "INTERNAL":
            log.exception("tool %s failed (request %s)", name, request_id)
        raise mapped from error
    except Exception as error:
        code = "INTERNAL"
        log.exception("tool %s failed (request %s)", name, request_id)
        raise ToolError(code, INTERNAL_MESSAGE) from error
    finally:
        ms = round((time.perf_counter() - started) * 1000, 1)
        log.info(json.dumps(
            {"request_id": request_id, "tool": name, "ms": ms, "code": code}, ensure_ascii=False))
        request_id_var.reset(token)


async def _call(registry: ToolRegistry, ctx: Ctx, name: str, args: dict) -> dict:
    spec = registry.get(name)
    if spec is None:
        raise ToolError("NOT_FOUND", f"no tool: {name}")
    if not ctx.config.modules.enabled(spec.module):
        raise ToolError("MODULE_DISABLED", f"module {spec.module} is disabled",
                        f"請在 server.yaml 的 modules 啟用 {spec.module}")
    _check_unicode(args)  # first: a later error message may quote the arguments
    params = _validate(spec, args)
    deadline = ctx.config.tool_timeout_seconds
    try:
        async with asyncio.timeout(deadline) as timeout:
            return await spec.handler(ctx, params)
    except TimeoutError:
        if not timeout.expired():
            raise  # the handler's own, not the tool's deadline
        raise ToolError("TIMEOUT", f"{name} did not finish within {deadline:g} s") from None


def _check_unicode(args: dict) -> None:
    """A lone surrogate (JSON allows "\\ud800") has no UTF-8 form, so nothing can store it."""
    pending: list = [args]
    while pending:  # not recursion: the arguments may be nested deeply
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ToolError(
                    "INVALID_ARGUMENT", "strings must not contain lone surrogates") from None


def _validate(spec: ToolSpec, args: dict):
    # pydantic would drop these silently, and a mistyped name would get the default.
    unknown = args.keys() - {f.alias or name for name, f in spec.params.model_fields.items()}
    if unknown:
        raise ToolError("INVALID_ARGUMENT", f"unknown arguments: {', '.join(sorted(unknown))}")
    try:
        return spec.params.model_validate(args)
    except ValidationError as error:
        fields = "; ".join(
            f"{'.'.join(map(str, detail['loc'])) or 'arguments'}: {detail['msg']}"
            for detail in error.errors())
        raise ToolError("INVALID_ARGUMENT", fields) from None

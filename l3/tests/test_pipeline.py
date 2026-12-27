import asyncio
import dataclasses
import json
import logging

import pytest
from pydantic import BaseModel

from agentknow.app.errors import ERROR_CODES, ToolError, from_storage_error
from agentknow.app.pipeline import run_tool
from agentknow.app.registry import ToolRegistry, ToolSpec
from ctxstore_client import (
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
    request_id_var,
)


class EchoParams(BaseModel):
    n: int


class NoParams(BaseModel):
    pass


def spec(name, handler, params=NoParams, profiles=("agent",), module="test"):
    return ToolSpec(name, f"test tool {name}", params, handler, frozenset(profiles), module)


def registry_of(*specs):
    registry = ToolRegistry(extra_modules={"test"})
    for one in specs:
        registry.register(one)
    return registry


async def echo(ctx, params):
    return {"n": params.n, "request_id": ctx.request_id, "l4_request_id": request_id_var.get()}


@pytest.fixture
def registry_with_echo():
    return registry_of(spec("echo", echo, EchoParams))


@pytest.fixture
def registry_with_raiser():
    def build(exc):
        async def raiser(ctx, params):
            raise exc

        return registry_of(spec("raiser", raiser))

    return build


@pytest.fixture
def registry_with_sleeper():
    async def sleeper(ctx, params):
        await asyncio.sleep(5)
        return {}

    return registry_of(spec("sleeper", sleeper))


@pytest.fixture
def make_ctx_echo_disabled(ctx):
    modules = ctx.config.modules.model_copy(update={"test": False})
    config = ctx.config.model_copy(update={"modules": modules})
    return lambda: dataclasses.replace(ctx, config=config)


@pytest.fixture
def make_ctx_timeout_01(ctx):
    config = ctx.config.model_copy(update={"tool_timeout_seconds": 0.1})
    return lambda: dataclasses.replace(ctx, config=config)


async def test_unknown_tool(call):
    with pytest.raises(ToolError) as e:
        await call("nope")
    assert e.value.code == "NOT_FOUND"


async def test_success_returns_result_with_fresh_request_id(registry_with_echo, make_ctx):
    first = await run_tool(registry_with_echo, make_ctx, "echo", {"n": 1})
    second = await run_tool(registry_with_echo, make_ctx, "echo", {"n": 2})
    assert first["n"] == 1
    assert len(first["request_id"]) == 32
    assert first["request_id"] == first["l4_request_id"]
    assert first["request_id"] != second["request_id"]
    assert request_id_var.get() is None


async def test_validation_error(registry_with_echo, make_ctx):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_echo, make_ctx, "echo", {"n": "x"})
    assert e.value.code == "INVALID_ARGUMENT" and "n" in e.value.message


async def test_validation_error_names_missing_field(registry_with_echo, make_ctx):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_echo, make_ctx, "echo", {})
    assert e.value.message.startswith("n: ")


async def test_module_disabled(registry_with_echo, make_ctx_echo_disabled):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_echo, make_ctx_echo_disabled, "echo", {"n": 1})
    assert e.value.code == "MODULE_DISABLED"


@pytest.mark.parametrize("exc, code", [
    (StorageNotFoundError("x"), "NOT_FOUND"),
    (StorageReadOnlyViolation("x"), "READONLY_VIOLATION"),
    (StorageConflictError("x"), "CONFLICT"),
    (StorageTimeoutError("x"), "TIMEOUT"),
    (StorageBusyError("x"), "SOURCE_UNAVAILABLE"),
    (StorageInternalError("x"), "SOURCE_UNAVAILABLE"),
    (StorageUnavailableError("x"), "SOURCE_UNAVAILABLE"),
    (StorageVersionError("x"), "SOURCE_UNAVAILABLE"),
    (StorageInitError("x"), "SOURCE_UNAVAILABLE"),
    (StorageInvalidArgument("x"), "INTERNAL"),
    (StorageError("SOMETHING_NEW", "x"), "INTERNAL"),
])
async def test_storage_errors_mapped(registry_with_raiser, make_ctx, exc, code):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_raiser(exc), make_ctx, "raiser", {})
    assert e.value.code == code
    assert code in ERROR_CODES
    if code == "INTERNAL":
        assert e.value.message == "internal error"


def test_unreachable_l4_has_a_hint():
    assert from_storage_error(StorageUnavailableError("x")).hint == "請確認 L4 Storage Gateway 已啟動"


async def test_tool_error_from_handler_passes_through(registry_with_raiser, make_ctx):
    error = ToolError("PATH_NOT_ALLOWED", "outside", "move it")
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_raiser(error), make_ctx, "raiser", {})
    assert e.value.to_dict() == {
        "code": "PATH_NOT_ALLOWED", "message": "outside", "hint": "move it"}


def test_tool_error_refuses_unknown_code():
    with pytest.raises(ValueError):
        ToolError("WHATEVER", "x")


async def test_unexpected_exception_hides_details(registry_with_raiser, make_ctx, caplog):
    registry = registry_with_raiser(RuntimeError("secret path /etc"))
    with pytest.raises(ToolError) as e:
        await run_tool(registry, make_ctx, "raiser", {})
    assert (e.value.code, e.value.message) == ("INTERNAL", "internal error")
    assert "secret path /etc" in caplog.text  # the stack goes to the log


async def test_timeout(registry_with_sleeper, make_ctx_timeout_01):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_sleeper, make_ctx_timeout_01, "sleeper", {})
    assert e.value.code == "TIMEOUT"


async def test_timeout_error_of_the_handlers_own_is_internal(
        registry_with_raiser, make_ctx, caplog):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_raiser(TimeoutError("a socket")), make_ctx, "raiser", {})
    assert (e.value.code, e.value.message) == ("INTERNAL", "internal error")
    assert "a socket" in caplog.text


async def test_concurrent_calls_have_their_own_request_ids(make_ctx):
    arrived = asyncio.Barrier(3)

    async def meet(ctx, params):
        await arrived.wait()  # all three are inside their calls at once
        return {"ctx": ctx.request_id, "l4": request_id_var.get()}

    registry = registry_of(spec("meet", meet))
    results = await asyncio.gather(*(run_tool(registry, make_ctx, "meet", {}) for _ in range(3)))
    assert all(r["ctx"] == r["l4"] for r in results)
    assert len({r["ctx"] for r in results}) == 3


@pytest.mark.parametrize("module", ["code", "docs", "db", "memory", "state", "core"])
def test_register_knowledge_modules(module):
    ToolRegistry().register(spec("echo", echo, EchoParams, module=module))


@pytest.mark.parametrize("module", ["test", "cdoe", ""])
def test_register_unknown_module_refused(module):
    with pytest.raises(ValueError, match="unknown module"):
        ToolRegistry().register(spec("echo", echo, EchoParams, module=module))


async def test_one_json_log_line_per_call(registry_with_echo, make_ctx, caplog):
    caplog.set_level(logging.INFO, logger="agentknow.tool")
    result = await run_tool(registry_with_echo, make_ctx, "echo", {"n": 1})
    with pytest.raises(ToolError):
        await run_tool(registry_with_echo, make_ctx, "nope", {})
    ok, missing = [json.loads(r.getMessage()) for r in caplog.records
                   if r.name == "agentknow.tool" and r.levelno == logging.INFO]
    assert set(ok) == {"request_id", "tool", "ms", "code"}
    assert (ok["request_id"], ok["tool"], ok["code"]) == (result["request_id"], "echo", "OK")
    assert (missing["tool"], missing["code"]) == ("nope", "NOT_FOUND")


async def test_l4_stop_and_start_keeps_data_and_port(l4, make_ctx):
    async def save(ctx, params):
        await ctx.storage.save_json("sources", {"repos": []})
        return {}

    async def load(ctx, params):
        return await ctx.storage.load_json("sources")

    registry = registry_of(spec("save", save), spec("load", load))
    await run_tool(registry, make_ctx, "save", {})
    url = l4.url

    l4.stop()
    with pytest.raises(ToolError) as e:
        await run_tool(registry, make_ctx, "load", {})
    assert e.value.code == "SOURCE_UNAVAILABLE"

    l4.start()
    assert l4.url == url
    assert await run_tool(registry, make_ctx, "load", {}) == {"repos": []}


def test_register_twice_refused():
    registry = registry_of(spec("echo", echo, EchoParams))
    with pytest.raises(ValueError):
        registry.register(spec("echo", echo, EchoParams))


def test_register_unknown_profile_refused():
    with pytest.raises(ValueError):
        registry_of(spec("echo", echo, EchoParams, profiles=("admin",)))


def test_for_endpoint():
    registry = registry_of(
        spec("a", echo, profiles=("agent",)),
        spec("s", echo, profiles=("state",)),
        spec("both", echo, profiles=("agent", "state")),
        spec("adm", echo, profiles=("admin_only",)),
    )
    names = {e: [s.name for s in registry.for_endpoint(e)]
             for e in ("mcp", "state-mcp", "admin-mcp")}
    assert names == {
        "mcp": ["a", "both"],
        "state-mcp": ["s", "both"],
        "admin-mcp": ["a", "s", "both", "adm"],
    }
    assert registry.get("adm").name == "adm"
    assert registry.get("nope") is None
    with pytest.raises(ValueError):
        registry.for_endpoint("other")


async def test_unknown_argument_refused(registry_with_echo, make_ctx):
    with pytest.raises(ToolError) as e:
        await run_tool(registry_with_echo, make_ctx, "echo", {"n": 1, "m": 2})
    assert (e.value.code, e.value.message) == ("INVALID_ARGUMENT", "unknown arguments: m")

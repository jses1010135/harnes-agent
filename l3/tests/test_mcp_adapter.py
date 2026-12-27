import json

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.dependencies import get_context
from pydantic import BaseModel, Field

from agentknow.app.errors import ToolError
from agentknow.app.registry import ToolRegistry, ToolSpec

ENDPOINTS = ("mcp", "state-mcp", "admin-mcp")


class AParams(BaseModel):
    limit: int = 10


class SParams(BaseModel):
    run_id: str
    tags: list[str] | None = None


class NoParams(BaseModel):
    pass


async def a(ctx, params):
    return {"limit": params.limit, "request_id": ctx.request_id}


async def s(ctx, params):
    await ctx.storage.save_json("sources", {"run_id": params.run_id})
    return await ctx.storage.load_json("sources")


async def x(ctx, params):
    raise ToolError("PATH_NOT_ALLOWED", "路徑不在允許範圍", "請改用 allowed_roots 之下的路徑")


async def crash(ctx, params):
    raise RuntimeError("secret path /etc")


def spec(name, handler, params, profile):
    return ToolSpec(
        name, f"test tool {name}", params, handler, frozenset({profile}), "state")


@pytest.fixture
def l3_server_with_three_tools(l3_server):
    registry = ToolRegistry()
    registry.register(spec("a", a, AParams, "agent"))
    registry.register(spec("s", s, SParams, "state"))
    registry.register(spec("x", x, NoParams, "admin_only"))
    return l3_server(registry)


async def call(server, endpoint, name, args):
    async with Client(server.url(endpoint)) as client:
        return await client.call_tool(name, args, raise_on_error=False)


def error_of(result):
    assert result.is_error
    return json.loads(result.content[0].text)


async def test_endpoints_show_profiles(l3_server_with_three_tools):
    names = {}
    for ep in ENDPOINTS:
        async with Client(l3_server_with_three_tools.url(ep)) as c:
            names[ep] = {t.name for t in await c.list_tools()}
    assert names == {"mcp": {"a"}, "state-mcp": {"s"}, "admin-mcp": {"a", "s", "x"}}


async def test_input_schema_has_defaults(l3_server_with_three_tools):
    async with Client(l3_server_with_three_tools.url("mcp")) as c:
        [t] = await c.list_tools()
    assert t.description == "test tool a"
    assert t.input_schema["properties"]["limit"]["default"] == 10
    assert t.input_schema["properties"]["limit"]["type"] == "integer"
    assert t.input_schema["additionalProperties"] is False


async def test_input_schema_names_required_fields(l3_server_with_three_tools):
    async with Client(l3_server_with_three_tools.url("state-mcp")) as c:
        [t] = await c.list_tools()
    assert t.input_schema["required"] == ["run_id"]
    assert set(t.input_schema["properties"]) == {"run_id", "tags"}


async def test_success_is_structured_content(l3_server_with_three_tools):
    first = await call(l3_server_with_three_tools, "mcp", "a", {})
    second = await call(l3_server_with_three_tools, "admin-mcp", "a", {"limit": 3})
    assert not first.is_error and not second.is_error
    assert first.structured_content["limit"] == 10
    assert second.structured_content["limit"] == 3
    assert first.structured_content["request_id"] != second.structured_content["request_id"]
    assert json.loads(first.content[0].text) == first.structured_content


async def test_handler_reaches_storage(l3_server_with_three_tools):
    result = await call(l3_server_with_three_tools, "state-mcp", "s", {"run_id": "執行1"})
    assert result.structured_content == {"run_id": "執行1"}


async def test_tool_error_is_json(l3_server_with_three_tools):
    result = await call(l3_server_with_three_tools, "mcp", "a", {"limit": "bad"})
    assert error_of(result)["code"] == "INVALID_ARGUMENT"
    assert set(error_of(result)) == {"code", "message", "hint"}


@pytest.mark.parametrize("args", [{"limt": 3}, {"limit": 3, "extra": None}])
async def test_unknown_argument_is_refused(l3_server_with_three_tools, args):
    result = await call(l3_server_with_three_tools, "mcp", "a", args)
    assert error_of(result)["code"] == "INVALID_ARGUMENT"


async def test_handlers_tool_error_keeps_chinese_text(l3_server_with_three_tools):
    result = await call(l3_server_with_three_tools, "admin-mcp", "x", {})
    assert result.content[0].text == json.dumps(
        {"code": "PATH_NOT_ALLOWED", "message": "路徑不在允許範圍",
         "hint": "請改用 allowed_roots 之下的路徑"}, ensure_ascii=False)


async def test_crash_does_not_leak_details(l3_server):
    registry = ToolRegistry()
    registry.register(spec("crash", crash, NoParams, "agent"))
    result = await call(l3_server(registry), "mcp", "crash", {})
    assert error_of(result) == {"code": "INTERNAL", "message": "internal error", "hint": ""}


async def test_tool_of_another_endpoint_cannot_be_called(l3_server_with_three_tools):
    result = await call(l3_server_with_three_tools, "mcp", "x", {})
    assert result.is_error and "Unknown tool" in result.content[0].text


@pytest.mark.parametrize("headers, status", [
    ({"Host": "evil.example"}, 421),
    ({"Origin": "http://evil.example"}, 403),
])
async def test_foreign_host_or_origin_is_refused(l3_server_with_three_tools, headers, status):
    async with httpx.AsyncClient(trust_env=False) as http:
        for ep in ENDPOINTS:
            response = await http.post(
                l3_server_with_three_tools.url(ep), json={}, headers=headers)
            assert response.status_code == status


class Inner(BaseModel):
    """docstring that must not reach the schema"""

    title: str = Field(description="a field called title")


class TitledParams(BaseModel):
    """docstring that must not reach the schema"""

    title: str = "t"
    inner: Inner | None = Field(None, description="nested")
    inners: list[Inner] = []


def schema_titles(node, path=()):
    """Paths of the pydantic-made `title` keywords; a property *named* title is not one."""
    if isinstance(node, list):
        for i, item in enumerate(node):
            yield from schema_titles(item, (*path, i))
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "title" and path[-1:] != ("properties",):
                yield path
            yield from schema_titles(value, (*path, key))


async def test_input_schema_has_no_titles_or_docstrings(l3_server):
    registry = ToolRegistry()
    registry.register(spec("t", a, TitledParams, "agent"))
    async with Client(l3_server(registry).url("mcp")) as c:
        [t] = await c.list_tools()
    schema = t.input_schema
    assert list(schema_titles(schema)) == []
    assert set(schema["properties"]) == {"title", "inner", "inners"}
    assert schema["properties"]["inner"]["description"] == "nested"
    assert "docstring" not in json.dumps(schema)
    # fastmcp inlines $defs into the places that refer to them.
    assert schema["properties"]["inners"]["items"]["properties"]["title"] == {
        "type": "string", "description": "a field called title"}


async def test_app_names_its_transport(l3_server):
    async def transport(ctx, params):
        return {"transport": get_context().transport}

    registry = ToolRegistry()
    registry.register(spec("t", transport, NoParams, "agent"))
    result = await call(l3_server(registry), "mcp", "t", {})
    assert result.structured_content == {"transport": "streamable-http"}

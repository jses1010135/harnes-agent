"""The registry as three MCP endpoints over Streamable HTTP, one per profile."""

import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError as McpToolError
from fastmcp.tools.base import Tool, ToolResult
from pydantic.json_schema import SkipJsonSchema
from starlette.applications import Starlette

from agentknow.app.errors import ToolError
from agentknow.app.pipeline import CtxFactory, run_tool
from agentknow.app.registry import ENDPOINTS, ToolRegistry, ToolSpec

# Above the MCP SDK's 4 MiB, for L2's checkpoints of long runs; with base64 in L3's own
# request to L4, still under L4's 32 MB body limit.
MAX_REQUEST_BODY = 24 * 1024 * 1024


class _PipelineTool(Tool):
    """A ToolSpec as fastmcp sees it.

    Not a FunctionTool: that validates the arguments itself, and a bad one would not reach
    run_tool to become an INVALID_ARGUMENT.
    """

    call: SkipJsonSchema[Callable[[dict], Awaitable[dict]]]

    async def run(self, arguments: dict) -> ToolResult:
        try:
            return ToolResult(structured_content=await self.call(arguments))
        except ToolError as error:
            # run_tool has logged it, so fastmcp need not.
            raise McpToolError(
                json.dumps(error.to_dict(), ensure_ascii=False), log_level=logging.DEBUG,
            ) from None


# Where a JSON schema holds further schemas.
_SCHEMA_MAPS = ("properties", "$defs")  # name -> schema
_SCHEMA_PARTS = ("items", "additionalProperties", "anyOf", "oneOf", "allOf", "prefixItems")


def _prune(schema, *, model: bool = False):
    """The schema without what pydantic adds by itself: every `title`, and a model's
    `description`, which is its docstring (model=True)."""
    if isinstance(schema, list):
        return [_prune(part) for part in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key == "title" or (model and key == "description"):
            continue
        if key in _SCHEMA_MAPS:
            # The keys here are names, so a field called "title" is safe.
            value = {name: _prune(part, model=key == "$defs") for name, part in value.items()}
        elif key in _SCHEMA_PARTS:
            value = _prune(value)
        out[key] = value
    return out


def _tool(spec: ToolSpec, registry: ToolRegistry, make_ctx: CtxFactory) -> Tool:
    return _PipelineTool(
        name=spec.name,
        description=spec.description,
        parameters={
            **_prune(spec.params.model_json_schema(), model=True),
            "additionalProperties": False,
        },
        call=partial(run_tool, registry, make_ctx, spec.name),
    )


def _endpoint_app(endpoint: str, registry: ToolRegistry, make_ctx: CtxFactory) -> Starlette:
    server = FastMCP(f"agentknow-{endpoint}")
    for spec in registry.for_endpoint(endpoint):
        server.add_tool(_tool(spec, registry, make_ctx))
    # "auto": on loopback, refuse foreign Host and Origin headers (DNS rebinding).
    return server.http_app(
        path=f"/{endpoint}", host_origin_protection="auto",
        max_request_body_size=MAX_REQUEST_BODY)


def build_app(registry: ToolRegistry, make_ctx: CtxFactory) -> Starlette:
    """One app serving /mcp, /state-mcp and /admin-mcp. It needs its lifespan run."""
    apps = [_endpoint_app(endpoint, registry, make_ctx) for endpoint in ENDPOINTS]

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            for sub in apps:
                await stack.enter_async_context(sub.lifespan(sub))
            yield

    app = Starlette(
        routes=[route for sub in apps for route in sub.routes],
        middleware=apps[0].user_middleware,  # the same for all three
        lifespan=lifespan,
    )
    app.state.transport_type = "streamable-http"  # read by fastmcp's request middleware
    return app

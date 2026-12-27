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


def _tool(spec: ToolSpec, registry: ToolRegistry, make_ctx: CtxFactory) -> Tool:
    return _PipelineTool(
        name=spec.name,
        description=spec.description,
        parameters={**spec.params.model_json_schema(), "additionalProperties": False},
        call=partial(run_tool, registry, make_ctx, spec.name),
    )


def _endpoint_app(endpoint: str, registry: ToolRegistry, make_ctx: CtxFactory) -> Starlette:
    server = FastMCP(f"agentknow-{endpoint}")
    for spec in registry.for_endpoint(endpoint):
        server.add_tool(_tool(spec, registry, make_ctx))
    # "auto": on loopback, refuse foreign Host and Origin headers (DNS rebinding).
    return server.http_app(path=f"/{endpoint}", host_origin_protection="auto")


def build_app(registry: ToolRegistry, make_ctx: CtxFactory) -> Starlette:
    """One app serving /mcp, /state-mcp and /admin-mcp. It needs its lifespan run."""
    apps = [_endpoint_app(endpoint, registry, make_ctx) for endpoint in ENDPOINTS]

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            for sub in apps:
                await stack.enter_async_context(sub.lifespan(sub))
            yield

    return Starlette(
        routes=[route for sub in apps for route in sub.routes],
        middleware=apps[0].user_middleware,  # the same for all three
        lifespan=lifespan,
    )

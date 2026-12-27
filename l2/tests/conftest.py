"""Fixtures shared by the L2 tests. Later tasks add the store, LLM and MCP doubles."""

import httpx
import pytest

from agentloop.config import L2Config
from agentloop.web.app import Services, create_app
from fake_mcp_server import FakeMcpServer


@pytest.fixture
def cfg() -> L2Config:
    return L2Config()


@pytest.fixture
async def client(cfg):
    app = create_app(Services(config=cfg))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def fake_mcp():
    """L3's /mcp stand-in; fake_mcp.calls(name, **match) is what reached it."""
    server = FakeMcpServer()
    await server.start()
    yield server
    await server.stop()

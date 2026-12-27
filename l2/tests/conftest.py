"""Fixtures shared by the L2 tests. Later tasks add the store, LLM and MCP doubles."""

import httpx
import pytest

from agentloop.config import L2Config
from agentloop.web.app import Services, create_app


@pytest.fixture
def cfg() -> L2Config:
    return L2Config()


@pytest.fixture
async def client(cfg):
    app = create_app(Services(config=cfg))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

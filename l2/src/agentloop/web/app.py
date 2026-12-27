"""The FastAPI application: REST and SSE over the services it is given."""

from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI

from agentloop.config import L2Config
from agentloop.web import sse


@dataclass
class Services:
    """What the routes use. A part that is not there yet is None."""

    config: L2Config
    store: Any = None
    tools: Any = None
    runs: Any = None
    sessions: Any = None
    events: Any = None
    loops: Any = None


def create_app(services: Services) -> FastAPI:
    app = FastAPI(title="agentloop")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        mcp = services.tools.status() if services.tools is not None else {}
        state = services.store is not None and await services.store.available()
        status = "ok" if state and all(mcp.values()) else "degraded"
        return {"status": status, "mcp": mcp, "state": state}

    sse.mount(app, services)
    return app

"""The FastAPI application: REST and SSE over the services it is given."""

import logging
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from agentloop.config import L2Config
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import (
    ApiError, ApprovalIn, CreateRun, EditIn, PatchSession, ResumeIn)
from agentloop.web import sse
from agentloop.web.guard import Guard

log = logging.getLogger(__name__)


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
    llm: Any = None

    @classmethod
    def assemble(cls, config: L2Config, *, store, tools, llm, loops=None) -> "Services":
        """Everything L2 runs on, over a state store, a tool gateway and an LLM."""
        from agentloop.events import EventHub
        from agentloop.loop.registry import default_registry
        from agentloop.runs.manager import RunManager
        from agentloop.sessions import SessionService

        services = cls(config=config, store=store, tools=tools, llm=llm,
                       loops=loops or default_registry())
        services.events = EventHub(store)
        services.sessions = SessionService(store, llm, services.events)
        services.runs = RunManager(services)
        return services

    async def shutdown(self) -> None:
        """Stop the runs and background work where they are, committing nothing more."""
        if self.runs is not None:
            await self.runs.shutdown()
        if self.sessions is not None:
            await self.sessions.shutdown()


def _mount_rest(app: FastAPI, services: Services) -> None:
    @app.get("/loops")
    async def list_loops() -> list[dict]:
        return services.loops.describe()

    @app.post("/sessions", status_code=201)
    async def create_session() -> dict:
        return await services.sessions.create()

    @app.get("/sessions")
    async def list_sessions() -> list[dict]:
        return await services.sessions.list()

    @app.get("/sessions/{session_id}")
    async def get_session(session_id: str) -> dict:
        return await services.sessions.get(session_id)

    @app.patch("/sessions/{session_id}")
    async def patch_session(session_id: str, body: PatchSession) -> dict:
        return await services.sessions.patch(session_id, body.title)

    @app.get("/sessions/{session_id}/messages")
    async def session_messages(session_id: str) -> list[dict]:
        return await services.sessions.messages(session_id)

    @app.post("/sessions/{session_id}/runs", status_code=201)
    async def create_run(session_id: str, body: CreateRun) -> dict:
        return await services.runs.create(session_id, body)

    @app.get("/runs/{run_id}")
    async def get_run(run_id: str) -> dict:
        return await services.runs.get(run_id)

    @app.post("/runs/{run_id}/stop")
    async def stop_run(run_id: str) -> dict:
        return await services.runs.stop(run_id)

    @app.post("/runs/{run_id}/resume")
    async def resume_run(run_id: str, body: ResumeIn | None = None) -> dict:
        return await services.runs.resume(run_id, body or ResumeIn())

    @app.post("/runs/{run_id}/edit")
    async def edit_run(run_id: str, body: EditIn) -> dict:
        return await services.runs.edit(run_id, body)

    @app.post("/runs/{run_id}/abort")
    async def abort_run(run_id: str) -> dict:
        return await services.runs.abort(run_id)

    @app.post("/runs/{run_id}/approvals/{approval_id}")
    async def decide_approval(run_id: str, approval_id: str, body: ApprovalIn) -> dict:
        return await services.runs.approve(run_id, approval_id, body)


def create_app(services: Services) -> FastAPI:
    app = FastAPI(title="agentloop")
    app.add_middleware(Guard, port=services.config.listen.port,
                       allowed_origins=services.config.allowed_origins)

    @app.exception_handler(ApiError)
    async def refused(request: Request, error: ApiError) -> JSONResponse:
        return JSONResponse({"detail": error.detail}, status_code=error.status)

    @app.exception_handler(StateUnavailable)
    async def state_unavailable(request: Request, error: StateUnavailable) -> JSONResponse:
        return JSONResponse({"detail": error.message}, status_code=503)

    @app.exception_handler(StateError)
    async def state_refused(request: Request, error: StateError) -> JSONResponse:
        log.error("%s %s: the state store refused it: %s",
                  request.method, request.url.path, error)
        return JSONResponse({"detail": "the state store refused the request"}, status_code=502)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        mcp = {}
        if services.tools is not None:
            mcp = services.tools.status()
            services.tools.rediscover()  # so that one that is back is up by the next look
        state = services.store is not None and await services.store.available()
        status = "ok" if state and all(mcp.values()) else "degraded"
        return {"status": status, "mcp": mcp, "state": state}

    _mount_rest(app, services)
    sse.mount(app, services)
    return app

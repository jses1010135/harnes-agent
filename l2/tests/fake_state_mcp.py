"""A stand-in for L3's /state-mcp: its tool names and parameters, over an InMemoryStateStore.

The names and shapes are those of agentknow/modules/state.py and memory.py. Bytes are base64
on the wire, a failure is isError with JSON {code, message, hint}.
"""

import asyncio
import base64
import functools
import json
import socket
from typing import Any, Literal

import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from agentloop.mcp.state_store import InMemoryStateStore, StateError


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EventIn(_Strict):
    type: str
    ts: str
    data: Any


class CheckpointIn(_Strict):
    thread_id: str
    checkpoint_ns: str = ""
    checkpoint_id: str
    parent_checkpoint_id: str | None = None
    type: str | None = None
    checkpoint: str
    # None is let through for the store to refuse, so that the refusal reads as L3's.
    metadata: dict[str, Any] | None = Field(default_factory=dict)


class WriteIn(_Strict):
    thread_id: str
    checkpoint_ns: str = ""
    checkpoint_id: str
    task_id: str
    task_path: str = ""
    idx: int
    channel: str
    type: str | None = None
    value: str


def _decode(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _checkpoint_out(checkpoint: dict) -> dict:
    out = {**checkpoint, "checkpoint": _encode(checkpoint["checkpoint"])}
    if "pending_writes" in out:
        out["pending_writes"] = [
            {**write, "value": _encode(write["value"])} for write in out["pending_writes"]]
    return out


def _found(record: dict | None) -> dict:
    if record is None:
        raise ToolError(json.dumps({"code": "NOT_FOUND", "message": "not found", "hint": ""}))
    return record


def build_fake_state_mcp(store: InMemoryStateStore) -> FastMCP:
    server = FastMCP("fake-state-mcp")

    def tool(handler):
        @functools.wraps(handler)
        async def run(*args, **kwargs):
            try:
                return await handler(*args, **kwargs)
            except StateError as error:
                code = "SOURCE_UNAVAILABLE" if error.code == "UNAVAILABLE" else error.code
                raise ToolError(json.dumps(
                    {"code": code, "message": error.message, "hint": error.hint})) from None

        server.tool(run)
        return run

    @tool
    async def state_session_create(meta: dict[str, Any]) -> dict:
        return {"session_id": await store.session_create(meta)}

    @tool
    async def state_session_get(session_id: str) -> dict:
        return _found(await store.session_get(session_id))

    @tool
    async def state_session_list() -> dict:
        return {"sessions": await store.session_list()}

    @tool
    async def state_session_update(session_id: str, meta: dict[str, Any]) -> dict:
        await store.session_update(session_id, meta)
        return {"ok": True}

    @tool
    async def state_run_create(run: dict[str, Any]) -> dict:
        return {"run_id": await store.run_create(run)}

    @tool
    async def state_run_get(run_id: str) -> dict:
        return _found(await store.run_get(run_id))

    @tool
    async def state_run_list(
            session_id: str | None = None, status: str | list[str] | None = None) -> dict:
        return {"runs": await store.run_list(session_id=session_id, status=status)}

    @tool
    async def state_commit(
            commit_id: str, run_id: str, run_fields: dict[str, Any] | None = None,
            events: list[EventIn] = [], checkpoint: CheckpointIn | None = None,
            writes: list[WriteIn] = []) -> dict:
        cp = None
        if checkpoint is not None:
            cp = {**checkpoint.model_dump(), "checkpoint": _decode(checkpoint.checkpoint)}
        seqs = await store.commit(
            commit_id, run_id, run_fields=run_fields,
            events=[event.model_dump() for event in events], checkpoint=cp,
            writes=[{**w.model_dump(), "value": _decode(w.value)} for w in writes])
        return {"seqs": seqs}

    @tool
    async def state_events_read(run_id: str, after_seq: int, limit: int = 500) -> dict:
        return {"events": await store.events_read(run_id, after_seq, limit)}

    @tool
    async def state_checkpoint_get(
            thread_id: str, checkpoint_ns: str = "", checkpoint_id: str | None = None) -> dict:
        checkpoint = await store.checkpoint_get(thread_id, checkpoint_ns, checkpoint_id)
        return {"checkpoint": None} if checkpoint is None else _checkpoint_out(checkpoint)

    @tool
    async def state_checkpoint_list(
            thread_id: str, checkpoint_ns: str | None = None, before: str | None = None,
            limit: int | None = None) -> dict:
        found = await store.checkpoint_list(thread_id, checkpoint_ns, before, limit)
        return {"checkpoints": [_checkpoint_out(cp) for cp in found]}

    @tool
    async def state_thread_delete(thread_id: str) -> dict:
        return {"deleted": await store.thread_delete(thread_id)}

    @tool
    async def memory_write(
            scope: str, content: str,
            kind: Literal["event", "fact", "message", "decision", "tool_result"] = "event",
            metadata: dict[str, Any] | None = None) -> dict:
        return await store.memory_write(scope, content, kind, metadata)

    @tool
    async def memory_list(
            scope: str, kind: str | None = None, metadata_filter: dict[str, Any] | None = None,
            after_id: int | None = None, limit: int = 100) -> dict:
        return {"messages": await store.memory_list(
            scope, kind, metadata_filter, after_id, limit)}

    return server


L3_MAX_REQUEST = 24 * 1024 * 1024  # agentknow.adapters.mcp.MAX_REQUEST_BODY


class _Server(uvicorn.Server):
    """Sees at once that it is to stop, not at the next tenth of a second."""

    async def main_loop(self) -> None:
        while not self.should_exit:
            await asyncio.sleep(0.005)


class LoopbackMcpServer:
    """A FastMCP server over Streamable HTTP on a loopback port; stop() and start() keep it."""

    path = "/mcp"

    def __init__(self, **app_args):
        self.port = 0
        self._app_args = app_args
        self._running = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{self.path}"

    def build(self) -> FastMCP:
        raise NotImplementedError

    async def start(self) -> None:
        sock = socket.socket(proto=socket.IPPROTO_TCP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        sock.listen()
        self.port = sock.getsockname()[1]
        app = self.build().http_app(path=self.path, **self._app_args)
        server = _Server(uvicorn.Config(
            app, log_config=None, access_log=False, lifespan="on", ws="none",
            timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            assert not task.done(), "the fake MCP server did not start"
            await asyncio.sleep(0.01)
        self._running = (server, task, sock)

    async def stop(self) -> None:
        if self._running is None:
            return
        server, task, sock = self._running
        self._running = None
        server.should_exit = True
        await task
        sock.close()


class FakeStateServer(LoopbackMcpServer):
    """The fake /state-mcp."""

    path = "/state-mcp"

    def __init__(self, store: InMemoryStateStore | None = None, **app_args):
        # As L3 serves /state-mcp.
        super().__init__(**{"max_request_body_size": L3_MAX_REQUEST, **app_args})
        self.store = store or InMemoryStateStore()

    def build(self) -> FastMCP:
        return build_fake_state_mcp(self.store)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

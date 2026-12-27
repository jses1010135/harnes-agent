"""The state_* tools: L2's sessions, runs, events and checkpoints, kept in L4 (spec 3.3)."""

import base64
from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, WithJsonSchema

from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.modules.params import Int64, Json, JsonObject, Limit, Params

# Set by L4 itself.
_RESERVED_RUN = ("run_id", "created_at", "updated_at")
_STRING_RUN = ("session_id", "parent_run_id", "status", "pause_reason", "loop")
_REQUIRED_RUN = ("session_id", "status")


def _b64decode(value) -> bytes:
    if not isinstance(value, str):
        raise ValueError("must be a base64 string")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as error:
        raise ValueError(f"not valid base64: {error}") from None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# Bytes that are a base64 string on MCP; L3 does not look inside.
Blob = Annotated[
    bytes,
    BeforeValidator(_b64decode),
    WithJsonSchema({"type": "string", "contentEncoding": "base64"}),
]


def _meta(meta: dict) -> dict:
    if not isinstance(meta.get("title"), str | None):
        raise ValueError("title must be a string")
    return meta


def _run_fields(run: dict) -> dict:
    reserved = [key for key in _RESERVED_RUN if key in run]
    if reserved:
        raise ValueError(f"cannot be set: {', '.join(reserved)}")
    for key in _STRING_RUN:
        optional = key not in _REQUIRED_RUN
        if key in run and not isinstance(run[key], str | None if optional else str):
            raise ValueError(f"{key} must be a string")
    if "pending_approvals" in run:
        count = run["pending_approvals"]
        if type(count) is not int or not 0 <= count < 2**63:
            raise ValueError("pending_approvals must be a non-negative integer")
    return run


def _new_run(run: dict) -> dict:
    missing = [key for key in _REQUIRED_RUN if key not in run]
    if missing:
        raise ValueError(f"missing {', '.join(missing)}")
    return _run_fields(run)


def _run_changes(fields: dict) -> dict:
    if "session_id" in fields:
        raise ValueError("a run's session_id cannot be changed")
    return _run_fields(fields)


Meta = Annotated[JsonObject, AfterValidator(_meta)]


class EventIn(Params):
    type: str
    ts: str
    data: Json


class CheckpointIn(Params):
    thread_id: str
    checkpoint_ns: str = ""
    checkpoint_id: str
    parent_checkpoint_id: str | None = None
    type: str | None = None
    checkpoint: Blob
    metadata: JsonObject = Field(default_factory=dict)


class WriteIn(Params):
    thread_id: str
    checkpoint_ns: str = ""
    checkpoint_id: str
    task_id: str
    task_path: str = ""
    idx: Int64
    channel: str
    type: str | None = None
    value: Blob


class NoParams(BaseModel):
    pass


class SessionCreateParams(BaseModel):
    meta: Meta


class SessionParams(BaseModel):
    session_id: str


class SessionUpdateParams(BaseModel):
    session_id: str
    meta: Meta


class RunCreateParams(BaseModel):
    run: Annotated[JsonObject, AfterValidator(_new_run)]


class RunParams(BaseModel):
    run_id: str


class RunListParams(BaseModel):
    session_id: str | None = None
    status: str | list[str] | None = None


class CommitParams(BaseModel):
    commit_id: str
    run_id: str
    run_fields: Annotated[JsonObject, AfterValidator(_run_changes)] | None = None
    events: list[EventIn] = []
    checkpoint: CheckpointIn | None = None
    writes: list[WriteIn] = []


class EventsReadParams(BaseModel):
    run_id: str
    after_seq: Int64
    limit: Limit = 500


class CheckpointGetParams(BaseModel):
    thread_id: str
    checkpoint_ns: str = ""
    checkpoint_id: str | None = None


class CheckpointListParams(BaseModel):
    thread_id: str
    checkpoint_ns: str | None = None
    before: str | None = None
    limit: Limit | None = None


class ThreadParams(BaseModel):
    thread_id: str


def _found(record: dict | None, what: str) -> dict:
    if record is None:
        raise ToolError("NOT_FOUND", f"no {what}")
    return record


def _checkpoint_out(checkpoint: dict) -> dict:
    out = {**checkpoint, "checkpoint": _b64(checkpoint["checkpoint"])}
    if "pending_writes" in out:
        out["pending_writes"] = [
            {**write, "value": _b64(write["value"])} for write in out["pending_writes"]]
    return out


async def state_session_create(ctx: Ctx, params: SessionCreateParams) -> dict:
    return {"session_id": await ctx.storage.create_session(params.meta)}


async def state_session_get(ctx: Ctx, params: SessionParams) -> dict:
    session = await ctx.storage.get_session(params.session_id)
    return _found(session, f"session: {params.session_id}")


async def state_session_list(ctx: Ctx, params: NoParams) -> dict:
    return {"sessions": await ctx.storage.list_sessions()}


async def state_session_update(ctx: Ctx, params: SessionUpdateParams) -> dict:
    await ctx.storage.update_session(params.session_id, params.meta)
    return {"ok": True}


async def state_run_create(ctx: Ctx, params: RunCreateParams) -> dict:
    return {"run_id": await ctx.storage.create_run(params.run)}


async def state_run_get(ctx: Ctx, params: RunParams) -> dict:
    return _found(await ctx.storage.get_run(params.run_id), f"run: {params.run_id}")


async def state_run_list(ctx: Ctx, params: RunListParams) -> dict:
    runs = await ctx.storage.list_runs(session_id=params.session_id, status=params.status)
    return {"runs": runs}


async def state_commit(ctx: Ctx, params: CommitParams) -> dict:
    checkpoint = None if params.checkpoint is None else params.checkpoint.model_dump()
    seqs = await ctx.storage.commit_run_state(
        params.commit_id, params.run_id,
        run_fields=params.run_fields,
        events=[event.model_dump() for event in params.events],
        checkpoint=checkpoint,
        writes=[write.model_dump() for write in params.writes])
    return {"seqs": seqs}


async def state_events_read(ctx: Ctx, params: EventsReadParams) -> dict:
    # L4 gives no events for an unknown run, which would look like a run with none.
    _found(await ctx.storage.get_run(params.run_id), f"run: {params.run_id}")
    events = await ctx.storage.read_run_events(params.run_id, params.after_seq, params.limit)
    return {"events": events}


async def state_checkpoint_get(ctx: Ctx, params: CheckpointGetParams) -> dict:
    checkpoint = await ctx.storage.get_checkpoint(
        params.thread_id, params.checkpoint_ns, params.checkpoint_id)
    return {"checkpoint": None} if checkpoint is None else _checkpoint_out(checkpoint)


async def state_checkpoint_list(ctx: Ctx, params: CheckpointListParams) -> dict:
    checkpoints = await ctx.storage.list_checkpoints(
        params.thread_id, checkpoint_ns=params.checkpoint_ns, before=params.before,
        limit=params.limit)
    return {"checkpoints": [_checkpoint_out(checkpoint) for checkpoint in checkpoints]}


async def state_thread_delete(ctx: Ctx, params: ThreadParams) -> dict:
    return {"deleted": await ctx.storage.delete_checkpoint_thread(params.thread_id)}


_TOOLS = (
    (state_session_create, SessionCreateParams, "Create a session; returns its session_id."),
    (state_session_get, SessionParams, "Get a session: meta and timestamps."),
    (state_session_list, NoParams,
     "List sessions, most recently updated first, with latest_run and pending_approvals."),
    (state_session_update, SessionUpdateParams, "Replace a session's meta."),
    (state_run_create, RunCreateParams,
     "Create a run record; run needs session_id and status. Returns run_id."),
    (state_run_get, RunParams, "Get a run record."),
    (state_run_list, RunListParams,
     "List runs, oldest first; status is one status or a list of them."),
    (state_commit, CommitParams,
     "In one transaction: update the run, append events, save a checkpoint and pending "
     "writes. Returns the events' seqs. The same commit_id again returns the first result."),
    (state_events_read, EventsReadParams, "Read a run's events after after_seq."),
    (state_checkpoint_get, CheckpointGetParams,
     "Get a checkpoint with its pending writes; without checkpoint_id, the latest. "
     "Bytes are base64."),
    (state_checkpoint_list, CheckpointListParams,
     "A thread's checkpoints, newest first. Bytes are base64."),
    (state_thread_delete, ThreadParams,
     "Delete a thread's checkpoints; runs and events are kept."),
)


def register(registry: ToolRegistry) -> None:
    for handler, params, description in _TOOLS:
        registry.register(ToolSpec(
            handler.__name__, description, params, handler, frozenset({"state"}), "state"))

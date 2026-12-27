"""memory_write and memory_list (D12)."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, model_validator

from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.modules.params import Int64, JsonObject, Limit

_SESSION_SCOPE = "session:"


def _metadata(metadata: dict) -> dict:
    if not isinstance(metadata.get("role"), str | None):
        raise ValueError("role must be a string")
    return metadata


# L4 takes plain keys, and compares with strings and numbers only.
_FILTER_KEY = re.compile(r"[A-Za-z0-9_]+")


def _filter(metadata_filter: dict) -> dict:
    for key, value in metadata_filter.items():
        if not _FILTER_KEY.fullmatch(key):
            raise ValueError(f"invalid key: {key!r}")
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"{key} must be a string or number")
        if isinstance(value, int) and not -(2**63) <= value < 2**63:
            raise ValueError(f"{key} is too large")
    return metadata_filter


class MemoryWriteParams(BaseModel):
    scope: str = Field(min_length=1)
    content: str
    kind: Literal["event", "fact", "message", "decision", "tool_result"] = "event"
    metadata: Annotated[JsonObject, AfterValidator(_metadata)] | None = None

    @model_validator(mode="after")
    def _fact_states_something(self):
        if self.kind == "fact" and not self.content:
            raise ValueError("a fact needs content")
        return self


class MemoryListParams(BaseModel):
    scope: str
    kind: str | None = None
    metadata_filter: Annotated[JsonObject, AfterValidator(_filter)] | None = None
    after_id: Int64 | None = None
    limit: Limit = 100


async def memory_write(ctx: Ctx, params: MemoryWriteParams) -> dict:
    if params.kind == "fact":  # a fact has no metadata in L4
        [vector] = await ctx.embedder.embed([params.content])
        uri = await ctx.storage.save_fact(
            {"scope": params.scope, "statement": params.content, "embedding": vector})
        return {"uri": uri}
    session_id = None
    if params.scope.startswith(_SESSION_SCOPE):
        session_id = params.scope.removeprefix(_SESSION_SCOPE)
    metadata = params.metadata or {}
    role = metadata.get("role")
    message_id = await ctx.storage.save_message(
        session_id, "system" if role is None else role, params.content,
        scope=params.scope, kind=params.kind, metadata=metadata)
    return {"id": message_id}


async def memory_list(ctx: Ctx, params: MemoryListParams) -> dict:
    messages = await ctx.storage.list_messages(
        params.scope, kind=params.kind, metadata_filter=params.metadata_filter,
        after_id=params.after_id, limit=params.limit)
    return {"messages": messages}


_TOOLS = (
    (memory_write, MemoryWriteParams,
     "Write to memory. kind=fact stores a searchable fact and returns its uri (metadata is "
     "not kept); any other kind appends to the scope's log and returns its id."),
    (memory_list, MemoryListParams,
     "A scope's log entries (not facts), oldest first; metadata_filter entries must all match."),
)


def register(registry: ToolRegistry) -> None:
    for handler, params, description in _TOOLS:
        registry.register(ToolSpec(
            handler.__name__, description, params, handler, frozenset({"state"}), "memory"))

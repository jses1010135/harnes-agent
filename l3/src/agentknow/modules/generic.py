"""The tools that work on every module: search, read, browse, index_status, memory_context."""

import collections
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

from agentknow.app.budget import estimate_tokens, fit_list, truncate_text
from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.core.retrieval import clip, hybrid_search
from agentknow.core.uri import ROOTS, module_of
from agentknow.modules.params import Params
from ctxstore_client import (
    StorageBusyError,
    StorageNotFoundError,
    StorageTimeoutError,
    StorageUnavailableError,
    StorageVersionError,
)

log = logging.getLogger(__name__)

Module = Literal["code", "docs", "db", "memory"]

_PAGE = 100  # children per browse
_MESSAGE_PAGE = 500
_INSTRUCTIONS = 20  # D13
_FACTS_PER_SCOPE = 1000  # L4 has no cursor for facts, so they are asked for in one go
_L4_DOWN = (StorageUnavailableError, StorageTimeoutError, StorageBusyError, StorageVersionError)


def _require(ctx: Ctx, module: str) -> None:
    """These tools are module "core", so the pipeline does not check the one they touch."""
    if not ctx.config.modules.enabled(module):
        raise ToolError("MODULE_DISABLED", f"module {module} is disabled",
                        f"請在 server.yaml 的 modules 啟用 {module}")


async def live_item(ctx: Ctx, uri: str) -> dict | None:
    """The item, or None if there is none or it is a tombstone (see sources.delete_node)."""
    item = await ctx.storage.get_item(uri)
    return None if item is None or item["kind"] == "removed" else item


async def existing_item(ctx: Ctx, uri: str) -> dict:
    """The item; NOT_FOUND if there is none or it is a tombstone."""
    item = await live_item(ctx, uri)
    if item is None:
        raise ToolError("NOT_FOUND", f"no item: {uri}")
    return item


def _l1(item: dict) -> str:
    return item["l1"] or item["l0"] or ""


# --- search ---

class SearchFilters(Params):
    kind: str | None = None
    language: str | None = None


class SearchParams(BaseModel):
    query: str = Field(min_length=1)
    modules: Annotated[list[Module], Field(min_length=1)] | None = None
    scope: str | None = None
    mode: Literal["hybrid", "exact"] = "hybrid"
    filters: SearchFilters | None = None
    limit: int = Field(10, ge=1, le=100)


async def search(ctx: Ctx, params: SearchParams) -> dict:
    every = list(Module.__args__)
    for module in params.modules or ():
        _require(ctx, module)
    modules = list(dict.fromkeys(params.modules or (
        m for m in every if ctx.config.modules.enabled(m))))
    hits, degraded = await hybrid_search(
        ctx, params.query, modules=None if len(modules) == len(every) else modules,
        scope=params.scope, mode=params.mode,
        filters=None if params.filters is None else params.filters.model_dump(exclude_none=True),
        limit=params.limit)
    hits, truncated = fit_list(hits, ctx.config.budget.max_tokens)
    return {"hits": hits, "truncated": truncated, "degraded": degraded}


# --- read ---

# The full text (level l2) of an item, by module. A reader returns all of it; read() pages it.
L2Reader = Callable[[Ctx, dict], Awaitable[str]]


async def _code_l2(ctx: Ctx, item: dict) -> str:
    """The source file as it is now, cut to the item's span: {start_line, end_line}, counted
    from 1, both included. Without a file (a repo, a directory) there is only l1."""
    if item["file_id"] is None:
        return _l1(item)
    return code_source(await ctx.storage.read_file(item["file_id"]), item)


def code_source(data: bytes, item: dict) -> str:
    """The file's bytes cut to the item's span."""
    text = data.decode("utf-8-sig", errors="replace")
    span = item["span"]
    if span is None:
        return text
    # Split at "\n" only, as the parser counts lines.
    lines = text.split("\n")[span["start_line"] - 1:span["end_line"]]
    return "\n".join(lines).removesuffix("\r")


async def _docs_l2(ctx: Ctx, item: dict) -> str:
    try:
        return await ctx.storage.read_content(item["uri"])
    except StorageNotFoundError:  # nothing but its summaries was saved
        return _l1(item)


async def _memory_l2(ctx: Ctx, item: dict) -> str:
    return item["l0"] or ""  # a fact's statement


# The db module adds its own (modules/db/tools.py).
L2_READERS: dict[str, L2Reader] = {"code": _code_l2, "docs": _docs_l2, "memory": _memory_l2}


def _cursor(cursor: str) -> str:
    if not (cursor.isascii() and cursor.isdigit() and len(cursor) <= 18):
        raise ValueError("not a cursor that read returned")
    return cursor


class ReadParams(BaseModel):
    uri: str
    level: Literal["l1", "l2"] = "l1"
    cursor: Annotated[str, AfterValidator(_cursor)] | None = None


async def read(ctx: Ctx, params: ReadParams) -> dict:
    module = module_of(params.uri)
    _require(ctx, module)
    item = await existing_item(ctx, params.uri)
    if params.level == "l1":
        text = _l1(item)
    else:
        reader = L2_READERS.get(module)
        if reader is None:
            raise ToolError("NOT_FOUND", f"no l2 content for module {module}: {params.uri}",
                            "請改用 level=l1")
        text = await reader(ctx, item)
    title = clip(item["title"])
    room = ctx.config.budget.max_tokens - estimate_tokens(title or "")
    content, end = truncate_text(text, room, int(params.cursor or 0))
    return {"uri": params.uri, "level": params.level, "title": title, "content": content,
            "next_cursor": None if end is None else str(end), "truncated": end is not None}


# --- browse ---

_ROOT_TITLES = {"code://": "程式碼", "doc://": "文件", "db://": "資料庫", "mem://": "記憶"}


class BrowseParams(BaseModel):
    uri: str | None = None
    cursor: str | None = None


def _child(item: dict) -> dict:
    return {"uri": item["uri"], "kind": item["kind"], "title": clip(item["title"]),
            "l0": clip(item["l0"])}


async def browse(ctx: Ctx, params: BrowseParams) -> dict:
    uri = params.uri
    if uri is None:
        children = [
            {"uri": root, "kind": "root", "title": _ROOT_TITLES[root], "l0": None}
            for root in ROOTS if ctx.config.modules.enabled(module_of(root + "x"))]
        return {"children": children, "next_cursor": None}
    if uri in ROOTS:
        # A root's children are the items of its scheme that have no parent. L4 lists all
        # parentless items by uri, so these are one run of them, starting after the root.
        _require(ctx, module_of(uri + "x"))
        page = await ctx.storage.list_children(
            None, limit=_PAGE, cursor=max(params.cursor or uri, uri))
        items = [item for item in page["items"] if item["uri"].startswith(uri)]
        more = page["next_cursor"] is not None and len(items) == len(page["items"])
    else:
        _require(ctx, module_of(uri))
        page = await ctx.storage.list_children(uri, limit=_PAGE, cursor=params.cursor)
        items = page["items"]
        more = page["next_cursor"] is not None
        if not items and params.cursor is None:
            await existing_item(ctx, uri)  # nothing under it, or no such node?
    children, cut = fit_list([_child(i) for i in items], ctx.config.budget.max_tokens)
    return {"children": children,
            "next_cursor": children[-1]["uri"] if cut or more else None}


# --- index_status ---

class IndexStatusParams(BaseModel):
    module: Module | None = None


# module -> (the key in the config and in the sources JSON, a source's name, file category)
_FILE_SOURCES = {"code": ("repos", "name", "code"), "docs": ("docs", "collection", "doc")}


async def _unsupported(ctx: Ctx, module: str | None) -> int:
    """The registered files that no parser takes."""
    added = await ctx.storage.load_json("sources") or {}
    count = 0
    for name, (key, field, category) in _FILE_SOURCES.items():
        if module not in (None, name):
            continue
        names = {getattr(source, field) for source in getattr(ctx.config, key)}
        names |= {source[field] for source in added.get(key, ())}
        for collection in sorted(names):
            files = await ctx.storage.list_files(collection, status="unsupported")
            count += sum(f["category"] == category for f in files)
    return count


async def _reachable(ctx: Ctx, name: str) -> bool:
    if name not in ctx.db:
        return False
    try:
        return await ctx.db[name].ping()
    except Exception:  # an adapter should not raise; the status must come out anyway
        log.warning("ping of database %s failed", name, exc_info=True)
        return False


async def _databases(ctx: Ctx) -> dict[str, bool]:
    return {db.name: await _reachable(ctx, db.name) for db in ctx.config.databases}


async def index_status(ctx: Ctx, params: IndexStatusParams) -> dict:
    try:
        health = await ctx.storage.health()
        jobs = await ctx.storage.job_stats(params.module)
        errors = []
        if params.module in (None, "code"):
            errors = await ctx.storage.list_ast_errors()
        unsupported = await _unsupported(ctx, params.module)
    except _L4_DOWN:  # the databases are pinged without L4
        return {"jobs": None, "ast_errors": None, "unsupported": None,
                "l4": {"reachable": False, "writer_queue_depth": None},
                "databases": await _databases(ctx), "truncated": False}
    errors, truncated = fit_list(errors, ctx.config.budget.max_tokens)
    return {"jobs": jobs, "ast_errors": errors, "unsupported": unsupported,
            "l4": {"reachable": True, "writer_queue_depth": health["writer_queue_depth"]},
            "databases": await _databases(ctx), "truncated": truncated}


# --- memory_context ---

class MemoryContextParams(BaseModel):
    session_id: str = Field(min_length=1)
    user_id: str | None = Field(None, min_length=1)
    project: str | None = Field(None, min_length=1)


async def _latest_instructions(ctx: Ctx, scope: str) -> list[str]:
    """What the user last said, oldest first. L4 lists oldest first only, so read it all."""
    latest: collections.deque[str] = collections.deque(maxlen=_INSTRUCTIONS)
    after = None
    while True:
        messages = await ctx.storage.list_messages(
            scope, metadata_filter={"source": "user"}, after_id=after, limit=_MESSAGE_PAGE)
        latest.extend(message["content"] for message in messages)
        if len(messages) < _MESSAGE_PAGE:
            return list(latest)
        after = messages[-1]["id"]


async def memory_context(ctx: Ctx, params: MemoryContextParams) -> dict:
    _require(ctx, "memory")
    session = f"session:{params.session_id}"
    scopes = [session]
    if params.user_id is not None:
        scopes.append(f"user:{params.user_id}")
    if params.project is not None:
        scopes.append(f"project:{params.project}")
    facts, more_facts = [], False
    for scope in scopes:
        found = await ctx.storage.get_facts(scope, limit=_FACTS_PER_SCOPE + 1)
        more_facts |= len(found) > _FACTS_PER_SCOPE
        facts += [{key: fact[key] for key in ("uri", "scope", "statement")}
                  for fact in found[:_FACTS_PER_SCOPE]]
    instructions = await _latest_instructions(ctx, session)
    # One budget for both: what the user said, newest first, is the last to be left out.
    entries = [{"instruction": text} for text in reversed(instructions)] + facts
    kept, truncated = fit_list(entries, ctx.config.budget.max_tokens)
    return {
        "facts": [entry for entry in kept if "instruction" not in entry],
        "instructions": [e["instruction"] for e in reversed(kept) if "instruction" in e],
        "truncated": truncated or more_facts}


_TOOLS = (
    (search, SearchParams,
     "Search code, documents, database schemas and memory. scope is a URI prefix; "
     "mode=exact matches words only; filters may name kind and language. If the embedder "
     "is unavailable, a hybrid search gives full-text results only and degraded says so."),
    (read, ReadParams,
     "Read what a URI names: level l1 is its summary, l2 the full text. A long text comes "
     "in parts: pass next_cursor back as cursor."),
    (browse, BrowseParams,
     "List a node's children; without uri, the roots. Pass next_cursor back as cursor."),
    (index_status, IndexStatusParams,
     "Indexing jobs, files with syntax errors or no parser, and whether storage and the "
     "databases are reachable."),
    (memory_context, MemoryContextParams,
     "What is already known at the start of a session: facts, and what the user last said."),
)


def register(registry: ToolRegistry) -> None:
    for handler, params, description in _TOOLS:
        registry.register(ToolSpec(
            handler.__name__, description, params, handler, frozenset({"agent"}), "core"))

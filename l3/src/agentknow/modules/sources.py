"""Where the knowledge comes from: the sources of server.yaml and those added by tools (D14),
which L4 keeps in the JSON "sources" as {repos: [...], docs: [...]}.

A docs entry is {collection, path} for a folder, or {collection, files: {name: file_id}} for
uploaded files.
"""

import asyncio
import re
import unicodedata
import weakref
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field, model_validator

from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.modules.docs.parse import SUPPORTED
from agentknow.modules.state import Blob
from ctxstore_client import StorageNotFoundError

_PRIORITY = 10  # D15
_MAX_UPLOAD = 20 * 1024 * 1024  # L4 takes 32 MB of JSON, and base64 is a third bigger
_NAME = re.compile(r"[\w.\-]+")
# What L4's save_file refuses, and "#", which would end a URI's path.
_FORBIDDEN_IN_FILE_NAME = frozenset('/\\<>:"|?*#')
_DEVICE_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL", *(f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10))])

# The sources JSON is read, changed and written back, so one change at a time.
_locks: "weakref.WeakKeyDictionary[object, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _lock(ctx: Ctx) -> asyncio.Lock:
    return _locks.setdefault(ctx.storage, asyncio.Lock())


async def _load(ctx: Ctx) -> dict:
    added = await ctx.storage.load_json("sources") or {}
    return {"repos": added.get("repos", []), "docs": added.get("docs", [])}


async def list_sources(ctx: Ctx) -> dict:
    """{repos, docs, databases}: each source has origin "config" or "tool"."""
    added = await _load(ctx)
    found = {}
    for key in ("repos", "docs", "databases"):
        found[key] = [
            {**source.model_dump(mode="json"), "origin": "config"}
            for source in getattr(ctx.config, key)]
        found[key] += [{**source, "origin": "tool"} for source in added.get(key, ())]
    return found


def check_allowed(ctx: Ctx, path: Path) -> Path:
    """The resolved path, which must exist under one of allowed_roots."""
    try:
        if not path.is_absolute():
            raise ToolError("INVALID_ARGUMENT", f"path must be absolute: {str(path)!r}")
        resolved = path.resolve()  # follows links, so none can lead out
        if not any(resolved.is_relative_to(root.resolve()) for root in ctx.config.allowed_roots):
            raise ToolError("PATH_NOT_ALLOWED", f"not under allowed_roots: {str(path)!r}",
                            "請在 server.yaml 的 allowed_roots 加入上層目錄")
        exists = resolved.exists()
    except (OSError, ValueError) as error:  # e.g. a NUL character
        raise ToolError("INVALID_ARGUMENT", f"bad path: {error}") from None
    if not exists:
        raise ToolError("NOT_FOUND", f"no such path: {str(path)!r}")
    return resolved


def _folder(ctx: Ctx, path: str) -> str:
    resolved = check_allowed(ctx, Path(path))
    if not resolved.is_dir():
        raise ToolError("INVALID_ARGUMENT", f"not a folder: {path!r}")
    return str(resolved)


def doc_uri(collection: str) -> str:
    return f"doc://{collection}"


def collection_item(collection: str) -> dict:
    return {"uri": doc_uri(collection), "module": "docs", "kind": "collection",
            "title": collection, "l0": collection}


async def enqueue(ctx: Ctx, module: str, kind: str, payload: dict, key: str) -> int | None:
    """None when the same job is already queued or running."""
    return await ctx.storage.enqueue_job(
        module, kind, payload, priority=_PRIORITY, dedupe_key=f"{kind}:{key}")


def tombstone(uri: str, module: str) -> list[tuple]:
    """The calls, as (method, args), that blank an item and detach it from the tree, for one
    that cannot be deleted by prefix. Its kind "removed" tells readers it is gone."""
    item = {"uri": uri, "module": module, "kind": "removed", "parent_uri": "removed://"}
    return [("upsert_item", (item,)), ("replace_chunks", (uri, []))]


async def delete_node(ctx: Ctx, uri: str, parent: str | None) -> int:
    """Delete an item and all under it; returns how many items went.

    L4 deletes by prefix only, so while a sibling's URI starts with this one (a.md and
    a.md.txt, hr and hr2) the item itself is not deleted but blanked and detached from the
    tree, and read() treats it as gone.
    """
    count = await ctx.storage.delete_items(uri + "#") + await ctx.storage.delete_items(uri + "/")
    item = await ctx.storage.get_item(uri)
    if item is None:
        return count
    # URIs sharing a prefix sort together, so a sibling would come right after this one.
    after = (await ctx.storage.list_children(parent, limit=1, cursor=uri))["items"]
    if after and after[0]["uri"].startswith(uri):
        for method, args in tombstone(uri, item["module"]):
            await getattr(ctx.storage, method)(*args)
        try:
            await ctx.storage.read_content(uri, length=0)
        except StorageNotFoundError:
            pass
        else:
            await ctx.storage.save_content(uri, "")  # L4 has no way to delete just this one
        return count + 1
    return count + await ctx.storage.delete_items(uri)


# --- code_add_repo and docs_add ---

def _source_name(name: str) -> str:
    if not _NAME.fullmatch(name) or not name.strip("."):
        raise ValueError("letters, digits, '_', '-' and '.' only")
    return name


def _taken(found: dict, name: str) -> bool:
    """Repos and collections share L4's file registry, so their names must all differ."""
    return (any(s["name"] == name for s in found["repos"])
            or any(s["collection"] == name for s in found["docs"]))


def _name_conflict(name: str) -> ToolError:
    return ToolError("CONFLICT", f"there is already a source named {name!r}",
                     "請換一個名稱，或先用 source_remove 移除")


class CodeAddRepoParams(BaseModel):
    name: str
    path: str
    languages: list[str] | None = None
    branch: str | None = None
    editable: bool = False

    @model_validator(mode="after")
    def _checks(self):
        _source_name(self.name)
        return self


async def code_add_repo(ctx: Ctx, params: CodeAddRepoParams) -> dict:
    entry = {"name": params.name, "path": _folder(ctx, params.path),
             "languages": params.languages or ["python"], "branch": params.branch,
             "editable": params.editable}
    async with _lock(ctx):
        if _taken(await list_sources(ctx), params.name):
            raise _name_conflict(params.name)
        added = await _load(ctx)
        added["repos"].append(entry)
        await ctx.storage.save_json("sources", added)
    job_id = await enqueue(ctx, "code", "index_repo", {"repo": params.name}, params.name)
    return {"uri": f"code://{params.name}", "job_id": job_id}


def _file_name(name: str) -> str:
    if (any(c in _FORBIDDEN_IN_FILE_NAME or unicodedata.category(c) == "Cc" for c in name)
            or name.startswith(".") or name.endswith((".", " ")) or len(name.encode()) > 240
            or name.split(".")[0].rstrip(" ").upper() in _DEVICE_NAMES):
        raise ValueError(f"invalid file name: {name!r}")
    if PurePosixPath(name).suffix.lower() not in SUPPORTED:
        raise ValueError(f"file_name must end in {', '.join(SUPPORTED)}")
    return name


class DocsAddParams(BaseModel):
    collection: str
    path: str | None = None
    file_name: str | None = None
    content_base64: Blob | None = None

    @model_validator(mode="after")
    def _one_source(self):
        _source_name(self.collection)
        upload = (self.file_name is not None, self.content_base64 is not None)
        if upload != ((False, False) if self.path is not None else (True, True)):
            raise ValueError("give either path, or file_name and content_base64")
        if self.path is None:
            _file_name(self.file_name)
            if len(self.content_base64) > _MAX_UPLOAD:
                raise ValueError("content is larger than 20 MB; put the file in a folder")
        return self


async def _add_folder(ctx: Ctx, params: DocsAddParams) -> dict:
    entry = {"collection": params.collection, "path": _folder(ctx, params.path)}
    async with _lock(ctx):
        if _taken(await list_sources(ctx), params.collection):
            raise _name_conflict(params.collection)
        added = await _load(ctx)
        added["docs"].append(entry)
        await ctx.storage.save_json("sources", added)
        await ctx.storage.upsert_item(collection_item(params.collection))
    job_id = await enqueue(
        ctx, "docs", "index_docs", {"collection": params.collection}, params.collection)
    return {"uri": doc_uri(params.collection), "job_id": job_id}


async def _add_upload(ctx: Ctx, params: DocsAddParams) -> dict:
    """A new collection, or one more file (or a new version) for an uploaded one."""
    name = params.collection
    async with _lock(ctx):
        found = await list_sources(ctx)
        added = await _load(ctx)
        entry = next((s for s in added["docs"] if s["collection"] == name), None)
        if entry is None and not _taken(found, name):
            entry = {"collection": name, "files": {}}
            added["docs"].append(entry)
        elif (entry is None or "path" in entry
              or any(s["collection"] == name and s["origin"] == "config" for s in found["docs"])):
            raise _name_conflict(name)
        old = entry["files"].get(params.file_name)
        file_id = await ctx.storage.save_file("doc", params.file_name, params.content_base64)
        entry["files"][params.file_name] = file_id
        await ctx.storage.save_json("sources", added)
        await ctx.storage.upsert_item(collection_item(name))
        if old is not None:
            await ctx.storage.delete_file(old)
    job_id = await enqueue(ctx, "docs", "index_doc", {"file_id": file_id}, file_id)
    return {"uri": f"{doc_uri(name)}/{params.file_name}", "job_id": job_id}


async def docs_add(ctx: Ctx, params: DocsAddParams) -> dict:
    return await (_add_upload if params.path is None else _add_folder)(ctx, params)


# --- index_refresh and source_remove ---

# key in list_sources -> (scheme, module, a source's name, job kind, job payload key)
_KINDS = {
    "repos": ("code", "code", "name", "index_repo", "repo"),
    "docs": ("doc", "docs", "collection", "index_docs", "collection"),
    "databases": ("db", "db", "name", "introspect_db", "source"),
}


async def _all_sources(ctx: Ctx) -> list[tuple[str, str, dict]]:
    """(uri, key, source) of every source."""
    found = await list_sources(ctx)
    return [(f"{_KINDS[key][0]}://{source[_KINDS[key][2]]}", key, source)
            for key in _KINDS for source in found[key]]


def _covers(source_uri: str, prefix: str) -> bool:
    """The source is what prefix names, holds it, or is under it (a root such as doc://)."""
    return (prefix == source_uri or prefix.startswith((source_uri + "/", source_uri + "#"))
            or (prefix.endswith("://") and source_uri.startswith(prefix)))


def _no_source(prefix: str) -> ToolError:
    return ToolError("NOT_FOUND", f"no source: {prefix[:200]!r}",
                     "用 browse 查看有哪些來源")


class UriPrefixParams(BaseModel):
    uri_prefix: str = Field(min_length=1)


async def index_refresh(ctx: Ctx, params: UriPrefixParams) -> dict:
    matched = [(key, source) for uri, key, source in await _all_sources(ctx)
               if _covers(uri, params.uri_prefix)]
    if not matched:
        raise _no_source(params.uri_prefix)
    for key, _ in matched:
        module = _KINDS[key][1]
        if not ctx.config.modules.enabled(module):
            raise ToolError("MODULE_DISABLED", f"module {module} is disabled",
                            f"請在 server.yaml 的 modules 啟用 {module}")
    jobs = []
    for key, source in matched:
        _, module, field, kind, payload_key = _KINDS[key]
        job_id = await enqueue(ctx, module, kind, {payload_key: source[field]}, source[field])
        if job_id is not None:
            jobs.append(job_id)
    return {"jobs": jobs}


async def queue_configured(ctx: Ctx) -> list[int]:
    """Queue the indexing of every source of server.yaml whose module is on; the worker
    does this when it starts. Returns the jobs queued: one already queued or running under
    the same key (D15) is not queued again."""
    jobs = []
    for key, (_, module, field, kind, payload_key) in _KINDS.items():
        if not ctx.config.modules.enabled(module):
            continue
        for source in getattr(ctx.config, key):
            name = getattr(source, field)
            job_id = await enqueue(ctx, module, kind, {payload_key: name}, name)
            if job_id is not None:
                jobs.append(job_id)
    return jobs


def _not_whole() -> ToolError:
    return ToolError("INVALID_ARGUMENT", "only a whole source can be removed",
                     "請給來源本身的 URI，例如 doc://collection")


# scheme -> the category of the files its sources register
_ORPHAN_FILES = {"code": "code", "doc": "doc", "db": None}


async def _remove_orphan(ctx: Ctx, wanted: str, given: str) -> dict:
    """The index left by a source that is no longer in server.yaml: a top-level item that
    no source has, and what is under it, and its registered files."""
    scheme, _, rest = wanted.partition("://")
    name = rest.split("/")[0].split("#")[0]
    root = f"{scheme}://{name}"
    item = await ctx.storage.get_item(root) if scheme in _ORPHAN_FILES and name else None
    if item is None or item["parent_uri"] is not None or item["kind"] == "removed":
        raise _no_source(given)
    if root != wanted:
        raise _not_whole()
    removed = await delete_node(ctx, root, None)
    category = _ORPHAN_FILES[scheme]
    if category is not None:
        for info in await ctx.storage.list_files(name):
            if info["category"] == category:
                await ctx.storage.delete_file(info["file_id"])
    return {"removed": removed}


async def source_remove(ctx: Ctx, params: UriPrefixParams) -> dict:
    wanted = params.uri_prefix.rstrip("/")
    async with _lock(ctx):
        every = await _all_sources(ctx)
        matched = [(key, source) for uri, key, source in every if uri == wanted]
        if not matched:
            if any(_covers(uri, wanted) for uri, _, _ in every):
                raise _not_whole()
            return await _remove_orphan(ctx, wanted, params.uri_prefix)
        if any(source["origin"] == "config" for _, source in matched):
            raise ToolError("INVALID_ARGUMENT", f"{wanted} is a configured source",
                            "請從 server.yaml 移除")
        [(key, source)] = matched
        field = _KINDS[key][2]
        name = source[field]
        # The data first, the entry last: a failure half way can be tried again.
        removed = await delete_node(ctx, wanted, None)
        if "files" in source:
            file_ids = list(source["files"].values())
        else:
            category = "code" if key == "repos" else "doc"
            file_ids = [f["file_id"] for f in await ctx.storage.list_files(name)
                        if f["category"] == category]
        for file_id in file_ids:
            await ctx.storage.delete_file(file_id)
        added = await _load(ctx)
        added[key] = [s for s in added[key] if s[field] != name]
        await ctx.storage.save_json("sources", added)
    return {"removed": removed}


_TOOLS = (
    (code_add_repo, CodeAddRepoParams, "code",
     "Add a code repository under allowed_roots and queue its indexing."),
    (docs_add, DocsAddParams, "docs",
     "Add documents (.md, .txt, .pdf): either a folder under allowed_roots (path), or one "
     "file (file_name and content_base64); indexing is queued."),
    (index_refresh, UriPrefixParams, "core",
     "Queue reindexing of the sources a URI prefix names, e.g. doc://handbook or code://."),
    (source_remove, UriPrefixParams, "core",
     "Remove a source that a tool added, and its index; or, given its root URI (e.g. "
     "code://old), the index left by a source no longer in server.yaml. Returns the number "
     "of items removed."),
)


def register(registry: ToolRegistry) -> None:
    for handler, params, module, description in _TOOLS:
        registry.register(ToolSpec(
            handler.__name__, description, params, handler, frozenset({"admin_only"}), module))

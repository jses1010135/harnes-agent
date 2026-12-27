"""The index_docs and index_doc jobs."""

import hashlib
import logging
import os
from pathlib import Path, PurePosixPath

from agentknow.app.pipeline import Ctx
from agentknow.modules import sources
from agentknow.modules.docs.parse import SUPPORTED, Section, parse_document

log = logging.getLogger(__name__)

_CHUNK = 800
_OVERLAP = 100
_EMBED_BATCH = 32
# One L4 batch: it takes 500 ops and 32 MB of JSON.
_MAX_OPS = 400
_MAX_BYTES = 16_000_000  # as estimated by _size


def chunk_texts(body: str) -> list[str]:
    """Windows of 800 characters, each starting 100 before the end of the one before."""
    starts = range(0, max(len(body) - _OVERLAP, 1), _CHUNK - _OVERLAP)
    return [chunk for start in starts if (chunk := body[start:start + _CHUNK]).strip()]


def _scan(root: Path) -> list[str]:
    """Every file under root (resolved). Left out: hidden names, links that lead out of root,
    and names that cannot be part of a URI."""
    found = []
    for folder, folders, files in os.walk(root):  # does not follow links to folders
        folders[:] = [name for name in folders if not name.startswith(".")]
        for name in files:
            path = Path(folder, name)
            relative = str(path.relative_to(root))
            if name.startswith("."):
                continue
            if "#" in relative or relative.encode("utf-8", "replace").decode() != relative:
                log.warning("not indexed, the name cannot be in a URI: %r", str(path))
            elif path.is_file() and path.resolve().is_relative_to(root):
                found.append(str(path))
    return found


def _root(ctx: Ctx, source: dict) -> Path:
    """The collection's folder, resolved. A missing one is an error, not an empty folder:
    an unmounted drive must not delete the index."""
    if source["origin"] == "tool":  # allowed_roots may have changed since it was added
        root = sources.check_allowed(ctx, Path(source["path"]))
    else:
        root = Path(source["path"]).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"no such folder: {root}")
    return root


async def _enqueue_doc(ctx: Ctx, file_id: str) -> None:
    await sources.enqueue(ctx, "docs", "index_doc", {"file_id": file_id}, file_id)


async def _documents(ctx: Ctx, collection: str) -> set[str]:
    """The collection's registered documents; a repo of the same name has files too."""
    return {f["file_id"] for f in await ctx.storage.list_files(collection)
            if f["category"] == "doc"}


async def _items_by_file(ctx: Ctx, parent: str) -> dict[str, str]:
    """file_id -> uri of the collection's documents."""
    found, cursor = {}, None
    while True:
        page = await ctx.storage.list_children(parent, limit=500, cursor=cursor)
        found |= {item["file_id"]: item["uri"] for item in page["items"] if item["file_id"]}
        cursor = page["next_cursor"]
        if cursor is None:
            return found


async def handle_index_docs(ctx: Ctx, payload: dict) -> None:
    """Bring a collection's registered files up to date and queue what needs indexing."""
    collection = payload["collection"]
    source = next((s for s in (await sources.list_sources(ctx))["docs"]
                   if s["collection"] == collection), None)
    if source is None:  # removed since the job was queued
        return
    if "path" not in source:  # uploaded files: nothing to scan
        for file_id in source["files"].values():
            info = await ctx.storage.get_file_info(file_id)
            if info is not None and info["index_status"] == "pending":
                await _enqueue_doc(ctx, file_id)
        return

    root = _root(ctx, source)
    changes = await ctx.storage.detect_changes(collection, _scan(root))
    parent = sources.doc_uri(collection)
    ours = await _documents(ctx, collection)
    deleted = [entry["file_id"] for entry in changes["deleted"] if entry["file_id"] in ours]
    if deleted:  # first, so that a moved folder does not delete what replaces it
        uris = await _items_by_file(ctx, parent)
        for file_id in deleted:
            if file_id in uris:
                await sources.delete_node(ctx, uris[file_id], parent)
            await ctx.storage.delete_file(file_id)
    changed = [await ctx.storage.register_external_file("doc", collection, path)
               for path in changes["added"]]
    changed += [entry["file_id"] for entry in changes["modified"]]
    changed += [f["file_id"] for f in await ctx.storage.list_files(collection, status="pending")]
    ours = await _documents(ctx, collection)
    for file_id in dict.fromkeys(changed):
        if file_id in ours:
            await _enqueue_doc(ctx, file_id)


async def _locate(ctx: Ctx, info: dict) -> tuple[str, str] | None:
    """(collection, relative path) of a registered document; None if no source has it."""
    collections = (await sources.list_sources(ctx))["docs"]
    if info["source_type"] == "copied":  # an upload: only the sources JSON knows its collection
        for source in collections:
            for name, file_id in source.get("files", {}).items():
                if file_id == info["file_id"]:
                    return source["collection"], name
        return None
    for source in collections:
        if source["collection"] == info["collection"] and "path" in source:
            path, root = Path(info["file_path"]), _root(ctx, source)
            if info["category"] == "doc" and path.is_relative_to(root):
                return source["collection"], path.relative_to(root).as_posix()
    return None


async def _sections_under(ctx: Ctx, uri: str) -> list[str]:
    found, cursor = [], None
    while True:
        page = await ctx.storage.list_children(uri, limit=500, cursor=cursor)
        found += [item["uri"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return found


async def _embed(ctx: Ctx, texts: list[str]) -> list[list[float]]:
    vectors = []
    for start in range(0, len(texts), _EMBED_BATCH):
        vectors += await ctx.embedder.embed(texts[start:start + _EMBED_BATCH])
    return vectors


def _l0(name: str, sections: list[Section]) -> str:
    """The first heading, or the file's name."""
    if name.lower().endswith(".md"):
        return next((s["title"] for s in sections if s["title"] != name), name)
    return name


def _size(ctx: Ctx, body: str, texts: list[str]) -> int:
    """A generous estimate of a section's bytes in a batch: the body and the chunks' texts
    in UTF-8, and each vector as base64 float32."""
    return 8 * len(body) + 6 * ctx.embedder.dim * len(texts)


async def _write(ctx: Ctx, groups: list[tuple[int, list[tuple[str, tuple]]]]) -> None:
    """(size, calls) groups, in order, in as few batches as fit; a group is never split."""
    pending: list[tuple[str, tuple]] = []
    total = 0

    async def flush():
        async with ctx.storage.batch() as batch:
            for method, args in pending:
                getattr(batch, method)(*args)

    for size, calls in groups:
        if pending and (len(pending) + len(calls) > _MAX_OPS or total + size > _MAX_BYTES):
            await flush()
            pending, total = [], 0
        pending += calls
        total += size
    await flush()


async def handle_index_doc(ctx: Ctx, payload: dict) -> None:
    """Parse, embed and store one document; its status is set last, so that a failure leaves
    it pending."""
    file_id = payload["file_id"]
    info = await ctx.storage.get_file_info(file_id)
    located = None if info is None else await _locate(ctx, info)
    if located is None:  # deleted or removed since the job was queued
        return
    collection, relative = located
    name = PurePosixPath(relative).name
    if PurePosixPath(name).suffix.lower() not in SUPPORTED:
        await ctx.storage.update_file_status(file_id, "unsupported")
        return
    data = await ctx.storage.read_file(file_id)
    content_hash = hashlib.sha256(data).hexdigest()
    sections = parse_document(name, data)
    chunks = [chunk_texts(section["body"]) for section in sections]
    vectors = iter(await _embed(ctx, [text for texts in chunks for text in texts]))

    parent = sources.doc_uri(collection)
    uri = f"{parent}/{relative}"
    document = {
        "uri": uri, "module": "docs", "kind": "document", "parent_uri": parent, "title": name,
        "l0": _l0(name, sections), "l1": "\n".join(s["title"] for s in sections),
        "file_id": file_id, "content_hash": content_hash}
    # The previous version's sections that the new one has no number for. Deleting by the
    # prefix #s{n} is safe: every number it also matches is larger than n, so stale too.
    new = {f"{uri}#s{number}" for number in range(1, len(sections) + 1)}
    stale = [old for old in await _sections_under(ctx, uri) if old not in new]
    groups = [(0, [
        ("upsert_item", (sources.collection_item(collection),)),
        ("upsert_item", (document,))])]
    for number, (section, texts) in enumerate(zip(sections, chunks), start=1):
        section_uri = f"{uri}#s{number}"
        item = {
            "uri": section_uri, "module": "docs", "kind": "section", "parent_uri": uri,
            "title": section["title"], "l0": section["title"], "span": section["span"],
            "file_id": file_id}
        groups.append((_size(ctx, section["body"], texts), [
            ("upsert_item", (item,)),
            ("save_content", (section_uri, section["body"])),
            ("replace_chunks", (section_uri, [
                {"text": text, "span": None, "embedding": next(vectors)} for text in texts]))]))
    # Last, so that a failure before this leaves the previous sections readable.
    groups += [(0, [("delete_items", (old,))]) for old in stale]
    groups.append((0, [("update_file_status", (file_id, "indexed", content_hash))]))
    await _write(ctx, groups)

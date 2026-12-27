"""What the index jobs of the docs and code modules share: walking a source's folder,
listing an item's children,
embedding chunk texts, and writing to L4 in batches it accepts."""

import hashlib
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path

from agentknow.app.pipeline import Ctx
from agentknow.modules import sources

log = logging.getLogger(__name__)

_EMBED_BATCH = 32
# One L4 batch: it takes 500 ops and 32 MB of JSON.
MAX_OPS = 400
MAX_BYTES = 16_000_000  # as the callers estimate sizes


def scan_folder(root: Path, skip: frozenset[str] = frozenset()) -> list[str]:
    """Every file under root (resolved). Left out: hidden names, folders named in skip,
    links that lead out of root, and names that cannot be part of a URI."""
    found = []
    for folder, folders, files in os.walk(root):  # does not follow links to folders
        folders[:] = [name for name in folders if not name.startswith(".") and name not in skip]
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


def source_root(ctx: Ctx, source: dict) -> Path:
    """The source's folder, resolved. A missing one is an error, not an empty folder:
    an unmounted drive must not delete the index."""
    if source["origin"] == "tool":  # allowed_roots may have changed since it was added
        root = sources.check_allowed(ctx, Path(source["path"]))
    else:
        root = Path(source["path"]).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"no such folder: {root}")
    return root


async def children(ctx: Ctx, uri: str) -> AsyncIterator[dict]:
    """The items directly under uri, in uri order, read a page at a time."""
    cursor = None
    while True:
        page = await ctx.storage.list_children(uri, limit=500, cursor=cursor)
        for item in page["items"]:
            yield item
        cursor = page["next_cursor"]
        if cursor is None:
            return


async def mark_unsupported(ctx: Ctx, file_id: str, path: str) -> None:
    """Record that no parser takes the file, with the hash it has now, so that
    detect_changes reports it again only when it changes again."""
    try:
        with open(path, "rb") as file:
            content_hash = hashlib.file_digest(file, "sha256").hexdigest()
    except FileNotFoundError:  # the next scan unregisters it
        return
    await ctx.storage.update_file_status(file_id, "unsupported", content_hash)


async def embed_texts(ctx: Ctx, texts: list[str]) -> list[list[float]]:
    vectors = []
    for start in range(0, len(texts), _EMBED_BATCH):
        vectors += await ctx.embedder.embed(texts[start:start + _EMBED_BATCH])
    return vectors


# A call is (method, args) or (method, args, kwargs); a group is (estimated bytes, calls).
Call = tuple
Group = tuple[int, list[Call]]


async def write_batches(ctx: Ctx, groups: list[Group]) -> None:
    """The groups, in order, in as few batches as fit; a group is never split, so what
    must happen last goes in the last group."""
    pending: list[Call] = []
    total = 0

    async def flush():
        async with ctx.storage.batch() as batch:
            for method, args, *kwargs in pending:
                getattr(batch, method)(*args, **(kwargs[0] if kwargs else {}))

    for size, calls in groups:
        if pending and (len(pending) + len(calls) > MAX_OPS or total + size > MAX_BYTES):
            await flush()
            pending, total = [], 0
        pending += calls
        total += size
    await flush()

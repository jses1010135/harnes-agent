"""The index_repo and index_file jobs.

Items: code://{repo} (kind "repo", no parent), code://{repo}/{dir} ("directory"),
code://{repo}/{path} ("file") and code://{repo}/{path}#{qualname} ("class", "function",
"method"; a method's parent is its class). Files no parser takes are registered, with status
"unsupported", but get no item. Edges: contains (file -> its top-level symbols, class -> what
it defines), imports (file -> a file of the repo), calls (symbol -> a symbol of the same
file or of a file it imports) and inherits (class -> a superclass found the same way).
"""

import hashlib
import logging
import os
from pathlib import Path, PurePosixPath

from agentknow.app.pipeline import Ctx
from agentknow.modules import indexing, sources
from agentknow.modules.code.parse import ParsedFile, Symbol, parse_python
from ctxstore_client import StorageNotFoundError

log = logging.getLogger(__name__)

LANGUAGES = {".py": "python"}  # D8
_SKIP = frozenset({".git", "__pycache__", "node_modules", ".venv"})
_CHUNK_LINES = 80
_EDGE_BYTES = 300  # an edge's share of a batch, generously
_NODE_BYTES = 100  # an AST node's


def code_uri(repo: str, relative: str = "") -> str:
    return f"code://{repo}/{relative}" if relative else f"code://{repo}"


def language(source: dict, relative: str) -> str | None:
    """The language of a file, if there is a parser for it and the repo asks for it."""
    found = LANGUAGES.get(PurePosixPath(relative).suffix.lower())
    return found if found in source["languages"] else None


async def _repo(ctx: Ctx, name: str) -> dict | None:
    return next((s for s in (await sources.list_sources(ctx))["repos"] if s["name"] == name),
                None)


async def _code_files(ctx: Ctx, repo: str) -> set[str]:
    """The repo's registered files; a docs collection of the same name has files too."""
    return {f["file_id"] for f in await ctx.storage.list_files(repo) if f["category"] == "code"}


async def _tree(ctx: Ctx, top: str) -> tuple[dict[str, str | None], dict[str, tuple[str, str]]]:
    """({directory uri: parent}, {file_id: (file uri, parent)}) of what is indexed now."""
    folders: dict[str, str | None] = {}
    files: dict[str, tuple[str, str]] = {}
    todo = [top]
    while todo:
        parent = todo.pop()
        async for item in indexing.children(ctx, parent):
            if item["kind"] == "directory":
                folders[item["uri"]] = parent
                todo.append(item["uri"])
            elif item["kind"] == "file" and item["file_id"]:
                files[item["file_id"]] = (item["uri"], parent)
    return folders, files


def _folder_items(repo: str, root: Path, paths: list[str], source: dict) -> dict[str, dict]:
    """uri -> item of the repo and of every folder that holds a file with a parser."""
    top = code_uri(repo)
    items = {top: {"uri": top, "module": "code", "kind": "repo", "title": repo, "l0": repo}}
    for path in paths:
        relative = Path(path).relative_to(root).as_posix()
        if language(source, relative) is None:
            continue
        parent = top
        for folder in list(reversed(PurePosixPath(relative).parents))[1:]:
            uri = code_uri(repo, folder.as_posix())
            items.setdefault(uri, {
                "uri": uri, "module": "code", "kind": "directory", "parent_uri": parent,
                "title": folder.name, "l0": folder.as_posix()})
            parent = uri
    return items


async def _enqueue_file(ctx: Ctx, file_id: str) -> None:
    await sources.enqueue(ctx, "code", "index_file", {"file_id": file_id}, file_id)


async def handle_index_repo(ctx: Ctx, payload: dict) -> None:
    """Bring the repo's registered files and folders up to date and queue what needs
    indexing; the files themselves are indexed by index_file jobs."""
    repo = payload["repo"]
    source = await _repo(ctx, repo)
    if source is None:  # removed since the job was queued
        return
    root = indexing.source_root(ctx, source)
    paths = indexing.scan_folder(root, _SKIP)
    # Before registering: registering stores the current state, so a new file would not
    # show up as added.
    changes = await ctx.storage.detect_changes(repo, paths)
    top = code_uri(repo)
    indexed_folders, indexed_files = await _tree(ctx, top)
    ours = await _code_files(ctx, repo)
    for entry in changes["deleted"]:
        if entry["file_id"] not in ours:
            continue
        if entry["file_id"] in indexed_files:
            await sources.delete_node(ctx, *indexed_files[entry["file_id"]])
        await ctx.storage.delete_file(entry["file_id"])

    folders = _folder_items(repo, root, paths, source)
    for uri in sorted(set(indexed_folders) - set(folders)):  # left empty
        await sources.delete_node(ctx, uri, indexed_folders[uri])
    await indexing.write_batches(ctx, [
        (0, [("upsert_item", (item,))]) for uri, item in folders.items()
        if uri == top or uri not in indexed_folders])

    changed = [await ctx.storage.register_external_file("code", repo, path)
               for path in changes["added"]]
    changed += [entry["file_id"] for entry in changes["modified"]]
    changed += [f["file_id"] for f in await ctx.storage.list_files(repo, status="pending")]
    registered = {f["file_id"]: f["file_path"] for f in await ctx.storage.list_files(repo)
                  if f["category"] == "code"}
    for file_id in dict.fromkeys(changed):
        if (path := registered.get(file_id)) is None:
            continue
        if language(source, Path(path).relative_to(root).as_posix()) is None:
            await indexing.mark_unsupported(ctx, file_id, path)
        else:
            await _enqueue_file(ctx, file_id)


# --- index_file ---

class _Resolver:
    """Finds the repo file a module name refers to, as Python would from the importing
    file's folder or one above it, up to the repo's root."""

    def __init__(self, root: Path, relative: str):
        self._root = root
        self._folder = PurePosixPath(relative).parent
        self._found: dict[str, str | None] = {}

    def _file(self, folder: PurePosixPath, parts: list[str]) -> str | None:
        base = folder.joinpath(*parts)
        for candidate in ([base.with_name(base.name + ".py"), base / "__init__.py"]
                          if parts else [base / "__init__.py"]):
            path = self._root / candidate
            names = candidate.parts
            if (path.is_file() and path.resolve().is_relative_to(self._root)
                    and not any(n.startswith(".") or n in _SKIP or "#" in n for n in names)):
                return candidate.as_posix()
        return None

    def module(self, name: str) -> str | None:
        """The relative path of the module's file, if it is in the repo."""
        if name not in self._found:
            self._found[name] = self._find(name)
        return self._found[name]

    def _find(self, name: str) -> str | None:
        dots = len(name) - len(name.lstrip("."))
        parts = [p for p in name[dots:].split(".") if p]
        if dots:
            folder = self._folder
            for _ in range(dots - 1):
                if folder == PurePosixPath("."):
                    return None
                folder = folder.parent
            return self._file(folder, parts)
        if not parts:
            return None
        folder = self._folder
        while True:
            if (found := self._file(folder, parts)) is not None:
                return found
            if folder == PurePosixPath("."):
                return None
            folder = folder.parent


def _submodule(module: str, name: str) -> str:
    return module + name if module.endswith(".") else f"{module}.{name}"


def _bindings(parsed: ParsedFile, resolver: _Resolver) -> dict[str, tuple[str, str | None]]:
    """local name -> (file, None) for a module of the repo, or (file, name) for a name
    imported from one."""
    found = {}
    for local, module in parsed["imports"].items():
        name = parsed["imported_names"].get(local)
        if name is not None and (sub := resolver.module(_submodule(module, name))) is not None:
            found[local] = (sub, None)  # from package import module
        elif (path := resolver.module(module)) is not None:
            found[local] = (path, name)
        if name is None and "." in local:  # `import a.b` binds the name a too
            package = local.partition(".")[0]
            if (path := resolver.module(package)) is not None:
                found.setdefault(package, (path, None))
    return found


def _callee(call: str, symbol: Symbol, local: set[str],
            bindings: dict[str, tuple[str, str | None]]) -> tuple[str | None, str] | None:
    """(file, qualname) that a call reaches; file None is this one."""
    parts = call.split(".")
    if parts[0] in ("self", "cls") and len(parts) == 2 and symbol["kind"] == "method":
        method = f"{symbol['qualname'].rpartition('.')[0]}.{parts[1]}"
        return (None, method) if method in local else None
    if call in local:
        return None, call
    for end in range(len(parts), 0, -1):
        head = ".".join(parts[:end])
        if head in bindings:
            path, name = bindings[head]
            rest = ([name] if name else []) + parts[end:]
            return (path, ".".join(rest)) if rest else None
    return None


def _own_lines(first: int, last: int, inner: list[Symbol]) -> list[tuple[int, int]]:
    """The runs of lines first..last that none of inner covers."""
    runs, start = [], first
    for symbol in sorted(inner, key=lambda s: s["start_line"]):
        if symbol["start_line"] > start:
            runs.append((start, symbol["start_line"] - 1))
        start = max(start, symbol["end_line"] + 1)
    if start <= last:
        runs.append((start, last))
    return runs


def _chunks(lines: list[str], runs: list[tuple[int, int]]) -> list[dict]:
    """{text, span} of every 80 lines of the runs, leaving out blank ones."""
    found = []
    for first, last in runs:
        for start in range(first, last + 1, _CHUNK_LINES):
            end = min(start + _CHUNK_LINES - 1, last)
            text = "\n".join(line.removesuffix("\r") for line in lines[start - 1:end])
            if text.strip():
                found.append({"text": text, "span": {"start_line": start, "end_line": end}})
    return found


def _parent(qualname: str) -> str | None:
    return qualname.rpartition(".")[0] or None


async def _indexed_symbols(ctx: Ctx, uri: str) -> list[str]:
    """The symbols under a file item now; only classes have symbols under them."""
    found, todo = [], [uri]
    while todo:
        async for item in indexing.children(ctx, todo.pop()):
            found.append(item["uri"])
            if item["kind"] == "class":
                todo.append(item["uri"])
    return found


def _stale_calls(stale: list[str], live: set[str]) -> list[indexing.Group]:
    """Remove what the new version no longer has. L4 deletes by prefix, so a stale symbol
    that a live one's URI starts with (Foo and FooBar) is blanked instead (see
    sources.delete_node)."""
    groups: list[indexing.Group] = []
    deleted: list[str] = []
    for uri in sorted(stale):
        if any(uri.startswith(prefix) for prefix in deleted):
            continue
        if any(other.startswith(uri) for other in live):
            groups.append((0, sources.tombstone(uri, "code")))
        else:
            groups.append((0, [("delete_items", (uri,))]))
            deleted.append(uri)
    return groups


def _shares_prefix(root: Path, relative: str) -> bool:
    """Whether a sibling's name starts with this file's (a.py and a.py.py, or a folder
    a.py_old): its URIs then start with this file's URI."""
    path = root / relative
    try:
        return any(n != path.name and n.startswith(path.name) for n in os.listdir(path.parent))
    except OSError:
        return True


def _symbol_item(uri: str, file_id: str, lang: str, symbol: Symbol) -> dict:
    qualname, doc = symbol["qualname"], symbol["doc"]
    owner = _parent(qualname)
    summary = symbol["signature"]
    if doc:  # and the docstring's first line
        summary += "\n" + doc.split("\n")[0]
    return {
        "uri": f"{uri}#{qualname}", "module": "code", "kind": symbol["kind"],
        "parent_uri": uri if owner is None else f"{uri}#{owner}", "title": qualname,
        "l0": symbol["signature"], "l1": summary, "file_id": file_id,
        "span": {"start_line": symbol["start_line"], "end_line": symbol["end_line"]},
        "metadata": {"language": lang, "kind": symbol["kind"], "doc": doc}}


def _edges(repo: str, uri: str, symbols: list[Symbol],
           bindings: dict[str, tuple[str, str | None]]) -> tuple[list[dict], list[dict]]:
    """(the edges from the file, the edges from its symbols)."""
    local = {s["qualname"] for s in symbols}

    def edge(src: str, rel: str, dst: str) -> dict:
        return {"src_uri": src, "rel": rel, "dst_uri": dst}

    file_edges = [edge(uri, "imports", code_uri(repo, path))
                  for path in dict.fromkeys(path for path, _ in bindings.values())]
    symbol_edges = []
    for symbol in symbols:
        qualname = symbol["qualname"]
        src, owner = f"{uri}#{qualname}", _parent(qualname)
        # contains: from the file, or from the class that defines it
        (file_edges if owner is None else symbol_edges).append(
            edge(uri if owner is None else f"{uri}#{owner}", "contains", src))
        for rel, names in (("calls", symbol["calls"]), ("inherits", symbol["bases"])):
            for path, name in dict.fromkeys(filter(None, (
                    _callee(called, symbol, local, bindings) for called in names))):
                target = uri if path is None else code_uri(repo, path)
                symbol_edges.append(edge(src, rel, f"{target}#{name}"))
    return file_edges, symbol_edges


async def _locate(ctx: Ctx, info: dict) -> tuple[dict, Path, str] | None:
    """(repo source, its root, relative path) of a registered file; None if no repo has it."""
    if info["category"] != "code":
        return None
    source = await _repo(ctx, info["collection"])
    if source is None:
        return None
    root = indexing.source_root(ctx, source)
    path = Path(info["file_path"])
    if not path.is_relative_to(root):
        return None
    return source, root, path.relative_to(root).as_posix()


async def handle_index_file(ctx: Ctx, payload: dict) -> None:
    """Parse one file and store its items, chunks, edges and AST; its status is set last,
    so that a failure leaves it pending."""
    file_id = payload["file_id"]
    info = await ctx.storage.get_file_info(file_id)
    located = None if info is None else await _locate(ctx, info)
    if located is None:  # deleted or removed since the job was queued
        return
    source, root, relative = located
    lang = language(source, relative)
    if lang is None:
        await indexing.mark_unsupported(ctx, file_id, info["file_path"])
        return
    try:
        data = await ctx.storage.read_file(file_id)
    except StorageNotFoundError:  # deleted from disk; the next index_repo unregisters it
        return
    content_hash = hashlib.sha256(data).hexdigest()
    parsed = parse_python(data)
    symbols = parsed["symbols"]
    lines = data.decode("utf-8", errors="replace").removeprefix("\ufeff").split("\n")

    repo = source["name"]
    uri = code_uri(repo, relative)
    folder = PurePosixPath(relative).parent
    parent = code_uri(repo) if folder == PurePosixPath(".") else code_uri(repo, folder.as_posix())
    inner: dict[str | None, list[Symbol]] = {}
    for symbol in symbols:
        inner.setdefault(_parent(symbol["qualname"]), []).append(symbol)

    # The chunks of the file (what is outside its symbols) and of each symbol (what is
    # outside the symbols it defines), embedded together.
    own = {None: _chunks(lines, _own_lines(1, len(lines), inner.get(None, [])))}
    for symbol in symbols:
        own[symbol["qualname"]] = _chunks(lines, _own_lines(
            symbol["start_line"], symbol["end_line"], inner.get(symbol["qualname"], [])))
    vectors = iter(await indexing.embed_texts(
        ctx, [chunk["text"] for chunks in own.values() for chunk in chunks]))
    for chunks in own.values():
        for chunk in chunks:
            chunk["embedding"] = next(vectors)

    def size(chunks):
        return sum(8 * len(c["text"]) + 6 * ctx.embedder.dim for c in chunks)

    doc = parsed["doc"]
    file_item = {
        "uri": uri, "module": "code", "kind": "file", "parent_uri": parent,
        "title": PurePosixPath(relative).name,
        "l0": doc.split("\n")[0] if doc else PurePosixPath(relative).name,
        "l1": "\n".join(s["signature"] for s in symbols), "file_id": file_id,
        "metadata": {"language": lang}}
    groups: list[indexing.Group] = []
    previous = await ctx.storage.get_item(uri)
    if previous is None or previous["kind"] == "removed":
        # A new file is in the tree before its symbols are, so that a job that fails half
        # way leaves nothing that the next scan cannot find. No hash: there is no AST yet.
        groups.append((0, [("upsert_item", (file_item,))]))
    for symbol in symbols:
        item = _symbol_item(uri, file_id, lang, symbol)
        groups.append((size(own[symbol["qualname"]]) + 8 * len(symbol["doc"] or ""), [
            ("upsert_item", (item,)),
            ("replace_chunks", (item["uri"], own[symbol["qualname"]]))]))

    # After the new symbols are written, the ones that are gone.
    live = {f"{uri}#{s['qualname']}" for s in symbols}
    stale = [old for old in await _indexed_symbols(ctx, uri) if old not in live]
    groups += _stale_calls(stale, live)

    file_edges, symbol_edges = _edges(
        repo, uri, symbols, _bindings(parsed, _Resolver(root, relative)))
    if _shares_prefix(root, relative):
        # Replacing by the prefix uri would take a sibling's edges, so the file's own are
        # only added; an import that went away keeps its edge until the file is deleted.
        edge_calls = [("replace_edges_from", (uri + "#", symbol_edges)),
                      ("add_edges", (file_edges,))]
    else:
        edge_calls = [("replace_edges_from", (uri, file_edges + symbol_edges))]
    # Last, in one batch: the file item with its hash, the edges, the AST and the status.
    groups.append((size(own[None]) + _EDGE_BYTES * (len(file_edges) + len(symbol_edges))
                   + _NODE_BYTES * parsed["node_count"], [
        ("upsert_item", ({**file_item, "content_hash": content_hash},)),
        ("replace_chunks", (uri, own[None])),
        *edge_calls,
        ("save_ast", (file_id, lang, content_hash, parsed["ast"]),
         {"has_errors": parsed["has_errors"], "node_count": parsed["node_count"]}),
        ("update_file_status", (file_id, "indexed", content_hash))]))
    await indexing.write_batches(ctx, groups)

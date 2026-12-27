"""The tools that read the code graph: code_symbol and code_overview."""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

from agentknow.app.budget import estimate_tokens, fit_list, truncate_text
from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.core.retrieval import clip
from agentknow.core.uri import parse_uri
from agentknow.modules import generic, indexing

_SYMBOLS = ("class", "function", "method")
_HASH_TOKENS = 40  # file_hash, with its key
_EDGES = 200  # per relation; more would not fit a budget

Relation = Literal["callers", "callees", "references", "imports", "inherits"]
# relation -> (the edge's rel, its direction from the symbol)
_RELATIONS = {
    "callers": ("calls", "in"),
    "callees": ("calls", "out"),
    "references": ("references", "in"),
    "imports": ("imports", "out"),
    "inherits": ("inherits", "out"),
}


def _code_uri(uri: str) -> str | None:
    """The fragment of a code URI; anything else is INVALID_ARGUMENT."""
    parsed = parse_uri(uri)
    if parsed.scheme != "code":
        raise ToolError("INVALID_ARGUMENT", f"not a code URI: {uri[:200]!r}")
    return parsed.fragment


# --- code_symbol ---

class CodeSymbolParams(BaseModel):
    uri: str
    relations: list[Relation] = ["callers", "callees"]
    depth: int = Field(1, ge=1, le=3)


async def _related(ctx: Ctx, uri: str, relation: str, depth: int,
                   max_tokens: int) -> tuple[list[dict], bool]:
    """([{uri, l0}] nearest first, whether any were left out). An edge may lead to a name
    that is no item (any more): it is left out, and so is the symbol itself (a cycle).
    Imports are its file's: only files import (Ruling L20)."""
    rel, direction = _RELATIONS[relation]
    start = uri.partition("#")[0] if relation == "imports" else uri
    edges = await ctx.storage.get_neighbors(
        start, rel=rel, direction=direction, depth=depth, limit=_EDGES)
    end = "src_uri" if direction == "in" else "dst_uri"
    found: list[dict] = []
    for other in dict.fromkeys(edge[end] for edge in edges):
        if other in (uri, start):
            continue
        item = await generic.live_item(ctx, other)
        if item is None:
            continue
        found.append({"uri": other, "l0": clip(item["l0"])})
        if fit_list(found, max_tokens)[1]:
            return found[:-1], True
    return found, len(edges) == _EDGES


async def code_symbol(ctx: Ctx, params: CodeSymbolParams) -> dict:
    not_a_symbol = ToolError(
        "INVALID_ARGUMENT", f"not a symbol: {params.uri[:200]!r}",
        "符號的 URI 形如 code://repo/path.py#Class.method；檔案或目錄請用 code_overview")
    if not _code_uri(params.uri):
        raise not_a_symbol
    item = await generic.existing_item(ctx, params.uri)
    if item["kind"] not in _SYMBOLS:
        raise not_a_symbol

    budget = ctx.config.budget.max_tokens
    # The signature and the docstring take at most a quarter each.
    signature, signature_end = truncate_text(item["l0"] or "", budget // 4)
    doc, doc_end = item["metadata"].get("doc"), None
    if doc:
        doc, doc_end = truncate_text(doc, budget // 4)
    truncated = signature_end is not None or doc_end is not None
    # The relations take at most half, what one leaves going to the next; the source takes
    # all that is then left.
    wanted = list(dict.fromkeys(params.relations))
    relations, room, used = {}, budget // 2, 0
    for number, relation in enumerate(wanted):
        found, cut = await _related(
            ctx, params.uri, relation, params.depth, room // (len(wanted) - number))
        size = estimate_tokens(json.dumps(found, ensure_ascii=False))
        room, used = max(room - size, 0), used + size
        relations[relation] = found
        truncated |= cut
    head = estimate_tokens(signature) + estimate_tokens(doc or "") + _HASH_TOKENS
    data = await ctx.storage.read_file(item["file_id"])
    source, source_end = truncate_text(generic.code_source(data, item), budget - used - head)
    return {
        "symbol": {"uri": params.uri, "signature": signature, "doc": doc,
                   "span": item["span"], "source": source,
                   # code_edit's expected_hash: the file as the source was read from it
                   "file_hash": hashlib.sha256(data).hexdigest()},
        "relations": relations, "truncated": truncated or source_end is not None}


# --- code_overview ---

class CodeOverviewParams(BaseModel):
    uri: str


async def _symbols_in_order(ctx: Ctx, uri: str):
    found = [item async for item in indexing.children(ctx, uri)]
    for item in sorted(found, key=lambda i: (i["span"] or {}).get("start_line", 0)):
        yield item


async def code_overview(ctx: Ctx, params: CodeOverviewParams) -> dict:
    if _code_uri(params.uri) is not None:
        raise ToolError("INVALID_ARGUMENT", "code_overview takes a repo, directory or file",
                        "符號請用 code_symbol")
    top = await generic.existing_item(ctx, params.uri)
    of_file = top["kind"] == "file"
    children = _symbols_in_order if of_file else indexing.children

    # Level by level, so that what the budget cuts is the deepest.
    tree: list[dict] = []
    level = [(params.uri, tree)]
    depth, size, truncated = 0, 0, False
    limit = ctx.config.budget.max_tokens
    while level and not truncated and (of_file or depth < 2):
        deeper = []
        for uri, nodes in level:
            async for item in children(ctx, uri):
                if item["kind"] == "removed":
                    continue
                node = {"uri": item["uri"], "kind": item["kind"], "l0": clip(item["l0"]),
                        "children": []}
                size += estimate_tokens(json.dumps(node, ensure_ascii=False) + ", ")
                if size > limit and tree:  # the first is kept, as fit_list does
                    truncated = True
                    break
                nodes.append(node)
                deeper.append((item["uri"], node["children"]))
            if truncated:
                break
        level, depth = deeper, depth + 1
    return {"uri": params.uri, "tree": tree, "truncated": truncated}


_TOOLS = (
    (code_symbol, CodeSymbolParams,
     "A function, class or method: signature, docstring, source, and what calls it or what "
     "it calls (depth 1-3); relations may also ask for imports (its file's) and inherits "
     "(a class's superclasses in the repo). references is not populated in this version "
     "and always comes back empty. If truncated, read it with level=l2 for the whole source. "
     "file_hash is the SHA-256 of its file, code_edit's expected_hash."),
    (code_overview, CodeOverviewParams,
     "The shape of a repo or directory (two levels), or every symbol of a file with its "
     "signature. If truncated, ask about a directory or file further down."),
)


def register(registry: ToolRegistry) -> None:
    for handler, params, description in _TOOLS:
        registry.register(ToolSpec(
            handler.__name__, description, params, handler, frozenset({"agent"}), "code"))

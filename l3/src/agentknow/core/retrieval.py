"""Search over every module: full text and vectors, merged by reciprocal rank (D6)."""

import asyncio
from typing import Literal, TypedDict

from agentknow.app.pipeline import Ctx

_RRF_K = 60
_CANDIDATES_PER_HIT = 3
_CLIP = 300


class SearchHit(TypedDict):
    uri: str
    module: str
    title: str | None
    l0: str | None
    score: float
    snippet: str


def clip(text: str | None) -> str | None:
    """A hit or a listing is a summary; an item's own text can be any length."""
    return None if text is None else text[:_CLIP]


async def _ranked(search, query, modules: list[str] | None, prefix: str | None,
                  limit: int) -> list[dict]:
    """One method's chunks, best first. L4 filters by one module at a time."""
    found = await asyncio.gather(*(
        search(query, module=module, uri_prefix=prefix, limit=limit)
        for module in (modules if modules is not None else [None])))
    chunks = [chunk for part in found for chunk in part]
    chunks.sort(key=lambda chunk: -chunk["score"])
    return chunks[:limit]


def _fuse(rankings: list[list[dict]]) -> list[tuple[str, float, str]]:
    """(item uri, score, text of its best chunk), best first. An item counts once in each
    ranking, at its best rank."""
    scores: dict[str, float] = {}
    best: dict[str, tuple[int, str]] = {}  # uri -> (rank, chunk text)
    for chunks in rankings:
        texts: dict[str, str] = {}  # in rank order
        for chunk in chunks:
            texts.setdefault(chunk["item_uri"], chunk["text"])
        for rank, (uri, text) in enumerate(texts.items(), start=1):
            scores[uri] = scores.get(uri, 0.0) + 1 / (_RRF_K + rank)
            if uri not in best or rank < best[uri][0]:
                best[uri] = (rank, text)
    return [(uri, scores[uri], best[uri][1]) for uri in sorted(scores, key=lambda u: -scores[u])]


def _matches(item: dict, filters: dict) -> bool:
    values = {"kind": item["kind"], "language": item["metadata"].get("language")}
    return all(values[key] == wanted for key, wanted in filters.items())


async def hybrid_search(
    ctx: Ctx,
    query: str,
    *,
    modules: list[str] | None,
    scope: str | None,
    mode: Literal["hybrid", "exact"],
    filters: dict | None,
    limit: int,
) -> list[SearchHit]:
    """modules=None searches all of them; filters may name kind and language."""
    if modules == []:
        return []
    prefix = scope or None
    candidates = limit * _CANDIDATES_PER_HIT
    searches = [_ranked(ctx.storage.search_fts, query, modules, prefix, candidates)]
    if mode == "hybrid":
        [vector] = await ctx.embedder.embed([query])
        searches.append(_ranked(ctx.storage.search_vector, vector, modules, prefix, candidates))
    hits: list[SearchHit] = []
    ranked = _fuse(await asyncio.gather(*searches))
    for start in range(0, len(ranked), limit):  # limit at a time: concurrent, but bounded
        part = ranked[start:start + limit]
        items = await asyncio.gather(*(ctx.storage.get_item(uri) for uri, _, _ in part))
        for (uri, score, text), item in zip(part, items):
            # None: deleted just now. "removed": see sources.delete_node.
            if item is None or item["kind"] == "removed" or not _matches(item, filters or {}):
                continue
            hits.append(SearchHit(
                uri=uri, module=item["module"], title=clip(item["title"]), l0=clip(item["l0"]),
                score=score, snippet=clip(text)))
            if len(hits) == limit:
                return hits
    return hits

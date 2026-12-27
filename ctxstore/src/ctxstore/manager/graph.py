"""The relation graph between URIs."""

import json
from typing import Literal

from ctxstore.manager.messages import to_json
from ctxstore.registry import method

_REQUIRED = ("src_uri", "dst_uri", "rel")
_MAX_DEPTH = 3
# How an edge e touches a walked node w, per direction.
_TOUCHES = {
    "out": "e.src_uri = w.node",
    "in": "e.dst_uri = w.node",
    "both": "(e.src_uri = w.node OR e.dst_uri = w.node)",
}


def _edge_rows(edges: list[dict]) -> list[tuple]:
    if not isinstance(edges, list):
        raise ValueError(f"edges must be a list, not {type(edges).__name__}")
    return [_edge_row(edge) for edge in edges]


def _edge_row(edge: dict) -> tuple:
    if not isinstance(edge, dict):
        raise ValueError(f"each edge must be an object, not {type(edge).__name__}")
    missing = [key for key in _REQUIRED if not edge.get(key)]
    unknown = [key for key in edge if key not in (*_REQUIRED, "metadata")]
    if missing or unknown:
        raise ValueError(f"invalid edge: missing {missing}, unknown {unknown}")
    if not all(isinstance(edge[key], str) for key in _REQUIRED):
        raise ValueError(f"invalid edge: {', '.join(_REQUIRED)} must be strings")
    metadata = edge.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("edge metadata must be an object")
    text = to_json(metadata or {})
    return (*(edge[key] for key in _REQUIRED), text)


class GraphMixin:
    @method("idempotent")
    def add_edges(self, edges: list[dict]) -> None:
        """Insert edges; one that already exists gets the new metadata."""
        rows = _edge_rows(edges)
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO edges(src_uri, dst_uri, rel, metadata) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(src_uri, rel, dst_uri) DO UPDATE SET metadata = excluded.metadata",
                rows,
            )

    @method("idempotent")
    def replace_edges_from(self, src_uri_prefix: str, edges: list[dict]) -> None:
        """Delete every edge starting under the prefix, then add the given ones."""
        if not isinstance(src_uri_prefix, str) or not src_uri_prefix:
            raise ValueError("src_uri_prefix must be a non-empty string")
        with self._write() as conn:
            # Literal prefix match (plan D11).
            conn.execute(
                "DELETE FROM edges WHERE substr(src_uri, 1, length(?)) = ?",
                (src_uri_prefix, src_uri_prefix),
            )
            self.add_edges(edges)

    @method("read")
    def get_neighbors(
        self,
        uri: str,
        *,
        rel: str | None = None,
        direction: Literal["out", "in", "both"] = "out",
        depth: int = 1,
        limit: int = 100,
    ) -> list[dict]:
        """The edges within `depth` hops of uri, nearest first."""
        if direction not in _TOUCHES:
            raise ValueError(f"invalid direction: {direction!r}")
        if not 1 <= depth <= _MAX_DEPTH:
            raise ValueError(f"depth must be between 1 and {_MAX_DEPTH}")
        if limit < 1:
            raise ValueError("limit must be at least 1")
        touches = _TOUCHES[direction]
        if rel is not None:
            # With two ends to match, the unary + stops the planner from preferring a
            # temporary index on rel over the two edge indexes.
            touches += f" AND {'+' if direction == 'both' else ''}e.rel = :rel"
        other_end = {
            "out": "e.dst_uri",
            "in": "e.src_uri",
            "both": "CASE WHEN e.src_uri = w.node THEN e.dst_uri ELSE e.src_uri END",
        }[direction]
        # walk holds the nodes fewer than `depth` hops away; CROSS JOIN keeps it the outer
        # loop, so that edges are always found through an index.
        rows = self._conn().execute(
            "WITH RECURSIVE walk(node, hops) AS ("
            "  SELECT :uri, 0"
            "  UNION"
            f"  SELECT {other_end}, w.hops + 1 FROM walk w CROSS JOIN edges e ON {touches}"
            "  WHERE w.hops < :depth - 1"
            ")"
            " SELECT e.src_uri, e.dst_uri, e.rel, e.metadata"
            f" FROM walk w CROSS JOIN edges e ON {touches}"
            " GROUP BY e.src_uri, e.rel, e.dst_uri"
            " ORDER BY min(w.hops), e.src_uri, e.rel, e.dst_uri LIMIT :limit",
            {"uri": uri, "rel": rel, "depth": depth, "limit": limit},
        ).fetchall()
        return [{**dict(row), "metadata": json.loads(row["metadata"])} for row in rows]

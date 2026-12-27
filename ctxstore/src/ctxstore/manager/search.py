"""Chunks and the two ways of finding them: FTS5 and sqlite-vec."""

import json
import math
import sqlite3
import struct

from ctxstore.errors import StorageNotFoundError
from ctxstore.manager.messages import to_json
from ctxstore.registry import method
from ctxstore.tokenize import fts_query, tokenize

_VEC_MAX_K = 4096  # sqlite-vec refuses a larger k


def delete_chunks(conn: sqlite3.Connection, where: str, params: tuple) -> None:
    """Delete the matching chunks and their FTS and vector rows, inside the caller's transaction."""
    rows = conn.execute(f"SELECT id, tokens FROM chunks WHERE {where}", params).fetchall()
    for row in rows:
        # External-content FTS needs the old values to remove a row.
        conn.execute(
            "INSERT INTO chunks_fts(chunks_fts, rowid, tokens) VALUES ('delete', ?, ?)",
            (row["id"], row["tokens"]),
        )
        conn.execute("DELETE FROM chunks_vec WHERE rowid = ?", (row["id"],))
        conn.execute("DELETE FROM chunks WHERE id = ?", (row["id"],))


def _hits(rows: list, uri_prefix: str | None, limit: int) -> list[dict]:
    if uri_prefix is not None:
        rows = [row for row in rows if row["item_uri"].startswith(uri_prefix)]
    return [
        {**dict(row), "span": json.loads(row["span"]) if row["span"] is not None else None}
        for row in rows[:limit]
    ]


def _fetch_count(uri_prefix: str | None, limit: int) -> int:
    """How many rows to ask for, given that the prefix filter runs afterwards."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return limit if uri_prefix is None else limit * 4


class SearchMixin:
    def _tokenize(self, text: str) -> str:
        return tokenize(text, self._tokenizer)

    def _pack_vector(self, embedding: list[float]) -> bytes:
        if not isinstance(embedding, list):
            raise ValueError(f"embedding must be a list, not {type(embedding).__name__}")
        if len(embedding) != self.embedding_dim:
            raise ValueError(
                f"embedding has {len(embedding)} values, expected {self.embedding_dim}"
            )
        try:
            if not all(math.isfinite(value) for value in embedding):
                raise ValueError("embedding values must be finite")
            return struct.pack(f"{self.embedding_dim}f", *embedding)
        except (TypeError, OverflowError, struct.error) as error:
            raise ValueError(f"invalid embedding: {error}") from None

    @method("idempotent")
    def replace_chunks(self, item_uri: str, chunks: list[dict]) -> None:
        """Replace all chunks of an existing item; each chunk is {text, span, embedding}.

        A chunk whose embedding is None gets no vector row: only search_fts finds it.
        """
        # Build every row before writing, so a bad chunk leaves the old ones in place.
        if not isinstance(chunks, list):
            raise ValueError(f"chunks must be a list, not {type(chunks).__name__}")
        rows = []
        for chunk in chunks:
            if (not isinstance(chunk, dict) or not isinstance(chunk.get("text"), str)
                    or "embedding" not in chunk):
                raise ValueError("each chunk needs a text string and an embedding")
            span = chunk.get("span")
            rows.append((
                chunk["text"],
                self._tokenize(chunk["text"]),
                None if span is None else to_json(span),
                None if chunk["embedding"] is None else self._pack_vector(chunk["embedding"]),
            ))
        with self._write() as conn:
            item = conn.execute("SELECT module FROM items WHERE uri = ?", (item_uri,)).fetchone()
            if item is None:
                raise StorageNotFoundError(f"item not found: {item_uri}")
            delete_chunks(conn, "item_uri = ?", (item_uri,))
            for ord_, (text, tokens, span, vector) in enumerate(rows):
                chunk_id = conn.execute(
                    "INSERT INTO chunks(item_uri, module, ord, text, tokens, span)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (item_uri, item["module"], ord_, text, tokens, span),
                ).lastrowid
                conn.execute(
                    "INSERT INTO chunks_fts(rowid, tokens) VALUES (?, ?)", (chunk_id, tokens)
                )
                if vector is not None:
                    conn.execute(
                        "INSERT INTO chunks_vec(rowid, embedding, module) VALUES (?, ?, ?)",
                        (chunk_id, vector, item["module"]),
                    )

    @method("read")
    def search_fts(
        self,
        query: str,
        *,
        module: str | None = None,
        uri_prefix: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        count = _fetch_count(uri_prefix, limit)
        match = fts_query(query, self._tokenizer)
        if match is None:
            return []
        sql = (
            "SELECT c.id AS chunk_id, c.item_uri, -bm25(chunks_fts) AS score, c.text, c.span"
            " FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid WHERE chunks_fts MATCH ?"
        )
        params: list = [match]
        if module is not None:
            sql += " AND c.module = ?"
            params.append(module)
        sql += " ORDER BY score DESC, c.id LIMIT ?"
        return _hits(self._conn().execute(sql, (*params, count)).fetchall(), uri_prefix, limit)

    @method("read")
    def search_vector(
        self,
        embedding: list[float],
        *,
        module: str | None = None,
        uri_prefix: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        count = min(_fetch_count(uri_prefix, limit), _VEC_MAX_K)
        knn = "SELECT rowid, distance FROM chunks_vec WHERE embedding MATCH ? AND k = ?"
        params: list = [self._pack_vector(embedding), count]
        if module is not None:
            knn += " AND module = ?"
            params.append(module)
        rows = self._conn().execute(
            f"WITH knn AS ({knn})"
            " SELECT c.id AS chunk_id, c.item_uri, -knn.distance AS score, c.text, c.span"
            " FROM knn JOIN chunks c ON c.id = knn.rowid ORDER BY knn.distance, c.id",
            params,
        ).fetchall()
        return _hits(rows, uri_prefix, limit)

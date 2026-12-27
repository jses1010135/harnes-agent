"""Index objects: items, their full contents, and the tree they form."""

import json

from ctxstore.errors import StorageNotFoundError
from ctxstore.manager.search import delete_chunks
from ctxstore.registry import method

_REQUIRED = ("uri", "module", "kind")
_COLUMNS = (*_REQUIRED, "parent_uri", "title", "l0", "l1", "file_id", "span", "content_hash",
            "metadata")


def _item(row) -> dict:
    item = dict(row)
    item["span"] = json.loads(item["span"]) if item["span"] is not None else None
    item["metadata"] = json.loads(item["metadata"])
    return item


def _under(column: str) -> str:
    """Literal prefix match (plan D11); takes the prefix twice as parameters."""
    return f"substr({column}, 1, length(?)) = ?"


class IndexMixin:
    @method("idempotent")
    def upsert_item(self, item: dict) -> None:
        """Insert or wholly replace an item; optional keys that are absent become empty."""
        if not isinstance(item, dict):
            raise ValueError(f"item must be an object, not {type(item).__name__}")
        missing = [key for key in _REQUIRED if not item.get(key)]
        unknown = [key for key in item if key not in _COLUMNS]
        if missing or unknown:
            raise ValueError(f"invalid item: missing {missing}, unknown {unknown}")
        if not isinstance(item["uri"], str):
            raise ValueError("uri must be a string")
        if item.get("metadata") is not None and not isinstance(item["metadata"], dict):
            raise ValueError("metadata must be an object")
        values = {key: item.get(key) for key in _COLUMNS}
        if values["span"] is not None:
            values["span"] = json.dumps(values["span"], ensure_ascii=False, allow_nan=False)
        values["metadata"] = json.dumps(values["metadata"] or {}, ensure_ascii=False, allow_nan=False)
        updates = ", ".join(f"{key} = excluded.{key}" for key in _COLUMNS[1:])
        with self._write() as conn:
            conn.execute(
                f"INSERT INTO items({', '.join(_COLUMNS)})"
                f" VALUES ({', '.join('?' * len(_COLUMNS))})"
                f" ON CONFLICT(uri) DO UPDATE SET {updates},"
                " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')",
                tuple(values.values()),
            )
            # Chunks carry a copy of the module, which the search filters use.
            stale = conn.execute(
                "SELECT id FROM chunks WHERE item_uri = ? AND module <> ?",
                (values["uri"], values["module"]),
            ).fetchall()
            for row in stale:
                for sql in ("UPDATE chunks SET module = ? WHERE id = ?",
                            "UPDATE chunks_vec SET module = ? WHERE rowid = ?"):
                    conn.execute(sql, (values["module"], row["id"]))

    @method("read")
    def get_item(self, uri: str) -> dict | None:
        row = self._conn().execute("SELECT * FROM items WHERE uri = ?", (uri,)).fetchone()
        return _item(row) if row else None

    @method("read")
    def list_children(
        self, parent_uri: str | None, *, limit: int = 100, cursor: str | None = None
    ) -> dict:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        sql = "SELECT * FROM items WHERE parent_uri IS ?"
        params: list = [parent_uri]
        if cursor is not None:
            sql += " AND uri > ?"
            params.append(cursor)
        # One extra row tells whether there is another page.
        rows = self._conn().execute(sql + " ORDER BY uri LIMIT ?", (*params, limit + 1)).fetchall()
        items = [_item(row) for row in rows[:limit]]
        return {"items": items, "next_cursor": items[-1]["uri"] if len(rows) > limit else None}

    @method("idempotent")
    def delete_items(self, uri_prefix: str) -> int:
        """Delete everything under the prefix; returns the number of items deleted."""
        if not uri_prefix:
            raise ValueError("uri_prefix must not be empty")
        prefix = (uri_prefix, uri_prefix)
        with self._write() as conn:
            delete_chunks(conn, _under("item_uri"), prefix)
            conn.execute(f"DELETE FROM contents WHERE {_under('uri')}", prefix)
            conn.execute(
                f"DELETE FROM edges WHERE {_under('src_uri')} OR {_under('dst_uri')}", prefix * 2
            )
            return conn.execute(f"DELETE FROM items WHERE {_under('uri')}", prefix).rowcount

    @method("idempotent")
    def save_content(self, uri: str, body: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO contents(uri, body) VALUES (?, ?)"
                " ON CONFLICT(uri) DO UPDATE SET body = excluded.body",
                (uri, body),
            )

    @method("read")
    def read_content(self, uri: str, *, offset: int = 0, length: int | None = None) -> str:
        """Slice by characters."""
        if offset < 0 or (length is not None and length < 0):
            raise ValueError("offset and length must not be negative")
        row = self._conn().execute("SELECT body FROM contents WHERE uri = ?", (uri,)).fetchone()
        if row is None:
            raise StorageNotFoundError(f"no content: {uri}")
        # Sliced here because SQLite's substr stops at a NUL character.
        return row["body"][offset : None if length is None else offset + length]

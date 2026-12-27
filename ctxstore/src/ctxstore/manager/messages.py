"""Conversation messages and read-only SQL."""

import json
import re
import sqlite3

from ctxstore.errors import StorageReadOnlyViolation
from ctxstore.registry import method

_TRANSIENT = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT)

MESSAGE_COLUMNS = "id, session_id, role, content, scope, kind, consolidated, metadata, created_at"

_METADATA_KEY = re.compile(r"[A-Za-z0-9_]+")


def to_json(value) -> str:
    """JSON text of a caller's value; ValueError if it has no JSON form."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, OverflowError, RecursionError) as error:
        raise ValueError(f"not JSON serialisable: {error}") from None


def metadata_conditions(metadata_filter: dict) -> tuple[str, list]:
    """SQL (" AND ..." per entry) and parameters matching the metadata column's keys."""
    if not isinstance(metadata_filter, dict):
        raise ValueError("metadata filter must be an object")
    sql, params = "", []
    for key, value in metadata_filter.items():
        if not isinstance(key, str) or not _METADATA_KEY.fullmatch(key):
            raise ValueError(f"invalid metadata key: {key!r}")
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"metadata filter value of {key} must be a string or number")
        sql += " AND json_extract(metadata, '$.' || ?) = ?"
        params += (key, value)
    return sql, params


def message_row(row: sqlite3.Row) -> dict:
    return {**dict(row), "metadata": json.loads(row["metadata"])}


class MessagesMixin:
    @method("write")
    def save_message(
        self,
        session_id: str | None,
        role: str,
        content: str,
        *,
        scope: str | None = None,
        kind: str = "message",
        metadata: dict | None = None,
    ) -> int:
        if scope is None:
            scope = f"session:{session_id}"
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO messages(session_id, role, content, scope, kind, metadata)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, role, content, scope, kind, to_json(metadata or {})),
            )
            return cursor.lastrowid

    @method("read")
    def get_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        """The latest `limit` messages of the session, oldest first."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        rows = self._conn().execute(
            f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [message_row(row) for row in reversed(rows)]

    @method("read")
    def execute_query(self, sql: str, params: list = []) -> list[dict]:
        """Run a single SELECT on a query-only connection."""
        statement = sql.strip().rstrip("; \t\r\n")
        if not statement.lower().startswith("select") or ";" in statement:
            raise StorageReadOnlyViolation("execute_query only allows a single SELECT statement")
        try:
            rows = self._query_only_conn().execute(statement, params).fetchall()
        except sqlite3.Error as error:
            # Transient failures say nothing about the statement; the caller may retry them.
            # Errors raised by the sqlite3 module itself have no code; extended codes keep the
            # primary code in the low byte.
            code = getattr(error, "sqlite_errorcode", None)
            if code is not None and code & 0xFF in _TRANSIENT:
                raise
            raise ValueError(str(error)) from error
        return [dict(row) for row in rows]

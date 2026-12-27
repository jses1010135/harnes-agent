"""The two kinds of database (D10), each connection read only (D11).

An adapter opens a connection per call and runs it on a thread. Its errors are ToolErrors,
and a connection failure never passes on the driver's text, which may quote the DSN.
"""

import asyncio
import base64
import datetime
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Protocol, TypedDict

import psycopg

from agentknow.app.errors import ToolError
from agentknow.config import ServerConfig

log = logging.getLogger(__name__)

_PING_TIMEOUT = 5.0
_INTROSPECT_TIMEOUT = 300.0  # well inside the 600 s after which L4 takes a job back
_MAX_CHARS = 8000  # of a result, when the caller names no budget
# SQLite refuses a longer string or blob: a few times the budget, but never so little that
# an ordinary long text (or the schema itself) is refused.
_SQLITE_MIN_LENGTH = 1_000_000


class Column(TypedDict):
    name: str
    type: str
    nullable: bool


class TableInfo(TypedDict):
    schema: str
    name: str
    columns: list[Column]


class DBAdapter(Protocol):
    name: str
    dialect: str

    async def ping(self) -> bool: ...

    async def introspect(self) -> list[TableInfo]: ...

    async def query(self, q: str, max_rows: int, timeout: float,
                    max_chars: int = ...) -> dict: ...


def _json_value(value):
    """A column's value as JSON can carry it."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {str(key): _json_value(part) for key, part in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(part) for part in value]
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)  # Decimal, UUID, timedelta and whatever else the driver gives


def _result(cursor, max_rows: int, max_chars: int, batch: int) -> dict:
    """The rows, read a few at a time and no further than the one that passes max_chars,
    so that a large result is never all in memory."""
    rows: list[list] = []
    size = 0
    while len(rows) <= max_rows and size <= max_chars:
        fetched = cursor.fetchmany(min(batch, max_rows + 1 - len(rows)))
        if not fetched:
            break
        for row in fetched:
            rows.append([_json_value(value) for value in row])
            size += len(json.dumps(rows[-1], ensure_ascii=False))
            if size > max_chars:
                break
    return {"columns": [column[0] for column in cursor.description], "rows": rows[:max_rows],
            "truncated": len(rows) > max_rows or size > max_chars}


def _unavailable(name: str, why: str = "cannot be reached") -> ToolError:
    return ToolError("SOURCE_UNAVAILABLE", f"database {name} {why}",
                     "請確認資料庫已啟動，且連線字串正確")


def _timed_out() -> ToolError:
    return ToolError("TIMEOUT", "the query ran too long")


async def _on_thread(work: Callable, cancel: Callable[[], None]):
    """work() on a thread; cancel() tells it to stop if the caller gives up."""
    try:
        return await asyncio.to_thread(work)
    except asyncio.CancelledError:
        cancel()
        raise


class _Adapter:
    async def ping(self) -> bool:
        try:
            await self.query("select 1", 1, _PING_TIMEOUT)
        except ToolError:
            return False
        return True


# --- SQLite ---

# What a reading statement asks SQLite for; anything else (writes, ATTACH, PRAGMA, BEGIN)
# is denied. FTS5 reads data_version while it is queried.
_SQLITE_READS = frozenset({
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE})
_SQLITE_DOWN = ("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_CANTOPEN", "SQLITE_IOERR",
                "SQLITE_CORRUPT", "SQLITE_NOTADB", "SQLITE_PERM", "SQLITE_PROTOCOL")


def _authorize(action, first, second, database, trigger) -> int:
    if action in _SQLITE_READS or (action == sqlite3.SQLITE_PRAGMA and first == "data_version"
                                   and second is None):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class SqliteAdapter(_Adapter):
    dialect = "sqlite"

    def __init__(self, name: str, path: str):
        self.name = name
        self.path = path

    async def _run(self, work: Callable[[sqlite3.Connection], object], timeout: float):
        stop = threading.Event()
        deadline = time.monotonic() + timeout

        def interrupted() -> bool:
            return stop.is_set() or time.monotonic() > deadline

        def run():
            try:
                uri = Path(self.path).resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as conn:
                    conn.text_factory = lambda data: data.decode("utf-8", "replace")
                    conn.execute("PRAGMA query_only=ON")
                    conn.set_progress_handler(interrupted, 1000)
                    return work(conn)
            except sqlite3.Error as error:
                raise self._error(error) from None

        return await _on_thread(run, stop.set)

    def _error(self, error: sqlite3.Error) -> ToolError:
        code = getattr(error, "sqlite_errorname", None) or ""
        if code == "SQLITE_INTERRUPT":
            return _timed_out()
        if code == "SQLITE_TOOBIG":
            return ToolError("INVALID_ARGUMENT", "a value is too large to return",
                             "超過長度上限的儲存值連讀取都會失敗（substr()、length()、LIKE 也一樣），"
                             "這個欄位無法透過 db_query 讀取，請改查其他欄位；"
                             "若是算出來的值，請縮短它")
        if code.startswith(("SQLITE_AUTH", "SQLITE_READONLY")):
            return ToolError("READONLY_VIOLATION", "the database is read only")
        if code.startswith(_SQLITE_DOWN):
            log.warning("database %s: %s", self.name, code)
            return _unavailable(self.name)
        return ToolError("INVALID_ARGUMENT", str(error))

    async def query(self, q: str, max_rows: int, timeout: float,
                    max_chars: int = _MAX_CHARS) -> dict:
        def work(conn):
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max(4 * max_chars, _SQLITE_MIN_LENGTH))
            conn.set_authorizer(_authorize)
            cursor = conn.execute(q)  # sqlite3 refuses more than one statement
            if cursor.description is None:
                raise ToolError("INVALID_ARGUMENT", "the statement returns no rows")
            return _result(cursor, max_rows, max_chars, batch=1)

        return await self._run(work, timeout)

    async def introspect(self) -> list[TableInfo]:
        def work(conn):
            names = conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name").fetchall()
            tables = []
            for (name,) in names:
                try:
                    columns = conn.execute(
                        'SELECT name, type, "notnull" FROM pragma_table_info(?)',
                        (name,)).fetchall()
                except sqlite3.OperationalError as error:  # e.g. a view of a dropped table
                    if getattr(error, "sqlite_errorname", "") != "SQLITE_ERROR":
                        raise
                    log.warning("not indexed: %r of database %s: %s", name, self.name, error)
                    continue
                tables.append(TableInfo(schema="main", name=name, columns=[
                    Column(name=column, type=kind, nullable=not notnull)
                    for column, kind, notnull in columns]))
            return tables

        return await self._run(work, _INTROSPECT_TIMEOUT)


# --- PostgreSQL ---

_PG_COLUMNS = """
SELECT table_schema, table_name, column_name, data_type, is_nullable
FROM information_schema.columns
WHERE CASE WHEN %(schemas)s::text[] IS NULL
      THEN table_schema NOT IN ('pg_catalog', 'information_schema')
      ELSE table_schema = ANY(%(schemas)s::text[]) END
ORDER BY table_schema, table_name, ordinal_position
"""
# Connection, resources, operator intervention, system errors.
_PG_DOWN_CLASSES = ("08", "53", "57", "58")
_PLAIN_CURSOR = re.compile(r"[\s(]*(?:(?:--[^\n]*\n|/\*.*?\*/)[\s(]*)*(?:explain|show)\b",
                           re.ASCII | re.IGNORECASE | re.DOTALL)


class PostgresAdapter(_Adapter):
    dialect = "postgres"

    def __init__(self, name: str, dsn: str, schemas: list[str] | None = None):
        self.name = name
        self.dsn = dsn
        self.schemas = schemas

    async def _run(self, work: Callable[[psycopg.Connection], object], timeout: float):
        connections: list[psycopg.Connection] = []
        stop = threading.Event()

        def cancel() -> None:
            stop.set()
            for conn in connections:
                try:  # must not take the place of the caller's cancellation or timeout
                    conn.cancel()
                except Exception as error:
                    log.warning("cannot cancel a query of database %s: %s",
                                self.name, type(error).__name__)

        def run():
            try:
                conn = psycopg.connect(
                    self.dsn, connect_timeout=max(2, math.ceil(min(timeout, _PING_TIMEOUT))),
                    client_encoding="utf8")
            except Exception as error:  # its text may quote the DSN, password included
                log.warning("cannot connect to database %s: %s",
                            self.name, type(error).__name__)
                raise _unavailable(self.name) from None
            with closing(conn):  # closing rolls back whatever was done
                connections.append(conn)
                try:
                    conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
                    conn.execute("SELECT set_config('statement_timeout', %s, false)",
                                 (str(max(1, int(timeout * 1000))),))
                    conn.commit()  # so that the next transaction is read only
                    if stop.is_set():
                        raise _timed_out()
                    return work(conn)
                except psycopg.Error as error:
                    raise self._error(error, conn) from None

        return await _on_thread(run, cancel)

    def _error(self, error: psycopg.Error, conn: psycopg.Connection) -> ToolError:
        state = error.sqlstate or ""
        if isinstance(error, psycopg.errors.QueryCanceled):
            return _timed_out()
        if isinstance(error, psycopg.errors.ReadOnlySqlTransaction):
            return ToolError("READONLY_VIOLATION", "the database is read only")
        if (conn.broken or state.startswith(_PG_DOWN_CLASSES)
                or (isinstance(error, psycopg.OperationalError) and not state)):
            log.warning("database %s: %s", self.name, type(error).__name__)
            return _unavailable(self.name, "lost the connection")
        return ToolError("INVALID_ARGUMENT", error.diag.message_primary or str(error))

    async def query(self, q: str, max_rows: int, timeout: float,
                    max_chars: int = _MAX_CHARS) -> dict:
        def work(conn):
            # Both ways use the extended protocol, which takes one statement only. A server
            # side cursor keeps a large result on the server, but takes only a query.
            plain = _PLAIN_CURSOR.match(q)
            with conn.cursor() if plain else conn.cursor(name="db_query") as cursor:
                cursor.execute(q, **({"prepare": True} if plain else {}))
                if cursor.description is None:
                    raise ToolError("INVALID_ARGUMENT", "the statement returns no rows")
                return _result(cursor, max_rows, max_chars, batch=10)

        return await self._run(work, timeout)

    async def introspect(self) -> list[TableInfo]:
        def work(conn):
            tables: dict[tuple[str, str], TableInfo] = {}
            for schema, name, column, kind, nullable in conn.execute(
                    _PG_COLUMNS, {"schemas": self.schemas}):
                table = tables.setdefault(
                    (schema, name), TableInfo(schema=schema, name=name, columns=[]))
                table["columns"].append(
                    Column(name=column, type=kind, nullable=nullable == "YES"))
            return list(tables.values())

        return await self._run(work, _INTROSPECT_TIMEOUT)


class _Unconfigured(_Adapter):
    """A database whose dsn_env is not set: it is unavailable, the server still starts."""

    def __init__(self, name: str, dialect: str, dsn_env: str):
        self.name = name
        self.dialect = dialect
        self._why = f"has no connection string: set {dsn_env}"

    async def query(self, q: str, max_rows: int, timeout: float,
                    max_chars: int = _MAX_CHARS) -> dict:
        raise _unavailable(self.name, self._why)

    async def introspect(self) -> list[TableInfo]:
        raise _unavailable(self.name, self._why)


def make_adapters(cfg: ServerConfig) -> dict[str, DBAdapter]:
    """database name -> adapter, with the connection strings read from the environment."""
    adapters: dict[str, DBAdapter] = {}
    for db in cfg.databases:
        dsn = os.environ.get(db.dsn_env)
        if not dsn:
            log.warning("database %s: %s is not set", db.name, db.dsn_env)
            adapters[db.name] = _Unconfigured(db.name, db.type, db.dsn_env)
        elif db.type == "sqlite":
            adapters[db.name] = SqliteAdapter(db.name, dsn)
        else:
            adapters[db.name] = PostgresAdapter(db.name, dsn, db.schemas)
    return adapters

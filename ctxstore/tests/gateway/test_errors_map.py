"""Z1: one mapping from Python and SQLite exceptions to storage errors, used everywhere."""

import sqlite3

import pytest

from ctxstore.errors import (
    StorageBusyError,
    StorageConflictError,
    StorageError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageNotFoundError,
    StorageTimeoutError,
)
from ctxstore.errors_map import to_storage_error
from ctxstore.executor import Executor
from ctxstore.local import LocalStorageClient
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry


def coded(cls, code, message="boom"):
    error = cls(message)
    error.sqlite_errorcode = code
    return error


CASES = [
    (StorageNotFoundError("gone"), StorageNotFoundError),
    (ValueError("bad"), StorageInvalidArgument),
    (OverflowError("Python int too large to convert to SQLite INTEGER"), StorageInvalidArgument),
    (coded(sqlite3.IntegrityError, sqlite3.SQLITE_CONSTRAINT_UNIQUE), StorageConflictError),
    (coded(sqlite3.IntegrityError, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY), StorageConflictError),
    (coded(sqlite3.IntegrityError, sqlite3.SQLITE_CONSTRAINT_NOTNULL), StorageInvalidArgument),
    (coded(sqlite3.IntegrityError, sqlite3.SQLITE_CONSTRAINT_CHECK), StorageInvalidArgument),
    (coded(sqlite3.IntegrityError, sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY), StorageInvalidArgument),
    (sqlite3.IntegrityError("UNIQUE constraint failed: t.x"), StorageConflictError),
    (coded(sqlite3.OperationalError, sqlite3.SQLITE_BUSY), StorageBusyError),
    (coded(sqlite3.OperationalError, sqlite3.SQLITE_BUSY_SNAPSHOT), StorageBusyError),
    (coded(sqlite3.OperationalError, sqlite3.SQLITE_LOCKED), StorageBusyError),
    (coded(sqlite3.OperationalError, sqlite3.SQLITE_INTERRUPT), StorageTimeoutError),
    (coded(sqlite3.OperationalError, sqlite3.SQLITE_ERROR, "no such table: t"), StorageInternalError),
    (sqlite3.DataError("string or blob too big"), StorageInvalidArgument),
    (RuntimeError("oops"), StorageInternalError),
    (KeyError("k"), StorageInternalError),
]


@pytest.mark.parametrize("error, expected", CASES)
def test_mapping(error, expected):
    mapped = to_storage_error(error)
    assert type(mapped) is expected
    assert isinstance(mapped, StorageError)


def test_storage_errors_pass_through_unchanged():
    error = StorageInvalidArgument("x")      # also a ValueError
    assert to_storage_error(error) is error


def test_op_index_is_set():
    assert to_storage_error(ValueError("x"), op_index=3).op_index == 3
    original = StorageNotFoundError("x")
    assert to_storage_error(original, op_index=2).op_index == 2


def test_internal_message_has_no_stack():
    def deep():
        raise RuntimeError("oops")

    try:
        deep()
    except RuntimeError as error:
        mapped = to_storage_error(error)
    assert "Traceback" not in mapped.message and "File " not in mapped.message
    assert "oops" in mapped.message


# --- through the two callers ---

def raising(error):
    def fn(*args, **kwargs):
        raise error

    return fn


@pytest.fixture
def local(tmp_path):
    client = LocalStorageClient(tmp_path / "s", embedding_dim=4)
    yield client
    client.close()


@pytest.fixture
async def executor(tmp_path):
    manager = StorageManager(tmp_path / "s", embedding_dim=4)
    ex = Executor(manager, MethodRegistry.from_manager())
    ex.start()
    yield ex
    ex.stop()
    manager.close()


@pytest.mark.parametrize("error, expected", CASES)
def test_local_client_maps(local, monkeypatch, error, expected):
    monkeypatch.setattr(local._manager, "save_message", raising(error))
    with pytest.raises(expected):
        local.save_message("s", "user", "x")
    monkeypatch.setattr(local._manager, "get_messages", raising(error))
    with pytest.raises(expected):
        local.get_messages("s")


@pytest.mark.parametrize("error, expected", CASES)
def test_local_batch_maps_with_op_index(local, monkeypatch, error, expected):
    monkeypatch.setattr(local._manager, "mark_consolidated", raising(error))
    with pytest.raises(expected) as caught:
        with local.batch() as b:
            b.save_message("s", "user", "x")
            b.mark_consolidated([1])
    assert caught.value.op_index == 1
    assert local.get_messages("s") == []


@pytest.mark.parametrize("error, expected", CASES)
async def test_executor_maps(executor, monkeypatch, error, expected):
    manager = executor.manager
    monkeypatch.setattr(manager, "save_message", raising(error))
    with pytest.raises(expected):
        await executor.call("save_message", {"session_id": "s", "role": "user", "content": "x"})
    monkeypatch.setattr(manager, "get_messages", raising(error))
    with pytest.raises(expected):
        await executor.call("get_messages", {"session_id": "s"})


@pytest.mark.parametrize("error, expected", CASES)
async def test_executor_batch_maps_with_op_index(executor, monkeypatch, error, expected):
    monkeypatch.setattr(executor.manager, "mark_consolidated", raising(error))
    with pytest.raises(expected) as caught:
        await executor.batch([
            {"method": "save_message", "args": {"session_id": "s", "role": "user", "content": "x"}},
            {"method": "mark_consolidated", "args": {"message_ids": [1]}},
        ])
    assert caught.value.op_index == 1
    assert await executor.call("get_messages", {"session_id": "s"}) == []


def real_sql(sql):
    """A replacement method that runs SQL in a write transaction, raising SQLite's own error."""

    def fn(*args, **kwargs):
        with fn.manager._write() as conn:
            conn.execute(sql)

    return fn


@pytest.mark.parametrize("sql, expected", [
    ("INSERT INTO conversations(session_id) VALUES ('a')", StorageConflictError),
    ("INSERT INTO messages(role, content, scope) VALUES ('user', NULL, 's')", StorageInvalidArgument),
    ("INSERT INTO messages(role, content, scope, consolidated) VALUES ('u', 'c', 's', 7)",
     StorageInvalidArgument),
    ("SELECT * FROM no_such_table", StorageInternalError),
])
async def test_real_sqlite_errors(executor, local, monkeypatch, sql, expected):
    for manager in (executor.manager, local._manager):
        manager._conn().execute("INSERT OR IGNORE INTO conversations(session_id) VALUES ('a')")
        fn = real_sql(sql)
        fn.manager = manager
        monkeypatch.setattr(manager, "mark_consolidated", fn)
    with pytest.raises(expected):
        await executor.call("mark_consolidated", {"message_ids": [1]})
    with pytest.raises(expected):
        local.mark_consolidated([1])

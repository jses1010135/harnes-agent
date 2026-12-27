import shutil
from pathlib import Path

import pytest

from ctxstore.config import load_config
from ctxstore.db import DEFAULT_MIGRATIONS
from ctxstore.errors import StorageInitError
from ctxstore.manager import StorageManager
from helpers import manager_only


def test_empty_root_creates_layout(tmp_path):
    sm = StorageManager(tmp_path / "storage", embedding_dim=4)
    for d in ["db", "files/doc", "files/code", "json", "backups"]:
        assert (tmp_path / "storage" / d).is_dir()
    tables = {r[0] for r in sm._conn().execute("select name from sqlite_master")}
    assert {"conversations", "messages", "items", "chunks", "chunks_fts", "chunks_vec",
            "runs", "run_events", "state_commits", "file_asts", "code_edits"} <= tables
    assert sm._conn().execute("select max(version) from schema_version").fetchone()[0] == 1
    sm.close()


def test_dim_mismatch_refuses(tmp_path):
    StorageManager(tmp_path / "s", embedding_dim=4).close()
    with pytest.raises(StorageInitError):
        StorageManager(tmp_path / "s", embedding_dim=8)


def test_migration_keeps_old_data(tmp_path):
    mig = tmp_path / "mig"; mig.mkdir()
    shutil.copy(DEFAULT_MIGRATIONS / "0001_init.sql", mig)
    sm = StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=mig)
    sm._conn().execute("insert into conversations(session_id, title, meta) values ('s1','t','{}')")
    sm.close()
    (mig / "0002_add_col.sql").write_text("ALTER TABLE conversations ADD COLUMN extra TEXT;")
    sm = StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=mig)
    assert sm._conn().execute("select title from conversations").fetchone()[0] == "t"
    assert sm._conn().execute("select max(version) from schema_version").fetchone()[0] == 2
    sm.close()


def test_load_config_defaults(tmp_path):
    p = tmp_path / "storage.yaml"; p.write_text("root: ./storage\n")
    c = load_config(p)
    assert (c.host, c.port, c.queue_max, c.pool_size, c.batch_max_ops) == ("127.0.0.1", 8650, 1000, 4, 500)


def _insert_session(conn, session_id):
    conn.execute("insert into conversations(session_id) values (?)", (session_id,))


def _session_ids(store):
    return [r[0] for r in store._conn().execute("select session_id from conversations order by 1")]


@manager_only
def test_nested_write_error_rolls_back_outer_transaction(store):
    with pytest.raises(RuntimeError):
        with store._write() as conn:
            _insert_session(conn, "outer")
            with store._write() as inner:
                _insert_session(inner, "inner")
                raise RuntimeError("boom")
    assert not store._conn().in_transaction
    assert _session_ids(store) == []


@manager_only
def test_outer_write_commits_nested_writes(store):
    with store._write() as conn:
        _insert_session(conn, "outer")
        with store._write() as inner:
            _insert_session(inner, "inner")
        assert conn.in_transaction
    assert not store._conn().in_transaction
    assert _session_ids(store) == ["inner", "outer"]


def test_default_migrations_are_package_data():                          # FR1
    import ctxstore

    package = Path(ctxstore.__file__).resolve().parent
    assert DEFAULT_MIGRATIONS == package / "migrations"
    assert (DEFAULT_MIGRATIONS / "0001_init.sql").is_file()


def test_missing_migrations_dir_refuses(tmp_path):                       # FR1
    with pytest.raises(StorageInitError, match="migrations"):
        StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=tmp_path / "nope")


def test_empty_migrations_dir_refuses(tmp_path):                         # FR1
    mig = tmp_path / "mig"
    mig.mkdir()
    (mig / "README.txt").write_text("not a migration")
    with pytest.raises(StorageInitError, match="no NNNN_"):
        StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=mig)

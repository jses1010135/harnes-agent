import sqlite3
from contextlib import closing

import pytest
from helpers import manager_only


def test_backup_location(store):
    store.backup(str(store.root / "backups" / "b.db"))
    assert (store.root / "backups" / "b.db").stat().st_size > 0
    with pytest.raises(ValueError):
        store.backup(str(store.root / "elsewhere.db"))


def test_backup_is_a_complete_database(store):
    """Includes what is still only in the WAL, and can be taken again over the old one."""
    dest = store.root / "backups" / "nested" / "b.db"
    for expected in (1, 2):
        store.save_message("s", "user", "嗨")
        store.backup(str(dest))
        with closing(sqlite3.connect(dest)) as conn:
            assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == expected


@pytest.mark.parametrize("name", [".", "..", "../db/agent_system.db", "dir"])
def test_backup_rejects_bad_destinations(store, name):
    (store.root / "backups" / "dir").mkdir()
    with pytest.raises(ValueError):
        store.backup(str(store.root / "backups" / name))


def test_backup_over_a_non_database_is_rejected(store):
    dest = store.root / "backups" / "notes.txt"
    dest.write_text("not a database, but long enough to look like a header" * 10)
    with pytest.raises(ValueError):
        store.backup(str(dest))


def test_health(store):
    h = store.health()
    assert h == {"status": "ok", "api_version": "1.0", "schema_version": 1,
                 "embedding_dim": 4, "writer_queue_depth": 0}


@manager_only
def test_health_reports_the_injected_queue_depth(store):
    store.writer_queue_depth_source = lambda: 7
    assert store.health()["writer_queue_depth"] == 7


@manager_only
def test_backup_is_not_exposed_over_http_or_batch(store):
    spec = store.backup.__storage_method__
    assert (spec.kind, spec.batchable, spec.http) == ("write", False, False)


@pytest.mark.parametrize("parts", [("file", "b.db"), ("file", "deeper", "b.db")])
def test_backup_under_a_file_is_rejected(store, parts):                  # T4
    (store.root / "backups" / "file").write_text("x")
    with pytest.raises(ValueError):
        store.backup(str(store.root.joinpath("backups", *parts)))

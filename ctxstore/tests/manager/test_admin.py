import sqlite3
import time
from contextlib import closing

import pytest
from helpers import manager_only

from ctxstore.config import StorageConfig, load_config
from ctxstore.errors import StorageBusyError, StorageInternalError
from ctxstore.local import LocalStorageClient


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


def test_backup_to_a_locked_destination_is_busy_by_the_deadline(store):  # R17
    manager = getattr(store, "_manager", store)
    manager.backup_timeout_seconds = 0.3
    dest = store.root / "backups" / "locked.db"
    with closing(sqlite3.connect(dest, isolation_level=None)) as holder:
        holder.execute("CREATE TABLE t(x)")
        holder.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        with pytest.raises(StorageBusyError):
            store.backup(str(dest))
        assert time.monotonic() - started < 3
        holder.execute("ROLLBACK")
    store.backup(str(dest))  # once free, the same destination works


def test_backup_timeout_comes_from_the_config(tmp_path):
    (tmp_path / "storage.yaml").write_text("root: ./s\nbackup_timeout_seconds: 7\n")
    config = load_config(tmp_path / "storage.yaml")
    assert config.backup_timeout_seconds == 7
    assert StorageConfig(root=tmp_path).backup_timeout_seconds == 300
    client = LocalStorageClient(config, embedding_dim=4)
    try:
        assert client._manager.backup_timeout_seconds == 7
    finally:
        client.close()


def _fail_mid_backup(monkeypatch):
    """Backups from here on write something to the destination and then fail."""
    connect = sqlite3.connect

    class Failing(sqlite3.Connection):
        def backup(self, target, **options):
            target.execute("CREATE TABLE IF NOT EXISTS partial(x)")
            raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(sqlite3, "connect",
                        lambda path, **options: connect(path, factory=Failing, **options))


@pytest.fixture
def backup_fails(store, request, caplog):
    """backup_fails(dest): the backup fails with "disk I/O error", as this kind of store says it."""
    remote = request.node.callspec.params["store"] in ("http", "async")

    def check(dest):
        if not remote:
            with pytest.raises(Exception, match="disk I/O error"):
                store.backup(str(dest))
            return
        caplog.clear()
        with pytest.raises(StorageInternalError):  # the details stay in the gateway's log
            store.backup(str(dest))
        assert "disk I/O error" in caplog.text

    return check


def test_failed_backup_leaves_no_new_file(store, backup_fails, monkeypatch):     # Y1
    _fail_mid_backup(monkeypatch)
    dest = store.root / "backups" / "new.db"
    backup_fails(dest)
    assert not dest.exists()


def test_failed_backup_keeps_an_existing_destination(store, backup_fails, monkeypatch):  # Y1
    dest = store.root / "backups" / "old.db"
    store.backup(str(dest))
    _fail_mid_backup(monkeypatch)
    backup_fails(dest)
    assert dest.exists()


@manager_only
def test_backup_copies_in_one_step_and_a_finished_copy_is_not_late(store, monkeypatch):  # R19
    connect = sqlite3.connect
    asked = []

    class Recording(sqlite3.Connection):
        def backup(self, target, *, pages=-1, **options):
            asked.append(pages)
            super().backup(target, pages=pages, **options)

    monkeypatch.setattr(sqlite3, "connect",
                        lambda path, **options: connect(path, factory=Recording, **options))
    store.backup_timeout_seconds = -1          # the deadline has passed when the step ends
    store.backup(str(store.root / "backups" / "b.db"))
    assert asked == [-1]


def test_backup_relative_destination_is_under_backups(store, tmp_path, monkeypatch):  # FR3
    monkeypatch.chdir(tmp_path)  # not where a cwd-relative path would land under backups/
    store.backup("nightly/b.db")
    assert (store.root / "backups" / "nightly" / "b.db").stat().st_size > 0
    assert not (tmp_path / "nightly").exists()
    for name in (".", "..", "../db/agent_system.db", "../../outside.db"):
        with pytest.raises(ValueError):
            store.backup(name)

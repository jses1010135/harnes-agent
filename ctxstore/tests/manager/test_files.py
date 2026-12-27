import os

import pytest

from ctxstore.errors import StorageNotFoundError
from ctxstore.manager.files import sha256_file
from helpers import manager_only


def test_external_file_not_copied_and_idempotent(store, tmp_path):
    f = tmp_path / "a.py"; f.write_text("x=1")
    a = store.register_external_file("code", "billing", str(f))
    assert store.register_external_file("code", "billing", str(f)) == a
    assert not any((store.root / "files/code").iterdir())
    store.delete_file(a); assert f.exists()


def test_register_external_file_rejects_missing_and_relative(store, tmp_path):
    with pytest.raises(StorageNotFoundError):
        store.register_external_file("code", "r", str(tmp_path / "nope"))
    with pytest.raises(ValueError):
        store.register_external_file("code", "r", "relative.py")


def test_detect_changes(store, tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"; a.write_text("1"); b.write_text("2")
    fa = store.register_external_file("code", "r", str(a)); fb = store.register_external_file("code", "r", str(b))
    for fid, p in [(fa, a), (fb, b)]: store.update_file_status(fid, "indexed", sha256_file(p))
    a.write_text("changed"); c = tmp_path / "c.py"; c.write_text("3")
    cs = store.detect_changes("r", [str(a), str(c)])
    assert cs["added"] == [str(c)]
    assert cs["modified"] == [{"file_id": fa, "path": str(a)}]
    assert cs["deleted"] == [{"file_id": fb, "path": str(b)}]


def test_detect_changes_touched_but_same_content(store, tmp_path):
    a = tmp_path / "a.py"; a.write_text("1")
    store.register_external_file("code", "r", str(a))
    os.utime(a, (1, 1))
    assert store.detect_changes("r", [str(a)]) == {"added": [], "modified": [], "deleted": []}


def test_update_status_with_stale_hash_is_still_detected(store, tmp_path):
    a = tmp_path / "a.py"; a.write_text("1")
    fid = store.register_external_file("code", "r", str(a))
    indexed = sha256_file(a)
    a.write_text("edited while indexing")
    store.update_file_status(fid, "indexed", indexed)
    assert store.detect_changes("r", [str(a)])["modified"] == [{"file_id": fid, "path": str(a)}]


def test_copied_file_bytes_roundtrip(store):
    data = "中文\r\n".encode() + b"\x00\xff"
    assert store.read_file(store.save_file("doc", "x.bin", data)) == data


def test_copied_file_info_list_and_delete(store):
    fid = store.save_file("doc", "筆記.md", b"abc")
    info = store.get_file_info(fid)
    assert (info["source_type"], info["file_name"], info["size_bytes"], info["index_status"]) == (
        "copied", "筆記.md", 3, "pending")
    path = store.root / "files" / "doc" / f"{fid}_筆記.md"
    assert path.exists()
    assert store.delete_file(fid) is True
    assert not path.exists()
    assert store.delete_file(fid) is False
    assert store.get_file_info(fid) is None
    with pytest.raises(StorageNotFoundError):
        store.read_file(fid)


def test_list_files_filters_by_status(store, tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"; a.write_text("1"); b.write_text("2")
    fa = store.register_external_file("code", "r", str(a))
    fb = store.register_external_file("code", "r", str(b))
    store.update_file_status(fa, "indexed")
    assert [f["file_id"] for f in store.list_files("r")] == [fa, fb]
    assert [f["file_id"] for f in store.list_files("r", status="pending")] == [fb]
    assert store.list_files("other") == []
    with pytest.raises(StorageNotFoundError):
        store.update_file_status("f_missing", "indexed")


@pytest.mark.parametrize("category, name", [
    ("doc", "../x"), ("doc", "a/b"), ("doc", "a\\b"), ("doc", ""), ("doc", "a:b"), ("../doc", "x"),
])
def test_save_file_rejects_unsafe_names(store, category, name):
    with pytest.raises(ValueError):
        store.save_file(category, name, b"x")


@manager_only
def test_filesystem_methods_are_not_batchable(store):
    for name in ("save_file", "delete_file", "save_json"):
        assert getattr(store, name).__storage_method__.batchable is False


def _hash_outside_transactions(store, monkeypatch, on_hash=None):
    """Make sha256_file fail if it runs inside a write transaction; returns the call log."""
    from ctxstore.manager import files

    calls = []

    def checked(path):
        assert not store._conn().in_transaction, "hashing inside the write transaction"
        calls.append(path)
        if on_hash is not None:
            on_hash(len(calls))
        return sha256_file(path)

    monkeypatch.setattr(files, "sha256_file", checked)
    return calls


@manager_only
def test_register_external_file_hashes_outside_the_write(store, tmp_path, monkeypatch):  # FR4
    f = tmp_path / "a.py"; f.write_text("x=1")
    calls = _hash_outside_transactions(store, monkeypatch)
    fid = store.register_external_file("code", "r", str(f))
    assert calls and store.get_file_info(fid)["content_hash"] == sha256_file(f)
    calls.clear()
    assert store.register_external_file("code", "r", str(f)) == fid
    assert calls == []  # already registered: not hashed again


@manager_only
def test_update_file_status_hashes_outside_the_write(store, tmp_path, monkeypatch):  # FR4
    f = tmp_path / "a.py"; f.write_text("x=1")
    fid = store.register_external_file("code", "r", str(f))
    calls = _hash_outside_transactions(store, monkeypatch)
    store.update_file_status(fid, "indexed", sha256_file(f))
    assert len(calls) == 1
    info = store.get_file_info(fid)
    assert (info["index_status"], info["mtime"]) == ("indexed", os.stat(f).st_mtime)


@manager_only
def test_update_file_status_rereads_a_row_changed_while_hashing(store, tmp_path, monkeypatch):  # FR4
    import sqlite3
    from contextlib import closing

    f = tmp_path / "a.py"; f.write_text("x=1")
    fid = store.register_external_file("code", "r", str(f))

    def concurrent_change(n):
        if n == 1:  # another writer changes the row between our read and our write
            with closing(sqlite3.connect(store.root / "db" / "agent_system.db")) as other:
                other.execute("UPDATE file_registry SET content_hash = 'other', mtime = 1"
                              " WHERE file_id = ?", (fid,))
                other.commit()

    calls = _hash_outside_transactions(store, monkeypatch, concurrent_change)
    store.update_file_status(fid, "indexed", sha256_file(f))
    assert len(calls) == 2  # the compare-and-set missed once, so it read and hashed again
    info = store.get_file_info(fid)
    assert (info["index_status"], info["content_hash"], info["mtime"]) == (
        "indexed", sha256_file(f), os.stat(f).st_mtime)


@manager_only
def test_update_file_status_of_a_row_deleted_while_hashing(store, tmp_path, monkeypatch):  # FR4
    f = tmp_path / "a.py"; f.write_text("x=1")
    fid = store.register_external_file("code", "r", str(f))
    from ctxstore.manager import files

    def delete_then_hash(path):
        store._conn().execute("DELETE FROM file_registry WHERE file_id = ?", (fid,))
        return sha256_file(path)

    monkeypatch.setattr(files, "sha256_file", delete_then_hash)
    with pytest.raises(StorageNotFoundError):
        store.update_file_status(fid, "indexed", "abc")


@manager_only
def test_update_file_status_gives_up_on_a_row_that_keeps_changing(store, tmp_path, monkeypatch):  # FR4
    from ctxstore.errors import StorageConflictError
    from ctxstore.manager import files

    f = tmp_path / "a.py"; f.write_text("x=1")
    fid = store.register_external_file("code", "r", str(f))

    def always_changed(path):
        store._conn().execute("UPDATE file_registry SET mtime = random() WHERE file_id = ?", (fid,))
        return sha256_file(path)

    monkeypatch.setattr(files, "sha256_file", always_changed)
    with pytest.raises(StorageConflictError):
        store.update_file_status(fid, "indexed", "abc")
    assert store.get_file_info(fid)["index_status"] != "indexed"

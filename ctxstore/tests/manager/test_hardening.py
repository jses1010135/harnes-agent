"""Review follow-ups F1-F15 for Tasks 1-3."""

import os
import sqlite3

import pytest

from ctxstore import db
from ctxstore.config import load_config
from ctxstore.errors import StorageInitError, StorageNotFoundError
from ctxstore.manager import StorageManager, jsonstore
from ctxstore.manager.files import sha256_file
from helpers import manager_only


# -- config and startup --

def _config(tmp_path, text):
    path = tmp_path / "storage.yaml"
    path.write_text("root: ./storage\n" + text, encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize("section, value", [("listen", "8650"), ("writer", "[1]"), ("jobs", "0")])
def test_config_section_must_be_a_mapping(tmp_path, section, value):     # F1
    with pytest.raises(ValueError, match=section):
        _config(tmp_path, f"{section}: {value}\n")


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_config_accepts_loopback_hosts(tmp_path, host):                  # F2
    assert _config(tmp_path, f"listen:\n  host: '{host}'\n").host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.2", "example.com"])
def test_config_rejects_other_hosts(tmp_path, host):                     # F2
    with pytest.raises(ValueError, match="loopback"):
        _config(tmp_path, f"listen:\n  host: '{host}'\n")


def test_duplicate_migration_numbers(tmp_path):                          # F3
    mig = tmp_path / "mig"
    mig.mkdir()
    (mig / "0001_a.sql").write_text("CREATE TABLE schema_version(version INTEGER);")
    (mig / "0001_b.sql").write_text("CREATE TABLE other(x);")
    with pytest.raises(ValueError, match=r"0001_a\.sql.*0001_b\.sql"):
        StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=mig)


def test_sqlite_without_extension_loading(tmp_path, monkeypatch):        # F4
    class NoExtensions:
        closed = False

        def close(self):
            self.closed = True

    conn = NoExtensions()
    monkeypatch.setattr(db.sqlite3, "connect", lambda *args, **kwargs: conn)
    with pytest.raises(RuntimeError, match="cannot load extensions"):
        db.open_connection(tmp_path / "x.db")
    assert conn.closed


# -- messages and JSON --

@manager_only
@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_saved_json_has_normal_permissions(store, monkeypatch):          # F6
    monkeypatch.setattr(jsonstore, "_UMASK", 0o022)
    store.save_json("perm", {})
    assert (store.root / "json" / "perm.json").stat().st_mode & 0o777 == 0o644


def _flaky_replace(monkeypatch, failures):
    calls = []
    real = os.replace

    def replace(src, dst):
        calls.append(dst)
        if len(calls) <= failures:
            raise PermissionError("held by a reader")
        real(src, dst)

    monkeypatch.setattr(jsonstore.os, "replace", replace)
    monkeypatch.setattr(jsonstore.time, "sleep", lambda seconds: None)
    return calls


@manager_only
def test_save_json_retries_replace(store, monkeypatch):                  # F7
    calls = _flaky_replace(monkeypatch, failures=2)
    store.save_json("m", {"v": 1})
    assert len(calls) == 3 and store.load_json("m") == {"v": 1}


@manager_only
def test_save_json_gives_up_after_five_retries(store, monkeypatch):      # F7
    calls = _flaky_replace(monkeypatch, failures=100)
    with pytest.raises(PermissionError):
        store.save_json("m", {})
    assert len(calls) == 6 and not list((store.root / "json").iterdir())


@manager_only
def test_query_only_connection_refuses_writes(store):                    # F8
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        store._query_only_conn().execute("INSERT INTO conversations(session_id) VALUES ('x')")


@manager_only
def test_messages_session_index(store):                                  # F9
    row = store._conn().execute(
        "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name='idx_messages_session'"
    ).fetchone()
    assert row["tbl_name"] == "messages"


@pytest.mark.parametrize("sql", ["select * from blocked", "select is_locked from sqlite_master",
                                 "select * from interrupted"])
def test_execute_query_names_containing_transient_words_are_invalid(store, sql):  # F10
    with pytest.raises(ValueError, match="no such"):
        store.execute_query(sql)


@manager_only
def test_execute_query_busy_propagates(store, tmp_path, monkeypatch):   # F10
    # A rollback-journal database, where an exclusive writer blocks readers: a real SQLITE_BUSY.
    writer = sqlite3.connect(tmp_path / "busy.db", isolation_level=None)
    reader = sqlite3.connect(tmp_path / "busy.db", timeout=0)
    try:
        writer.execute("CREATE TABLE t(x)")
        writer.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(store, "_query_only_conn", lambda: reader)
        with pytest.raises(sqlite3.OperationalError) as caught:
            store.execute_query("select * from t")
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    finally:
        reader.close()
        writer.close()


@manager_only
def test_execute_query_interrupt_propagates(store):                      # F10
    conn = store._query_only_conn()
    # A non-zero return from the progress handler interrupts the running statement.
    conn.set_progress_handler(lambda: 1, 1)
    with pytest.raises(sqlite3.OperationalError) as caught:
        store.execute_query("select * from messages")
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT


@manager_only
@pytest.mark.parametrize("code", [sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY | (2 << 8)])
def test_execute_query_transient_codes_propagate(store, monkeypatch, code):       # F10
    error = sqlite3.OperationalError("transient")
    error.sqlite_errorcode = code

    class Failing:
        def execute(self, *args):
            raise error

    monkeypatch.setattr(store, "_query_only_conn", Failing)
    with pytest.raises(sqlite3.OperationalError):
        store.execute_query("select 1")


# -- files and search --

@pytest.mark.parametrize("call", [
    lambda s: s.search_vector(None),
    lambda s: s.replace_chunks("u", ["x"]),
    lambda s: s.replace_chunks("u", None),
    lambda s: s.replace_chunks("u", [{"text": "t"}]),
    lambda s: s.replace_chunks("u", [{"embedding": [0, 0, 0, 0]}]),
])
def test_bad_search_input_is_value_error(store, call):                   # F11
    with pytest.raises(ValueError):
        call(store)


@manager_only
def test_tuple_embedding_is_value_error(store):                          # F11
    with pytest.raises(ValueError):
        store.search_vector((1, 0, 0, 0))


def test_register_external_file_rejects_category(store, tmp_path):       # F12
    f = tmp_path / "a.py"
    f.write_text("1")
    with pytest.raises(ValueError, match="category"):
        store.register_external_file("../doc", "r", str(f))
    assert store.list_files("r") == []


@pytest.mark.parametrize("name", [
    *(f"a{c}b" for c in '<>:"|?*'),
    "a\x01b", "a\nb", "a\x1fb", "a\x7fb",
    "name.", "name ", ".", "..",
    "CON", "prn", "Aux.txt", "NUL.tar.gz", "com1", "COM9.md", "lpt1.log", "LPT9", "con .txt",
])
def test_save_file_rejects_windows_unsafe_names(store, name):            # F12
    with pytest.raises(ValueError, match="file name"):
        store.save_file("doc", name, b"x")


@pytest.mark.parametrize("name", ["CONSOLE.txt", "com0", "lpt10", "a.con", ".env", "a b.md"])
def test_save_file_accepts_lookalike_names(store, name):                 # F12
    assert store.read_file(store.save_file("doc", name, b"x")) == b"x"


@manager_only
def test_save_file_removes_file_when_insert_fails(store, monkeypatch):   # F14
    def fail():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "_write", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.save_file("doc", "a.txt", b"x")
    assert not list((store.root / "files" / "doc").iterdir())


def test_detect_changes_listed_path_gone_from_disk(store, tmp_path):     # F14
    a = tmp_path / "a.py"
    a.write_text("1")
    fid = store.register_external_file("code", "r", str(a))
    a.unlink()
    assert store.detect_changes("r", [str(a)]) == {
        "added": [], "modified": [], "deleted": [{"file_id": fid, "path": str(a)}]}


def test_update_status_with_hash_when_file_is_missing(store, tmp_path):  # F14
    a = tmp_path / "a.py"
    a.write_text("1")
    fid = store.register_external_file("code", "r", str(a))
    indexed = sha256_file(a)
    a.unlink()
    store.update_file_status(fid, "indexed", indexed)
    info = store.get_file_info(fid)
    assert (info["index_status"], info["content_hash"], info["size_bytes"], info["mtime"]) == (
        "indexed", indexed, None, None)
    with pytest.raises(StorageNotFoundError):
        store.read_file(fid)


# -- tokenizer dictionary --

def test_config_dictionary(tmp_path):                                    # F13
    assert _config(tmp_path, "").dictionary is None
    assert _config(tmp_path, "tokenizer:\n  dictionary: null\n").dictionary is None
    c = _config(tmp_path, "tokenizer:\n  dictionary: dict.txt\n")
    assert c.dictionary == tmp_path / "dict.txt"


def test_missing_dictionary_refuses(tmp_path):                           # F13
    with pytest.raises(StorageInitError, match="dictionary"):
        StorageManager(tmp_path / "s", embedding_dim=4, dictionary=tmp_path / "nope.txt")


@pytest.mark.parametrize("content", [b"\xe5\x93\xa1 notanumber n\n", b"\xff\xfe\x00"])
def test_malformed_dictionary_refuses(tmp_path, content):                # F13
    words = tmp_path / "bad.txt"
    words.write_bytes(content)
    with pytest.raises(StorageInitError, match="bad.txt"):
        StorageManager(tmp_path / "s", embedding_dim=4, dictionary=words)


def test_custom_dictionary_is_used_for_index_and_query(tmp_path):        # F13
    words = tmp_path / "dict.txt"
    words.write_text("員工 100 n\n請假 100 v\n", encoding="utf-8")
    store = StorageManager(tmp_path / "s", embedding_dim=4, dictionary=words)
    try:
        store.upsert_item({"uri": "u", "module": "docs", "kind": "doc"})
        store.replace_chunks("u", [{"text": "員工請假", "embedding": [0, 0, 0, 1]}])
        tokens = store._conn().execute("SELECT tokens FROM chunks").fetchone()[0]
        assert tokens.split() == ["員工", "請假"]
        assert [h["item_uri"] for h in store.search_fts("請假")] == ["u"]
        # With the default dictionary these characters would match; here the word is one term.
        assert store.search_fts("假") == []
    finally:
        store.close()


@pytest.mark.skipif(not os.environ.get("CTXSTORE_TEST_JIEBA_DICT"),
                    reason="set CTXSTORE_TEST_JIEBA_DICT to jieba's dict.txt.big")
def test_big_dictionary_segments_traditional_chinese(tmp_path):          # F13
    store = StorageManager(
        tmp_path / "s", embedding_dim=4, dictionary=os.environ["CTXSTORE_TEST_JIEBA_DICT"])
    try:
        terms = store._tokenize("員工請假需要主管核准").split()
    finally:
        store.close()
    assert {"員工", "請假", "需要", "主管", "核准"} <= set(terms)


def test_custom_dictionary_can_be_initialized_again(tmp_path):           # FR7
    words = tmp_path / "dict.txt"
    words.write_text("員工 100 n\n請假 100 v\n", encoding="utf-8")
    store = StorageManager(tmp_path / "s", embedding_dim=4, dictionary=words)
    try:
        tokenizer = store._tokenizer
        assert "get_dict_file" not in vars(tokenizer)  # no override left pointing at a closed file
        (tmp_path / "cache").mkdir()
        tokenizer.tmp_dir = str(tmp_path / "cache")  # no cache there: the dictionary is read again
        tokenizer.initialized = False
        tokenizer.initialize()
        assert store._tokenize("員工請假").split() == ["員工", "請假"]
    finally:
        store.close()

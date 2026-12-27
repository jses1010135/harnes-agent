import pytest

from ctxstore.errors import StorageReadOnlyViolation


def test_message_roundtrip_unicode(store):
    text = "中文 emoji🙂\r\nTAB\t控制\x07"
    mid = store.save_message("s1", "user", text, metadata={"source": "user"})
    [m] = store.get_messages("s1")
    assert (m["id"], m["content"], m["scope"], m["metadata"]) == (mid, text, "session:s1", {"source": "user"})


def test_get_messages_returns_latest_in_order(store):
    for i in range(5):
        store.save_message("s1", "user", f"m{i}")
    assert [m["content"] for m in store.get_messages("s1", limit=2)] == ["m3", "m4"]


@pytest.mark.parametrize("sql", ["delete from messages", "select 1; drop table items", "pragma user_version=3"])
def test_execute_query_rejects_non_select(store, sql):
    with pytest.raises(StorageReadOnlyViolation):
        store.execute_query(sql)


def test_execute_query_select(store):
    store.save_message("s1", "user", "x")
    assert store.execute_query("select count(*) as n from messages")[0]["n"] == 1


def test_execute_query_params_and_trailing_semicolon(store):
    store.save_message("s1", "user", "x")
    rows = store.execute_query("  SELECT content FROM messages WHERE session_id = ? ;  ", ["s1"])
    assert rows == [{"content": "x"}]


def test_execute_query_sqlite_error_is_value_error(store):
    with pytest.raises(ValueError, match="no such table"):
        store.execute_query("select * from nope")


@pytest.mark.parametrize("limit", [0, -1])
def test_get_messages_rejects_limit_below_one(store, limit):
    with pytest.raises(ValueError):
        store.get_messages("s1", limit=limit)

import pytest

from ctxstore.errors import StorageNotFoundError
from helpers import manager_only


def test_upsert_and_get_item(store):
    item = {"uri": "doc://d/a", "module": "docs", "kind": "doc", "title": "標題",
            "span": [1, 2], "metadata": {"k": "值"}}
    store.upsert_item(item)
    got = store.get_item("doc://d/a")
    assert {k: got[k] for k in item} == item
    store.upsert_item({"uri": "doc://d/a", "module": "docs", "kind": "section"})
    got = store.get_item("doc://d/a")
    assert (got["kind"], got["title"], got["metadata"]) == ("section", None, {})
    assert store.get_item("doc://missing") is None


@pytest.mark.parametrize("item", [{"module": "docs", "kind": "doc"},
                                  {"uri": "u", "module": "docs", "kind": "doc", "nope": 1}])
def test_upsert_item_rejects_bad_keys(store, item):
    with pytest.raises(ValueError):
        store.upsert_item(item)


def test_list_children_paging(store):
    for i in range(3): store.upsert_item({"uri": f"doc://c/{i}", "module": "docs", "kind": "doc", "parent_uri": "doc://c"})
    p1 = store.list_children("doc://c", limit=2)
    p2 = store.list_children("doc://c", limit=2, cursor=p1["next_cursor"])
    assert [i["uri"] for i in p1["items"] + p2["items"]] == ["doc://c/0", "doc://c/1", "doc://c/2"]
    assert p2["next_cursor"] is None


def test_list_children_roots(store):
    store.upsert_item({"uri": "doc://c", "module": "docs", "kind": "collection"})
    store.upsert_item({"uri": "doc://c/1", "module": "docs", "kind": "doc", "parent_uri": "doc://c"})
    assert [i["uri"] for i in store.list_children(None)["items"]] == ["doc://c"]


def test_content_slicing_by_character(store):
    store.save_content("doc://d/a", "零一\x00三四")
    store.save_content("doc://d/a", "零一\x00三四五")
    assert store.read_content("doc://d/a") == "零一\x00三四五"
    assert store.read_content("doc://d/a", offset=1, length=3) == "一\x00三"
    with pytest.raises(StorageNotFoundError):
        store.read_content("doc://missing")
    with pytest.raises(ValueError):
        store.read_content("doc://d/a", offset=-1)


@manager_only
def test_delete_items_removes_contents_and_edges(store):
    store.upsert_item({"uri": "doc://d/a", "module": "docs", "kind": "doc"})
    store.save_content("doc://d/a", "body")
    store._conn().executemany("insert into edges(src_uri, rel, dst_uri) values (?, 'r', ?)",
                              [("doc://d/a", "x"), ("y", "doc://d/a"), ("x", "y")])
    assert store.delete_items("doc://d/") == 1
    assert store.delete_items("doc://d/") == 0
    with pytest.raises(StorageNotFoundError):
        store.read_content("doc://d/a")
    assert [tuple(r) for r in store._conn().execute("select src_uri, dst_uri from edges")] == [("x", "y")]
    with pytest.raises(ValueError):
        store.delete_items("")


@pytest.mark.parametrize("item", [
    None,
    "doc://a",
    ["uri"],
    {"uri": 1, "module": "docs", "kind": "file"},
    {"uri": "doc://a", "module": "docs", "kind": "file", "metadata": [1]},
    {"uri": "doc://a", "module": "docs", "kind": "file", "metadata": "x"},
    {"uri": "doc://a", "module": "docs", "kind": "file", "metadata": []},
])
def test_upsert_item_rejects_bad_types(store, item):
    with pytest.raises(ValueError):
        store.upsert_item(item)
    assert store.get_item("doc://a") is None

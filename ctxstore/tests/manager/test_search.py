import pytest

from ctxstore.errors import StorageNotFoundError
from helpers import manager_only


def _item(store, uri, text, module="docs", emb=None, n_chunks=1):
    store.upsert_item({"uri": uri, "module": module, "kind": "doc"})
    chunk = {"text": text, "span": None, "embedding": emb or [0.1, 0.2, 0.3, 0.4]}
    store.replace_chunks(uri, [chunk] * n_chunks)


def _counts(store):
    conn = store._conn()
    # Fails if the external-content index disagrees with the chunks table.
    conn.execute("insert into chunks_fts(chunks_fts, rank) values ('integrity-check', 1)")
    # count(*) on chunks_fts itself would read the content table, so count indexed documents.
    return tuple(conn.execute(f"select count(*) from {t}").fetchone()[0]
                 for t in ("chunks", "chunks_fts_docsize", "chunks_vec"))


def test_fts_chinese_two_char_word(store):
    _item(store, "doc://hr/leave", "員工請假需提前三天申請")
    assert [h["item_uri"] for h in store.search_fts("請假")] == ["doc://hr/leave"]


def test_fts_identifier(store):
    _item(store, "code://r/a.py#f", "def getUserName(): pass", module="code")
    assert store.search_fts("user name")[0]["item_uri"] == "code://r/a.py#f"


def test_fts_natural_sentence_query(store):           # Review Focus 1
    _item(store, "doc://hr/annual", "年假申請流程：填寫表單")
    assert store.search_fts("請問年假要怎麼申請")


@pytest.mark.parametrize("q", ['"', "*", "a -b", "AND", "(x", "NEAR(", ""])
def test_fts_query_with_syntax_chars(store, q):       # Review Focus 2
    assert isinstance(store.search_fts(q), list)


def test_hit_shape_score_and_filters(store):
    store.upsert_item({"uri": "doc://d/a", "module": "docs", "kind": "doc"})
    store.replace_chunks("doc://d/a", [{"text": "apple apple", "span": [0, 11], "embedding": [1, 0, 0, 0]}])
    _item(store, "code://r/b", "apple banana cherry date", module="code", emb=[0, 1, 0, 0])
    hits = store.search_fts("apple")
    assert set(hits[0]) == {"chunk_id", "item_uri", "score", "text", "span"}
    assert (hits[0]["item_uri"], hits[0]["span"]) == ("doc://d/a", [0, 11])
    assert hits[0]["score"] > hits[1]["score"]
    assert [h["item_uri"] for h in store.search_fts("apple", module="code")] == ["code://r/b"]
    assert [h["item_uri"] for h in store.search_fts("apple", uri_prefix="code://", limit=1)] == ["code://r/b"]
    near = store.search_vector([1, 0, 0, 0], uri_prefix="code://", limit=1)
    assert [h["item_uri"] for h in near] == ["code://r/b"]
    assert near[0]["score"] < 0
    assert len(store.search_vector([1, 0, 0, 0], limit=5000)) == 2
    with pytest.raises(ValueError):
        store.search_fts("apple", limit=0)
    with pytest.raises(ValueError):
        store.search_vector([1, 0])


def test_vector_order_and_module_filter(store):
    _item(store, "code://r/x", "x", module="code", emb=[1, 0, 0, 0])
    _item(store, "doc://d/y", "y", module="docs", emb=[0.9, 0.1, 0, 0])
    _item(store, "doc://d/z", "z", module="docs", emb=[0, 1, 0, 0])
    assert [h["item_uri"] for h in store.search_vector([1, 0, 0, 0])] == ["code://r/x", "doc://d/y", "doc://d/z"]
    assert [h["item_uri"] for h in store.search_vector([1, 0, 0, 0], module="docs")] == ["doc://d/y", "doc://d/z"]


def test_upsert_with_new_module_moves_chunks(store):
    _item(store, "doc://d/a", "apple", module="docs")
    store.upsert_item({"uri": "doc://d/a", "module": "code", "kind": "doc"})
    assert store.search_fts("apple", module="code")
    assert store.search_vector([1, 0, 0, 0], module="code")


@manager_only
def test_replace_and_delete_keep_indexes_consistent(store):
    _item(store, "doc://d/a", "one", n_chunks=3); _item(store, "doc://d/a", "two", n_chunks=1)
    assert _counts(store) == (1, 1, 1)
    assert store.search_fts("one") == []
    store.delete_items("doc://d/")
    assert _counts(store) == (0, 0, 0)


def test_replace_chunks_requires_item(store):
    with pytest.raises(StorageNotFoundError):
        store.replace_chunks("doc://none", [])


def test_replace_chunks_wrong_dim_rolls_back(store):  # Review Focus 3
    _item(store, "doc://d/a", "keep")
    with pytest.raises(ValueError):
        store.replace_chunks("doc://d/a", [{"text": "new", "span": None, "embedding": [1, 2]}])
    assert store.search_fts("keep")


@manager_only
@pytest.mark.parametrize("bad", [[1, 2], [float("nan"), 0, 0, 0], [1e40, 0, 0, 0], ["a", 0, 0, 0]])
def test_replace_chunks_bad_second_chunk_keeps_old(store, bad):
    _item(store, "doc://d/a", "keep")
    good = {"text": "new", "span": None, "embedding": [0, 0, 0, 1]}
    with pytest.raises(ValueError):
        store.replace_chunks("doc://d/a", [good, {**good, "embedding": bad}])
    assert store.search_fts("keep") and not store.search_fts("new")
    assert _counts(store) == (1, 1, 1)


def test_delete_items_prefix_is_literal(store):       # Review Focus 4
    _item(store, "code://axb/f", "x"); _item(store, "code://a_b/f", "y")
    assert store.delete_items("code://a_b/") == 1
    assert store.get_item("code://axb/f")


def test_chunk_without_embedding_is_fts_only(store):
    store.upsert_item({"uri": "doc://a", "module": "docs", "kind": "file"})
    store.replace_chunks("doc://a", [
        {"text": "alpha", "embedding": None}, {"text": "beta", "embedding": [1.0, 0, 0, 0]}])
    assert [h["text"] for h in store.search_vector([1.0, 0, 0, 0])] == ["beta"]
    assert [h["text"] for h in store.search_fts("alpha")] == ["alpha"]
    store.upsert_item({"uri": "doc://a", "module": "code", "kind": "file"})
    assert store.delete_items("doc://a") == 1
    assert store.search_fts("alpha") == []


def _crowded(store):
    """100 out-of-scope chunks that outrank the single in-scope one."""
    _item(store, "doc://other/x", "apple", emb=[1, 0, 0, 0], n_chunks=100)
    _item(store, "doc://scope/y", "apple banana cherry date elder fig grape", emb=[0, 1, 0, 0])


def test_fts_prefix_finds_hit_behind_many_out_of_scope(store):          # FR2
    _crowded(store)
    hits = store.search_fts("apple", uri_prefix="doc://scope/", limit=10)
    assert [h["item_uri"] for h in hits] == ["doc://scope/y"]
    assert len(store.search_fts("apple", uri_prefix="doc://", limit=10)) == 10


def test_vector_prefix_finds_hit_behind_many_out_of_scope(store):       # FR2
    _crowded(store)
    hits = store.search_vector([1, 0, 0, 0], uri_prefix="doc://scope/", limit=10)
    assert [h["item_uri"] for h in hits] == ["doc://scope/y"]
    assert len(store.search_vector([1, 0, 0, 0], uri_prefix="doc://", limit=10)) == 10


def test_prefix_wildcards_are_literal(store):                           # FR2
    _item(store, "doc://a_b/x", "apple", emb=[1, 0, 0, 0])
    _item(store, "doc://aXb/y", "apple", emb=[1, 0, 0, 0])
    for prefix in ("doc://a_b/", "doc://a%"):
        assert {h["item_uri"] for h in store.search_fts("apple", uri_prefix=prefix)} == (
            {"doc://a_b/x"} if prefix == "doc://a_b/" else set())
        assert {h["item_uri"] for h in store.search_vector([1, 0, 0, 0], uri_prefix=prefix)} == (
            {"doc://a_b/x"} if prefix == "doc://a_b/" else set())


@manager_only
def test_vector_prefix_widening_stops_at_ceiling(store, monkeypatch):    # FR2
    from ctxstore.manager import search

    _crowded(store)
    monkeypatch.setattr(search, "_VEC_MAX_K", 50)
    assert store.search_vector([1, 0, 0, 0], uri_prefix="doc://scope/", limit=10) == []
    monkeypatch.setattr(search, "_VEC_MAX_K", 101)
    assert len(store.search_vector([1, 0, 0, 0], uri_prefix="doc://scope/", limit=10)) == 1

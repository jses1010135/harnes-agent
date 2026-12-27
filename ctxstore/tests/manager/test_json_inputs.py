import pytest

BAD = {"x": object()}

CALLS = {
    "upsert_item.metadata": lambda s: s.upsert_item(
        {"uri": "a://1", "module": "m", "kind": "k", "metadata": BAD}),
    "upsert_item.span": lambda s: s.upsert_item(
        {"uri": "a://1", "module": "m", "kind": "k", "span": BAD}),
    "add_edges": lambda s: s.add_edges(
        [{"src_uri": "a", "dst_uri": "b", "rel": "r", "metadata": BAD}]),
    "replace_edges_from": lambda s: s.replace_edges_from(
        "a", [{"src_uri": "a", "dst_uri": "b", "rel": "r", "metadata": BAD}]),
    "replace_chunks": lambda s: s.replace_chunks(
        "a://1", [{"text": "t", "span": BAD, "embedding": None}]),
    "enqueue_job": lambda s: s.enqueue_job("m", "k", BAD),
    "claim_job": lambda s: s.claim_job("w", kinds=[BAD]),
    "save_message": lambda s: s.save_message("s", "user", "c", metadata=BAD),
    "save_fact": lambda s: s.save_fact({"scope": "s", "statement": "t", "entities": [BAD]}),
    "save_json": lambda s: s.save_json("n", BAD),
}


@pytest.mark.parametrize("name", CALLS)
def test_unserialisable_value_is_value_error(store, name):
    with pytest.raises(ValueError):
        CALLS[name](store)
    assert list((store.root / "json").iterdir()) == []

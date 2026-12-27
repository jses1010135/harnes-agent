import pytest


def _e(src, dst, rel, **metadata):
    return {"src_uri": src, "dst_uri": dst, "rel": rel, "metadata": metadata}


def _pairs(edges):
    return [(e["src_uri"], e["dst_uri"]) for e in edges]


def test_neighbors_in_out_depth(store):
    store.add_edges([_e("a", "b", "calls"), _e("b", "c", "calls")])
    assert [e["dst_uri"] for e in store.get_neighbors("a")] == ["b"]
    assert {e["dst_uri"] for e in store.get_neighbors("a", depth=2)} == {"b", "c"}
    assert [e["src_uri"] for e in store.get_neighbors("b", direction="in")] == ["a"]
    with pytest.raises(ValueError):
        store.get_neighbors("a", depth=4)


def test_neighbors_both_rel_limit_and_cycle(store):
    store.add_edges([_e("a", "b", "calls"), _e("b", "a", "calls"), _e("c", "b", "calls"),
                     _e("b", "d", "imports")])
    assert _pairs(store.get_neighbors("a", direction="both")) == [("a", "b"), ("b", "a")]
    assert _pairs(store.get_neighbors("a", direction="both", depth=2)) == [
        ("a", "b"), ("b", "a"), ("b", "d"), ("c", "b")]
    assert _pairs(store.get_neighbors("a", depth=3, rel="calls")) == [("a", "b"), ("b", "a")]
    # Nearest edges first, so a limit keeps them.
    assert _pairs(store.get_neighbors("c", depth=3, limit=1)) == [("c", "b")]


@pytest.mark.parametrize("kwargs", [{"depth": 0}, {"limit": 0}, {"direction": "up"}])
def test_neighbors_rejects_bad_arguments(store, kwargs):
    with pytest.raises(ValueError):
        store.get_neighbors("a", **kwargs)


def test_add_edges_overwrites_metadata(store):
    store.add_edges([_e("a", "b", "calls", line=1)])
    store.add_edges([_e("a", "b", "calls", line=2, note="呼叫")])
    assert store.get_neighbors("a") == [_e("a", "b", "calls", line=2, note="呼叫")]


def test_add_edges_is_all_or_nothing(store):
    with pytest.raises(ValueError):
        store.add_edges([_e("a", "b", "calls"), {"src_uri": "a", "rel": "calls"}])
    with pytest.raises(ValueError):
        store.add_edges([{**_e("a", "b", "calls"), "nope": 1}])
    assert store.get_neighbors("a") == []


def test_replace_edges_from(store):
    store.add_edges([_e("f#1", "x", "calls")])
    store.replace_edges_from("f#", [_e("f#2", "y", "calls")])
    assert [e["src_uri"] for e in store.get_neighbors("x", direction="in")] == []
    assert _pairs(store.get_neighbors("f#2")) == [("f#2", "y")]


def test_replace_edges_from_prefix_is_literal(store):
    store.add_edges([_e("a_b/1", "x", "r"), _e("axb/1", "x", "r"), _e("y", "a_b/1", "r")])
    store.replace_edges_from("a_b/", [])
    assert _pairs(store.get_neighbors("x", direction="in")) == [("axb/1", "x")]
    assert _pairs(store.get_neighbors("a_b/1", direction="in")) == [("y", "a_b/1")]
    with pytest.raises(ValueError):
        store.replace_edges_from("", [])


def test_replace_edges_from_rolls_back(store):
    store.add_edges([_e("f#1", "x", "calls")])
    with pytest.raises(ValueError):
        store.replace_edges_from("f#", [{"src_uri": "f#2"}])
    assert _pairs(store.get_neighbors("f#1")) == [("f#1", "x")]


@pytest.mark.parametrize("edges", [
    None,
    "ab",
    ["ab"],
    [None],
    [{"src_uri": 1, "dst_uri": "b", "rel": "r"}],
    [{"src_uri": "a", "dst_uri": b"b", "rel": "r"}],
    [{"src_uri": "a", "dst_uri": "b", "rel": ["r"]}],
    [{"src_uri": "a", "dst_uri": "b", "rel": "r", "metadata": [1]}],
    [{"src_uri": "a", "dst_uri": "b", "rel": "r", "metadata": ""}],
])
def test_bad_edge_types_are_rejected(store, edges):
    store.add_edges([_e("f#1", "x", "calls")])
    with pytest.raises(ValueError):
        store.add_edges(edges)
    with pytest.raises(ValueError):
        store.replace_edges_from("f#", edges)
    assert _pairs(store.get_neighbors("x", direction="in")) == [("f#1", "x")]


def test_replace_edges_from_rejects_non_string_prefix(store):
    with pytest.raises(ValueError):
        store.replace_edges_from(1, [])


def test_neighbors_both_with_rel(store):
    store.add_edges([_e("a", "b", "calls"), _e("c", "a", "calls"), _e("a", "d", "imports"),
                     _e("e", "a", "imports")])
    assert _pairs(store.get_neighbors("a", direction="both", rel="calls")) == [
        ("a", "b"), ("c", "a")]


def test_neighbors_in_depth_two(store):
    store.add_edges([_e("a", "b", "calls"), _e("b", "c", "calls"), _e("z", "a", "calls"),
                     _e("c", "d", "calls")])
    assert _pairs(store.get_neighbors("c", direction="in", depth=2)) == [("b", "c"), ("a", "b")]

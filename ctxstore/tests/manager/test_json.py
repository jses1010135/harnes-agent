import pytest


def test_json_roundtrip_and_name_rule(store):
    store.save_json("sources", {"repos": ["計費"]})
    assert store.load_json("sources") == {"repos": ["計費"]}
    assert store.load_json("missing") is None
    with pytest.raises(ValueError):
        store.save_json("../x", {})

import pytest


def test_json_roundtrip_and_name_rule(store):
    store.save_json("sources", {"repos": ["計費"]})
    assert store.load_json("sources") == {"repos": ["計費"]}
    assert store.load_json("missing") is None
    with pytest.raises(ValueError):
        store.save_json("../x", {})


def test_save_json_rejects_nan_and_keeps_old_value(store):
    store.save_json("m", {"v": 1})
    with pytest.raises(ValueError):
        store.save_json("m", {"v": float("nan")})
    assert store.load_json("m") == {"v": 1}
    assert not list((store.root / "json").glob("*.tmp"))

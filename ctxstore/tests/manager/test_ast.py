import json

import pytest

from ctxstore.errors import StorageNotFoundError


def register(store, tmp_path, name="a.py", collection="r"):
    path = tmp_path / name
    path.write_text("x")
    return store.register_external_file("code", collection, str(path))


def test_ast_roundtrip_and_cascade(store, tmp_path):
    fid = register(store, tmp_path)
    big = {"type": "module", "children": [{"type": "identifier", "text": "變數"}] * 5000}
    store.save_ast(fid, "python", "h1", big, node_count=5001)
    assert store.get_ast(fid)["ast_data"] == big
    raw = store.execute_query("select length(ast_blob) as n from file_asts")[0]["n"]
    assert raw < len(json.dumps(big, ensure_ascii=False).encode()) / 5
    assert store.get_ast(fid, expected_hash="other") is None
    store.delete_file(fid)
    assert store.get_ast(fid) is None


def test_save_replaces_and_delete(store, tmp_path):
    fid = register(store, tmp_path)
    store.save_ast(fid, "python", "h1", {"a": 1})
    store.save_ast(fid, "python", "h2", "(module)", ast_format="sexp_zlib", has_errors=True)
    got = store.get_ast(fid, expected_hash="h2")
    assert got == {
        "file_id": fid, "language": "python", "content_hash": "h2", "ast_format": "sexp_zlib",
        "ast_data": "(module)", "has_errors": True, "node_count": None,
        "updated_at": got["updated_at"],
    }
    store.save_ast(fid, "python", "h3", '{"b": 2}')
    assert store.get_ast(fid)["ast_data"] == {"b": 2}
    assert store.delete_ast(fid) is True and store.delete_ast(fid) is False
    assert store.get_ast(fid) is None


def test_list_ast_errors(store, tmp_path):
    bad = register(store, tmp_path, "b.py", "one")
    good = register(store, tmp_path, "a.py", "one")
    other = register(store, tmp_path, "c.py", "two")
    for fid, has_errors in ((bad, True), (good, False), (other, True)):
        store.save_ast(fid, "python", "h", {}, has_errors=has_errors)
    entry = {"file_id": bad, "file_path": str(tmp_path / "b.py"), "language": "python"}
    assert store.list_ast_errors("one") == [entry]
    assert [e["file_id"] for e in store.list_ast_errors()] == [bad, other]


def test_save_ast_rejects_bad_input(store, tmp_path):
    with pytest.raises(StorageNotFoundError):
        store.save_ast("f_nope", "python", "h", {})
    fid = register(store, tmp_path)
    deep = []
    for _ in range(100_000):
        deep = [deep]
    for data, kwargs in [
        (1, {}),
        ("not json", {}),
        ({}, {"ast_format": "sexp_zlib"}),
        ({"x": float("nan")}, {}),
        ({"x": deep}, {}),
        ("\ud800", {"ast_format": "sexp_zlib"}),
        ({}, {"node_count": 2**70}),
    ]:
        with pytest.raises(ValueError):
            store.save_ast(fid, "python", "h", data, **kwargs)
    assert store.get_ast(fid) is None

import pytest

from ctxstore.errors import StorageConflictError
from helpers import backdate

CONTENT = "中文\r\nline\r\n".encode()


def edit_files(*paths):
    return [{"path": p, "before_hash": "h0", "after_hash": "h1", "before_content": CONTENT,
             "diff": "-a\n+b"} for p in paths]


def test_code_edit_lifecycle(store):
    files = edit_files("/r/a.py", "/r/b.py")
    store.record_code_edit("e1", repo="r", uri="code://r/a.py#f", op="replace", files=files)
    got = store.get_code_edit("e1")
    assert [f["before_content"] for f in got["files"]] == [CONTENT, CONTENT]
    with pytest.raises(StorageConflictError):
        store.record_code_edit("e1", repo="r", uri="u", op="replace", files=files)
    assert store.mark_code_edit_undone("e1") is True and store.mark_code_edit_undone("e1") is False
    store.record_code_edit("e2", repo="r", uri="u", op="delete", files=files[1:])
    assert [e["edit_id"] for e in store.list_code_edits(path="/r/a.py")] == ["e1"]
    backdate(store, "code_edits", "created_at", days=31, where="edit_id='e1'")
    assert store.purge_code_edits(30) == 1
    assert store.get_code_edit("e1") is None
    assert [e["edit_id"] for e in store.list_code_edits()] == ["e2"]


def test_get_and_list_shapes(store):
    store.record_code_edit("e1", repo="r", uri="u1", op="replace",
                           files=edit_files("/r/b.py", "/r/a.py"))
    store.record_code_edit("e2", repo="s", uri="u2", op="delete", files=edit_files("/r/a.py"))
    got = store.get_code_edit("e1")
    assert got == {
        "edit_id": "e1", "repo": "r", "uri": "u1", "op": "replace", "status": "applied",
        "created_at": got["created_at"], "undone_at": None,
        "files": edit_files("/r/b.py", "/r/a.py"),
    }
    newest, oldest = store.list_code_edits()
    assert (newest["edit_id"], oldest["edit_id"]) == ("e2", "e1")
    assert oldest == {key: value for key, value in got.items() if key != "files"} | {
        "paths": ["/r/a.py", "/r/b.py"]}
    # A path filter selects edits; each still lists all of its paths.
    assert store.list_code_edits(path="/r/b.py") == [oldest]
    assert store.list_code_edits(repo="r") == [oldest]
    assert store.list_code_edits(limit=1) == [newest]
    assert store.get_code_edit("nope") is None
    assert store.mark_code_edit_undone("nope") is False
    store.mark_code_edit_undone("e1")
    undone = store.get_code_edit("e1")
    assert undone["status"] == "undone" and undone["undone_at"] is not None


@pytest.mark.parametrize("files", [
    [],
    "x",
    ["x"],
    [{}],
    [{"path": 1}],
    [{"path": "/a", "before_content": "text"}],
    [{"path": "/a", "other": 1}],
    [{"path": "/a"}, {"path": "/a"}],
])
def test_record_rejects_bad_files(store, files):
    with pytest.raises(ValueError):
        store.record_code_edit("e", repo="r", uri="u", op="replace", files=files)
    assert store.get_code_edit("e") is None


def test_bad_limits(store):
    for call in (lambda: store.list_code_edits(limit=0),
                 lambda: store.list_code_edits(limit=2**70),
                 lambda: store.purge_code_edits(-1),
                 lambda: store.purge_code_edits(10**9)):
        with pytest.raises(ValueError):
            call()

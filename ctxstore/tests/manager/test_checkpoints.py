import pytest

from ctxstore.manager import checkpoints
from ctxstore.manager.checkpoints import _write_checkpoint, _write_writes
from helpers import manager_only


def put(store, cid="c", thread="t", ns="", **kwargs):
    kwargs = {"parent_checkpoint_id": None, "type": None, "checkpoint": b"x", "metadata": {},
              **kwargs}
    store.put_checkpoint(thread, ns, cid, **kwargs)


def write(idx=0, value=b"a", **extra):
    return {"idx": idx, "channel": "ch", "type": None, "value": value, **extra}


def test_latest_specific_and_branch(store):
    blob = b"\x00\x01\r\n" + "中".encode()
    for cid, parent in [("cp1", None), ("cp2", "cp1"), ("cp3", "cp2")]:
        store.put_checkpoint("t", "", cid, parent_checkpoint_id=parent, type="msgpack",
                             checkpoint=blob, metadata={"step": cid})
    assert store.get_checkpoint("t")["checkpoint_id"] == "cp3"
    assert store.get_checkpoint("t", "", "cp1")["checkpoint"] == blob
    store.put_checkpoint("t", "", "cp2b", parent_checkpoint_id="cp1", type="msgpack",
                         checkpoint=blob, metadata={})
    parents = {c["checkpoint_id"]: c["parent_checkpoint_id"] for c in store.list_checkpoints("t")}
    assert parents == {"cp1": None, "cp2": "cp1", "cp3": "cp2", "cp2b": "cp1"}
    assert [c["checkpoint_id"] for c in store.list_checkpoints("t", before="cp3", limit=1)] == ["cp2b"]


def test_writes_idx_rules_and_delete(store):
    put(store)
    put(store, thread="u")
    for idx in (0, -1):
        for value in (b"a", b"b"):
            store.put_checkpoint_writes("t", "", "c", "task", [write(idx, value)])
    vals = {pw["idx"]: pw["value"] for pw in store.get_checkpoint("t")["pending_writes"]}
    assert vals == {0: b"a", -1: b"b"}
    assert store.delete_checkpoint_thread("t") == 1
    assert store.delete_checkpoint_thread("t") == 0
    assert store.get_checkpoint("t") is None and store.get_checkpoint("u") is not None


def test_get_shape_and_write_order(store):
    put(store, type="json", metadata={"名": "值"})
    store.put_checkpoint_writes("t", "", "c", "b", [write(1), write(0)], task_path="p/b")
    store.put_checkpoint_writes("t", "", "c", "a", [write(2, b"\x00")])
    got = store.get_checkpoint("t", "", "c")
    assert got.pop("created_at").endswith("Z")
    writes = got.pop("pending_writes")
    assert got == {"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": "c",
                   "parent_checkpoint_id": None, "type": "json", "checkpoint": b"x",
                   "metadata": {"名": "值"}}
    assert [(w["task_id"], w["idx"]) for w in writes] == [("a", 2), ("b", 0), ("b", 1)]
    assert writes[0] == {"task_id": "a", "task_path": "", "idx": 2, "channel": "ch",
                         "type": None, "value": b"\x00"}
    assert writes[1]["task_path"] == "p/b"
    assert store.get_checkpoint("t", "", "nope") is None
    assert store.get_checkpoint("t", "other") is None


def test_put_again_overwrites(store):
    put(store, metadata={"n": 1})
    store.put_checkpoint_writes("t", "", "c", "task", [write()])
    put(store, checkpoint=b"y", type="json", parent_checkpoint_id="p", metadata={"n": 2})
    [only] = store.list_checkpoints("t")
    assert (only["checkpoint"], only["type"], only["parent_checkpoint_id"], only["metadata"]) == (
        b"y", "json", "p", {"n": 2})
    assert len(store.get_checkpoint("t")["pending_writes"]) == 1


def test_list_filters(store):
    put(store, "1", metadata={"source": "loop", "step": 1})
    put(store, "2", metadata={"source": "input", "step": 2})
    put(store, "3", ns="sub", metadata={"source": "loop", "step": 3})
    put(store, "4", thread="u")

    def ids(*args, **kwargs):
        return [c["checkpoint_id"] for c in store.list_checkpoints(*args, **kwargs)]

    assert ids() == ["4", "3", "2", "1"]
    assert ids("t") == ["3", "2", "1"]
    assert ids("t", checkpoint_ns="") == ["2", "1"]
    assert ids("t", checkpoint_ns="sub") == ["3"]
    assert ids(filter={"source": "loop"}) == ["3", "1"]
    assert ids(filter={"source": "loop", "step": 1}) == ["1"]
    assert ids(filter={"source": "loop"}, limit=1) == ["3"]
    assert "pending_writes" not in store.list_checkpoints("t")[0]


@pytest.mark.parametrize("kwargs", [
    {"limit": 0},
    {"filter": {"a.b": 1}},
    {"filter": {"a": [1]}},
    {"filter": [1]},
    {"filter": {"a": 2**70}},
])
def test_bad_list_arguments(store, kwargs):
    put(store)
    with pytest.raises(ValueError):
        store.list_checkpoints(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"thread": None},
    {"cid": None},
    {"ns": None},
    {"checkpoint": "text"},
    {"checkpoint": None},
    {"metadata": {"x": object()}},
    {"metadata": [1]},
])
def test_bad_checkpoint(store, kwargs):
    with pytest.raises(ValueError):
        put(store, **kwargs)
    assert store.list_checkpoints() == []


@pytest.mark.parametrize("bad", [
    None,
    {"idx": 1, "channel": "ch", "type": None},
    write("1"),
    write(2**70),
    write(1, "text"),
    write(1, extra=True),
    {**write(1), "channel": None},
])
def test_bad_write_writes_nothing(store, bad):
    with pytest.raises(ValueError):
        store.put_checkpoint_writes("t", "", "c", "task", [write(0), bad])
    put(store)
    assert store.get_checkpoint("t")["pending_writes"] == []


@manager_only
def test_helpers_join_the_outer_transaction(store):
    cp = {"thread_id": "t", "checkpoint_id": "c", "checkpoint": b"x"}
    with pytest.raises(RuntimeError):
        with store._write() as conn:
            _write_checkpoint(conn, cp)
            _write_writes(conn, "t", "", "c", "task", [write()])
            raise RuntimeError
    assert store.get_checkpoint("t") is None
    with store._write() as conn:
        _write_checkpoint(conn, cp)
        _write_writes(conn, "t", "", "c", "task", [write()])
    got = store.get_checkpoint("t")
    assert (got["checkpoint_ns"], got["metadata"], len(got["pending_writes"])) == ("", {}, 1)


@manager_only
@pytest.mark.parametrize("cp", [None, {"thread_id": "t"}, {"thread_id": "t", "checkpoint_id": "c",
                                                           "checkpoint": b"x", "nope": 1}])
def test_bad_checkpoint_object(store, cp):
    with pytest.raises(ValueError):
        with store._write() as conn:
            _write_checkpoint(conn, cp)


@manager_only
def test_method_kinds(store):
    kinds = {name: getattr(store, name).__storage_method__.kind for name in (
        "put_checkpoint", "put_checkpoint_writes", "get_checkpoint", "list_checkpoints",
        "delete_checkpoint_thread")}
    assert kinds == {"put_checkpoint": "idempotent", "put_checkpoint_writes": "idempotent",
                     "get_checkpoint": "read", "list_checkpoints": "read",
                     "delete_checkpoint_thread": "idempotent"}


@manager_only
def test_get_checkpoint_reads_row_and_writes_in_one_snapshot(store, store_factory, monkeypatch):
    put(store)
    store.put_checkpoint_writes("t", "", "c", "task", [write()])
    other = store_factory()
    read_writes = checkpoints._pending_writes

    def delete_then_read(*args):
        assert other.delete_checkpoint_thread("t") == 1  # committed between the two reads
        return read_writes(*args)

    monkeypatch.setattr(checkpoints, "_pending_writes", delete_then_read)
    assert len(store.get_checkpoint("t")["pending_writes"]) == 1
    assert not store._conn().in_transaction
    monkeypatch.undo()
    assert store.get_checkpoint("t") is None

from decimal import Decimal
from fractions import Fraction

import pytest

from ctxstore.errors import StorageNotFoundError
from ctxstore.timeutil import days_ago_iso
from helpers import backdate, manager_only


class Float(float):
    """A float subclass, like numpy.float64."""


def test_invalidate_hides_fact(store):
    uri = store.save_fact({"scope": "project:billing", "statement": "發票用 UTC"})
    store.invalidate_fact(uri)
    assert store.get_facts("project:billing") == []
    assert [f["uri"] for f in store.get_facts("project:billing", include_invalid=True)] == [uri]


def test_fact_is_searchable(store):
    store.save_fact({"scope": "user:u1", "statement": "偏好繁體中文"})
    assert store.search_fts("繁體中文", module="memory")[0]["item_uri"].startswith("mem://user:u1/")


def test_purge_keeps_user_instructions(store):
    u = store.save_message("s1", "user", "請用繁中", kind="event", metadata={"source": "user"})
    s = store.save_message("s1", "assistant", "step 摘要", kind="event", metadata={"source": "step"})
    store.mark_consolidated([u, s])
    backdate(store, "messages", "created_at", days=40, where="1=1")
    assert store.purge_messages(30) == 1
    assert [m["id"] for m in store.list_messages("session:s1", metadata_filter={"source": "user"})] == [u]


def test_list_messages_after_id_and_bad_key(store):
    ids = [store.save_message("s1", "user", str(i)) for i in range(3)]
    assert [m["id"] for m in store.list_messages("session:s1", after_id=ids[0])] == ids[1:]
    with pytest.raises(ValueError):
        store.list_messages("session:s1", metadata_filter={"a') or 1=1 --": 1})


def test_fact_fields_and_index_rows(store):
    uri = store.save_fact({
        "scope": "project:billing", "statement": "發票用 UTC", "entities": ["發票"],
        "valid_from": "2026-01-01T00:00:00.000Z", "source_message_ids": [1, 2],
        "confidence": 0.5, "embedding": [1.0, 0.0, 0.0, 0.0]})
    prefix, _, suffix = uri.rpartition("/f_")
    assert prefix == "mem://project:billing" and len(suffix) == 12
    [fact] = store.get_facts("project:billing")
    assert fact.pop("created_at")
    assert fact == {
        "uri": uri, "scope": "project:billing", "statement": "發票用 UTC", "entities": ["發票"],
        "valid_from": "2026-01-01T00:00:00.000Z", "invalid_at": None,
        "source_message_ids": [1, 2], "confidence": 0.5}
    item = store.get_item(uri)
    assert (item["module"], item["kind"], item["l0"]) == ("memory", "fact", "發票用 UTC")
    [hit] = store.search_vector([1.0, 0.0, 0.0, 0.0], module="memory")
    assert (hit["item_uri"], hit["text"], hit["score"]) == (uri, "發票用 UTC", 0)


def test_fact_defaults(store):
    uri = store.save_fact({"scope": "user:u1", "statement": "a"})
    [fact] = store.get_facts("user:u1")
    assert fact["valid_from"].endswith("Z")
    assert (fact["entities"], fact["source_message_ids"], fact["confidence"]) == ([], [], None)
    assert store.search_vector([0.0] * 4, module="memory") == []
    assert [h["item_uri"] for h in store.search_fts("a", module="memory")] == [uri]


def test_get_facts_newest_first_by_scope_and_limit(store):
    a, b = (store.save_fact({"scope": "user:u1", "statement": s}) for s in "ab")
    store.save_fact({"scope": "user:u2", "statement": "c"})
    assert [f["uri"] for f in store.get_facts("user:u1")] == [b, a]
    assert [f["uri"] for f in store.get_facts("user:u1", limit=1)] == [b]
    with pytest.raises(ValueError):
        store.get_facts("user:u1", limit=0)


_BAD_FACTS = [
    None,
    {"scope": "s"},
    {"statement": "x"},
    {"scope": "s", "statement": 1},
    {"scope": "s", "statement": "x", "nope": 1},
    {"scope": "s", "statement": "x", "entities": "x"},
    {"scope": "s", "statement": "x", "source_message_ids": 1},
    {"scope": "s", "statement": "x", "confidence": "high"},
    {"scope": "s", "statement": "x", "confidence": float("nan")},
    {"scope": "s", "statement": "x", "confidence": True},
    {"scope": "s", "statement": "x", "confidence": -0.1},
    {"scope": "s", "statement": "x", "confidence": 1.1},
    {"scope": "s", "statement": "x", "confidence": 10**400},
    {"scope": "s", "statement": "x", "entities": [object()]},
    {"scope": "s", "statement": "x", "entities": [{(1, 2): 3}]},
    {"scope": "s", "statement": "x", "source_message_ids": [b"1"]},
    {"scope": "s", "statement": "x", "valid_from": 1},
    {"scope": "s", "statement": "x", "embedding": [1.0]},
]


@manager_only
@pytest.mark.parametrize("fact", _BAD_FACTS)
def test_bad_fact_writes_nothing(store, fact):
    with pytest.raises(ValueError):
        store.save_fact(fact)
    for table in ("memory_facts", "items", "chunks"):
        assert store._conn().execute(f"select count(*) from {table}").fetchone()[0] == 0


@pytest.mark.parametrize("fact", _BAD_FACTS)
def test_bad_fact_leaves_nothing_to_read(store, fact):
    with pytest.raises(ValueError):
        store.save_fact(fact)
    assert store.get_facts("s", include_invalid=True) == []
    assert store.search_fts("x", module="memory") == []


def test_invalidate_time_supersedes_and_retry(store):
    old = store.save_fact({"scope": "s", "statement": "old"})
    new = store.save_fact({"scope": "s", "statement": "new"})
    at = "2026-01-02T00:00:00.000Z"
    store.invalidate_fact(old, at=at, superseded_by=new)
    store.invalidate_fact(old, superseded_by=new)
    facts = {f["uri"]: f["invalid_at"] for f in store.get_facts("s", include_invalid=True)}
    assert facts == {old: at, new: None}
    assert store.get_neighbors(new) == [
        {"src_uri": new, "dst_uri": old, "rel": "supersedes", "metadata": {}}]


def test_invalidate_errors_change_nothing(store):
    uri = store.save_fact({"scope": "s", "statement": "x"})
    with pytest.raises(StorageNotFoundError):
        store.invalidate_fact("mem://s/f_missing")
    for bad in ({"superseded_by": 1}, {"superseded_by": ""}, {"at": 1}):
        with pytest.raises(ValueError):
            store.invalidate_fact(uri, **bad)
    assert [f["uri"] for f in store.get_facts("s")] == [uri]


def test_unconsolidated_messages(store):
    ids = [store.save_message(sid, "user", "x", metadata={"n": 1}) for sid in ("s1", "s2", "s1")]
    got = store.get_unconsolidated_messages()
    assert [m["id"] for m in got] == ids
    assert got[0]["metadata"] == {"n": 1}
    assert [m["id"] for m in store.get_unconsolidated_messages("s1")] == [ids[0], ids[2]]
    assert [m["id"] for m in store.get_unconsolidated_messages(limit=1)] == ids[:1]
    store.mark_consolidated([ids[0], 999])
    store.mark_consolidated([ids[0]])
    store.mark_consolidated([])
    assert [m["id"] for m in store.get_unconsolidated_messages()] == ids[1:]
    with pytest.raises(ValueError):
        store.get_unconsolidated_messages(limit=0)
    for bad in (1, ["1"], [True]):
        with pytest.raises(ValueError):
            store.mark_consolidated(bad)


def test_purge_keeps_recent_and_unconsolidated(store):
    old = store.save_message("s1", "user", "old, no source")
    pending = store.save_message("s1", "user", "old, not consolidated")
    backdate(store, "messages", "created_at", days=40, where="1=1")
    recent = store.save_message("s1", "user", "recent")
    store.mark_consolidated([old, recent])
    assert store.purge_messages(30) == 1
    assert store.purge_messages(30) == 0
    assert [m["id"] for m in store.list_messages("session:s1")] == [pending, recent]
    for bad in (-1, 10**9, "30", 1.5, True, None):
        with pytest.raises(ValueError):
            store.purge_messages(bad)


def test_list_messages_filters(store):
    a = store.save_message("s1", "user", "a", kind="event", metadata={"source": "user", "n": 1})
    b = store.save_message("s1", "user", "b", metadata={"source": "user", "n": 2})
    store.save_message("s2", "user", "c")

    def ids(**kwargs):
        return [m["id"] for m in store.list_messages("session:s1", **kwargs)]

    assert ids() == [a, b]
    assert ids(kind="event") == [a]
    assert ids(limit=1) == [a]
    assert ids(metadata_filter={"source": "user", "n": 2}) == [b]
    assert ids(metadata_filter={"missing": "x"}) == []
    for bad in ({"a\n": 1}, {"": 1}, {1: 1}, {"n": None}, {"n": [1]}, ["n"]):
        with pytest.raises(ValueError):
            ids(metadata_filter=bad)
    with pytest.raises(ValueError):
        ids(limit=0)


@manager_only
def test_method_kinds(store):
    kinds = {name: getattr(store, name).__storage_method__.kind for name in (
        "save_fact", "mark_consolidated", "invalidate_fact", "purge_messages",
        "get_unconsolidated_messages", "get_facts", "list_messages")}
    assert kinds == {
        "save_fact": "write", "mark_consolidated": "idempotent", "invalidate_fact": "idempotent",
        "purge_messages": "idempotent", "get_unconsolidated_messages": "read",
        "get_facts": "read", "list_messages": "read"}


def test_purge_far_past_cutoff_deletes_nothing(store):
    store.mark_consolidated([store.save_message("s1", "assistant", "recent")])
    assert store.purge_messages(400000) == 0
    assert days_ago_iso(400000).startswith("0")


@pytest.mark.parametrize("confidence", [0, 1])
def test_confidence_bounds_are_allowed(store, confidence):
    store.save_fact({"scope": "s", "statement": "x", "confidence": confidence})
    assert store.get_facts("s")[0]["confidence"] == confidence


def test_get_facts_orders_by_creation_time(store):
    a, b = (store.save_fact({"scope": "s", "statement": x}) for x in "ab")
    backdate(store, "memory_facts", "created_at", days=1, where=f"uri = '{b}'")
    assert [f["uri"] for f in store.get_facts("s")] == [a, b]


@manager_only
def test_invalidated_fact_is_not_searchable(store):
    vector = [1.0, 0.0, 0.0, 0.0]
    old = store.save_fact({"scope": "s", "statement": "發票用 UTC", "embedding": vector})
    new = store.save_fact({"scope": "s", "statement": "發票用台北時間", "embedding": vector})
    store.invalidate_fact(old)
    store.invalidate_fact(old)
    assert [h["item_uri"] for h in store.search_fts("發票")] == [new]
    assert [h["item_uri"] for h in store.search_vector(vector)] == [new]
    for table in ("chunks", "chunks_vec"):
        assert store._conn().execute(f"select count(*) from {table}").fetchone()[0] == 1
    assert store.get_item(old) is not None


def test_unserialisable_message_values(store):
    for metadata in ({"x": object()}, {(1, 2): 3}):
        with pytest.raises(ValueError):
            store.save_message("s1", "user", "x", metadata=metadata)
    with pytest.raises(ValueError):
        store.list_messages("session:s1", metadata_filter={"n": 10**400})


@manager_only
def test_confidence_accepts_a_fraction(store):
    store.save_fact({"scope": "s", "statement": "t", "confidence": Fraction(1, 2)})
    assert store.get_facts("s")[0]["confidence"] == 0.5


@pytest.mark.parametrize("confidence", [Float(0.5)])
def test_confidence_accepts_any_real(store, confidence):
    store.save_fact({"scope": "s", "statement": "t", "confidence": confidence})
    assert store.get_facts("s")[0]["confidence"] == 0.5


@pytest.mark.parametrize("confidence", [True, Fraction(3, 2), Float("nan"), Decimal("0.5"), 1j])
def test_confidence_rejects_non_reals_and_out_of_range(store, confidence):
    with pytest.raises(ValueError):
        store.save_fact({"scope": "s", "statement": "t", "confidence": confidence})

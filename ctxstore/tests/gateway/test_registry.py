import json

import pytest

from ctxstore.config import StorageConfig
from ctxstore.errors import (
    StorageInitError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageNotFoundError,
    StorageUnavailableError,
)
from ctxstore.local import LocalStorageClient
from ctxstore.registry import MethodRegistry
from ctxstore_client.methods import IDEMPOTENT_WHEN, METHODS


@pytest.fixture
def local(tmp_path):
    client = LocalStorageClient(tmp_path / "s", embedding_dim=4)
    yield client
    client.close()


def test_client_table_matches_registry():
    reg = MethodRegistry.from_manager()
    assert {n: reg.get(n).kind for n in reg.names()} == METHODS


def test_idempotent_when_names_a_real_parameter():
    reg = MethodRegistry.from_manager()
    schemas = {d["name"]: d["schema"] for d in reg.describe()}
    for name, parameter in IDEMPOTENT_WHEN.items():
        assert parameter in schemas[name]["properties"]


def test_validate_rejects_bad_args():
    with pytest.raises(StorageInvalidArgument):
        MethodRegistry.from_manager().get("get_messages").validate({"limit": "x"})


def test_validate_names_the_offending_arguments():
    spec = MethodRegistry.from_manager().get("get_messages")
    with pytest.raises(ValueError) as caught:
        spec.validate({"limit": "x", "nope": 1})
    for name in ("session_id", "limit", "nope"):
        assert name in caught.value.message
    args = {"session_id": "s", "limit": 3}
    assert spec.validate(args) == args


@pytest.mark.parametrize("name, args", [
    ("get_messages", {"session_id": 5}),
    ("get_messages", {"session_id": "s", "limit": True}),
    ("get_messages", {"session_id": "s", "limit": 1.0}),
    ("purge_messages", {"older_than_days": True}),
    ("commit_run_state", {"commit_id": None, "run_id": "r"}),
    ("commit_run_state", {"commit_id": "c", "run_id": "r", "events": {}}),
    ("save_ast", {"file_id": "f", "language": None, "content_hash": "h", "ast_data": {}}),
    ("save_ast", {"file_id": "f", "language": "py", "content_hash": "h", "ast_data": 1}),
    ("get_neighbors", {"uri": "u", "direction": "up"}),
    ("list_runs", {"status": 1}),
    ("read_file", {"file_id": b"f"}),
    ("save_content", {"uri": "u", "body": None}),
])
def test_validate_checks_basic_types(name, args):
    with pytest.raises(ValueError):
        MethodRegistry.from_manager().get(name).validate(args)


def test_validate_accepts_optional_and_union_values():
    reg = MethodRegistry.from_manager()
    reg.get("save_message").validate({"session_id": None, "role": "user", "content": "x"})
    reg.get("list_runs").validate({"status": ["a"]})
    reg.get("list_runs").validate({"status": "a"})
    reg.get("save_json").validate({"name": "n", "data": []})


def test_unknown_method():
    with pytest.raises(StorageNotFoundError):
        MethodRegistry.from_manager().get("drop_everything")


def test_backup_not_batchable_not_http():
    s = MethodRegistry.from_manager().get("backup")
    assert (s.batchable, s.http) == (False, False)


def test_describe():
    reg = MethodRegistry.from_manager()
    described = {d["name"]: d for d in reg.describe()}
    assert set(described) == set(METHODS)
    json.dumps(list(described.values()))
    entry = described["get_messages"]
    assert (entry["kind"], entry["batchable"]) == ("read", True)
    assert list(entry["schema"]["properties"]) == ["session_id", "limit"]
    assert entry["schema"]["required"] == ["session_id"]
    assert "self" not in described["health"]["schema"].get("properties", {})


def test_local_client_refuses_when_locked(tmp_path):
    a = LocalStorageClient(tmp_path / "s", embedding_dim=4)
    with pytest.raises(StorageInitError):
        LocalStorageClient(tmp_path / "s", embedding_dim=4)
    a.close()
    a.close()
    LocalStorageClient(tmp_path / "s", embedding_dim=4).close()


def test_failed_start_releases_the_lock(tmp_path):
    LocalStorageClient(tmp_path / "s", embedding_dim=4).close()
    with pytest.raises(StorageInitError):
        LocalStorageClient(tmp_path / "s", embedding_dim=8)
    LocalStorageClient(tmp_path / "s", embedding_dim=4).close()


def test_closed_client_refuses_calls(tmp_path):
    client = LocalStorageClient(tmp_path / "s", embedding_dim=4)
    client.close()
    with pytest.raises(StorageUnavailableError):
        client.health()


@pytest.mark.parametrize("call", [
    lambda s: s.get_messages(session_id=5),
    lambda s: s.purge_messages(older_than_days=True),
    lambda s: s.commit_run_state(commit_id=None, run_id="r"),
    lambda s: s.save_ast("f", None, "h", {}),
    lambda s: s.get_messages(),
    lambda s: s.get_messages("s", nope=1),
    lambda s: s.get_messages("s", 1, 2),
    lambda s: s.get_messages("s", session_id="s"),
    lambda s: s.load_json("../x"),
    lambda s: s.save_json("n", {1: "a"}),
    lambda s: s.save_json("n", {"v": object()}),
])
def test_local_client_bad_arguments(local, call):
    with pytest.raises(StorageInvalidArgument) as caught:
        call(local)
    assert caught.value.code == "INVALID_ARGUMENT"


def test_local_client_unknown_method(local):
    with pytest.raises(AttributeError):
        local.drop_everything()


def test_local_client_looks_up_handlers_at_call_time(local, monkeypatch):
    monkeypatch.setattr(local._manager, "job_stats", lambda module=None: {"patched": 1})
    assert local.job_stats() == {"patched": 1}


def test_batch_results_in_order(local):
    with local.batch() as b:
        b.save_message("s1", "user", "a")
        b.save_message(session_id="s1", role="user", content="b")
    assert len(b.results) == 2 and all(isinstance(r, int) for r in b.results)
    assert [m["content"] for m in local.get_messages("s1")] == ["a", "b"]


def test_batch_rolls_back_all(local):
    with pytest.raises(StorageInvalidArgument) as caught:
        with local.batch() as b:
            b.save_message("s1", "user", "a")
            b.upsert_item({"uri": "u", "module": "docs", "kind": "doc"})
            b.upsert_item({"module": "docs"})
    assert caught.value.op_index == 2
    assert local.get_messages("s1") == [] and local.get_item("u") is None


def test_batch_keeps_the_error_type(local):
    with pytest.raises(StorageNotFoundError) as caught:
        with local.batch() as b:
            b.save_message("s1", "user", "a")
            b.complete_job(99)
    assert caught.value.op_index == 1
    assert local.get_messages("s1") == []


@pytest.mark.parametrize("name", ["get_item", "claim_job", "save_json", "save_file",
                                  "delete_file", "backup"])
def test_batch_rejects_reads_and_unbatchable(local, name):
    with pytest.raises(StorageInvalidArgument):
        with local.batch() as b:
            getattr(b, name)()


def test_batch_limit(local):
    with pytest.raises(StorageInvalidArgument):
        with local.batch() as b:
            for _ in range(501):
                b.save_message("s1", "user", "a")
    assert local.get_messages("s1") == []


def test_batch_not_sent_when_the_block_raises(local):
    with pytest.raises(RuntimeError):
        with local.batch() as b:
            b.save_message("s1", "user", "a")
            raise RuntimeError
    assert b.results is None and local.get_messages("s1") == []


def test_local_client_uses_the_configured_dictionary(tmp_path):          # T3
    words = tmp_path / "dict.txt"
    words.write_text("員工 100 n\n請假 100 v\n", encoding="utf-8")
    config = StorageConfig(root=tmp_path / "s", embedding_dim=4, dictionary=words)
    client = LocalStorageClient(config)
    try:
        assert client.root == tmp_path / "s" and client.health()["embedding_dim"] == 4
        client.upsert_item({"uri": "u", "module": "docs", "kind": "doc"})
        client.replace_chunks("u", [{"text": "員工請假", "embedding": None}])
        assert [h["item_uri"] for h in client.search_fts("請假")] == ["u"]
        # With the default dictionary this would match; here the word is one term.
        assert client.search_fts("假") == []
    finally:
        client.close()


def test_local_client_keeps_embedding_keys_in_data(local):             # R18
    local.save_json("n", {"embedding": [123456789]})
    assert local.load_json("n") == {"embedding": [123456789]}
    local.save_message("s1", "user", "x", metadata={"embedding": [0.1]})
    assert local.get_messages("s1")[0]["metadata"] == {"embedding": [0.1]}


def test_local_client_still_sends_vectors(local):
    local.upsert_item({"uri": "u", "module": "docs", "kind": "doc"})
    local.replace_chunks("u", [{"text": "a", "embedding": [1.0, 0.0, 0.0, 0.0]}])
    assert [h["item_uri"] for h in local.search_vector([1.0, 0.0, 0.0, 0.0])] == ["u"]


def test_result_that_cannot_be_sent_after_a_write_is_internal(local, monkeypatch):
    save_json = local._manager.save_json

    def saves_then_returns_junk(name, data):
        save_json(name, data)
        return object()

    monkeypatch.setattr(local._manager, "save_json", saves_then_returns_junk)
    with pytest.raises(StorageInternalError):
        local.save_json("n", {"a": 1})
    assert local.load_json("n") == {"a": 1}

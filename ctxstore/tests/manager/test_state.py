import pytest

from ctxstore.errors import StorageConflictError, StorageNotFoundError
from helpers import run_two_threads, manager_only

EVENT = {"type": "x", "ts": "t", "data": {}}


def new_run(store, **fields):
    sid = store.create_session({})
    return sid, store.create_run({"session_id": sid, "status": "running", **fields})


def checkpoint(cid="cp1", **extra):
    return {"thread_id": "t", "checkpoint_id": cid, "checkpoint": b"x", **extra}


def write(idx=0, task_id="a", cid="cp1", **extra):
    return {"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": cid, "task_id": task_id,
            "idx": idx, "channel": "ch", "type": None, "value": b"v", **extra}


def test_commit_idempotent(store):
    sid = store.create_session({"title": "t"})
    rid = store.create_run({"session_id": sid, "status": "running"})
    ev = [{"type": "progress", "ts": "2026-12-26T00:00:00Z", "data": {"current": 1}}]
    assert store.commit_run_state("c1", rid, events=ev) == [1]
    assert store.commit_run_state("c1", rid, events=ev) == [1]
    assert len(store.read_run_events(rid)) == 1


def test_commit_rolls_back_on_checkpoint_error(store):
    _, rid = new_run(store)
    with pytest.raises(ValueError):
        store.commit_run_state("c2", rid, run_fields={"status": "paused"}, events=[EVENT],
                               checkpoint={"thread_id": "t"})  # missing required fields
    assert store.get_run(rid)["status"] == "running" and store.read_run_events(rid) == []
    assert store.commit_run_state("c2", rid, events=[EVENT]) == [1]  # commit_id not used up


def test_commit_rolls_back_on_write_error(store):
    _, rid = new_run(store)
    for bad in [write(value="not bytes"), write(extra=1), {"idx": 0}, write(task_id=["a"])]:
        with pytest.raises(ValueError):
            store.commit_run_state("c", rid, events=[EVENT], checkpoint=checkpoint(),
                                   writes=[write(), bad])
    assert store.get_checkpoint("t") is None and store.read_run_events(rid) == []


def test_commit_checkpoint_and_grouped_writes(store):
    _, rid = new_run(store)
    writes = [write(0, "a"), write(0, "b", task_path="p"), write(1, "a"), write(0, "a", cid="cp2")]
    store.commit_run_state("c", rid, checkpoint=checkpoint(), writes=writes)
    stored = store.get_checkpoint("t", "", "cp1")["pending_writes"]
    assert [(w["task_id"], w["task_path"], w["idx"]) for w in stored] == [
        ("a", "", 0), ("a", "", 1), ("b", "p", 0)]
    store.put_checkpoint("t", "", "cp2", parent_checkpoint_id="cp1", type=None,
                         checkpoint=b"y", metadata={})
    assert len(store.get_checkpoint("t", "", "cp2")["pending_writes"]) == 1


@manager_only
def test_commit_updates_run_and_session(store):
    sid, rid = new_run(store, limits={"steps": 5})
    other = store.create_session({})
    store._conn().execute("UPDATE conversations SET updated_at = '2000-01-01T00:00:00.000Z'")
    store._conn().execute("UPDATE runs SET updated_at = '2000-01-01T00:00:00.000Z'")
    store.commit_run_state("c", rid, run_fields={"status": "paused", "note": "n"})
    run = store.get_run(rid)
    assert (run["status"], run["note"], run["limits"]) == ("paused", "n", {"steps": 5})
    assert run["updated_at"] > "2000-01-01T00:00:00.000Z"
    assert store.get_session(sid)["updated_at"] > "2000-01-01T00:00:00.000Z"
    assert [s["session_id"] for s in store.list_sessions()] == [sid, other]


def test_read_run_events_paging(store):
    _, rid = new_run(store)
    events = [{"type": "x", "ts": str(n), "data": {"n": n, "中": None}} for n in range(5)]
    assert store.commit_run_state("c", rid, events=events) == [1, 2, 3, 4, 5]
    assert store.read_run_events(rid, after_seq=2, limit=2) == [
        {"seq": 3, **events[2]}, {"seq": 4, **events[3]}]
    with pytest.raises(ValueError):
        store.read_run_events(rid, limit=0)


def test_concurrent_commits_contiguous(store_factory):
    s = store_factory()
    _, rid = new_run(s)

    def work(w):
        client = store_factory()
        return [client.commit_run_state(f"{w}-{i}", rid, events=[EVENT]) for i in range(100)]

    run_two_threads(work)
    assert [e["seq"] for e in s.read_run_events(rid)] == list(range(1, 201))


def test_list_sessions_summary(store):
    sid = store.create_session({"title": "a"})
    main = store.create_run(
        {"session_id": sid, "status": "paused", "pause_reason": "user_stop", "loop": "react"})
    for _ in range(2):
        store.create_run({"session_id": sid, "status": "awaiting_approval",
                          "parent_run_id": main, "pending_approvals": 1})
    [s] = store.list_sessions()
    assert s["latest_run"] == {
        "run_id": main, "status": "paused", "pause_reason": "user_stop", "loop": "react"}
    assert s["pending_approvals"] == 2
    store.update_session(sid, {"title": "新標題", "title_source": "user"})
    assert store.list_sessions()[0]["title"] == store.get_session(sid)["meta"]["title"] == "新標題"


def test_session_without_runs_and_missing_session(store):
    sid = store.create_session({})
    [s] = store.list_sessions()
    assert (s["session_id"], s["title"], s["latest_run"], s["pending_approvals"]) == (
        sid, None, None, 0)
    assert store.get_session("nope") is None and store.get_run("nope") is None
    with pytest.raises(StorageNotFoundError):
        store.update_session("nope", {})
    with pytest.raises(StorageNotFoundError):
        store.create_run({"session_id": "nope", "status": "queued"})


def test_unknown_run_and_extra_fields(store):
    with pytest.raises(StorageNotFoundError):
        store.commit_run_state("c", "nope")
    sid = store.create_session({})
    rid = store.create_run({"session_id": sid, "status": "queued", "limits": {"steps": 5}})
    assert store.get_run(rid)["limits"] == {"steps": 5}
    assert store.list_runs(session_id=sid, status=["queued", "running"])[0]["run_id"] == rid
    assert store.list_runs(status="queued")[0]["run_id"] == rid
    assert store.list_runs(status=[]) == [] and store.list_runs(status="done") == []


@pytest.mark.parametrize("run", [
    {"status": "queued"},
    {"session_id": "s"},
    {"session_id": "s", "status": None},
    {"session_id": "s", "status": "queued", "pending_approvals": None},
    {"session_id": "s", "status": "queued", "loop": 1},
    {"session_id": "s", "status": "queued", "run_id": "mine"},
])
def test_create_run_rejects_bad_input(store, run):
    with pytest.raises(ValueError):
        store.create_run(run)


def test_commit_rejects_bad_events_and_fields(store):
    _, rid = new_run(store)
    for kwargs in [
        {"events": [{"type": "x", "ts": "t"}]},
        {"events": [{**EVENT, "seq": 9}]},
        {"events": [{**EVENT, "type": None}]},
        {"run_fields": {"status": None}},
        {"run_fields": {"created_at": "x"}},
    ]:
        with pytest.raises(ValueError):
            store.commit_run_state("c", rid, **kwargs)
    with pytest.raises(ValueError):
        store.commit_run_state("c", rid, run_fields={"session_id": store.create_session({})})
    assert store.read_run_events(rid) == []


@manager_only
def test_create_run_surfaces_its_session(store):
    first, second = store.create_session({}), store.create_session({})
    store._conn().execute("UPDATE conversations SET updated_at = '2000-01-01T00:00:00.000Z'")
    assert [s["session_id"] for s in store.list_sessions()] == [second, first]
    store.create_run({"session_id": first, "status": "queued"})
    assert [s["session_id"] for s in store.list_sessions()] == [first, second]


def test_commit_id_of_another_run_conflicts(store):
    _, rid = new_run(store)
    _, other = new_run(store)
    store.commit_run_state("c", rid, events=[EVENT])
    with pytest.raises(StorageConflictError) as caught:
        store.commit_run_state("c", other, events=[EVENT])
    assert caught.value.code == "CONFLICT"
    assert store.read_run_events(other) == []

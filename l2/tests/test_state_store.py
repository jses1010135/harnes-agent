"""One contract, run against InMemoryStateStore and against L3StateStore over a fake L3."""

import asyncio

import pytest
from mcp import MCPError
from mcp_types import INVALID_PARAMS, METHOD_NOT_FOUND

from agentloop.mcp.state_store import (
    InMemoryStateStore,
    L3StateStore,
    StateError,
    StateNotFound,
    StateUnavailable,
)
from fake_state_mcp import L3_MAX_REQUEST, FakeStateServer, free_port


@pytest.fixture
async def fake_server():
    server = FakeStateServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture(params=["memory", "l3"])
async def store(request):
    if request.param == "memory":
        yield InMemoryStateStore()
        return
    server = FakeStateServer()
    await server.start()
    store = L3StateStore(server.url)
    yield store
    await store.aclose()
    await server.stop()


@pytest.fixture
async def l3_store_down():
    store = L3StateStore(f"http://127.0.0.1:{free_port()}/state-mcp")
    yield store
    await store.aclose()


EV = [{"type": "progress", "ts": "t", "data": {}}]
TOO_BIG = b"x" * (L3_MAX_REQUEST * 3 // 4 + 1024)  # more than L3 takes, once in base64


async def _run(store, **fields):
    sid = await store.session_create({"title": "t"})
    rid = await store.run_create({"session_id": sid, "status": "running", **fields})
    return sid, rid


async def _tick():
    await asyncio.sleep(0.003)  # timestamps have milliseconds, as L4's do


def _checkpoint(cid, *, thread="t", ns="", payload=b"x", **extra):
    return {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": cid,
            "parent_checkpoint_id": None, "type": "msgpack", "checkpoint": payload,
            "metadata": {}, **extra}


def _write(idx, value, *, task="task", cid="1"):
    return {"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": cid, "task_id": task,
            "task_path": "p", "idx": idx, "channel": "c", "type": "msgpack", "value": value}


# -- commit and events

async def test_commit_idempotent_and_seq(store):
    _, rid = await _run(store)
    assert await store.commit("c1", rid, events=EV) == [1]
    assert await store.commit("c1", rid, events=EV) == [1]
    assert await store.commit("c2", rid, events=EV * 2) == [2, 3]
    assert [e["seq"] for e in await store.events_read(rid, 0)] == [1, 2, 3]


async def test_seq_is_per_run(store):
    sid, first = await _run(store)
    second = await store.run_create({"session_id": sid, "status": "running"})
    assert await store.commit("a", first, events=EV) == [1]
    assert await store.commit("b", second, events=EV) == [1]


async def test_replayed_commit_changes_nothing(store):
    _, rid = await _run(store)
    await store.commit("c", rid, run_fields={"status": "paused"}, events=EV)
    await store.commit("d", rid, run_fields={"status": "completed"})
    await store.commit("c", rid, run_fields={"status": "paused"}, events=EV)
    assert (await store.run_get(rid))["status"] == "completed"
    assert len(await store.events_read(rid, 0)) == 1


async def test_commit_id_of_another_run_is_a_conflict(store):
    sid, first = await _run(store)
    second = await store.run_create({"session_id": sid, "status": "running"})
    await store.commit("c", first)
    with pytest.raises(StateError) as caught:
        await store.commit("c", second)
    assert caught.value.code == "CONFLICT"


async def test_refused_commit_applies_nothing(store):
    _, rid = await _run(store)
    with pytest.raises(StateError):
        await store.commit("c", rid, run_fields={"status": "paused"}, events=EV,
                           writes=[_write(0, "not bytes")])
    assert (await store.run_get(rid))["status"] == "running"
    assert await store.events_read(rid, 0) == []
    assert await store.commit("c", rid, events=EV) == [1]


async def test_events_read_after_and_limit(store):
    _, rid = await _run(store)
    events = [{"type": "progress", "ts": f"t{n}", "data": {"n": n}} for n in range(5)]
    await store.commit("c", rid, events=events)
    assert await store.events_read(rid, 2, limit=2) == [
        {"seq": 3, "type": "progress", "ts": "t2", "data": {"n": 2}},
        {"seq": 4, "type": "progress", "ts": "t3", "data": {"n": 3}},
    ]


# -- sessions and runs

async def test_session_roundtrip_and_update(store):
    sid = await store.session_create({"title": "a", "extra": [1]})
    session = await store.session_get(sid)
    assert session["session_id"] == sid and session["meta"] == {"title": "a", "extra": [1]}
    await store.session_update(sid, {"title": "b"})
    assert (await store.session_get(sid))["meta"] == {"title": "b"}


async def test_session_list_newest_first_with_latest_run_and_approvals(store):
    old = await store.session_create({"title": "old"})
    await _tick()
    new = await store.session_create({})
    assert [s["session_id"] for s in await store.session_list()] == [new, old]

    await _tick()
    first = await store.run_create(
        {"session_id": old, "status": "completed", "pending_approvals": 1})
    await _tick()
    main = await store.run_create({"session_id": old, "status": "running", "loop": "react"})
    await _tick()
    await store.run_create({"session_id": old, "status": "running", "parent_run_id": main,
                            "pending_approvals": 2})
    assert first != main

    listed = await store.session_list()
    assert [s["session_id"] for s in listed] == [old, new]  # a new run moves it to the front
    assert listed[0]["title"] == "old" and listed[0]["meta"] == {"title": "old"}
    assert listed[0]["latest_run"] == {
        "run_id": main, "status": "running", "pause_reason": None, "loop": "react"}
    assert listed[0]["pending_approvals"] == 3
    assert listed[1]["latest_run"] is None and listed[1]["pending_approvals"] == 0

    await _tick()
    await store.session_update(new, {})
    assert [s["session_id"] for s in await store.session_list()] == [new, old]


async def test_run_record_and_run_fields(store):
    sid, rid = await _run(store, prompt="hi")
    run = await store.run_get(rid)
    assert (run["run_id"], run["session_id"], run["status"], run["prompt"]) == (
        rid, sid, "running", "hi")
    assert run["pause_reason"] is None and run["parent_run_id"] is None
    assert run["pending_approvals"] == 0 and run["created_at"] and run["updated_at"]
    await store.commit("c", rid, run_fields={"status": "paused", "pause_reason": "user_stop",
                                             "usage": {"steps": 1}})
    run = await store.run_get(rid)
    assert (run["status"], run["pause_reason"], run["prompt"], run["usage"]) == (
        "paused", "user_stop", "hi", {"steps": 1})


async def test_run_list_filters_and_is_oldest_first(store):
    sid, first = await _run(store)
    await _tick()
    second = await store.run_create({"session_id": sid, "status": "paused"})
    await _tick()
    _, other = await _run(store)

    async def ids(**kwargs):
        return [r["run_id"] for r in await store.run_list(**kwargs)]

    assert await ids() == [first, second, other]
    assert await ids(session_id=sid) == [first, second]
    assert await ids(status="paused") == [second]
    assert await ids(status=["paused", "running"]) == [first, second, other]
    assert await ids(session_id=sid, status=["running"]) == [first]
    assert await ids(status=[]) == []


@pytest.mark.parametrize("fields", [{"session_id": "s"}, {"run_id": "x"}, {"status": None},
                                    {"pending_approvals": -1}])
async def test_bad_run_fields_are_invalid(store, fields):
    _, rid = await _run(store)
    with pytest.raises(StateError) as caught:
        await store.commit("c", rid, run_fields=fields)
    assert caught.value.code == "INVALID_ARGUMENT"


async def test_not_found(store):
    assert await store.run_get("nope") is None
    assert await store.session_get("nope") is None
    with pytest.raises(StateNotFound):
        await store.commit("c", "nope")
    with pytest.raises(StateNotFound):
        await store.events_read("nope", 0)
    with pytest.raises(StateNotFound):
        await store.session_update("nope", {})
    with pytest.raises(StateNotFound):
        await store.run_create({"session_id": "nope", "status": "queued"})


# -- checkpoints

async def test_checkpoint_bytes_roundtrip(store):
    _, rid = await _run(store)
    await store.commit("c", rid, checkpoint=_checkpoint("1", payload=b"\x00\xff"))
    found = await store.checkpoint_get("t")
    assert found["checkpoint"] == b"\x00\xff" and found["pending_writes"] == []
    assert (found["checkpoint_id"], found["type"], found["parent_checkpoint_id"]) == (
        "1", "msgpack", None)


async def test_checkpoint_get_newest_or_by_id_with_writes(store):
    _, rid = await _run(store)
    assert await store.checkpoint_get("t") is None
    await store.commit("a", rid, checkpoint=_checkpoint("2", metadata={"step": 2}),
                       writes=[_write(1, b"b", cid="2"), _write(0, b"\x00a", cid="2")])
    await store.commit("b", rid, checkpoint=_checkpoint("1"))
    newest = await store.checkpoint_get("t")
    assert newest["checkpoint_id"] == "2" and newest["metadata"] == {"step": 2}
    assert [(w["idx"], w["value"], w["task_id"], w["channel"], w["task_path"])
            for w in newest["pending_writes"]] == [
        (0, b"\x00a", "task", "c", "p"), (1, b"b", "task", "c", "p")]
    assert (await store.checkpoint_get("t", checkpoint_id="1"))["pending_writes"] == []
    assert await store.checkpoint_get("t", checkpoint_id="3") is None
    assert await store.checkpoint_get("t", ns="other") is None


async def test_write_first_wins_but_negative_idx_replaces(store):
    _, rid = await _run(store)
    await store.commit("a", rid, checkpoint=_checkpoint("1"),
                       writes=[_write(0, b"first"), _write(-1, b"first")])
    await store.commit("b", rid, writes=[_write(0, b"second"), _write(-1, b"second")])
    writes = (await store.checkpoint_get("t"))["pending_writes"]
    assert [(w["idx"], w["value"]) for w in writes] == [(-1, b"second"), (0, b"first")]


async def test_checkpoint_list_and_thread_delete(store):
    _, rid = await _run(store)
    for n, (cid, ns, thread) in enumerate(
            [("1", "", "t"), ("2", "", "t"), ("3", "sub", "t"), ("4", "", "u")]):
        await store.commit(f"c{n}", rid, events=EV,
                           checkpoint=_checkpoint(cid, ns=ns, thread=thread))
    await store.commit("w", rid, writes=[_write(0, b"w")])

    async def ids(*args, **kwargs):
        return [c["checkpoint_id"] for c in await store.checkpoint_list(*args, **kwargs)]

    assert await ids("t") == ["3", "2", "1"]
    assert await ids("t", ns="") == ["2", "1"]
    assert await ids("t", before="3") == ["2", "1"]
    assert await ids("t", limit=1) == ["3"]
    listed = await store.checkpoint_list("t", limit=1)
    assert listed[0]["checkpoint"] == b"x" and "pending_writes" not in listed[0]

    assert await store.thread_delete("t") == 3
    assert await store.checkpoint_list("t") == []
    assert await ids("u") == ["4"]
    assert len(await store.events_read(rid, 0)) == 4 and await store.run_get(rid)
    await store.commit("again", rid, checkpoint=_checkpoint("1"))
    assert (await store.checkpoint_get("t"))["pending_writes"] == []


# -- memory

async def test_memory_write_and_list(store):
    one = await store.memory_write("session:s", "one", metadata={"source": "user", "n": 1})
    await store.memory_write("session:s", "two", kind="decision", metadata={"source": "result"})
    three = await store.memory_write("session:s", "三", metadata={"source": "user"})
    await store.memory_write("session:other", "no", metadata={"source": "user"})
    assert one["id"] < three["id"]

    async def contents(**kwargs):
        return [m["content"] for m in await store.memory_list("session:s", **kwargs)]

    assert await contents() == ["one", "two", "三"]
    assert await contents(metadata_filter={"source": "user"}) == ["one", "三"]
    assert await contents(metadata_filter={"source": "user", "n": 1}) == ["one"]
    assert await contents(kind="decision") == ["two"]
    assert await contents(after_id=one["id"], limit=1) == ["two"]
    first = (await store.memory_list("session:s"))[0]
    assert (first["id"], first["scope"], first["kind"], first["metadata"]) == (
        one["id"], "session:s", "event", {"source": "user", "n": 1})


async def test_facts_are_not_in_the_log(store):
    assert "uri" in await store.memory_write("session:s", "fact", kind="fact")
    assert await store.memory_list("session:s") == []


async def test_value_that_is_not_json_is_invalid(store):
    with pytest.raises(StateError) as caught:
        await store.session_create({"title": "t", "x": float("nan")})
    assert caught.value.code == "INVALID_ARGUMENT"


async def test_available(store):
    assert await store.available() is True


async def test_concurrent_calls(store):
    _, rid = await _run(store)
    seqs = await asyncio.gather(*(store.commit(f"c{n}", rid, events=EV) for n in range(10)))
    assert sorted(seq for [seq] in seqs) == list(range(1, 11))


# -- InMemoryStateStore's test hooks

async def test_fail_hooks():
    store = InMemoryStateStore()
    _, rid = await _run(store)
    store.fail_commits = store.fail_memory_write = True
    with pytest.raises(StateUnavailable):
        await store.commit("c", rid)
    with pytest.raises(StateUnavailable):
        await store.memory_write("session:s", "x")
    store.fail_commits = store.fail_memory_write = False
    assert await store.commit("c", rid, events=EV) == [1]


async def test_memory_store_does_not_share_objects_with_callers():
    store = InMemoryStateStore()
    meta = {"title": "t", "tags": []}
    sid = await store.session_create(meta)
    meta["tags"].append("later")
    (await store.session_get(sid))["meta"]["tags"].append("read")
    assert (await store.session_get(sid))["meta"]["tags"] == []


# -- L3StateStore: the connection

async def test_unavailable_when_server_down(l3_store_down):
    with pytest.raises(StateUnavailable):
        await l3_store_down.session_list()
    assert await l3_store_down.available() is False


async def test_reconnects_after_the_server_comes_back(fake_server):
    store = L3StateStore(fake_server.url)
    try:
        sid = await store.session_create({})
        await fake_server.stop()
        with pytest.raises(StateUnavailable):
            await store.session_get(sid)
        assert await store.available() is False
        await fake_server.start()
        assert await store.available() is True
        assert (await store.session_get(sid))["session_id"] == sid
    finally:
        await store.aclose()


async def test_the_connection_is_reused_and_closed_from_any_task(fake_server):
    store = L3StateStore(fake_server.url)
    await asyncio.create_task(store.session_create({}))
    client = store._client
    await store.session_list()
    assert client is not None and store._client is client
    await store.aclose()
    assert store._client is None and not client.is_connected()
    await store.aclose()


@pytest.mark.parametrize("code,expected", [
    ("SOURCE_UNAVAILABLE", StateUnavailable),
    ("TIMEOUT", StateUnavailable),
    ("NOT_FOUND", StateNotFound),
    ("INTERNAL", StateError),
])
async def test_l3_error_codes(fake_server, code, expected):
    async def fail():
        raise StateError(code, "boom", "look")

    fake_server.store.session_list = fail
    store = L3StateStore(fake_server.url)
    try:
        with pytest.raises(expected) as caught:
            await store.session_list()
    finally:
        await store.aclose()
    assert type(caught.value) is expected
    assert (caught.value.code, caught.value.message, caught.value.hint) == (code, "boom", "look")


async def test_request_too_large_is_not_unavailability(fake_server):
    """L3 takes 24 MiB a request. Retrying cannot help, so it is not L3 being down."""
    store = L3StateStore(fake_server.url)
    try:
        _, rid = await _run(store)
        big = _checkpoint("1", payload=TOO_BIG)
        with pytest.raises(StateError) as caught:
            await store.commit("c", rid, checkpoint=big)
        assert type(caught.value) is StateError and caught.value.code == "TOO_LARGE"
        assert await store.commit("d", rid, events=EV) == [1]
    finally:
        await store.aclose()


async def test_answers_larger_than_the_request_limit_are_read(fake_server):
    store = L3StateStore(fake_server.url)
    try:
        _, rid = await _run(store)
        data = {"text": "x" * 13 * 1024 * 1024}
        for commit_id in ("a", "b"):
            await store.commit(commit_id, rid, events=[{"type": "progress", "ts": "t", "data": data}])
        assert [e["data"] for e in await store.events_read(rid, 0)] == [data, data]
    finally:
        await store.aclose()


def _slow_session_list(server, seconds=0.6):
    """Make session_list take a while; the returned event is set once it is running."""
    real, running = server.store.session_list, asyncio.Event()

    async def slow():
        running.set()
        await asyncio.sleep(seconds)
        return await real()

    server.store.session_list = slow
    return running


async def test_timeout_and_too_large_do_not_break_calls_in_flight(fake_server):
    store = L3StateStore(fake_server.url)
    try:
        sid, rid = await _run(store)
        client = store._client

        async def stuck(id):
            await asyncio.sleep(0.6)

        fake_server.store.session_get = stuck
        running = _slow_session_list(fake_server)
        listing = asyncio.create_task(store.session_list())
        await running.wait()

        with pytest.raises(StateUnavailable) as caught:
            await store._call("state_session_get", {"session_id": sid}, 0.1)
        assert caught.value.code == "TIMEOUT"
        with pytest.raises(StateError) as caught:
            await store.commit("c", rid, checkpoint=_checkpoint("1", payload=TOO_BIG))
        assert caught.value.code == "TOO_LARGE"
        with pytest.raises(StateNotFound):
            await store.events_read("nope", 0)

        assert [s["session_id"] for s in await listing] == [sid]
        assert store._client is client
    finally:
        await store.aclose()


async def test_reconnect_lets_calls_on_the_old_connection_finish(fake_server):
    store = L3StateStore(fake_server.url)
    try:
        sid = await store.session_create({})
        old = store._client
        running = _slow_session_list(fake_server)
        listing = asyncio.create_task(store.session_list())
        await running.wait()

        async def broken(*args, **kwargs):
            raise ConnectionError("reset")

        real, old.call_tool = old.call_tool, broken
        with pytest.raises(StateUnavailable):
            await store.session_get(sid)
        old.call_tool = real
        assert (await store.session_get(sid))["session_id"] == sid
        assert store._client is not old and old.is_connected()

        assert [s["session_id"] for s in await listing] == [sid]
        assert not old.is_connected()  # closed once its last call finished
    finally:
        await store.aclose()


async def test_no_calls_after_aclose(fake_server):
    store = L3StateStore(fake_server.url)
    await store.session_create({})
    await store.aclose()
    with pytest.raises(StateUnavailable):
        await store.session_list()
    assert await store.available() is False
    assert store._client is None


async def test_aclose_ends_calls_in_flight(fake_server):
    store = L3StateStore(fake_server.url)
    running = _slow_session_list(fake_server)
    listing = asyncio.create_task(store.session_list())
    await running.wait()
    await store.aclose()
    with pytest.raises(StateUnavailable):
        await listing


@pytest.mark.parametrize("tagged", [{"$b64": "eA=="}, {"a": [{"$f32": ""}]}])
async def test_tag_objects_are_invalid(store, tagged):
    """L4 would read these back as bytes or vectors, so L3 refuses them."""
    sid, rid = await _run(store)
    refused = [
        store.session_create(tagged),
        store.session_update(sid, tagged),
        store.run_create({"session_id": sid, "status": "running", "x": tagged}),
        store.commit("a", rid, run_fields={"x": tagged}),
        store.commit("b", rid, events=[{"type": "progress", "ts": "t", "data": tagged}]),
        store.commit("c", rid, checkpoint=_checkpoint("1", metadata=tagged)),
        store.memory_write("session:s", "x", metadata=tagged),
    ]
    for call in refused:
        with pytest.raises(StateError) as caught:
            await call
        assert caught.value.code == "INVALID_ARGUMENT"
    assert await store.events_read(rid, 0) == []


async def test_tag_keys_that_are_not_tags_are_stored(store):
    data = [{"$b64": 1}, {"$b64": "x", "other": 1}]
    sid = await store.session_create({"x": data})
    assert (await store.session_get(sid))["meta"] == {"x": data}


async def test_checkpoint_metadata_none_is_invalid(store):
    _, rid = await _run(store)
    with pytest.raises(StateError) as caught:
        await store.commit("c", rid, checkpoint=_checkpoint("1", metadata=None))
    assert caught.value.code == "INVALID_ARGUMENT"
    assert await store.checkpoint_get("t") is None


@pytest.mark.parametrize("code,expected", [
    (INVALID_PARAMS, "INVALID_ARGUMENT"),
    (METHOD_NOT_FOUND, "METHOD_NOT_FOUND"),
    (-32002, "INTERNAL"),
])
async def test_an_error_reply_is_not_unavailability(fake_server, code, expected):
    """Retrying cannot change a JSON-RPC error reply, and the connection that carried it works."""
    store = L3StateStore(fake_server.url)
    try:
        await store.session_create({})
        client = store._client

        async def refuse(*args, **kwargs):
            raise MCPError(code=code, message="no")

        real, client.call_tool = client.call_tool, refuse
        with pytest.raises(StateError) as caught:
            await store.session_list()
        client.call_tool = real
        assert type(caught.value) is StateError and caught.value.code == expected
        assert store._client is client and client.is_connected()
    finally:
        await store.aclose()


async def test_deeply_nested_value_is_invalid():
    store = InMemoryStateStore()
    deep: list = []
    for _ in range(5000):  # JSON takes it; walking it for tags does not
        deep = [deep]
    with pytest.raises(StateError) as caught:
        await store.session_create({"x": deep})
    assert caught.value.code == "INVALID_ARGUMENT"


async def test_cancelled_connect_closes_the_client(monkeypatch):
    entering, closed = asyncio.Event(), []

    class Stuck:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            entering.set()
            await asyncio.sleep(60)

        async def close(self):
            closed.append(self)

    monkeypatch.setattr("agentloop.mcp.state_store.Client", Stuck)
    store = L3StateStore("http://127.0.0.1:1/state-mcp")
    call = asyncio.create_task(store.session_list())
    await entering.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert len(closed) == 1 and store._client is None
    await store.aclose()

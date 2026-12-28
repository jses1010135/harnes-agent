"""The event hub and the two SSE endpoints.

The endpoints are tested over a real loopback server: httpx's ASGITransport collects a whole
response before returning it, which an endless stream never gives.
"""

import asyncio
import contextlib
import json
import socket

import httpx
import pytest
import uvicorn
from httpx_sse import aconnect_sse

from agentloop.events import EventHub, to_stored
from agentloop.mcp.state_store import InMemoryStateStore, StateUnavailable
from agentloop.web import sse
from agentloop.web.app import Services, create_app

L1 = "http://localhost:3000"


class Run:
    """A run whose events are committed to the store and then published, as L2 does."""

    def __init__(self, store, hub, run_id, root_id=None):
        self.store, self.hub, self.run_id = store, hub, run_id
        self.root_id = root_id or run_id
        self._commits = 0

    async def commit(self, n=1, type="progress"):
        """Commit n events and return them as published, without publishing them."""
        events = [{"seq": None, "run_id": self.run_id, "type": type, "ts": "t",
                   "data": {"n": i}} for i in range(n)]
        self._commits += 1
        seqs = await self.store.commit(
            f"{self.run_id}-{self._commits}", self.root_id,
            events=[to_stored(self.root_id, ev) for ev in events])
        return [{**ev, "seq": seq} for ev, seq in zip(events, seqs)]

    async def emit(self, n=1):
        for ev in await self.commit(n):
            self.hub.publish(self.root_id, ev)

    async def emit_transient(self, text):
        self.hub.publish(self.root_id, {
            "seq": None, "run_id": self.run_id, "type": "llm.token", "ts": "t",
            "data": {"text": text, "final": False}})


async def _make_run(store, hub, **fields):
    sid = await store.session_create({"title": "t"})
    return Run(store, hub, await store.run_create(
        {"session_id": sid, "status": "running", **fields}))


@pytest.fixture
def store():
    return InMemoryStateStore()


@pytest.fixture
def hub(store):
    return EventHub(store)


@pytest.fixture
async def hub_with_run(store, hub):
    return await _make_run(store, hub)


@pytest.fixture
def hub_small_cache(hub, hub_with_run):
    hub.cache_size = 2
    return hub_with_run


@pytest.fixture
async def two_sessions(store):
    return [await store.session_create({"title": name}) for name in ("a", "b")]


@pytest.fixture
async def sse_client(cfg, store, hub):
    sock = socket.socket(proto=socket.IPPROTO_TCP)
    sock.bind(("127.0.0.1", 0))
    cfg.listen.port, cfg.allowed_origins = sock.getsockname()[1], [L1]
    app = create_app(Services(config=cfg, store=store, events=hub))
    sock.listen()
    server = uvicorn.Server(uvicorn.Config(
        app, log_config=None, access_log=False, ws="none", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        assert not task.done()
        await asyncio.sleep(0.01)
    async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=5) as client:
        client.hub = hub
        yield client
    server.should_exit = True
    await task
    sock.close()


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def collect(client, url, n, headers=None, during=None, listening=None):
    """The first n events of a stream; `during` runs once the hub is listening for it."""
    got = []
    async with asyncio.timeout(5), aconnect_sse(client, "GET", url, headers=headers or {}) as es:
        assert es.response.status_code == 200
        if during is not None:
            await until(lambda: client.hub.listener_count(listening))
            await during()
        async with contextlib.aclosing(es.aiter_sse()) as events:
            async for event in events:
                got.append(event)
                if len(got) == n:
                    break
    return got


def ids(events):
    return [e.id for e in events]


async def test_replay_then_live(sse_client, hub_with_run):
    rid = hub_with_run.run_id
    await hub_with_run.emit(3)
    got = await collect(sse_client, f"/runs/{rid}/events", n=4, listening=rid,
                        during=lambda: hub_with_run.emit(1))
    assert ids(got) == ["1", "2", "3", "4"]
    assert json.loads(got[0].data) == {
        "seq": 1, "run_id": rid, "type": "progress", "ts": "t", "data": {"n": 0}}


async def test_reconnect_no_dup_no_gap(sse_client, hub_with_run):  # Review Focus 1
    rid = hub_with_run.run_id
    await hub_with_run.emit(5)
    await hub_with_run.emit_transient("tok")
    got = await collect(sse_client, f"/runs/{rid}/events", headers={"Last-Event-ID": "3"}, n=3,
                        listening=rid, during=lambda: hub_with_run.emit(1))
    assert ids(got) == ["4", "5", "6"]  # the transient fragment is not sent again


@pytest.mark.parametrize("cache_size", [0, 2, 1000])
async def test_events_published_during_replay_are_sent_once(
        store, hub, hub_with_run, monkeypatch, cache_size):  # Review Focus 1
    hub.cache_size = cache_size
    await hub_with_run.commit(5)  # in the store only, so the replay has to read them
    real = store.events_read

    async def read_while_the_run_goes_on(*args, **kwargs):
        monkeypatch.setattr(store, "events_read", real)
        await hub_with_run.emit(2)  # committed before the read, and queued live as well
        page = await real(*args, **kwargs)
        await hub_with_run.emit(2)  # after it: only the live queue (and cache) have these
        return page

    monkeypatch.setattr(store, "events_read", read_while_the_run_goes_on)
    monkeypatch.setattr("agentloop.events._PAGE", 2)
    seqs = []
    async with asyncio.timeout(5), contextlib.aclosing(
            hub.subscribe(hub_with_run.run_id, 0)) as stream:
        async for ev in stream:
            seqs.append(ev["seq"])
            if ev["seq"] == 9:
                await hub_with_run.emit(1)
            if ev["seq"] == 10:
                break
    assert seqs == list(range(1, 11))


async def test_publishing_out_of_order_or_not_at_all_leaves_no_gap(hub, hub_with_run):
    rid = hub_with_run.run_id
    async with asyncio.timeout(5), contextlib.aclosing(hub.subscribe(rid, 0)) as stream:
        first = asyncio.create_task(anext(stream))
        await until(lambda: hub.listener_count(rid))
        [one], [two], [three] = [await hub_with_run.commit() for _ in range(3)]
        hub.publish(rid, three)  # one and two are committed but not yet published
        got = [await first, await anext(stream), await anext(stream)]
        hub.publish(rid, one)
        hub.publish(rid, two)
        await hub_with_run.emit(1)
        got.append(await anext(stream))
    assert [e["seq"] for e in got] == [1, 2, 3, 4]


async def test_a_finished_runs_cache_goes_with_its_last_listener(hub, hub_with_run):
    rid = hub_with_run.run_id
    await hub_with_run.emit(2)
    async with asyncio.timeout(5), contextlib.aclosing(hub.subscribe(rid, 0)) as stream:
        assert [(await anext(stream))["seq"] for _ in range(2)] == [1, 2]
        hub.finish(rid)
        assert rid in hub.cached_runs()  # someone is still listening
    assert rid not in hub.cached_runs()
    async with asyncio.timeout(5), contextlib.aclosing(hub.subscribe(rid, 0)) as stream:
        assert [(await anext(stream))["seq"] for _ in range(2)] == [1, 2]  # from the store
    other = await _make_run(hub_with_run.store, hub)
    await other.emit(1)
    hub.finish(other.run_id)
    assert other.run_id not in hub.cached_runs()


async def test_transient_has_no_id(sse_client, hub_with_run):
    rid = hub_with_run.run_id
    got = await collect(sse_client, f"/runs/{rid}/events", n=1, listening=rid,
                        during=lambda: hub_with_run.emit_transient("hi"))
    assert got[0].id in ("", None)
    body = json.loads(got[0].data)
    assert body["data"]["final"] is False and body["seq"] is None


async def test_replay_beyond_cache_reads_store(sse_client, hub_small_cache):
    await hub_small_cache.emit(5)
    got = await collect(sse_client, f"/runs/{hub_small_cache.run_id}/events", n=5)
    assert ids(got) == ["1", "2", "3", "4", "5"]


async def test_replay_of_a_run_nothing_was_published_for(sse_client, hub_with_run):
    await hub_with_run.commit(3)  # as after a restart: in the store only
    got = await collect(sse_client, f"/runs/{hub_with_run.run_id}/events", n=3)
    assert ids(got) == ["1", "2", "3"]


@pytest.mark.parametrize("cache_size", [0, 1000])
async def test_child_run_events(sse_client, store, hub, hub_with_run, cache_size):
    hub.cache_size = cache_size
    root = hub_with_run
    session = (await store.run_get(root.run_id))["session_id"]
    child_id = await store.run_create(
        {"session_id": session, "status": "running", "parent_run_id": root.run_id})
    child = Run(store, hub, child_id, root_id=root.run_id)
    await root.emit(1)
    await child.emit(1)
    await root.emit(1)

    async def more():
        await root.emit(1)
        await child.emit_transient("c")
        await child.emit(1)

    everything = await collect(sse_client, f"/runs/{root.run_id}/events", n=3)
    bodies = [json.loads(e.data) for e in everything]
    assert [b["run_id"] for b in bodies] == [root.run_id, child_id, root.run_id]
    assert [b["data"] for b in bodies] == [{"n": 0}] * 3

    got = await collect(sse_client, f"/runs/{child_id}/events", n=3, listening=root.run_id,
                        during=more)
    bodies = [json.loads(e.data) for e in got]
    assert [b["seq"] for b in bodies] == [2, None, 5]
    assert {b["run_id"] for b in bodies} == {child_id}


async def test_slow_subscriber_is_closed_and_blocks_no_one(store):
    hub = EventHub(store, queue_size=3)
    run = await _make_run(store, hub)
    rid = run.run_id
    async with asyncio.timeout(5), contextlib.aclosing(hub.subscribe(rid, 0)) as slow, \
            contextlib.aclosing(hub.subscribe(rid, 0)) as quick:
        slow_first = asyncio.create_task(anext(slow))
        quick_first = asyncio.create_task(anext(quick))
        await until(lambda: hub.listener_count(rid) == 2)
        await run.emit(1)
        assert (await slow_first)["seq"] == 1 and (await quick_first)["seq"] == 1
        seen = []
        for _ in range(6):  # `slow` reads nothing of these
            await run.emit(1)
            seen.append((await anext(quick))["seq"])
        assert seen == [2, 3, 4, 5, 6, 7]
        assert hub.listener_count(rid) == 1
        with pytest.raises(StopAsyncIteration):
            await anext(slow)
    assert hub.listener_count(rid) == 0


@pytest.mark.parametrize("path", ["run", "sessions"])
async def test_disconnect_unregisters_the_listener(sse_client, hub, hub_with_run, path):
    rid = hub_with_run.run_id
    url, key = (f"/runs/{rid}/events", rid) if path == "run" else ("/events", None)
    async with aconnect_sse(sse_client, "GET", url) as es:
        assert es.response.status_code == 200
        await until(lambda: hub.listener_count(key) == 1)
    await until(lambda: hub.listener_count(key) == 0)


async def test_ping_comment(sse_client, hub_with_run, monkeypatch):
    assert sse.PING_SECONDS == 15
    monkeypatch.setattr(sse, "PING_SECONDS", 0.05)
    async with asyncio.timeout(5), sse_client.stream(
            "GET", f"/runs/{hub_with_run.run_id}/events") as response:
        async for chunk in response.aiter_text():
            assert chunk.startswith(": ping")
            break


async def test_global_events_snapshot_then_live(sse_client, store, hub, two_sessions):
    async def rename():
        hub.publish_session({"session_id": two_sessions[0], "title": "renamed"})

    got = await collect(sse_client, "/events", n=3, during=rename)
    bodies = [json.loads(e.data) for e in got]
    assert [b["type"] for b in bodies] == ["session.updated"] * 3
    assert {b["data"]["session_id"] for b in bodies[:2]} == set(two_sessions)
    assert bodies[2]["data"] == {"session_id": two_sessions[0], "title": "renamed"}
    assert all(b["seq"] is None and b["ts"] for b in bodies)
    assert not any(e.id for e in got)


@pytest.mark.parametrize("headers", [
    {"host": "evil.example"}, {"origin": "http://evil.example"}, {"origin": "null"},
    {"sec-fetch-site": "cross-site"}])
async def test_a_foreign_page_gets_no_stream(sse_client, hub, hub_with_run, headers):
    rid = hub_with_run.run_id
    await hub_with_run.emit(1)
    for path in (f"/runs/{rid}/events", "/events"):
        async with asyncio.timeout(5), sse_client.stream("GET", path, headers=headers) as r:
            assert r.status_code == 403 and "access-control-allow-origin" not in r.headers
            assert not hub.listener_count(rid) and not hub.listener_count(None)


async def test_a_listed_origin_streams_live(sse_client, hub, hub_with_run):
    """Unbuffered, and with a reconnecting EventSource's header."""
    rid = hub_with_run.run_id
    await hub_with_run.emit(2)
    headers = {"origin": L1, "sec-fetch-site": "cross-site", "last-event-id": "1"}
    async with asyncio.timeout(5), aconnect_sse(
            sse_client, "GET", f"/runs/{rid}/events", headers=headers) as es:
        assert es.response.headers["access-control-allow-origin"] == L1
        async with contextlib.aclosing(es.aiter_sse()) as events:
            assert (await anext(events)).id == "2"
            await hub_with_run.emit(1)
            assert (await anext(events)).id == "3"


async def test_unknown_run_404(sse_client):
    assert (await sse_client.get("/runs/nope/events")).status_code == 404


@pytest.mark.parametrize("value", ["abc", "-1", "1.5", "+1", "²", "9" * 30])
async def test_bad_last_event_id_400(sse_client, hub_with_run, value):
    response = await sse_client.get(
        f"/runs/{hub_with_run.run_id}/events",
        headers={"Last-Event-ID": value.encode("utf-8")})
    assert response.status_code == 400


async def test_store_down_503(sse_client, store, monkeypatch):
    async def down(*args):
        raise StateUnavailable("down")

    monkeypatch.setattr(store, "run_get", down)
    assert (await sse_client.get("/runs/x/events")).status_code == 503


async def test_store_failing_mid_stream_ends_it(sse_client, store, hub_with_run, monkeypatch):
    async def down(*args, **kwargs):
        raise StateUnavailable("down")

    monkeypatch.setattr(store, "events_read", down)
    async with asyncio.timeout(5), aconnect_sse(
            sse_client, "GET", f"/runs/{hub_with_run.run_id}/events") as es:
        assert [e async for e in es.aiter_sse()] == []


async def test_cache_evicts_the_lowest_seq_whatever_the_publish_order(store):
    hub = EventHub(store, cache_size=2)
    run = await _make_run(store, hub)
    [one], [two], [three] = [await run.commit() for _ in range(3)]
    for ev in (three, one, two):
        hub.publish(run.run_id, ev)
    assert sorted(hub._caches[run.run_id]) == [2, 3]


@pytest.mark.parametrize("after,expected", [(0, [1, 2, 3]), (3, [])])
async def test_replay_covered_by_the_cache_reads_no_events(
        store, hub, hub_with_run, monkeypatch, after, expected):
    await hub_with_run.emit(3)
    reads = []
    real = store.events_read

    async def counting(*args, **kwargs):
        reads.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(store, "events_read", counting)
    async with asyncio.timeout(5), contextlib.aclosing(
            hub.subscribe(hub_with_run.run_id, after)) as stream:
        got = [(await anext(stream))["seq"] for _ in expected]
        live = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.05)  # the replay is over: it now waits for the live queue
        await hub_with_run.emit(1)
        got.append((await live)["seq"])
    assert got == [*expected, 4] and reads == []


async def test_global_events_store_down_503(sse_client, store, monkeypatch):
    async def down():
        return False

    monkeypatch.setattr(store, "available", down)
    assert (await sse_client.get("/events")).status_code == 503

import asyncio
import io
import json
import logging
import re
import threading
from collections import Counter

import httpx
import pytest

from ctxstore_client import (
    AsyncStorageClient,
    StorageBusyError,
    StorageClient,
    StorageError,
    StorageInternalError,
    StorageInvalidArgument,
    StorageNotFoundError,
    StorageTimeoutError,
    StorageUnavailableError,
    StorageVersionError,
    request_id_var,
)

EVENTS = [{"type": "x", "ts": "t", "data": {}}]


class FlakyProxy:
    """Forwards to the gateway, but drops the first response for each method name."""

    def __init__(self, upstream_port: int):
        self._upstream = upstream_port
        self._forwarded = Counter()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._server = self._run(asyncio.start_server(self._serve, "127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/v1"
        self._tasks = set()

    def _run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(10)

    def reset(self):
        self._forwarded.clear()

    def forwarded(self, name: str) -> int:
        return self._forwarded[name]

    async def _serve(self, reader, writer):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")[:-2]
                headers = dict(line.lower().split(": ", 1) for line in head[1:])
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                name = head[0].split()[1].rsplit("/", 1)[1]
                # The gateway only answers to its own Host; one request per connection.
                lines = [head[0], f"Host: 127.0.0.1:{self._upstream}", "Connection: close",
                         *(line for line in head[1:]
                           if line.split(":")[0].lower() not in ("host", "connection"))]
                up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self._upstream)
                up_writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
                response = await up_reader.read()
                up_writer.close()
                self._forwarded[name] += 1
                if self._forwarded[name] == 1:
                    return
                writer.write(response)
                await writer.drain()
                return
        except (asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            self._tasks.discard(task)

    def close(self):
        async def stop():
            self._server.close()
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

        self._run(stop())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()


@pytest.fixture
def flaky_proxy(gateway):
    proxy = FlakyProxy(gateway.port)
    yield proxy
    proxy.close()


@pytest.fixture
def caplog_gateway():
    """The gateway's JSON request log, parsed."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("ctxstore.http")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    class Log:
        def records(self):
            return [json.loads(line) for line in stream.getvalue().splitlines()]

    yield Log()
    logger.removeHandler(handler)
    logger.setLevel(level)


@pytest.fixture
def connect():
    """StorageClient, closed at the end of the test."""
    made = []

    def make(*args, **kwargs):
        made.append(StorageClient(*args, **kwargs))
        return made[-1]

    yield make
    for c in made:
        c.close()


@pytest.fixture
def client(gateway, connect):
    return connect(gateway.url)


def mocked(handler, **options):
    """A client whose requests go to handler; health answers as a healthy gateway."""
    calls = []

    def respond(request):
        if request.url.path == "/v1/health":
            return ok({"api_version": "1.0", "embedding_dim": 4})
        calls.append(request)
        return handler(request)

    c = StorageClient(**options)
    c._http.close()
    c._http = httpx.Client(transport=httpx.MockTransport(respond), base_url=c.base_url)
    return c, calls


def ok(result):
    return httpx.Response(200, json={"ok": True, "result": result, "request_id": "r"})


def failed(status, code, message="m", **more):
    error = {"code": code, "message": message, **more}
    return httpx.Response(status, json={"ok": False, "error": error, "request_id": "r"})


@pytest.fixture
def naps(monkeypatch):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    return slept


# --- from the brief ---

def test_retry_only_idempotent(gateway, flaky_proxy, connect):     # Review Focus 5
    c, direct = connect(flaky_proxy.url, retries=2), connect(gateway.url)
    sid = direct.create_session({})
    rid = direct.create_run({"session_id": sid, "status": "running"})
    assert c.commit_run_state("c1", rid, events=EVENTS) == [1]
    assert flaky_proxy.forwarded("commit_run_state") == 2     # it really was cut and resent
    assert len(direct.read_run_events(rid)) == 1
    flaky_proxy.reset()
    with pytest.raises(StorageUnavailableError):
        c.create_run({"session_id": sid, "status": "queued"})
    assert flaky_proxy.forwarded("create_run") == 1


def test_version_mismatch(gateway, connect):
    with pytest.raises(StorageVersionError):
        connect(gateway.url, embedding_dim=999).health()


def test_unreachable_is_unavailable(connect):
    with pytest.raises(StorageUnavailableError, match="請確認 L4 Storage Gateway 已啟動"):
        connect("http://127.0.0.1:9/v1", retries=0).get_item("x")


def test_request_id_header_propagates(client, caplog_gateway):
    token = request_id_var.set("rq-42")
    try:
        client.job_stats()
    finally:
        request_id_var.reset(token)
    assert any(rec["request_id"] == "rq-42" for rec in caplog_gateway.records())


def test_batch_builder(client):
    with client.batch() as b:
        b.save_message("s1", "user", "a")
        b.save_message("s1", "user", "b")
    assert len(b.results) == 2 and all(isinstance(r, int) for r in b.results)


async def test_async_client_parity(gateway):
    c = AsyncStorageClient(gateway.url)
    sid = await c.create_session({"title": "x"})
    assert (await c.get_session(sid))["meta"]["title"] == "x"
    await c.close()


# --- more ---

async def test_async_batch_and_errors(gateway):
    c = AsyncStorageClient(gateway.url)
    async with c.batch() as b:
        b.save_message("s1", "user", "a")
    assert len(b.results) == 1
    with pytest.raises(RuntimeError):
        async with c.batch() as b:
            b.save_message("s1", "user", "not sent")
            raise RuntimeError
    assert b.results is None
    assert [m["content"] for m in await c.get_messages("s1")] == ["a"]
    with pytest.raises(StorageInvalidArgument) as caught:
        async with c.batch() as b:
            b.save_message("s1", "user", "x")
            b.complete_job("not a number")
    assert caught.value.op_index == 1
    with pytest.raises(TypeError):
        with c.batch():
            pass
    await c.close()
    with pytest.raises(StorageUnavailableError):
        await c.get_messages("s1")


def test_batch_is_not_sent_when_the_block_fails(client):
    with pytest.raises(RuntimeError):
        with client.batch() as b:
            b.save_message("s1", "user", "a")
            raise RuntimeError
    assert client.get_messages("s1") == []


def test_errors_keep_their_types(client):
    with pytest.raises(StorageNotFoundError):
        client.update_session("missing", {})
    with pytest.raises(StorageInvalidArgument):
        client.get_messages("s", nope=1)
    with pytest.raises(StorageInvalidArgument, match="must be a number|not JSON|JSON"):
        client.save_json("n", {1, 2})
    with pytest.raises(StorageInvalidArgument):
        client.save_json("n", {"x": float("nan")})


def test_positional_arguments_follow_the_signature(client):
    client.save_message("s", "user", "a")
    with pytest.raises(StorageInvalidArgument, match="at most 3 positional"):
        client.save_message("s", "user", "a", "scope is keyword-only")
    with pytest.raises(StorageInvalidArgument, match="given twice"):
        client.save_message("s", "user", "a", role="user")


def test_only_listed_methods_exist(client):
    with pytest.raises(AttributeError):
        client.drop_everything
    with pytest.raises(AttributeError):
        client.batch().drop_everything


def test_a_closed_client_is_unavailable(client):
    client.close()
    client.close()
    with pytest.raises(StorageUnavailableError):
        client.job_stats()


def test_proxy_settings_in_the_environment_are_ignored(gateway, monkeypatch, connect):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    assert connect(gateway.url).job_stats()["queued"] == 0


def test_default_base_url():
    assert StorageClient().base_url == "http://127.0.0.1:8650/v1"


def test_a_refusal_is_mapped_from_the_body_not_the_status():     # R21
    c, _ = mocked(lambda r: failed(403, "INVALID_ARGUMENT", "host not allowed"))
    with pytest.raises(StorageInvalidArgument, match="host not allowed"):
        c.job_stats()


def test_the_real_host_refusal(gateway, connect):
    c = connect(gateway.url.replace("127.0.0.1", "127.1"))
    with pytest.raises(StorageInvalidArgument, match="host not allowed"):
        c.job_stats()


@pytest.mark.parametrize("status, kind", [
    (404, StorageNotFoundError), (415, StorageInvalidArgument), (503, StorageBusyError),
    (502, StorageInternalError), (200, StorageInternalError)])
def test_a_body_that_is_not_ours_falls_back_to_the_status(status, kind):
    c, _ = mocked(lambda r: httpx.Response(status, text="<html>"), retries=0)
    with pytest.raises(kind):
        c.job_stats()


def test_an_unknown_code_is_a_storage_error():
    c, _ = mocked(lambda r: failed(418, "TEAPOT"))
    with pytest.raises(StorageError) as caught:
        c.job_stats()
    assert caught.value.code == "TEAPOT"


@pytest.mark.parametrize("code, kind", [
    ("STORAGE_BUSY", StorageBusyError), ("TIMEOUT", StorageTimeoutError)])
def test_reads_are_retried_with_backoff_then_raise(naps, code, kind):
    c, calls = mocked(lambda r: failed(503, code))
    with pytest.raises(kind):
        c.job_stats()
    assert len(calls) == 3 and naps == [0.2, 0.4]


@pytest.mark.parametrize("error, kind", [
    (httpx.ConnectError, StorageUnavailableError),
    (httpx.ReadError, StorageUnavailableError),
    (httpx.RemoteProtocolError, StorageUnavailableError),
    (httpx.ReadTimeout, StorageTimeoutError)])
def test_transport_errors(naps, error, kind):
    def raising(request):
        raise error("boom", request=request)

    c, calls = mocked(raising)
    with pytest.raises(kind):
        c.job_stats()
    assert len(calls) == 3


@pytest.mark.parametrize("call, attempts", [
    (lambda c: c.save_message(session_id="s", role="user", content="a"), 1),
    (lambda c: c.enqueue_job(module="m", kind="k", payload={}), 1),
    (lambda c: c.enqueue_job(module="m", kind="k", payload={}, dedupe_key="d"), 3),
    (lambda c: c.delete_items(uri_prefix="u"), 3),
    (lambda c: c.backup(dest_path="x"), 1),
])
def test_which_methods_are_retried(naps, call, attempts):
    c, calls = mocked(lambda r: failed(503, "STORAGE_BUSY"))
    with pytest.raises(StorageBusyError):
        call(c)
    assert len(calls) == attempts


def test_a_batch_is_not_retried(naps):
    c, calls = mocked(lambda r: failed(503, "STORAGE_BUSY", op_index=0))
    with pytest.raises(StorageBusyError) as caught:
        with c.batch() as b:
            b.upsert_item(item={})
    assert len(calls) == 1 and caught.value.op_index == 0


def test_a_retry_that_succeeds(naps):
    answers = [failed(503, "STORAGE_BUSY"), ok({"queued": 1})]
    c, _ = mocked(lambda r: answers.pop(0))
    assert c.job_stats() == {"queued": 1}


def test_backup_uses_the_admin_route():
    c, calls = mocked(lambda r: ok(None))
    c.backup(dest_path="x")
    assert calls[0].url.path == "/v1/admin/backup"
    assert calls[0].headers["content-type"] == "application/json"


@pytest.mark.parametrize("health", [
    {"api_version": "2.0", "embedding_dim": 4}, {"api_version": "1.3", "embedding_dim": 8}])
def test_version_is_checked_before_the_first_call(health):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return ok(health if request.url.path == "/v1/health" else {})

    c = StorageClient(embedding_dim=4)
    c._http.close()
    c._http = httpx.Client(transport=httpx.MockTransport(respond), base_url=c.base_url)
    try:
        for _ in range(2):
            with pytest.raises(StorageVersionError):
                c.job_stats()
        assert calls == ["/v1/health", "/v1/health"]
    finally:
        c.close()


def test_a_failed_version_check_is_tried_again_next_time():
    paths = []
    down = [True]

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/health":
            if down:
                down.pop()
                raise httpx.ConnectError("down", request=request)
            return ok({"api_version": "1.0", "embedding_dim": 4})
        return ok({})

    c = StorageClient()
    c._http.close()
    c._http = httpx.Client(transport=httpx.MockTransport(respond), base_url=c.base_url)
    try:
        for _ in range(3):
            c.job_stats()
        assert paths.count("/v1/health") == 2
    finally:
        c.close()


# --- V1: timeouts ---

@pytest.mark.parametrize("make", [StorageClient, AsyncStorageClient])
def test_default_timeouts(make):                                  # R22
    c = make()
    assert c._request("POST", "p", b"{}", "job_stats", "id")["timeout"] == 15.0
    assert c._request("POST", "p", b"{}", "backup", "id")["timeout"] == 330.0


def test_backup_timeout_is_a_parameter():
    c, calls = mocked(lambda r: ok(None), timeout=2.0, backup_timeout=7.0)
    c.backup(dest_path="x")
    c.job_stats()
    assert [r.extensions["timeout"]["read"] for r in calls] == [7.0, 2.0]


# --- V2: a write whose answer was lost ---

CUT = [httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError]
TIMED_OUT = [httpx.ReadTimeout, httpx.WriteTimeout]
SENT = CUT + TIMED_OUT
LOST = [(e, StorageUnavailableError) for e in CUT] + [(e, StorageTimeoutError) for e in TIMED_OUT]
MAYBE = "the write may have completed"


def raiser(error):
    def raising(request):
        raise error("boom", request=request)

    return raising


@pytest.mark.parametrize("error, kind", LOST)
@pytest.mark.parametrize("call", [
    lambda c: c.save_message(session_id="s", role="user", content="a"),
    lambda c: c.backup(dest_path="x"),
])
def test_a_lost_answer_to_a_write_says_it_may_have_completed(naps, error, kind, call):
    c, calls = mocked(raiser(error))
    with pytest.raises(kind, match=MAYBE):
        call(c)
    assert len(calls) == 1


@pytest.mark.parametrize("error, kind", LOST)
def test_a_lost_answer_to_a_batch_says_it_may_have_completed(naps, error, kind):
    c, _ = mocked(raiser(error))
    with pytest.raises(kind, match=MAYBE):
        with c.batch() as b:
            b.upsert_item(item={})


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_a_write_that_never_connected_says_to_start_the_gateway(naps, error):
    c, _ = mocked(raiser(error))
    with pytest.raises(StorageUnavailableError) as caught:
        c.save_message(session_id="s", role="user", content="a")
    assert "請確認 L4 Storage Gateway 已啟動" in str(caught.value) and MAYBE not in str(caught.value)


@pytest.mark.parametrize("error", SENT)
def test_a_retryable_call_does_not_say_the_write_may_have_completed(naps, error):
    c, _ = mocked(raiser(error))
    with pytest.raises(StorageError) as caught:
        c.delete_items(uri_prefix="u")
    assert MAYBE not in str(caught.value)


@pytest.mark.parametrize("error, kind", LOST)
async def test_async_lost_answer_to_a_write(error, kind):
    c, calls = await amocked(raiser(error))
    with pytest.raises(kind, match=MAYBE):
        await c.save_message(session_id="s", role="user", content="a")
    assert len(calls) == 1
    await c.close()


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_async_write_that_never_connected(error):
    c, _ = await amocked(raiser(error))
    with pytest.raises(StorageUnavailableError) as caught:
        await c.save_message(session_id="s", role="user", content="a")
    assert "請確認 L4 Storage Gateway 已啟動" in str(caught.value) and MAYBE not in str(caught.value)
    await c.close()


# --- V3: request ids ---

async def amocked(handler, **options):
    """mocked() for the async client."""
    calls = []

    def respond(request):
        if request.url.path == "/v1/health":
            return ok({"api_version": "1.0", "embedding_dim": 4})
        calls.append(request)
        return handler(request)

    c = AsyncStorageClient(**options)
    await c._http.aclose()
    c._http = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=c.base_url)
    return c, calls


def busy(request):
    return failed(503, "STORAGE_BUSY")


def ids(calls):
    return [r.headers["x-request-id"] for r in calls]


def assert_one_id_per_call(calls):
    first, second = ids(calls)[:3], ids(calls)[3:]
    assert len(set(first)) == 1 and len(set(second)) == 1 and first[0] != second[0]
    assert re.fullmatch("[0-9a-f]{32}", first[0])


def test_a_generated_request_id_is_kept_across_retries(naps):
    c, calls = mocked(busy)
    for _ in range(2):
        with pytest.raises(StorageBusyError):
            c.job_stats()
    assert_one_id_per_call(calls)


async def test_async_generated_request_id_is_kept_across_retries(monkeypatch):
    async def no_sleep(seconds):
        pass

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    c, calls = await amocked(busy)
    for _ in range(2):
        with pytest.raises(StorageBusyError):
            await c.job_stats()
    assert_one_id_per_call(calls)
    await c.close()


async def test_async_request_id_var_is_sent():
    c, calls = await amocked(lambda r: ok({}))
    token = request_id_var.set("x" * 200)
    try:
        await c.job_stats()
    finally:
        request_id_var.reset(token)
    assert ids(calls) == ["x" * 200]
    await c.close()


BAD_IDS = ["請求", "x" * 201, "a\r\nb", " padded "]


@pytest.mark.parametrize("value", BAD_IDS)
def test_a_bad_request_id_is_rejected(value):
    c, calls = mocked(lambda r: ok({}))
    token = request_id_var.set(value)
    try:
        with pytest.raises(StorageInvalidArgument, match="request_id_var"):
            c.job_stats()
    finally:
        request_id_var.reset(token)
    assert calls == []


@pytest.mark.parametrize("value", BAD_IDS)
async def test_async_bad_request_id_is_rejected(value):
    c, calls = await amocked(lambda r: ok({}))
    token = request_id_var.set(value)
    try:
        with pytest.raises(StorageInvalidArgument, match="request_id_var"):
            await c.job_stats()
    finally:
        request_id_var.reset(token)
    assert calls == []
    await c.close()


def test_client_as_a_context_manager(gateway):                           # FR6
    with StorageClient(gateway.url) as c:
        assert c.job_stats()["queued"] == 0
    with pytest.raises(StorageUnavailableError):
        c.job_stats()  # closed on exit
    with pytest.raises(RuntimeError):
        with StorageClient(gateway.url) as c:
            raise RuntimeError
    with pytest.raises(StorageUnavailableError):
        c.job_stats()


async def test_async_client_as_a_context_manager(gateway):               # FR6
    async with AsyncStorageClient(gateway.url) as c:
        assert (await c.job_stats())["queued"] == 0
    with pytest.raises(StorageUnavailableError):
        await c.job_stats()


def test_batch_builders_are_exported():                                  # FR6
    import ctxstore_client
    from ctxstore_client.client import AsyncBatchBuilder, BatchBuilder

    assert ctxstore_client.BatchBuilder is BatchBuilder
    assert ctxstore_client.AsyncBatchBuilder is AsyncBatchBuilder
    assert {"BatchBuilder", "AsyncBatchBuilder"} <= set(ctxstore_client.__all__)

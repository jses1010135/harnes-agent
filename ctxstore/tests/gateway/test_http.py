import asyncio
import base64
import json
import logging
import sqlite3
import struct
import threading
import uuid
from contextlib import closing

import httpx
import pytest

from ctxstore.config import StorageConfig
from ctxstore.executor import Executor
from ctxstore.http import create_app
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry

WAIT = 10


def b64(data):
    return base64.b64encode(data).decode()


@pytest.fixture
async def make_api(tmp_path):
    made = []

    def make(**settings):
        config = StorageConfig(root=tmp_path / f"s{len(made)}", embedding_dim=4, **settings)
        manager = StorageManager(config.root, embedding_dim=4)
        executor = Executor(manager, MethodRegistry.from_manager(),
                            timeout=config.call_timeout_seconds)
        executor.start()
        # The header is for requests with raw content; json= sets its own.
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(create_app(executor, config)),
            base_url=f"http://127.0.0.1:{config.port}",
            headers={"Content-Type": "application/json"})
        client.manager = manager
        made.append((client, executor, manager))
        return client

    yield make
    for client, executor, manager in made:
        await client.aclose()
        await asyncio.to_thread(executor.stop)
        manager.close()


@pytest.fixture
def api(make_api):
    return make_api()


@pytest.fixture
def api_small_body(make_api):
    return make_api(max_body_mb=1)


# --- from the brief ---

async def test_call_ok_and_request_id(api):
    r = await api.post("/v1/call/create_session", json={"meta": {"title": "中文"}}, headers={"X-Request-Id": "rq1"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["request_id"] == "rq1"


@pytest.mark.parametrize("path,body,code,status", [
    ("/v1/call/nope", {}, "NOT_FOUND", 404),
    ("/v1/call/backup", {"dest_path": "x"}, "NOT_FOUND", 404),
    ("/v1/call/get_messages", {"session_id": "s", "limit": "x"}, "INVALID_ARGUMENT", 400),
    ("/v1/call/execute_query", {"sql": "delete from items"}, "READONLY_VIOLATION", 403),
    ("/v1/call/update_session", {"session_id": "missing", "meta": {}}, "NOT_FOUND", 404),
])
async def test_error_mapping(api, path, body, code, status):
    r = await api.post(path, json=body)
    assert (r.status_code, r.json()["error"]["code"]) == (status, code)
    assert r.json()["ok"] is False and r.json()["request_id"]
    assert set(r.json()["error"]) == {"code", "message"}


async def test_conflict_and_internal(api, monkeypatch):
    f = {"path": "/r/a.py", "before_hash": "h0", "after_hash": "h1", "before_content": {"$b64": b64(b"x")}, "diff": ""}
    args = {"edit_id": "e", "repo": "r", "uri": "u", "op": "replace", "files": [f]}
    assert (await api.post("/v1/call/record_code_edit", json=args)).status_code == 200
    assert (await api.post("/v1/call/record_code_edit", json=args)).status_code == 409
    monkeypatch.setattr(StorageManager, "job_stats", lambda *a, **k: 1 / 0)
    r = await api.post("/v1/call/job_stats", json={})
    assert r.status_code == 500 and "Traceback" not in r.text
    assert r.json()["error"] == {"code": "INTERNAL", "message": "internal error"}
    assert (await api.get("/v1/health")).status_code == 200          # 程序沒掛


async def test_bytes_and_vectors_over_http(api):
    data = "中\r\n".encode() + b"\x00"
    fid = (await api.post("/v1/call/save_file", json={"category": "doc", "file_name": "a", "content": {"$b64": b64(data)}})).json()["result"]
    got = (await api.post("/v1/call/read_file", json={"file_id": fid})).json()["result"]
    assert base64.b64decode(got["$b64"]) == data

    await api.post("/v1/call/upsert_item", json={"item": {"uri": "u", "module": "docs", "kind": "doc"}})
    vector = {"$f32": b64(struct.pack("<4f", 1, 0, 0, 0))}
    r = await api.post("/v1/call/replace_chunks", json={
        "item_uri": "u", "chunks": [{"text": "hello", "embedding": vector}]})
    assert r.status_code == 200, r.text
    for query in (vector, [1, 0, 0, 0]):
        r = await api.post("/v1/call/search_vector", json={"embedding": query})
        assert [hit["item_uri"] for hit in r.json()["result"]] == ["u"]


async def test_body_limit(api_small_body):        # max_body_mb=1
    r = await api_small_body.post("/v1/call/save_json", content=b"{" + b" " * (2 * 1024 * 1024) + b"}")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_ARGUMENT"


async def test_methods_listing(api):
    names = {m["name"] for m in (await api.get("/v1/methods")).json()["result"]}
    assert "commit_run_state" in names and "backup" not in names


# --- request id and response shape ---

async def test_request_id_is_generated(api):
    r = await api.get("/v1/health")
    request_id = r.json()["request_id"]
    assert uuid.UUID(request_id).hex == request_id
    assert r.headers["x-request-id"] == request_id
    assert r.json()["result"]["status"] == "ok"
    r = await api.post("/v1/call/nope", json={}, headers={"X-Request-Id": "rq2"})
    assert r.headers["x-request-id"] == "rq2" and r.json()["request_id"] == "rq2"


@pytest.mark.parametrize("method, path", [("GET", "/v1/nope"), ("GET", "/v1/call/health"), ("GET", "/docs"), ("GET", "/v1/health/")])
async def test_unknown_endpoints_have_the_same_shape(api, method, path):
    r = await api.request(method, path)
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    assert r.json()["ok"] is False and r.headers["x-request-id"] == r.json()["request_id"]


async def test_utf8_is_not_escaped(api):
    await api.post("/v1/call/save_json", json={"name": "n", "data": {"k": "中文"}})
    r = await api.post("/v1/call/load_json", json={"name": "n"})
    assert "中文".encode() in r.content
    assert r.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize("body", [
    b"not json", b"[1]", b'"x"', b"\xff\xfe", b'{"name": "n", "data": NaN}',
    b'{"name": "n", "data": {"$b64": "!!"}}', b'{"$b64": "aGk="}',
    b'{"name": "n", "data": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
])
async def test_bad_bodies(api, body):
    r = await api.post("/v1/call/save_json", content=body)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_ARGUMENT")


async def test_empty_body_means_no_arguments(api):
    assert (await api.post("/v1/call/job_stats")).status_code == 200


async def test_lone_surrogate_in_an_error_message(api):
    r = await api.post("/v1/batch", content=b'{"ops": [{"method": "\\ud800", "args": {}}]}')
    assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_ARGUMENT")


async def test_body_limit_without_content_length(api_small_body):
    async def chunks():
        for _ in range(3):
            yield b" " * (512 * 1024)

    r = await api_small_body.post("/v1/call/job_stats", content=chunks())
    assert r.json()["error"]["code"] == "INVALID_ARGUMENT"
    exactly = b"{" + b" " * (1024 * 1024 - 2) + b"}"
    assert (await api_small_body.post("/v1/call/job_stats", content=exactly)).status_code == 200


@pytest.mark.parametrize("result", [object(), float("nan"), "\ud800"])
async def test_result_that_cannot_be_sent_after_a_write_is_internal(api, monkeypatch, result):
    monkeypatch.setattr(StorageManager, "save_message", lambda *a, **k: result)
    args = {"session_id": "s", "role": "user", "content": "a"}
    for path, body in [("/v1/call/save_message", args),
                       ("/v1/batch", {"ops": [{"method": "save_message", "args": args}]})]:
        r = await api.post(path, json=body)
        assert r.status_code == 500
        assert r.json()["error"] == {"code": "INTERNAL", "message": "internal error"}


# --- batch ---

def save(content):
    return {"method": "save_message",
            "args": {"session_id": "s", "role": "user", "content": content}}


async def test_batch(api):
    r = await api.post("/v1/batch", json={"ops": [save("a"), save("b")]})
    assert r.status_code == 200 and len(r.json()["result"]) == 2


@pytest.mark.parametrize("bad, code, status", [
    ({"method": "complete_job", "args": {"job_id": 99}}, "NOT_FOUND", 404),
    ({"method": "backup", "args": {"dest_path": "x"}}, "INVALID_ARGUMENT", 400),
    ({"method": "get_messages", "args": {"session_id": "s"}}, "INVALID_ARGUMENT", 400),
    ({"method": "save_message", "args": {"session_id": "s", "role": "user",
                                         "content": {"$b64": "!!"}}}, "INVALID_ARGUMENT", 400),
])
async def test_batch_failure_rolls_back_and_has_op_index(api, bad, code, status):
    r = await api.post("/v1/batch", json={"ops": [save("a"), bad]})
    assert r.status_code == status
    error = r.json()["error"]
    assert (error["code"], error["op_index"]) == (code, 1)
    r = await api.post("/v1/call/get_messages", json={"session_id": "s"})
    assert r.json()["result"] == []


@pytest.mark.parametrize("body", [{}, {"ops": "x"}, {"ops": [], "extra": 1}])
async def test_batch_body_shape(api, body):
    r = await api.post("/v1/batch", json=body)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_ARGUMENT")


async def test_batch_max_ops_comes_from_the_config(make_api):
    api = make_api(batch_max_ops=2)
    assert (await api.post("/v1/batch", json={"ops": [save("a")] * 2})).status_code == 200
    r = await api.post("/v1/batch", json={"ops": [save("a")] * 3})
    assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_ARGUMENT")


# --- admin ---

async def test_admin_backup(api):
    dest = api.manager.root / "backups" / "b.db"
    r = await api.post("/v1/admin/backup", json={"dest_path": str(dest)})
    assert r.status_code == 200 and r.json()["result"] is None
    with closing(sqlite3.connect(dest)) as conn:
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == 1


@pytest.mark.parametrize("body", [{}, {"dest_path": 1}, {"dest_path": "/elsewhere.db"}])
async def test_admin_backup_bad_arguments(api, body):
    r = await api.post("/v1/admin/backup", json=body)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_ARGUMENT")


async def test_health_does_not_wait_for_the_writer(api, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def save_json(*args, **kwargs):
        entered.set()
        release.wait(WAIT)

    monkeypatch.setattr(api.manager, "save_json", save_json)
    task = asyncio.create_task(api.post("/v1/call/save_json", json={"name": "n", "data": {}}))
    assert await asyncio.to_thread(entered.wait, WAIT)
    r = await api.get("/v1/health")
    release.set()
    await task
    assert r.json()["result"]["writer_queue_depth"] == 0


# --- log ---

def request_lines(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records
            if r.name == "ctxstore.http" and r.getMessage().startswith("{")]


async def test_one_json_log_line_per_request(api, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="ctxstore.http")
    await api.post("/v1/call/job_stats", json={}, headers={"X-Request-Id": "a"})
    await api.post("/v1/call/nope", json={}, headers={"X-Request-Id": "b"})
    await api.post("/v1/batch", json={"ops": [save("a")]}, headers={"X-Request-Id": "c"})
    lines = request_lines(caplog)
    assert [(x["request_id"], x["method"], x["kind"], x["code"]) for x in lines] == [
        ("a", "job_stats", "read", "OK"),
        ("b", "nope", None, "NOT_FOUND"),
        ("c", "batch", "write", "OK"),
    ]
    assert all(x["queued_ms"] >= 0 and x["run_ms"] >= 0 for x in lines)
    assert set(lines[0]) == {"request_id", "method", "kind", "queued_ms", "run_ms", "code"}


async def test_log_times_and_timeout(make_api, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="ctxstore.http")
    api = make_api(call_timeout_seconds=0.1)
    release = threading.Event()
    monkeypatch.setattr(api.manager, "save_json", lambda *a, **k: release.wait(WAIT))
    r = await api.post("/v1/call/save_json", json={"name": "n", "data": {}})
    release.set()
    assert (r.status_code, r.json()["error"]["code"]) == (504, "TIMEOUT")
    [line] = request_lines(caplog)
    assert line["code"] == "TIMEOUT" and line["run_ms"] >= 50


async def test_internal_stack_goes_to_the_log(api, caplog, monkeypatch):
    monkeypatch.setattr(StorageManager, "job_stats", lambda *a, **k: 1 / 0)
    await api.post("/v1/call/job_stats", json={})
    assert any(r.exc_info and r.exc_info[0] is ZeroDivisionError for r in caplog.records)


# --- cross-origin and DNS rebinding (R20) ---

def write_request(api, **headers):
    return api.post("/v1/call/save_message", headers=headers,
                    content=json.dumps(save("a")["args"]).encode())


async def messages(api):
    return (await api.post("/v1/call/get_messages", json={"session_id": "s"})).json()["result"]


@pytest.mark.parametrize("content_type", [
    "text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x",
    "text/plain; application/json", "application/jsonp", ""])
async def test_post_must_be_json(api, content_type):
    r = await write_request(api, **{"Content-Type": content_type})
    assert r.status_code == 415
    assert r.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert r.json()["ok"] is False and r.headers["x-request-id"] == r.json()["request_id"]
    assert await messages(api) == []


@pytest.mark.parametrize("path", ["/v1/call/job_stats", "/v1/batch", "/v1/admin/backup", "/v1/nope"])
async def test_every_post_needs_a_content_type(api, path):
    del api.headers["content-type"]
    r = await api.post(path)
    assert (r.status_code, r.json()["error"]["code"]) == (415, "INVALID_ARGUMENT")


@pytest.mark.parametrize("content_type", ["application/json; charset=utf-8", "Application/JSON"])
async def test_json_content_type_variants(api, content_type):
    assert (await write_request(api, **{"Content-Type": content_type})).status_code == 200


@pytest.mark.parametrize("host", [
    "evil.example", "evil.example:8650", "127.0.0.1", "127.0.0.1:80", "127.0.0.1:8651",
    "127.0.0.1.evil.example:8650", "::1:8650", ""])
async def test_other_hosts_are_refused(api, host):
    for r in [await write_request(api, Host=host),
              await api.get("/v1/health", headers={"Host": host}),
              await api.get("/v1/methods", headers={"Host": host}),
              await api.get("/v1/nope", headers={"Host": host})]:
        assert r.status_code == 403
        assert r.json()["error"] == {"code": "INVALID_ARGUMENT", "message": "host not allowed"}
    assert await messages(api) == []


@pytest.mark.parametrize("host", ["127.0.0.1:8650", "localhost:8650", "LocalHost:8650", "[::1]:8650"])
async def test_loopback_hosts_are_allowed(api, host):
    assert (await write_request(api, Host=host)).status_code == 200
    assert (await api.get("/v1/health", headers={"Host": host})).status_code == 200


@pytest.mark.parametrize("port, allowed, refused", [
    (9000, ["127.0.0.1:9000"], ["127.0.0.1:8650", "127.0.0.1"]),
    (80, ["127.0.0.1:80", "127.0.0.1", "localhost", "[::1]"], ["127.0.0.1:8650"]),
])
async def test_allowed_port_comes_from_the_config(make_api, port, allowed, refused):
    api = make_api(port=port)
    for host, status in [(h, 200) for h in allowed] + [(h, 403) for h in refused]:
        assert (await api.get("/v1/health", headers={"Host": host})).status_code == status, host


async def test_no_cors_headers(api):
    origin = {"Origin": "http://evil.example"}
    preflight = {**origin, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type"}
    responses = [
        await api.get("/v1/health", headers=origin),
        await api.post("/v1/call/job_stats", json={}, headers=origin),
        await write_request(api, **origin, **{"Content-Type": "text/plain"}),
        await api.options("/v1/call/save_message", headers=preflight),
        await api.options("/v1/batch", headers=preflight),
    ]
    for r in responses:
        assert not [name for name in r.headers if name.startswith("access-control-") or name == "allow"]
    assert not responses[-1].is_success and not responses[-2].is_success

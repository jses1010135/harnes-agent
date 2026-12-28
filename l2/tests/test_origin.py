"""What a web page in the user's browser can do to L2: nothing, unless its origin is listed.
The event streams' part is in test_sse.py."""

import copy

import httpx
import pytest
from fastapi import WebSocket

from agentloop.config import load_config
from agentloop.web.app import Services, create_app
from conftest import start_run, wait_event, wait_status

OWN = "http://127.0.0.1:8700"
L1 = "http://localhost:3000"
EDIT = {"name": "l3__code_edit",
        "input": {"uri": "code://r/a.py#f", "op": "delete", "dry_run": False}}


@pytest.fixture
def listed(cfg):
    cfg.allowed_origins = [L1]


@pytest.fixture
async def waiting(client, fake_llm):
    """(client, the path of the approval that a run waits for, the run's id)"""
    fake_llm.load([{"tool_calls": [EDIT]}, {"text": "done"}, {"text": "t"}])
    _, rid = await start_run(client, "q")
    asked = await wait_event(client, rid, "approval.requested")
    await client.services.sessions.wait_idle()
    return client, f"/runs/{rid}/approvals/{asked['data']['approval_id']}", rid


def _stored(client) -> dict:
    return copy.deepcopy(vars(client.services.store))


BAD_HEADERS = [
    pytest.param({"host": "evil.example:8700"}, id="rebinding"),
    pytest.param({"host": "evil.example"}, id="rebinding-no-port"),
    pytest.param({"host": "127.0.0.1:8701"}, id="other-port"),
    pytest.param({"host": "127.0.0.1"}, id="no-port"),
    pytest.param({"host": ""}, id="no-host"),
    pytest.param({"host": "127.0.0.1:8700.evil.example"}, id="host-suffix"),
    pytest.param({"origin": "http://evil.example"}, id="foreign"),
    pytest.param({"origin": "null"}, id="null"),
    pytest.param({"origin": ""}, id="empty-origin"),
    pytest.param({"origin": "http://localhost:3001"}, id="other-local-port"),
    pytest.param({"origin": "https://127.0.0.1:8700"}, id="other-scheme"),
    pytest.param({"origin": f"{L1}.evil.example"}, id="origin-suffix"),
    pytest.param([("origin", L1), ("origin", "http://evil.example")], id="two-origins"),
    pytest.param([("host", "127.0.0.1:8700"), ("host", "evil.example")], id="two-hosts"),
    pytest.param({"sec-fetch-site": "cross-site"}, id="cross-site-without-origin"),
]


@pytest.mark.parametrize("headers", BAD_HEADERS)
async def test_a_foreign_page_changes_nothing(listed, waiting, fake_mcp, headers):
    client, approval, rid = waiting
    before = _stored(client)
    session = (await client.services.store.session_list())[0]["session_id"]
    for method, path, body in (
            ("POST", approval, {"decision": "approve"}),
            ("POST", "/sessions", None),
            ("POST", f"/sessions/{session}/runs", {"prompt": "evil"}),
            ("PATCH", f"/sessions/{session}", {"title": "evil"}),
            ("POST", f"/runs/{rid}/stop", None),
            ("POST", f"/runs/{rid}/edit", {"prompt": "evil"}),
            ("POST", f"/runs/{rid}/abort", None)):
        r = await client.request(method, path, json=body, headers=headers)
        assert r.status_code == 403, (path, r.text)
        assert "access-control-allow-origin" not in r.headers
    for path in ("/sessions", f"/runs/{rid}", "/health", "/openapi.json", "/nope"):
        r = await client.get(path, headers=headers)
        assert r.status_code == 403 and "q" not in r.json(), path
    assert _stored(client) == before
    assert not fake_mcp.calls("code_edit", dry_run=False)


@pytest.mark.parametrize("site", [{}, {"origin": L1, "sec-fetch-site": "cross-site"}])
@pytest.mark.parametrize("type_", [
    "text/plain", "text/plain;charset=UTF-8", "application/x-www-form-urlencoded",
    "multipart/form-data; boundary=x", "text/plain; x=application/json", "", None])
async def test_a_body_that_needs_no_preflight_changes_nothing(
        listed, waiting, fake_mcp, type_, site):
    client, approval, rid = waiting
    before = _stored(client)
    headers = {**site, **({} if type_ is None else {"content-type": type_})}
    for path in (approval, "/sessions", f"/runs/{rid}/stop"):
        r = await client.post(path, content=b'{"decision": "approve"}', headers=headers)
        assert r.status_code == 415, (path, r.text)
    assert _stored(client) == before
    assert not fake_mcp.calls("code_edit", dry_run=False)


async def test_a_body_of_unknown_length_needs_its_type_too(client):
    async def body():
        yield b"{}"

    before = _stored(client)
    assert (await client.post("/sessions", content=body())).status_code == 415
    assert _stored(client) == before


@pytest.mark.parametrize("headers", [
    {}, {"host": "localhost:8700"}, {"host": "LOCALHOST:8700"}, {"host": "[::1]:8700"},
    {"origin": OWN}, {"origin": "http://localhost:8700", "sec-fetch-site": "same-origin"},
    {"origin": L1, "sec-fetch-site": "cross-site"}, {"sec-fetch-site": "none"}])
async def test_who_may_use_it(listed, waiting, fake_mcp, headers):
    client, approval, rid = waiting
    assert (await client.get("/sessions", headers=headers)).status_code == 200
    r = await client.post(approval, json={"decision": "approve"}, headers=headers)
    assert r.status_code == 200, r.text
    await wait_status(client, rid, "completed")
    assert len(fake_mcp.calls("code_edit", dry_run=False)) == 1
    assert (await client.post("/sessions", headers=headers)).status_code == 201


async def test_a_listed_origin_can_read_every_answer(listed, client):
    for r in (await client.get("/sessions", headers={"origin": L1}),
              await client.get("/runs/nope", headers={"origin": L1}),
              await client.post("/sessions", content=b"x", headers={"origin": L1})):
        assert r.headers["access-control-allow-origin"] == L1
        assert "origin" in r.headers["vary"].lower()
        assert "access-control-allow-credentials" not in r.headers
    r = await client.get("/sessions")
    assert "access-control-allow-origin" not in r.headers and r.headers["vary"] == "Origin"


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH"])
async def test_preflight(listed, client, method):
    asks = {"access-control-request-method": method,
            "access-control-request-headers": "content-type,last-event-id",
            "sec-fetch-site": "cross-site"}
    r = await client.options("/runs/x/events", headers={"origin": L1, **asks})
    assert r.status_code == 204 and r.headers["access-control-allow-origin"] == L1
    assert method in r.headers["access-control-allow-methods"].split(", ")
    assert {"content-type", "last-event-id"} <= set(
        r.headers["access-control-allow-headers"].lower().split(", "))
    assert "access-control-allow-credentials" not in r.headers
    for origin in ("http://evil.example", "null"):
        r = await client.options("/runs/x/events", headers={"origin": origin, **asks})
        assert r.status_code == 403 and "access-control-allow-origin" not in r.headers


async def test_no_origin_is_listed_by_default(client):
    assert (await client.get("/sessions", headers={"origin": L1})).status_code == 403


async def test_port_80_is_left_out_by_browsers(cfg):
    cfg.listen.port = 80
    transport = httpx.ASGITransport(app=create_app(Services(config=cfg)))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        assert (await c.get("/health", headers={"origin": "http://localhost"})).status_code == 200


async def test_a_websocket_is_refused(cfg):
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    app = create_app(Services(config=cfg))

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()

    await app({"type": "websocket", "path": "/ws", "raw_path": b"/ws", "query_string": b"",
               "root_path": "", "scheme": "ws", "subprotocols": [], "client": None,
               "server": None, "headers": [(b"host", b"127.0.0.1:8700")]}, receive, send)
    assert [m["type"] for m in sent] == ["websocket.close"]


# -- allowed_origins in l2.yaml

def _load(tmp_path, origin):
    path = tmp_path / "l2.yaml"
    path.write_text(f"allowed_origins: ['{origin}']")
    return load_config(path).allowed_origins


@pytest.mark.parametrize("origin", [
    "http://localhost:3000", "https://l1.example", "http://[::1]:3000", "tauri://localhost"])
def test_origins_that_can_be_listed(tmp_path, origin):
    assert _load(tmp_path, origin) == [origin]


@pytest.mark.parametrize("origin", [
    "*", "null", "", "http://*", "http://*.example", "http://localhost:*", "localhost:3000",
    "http://localhost:3000/", "http://a.example/path", "http://a.example?x", "http://u:p@a.example",
    "http://", "file://", "http://a.example:99999", "http://a.example:0", "http://a.example:x",
    "http://A.example", "http://a.example:80", "https://a.example:443", " http://a.example",
    "http://a.example,http://b.example", "http://[::1", "http://é.example", "http://a.example:080"])
def test_origins_that_cannot(tmp_path, origin):
    """Some of them only because no browser sends them so: listed, they would never match."""
    with pytest.raises(ValueError, match="allowed_origins"):
        _load(tmp_path, origin)

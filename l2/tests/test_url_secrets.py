"""The URLs of l2.yaml can hold credentials: none may show in an answer, a run or the log."""

import json
import logging
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from agentloop.config import McpServerConfig
from agentloop.mcp.state_store import L3StateStore, StateError, StateUnavailable
from agentloop.mcp.tool_gateway import ToolCallError, ToolGateway
from fake_state_mcp import free_port
from test_main import start_l2  # noqa: F401

SECRETS = ("userSECRET", "pwSECRET", "pw%53ECRET", "querySECRET", "query%53ECRET", "SECRET")
MODES = ("down", "401", "500", "refused", "refused-at-first")


@pytest.fixture
def l3(request):
    """A URL with secrets in it, of a server that fails as the parameter says. What it
    answers repeats them, as a proxy's or a careless server's might."""
    mode = request.param

    class Fails(BaseHTTPRequestHandler):
        def do_POST(self):
            asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
            if mode.isdigit():
                return self._answer(int(mode), {"error": url})
            if "id" not in asked:
                return self._answer(202, None)
            answer = {"jsonrpc": "2.0", "id": asked["id"]}
            if asked["method"] == "initialize" and mode == "refused":
                answer["result"] = {
                    "protocolVersion": asked["params"]["protocolVersion"],
                    "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}}
            else:
                code = -32602 if asked["method"] == "tools/call" else -32601
                answer["error"] = {"code": code, "message": (
                    f"not at {url} nor '{url.replace('%53', 'S')}': {self.path}, "
                    "password pwSECRET, code://r/a.py#f")}
            self._answer(200, answer)

        def do_GET(self):
            self._answer(405, None)

        do_DELETE = do_GET

        def _answer(self, status, body):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Fails) as server:
        port = free_port() if mode == "down" else server.server_port
        url = (f"http://userSECRET:pw%53ECRET@127.0.0.1:{port}/state-mcp"
               "?token=query%53ECRET&bareSECRET#fragSECRET")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        yield url
        server.shutdown()
        thread.join()


def _clean(text: str) -> bool:
    return not any(secret in text for secret in SECRETS)


@pytest.mark.parametrize("l3", MODES, indirect=True)
async def test_state_store_errors_hold_no_url(l3):
    store = L3StateStore(l3)
    with pytest.raises(StateError) as caught:
        await store.session_list()
    await store.aclose()
    said = "".join(traceback.format_exception(caught.value))
    assert _clean(said), said
    assert "the state store" in caught.value.message


@pytest.mark.parametrize("l3", ["refused"], indirect=True)
async def test_the_rest_of_a_refusal_is_kept(l3):
    store = L3StateStore(l3)
    with pytest.raises(StateError) as caught:
        await store.session_list()
    await store.aclose()
    assert not isinstance(caught.value, StateUnavailable)
    assert caught.value.code == "INVALID_ARGUMENT"
    assert "code://r/a.py#f" in caught.value.message and "http://127.0.0.1:" in caught.value.message


@pytest.mark.parametrize("l3", MODES, indirect=True)
async def test_tool_gateway_results_and_log_hold_no_url(l3, caplog):
    caplog.set_level(logging.WARNING)
    gateway = ToolGateway({"l3": McpServerConfig(url=l3)})
    await gateway.connect()
    with pytest.raises(ToolCallError) as caught:
        await gateway.call_raw("l3", "search", {})
    said = json.dumps(caught.value.result) + json.dumps(await gateway.call("l3__search", {}))
    await gateway.aclose()
    assert "MCP server l3 is unreachable" in caplog.text and "MCP call to l3 failed" in caplog.text
    assert _clean(said) and _clean(caplog.text), said + caplog.text


@pytest.mark.parametrize("l3", MODES, indirect=True)
def test_the_whole_program_shows_no_url(l3, start_l2):  # noqa: F811
    l2 = start_l2(config={"mcp_servers": {"l3": {"url": l3}}, "state_store": {"url": l3}})
    with httpx.Client(base_url=l2.url, trust_env=False, timeout=20) as http:
        answers = [http.get("/health"), http.get("/sessions"), http.post("/sessions"),
                   http.get("/runs/x"), http.get("/runs/x/events"), http.get("/events")]
    assert [a.status_code for a in answers][0::5] == [200, 503]
    assert all(a.status_code in (502, 503) for a in answers[1:]), answers
    assert l2.stop()[0] == 0
    assert all(_clean(a.text) for a in answers), [a.text for a in answers]
    assert _clean(l2.log), l2.log
    assert f"state store at {l3.partition('userSECRET')[0]}127.0.0.1:" in l2.log

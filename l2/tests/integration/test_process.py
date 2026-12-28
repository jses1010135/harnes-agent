"""python -m agentloop as a process, on a real L3 and L4. The Claude API is a stub on loopback
that speaks its wire format, so the real SDK client is in use here."""

import json
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from httpx_sse import connect_sse

from test_llm import _sse, _text, _tool_call
from test_main import KEY, WAIT, L2Process, _new_run, _wait_run, silent_server, start_l2  # noqa: F401

pytest.importorskip("agentknow")
pytest.importorskip("ctxstore")
pytestmark = pytest.mark.integration


def _on(l3) -> dict:
    """What l2.yaml says of that L3."""
    return {"l3_port": l3.program.port, "state_store": {"url": l3.url("state-mcp")}}


def _client(l2: L2Process) -> httpx.Client:
    return httpx.Client(base_url=l2.url, trust_env=False, timeout=WAIT)


@pytest.fixture
def claude():
    """The stub: claude.replies are the event lists it answers with, one per request, and
    claude.requests the bodies it was sent."""
    class Messages(BaseHTTPRequestHandler):
        def do_POST(self):
            api.requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
                           for e in api.replies.pop(0)).encode()
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Messages) as api:
        api.requests, api.replies = [], []
        thread = threading.Thread(target=api.serve_forever)
        thread.start()
        yield api
        api.shutdown()
        thread.join(WAIT)


async def test_a_run_through_every_layer(start_l2, l3_server, claude):
    """REST → L2 → the SDK and L3 → L4, and its events on SSE."""
    claude.replies = [_tool_call(['{"query": ', '"x"}']), _sse(*_text(0, "找不到")),
                      _sse(*_text(0, "標題"))]
    l2 = start_l2(config=_on(l3_server), ANTHROPIC_API_KEY=KEY,
                  ANTHROPIC_BASE_URL=f"http://127.0.0.1:{claude.server_port}")
    with _client(l2) as http:
        assert http.get("/health").json() == {
            "status": "ok", "mcp": {"l3": True}, "state": True}
        rid = _new_run(http, "找 x")
        run = _wait_run(http, rid, "completed", "paused", "failed")
        assert (run["status"], run["result"]) == ("completed", "找不到"), run

        stored = await l3_server.state_events_read(rid)
        assert [e["type"] for e in stored if e["type"].startswith("tool.")] == [
            "tool.started", "tool.finished"]
        with connect_sse(http, "GET", f"/runs/{rid}/events",
                         headers={"Last-Event-ID": "2"}) as events:
            seen = []
            for event in events.iter_sse():
                seen.append((int(event.id), json.loads(event.data)["type"]))
                if len(seen) == len(stored) - 2:
                    break
        assert seen == [(e["seq"], e["type"]) for e in stored[2:]]

        deadline = time.monotonic() + WAIT
        while http.get("/sessions").json()[0]["title"] != "標題":
            assert time.monotonic() < deadline
            time.sleep(0.05)
    result = claude.requests[1]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and "hits" in result["content"]
    assert claude.requests[0]["model"] == "claude-opus-5-6"
    code, seconds = l2.stop()
    assert code == 0 and seconds < 5
    assert KEY not in l2.log and "Traceback" not in l2.log, l2.log


async def test_without_credentials_the_pause_is_stored(start_l2, l3_server):
    l2 = start_l2(config=_on(l3_server))
    with _client(l2) as http:
        rid = _new_run(http)
        _wait_run(http, rid, "paused")
    assert l2.stop()[0] == 0
    run = await l3_server.call("state_run_get", run_id=rid)
    assert (run["status"], run["pause_reason"]) == ("paused", "llm_error")
    assert "ant auth login" in run["detail"]


async def test_a_run_cut_off_is_recovered_once_l3_is_there(
        start_l2, own_stack, l3_server, silent_server):  # noqa: F811
    env = {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{silent_server}"}
    l2 = start_l2(config=_on(l3_server), **env)
    with _client(l2) as http:
        rid = _new_run(http)
        _wait_run(http, rid, "running")
    assert l2.stop(signal.SIGKILL)[0] == -signal.SIGKILL
    assert (await l3_server.call("state_run_get", run_id=rid))["status"] == "running"

    own_stack["l3"].kill()
    l2 = start_l2(config=_on(l3_server), **env)
    with _client(l2) as http:
        assert http.get("/health").json() == {
            "status": "degraded", "mcp": {"l3": False}, "state": False}
        own_stack["l3"].start()
        deadline = time.monotonic() + WAIT
        while (await l3_server.call("state_run_get", run_id=rid))["status"] == "running":
            assert time.monotonic() < deadline, l2.log
            time.sleep(0.1)
        run = http.get(f"/runs/{rid}").json()["run"]
        assert (run["status"], run["pause_reason"]) == ("paused", "server_restart")
        assert http.post(f"/runs/{rid}/resume", json={}).status_code == 200
        _wait_run(http, rid, "running")
        assert http.get("/health").json()["status"] == "ok"  # its tools were listed for it
    assert l2.stop()[0] == 0

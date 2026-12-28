"""python -m agentloop, mostly as a real process. No test needs L3, L4 or Claude: LLM calls go
to a stub on loopback, or fail for want of credentials."""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
import yaml

from agentloop.__main__ import main
from fake_state_mcp import free_port

WAIT = 20
KEY = "sk-ant-test-secret"


def write_cfg(folder, host="127.0.0.1", port=8700, l3_port=1, **more):
    """An l2.yaml. Nothing listens on port 1, so that L3 is down unless the test has one."""
    path = folder / "l2.yaml"
    path.write_text(yaml.safe_dump({
        "listen": {"host": host, "port": port},
        "mcp_servers": {"l3": {"url": f"http://127.0.0.1:{l3_port}/mcp"}},
        "state_store": {"type": "memory"}, **more}))
    return path


def l2_env(home, **env) -> dict:
    """The environment without any Claude credentials but those given, and with nothing but
    loopback to send them to."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    return {**kept, "HOME": str(home), "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
            "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", **env}


class L2Process:
    """python -m agentloop, with its stderr in a file."""

    def __init__(self, folder, config, port, program=("-m", "agentloop"), **env):
        self.url, self._log = f"http://127.0.0.1:{port}", folder / f"l2-{time.time_ns()}.log"
        with self._log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, *program, "--config", str(config)],
                stderr=log, stdout=log, env=l2_env(folder, **env))

    @property
    def log(self) -> str:
        return self._log.read_text()

    def wait_log(self, text: str) -> None:
        deadline = time.monotonic() + WAIT
        while text not in self.log:
            assert self.process.poll() is None and time.monotonic() < deadline, self.log
            time.sleep(0.02)

    def stop(self, sig=signal.SIGTERM) -> tuple[int, float]:
        """(the exit code, the seconds it took)"""
        begun = time.monotonic()
        self.process.send_signal(sig)
        return self.process.wait(WAIT), time.monotonic() - begun


@pytest.fixture
def start_l2(tmp_path):
    """start_l2(env..., config={...}) is an L2Process that serves; what still runs is killed."""
    started = []

    def start(*, config=None, wait=True, **env) -> L2Process:
        port = free_port()
        l2 = L2Process(tmp_path, write_cfg(tmp_path, port=port, **config or {}), port, **env)
        started.append(l2)
        if wait:
            l2.wait_log("serving on")
        return l2

    yield start
    for l2 in started:
        if l2.process.poll() is None:
            l2.process.kill()
            l2.process.wait()


@pytest.fixture
def silent_server():
    """The port of a server that takes connections and requests, and never answers."""
    held = []
    with socket.create_server(("127.0.0.1", 0)) as server:
        def accept():
            with contextlib.suppress(OSError):
                while True:
                    held.append(server.accept()[0])

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        yield server.getsockname()[1]
        server.shutdown(socket.SHUT_RDWR)
        thread.join(WAIT)
    for connection in held:
        connection.close()


def _new_run(http, prompt="hi", loop="react") -> str:
    sid = http.post("/sessions").json()["session_id"]
    r = http.post(f"/sessions/{sid}/runs", json={"prompt": prompt, "loop": loop})
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


def _wait_run(http, rid, *statuses) -> dict:
    deadline = time.monotonic() + WAIT
    while (run := http.get(f"/runs/{rid}").json()["run"])["status"] not in statuses:
        assert time.monotonic() < deadline, run
        time.sleep(0.02)
    return run


# -- what it refuses

def test_main_refuses_non_loopback(tmp_path):
    assert main(["--config", str(write_cfg(tmp_path, host="0.0.0.0"))]) == 2


@pytest.mark.parametrize("text", [
    "limits: {step: 3}", "llm: {api_key: %s}" % KEY, "llm: {max_tokens: %s}" % KEY,
    "- not a mapping", "llm: {model: [%s" % KEY, None])
def test_a_bad_config_is_exit_2_and_is_not_quoted(tmp_path, capfd, text):
    path = tmp_path / "l2.yaml"
    if text is not None:  # else there is none
        path.write_text(text)
    assert main(["--config", str(path)]) == 2
    said = capfd.readouterr().err
    assert "invalid config" in said and str(path) in said and KEY not in said


def test_a_port_in_use_is_exit_1_before_anything_is_recovered(tmp_path, silent_server, capfd):
    """That may be another L2, at work on the runs."""
    begun = time.monotonic()
    config = write_cfg(tmp_path, port=silent_server, state_store={
        "url": f"http://127.0.0.1:{silent_server}/state-mcp"})
    assert main(["--config", str(config)]) == 1
    assert "cannot listen" in capfd.readouterr().err
    assert time.monotonic() - begun < 4.5  # waiting for that L3 would take 5


# -- starting and stopping

def test_it_starts_with_l3_down(start_l2):
    l2 = start_l2(config={"state_store": {"url": "http://127.0.0.1:1/state-mcp"}})
    with httpx.Client(base_url=l2.url, trust_env=False) as http:
        assert http.get("/health").json() == {
            "status": "degraded", "mcp": {"l3": False}, "state": False}
        assert http.post("/sessions").status_code == 503
        assert len(http.get("/loops").json()) == 4
    code, seconds = l2.stop()
    assert code == 0 and seconds < 8 and "while stopping" not in l2.log


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_while_l3_does_not_answer(start_l2, silent_server, sig):
    l2 = start_l2(wait=False, config={
        "l3_port": silent_server,
        "state_store": {"url": f"http://127.0.0.1:{silent_server}/state-mcp"}})
    l2.wait_log("starting")
    time.sleep(0.5)  # well into it
    assert "serving on" not in l2.log
    code, seconds = l2.stop(sig)
    assert (code, "Traceback" in l2.log) == (0, False), l2.log
    assert seconds < 10  # else it was the deadline that ended it


def test_it_serves_though_l3_does_not_answer(start_l2, silent_server):
    l2 = start_l2(wait=False, config={
        "l3_port": silent_server,
        "state_store": {"url": f"http://127.0.0.1:{silent_server}/state-mcp"}})
    l2.wait_log("starting")
    begun = time.monotonic()
    l2.wait_log("serving on")
    # 5 seconds. Not at once, or L3 was not waited for at all; and not for a listing's 15.
    assert 1 < time.monotonic() - begun < 12
    with httpx.Client(base_url=l2.url, trust_env=False, timeout=WAIT) as http:
        assert http.get("/health").json()["status"] == "degraded"
    assert l2.stop()[0] == 0


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_ends_running_runs_and_open_streams(start_l2, silent_server, sig):
    l2 = start_l2(ANTHROPIC_API_KEY=KEY, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{silent_server}")
    with httpx.Client(base_url=l2.url, trust_env=False, timeout=WAIT) as http:
        rid = _new_run(http)
        _wait_run(http, rid, "running")
        with (http.stream("GET", f"/runs/{rid}/events") as events,
              http.stream("GET", "/events") as sessions):
            for stream in (events, sessions):
                assert next(line for line in stream.iter_lines() if line.startswith("data:"))
            code, seconds = l2.stop(sig)
    assert code == 0 and seconds < 8 and "while stopping" not in l2.log
    assert "Traceback" not in l2.log and KEY not in l2.log, l2.log


@contextlib.contextmanager
def _in_flight(l2, path):
    """A GET under way; yields what will hold its response, or the error it ended with."""
    ended = []

    def get():
        try:
            ended.append(httpx.get(l2.url + path, trust_env=False, timeout=WAIT))
        except httpx.HTTPError as error:
            ended.append(error)

    thread = threading.Thread(target=get)
    thread.start()
    time.sleep(0.5)
    assert not ended, ended
    yield ended
    thread.join(WAIT)


def test_a_request_in_flight_is_answered_at_the_stop(start_l2, silent_server):
    l2 = start_l2(config={
        "state_store": {"url": f"http://127.0.0.1:{silent_server}/state-mcp"}})
    with _in_flight(l2, "/sessions") as ended:
        code, seconds = l2.stop()
    assert code == 0 and seconds < 12
    assert "Traceback" not in l2.log, l2.log
    assert (ended[0].status_code, ended[0].json()) == (503, {"detail": "L2 is stopping"})


@pytest.mark.parametrize("hang", ["pass", "raise"])
def test_the_whole_stop_has_one_deadline(start_l2, silent_server, hang):
    """Whatever hangs in it: here every part, and with "pass" for good."""
    program = f"""
import asyncio, agentloop.__main__ as m
async def hang(self):
    while True:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            {hang}
m.ToolGateway.aclose = m.L3StateStore.aclose = m.AnthropicLLM.aclose = m.Services.shutdown = hang
raise SystemExit(m.main())
"""
    l2 = start_l2(program=("-c", program), config={
        "state_store": {"url": f"http://127.0.0.1:{silent_server}/state-mcp"}})
    with _in_flight(l2, "/sessions"):
        code, seconds = l2.stop()
    assert code == 0 and seconds < 13, l2.log  # of its 10
    assert "Traceback" not in l2.log and "while stopping" in l2.log, l2.log


def test_a_second_signal_ends_it_at_once(start_l2, silent_server):
    l2 = start_l2(wait=False, config={
        "l3_port": silent_server,
        "state_store": {"url": f"http://127.0.0.1:{silent_server}/state-mcp"}})
    l2.wait_log("starting")
    l2.process.send_signal(signal.SIGTERM)
    time.sleep(0.1)
    code, seconds = l2.stop()
    assert code == 130 and seconds < 3


# -- credentials

@pytest.mark.parametrize("env,says", [
    ({}, "ant auth login"),
    ({"ANTHROPIC_PROFILE": "gone"}, "gone"),
])
def test_without_credentials_it_starts_and_a_run_pauses(start_l2, env, says):
    l2 = start_l2(**env)
    with httpx.Client(base_url=l2.url, trust_env=False) as http:
        run = _wait_run(http, _new_run(http), "paused", "failed", "completed")
        assert (run["status"], run["pause_reason"]) == ("paused", "llm_error")
        assert "credentials" in run["detail"] and says in run["detail"]
        # The Router's fallback must not hide it either.
        run = _wait_run(http, _new_run(http, loop="auto"), "paused", "failed", "completed")
        assert run["pause_reason"] == "llm_error"
    assert l2.stop()[0] == 0


def test_a_key_the_api_refuses_is_not_shown(start_l2, tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Refuses(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            body = json.dumps({"type": "error", "error": {
                "type": "authentication_error",
                "message": f"invalid x-api-key {self.headers['x-api-key']}"}}).encode()
            self.send_response(401)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Refuses) as api:
        thread = threading.Thread(target=api.serve_forever)
        thread.start()
        try:
            l2 = start_l2(ANTHROPIC_API_KEY=KEY,
                          ANTHROPIC_BASE_URL=f"http://127.0.0.1:{api.server_port}")
            with httpx.Client(base_url=l2.url, trust_env=False) as http:
                run = _wait_run(http, _new_run(http), "paused", "failed", "completed")
                assert run["pause_reason"] == "llm_error" and "401" in run["detail"]
                assert KEY not in json.dumps(run)
            assert l2.stop()[0] == 0
        finally:
            api.shutdown()
            thread.join(WAIT)
    assert KEY not in l2.log

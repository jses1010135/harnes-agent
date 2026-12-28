"""Real L4 and L3 processes for the integration tests; the LLM is always a double.

One L4, worker and L3 server serve the whole session, on free ports and a folder of their
own. A test that kills one of them asks for own_stack, and gets an L4 and an L3 of its own.
The fixtures of the L2 tests (client, restart and those they use) run on these here.
"""

import os
import signal
import subprocess
import sys
import time

import pytest
import yaml
from fastmcp import Client

from agentloop.config import L2Config
from agentloop.mcp.state_store import L3StateStore
from agentloop.mcp.tool_gateway import ToolGateway
from conftest import wait_until
from fake_state_mcp import free_port

WAIT = 20.0


class Program:
    """One of the servers as a process, its output in a file. The port stays over a restart."""

    def __init__(self, folder, module: str, config, says: str, port: int | None = None):
        self._command = [sys.executable, "-m", module, "--config", str(config)]
        self._log = folder / f"{module}.log"
        self._says, self.port, self.process = says, port, None
        self.start()

    def start(self) -> None:
        begin = self._log.stat().st_size if self._log.exists() else 0
        with self._log.open("ab") as log:
            self.process = subprocess.Popen(self._command, stdout=log, stderr=log,
                                            env={**os.environ, "NO_PROXY": "127.0.0.1"})
        deadline = time.monotonic() + WAIT
        while self._says not in (said := self._log.read_text()[begin:]):
            if self.process.poll() is not None or time.monotonic() > deadline:
                self.kill()
                raise AssertionError(f"{self._command} did not start:\n{said}")
            time.sleep(0.02)

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(WAIT)
            except subprocess.TimeoutExpired:
                self.kill()


class L3:
    """The L3 server of a stack: its URLs, and calls to it that do not go through L2."""

    def __init__(self, program: Program):
        self.program = program

    def url(self, endpoint: str) -> str:
        return f"http://127.0.0.1:{self.program.port}/{endpoint}"

    async def call(self, tool: str, **args) -> dict:
        async with Client(self.url("admin-mcp")) as client:
            return (await client.call_tool(tool, args)).structured_content

    async def tools(self, endpoint: str) -> list[str]:
        async with Client(self.url(endpoint)) as client:
            return [tool.name for tool in await client.list_tools()]

    async def state_events_read(self, run_id: str) -> list[dict]:
        return (await self.call("state_events_read", run_id=run_id, after_seq=0,
                                limit=500))["events"]


def _l4(folder) -> Program:
    port, config = free_port(), folder / "storage.yaml"
    config.write_text(yaml.safe_dump(
        {"listen": {"port": port}, "root": "./data", "embedding_dim": 4}))
    return Program(folder, "ctxstore", config, "Uvicorn running", port)


def _l3_config(folder, l4: Program) -> tuple:
    """(server.yaml, the port in it), for the server and the worker."""
    port, config = free_port(), folder / "server.yaml"
    config.write_text(yaml.safe_dump({
        "port": port, "storage_url": f"http://127.0.0.1:{l4.port}/v1",
        "embedding": {"provider": "hash", "dim": 4}, "allowed_roots": [str(folder)]}))
    return config, port


@pytest.fixture(scope="session")
def stack_folder(tmp_path_factory):
    return tmp_path_factory.mktemp("stack")


@pytest.fixture(scope="session")
def l4_gateway(stack_folder):
    program = _l4(stack_folder)
    yield program
    program.stop()


@pytest.fixture(scope="session")
def shared_l3(stack_folder, l4_gateway):
    config, port = _l3_config(stack_folder, l4_gateway)
    worker = Program(stack_folder, "agentknow.worker", config, "started")
    server = Program(stack_folder, "agentknow.server", config, "Uvicorn running", port)
    yield L3(server)
    server.stop()
    worker.stop()


@pytest.fixture
def own_stack(tmp_path):
    """{"l3", "l4"}: the programs of a stack that the test may kill and start again."""
    l4 = _l4(tmp_path)
    config, port = _l3_config(tmp_path, l4)
    l3 = Program(tmp_path, "agentknow.server", config, "Uvicorn running", port)
    yield {"l3": l3, "l4": l4}
    l3.stop()
    l4.stop()


@pytest.fixture
def l3_server(request) -> L3:
    if "own_stack" in request.fixturenames:
        return L3(request.getfixturevalue("own_stack")["l3"])
    return request.getfixturevalue("shared_l3")


# -- L2 on that stack

@pytest.fixture
def cfg(l3_server) -> L2Config:
    return L2Config.model_validate({
        "mcp_servers": {"l3": {"url": l3_server.url("mcp")}},
        "state_store": {"url": l3_server.url("state-mcp")}})


@pytest.fixture
async def connect(cfg):
    """connect() is (a gateway, a store) as a new process of L2 has them."""
    opened = []

    async def make():
        tools, store = ToolGateway(cfg.mcp_servers), L3StateStore(cfg.state_store.url)
        opened.extend([tools, store])
        await tools.connect()
        return tools, store

    yield make
    for part in opened:
        await part.aclose()


@pytest.fixture
async def connected(connect):
    return await connect()


@pytest.fixture
def gateway(connected):
    return connected[0]


@pytest.fixture
def store(connected):
    return connected[1]


@pytest.fixture
def l2_app(client):
    return client


@pytest.fixture
async def restart(services_factory, client_for, connect):
    """restart(client): its process ends, and the client of a new one, with connections of
    its own, recovered."""
    async def go(client):
        await client.services.shutdown()
        await client.services.tools.aclose()
        await client.services.store.aclose()
        tools, store = await connect()
        services = services_factory(store, tools)
        await services.runs.recover()
        return client_for(services)

    return go


class Repo:
    """A repo L3 has indexed, with one function in one file."""

    URI = "code://{}/pay.py#total"
    BEFORE = b"def total(items):\n    return sum(items)\n"

    def __init__(self, name, folder):
        self.uri, self.file = self.URI.format(name), folder / "pay.py"

    def edit(self, new_code="def total(items):\n    return sum(items) + 1", **more) -> dict:
        """The turn in which the model asks for the edit."""
        return {"tool_calls": [{"name": "l3__code_edit", "input": {
            "uri": self.uri, "op": "replace", "new_code": new_code, **more}}]}


@pytest.fixture
async def repo(request, stack_folder, shared_l3) -> Repo:
    name = f"demo{time.time_ns()}"
    folder = stack_folder / name
    folder.mkdir()
    repo = Repo(name, folder)
    repo.file.write_bytes(Repo.BEFORE)
    await shared_l3.call("code_add_repo", name=name, path=str(folder), editable=True)

    async def found():
        return (await shared_l3.call("search", query="total", scope=f"code://{name}"))["hits"]

    await wait_until(found, lambda hits: repo.uri in [hit["uri"] for hit in hits], WAIT)
    return repo

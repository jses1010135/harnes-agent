"""Fixtures and helpers shared by the L2 tests.

`client` is L2's app over an InMemoryStateStore, an LLM double and a ToolGateway whose l3
server is the fake MCP server. The LLM double is fake_llm, unless the test asks for
gated_llm or slow_llm. The helpers below take such a client.
"""

import asyncio
import copy

import httpx
import pytest

from agentloop.config import L2Config
from agentloop.events import _from_stored
from agentloop.llm.client import LLMResponse, Usage
from agentloop.llm.fake import FakeLLM
from agentloop.mcp.state_store import InMemoryStateStore, StateUnavailable
from agentloop.mcp.tool_gateway import ToolGateway
from agentloop.web.app import Services, create_app
from fake_mcp_server import FakeMcpServer

WAIT = 5.0


@pytest.fixture
def cfg() -> L2Config:
    return L2Config()


@pytest.fixture
async def fake_mcp():
    """L3's /mcp stand-in; fake_mcp.calls(name, **match) is what reached it."""
    server = FakeMcpServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
def store() -> InMemoryStateStore:
    return InMemoryStateStore()


# -- LLM doubles


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


def _turn(text: str | None = None, tool_call: tuple[str, dict] | None = None) -> dict:
    if tool_call is not None:
        return {"tool_calls": [{"name": tool_call[0], "input": tool_call[1]}]}
    return {"text": text or "ok"}


class GatedLLM:
    """Every call waits until the test releases it with the turn to answer."""

    def __init__(self):
        self._answer = FakeLLM()
        self._released: asyncio.Queue = asyncio.Queue()
        self._called = asyncio.Condition()
        self.requests: list[dict] = []

    async def complete(self, **kwargs) -> LLMResponse:
        self.requests.append(copy.deepcopy(
            {key: kwargs.get(key) for key in ("system", "messages", "tools", "effort", "output_schema")}))
        async with self._called:
            self._called.notify_all()
        self._answer.load([await self._released.get()])
        return await self._answer.complete(**kwargs)

    async def wait_called(self, n: int) -> None:
        async with asyncio.timeout(WAIT):
            async with self._called:
                await self._called.wait_for(lambda: len(self.requests) >= n)

    def release(self, text: str | None = None, tool_call: tuple[str, dict] | None = None):
        self.release_turn(_turn(text, tool_call))

    def release_turn(self, turn: dict) -> None:
        """turn as in FakeLLM's script."""
        self._released.put_nowait(turn)


@pytest.fixture
def gated_llm() -> GatedLLM:
    return GatedLLM()


class SlowLLM:
    """Answers "ok" to every call, half a second later."""

    def __init__(self):
        self.requests: list[dict] = []

    async def complete(self, **kwargs) -> LLMResponse:
        self.requests.append(kwargs)
        await asyncio.sleep(0.5)
        return LLMResponse(content=[{"type": "text", "text": "ok"}], stop_reason="end_turn",
                           usage=Usage(input_tokens=1, output_tokens=1), compacted=False,
                           context_tokens=1, model="slow")


@pytest.fixture
def slow_llm() -> SlowLLM:
    return SlowLLM()


@pytest.fixture
def full_semaphore(cfg):
    """No run gets to run: each stays queued."""
    cfg.max_concurrent_runs = 0


@pytest.fixture
def app_llm(request):
    for name in ("gated_llm", "slow_llm", "planned_llm", "rounds_llm"):
        if name in request.fixturenames:
            return request.getfixturevalue(name)
    return request.getfixturevalue("fake_llm")


# -- the app


@pytest.fixture
async def gateway(cfg, fake_mcp):
    cfg.mcp_servers = L2Config.model_validate(
        {"mcp_servers": {"l3": {"url": fake_mcp.url}}}).mcp_servers
    tools = ToolGateway(cfg.mcp_servers)
    await tools.connect()
    yield tools
    await tools.aclose()


@pytest.fixture
async def services_factory(request, cfg, gateway, app_llm):
    """services_factory(store) is L2's services over that store, and another gateway if one
    is given; all are shut down after the test."""
    if "full_semaphore" in request.fixturenames:
        request.getfixturevalue("full_semaphore")
    made: list[Services] = []

    def make(store, tools=None) -> Services:
        made.append(Services.assemble(cfg, store=store, tools=tools or gateway, llm=app_llm))
        return made[-1]

    yield make
    for services in made:
        await services.shutdown()


@pytest.fixture
async def client_for():
    """client_for(services) is an HTTP client of an app over them; .services has them."""
    opened: list[httpx.AsyncClient] = []

    def make(services: Services) -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(services)),
                              base_url=f"http://127.0.0.1:{services.config.listen.port}")
        c.services = services
        opened.append(c)
        return c

    yield make
    for c in opened:
        await c.aclose()


@pytest.fixture
async def app_services(services_factory, store) -> Services:
    return services_factory(store)


@pytest.fixture
async def client(app_services, client_for):
    return client_for(app_services)


@pytest.fixture
async def restart(services_factory, client_for, store):
    """restart(client): its process ends, and the client of a new one, recovered."""
    async def go(client):
        await client.services.shutdown()
        services = services_factory(store)
        await services.runs.recover()
        return client_for(services)

    return go


class UnavailableStore(InMemoryStateStore):
    """A store L3 cannot reach: every call fails as unavailable."""

    async def available(self) -> bool:
        return False

    def __getattribute__(self, name):
        if name in ("session_create", "session_get", "session_list", "session_update",
                    "run_create", "run_get", "run_list", "commit", "events_read",
                    "checkpoint_get", "checkpoint_list", "memory_write", "memory_list"):
            async def unavailable(*args, **kwargs):
                raise StateUnavailable("the state store is down")
            return unavailable
        return super().__getattribute__(name)


@pytest.fixture
async def unavailable_store_client(services_factory, client_for):
    return client_for(services_factory(UnavailableStore()))


# -- helpers


async def wait_until(get, pred, timeout: float = WAIT):
    """Poll get() (a coroutine function) until pred holds of its value; that value."""
    async with asyncio.timeout(timeout):
        while True:
            value = await get()
            if pred(value):
                return value
            await asyncio.sleep(0.02)


async def start_run(client, prompt: str, loop: str | None = "react", limits=None,
                    graph_args=None) -> tuple[str, str]:
    sid = (await client.post("/sessions")).json()["session_id"]
    body = {"prompt": prompt, "loop": loop, "limits": limits, "graph_args": graph_args}
    r = await client.post(f"/sessions/{sid}/runs",
                          json={k: v for k, v in body.items() if v is not None})
    assert r.status_code == 201, r.text
    return sid, r.json()["run_id"]


async def status(client, rid: str) -> str:
    return (await client.get(f"/runs/{rid}")).json()["run"]["status"]


async def wait_status(client, rid: str, wanted: str, reason: str | None = None,
                      timeout: float = WAIT) -> dict:
    async def get():
        return (await client.get(f"/runs/{rid}")).json()["run"]

    def reached(run) -> bool:
        if run["status"] == "failed" and wanted != "failed":
            raise AssertionError(f"run failed: {run.get('detail')}")
        return run["status"] == wanted and (reason is None or run["pause_reason"] == reason)

    return await wait_until(get, reached, timeout)


def assert_valid_history(messages: list[dict]) -> None:
    """As the API takes it: user and assistant take turns, starting and ending with user,
    the results of a turn's calls, one each, open the next message, and no turn ends in
    thinking."""
    assert [m["role"] for m in messages] == [
        "user" if i % 2 == 0 else "assistant" for i in range(len(messages))]
    assert messages[-1]["role"] == "user"
    calls: list[str] = []
    for message in messages:
        blocks = message["content"] if isinstance(message["content"], list) else []
        if message["role"] == "assistant":
            calls = [b["id"] for b in blocks if b["type"] == "tool_use"]
            assert not blocks or blocks[-1]["type"] not in ("thinking", "redacted_thinking")
            continue
        results = [b["tool_use_id"] for b in blocks if b["type"] == "tool_result"]
        assert sorted(results) == sorted(calls)
        assert all(b["type"] == "tool_result" for b in blocks[:len(results)])


def assert_valid_requests(llm) -> None:
    """Every history the LLM double was sent."""
    assert llm.requests
    for request in llm.requests:
        assert_valid_history(request["messages"])


@pytest.fixture
def valid_requests(app_llm):
    """Every history the app's LLM double is sent in the test is valid."""
    yield
    for request in app_llm.requests:
        assert_valid_history(request["messages"])


async def run_to_end(client, prompt: str, **kwargs) -> tuple[str, str]:
    """Start a run and wait for it to complete, and for what follows it (the title)."""
    sid, rid = await start_run(client, prompt, **kwargs)
    await wait_status(client, rid, "completed")
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()
    return sid, rid


async def all_events(client, rid: str) -> list[dict]:
    """The run's stored events, as its SSE stream replays them."""
    store = client.services.store
    run = await store.run_get(rid)
    root = run["parent_run_id"] or rid
    while (parent := await store.run_get(root))["parent_run_id"]:
        root = parent["parent_run_id"]
    events, after = [], 0
    while page := await store.events_read(root, after, 500):
        events += [_from_stored(root, record) for record in page]
        after = page[-1]["seq"]
    return [ev for ev in events if root == rid or ev["run_id"] == rid]


async def wait_run_events(client, rid: str, until: str) -> list[dict]:
    """The run's events up to and with the first of type until."""
    events = await wait_until(lambda: all_events(client, rid),
                              lambda evs: any(e["type"] == until for e in evs))
    end = next(i for i, e in enumerate(events) if e["type"] == until)
    return events[:end + 1]


async def wait_event(client, rid: str, type: str, nth: int = 1) -> dict:
    events = await wait_until(lambda: all_events(client, rid),
                              lambda evs: sum(e["type"] == type for e in evs) >= nth)
    return [e for e in events if e["type"] == type][nth - 1]
